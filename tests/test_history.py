import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import requests
import main as liq

spec = importlib.util.spec_from_file_location('site_build', Path(__file__).parents[1] / 'site/build.py')
site_build = importlib.util.module_from_spec(spec)
spec.loader.exec_module(site_build)


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.history = Path(self.temp.name) / 'history.csv'
        p = patch.object(liq, 'HISTORY_FILE', self.history)
        p.start()
        self.addCleanup(p.stop)

    def write(self, rows):
        defaults = dict(date='2026-03-09', draft_group='1', oprk_weight='0',
                        role='Util', name='Player', team='MIN', salary='1000',
                        projected_fppg='20', actual_fppg='', game_date='2026-03-09', league='NBA')
        pd.DataFrame([defaults | row for row in rows]).to_csv(self.history, index=False)

    def review(self):
        with contextlib.redirect_stdout(io.StringIO()):
            liq._review()
        return pd.read_csv(self.history, dtype=str).fillna('')

    def test_leagues_are_cached_separately_and_captain_multiplier_applies(self):
        self.write([dict(league='NBA'), dict(league='WNBA', draft_group='2', role='Captain')])
        with patch.object(liq, '_fetch_box_scores', side_effect=lambda d, league: {('Player', 'MIN'): 10 if league == 'NBA' else 30}) as fetch:
            df = self.review()
        self.assertEqual(list(df.actual_fppg), ['10.0', '45.0'])
        self.assertEqual(fetch.call_count, 2)

    def test_missing_player_is_not_guessed_to_be_a_dnp(self):
        self.write([{}, dict(name='DNP', draft_group='2')])
        with patch.object(liq, '_fetch_box_scores', return_value={('Other', 'MIN'): 40, ('DNP', 'MIN'): 0}):
            df = self.review()
        self.assertEqual(list(df.actual_fppg), ['', '0.0'])

    def box(self, scores, final_teams=(), games=()):
        box = liq.BoxScores(scores)
        box.final_teams, box.games = set(final_teams), [frozenset(g) for g in games]
        return box

    def test_punctuation_and_suffixes_do_not_block_a_match(self):
        self.write([dict(name='PJ Washington', team='DAL'), dict(name='Jaren Jackson', team='MEM', draft_group='2')])
        box = self.box({('P.J. Washington', 'DAL'): 31.0, ('Jaren Jackson Jr.', 'MEM'): 40.0})
        with patch.object(liq, '_fetch_box_scores', return_value=box):
            self.assertEqual(list(self.review().actual_fppg), ['31.0', '40.0'])

    def test_player_missing_from_their_teams_full_box_score_did_not_play(self):
        self.write([dict(role='Captain'), dict(name='Benchwarmer', draft_group='2', team='DAL')])
        box = self.box({('Other', 'MIN'): 40.0}, final_teams={'MIN'})
        with patch.object(liq, '_fetch_box_scores', return_value=box):
            # MIN's complete final box score was read and Player is not in it: 0
            # (x1.5 as Captain). DAL's was not, so Benchwarmer stays pending.
            self.assertEqual(list(self.review().actual_fppg), ['0.0', ''])

    def test_nickname_matches_the_only_teammate_with_that_last_name(self):
        self.write([dict(name='Nic Claxton', team='BKN'), dict(name='EJ Harkless', team='DET', draft_group='2')])
        box = self.box({('Nicolas Claxton', 'BKN'): 25.0, ('Cam Johnson', 'BKN'): 30.0,
                        ('Elijah Harkless', 'DET'): 12.0}, final_teams={'BKN', 'DET'})
        with patch.object(liq, '_fetch_box_scores', return_value=box):
            self.assertEqual(list(self.review().actual_fppg), ['25.0', '12.0'])

    def test_two_possible_teammates_stay_pending_instead_of_zero(self):
        self.write([dict(name='Jalen Williams', team='OKC')])
        box = self.box({('Jaylin Williams', 'OKC'): 9.0, ('Kenrich Williams', 'OKC'): 4.0}, final_teams={'OKC'})
        with patch.object(liq, '_fetch_box_scores', return_value=box):
            self.assertEqual(list(self.review().actual_fppg), [''])

    def test_showdown_with_a_wrong_date_is_not_scored_from_another_game(self):
        # POR at LAL was played the day before; on this date LAL played LAC.
        self.write([dict(role='Captain', name='Luka Doncic', team='LAL'),
                    dict(name='Deni Avdija', team='POR')])
        box = self.box({('Luka Doncic', 'LAL'): 50.0}, final_teams={'LAL', 'LAC'}, games=[{'LAL', 'LAC'}])
        with patch.object(liq, '_fetch_box_scores', return_value=box):
            self.assertEqual(list(self.review().actual_fppg), ['', ''])

    def test_record_saves_todays_open_slates_only(self):
        # 2026-12-01 20:00 UTC = 3 pm ET.
        now = datetime(2026, 12, 1, 20, 0, tzinfo=timezone.utc)
        groups = [
            dict(DraftGroupId=10, GameTypeId=81, GameCount=1, StartDate='2026-12-02T00:00:00.0000000Z'),   # 7 pm ET today
            dict(DraftGroupId=11, GameTypeId=81, GameCount=1, StartDate='2026-12-01T19:00:00.0000000Z'),   # locked
            dict(DraftGroupId=12, GameTypeId=112, GameCount=1, StartDate='2026-12-02T01:00:00.0000000Z'),  # In-Game
            dict(DraftGroupId=13, GameTypeId=81, GameCount=1, StartDate='2026-12-03T00:00:00.0000000Z'),   # tomorrow
            dict(DraftGroupId=20, GameTypeId=70, GameCount=5, StartDate='2026-12-02T00:00:00.0000000Z',
                 StartDateEst='2026-12-01T19:00:00.0000000'),                                            # Classic today
        ]
        lobby = {'DraftGroups': [g | {'Sport': 'NBA'} for g in groups], 'Contests': []}
        lineup = [dict(role='Util', name='P', team='MIN', salary=1000, projected_fppg=20, game_date='2026-12-01')]
        with patch.object(liq, '_api_get', return_value=lobby), \
             patch.object(liq, 'fetch_roster', side_effect=lambda mode, dg, lobby_data=None: (None, dg, '2026-12-01')), \
             patch.dict(liq.MODES, {'Captain': lambda df, oprk_weight=0: lineup, 'Classic': lambda df, oprk_weight=0: lineup}), \
             patch.object(liq, '_save_lineup') as save, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(liq._record_today(now=now), 2)
        self.assertEqual([c.args[1] for c in save.call_args_list], [10, 20])

    def test_reviewed_lineup_is_not_overwritten(self):
        self.write([dict(actual_fppg='35.5')])
        before = self.history.read_bytes()
        liq._save_lineup([dict(role='Util', name='Different', team='MIN', salary=1000,
                              projected_fppg=99, game_date='2026-03-09')], 1, '2026-03-09', 0)
        self.assertEqual(self.history.read_bytes(), before)

    def test_legacy_nba_history_remains_readable(self):
        self.write([{}])
        df = pd.read_csv(self.history).drop(columns='league')
        df.to_csv(self.history, index=False)
        with patch.object(liq, '_fetch_box_scores', return_value={('Player', 'MIN'): 20}):
            self.assertEqual(self.review().at[0, 'league'], 'NBA')

    def test_export_has_league_and_pending_totals(self):
        self.write([dict(league='WNBA'), dict(league='WNBA', name='Second', actual_fppg='10')])
        result = site_build.build_history()
        self.assertEqual(result['lineups'][0]['league'], 'WNBA')
        self.assertIsNone(result['lineups'][0]['total_actual_fppg'])
        self.assertFalse(result['lineups'][0]['reviewed'])

    def test_empty_history_has_stable_schema(self):
        self.assertEqual(site_build.build_history(), {'summary': None, 'lineups': []})


class SourceTests(unittest.TestCase):
    def summary(self, completed=True):
        return {'header': {'competitions': [{'status': {'type': {'completed': completed}}}]},
                'boxscore': {'players': [{'team': {'abbreviation': 'NY'}, 'statistics': [{
                    'labels': ['PTS', '3PT', 'REB', 'AST', 'STL', 'BLK', 'TO'],
                    'athletes': [
                        {'athlete': {'displayName': 'Scorer'}, 'stats': ['20', '2-5', '8', '4', '1', '2', '3']},
                        {'athlete': {'displayName': 'DNP'}, 'didNotPlay': True, 'stats': []},
                        {'athlete': {'displayName': 'Missing'}, 'stats': []},
                    ]}]}]}}

    def test_final_boxscore_scoring_dnp_and_missing_stats(self):
        board = {'events': [{'id': '1', 'status': {'type': {'completed': True}}}]}
        with patch.object(liq, '_api_get', side_effect=[board, self.summary()]):
            result = liq._fetch_espn_box_scores('2026-03-09', 'WNBA')
        self.assertEqual(result, {('Scorer', 'NYL'): 41.5, ('DNP', 'NYL'): 0})

    def test_full_box_score_marks_team_final_and_maps_espn_codes(self):
        athletes = [{'athlete': {'displayName': f'P{i}'}, 'stats': ['2', '0-1', '1', '0', '0', '0', '0']} for i in range(8)]
        summary = {'header': {'competitions': [{'status': {'type': {'completed': True}}}]},
                   'boxscore': {'players': [
                       {'team': {'abbreviation': 'UTAH'}, 'statistics': [{'labels': ['PTS', '3PT', 'REB', 'AST', 'STL', 'BLK', 'TO'], 'athletes': athletes}]},
                       {'team': {'abbreviation': 'WSH'}, 'statistics': [{'labels': ['PTS'], 'athletes': athletes[:3]}]}]}}
        board = {'events': [{'id': '1', 'status': {'type': {'completed': True}},
                             'competitions': [{'competitors': [{'team': {'abbreviation': 'UTAH'}}, {'team': {'abbreviation': 'WSH'}}]}]}]}
        with patch.object(liq, '_api_get', side_effect=[board, summary]):
            result = liq._fetch_espn_box_scores('2026-03-09', 'NBA')
        self.assertEqual(result.final_teams, {'UTA'})  # WAS listed only 3 players
        self.assertEqual(result.games, [frozenset({'UTA', 'WAS'})])
        self.assertIn(('P0', 'UTA'), result)

    def test_live_games_are_never_recorded(self):
        board = {'events': [{'id': '1', 'status': {'type': {'completed': False}}}]}
        with patch.object(liq, '_api_get', return_value=board) as fetch:
            self.assertEqual(liq._fetch_espn_box_scores('2026-03-09', 'NBA'), {})
        self.assertEqual(fetch.call_count, 1)

    def test_summary_must_also_be_final(self):
        board = {'events': [{'id': '1', 'status': {'type': {'completed': True}}}]}
        with patch.object(liq, '_api_get', side_effect=[board, self.summary(False)]):
            self.assertEqual(liq._fetch_espn_box_scores('2026-03-09', 'NBA'), {})

    def test_source_failure_falls_back_with_correct_league(self):
        with patch.object(liq, '_fetch_espn_box_scores', side_effect=requests.Timeout), patch.object(liq, '_fetch_nba_box_scores', return_value={}) as fallback:
            liq._fetch_box_scores('2026-03-09', 'WNBA')
            fallback.assert_called_once_with('2026-03-09', 'WNBA')

    def test_empty_completed_results_do_not_trigger_unverified_fallback(self):
        with patch.object(liq, '_fetch_espn_box_scores', return_value={}), patch.object(liq, '_fetch_nba_box_scores') as fallback:
            self.assertEqual(liq._fetch_box_scores('2026-03-09'), {})
            fallback.assert_not_called()

    def test_future_dates_do_not_request_scores(self):
        with patch.object(liq, '_api_get') as fetch:
            self.assertEqual(liq._fetch_box_scores('2999-01-01'), {})
            fetch.assert_not_called()

    def test_stats_fallback_uses_wnba_league_and_calendar_season(self):
        with patch('nba_api.stats.endpoints.LeagueDashPlayerStats') as endpoint:
            endpoint.return_value.get_data_frames.return_value = [pd.DataFrame([{'PLAYER_NAME':'Player','TEAM_ABBREVIATION':'MIN','PTS':10}])]
            result = liq._fetch_nba_box_scores('2026-09-29', 'WNBA')
        self.assertEqual(endpoint.call_args.kwargs['league_id_nullable'], '10')
        self.assertEqual(endpoint.call_args.kwargs['season'], '2026')
        self.assertEqual(result, {('Player', 'MIN'): 10})


class SlateTests(unittest.TestCase):
    def lobby(self):
        return {'DraftGroups': [dict(DraftGroupId=1, GameTypeId=81, Sport='NBA'), dict(DraftGroupId=2, GameTypeId=81, Sport='NBA')],
                'Contests': [dict(dg=1, n='WNBA Showdown $6K'), dict(dg=2, n='NBA Showdown $10K')]}

    def test_mislabeled_wnba_group_is_excluded(self):
        self.assertEqual([g['DraftGroupId'] for g in liq._groups_for_mode(self.lobby(), 'Captain')], [2])
        self.assertIsNone(liq._mode_for_draft_group(self.lobby(), 1))
        self.assertEqual(liq._mode_for_draft_group(self.lobby(), 2), 'Captain')

    def test_wnba_only_lobby_means_no_nba_games(self):
        data = self.lobby()
        data['DraftGroups'] = data['DraftGroups'][:1]
        self.assertIsNone(liq._choose_mode_from_lobby(data))

    def test_contest_fallback_cannot_reintroduce_wnba(self):
        data = self.lobby()
        data['DraftGroups'] = []
        data['Contests'][0]['gameTypeId'] = 81
        self.assertEqual(liq._groups_for_mode(data, 'Captain'), [])


class AllSlatesTests(unittest.TestCase):
    def lobby(self):
        groups = [
            dict(DraftGroupId=10, GameTypeId=81, GameCount=1),   # Showdown game A
            dict(DraftGroupId=11, GameTypeId=112, GameCount=1),  # In-Game Showdown of game A
            dict(DraftGroupId=12, GameTypeId=81, GameCount=1),   # Showdown game B
            dict(DraftGroupId=13, GameTypeId=81, GameCount=3),   # multi-game Showdown
            dict(DraftGroupId=20, GameTypeId=70, GameCount=2),
            dict(DraftGroupId=21, GameTypeId=70, GameCount=5),   # main Classic
        ]
        return {'DraftGroups': [g | {'Sport': 'NBA'} for g in groups], 'Contests': []}

    def test_every_single_game_showdown_and_largest_classic(self):
        picked = [(m, dg['DraftGroupId']) for m, dg in liq._slates_to_solve(self.lobby())]
        self.assertEqual(picked, [('Captain', 10), ('Captain', 12), ('Captain', 11), ('Classic', 21)])
        self.assertEqual([dg['DraftGroupId'] for _, dg in liq._slates_to_solve(self.lobby(), 'Classic')], [21])

    def test_build_lists_slates_without_fetching_players(self):
        lobby = self.lobby()
        lobby['DraftGroups'][0]['StartDate'] = '2026-12-02T04:00:00.0000000Z'
        with patch.object(liq, '_api_get', return_value=lobby) as get:
            data = site_build.build()
        # Lobby only: DraftKings rejects draftables requests from GitHub Actions.
        self.assertEqual([c.args for c in get.call_args_list], [(liq.CONTESTS_URL,)])
        self.assertEqual(data['status'], 'ok')
        self.assertEqual([(s['mode'], s['draft_group']) for s in data['slates']],
                         [('Captain', 10), ('Captain', 12), ('Captain', 11), ('Classic', 21)])
        first = data['slates'][0]
        self.assertEqual(first['slate'], 'Showdown Captain Mode (1 game)')
        self.assertEqual(first['start_time'], '2026-12-02T04:00:00Z')
        self.assertEqual(first['lobby_url'], 'https://www.draftkings.com/lobby#/NBA/10')
        self.assertIsNone(data['slates'][1]['start_time'])
        self.assertEqual([s['in_game'] for s in data['slates']], [False, False, True, False])

    def test_main_classic_slate_of_each_day(self):
        # The lobby lists today's and tomorrow's slates; tomorrow's main slate
        # being bigger must not hide today's.
        groups = [dict(DraftGroupId=30, GameTypeId=70, GameCount=6, StartDateEst='2026-12-01T19:00:00.0000000'),
                  dict(DraftGroupId=31, GameTypeId=70, GameCount=3, StartDateEst='2026-12-01T22:00:00.0000000'),
                  dict(DraftGroupId=40, GameTypeId=70, GameCount=9, StartDateEst='2026-12-02T19:00:00.0000000')]
        lobby = {'DraftGroups': [g | {'Sport': 'NBA'} for g in groups], 'Contests': []}
        self.assertEqual([dg['DraftGroupId'] for _, dg in liq._slates_to_solve(lobby, 'Classic')], [30, 40])

    def test_no_slates_is_no_games(self):
        with patch.object(liq, '_api_get', return_value={'DraftGroups': [], 'Contests': []}):
            self.assertEqual(site_build.build()['status'], 'no_games')

    def test_lobby_failure_writes_an_error_for_ci_to_fail_on(self):
        out = tempfile.TemporaryDirectory()
        self.addCleanup(out.cleanup)
        with patch.object(liq, '_api_get', side_effect=requests.HTTPError('403 Client Error: Forbidden')), \
             patch.object(site_build, 'build_history', return_value={'summary': None, 'lineups': []}), \
             patch.object(sys, 'argv', ['build.py', '--out', out.name, '--no-review']), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            site_build.main()
        data = json.loads((Path(out.name) / 'data' / 'slates.json').read_text())
        self.assertEqual(data['status'], 'error')
        self.assertIn('403', data['message'])


class OptimizerFixtureTests(unittest.TestCase):
    """main.py reproduces the lineups that tests/optimizer.test.js pins the
    browser optimizer (site/optimizer.js) to. The fixtures use DraftKings' real
    draftables shape (game nested under "competition")."""

    def load(self, name):
        return json.loads((Path(__file__).parent / 'fixtures' / f'{name}.json').read_text())

    def solve(self, data):
        mode = data['expected']['mode']
        comp_dates, game_date = liq._competition_date_map(data)
        fppg_id = liq._fppg_stat_id(data['draftStats'])
        with contextlib.redirect_stdout(io.StringIO()):
            df = liq._to_dataframe(data['draftables'], fppg_id, mode, comp_dates, game_date, data['competitions'])
            return df, liq.MODES[mode](df)

    def check(self, name):
        data = self.load(name)
        df, lineup = self.solve(data)
        self.assertEqual(round(sum(p['projected_fppg'] for p in lineup), 1),
                         data['expected']['total_projected_fppg'])
        self.assertEqual(sorted(p['name'] for p in lineup), data['expected']['players'])
        # Labelled from the players left after exclusions, as the site does.
        teams = [{'teamAbbreviation': t} for t in df['TeamAbbrev'].unique()]
        self.assertEqual(liq._teams_from_draftables(teams, data['competitions']), data['expected']['teams'])

    def test_unavailable_players_are_left_out(self):
        df, _ = self.solve(self.load('classic'))
        statuses = {'Star Out', 'Star Doubtful', 'Star Questionable', 'Star GTD', 'Star Disabled',
                    'Postponed Star', 'Postponed Center'}
        self.assertFalse(statuses & set(df['Name']))

    def test_classic_fixture(self):
        self.check('classic')

    def test_captain_fixture(self):
        self.check('captain')

    def test_classic_lineup_spans_two_games(self):
        # The game id is nested under "competition"; reading it from the top
        # level left every GameId empty and silently dropped the 2-game rule.
        df, lineup = self.solve(self.load('classic'))
        self.assertTrue(df['GameId'].notna().all())
        game_of = dict(zip(df['Name'], df['GameId']))
        self.assertGreaterEqual(len({game_of[p['name']] for p in lineup}), liq.CLASSIC_MIN_GAMES)

    def test_single_game_label_is_away_at_home(self):
        data = self.load('captain')
        self.assertEqual(liq._teams_from_draftables(data['draftables'], data['competitions']), 'DET @ BOS')
        self.assertEqual(liq._teams_from_draftables(data['draftables']), 'BOS @ DET')  # no competitions: sorted


if __name__ == '__main__':
    unittest.main()
