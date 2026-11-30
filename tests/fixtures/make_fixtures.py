"""Generate the synthetic draftables fixtures shared by the Python and JS tests.

The expected totals are what main.py's models produce, so tests/test_history.py
(Python) and tests/optimizer.test.js (site/optimizer.js) both pin the same
numbers. Run from the repo root after changing either model:

    uv run python tests/fixtures/make_fixtures.py
"""

import contextlib
import io
import json
import random
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
import main as liq  # noqa: E402

FPPG_ID = 219


def player(name, position, salary, fppg, team, competition, status="None"):
    return {
        "displayName": name, "position": position, "salary": salary,
        "teamAbbreviation": team, "status": status, "competitionId": competition,
        "draftStatAttributes": [{"id": FPPG_ID, "value": f"{fppg:.1f}"}],
    }


def draftables(players, competitions):
    return {
        "draftStats": [{"id": FPPG_ID, "abbr": "FPPG", "name": "Fantasy Points Per Game"}],
        "competitions": competitions,
        "draftables": players,
    }


def classic():
    """3 games; game 1 is so much better per dollar that, without the 2-game
    rule, all 8 picks would come from it."""
    rng = random.Random(7)
    games = [(1, "BOS", "DET", "2026-01-16T00:00:00.0000000Z"),
             (2, "NYK", "PHI", "2026-01-16T00:30:00.0000000Z"),
             (3, "LAL", "GSW", "2026-01-16T03:00:00.0000000Z")]
    positions = ["PG", "SG", "SF", "PF", "C", "PG/SG", "SF/PF", "C"]
    players = []
    for comp, *teams, _ in games:
        for team in teams:
            for k, pos in enumerate(positions):
                salary = rng.randrange(3000, 11001, 100)
                fppg = salary / 1000 * 4.6 * rng.uniform(0.8, 1.2) * (2.0 if comp == 1 else 1.0)
                players.append(player(f"{team} {pos} {k}", pos, salary, round(fppg, 1), team, comp))
    players += [
        # Cheap stars who must be left out (OUT / questionable).
        player("Star Out", "PG", 3000, 90.0, "NYK", 2, status="OUT"),
        player("Star Questionable", "C", 3000, 90.0, "LAL", 3, status="Q"),
        # Same name again: only the first entry counts.
        player("NYK PG 0", "PG", 3000, 95.0, "NYK", 2),
    ]
    return draftables(players, [{"competitionId": c, "startTime": t} for c, *_, t in games])


def captain():
    """One game; BOS is so much better that, without the 2-team rule, all six
    picks would be BOS. Each player is listed as CPT (1.5x salary) and UTIL."""
    rng = random.Random(11)
    players = []
    for team in ("BOS", "DET"):
        for k in range(10):
            salary = rng.randrange(2000, 12001, 200)
            # Multiples of 0.2, so 1.5x Captain points stay at one decimal.
            fppg = round(salary / 1000 * 4.5 * rng.uniform(0.8, 1.2) * (1.8 if team == "BOS" else 1.0) / 0.2) * 0.2
            for sal in (int(salary * 1.5), salary):
                players.append(player(f"{team} {k}", "G", sal, fppg, team, 1))
    players += [player("Star Out", "F", s, 80.0, "DET", 1, status="OUT") for s in (4500, 3000)]
    return draftables(players, [{"competitionId": 1, "startTime": "2026-01-16T00:00:00.0000000Z"}])


def solve(data, mode):
    comp_dates, game_date = liq._competition_date_map(data)
    fppg_id = liq._fppg_stat_id(data["draftStats"])
    with contextlib.redirect_stdout(io.StringIO()):
        df = liq._to_dataframe(data["draftables"], fppg_id, mode, comp_dates, game_date)
        lineup = liq.MODES[mode](df)
    return lineup


def main():
    for name, mode, data in (("classic", "Classic", classic()), ("captain", "Captain", captain())):
        lineup = solve(data, mode)
        data["expected"] = {
            "mode": mode,
            "total_projected_fppg": round(sum(p["projected_fppg"] for p in lineup), 1),
            "players": len(lineup),
        }
        (HERE / f"{name}.json").write_text(json.dumps(data, indent=1) + "\n")
        print(f"{name}: {data['expected']} {[p['name'] for p in lineup]}")


if __name__ == "__main__":
    main()
