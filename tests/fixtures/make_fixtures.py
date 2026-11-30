"""Generate the synthetic draftables fixtures shared by the Python and JS tests.

The fixtures follow DraftKings' real draftables shape: each entry nests its game
under "competition", carries FPPG and OPRK stat attributes, and Classic lists a
player once per eligible roster slot (entries differ only in draftableId and
rosterSlotId). The expected lineups are what main.py's models produce, so
tests/test_history.py (Python) and tests/optimizer.test.js (site/optimizer.js)
both pin the same players and totals. Run from the repo root after changing
either model:

    uv run python tests/fixtures/make_fixtures.py
"""

import contextlib
import io
import itertools
import json
import random
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
import main as liq  # noqa: E402

FPPG_ID, OPRK_ID = 219, -2
_ids = itertools.count(1000)


def competition(cid, away, home, start, state="Upcoming"):
    return {"competitionId": cid, "name": f"{away} @ {home}", "startTime": start,
            "competitionState": state}


def entry(name, player_id, position, salary, fppg, team, comp, status="None", slot=0, disabled=False):
    return {
        "draftableId": next(_ids), "displayName": name, "playerId": player_id,
        "position": position, "rosterSlotId": 400 + slot, "salary": salary,
        "status": status, "isDisabled": disabled, "teamAbbreviation": team,
        "competition": {k: comp[k] for k in ("competitionId", "name", "startTime")},
        "draftStatAttributes": [
            {"id": FPPG_ID, "value": f"{fppg:.1f}", "sortValue": f"{fppg:.1f}"},
            {"id": OPRK_ID, "value": "16th", "sortValue": "16", "quality": "Medium"},
        ],
    }


def classic_entries(name, position, salary, fppg, team, comp, status="None", disabled=False):
    """One entry per Classic roster slot the player can fill, like DraftKings."""
    slots = [s for s, allowed in liq.ROSTER_SLOTS.items()
             if any(liq._has_position(position, pos) for pos in allowed)]
    pid = next(_ids)
    return [entry(name, pid, position, salary, fppg, team, comp, status, k, disabled) for k in range(len(slots))]


def draftables(players, competitions):
    return {
        "draftables": players,
        "competitions": competitions,
        "draftStats": [{"id": FPPG_ID, "abbr": "FPPG", "name": "Fantasy Points Per Game"},
                       {"id": OPRK_ID, "abbr": "OPRK", "name": "Opponent Rank"}],
    }


def classic():
    """3 games; game 1 is so much better per dollar that, without the 2-game
    rule, all 8 picks would come from it."""
    rng = random.Random(7)
    games = [competition(1, "BOS", "DET", "2026-01-16T00:00:00.0000000Z"),
             competition(2, "NYK", "PHI", "2026-01-16T00:30:00.0000000Z"),
             competition(3, "LAL", "GSW", "2026-01-16T03:00:00.0000000Z")]
    positions = ["PG", "SG", "SF", "PF", "C", "PG/SG", "SF/PF", "C"]
    players = []
    for comp in games:
        for team in comp["name"].split(" @ "):
            for k, pos in enumerate(positions):
                salary = rng.randrange(3000, 11001, 100)
                boost = 2.0 if comp["competitionId"] == 1 else 1.0
                fppg = round(salary / 1000 * 4.6 * rng.uniform(0.8, 1.2) * boost, 1)
                players += classic_entries(f"{team} {pos} {k}", pos, salary, fppg, team, comp)
    # A postponed game: its players must be left out.
    postponed = competition(4, "MIA", "ORL", "2026-01-16T00:00:00.0000000Z", state="Postponed")
    players += [
        # Cheap stars who must be left out (OUT, doubtful, questionable, game-time
        # decision, disabled by DraftKings, or in the postponed game).
        *classic_entries("Star Out", "PG", 3000, 90.0, "NYK", games[1], status="OUT"),
        *classic_entries("Star Doubtful", "SG", 3000, 90.0, "PHI", games[1], status="D"),
        *classic_entries("Star Questionable", "C", 3000, 90.0, "LAL", games[2], status="Q"),
        *classic_entries("Star GTD", "SF", 3000, 90.0, "GSW", games[2], status="GTD"),
        *classic_entries("Star Disabled", "PF", 3000, 95.0, "BOS", games[0], disabled=True),
        *classic_entries("Postponed Star", "PG", 3000, 95.0, "MIA", postponed),
        *classic_entries("Postponed Center", "C", 3000, 90.0, "ORL", postponed),
        # Same name again: only the first entry counts.
        *classic_entries("NYK PG 0", "PG", 3000, 95.0, "NYK", games[1]),
    ]
    return draftables(players, games + [postponed])


def captain():
    """One game, DET at BOS (so the label is not alphabetical). BOS is so much
    better that, without the 2-team rule, all six picks would be BOS. Each
    player is listed as CPT (1.5x salary) and UTIL."""
    rng = random.Random(11)
    game = competition(1, "DET", "BOS", "2026-01-16T00:00:00.0000000Z")
    players = []
    for team in ("BOS", "DET"):
        for k in range(10):
            salary = rng.randrange(2000, 12001, 200)
            # Multiples of 0.2, so 1.5x Captain points stay at one decimal.
            fppg = round(salary / 1000 * 4.5 * rng.uniform(0.8, 1.2) * (1.8 if team == "BOS" else 1.0) / 0.2) * 0.2
            pid = next(_ids)
            for slot, sal in enumerate((int(salary * 1.5), salary)):
                players.append(entry(f"{team} {k}", pid, "G", sal, fppg, team, game, slot=slot))
    pid = next(_ids)
    players += [entry("Star Out", pid, "F", s, 80.0, "DET", game, "OUT", slot) for slot, s in enumerate((4500, 3000))]
    return draftables(players, [game])


def solve(data, mode):
    comp_dates, game_date = liq._competition_date_map(data)
    fppg_id = liq._fppg_stat_id(data["draftStats"])
    with contextlib.redirect_stdout(io.StringIO()):
        df = liq._to_dataframe(data["draftables"], fppg_id, mode, comp_dates, game_date, data["competitions"])
        lineup = liq.MODES[mode](df)
    return df, lineup


def main():
    for name, mode, data in (("classic", "Classic", classic()), ("captain", "Captain", captain())):
        df, lineup = solve(data, mode)
        game_of = dict(zip(df["Name"], df["GameId"]))
        games = sorted({game_of[p["name"]] for p in lineup})
        data["expected"] = {
            "mode": mode,
            "total_projected_fppg": round(sum(p["projected_fppg"] for p in lineup), 1),
            "players": sorted(p["name"] for p in lineup),
            # As the site labels a slate: from the players left after exclusions.
            "teams": liq._teams_from_draftables(
                [{"teamAbbreviation": t} for t in df["TeamAbbrev"].unique()], data["competitions"]),
        }
        (HERE / f"{name}.json").write_text(json.dumps(data, indent=1) + "\n")
        print(f"{name}: total {data['expected']['total_projected_fppg']}, games {games}, "
              f"teams {data['expected']['teams']!r}, players {data['expected']['players']}")


if __name__ == "__main__":
    main()
