import csv
import sys
import logging
import argparse
import re
import unicodedata
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
import pandas as pd
from mip import Model, xsum, BINARY, CBC, GUROBI, MAXIMIZE, OptimizationStatus
from mip import gurobi as _gurobi_module
from tabulate import tabulate

# ── DraftKings API ──────────────────────────────────────────────────────────

CONTESTS_URL = "https://www.draftkings.com/lobby/getcontests?sport=NBA"
DRAFTABLES_URL = (
    "https://api.draftkings.com/draftgroups/v1/draftgroups/{group_id}/draftables"
)
# Lobby link to view contests for a draft group (hash format used by DK).
LOBBY_DRAFT_GROUP_URL = "https://www.draftkings.com/lobby#/NBA/{group_id}"

# Mapping from contest gameType names to our mode names, via GameTypeId.
# Discovered by cross-referencing Contests[].gameType with DraftGroups[].GameTypeId.
GAME_TYPE_IDS = {
    "Classic": {1, 70, 158},
    "Captain": {81, 96, 112, 159},
}

GAME_TYPE_LABELS = {
    1: "Classic",
    70: "Classic",
    73: "Tiers",
    81: "Showdown Captain Mode",
    96: "Showdown Captain Mode",
    112: "In-Game Showdown",
    158: "Classic",
    159: "Showdown Captain Mode",
    188: "Snake",
    193: "Snake Showdown",
    343: "Single Stat - Points",
}

# No User-Agent here: requests sends its own. DraftKings' CDN (Akamai) answers
# 403 to a browser User-Agent that the rest of the request does not match.
REQUEST_HEADERS = {
    "Accept": "*/*",
    "Origin": "https://www.draftkings.com",
    "Referer": "https://www.draftkings.com/",
}

# ── DraftKings rules ───────────────────────────────────────────────────────

SALARY_CAP = 50_000

POSITIONS = ["PG", "SG", "SF", "PF", "C"]

# Classic roster: 8 named slots, each filled by exactly one eligible player.
ROSTER_SLOTS = {
    "PG": ["PG"],
    "SG": ["SG"],
    "SF": ["SF"],
    "PF": ["PF"],
    "C": ["C"],
    "G": ["PG", "SG"],
    "F": ["SF", "PF"],
    "UTIL": POSITIONS,
}

# Classic lineups must include players from at least 2 different games;
# Showdown lineups must include players from at least 2 different teams.
CLASSIC_MIN_GAMES = 2
CAPTAIN_MIN_TEAMS = 2

# ── API helpers ─────────────────────────────────────────────────────────────


def _api_get(url):
    resp = requests.get(url, headers=REQUEST_HEADERS, timeout=15)
    resp.raise_for_status()
    return resp.json()


ET = ZoneInfo("America/New_York")


def _competition_date_map(data):
    """Build a mapping from competitionId -> game date (ET string) from the
    draftables competitions array.  Also return a fallback date (the most
    common date, or today if nothing is available)."""
    comp_dates = {}  # competitionId -> "YYYY-MM-DD"
    all_dates = []
    for comp in data.get("competitions", []):
        start = comp.get("startTime", "")
        comp_id = comp.get("competitionId")
        if start:
            try:
                utc_dt = datetime.fromisoformat(start.rstrip("Z")).replace(
                    tzinfo=timezone.utc
                )
                d = utc_dt.astimezone(ET).date().isoformat()
                if comp_id is not None:
                    comp_dates[comp_id] = d
                all_dates.append(d)
            except (ValueError, TypeError):
                continue
    # Fallback: most common date, or today.
    if all_dates:
        from collections import Counter
        fallback = Counter(all_dates).most_common(1)[0][0]
    else:
        fallback = date.today().isoformat()
    return comp_dates, fallback




def fetch_roster(mode, draft_group_id=None, lobby_data=None):
    """Returns (DataFrame, selected_draft_group_id, game_date)."""
    draftables_data = None
    if draft_group_id is None:
        draft_group_id, draftables_data = _pick_draft_group(mode, lobby_data)

    if draftables_data is not None:
        data = draftables_data
        print(f"Using draftables for draft group {draft_group_id} ...")
    else:
        print(f"Fetching draftables for draft group {draft_group_id} ...")
        data = _api_get(DRAFTABLES_URL.format(group_id=draft_group_id))
        print(f"  Lobby: {LOBBY_DRAFT_GROUP_URL.format(group_id=draft_group_id)}")

    comp_dates, game_date = _competition_date_map(data)
    fppg_id = _fppg_stat_id(data.get("draftStats", []))
    return (
        _to_dataframe(data.get("draftables", []), fppg_id, mode, comp_dates, game_date, data.get("competitions")),
        draft_group_id,
        game_date,
    )


def _draft_group_label(dg):
    """Human-readable slate description from draft group (GameTypeId + GameCount)."""
    gt = dg.get("GameTypeId")
    n = dg.get("GameCount")
    if gt is not None:
        label = GAME_TYPE_LABELS.get(gt, f"GameType {gt}")
    else:
        label = "Single-game Showdown" if n == 1 else "Showdown"
    if n is not None and not (n == 1 and "Single-game" in label):
        label += f" ({n} game{'s' if n != 1 else ''})"
    return label


def _teams_from_draftables(draftables, competitions=None):
    """Build teams string from draftables: the game's own name for a single game
    ('LAL @ HOU', away @ home), else 'ATL, BOS, ...'."""
    names = [c.get("name") for c in competitions or [] if c.get("name")]
    if len(names) == 1 and " @ " in names[0]:
        return names[0]
    abbrevs = sorted({p.get("teamAbbreviation") or "" for p in draftables} - {""})
    if not abbrevs:
        return None
    if len(abbrevs) == 2:
        return f"{abbrevs[0]} @ {abbrevs[1]}"
    return ", ".join(abbrevs)


def _is_nba_group(data, dg):
    """DK's NBA endpoint also returns WNBA groups marked Sport=NBA.

    Contest titles distinguish those groups even when the sport metadata does not.
    """
    if (dg.get("Sport") or "NBA").upper() != "NBA":
        return False
    titles = [dg.get("DraftGroupTag", ""), dg.get("ContestStartTimeSuffix", "")]
    titles.extend(
        c.get("n", "") for c in data.get("Contests", [])
        if (c.get("dg") or c.get("DraftGroupId") or c.get("draftGroupId"))
        == dg["DraftGroupId"]
    )
    return not any(re.search(r"\bWNBA\b", title or "", re.I) for title in titles)


def _groups_for_mode(data, mode):
    """Return list of draft groups for this mode from lobby data (may be empty)."""
    wanted = GAME_TYPE_IDS[mode]
    groups = [
        dg for dg in data.get("DraftGroups", []) if dg.get("GameTypeId") in wanted
    ]
    if not groups and mode == "Captain":
        dg_ids = set()
        for c in data.get("Contests", []):
            gt = c.get("GameTypeId") or c.get("gt") or c.get("gameTypeId")
            if gt is not None and gt in wanted:
                dg_ids.add(
                    c.get("dg") or c.get("DraftGroupId") or c.get("draftGroupId")
                )
        dg_ids.discard(None)
        dg_by_id = {dg["DraftGroupId"]: dg for dg in data.get("DraftGroups", [])}
        groups = [dg_by_id[dg_id] for dg_id in dg_ids if dg_id in dg_by_id]
        if not groups and dg_ids:
            groups = [
                {"DraftGroupId": dg_id, "GameCount": 1} for dg_id in sorted(dg_ids)
            ]
    return [dg for dg in groups if _is_nba_group(data, dg)]


def _choose_mode_from_lobby(data):
    """Pick Captain or Classic based on available draft groups. Prefer Captain when both exist."""
    has_captain = bool(_groups_for_mode(data, "Captain"))
    has_classic = bool(_groups_for_mode(data, "Classic"))
    if has_captain:
        return "Captain"
    if has_classic:
        return "Classic"
    return None


def _mode_for_draft_group(data, draft_group_id):
    """Look up the mode (Captain/Classic) for a specific draft group ID from lobby data."""
    for dg in data.get("DraftGroups", []):
        if dg.get("DraftGroupId") == draft_group_id:
            if not _is_nba_group(data, dg):
                return None
            gt = dg.get("GameTypeId")
            for mode, ids in GAME_TYPE_IDS.items():
                if gt in ids:
                    return mode
            return None
    return None


def _pick_draft_group(mode, lobby_data=None):
    data = lobby_data if lobby_data is not None else _api_get(CONTESTS_URL)
    print(f"Fetching NBA {mode} contests from DraftKings ...")

    groups = _groups_for_mode(data, mode)
    # Captain: prefer single-game Showdown; Classic: prefer largest slate.
    sort_key = (
        (lambda dg: (0 if dg.get("GameCount") == 1 else 1, -dg.get("GameCount", 0)))
        if mode == "Captain"
        else (lambda dg: -dg.get("GameCount", 0))
    )
    groups = sorted(groups, key=sort_key)

    if not groups:
        sys.exit(f"No {mode} draft groups found for NBA today.")

    best = groups[0]
    best_id = best["DraftGroupId"]
    # Fetch draftables for selected group to show teams (and reuse in fetch_roster to avoid double fetch).
    draftables_data = None
    try:
        draftables_data = _api_get(DRAFTABLES_URL.format(group_id=best_id))
        teams_str = _teams_from_draftables(
            draftables_data.get("draftables", []), draftables_data.get("competitions")
        )
    except Exception:
        teams_str = None
    teams_part = f" — {teams_str}" if teams_str else ""
    print(f"  Selected: {_draft_group_label(best)}{teams_part} (id {best_id})")
    print(f"  Lobby: {LOBBY_DRAFT_GROUP_URL.format(group_id=best_id)}")

    for dg in groups[1:]:
        print(f"    Also available: {_draft_group_label(dg)} (id {dg['DraftGroupId']})")
    if len(groups) > 1:
        print("  Use --draft-group <id> to pick a different one.")

    return best_id, draftables_data


# In-Game Showdown re-lists a game that already has a pre-game Showdown.
IN_GAME_SHOWDOWN_IDS = {112}


def _slates_to_solve(data, mode=None):
    """Return [(mode, draft_group)] for every slate a run should solve.

    Captain: every single-game Showdown (pre-game types first, so they win when
    the caller drops a later group covering the same game). Classic: the
    largest slate of each day (ET), since the lobby lists today's and
    tomorrow's and tomorrow's main slate can be the larger one.
    """
    slates = []
    if mode in (None, "Captain"):
        showdowns = [
            dg for dg in _groups_for_mode(data, "Captain")
            if dg.get("GameCount", 1) in (1, None)
        ]
        showdowns.sort(key=lambda dg: (
            dg.get("GameTypeId") in IN_GAME_SHOWDOWN_IDS, dg["DraftGroupId"]
        ))
        slates += [("Captain", dg) for dg in showdowns]
    if mode in (None, "Classic"):
        main_slate = {}  # ET date -> largest Classic group (first one wins ties)
        for dg in _groups_for_mode(data, "Classic"):
            day = (dg.get("StartDateEst") or "")[:10]
            if day not in main_slate or dg.get("GameCount", 0) > main_slate[day].get("GameCount", 0):
                main_slate[day] = dg
        slates += [("Classic", main_slate[day]) for day in sorted(main_slate)]
    return slates


def _fppg_stat_id(draft_stats):
    return next(
        (s.get("id") for s in draft_stats if s.get("abbr", "").upper() == "FPPG"),
        None,
    )


_fppg_fallback_warned = False


def _extract_fppg(attrs, fppg_id):
    global _fppg_fallback_warned

    if fppg_id is not None:
        for a in attrs:
            if a.get("id") == fppg_id:
                try:
                    return float(a.get("value", 0))
                except (ValueError, TypeError):
                    return 0.0
    else:
        if not _fppg_fallback_warned:
            logging.warning(
                "FPPG stat not found in draftStats; "
                "using first available sortValue as fallback."
            )
            _fppg_fallback_warned = True
        for a in attrs:
            if a.get("sortValue") is not None:
                try:
                    return float(a["sortValue"])
                except (ValueError, TypeError):
                    pass
    return 0.0


# DraftKings statuses that mean the player will not play, plus our own DISABLED
# (DraftKings disabled the player) and POSTPONED (their game was postponed or
# cancelled). Keep in sync with OUT_STATUSES in site/optimizer.js.
OUT_STATUSES = {"OUT", "O", "D", "SUSP", "NA", "IR", "INJ", "DISABLED", "POSTPONED"}
# Questionable / game-time decision: left out too (the website can keep them).
QUESTIONABLE_STATUSES = {"Q", "GTD"}
EXCLUDED_STATUSES = OUT_STATUSES | QUESTIONABLE_STATUSES
# Any other status ("None" = healthy, or e.g. probable) counts as available.

_DEAD_GAME = re.compile(r"postpon|cancel|suspend", re.I)

OPRK_NEUTRAL = 16


def _extract_oprk(attrs):
    for a in attrs:
        if a.get("id") == -2:
            try:
                return int(a.get("sortValue", OPRK_NEUTRAL))
            except (ValueError, TypeError):
                return OPRK_NEUTRAL
    return OPRK_NEUTRAL


def _competition_id(p):
    """A draftable's game id. DraftKings nests it as p["competition"]["competitionId"];
    a top-level "competitionId" is accepted as a fallback."""
    cid = (p.get("competition") or {}).get("competitionId")
    return cid if cid is not None else p.get("competitionId")


def _player_status(p, dead_games):
    """A draftable's status for exclusion: DISABLED if DraftKings disabled the
    player, POSTPONED if their game was postponed or cancelled, else
    DraftKings' own status ("None" when healthy)."""
    if p.get("isDisabled"):
        return "DISABLED"
    if _competition_id(p) in dead_games:
        return "POSTPONED"
    return p.get("status") or "None"


def _to_dataframe(draftables, fppg_id, mode, comp_dates=None, fallback_date=None, competitions=None):
    """Convert raw draftables list to a DataFrame.

    comp_dates:    mapping competitionId -> game date string built by
                   _competition_date_map.
    fallback_date: single date string used when a player's competition cannot
                   be resolved.
    competitions:  the draftables' "competitions" list, whose competitionState
                   shows postponed or cancelled games.
    """
    if comp_dates is None:
        comp_dates = {}
    if fallback_date is None:
        fallback_date = date.today().isoformat()
    dead_games = {c.get("competitionId") for c in competitions or []
                  if _DEAD_GAME.search(c.get("competitionState") or "")}

    # In Captain/Showdown mode, each player appears twice: once for the CPT slot
    # (higher salary = 1.5x) and once for UTIL (base salary). Identify CPT entries
    # by finding the minimum salary per player — any entry above that is a CPT entry.
    min_salary_by_name = {}
    if mode == "Captain":
        for p in draftables:
            name = p.get("displayName", "")
            sal = p.get("salary", 0)
            if name not in min_salary_by_name or sal < min_salary_by_name[name]:
                min_salary_by_name[name] = sal

    rows = [
        {
            "Position": p.get("position", ""),
            "Name": (name := p.get("displayName", "")),
            "Salary": (sal := p.get("salary", 0)),
            "AvgPointsPerGame": _extract_fppg(
                p.get("draftStatAttributes", []), fppg_id
            ),
            "OPRK": _extract_oprk(p.get("draftStatAttributes", [])),
            "Roster Position": (
                "CPT"
                if (min_salary_by_name and sal > min_salary_by_name.get(name, sal))
                else "UTIL"
            ),
            "TeamAbbrev": p.get("teamAbbreviation", ""),
            "Status": _player_status(p, dead_games),
            "GameDate": comp_dates.get(_competition_id(p), fallback_date),
            "GameId": _competition_id(p),
        }
        for p in draftables
    ]
    df = pd.DataFrame(rows)
    total = len(df)
    excluded = df[df["Status"].isin(EXCLUDED_STATUSES)]
    if not excluded.empty:
        names = excluded.drop_duplicates(subset=["Name"]).sort_values("Name")
        for _, row in names.iterrows():
            print(f"  Excluding {row['Name']} ({row['Status']})")
        df = df[~df["Status"].isin(EXCLUDED_STATUSES)].reset_index(drop=True)
    for status in sorted(set(df["Status"]) - {"None"}):
        print(f"  Note: status {status!r} counts as available")
    print(f"Loaded {len(df)} player entries ({total - len(df)} excluded as unavailable or questionable).")
    return df


# ── Solver helpers ──────────────────────────────────────────────────────────


def _new_model():
    if _gurobi_module.has_gurobi:
        m = Model(sense=MAXIMIZE, solver_name=GUROBI)
    else:
        m = Model(sense=MAXIMIZE, solver_name=CBC)
    m.verbose = 0
    return m


def _solve(model):
    model.optimize()
    if model.status not in (OptimizationStatus.OPTIMAL, OptimizationStatus.FEASIBLE):
        sys.exit(f"No feasible lineup found (status: {model.status}).")


def _picked(variables, threshold=0.99):
    return [i for i, v in enumerate(variables) if v.x >= threshold]


# ── Mode solvers ────────────────────────────────────────────────────────────


def _oprk_adjusted(fppg, oprk, alpha):
    """Return OPRK-adjusted FPPG list. Lower OPRK rank = easier matchup = boost."""
    if alpha == 0:
        return list(fppg)
    return [f * (1.0 + alpha * (OPRK_NEUTRAL - o) / 30) for f, o in zip(fppg, oprk)]


def captain_solution(df, oprk_weight=0):
    df = (
        df[df["Roster Position"] == "UTIL"]
        .drop_duplicates(subset=["Name"])
        .reset_index(drop=True)
    )
    if df.empty:
        sys.exit("No UTIL players in roster; cannot build Captain lineup.")
    fppg = df["AvgPointsPerGame"].to_list()
    sal = df["Salary"].to_list()
    oprk = df["OPRK"].to_list()
    adj = _oprk_adjusted(fppg, oprk, oprk_weight)
    I = range(len(df))

    m = _new_model()
    u = [m.add_var(var_type=BINARY) for _ in I]
    c = [m.add_var(var_type=BINARY) for _ in I]

    m.objective = xsum(adj[i] * u[i] for i in I) + xsum(1.5 * adj[i] * c[i] for i in I)

    m += xsum(sal[i] * u[i] + 1.5 * sal[i] * c[i] for i in I) <= SALARY_CAP
    m += xsum(u[i] for i in I) == 5
    m += xsum(c[i] for i in I) == 1
    for i in I:
        m += c[i] + u[i] <= 1

    # At least CAPTAIN_MIN_TEAMS teams: no single team may fill every slot.
    teams = df["TeamAbbrev"].to_list()
    if len(set(teams)) >= CAPTAIN_MIN_TEAMS:
        for t in set(teams):
            m += xsum(u[i] + c[i] for i in I if teams[i] == t) <= 6 - (CAPTAIN_MIN_TEAMS - 1)

    _solve(m)

    cpt_idx = _picked(c)
    util_idx = _picked(u)
    table = [
        ["Captain", df.at[i, "Name"], f"${1.5 * sal[i]:,.0f}", f"{1.5 * fppg[i]:.1f}"]
        for i in cpt_idx
    ] + [["Util", df.at[i, "Name"], f"${sal[i]:,}", f"{fppg[i]:.1f}"] for i in util_idx]
    total_sal = sum(1.5 * sal[i] for i in cpt_idx) + sum(sal[i] for i in util_idx)
    total_pts = sum(1.5 * fppg[i] for i in cpt_idx) + sum(fppg[i] for i in util_idx)
    table.append(
        ["", "TOTAL", f"${total_sal:,.0f} / ${SALARY_CAP:,}", f"{total_pts:.1f}"]
    )
    print(tabulate(table, headers=["Role", "Player", "Salary", "FPPG"]))

    lineup = [
        {
            "role": "Captain",
            "name": df.at[i, "Name"],
            "team": df.at[i, "TeamAbbrev"],
            "salary": int(1.5 * sal[i]),
            "projected_fppg": round(1.5 * fppg[i], 1),
            "game_date": df.at[i, "GameDate"],
        }
        for i in cpt_idx
    ] + [
        {
            "role": "Util",
            "name": df.at[i, "Name"],
            "team": df.at[i, "TeamAbbrev"],
            "salary": sal[i],
            "projected_fppg": round(fppg[i], 1),
            "game_date": df.at[i, "GameDate"],
        }
        for i in util_idx
    ]
    return lineup


def _has_position(position_str, pos):
    return pos in str(position_str).split("/")


def classic_solution(df, oprk_weight=0):
    df = df.drop_duplicates(subset=["Name"]).reset_index(drop=True)

    eligible = {
        pos: [i for i in range(len(df)) if _has_position(df.at[i, "Position"], pos)]
        for pos in POSITIONS
    }
    has_position = set().union(*eligible.values())
    if not has_position:
        sys.exit("No players with recognized positions; cannot build Classic lineup.")
    df = df.loc[sorted(has_position)].reset_index(drop=True)

    # Slot eligibility: player i may fill slot s if any of its positions is allowed there.
    eligible = {
        slot: [
            i
            for i in range(len(df))
            if any(_has_position(df.at[i, "Position"], pos) for pos in allowed)
        ]
        for slot, allowed in ROSTER_SLOTS.items()
    }

    for slot, members in eligible.items():
        if not members:
            sys.exit(
                f"No players eligible for roster slot {slot}; "
                "cannot build a valid Classic lineup."
            )

    fppg = df["AvgPointsPerGame"].to_list()
    sal = df["Salary"].to_list()
    oprk = df["OPRK"].to_list()
    adj = _oprk_adjusted(fppg, oprk, oprk_weight)
    I = range(len(df))
    SLOTS = list(ROSTER_SLOTS)

    m = _new_model()
    x = [m.add_var(var_type=BINARY) for _ in I]
    # y[i][s] = 1 if player i fills roster slot s.
    y = {
        (i, s): m.add_var(var_type=BINARY)
        for s in SLOTS
        for i in eligible[s]
    }

    m.objective = xsum(adj[i] * x[i] for i in I)

    m += xsum(sal[i] * x[i] for i in I) <= SALARY_CAP
    m += xsum(x[i] for i in I) == len(SLOTS)

    # Each slot is filled by exactly one player; each selected player fills exactly one slot.
    for s in SLOTS:
        m += xsum(y[i, s] for i in eligible[s]) == 1
    for i in I:
        m += xsum(y[i, s] for s in SLOTS if (i, s) in y) == x[i]

    # At least CLASSIC_MIN_GAMES games: no single game may fill every slot.
    games = df["GameId"].to_list() if "GameId" in df.columns else []
    game_ids = {g for g in games if g is not None and g == g}
    if len(game_ids) >= CLASSIC_MIN_GAMES:
        for g in game_ids:
            m += xsum(x[i] for i in I if games[i] == g) <= len(SLOTS) - (CLASSIC_MIN_GAMES - 1)

    _solve(m)

    idx = _picked(x)
    slot_of = {i: s for (i, s), v in y.items() if v.x >= 0.99}
    idx.sort(key=lambda i: SLOTS.index(slot_of[i]))
    table = [
        [slot_of[i], df.at[i, "Name"], f"${sal[i]:,}", f"{fppg[i]:.1f}"]
        for i in idx
    ]
    total_sal = sum(sal[i] for i in idx)
    total_pts = sum(fppg[i] for i in idx)
    table.append(
        ["", "TOTAL", f"${total_sal:,.0f} / ${SALARY_CAP:,}", f"{total_pts:.1f}"]
    )
    print(tabulate(table, headers=["Slot", "Player", "Salary", "FPPG"]))

    lineup = [
        {
            "role": slot_of[i],
            "name": df.at[i, "Name"],
            "team": df.at[i, "TeamAbbrev"],
            "salary": sal[i],
            "projected_fppg": round(fppg[i], 1),
            "game_date": df.at[i, "GameDate"],
        }
        for i in idx
    ]
    return lineup


# ── History tracking ────────────────────────────────────────────────────────

HISTORY_DIR = Path(__file__).resolve().parent
HISTORY_FILE = HISTORY_DIR / "history.csv"
HISTORY_COLUMNS = [
    "date",
    "draft_group",
    "oprk_weight",
    "role",
    "name",
    "team",
    "salary",
    "projected_fppg",
    "actual_fppg",
    "game_date",
    "league",
]


def _lobby_start(dg):
    """UTC start of a lobby draft group (its first game), or None."""
    try:  # e.g. "2026-12-02T05:00:00.0000000Z"; to the second is precise enough
        start = datetime.strptime((dg.get("StartDate") or "")[:19], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None
    return start.replace(tzinfo=timezone.utc)


def _record_today(oprk_weight=0.0, now=None):
    """Solve today's slates as the website shows them and save each to history.csv.

    GitHub Actions cannot fetch DraftKings player data (403), so this is how new
    lineups reach the History tab: run it before the day's first lock and commit
    history.csv; the hourly workflow fills in actual points after the games.
    Lineups must be recorded before lock: DraftKings later updates its averages
    and clears injury statuses, so past slates cannot be re-solved faithfully.

    Covers every single-game Showdown plus the main Classic slate whose first
    game is today (ET) and has not started. In-Game Showdowns are skipped: they
    score second-half stats only, which the review cannot measure. Re-running
    replaces a slate's saved lineup until its actual points are recorded.
    """
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(ET).date()
    lobby = _api_get(CONTESTS_URL)
    saved = 0
    for mode, dg in _slates_to_solve(lobby):
        dg_id, start = dg["DraftGroupId"], _lobby_start(dg)
        if dg.get("GameTypeId") in IN_GAME_SHOWDOWN_IDS or start is None or start.astimezone(ET).date() != today:
            continue
        if start <= now:
            print(f"Skipping draft group {dg_id} ({_draft_group_label(dg)}): already locked.")
            continue
        df, dg_id, game_date = fetch_roster(mode, dg_id, lobby_data=lobby)
        try:
            lineup = MODES[mode](df, oprk_weight=oprk_weight)
        except SystemExit as e:  # no feasible lineup for this slate
            print(f"Draft group {dg_id}: {e}")
            continue
        _save_lineup(lineup, dg_id, game_date, oprk_weight)
        saved += 1
    print(f"Saved {saved} lineup(s) for {today} to {HISTORY_FILE.name}.")
    return saved


def _save_lineup(lineup_rows, draft_group_id, game_date, oprk_weight):
    """Save lineup to history.csv, replacing any existing entry for the same draft_group.

    A DraftKings draft group identifies one slate, so it is the dedupe key on its
    own; keying on (date, draft_group) let the same slate be saved twice when the
    computed date differed between runs."""

    new_rows = [
        {
            "date": game_date,
            "draft_group": str(draft_group_id),
            "oprk_weight": float(oprk_weight),
            "role": row["role"],
            "name": row["name"],
            "team": row["team"],
            "salary": row["salary"],
            "projected_fppg": row["projected_fppg"],
            "actual_fppg": "",
            "game_date": row["game_date"],
            "league": "NBA",
        }
        for row in lineup_rows
    ]

    existing = []
    if HISTORY_FILE.exists():
        existing = pd.read_csv(HISTORY_FILE, dtype=str).fillna("").to_dict("records")

    if any(r["draft_group"] == str(draft_group_id) and r["actual_fppg"] for r in existing):
        print(f"Keeping reviewed lineup for draft group {draft_group_id}")
        return

    kept = [
        r
        for r in existing
        if r["draft_group"] != str(draft_group_id)
    ]
    replaced = len(existing) - len(kept)

    with open(HISTORY_FILE, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=HISTORY_COLUMNS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(kept + new_rows)

    action = "replaced" if replaced else "saved"
    print(f"Lineup {action} in {HISTORY_FILE}")


def _dk_fantasy_points(pts, fg3m, reb, ast, stl, blk, tov):
    fp = pts + 0.5 * fg3m + 1.25 * reb + 1.5 * ast + 2 * stl + 2 * blk - 0.5 * tov
    cats_over_10 = sum(1 for v in [pts, reb, ast, stl, blk] if v >= 10)
    if cats_over_10 >= 3:
        fp += 3
    elif cats_over_10 >= 2:
        fp += 1.5
    return fp


# DraftKings and ESPN use non-standard NBA team abbreviations in some cases;
# both are mapped to one code.
_DK_TO_NBA_TEAM = {
    "PHX": "PHX",
    "GS": "GSW",
    "SA": "SAS",
    "NY": "NYK",
    "NO": "NOP",
    "BKN": "BKN",
    "BK": "BKN",
    "UTAH": "UTA",  # ESPN
    "WSH": "WAS",   # ESPN
}

# ESPN's WNBA abbreviations -> DraftKings'.
_ESPN_TO_DK_WNBA_TEAM = {
    "NY": "NYL", "LA": "LAS", "LV": "LVA", "PHO": "PHX", "GS": "GSV", "POR": "PDX", "WSH": "WAS",
}


def _normalize_team(dk_abbrev):
    return _DK_TO_NBA_TEAM.get(dk_abbrev, dk_abbrev)


def _espn_team(abbrev, league):
    return _normalize_team(abbrev) if league == "NBA" else _ESPN_TO_DK_WNBA_TEAM.get(abbrev, abbrev)


def _nba_season_string(d):
    """Return the NBA season string for a given date (e.g. '2025-26' for Oct 2025 - Jun 2026)."""
    year = d.year if d.month >= 10 else d.year - 1
    return f"{year}-{(year + 1) % 100:02d}"


# stats.nba.com splits stats by season type; a date only has games in one of them.
# Tried in order until one returns data.
SEASON_TYPES = ["Regular Season", "PlayIn", "Playoffs", "Pre Season"]


def _fetch_nba_box_scores(game_date_str, league="NBA"):
    """Fetch player box scores for a given date via nba_api. Returns a dict: (name, team) -> actual_fppg."""
    from nba_api.stats.endpoints import LeagueDashPlayerStats

    d = date.fromisoformat(game_date_str)
    nba_date = d.strftime("%m/%d/%Y")
    season = str(d.year) if league == "WNBA" else _nba_season_string(d)

    results = {}
    df = None
    for season_type in SEASON_TYPES:
        try:
            stats = LeagueDashPlayerStats(
                date_from_nullable=nba_date,
                date_to_nullable=nba_date,
                per_mode_detailed="Totals",
                season=season,
                season_type_all_star=season_type,
                league_id_nullable="10" if league == "WNBA" else "00",
                timeout=5,
            )
            frame = stats.get_data_frames()[0]
        except Exception as e:
            print(f"  Error fetching {league} stats ({season_type}): {e}")
            return results
        if not frame.empty:
            df = frame
            break
    if df is None:
        return results

    for _, row in df.iterrows():
        name = row.get("PLAYER_NAME", "")
        team = row.get("TEAM_ABBREVIATION", "")
        fp = _dk_fantasy_points(
            row.get("PTS", 0),
            row.get("FG3M", 0),
            row.get("REB", 0),
            row.get("AST", 0),
            row.get("STL", 0),
            row.get("BLK", 0),
            row.get("TOV", 0),
        )
        results[(name, team)] = fp
    return results


class BoxScores(dict):
    """(name, team) -> DraftKings points from a date's final box scores, plus
    what the review needs to tell "did not play" from "no data":

    final_teams: teams whose complete final box score was read. A box score
        lists every player who dressed (bench players as DNP), so a player of
        such a team who is not in it was inactive and scored 0.
    games: the team pairs scheduled that date, to check a Showdown's date.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.final_teams = set()
        self.games = []


# A final box score listing at least this many players for a team is complete
# (teams dress at least 8).
MIN_PLAYERS_IN_FULL_BOX = 8


def _fetch_espn_box_scores(game_date_str, league):
    """Read only completed games; absent/malformed player stats stay pending."""
    base = f"https://site.api.espn.com/apis/site/v2/sports/basketball/{league.lower()}"
    scoreboard = _api_get(f"{base}/scoreboard?dates={game_date_str.replace('-', '')}")
    results = BoxScores()
    for event in scoreboard.get("events", []):
        competitors = (event.get("competitions") or [{}])[0].get("competitors", [])
        teams = {_espn_team(c["team"]["abbreviation"], league) for c in competitors if c.get("team")}
        if teams:
            results.games.append(frozenset(teams))
        if not event.get("status", {}).get("type", {}).get("completed"):
            continue
        try:
            summary = _api_get(f"{base}/summary?event={event['id']}")
        except (requests.RequestException, ValueError) as e:
            print(f"  Could not load final box score {event['id']}: {e}")
            continue
        competitions = summary.get("header", {}).get("competitions", [])
        if not competitions or not competitions[0].get("status", {}).get("type", {}).get("completed"):
            continue
        for team_data in summary.get("boxscore", {}).get("players", []):
            team = _espn_team(team_data["team"]["abbreviation"], league)
            listed = 0
            for section in team_data.get("statistics", []):
                labels = section.get("labels", [])
                for player in section.get("athletes", []):
                    name = player["athlete"]["displayName"]
                    listed += 1
                    if player.get("didNotPlay"):
                        results[(name, team)] = 0.0
                        continue
                    stats = dict(zip(labels, player.get("stats", [])))
                    try:
                        results[(name, team)] = _dk_fantasy_points(
                            float(stats["PTS"]), float(stats["3PT"].split("-")[0]),
                            float(stats["REB"]), float(stats["AST"]),
                            float(stats["STL"]), float(stats["BLK"]), float(stats["TO"]),
                        )
                    except (KeyError, ValueError):
                        # Missing data is not a zero score or evidence of a DNP.
                        continue
            if listed >= MIN_PLAYERS_IN_FULL_BOX:
                results.final_teams.add(team)
    return results


def _fetch_box_scores(game_date_str, league="NBA"):
    if league not in {"NBA", "WNBA"}:
        raise ValueError(f"Unsupported history league: {league}")
    if game_date_str > datetime.now(ET).date().isoformat():
        return {}
    try:
        return _fetch_espn_box_scores(game_date_str, league)
    except (requests.RequestException, ValueError) as e:
        print(f"  ESPN unavailable for {league} {game_date_str}: {e}")
        # NBA Stats is a fallback for past dates only: today's totals may be live.
        if game_date_str < datetime.now(ET).date().isoformat():
            return _fetch_nba_box_scores(game_date_str, league)
        return {}


def _normalize_name(name):
    """Strip diacritical marks so 'Nikola Jokić' matches 'Nikola Jokic'."""
    return "".join(
        c for c in unicodedata.normalize("NFD", name)
        if unicodedata.category(c) != "Mn"
    )


_NAME_SUFFIXES = {"jr", "sr", "ii", "iii", "iv"}


def _name_words(name):
    """A name as comparable words: no accents, case, punctuation or suffix, so
    'P.J. Washington' and 'PJ Washington' are both ['pj', 'washington'], and
    'Jaren Jackson Jr.' is ['jaren', 'jackson']. Hyphenated parts are split."""
    words = re.split(r"[\s\-]+", _normalize_name(name).lower())
    words = ["".join(ch for ch in w if ch.isalnum()) for w in words]
    return [w for w in words if w and w not in _NAME_SUFFIXES]


def _first_names_compatible(a, b):
    """'nic'/'nicolas', 'herb'/'herbert' (one is a prefix of the other), or a
    two-letter initials name such as 'ej'/'elijah'."""
    if a.startswith(b) or b.startswith(a):
        return True
    return (len(a) == 2 or len(b) == 2) and a[0] == b[0]


def _match_player(box, name, team):
    """(points, how) for one history row from a date's box scores; points is
    None when the row has to stay pending.

    In order: the same name (as _name_words) on the player's team; the same
    name on exactly one team (a trade can leave an old team on the row); on the
    player's team, the only player with the same last name and a compatible
    first name ('Nic Claxton' / 'Nicolas Claxton'). If none, and the team's
    complete final box score was read, the player did not play: 0 points. Two
    possible teammates, or no complete box score, leave the row pending.
    """
    words = _name_words(name)
    same = [(t, fp) for (n, t), fp in box.items() if _name_words(n) == words]
    on_team = [fp for t, fp in same if t == team]
    if on_team:
        return on_team[0], "matched"
    if len(same) == 1:
        return same[0][1], "matched"
    if len(words) >= 2:
        last_name = [(n, fp) for (n, t), fp in box.items()
                     if t == team and len(w := _name_words(n)) >= 2 and w[-1] == words[-1]]
        close = [(n, fp) for n, fp in last_name if _first_names_compatible(_name_words(n)[0], words[0])]
        if len(close) == 1:
            return close[0][1], f"matched as {close[0][0]}"
        if last_name:
            return None, f"possible matches on {team}: {', '.join(n for n, _ in last_name)}"
    if team in getattr(box, "final_teams", ()):
        return 0.0, "did not play"
    return None, None


def _review():
    """Fetch actual scores for all pending dates in history.csv."""
    if not HISTORY_FILE.exists():
        sys.exit(f"No history file found at {HISTORY_FILE}")

    df = pd.read_csv(HISTORY_FILE, dtype=str).fillna("")
    if "league" not in df:
        df["league"] = "NBA"
    df["league"] = df["league"].replace("", "NBA")
    pending_mask = df["actual_fppg"] == ""
    if not pending_mask.any():
        print("No pending lineups to review.")
        return

    # Group pending entries by their per-player game_date (fall back to the
    # lineup date for legacy rows without one).
    pending_idx = df.index[pending_mask]
    row_date = df["game_date"].where(df["game_date"] != "", df["date"])
    row_keys = {idx: (df.at[idx, "league"], row_date[idx]) for idx in pending_idx}
    unique_dates = sorted({key for key in row_keys.values() if key[1]})

    # A team abbreviation can occur in both leagues on the same date.
    box_cache = {}       # (league, game_date) -> BoxScores (or a plain dict from NBA Stats)
    for league, gd in unique_dates:
        print(f"Fetching {league} actual scores for {gd} ...")
        box = _fetch_box_scores(gd, league)
        box_cache[(league, gd)] = box
        if not box:
            print("  No final box score data available; leaving scores pending.")

    def team_of(idx):
        team = df.at[idx, "team"]
        return _normalize_team(team) if df.at[idx, "league"] == "NBA" else team

    # A Showdown is one game. If its two teams did not play each other on the
    # recorded date, the date is wrong: score nothing from another game.
    wrong_date = set()
    for dg, rows in df.groupby("draft_group").groups.items():
        if not pending_mask[rows].any() or not df.loc[rows, "role"].isin(["Captain", "Util"]).all():
            continue
        teams = {team_of(i) for i in rows}
        first_pending = rows[pending_mask[rows].to_numpy()][0]
        games = getattr(box_cache.get(row_keys[first_pending]), "games", None)
        if games and len(teams) == 2 and not any(teams <= g for g in games):
            print(f"  Draft group {dg}: {' and '.join(sorted(teams))} did not play each other on "
                  f"{row_date[rows[0]]}; left pending (the recorded date looks wrong).")
            wrong_date.add(dg)

    matched_total, deferred_total = 0, 0
    for idx in pending_idx:
        league, gd = row_keys[idx]
        box = box_cache.get((league, gd), {})
        if not box or df.at[idx, "draft_group"] in wrong_date:
            deferred_total += 1
            continue
        name, team, role = df.at[idx, "name"], team_of(idx), df.at[idx, "role"]
        fp, how = _match_player(box, name, team)
        if fp is not None:
            if role == "Captain":
                fp *= 1.5
            df.at[idx, "actual_fppg"] = f"{fp:.1f}"
            matched_total += 1
            if how != "matched":
                print(f"  {name} ({team}): {how}" + (f" (not in {team}'s final box score for {gd})"
                                                     if how == "did not play" else "") + f" -> {fp:.1f}")
        else:
            print(f"  {name} ({team}): no matching final player stats for {gd}"
                  + (f"; {how}" if how else "") + "; left pending.")
            deferred_total += 1
    print(
        f"  Updated {matched_total} players. "
        f"{deferred_total} left pending."
    )

    df.to_csv(HISTORY_FILE, index=False, lineterminator="\n")

    # Print per-date review tables.
    for target_date_str in sorted(df.loc[df["actual_fppg"] != "", "date"].unique()):
        filled = df[(df["date"] == target_date_str) & (df["actual_fppg"] != "")]
        if not filled.empty:
            print(f"\n── {target_date_str} ──")
            _print_review_table(filled)


def _print_review_table(df):
    table = []
    for _, row in df.iterrows():
        projected = float(row["projected_fppg"]) if row["projected_fppg"] else 0
        actual = float(row["actual_fppg"]) if row["actual_fppg"] else 0
        delta = actual - projected
        table.append(
            [
                row["role"],
                row["name"],
                f"{projected:.1f}",
                f"{actual:.1f}",
                f"{delta:+.1f}",
            ]
        )
    projected_total = sum(
        float(r["projected_fppg"]) for _, r in df.iterrows() if r["projected_fppg"]
    )
    actual_total = sum(
        float(r["actual_fppg"]) for _, r in df.iterrows() if r["actual_fppg"]
    )
    table.append(
        [
            "",
            "TOTAL",
            f"{projected_total:.1f}",
            f"{actual_total:.1f}",
            f"{actual_total - projected_total:+.1f}",
        ]
    )
    print(tabulate(table, headers=["Role", "Player", "Projected", "Actual", "Delta"]))


def _show_stats():
    """Print accuracy summary from history.csv."""
    if not HISTORY_FILE.exists():
        sys.exit(f"No history file found at {HISTORY_FILE}")

    df = pd.read_csv(HISTORY_FILE, dtype=str).fillna("")
    reviewed = df[df["actual_fppg"] != ""]
    if reviewed.empty:
        print("No reviewed lineups yet. Run --review after games finish.")
        return

    reviewed = reviewed.copy()
    reviewed["projected_fppg"] = reviewed["projected_fppg"].astype(float)
    reviewed["actual_fppg"] = reviewed["actual_fppg"].astype(float)

    groups = reviewed.groupby(["date", "draft_group"])
    table = []
    total_projected, total_actual, n_lineups = 0, 0, 0
    abs_errors = []
    for (d, dg), grp in groups:
        proj = grp["projected_fppg"].sum()
        act = grp["actual_fppg"].sum()
        delta = act - proj
        pct = (act / proj * 100) if proj > 0 else 0
        table.append(
            [d, dg, f"{proj:.1f}", f"{act:.1f}", f"{delta:+.1f}", f"{pct:.0f}%"]
        )
        total_projected += proj
        total_actual += act
        abs_errors.append(abs(delta))
        n_lineups += 1

    print(
        tabulate(
            table,
            headers=["Date", "Draft Group", "Projected", "Actual", "Delta", "Accuracy"],
        )
    )
    if n_lineups > 0:
        avg_pct = total_actual / total_projected * 100 if total_projected > 0 else 0
        mae = sum(abs_errors) / n_lineups
        print(
            f"\n{n_lineups} lineup(s) tracked  |  "
            f"Avg accuracy: {avg_pct:.0f}%  |  "
            f"Mean absolute error: {mae:.1f} pts"
        )


# ── CLI ─────────────────────────────────────────────────────────────────────

MODES = {
    "Captain": captain_solution,
    "Classic": classic_solution,
}


def main():
    parser = argparse.ArgumentParser(description="DraftKings lineup optimizer")
    parser.add_argument(
        "--mode",
        required=False,
        choices=list(MODES),
        help="Contest mode: Captain or Classic (auto from available games if omitted)",
    )
    parser.add_argument(
        "--draft-group",
        type=int,
        default=None,
        help="Draft group ID (auto-selected if omitted)",
    )
    parser.add_argument(
        "--players-out", nargs="+", default=[], help="Players to exclude"
    )
    parser.add_argument(
        "--oprk-weight",
        type=float,
        default=0,
        help="OPRK matchup weight (0 to disable, default 0)",
    )
    parser.add_argument(
        "--list-draft-groups",
        action="store_true",
        help="Fetch lobby and list all NBA draft groups with GameTypeId (debug)",
    )
    parser.add_argument(
        "--review",
        action="store_true",
        help="Fetch actual scores for all pending dates in history",
    )
    parser.add_argument(
        "--stats",
        action="store_true",
        help="Print accuracy summary from lineup history",
    )
    parser.add_argument(
        "--record",
        action="store_true",
        help="Solve today's open slates as the website shows them and save each to "
             "history.csv (run before the first lock, then commit history.csv)",
    )
    args = parser.parse_args()

    if args.stats:
        _show_stats()
        return

    if args.record:
        _record_today(args.oprk_weight)
        return

    if args.review:
        _review()
        return

    if args.list_draft_groups:
        data = _api_get(CONTESTS_URL)
        dgs = data.get("DraftGroups", [])
        print(f"NBA draft groups ({len(dgs)} total):\n")
        for dg in sorted(
            dgs, key=lambda x: (x.get("GameTypeId", 0), -x.get("GameCount", 0))
        ):
            dg_id = dg.get("DraftGroupId")
            label = _draft_group_label(dg)
            try:
                draftables = _api_get(DRAFTABLES_URL.format(group_id=dg_id))
                teams = _teams_from_draftables(
                    draftables.get("draftables", []), draftables.get("competitions")
                )
            except Exception:
                teams = None
            teams_part = f"  {teams}" if teams else ""
            print(f"  {dg_id}  {label}{teams_part}")
        return

    lobby_data = None
    if args.draft_group is not None:
        data = _api_get(CONTESTS_URL)
        lobby_data = data
        detected_mode = _mode_for_draft_group(data, args.draft_group)
        if detected_mode is None:
            sys.exit(
                f"Draft group {args.draft_group} not found in today's lobby "
                "or has an unsupported game type."
            )
        if args.mode is not None and args.mode != detected_mode:
            sys.exit(
                f"--mode {args.mode} conflicts with draft group {args.draft_group} "
                f"which is {detected_mode}."
            )
        if args.mode is None:
            args.mode = detected_mode
            print(
                f"Auto-detected mode: {args.mode} (from draft group {args.draft_group})"
            )
    elif args.mode is None:
        data = _api_get(CONTESTS_URL)
        args.mode = _choose_mode_from_lobby(data)
        if args.mode is None:
            sys.exit("No NBA Captain or Classic draft groups found for today.")
        print(f"Auto-selected mode: {args.mode} (from available games)")
        lobby_data = data

    draft_group_id = args.draft_group
    df, draft_group_id, game_date = fetch_roster(
        args.mode, draft_group_id, lobby_data=lobby_data
    )
    if args.players_out:
        df = df[~df["Name"].isin(args.players_out)].reset_index(drop=True)

    lineup = MODES[args.mode](df, oprk_weight=args.oprk_weight)

    if lineup:
        _save_lineup(lineup, draft_group_id, game_date, args.oprk_weight)


if __name__ == "__main__":
    main()
