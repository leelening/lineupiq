# LineupIQ

DraftKings NBA lineup optimizer that finds the salary-cap-optimal roster using mixed-integer programming.

Supports **Captain (Showdown)** and **Classic** contest modes. Player data is fetched live from the DraftKings API.

## Setup

Requires Python 3.12+. Uses [Gurobi](https://www.gurobi.com/) when available (free academic license), otherwise falls back to the bundled CBC solver.

```bash
uv sync
```

Dependencies (`pandas`, `python-mip`, `tabulate`, `requests`, `nba_api`) are declared in `pyproject.toml` and installed automatically.

## Usage

### Auto-detect mode and optimize

```bash
uv run main.py
```

When `--mode` is omitted, the tool fetches the DraftKings lobby and picks a mode automatically: **Captain** if any Showdown slates exist, otherwise **Classic**.

### Specify a mode

```bash
# Captain (Showdown) mode — 1 CPT + 5 UTIL, $50k cap
uv run main.py --mode Captain

# Classic NBA mode — 8 players with position constraints, $50k cap
uv run main.py --mode Classic
```

The tool auto-selects a slate: for Captain it prefers single-game Showdown, for Classic it picks the largest slate. A direct DraftKings lobby link is printed for the selected slate. To pick a different draft group:

```bash
uv run main.py --mode Classic --draft-group 12345
```

### Exclude specific players

```bash
uv run main.py --mode Captain --players-out "LeBron James" "Stephen Curry"
```

### Weight projections by matchup

```bash
uv run main.py --oprk-weight 0.1
```

Scales each player's FPPG by DraftKings' Opponent Rank (OPRK): easier matchups get a boost, tougher ones a penalty. Default `0` (off).

### Review results and track accuracy

Every optimized lineup is saved to `history.csv`. After the games finish:

```bash
uv run main.py --record   # before the first lock: save today's slates as the website shows them
uv run main.py --review   # fetch final box scores for pending lineups
uv run main.py --stats    # projected vs. actual summary across all reviewed lineups
```

Review uses completed ESPN box scores, with NBA Stats (`nba_api`) as a fallback for past dates when ESPN is unavailable. Requests have timeouts. Names are compared without case, accents, punctuation or suffixes ("PJ" = "P.J.", "Jr." ignored), and within a team a unique same-last-name player with a compatible first name also matches ("Nic"/"Nicolas"). A player scores zero only on evidence: an explicit DNP, or absence from the complete final box score of their team's game (inactive players are not listed). Anything else, such as two possible teammates or no complete box score, stays pending. A Showdown whose two teams did not play each other on the recorded date is not scored. Reviewed lineups are preserved when the same slate is selected again.

New lineups exclude WNBA contests, which DraftKings sometimes includes in its NBA lobby with NBA sport metadata. The 11 WNBA lineups already saved in September 2026 are retained, labeled with `league=WNBA`, and reviewed against WNBA scores. Their 66 missing player scores were backfilled from ESPN final box scores on October 2, 2026; the existing NBA scores and all original projections were preserved.

Run the regression suite with `uv run python -m unittest discover -s tests -v`.

### List available draft groups (debug)

```bash
uv run main.py --list-draft-groups
```

Prints all NBA draft groups with their GameTypeId and game count.

## Website

The site solves **every single-game NBA Showdown** plus **each day's main (largest) Classic slate**, live in the visitor's browser. Each slate shows when it locks; locked slates collapse to the bottom. An In-Game Showdown is shown only once its game's pre-game Showdown has locked (it is then the only open contest for that game), and a slate that fails to solve does not block the others. Players who won't play are left out: DraftKings statuses OUT, O, D (doubtful), SUSP, NA, IR and INJ, players DraftKings has disabled, and players whose game is postponed or cancelled. Questionable (Q) and game-time-decision (GTD) players are left out by default; any other status counts as available. Visitors can lock or remove players in any lineup and keep Q/GTD players in the pool; the slate re-solves instantly, and these choices are remembered in their browser. Each card also lists the players that were left out. See [Website (GitHub Pages)](#website-github-pages) for how it is built.

## Contest Modes

### Captain (Showdown)

Pick 6 players from a single-game pool:

- 1 **Captain** — earns 1.5x fantasy points, costs 1.5x salary
- 5 **UTIL** — standard points and salary
- Salary cap: **$50,000**
- A player cannot fill both Captain and UTIL
- Lineup must include players from both teams

### Classic NBA

Fill 8 roster slots, each with exactly one eligible player:

| Slot | Eligible positions |
|------|--------------------|
| PG   | PG                 |
| SG   | SG                 |
| SF   | SF                 |
| PF   | PF                 |
| C    | C                  |
| G    | PG, SG             |
| F    | SF, PF             |
| UTIL | any                |

- Salary cap: **$50,000**
- Dual-position players (e.g. PG/SG) are eligible for all listed positions
- Lineup must include players from at least 2 different games

## How It Works

Both modes are formulated as binary integer programs and solved via `python-mip` (Gurobi when installed, CBC otherwise):

- **Decision variables**: binary (0/1) — whether each player is selected
- **Objective**: maximize total projected fantasy points (FPPG)
- **Constraints**: salary cap, player count, roster-slot assignment (Classic), mutual exclusion and 2-team minimum (Captain), 2-game minimum (Classic)

The solver finds a provably optimal lineup in under a second. The website runs the same models in the browser (`site/optimizer.js`, solved with [HiGHS](https://highs.dev/) compiled to WebAssembly); shared test fixtures pin both implementations to the same optimal totals.

## Website (GitHub Pages)

Today's optimal lineup is published at **https://leelening.github.io/lineupiq/**.

Lineups are solved **in the visitor's browser**. Since 2026-10-30 DraftKings answers 403 to player (draftables) requests from GitHub Actions, but its draftables API allows cross-origin reads from browsers, while the lobby still works from Actions. So the work is split:

- **GitHub Actions** (`.github/workflows/pages.yml`) runs `site/build.py` four times a day (about 10 am, 3 pm and 6 pm ET, plus 2 am ET to score the night's games), on every push to `main`, and on demand via *Actions → Build & deploy LineupIQ site → Run workflow* (optionally with a mode / draft group). It records today's lineups (`--record`), fills in actual FPPG for pending past lineups (`--review`, using final ESPN box scores with an NBA Stats fallback), commits `history.csv` back to `main` if it changed, reads the DraftKings lobby, and deploys `site/index.html` and `site/optimizer.js` with `data/slates.json` (the open slates, with start times) and `data/history.json` (the **History** tab). The [HiGHS](https://highs.dev/) solver is copied from the npm package (pinned in `package-lock.json`) into the site's `vendor/`, so the page loads nothing from third-party CDNs. If the lobby cannot be read, the site still deploys and the run then fails so it gets noticed.
- **The page** fetches each slate's players straight from DraftKings (with timeouts) and solves it with `site/optimizer.js`, a port of `main.py`'s models. Each slate's card fills in as soon as it is solved, and the lineups reflect injury status at the moment the page is opened.

Each build also runs `uv run main.py --record` to add the day's lineups to the History tab (you can run it yourself before that day's first lock and commit `history.csv`). A slate is recorded only if a build runs before it locks, and GitHub often delays or drops scheduled runs, so a day can be missed. The command solves today's open slates as the website shows them (each single-game Showdown plus the main Classic slate; not In-Game Showdowns, which score second-half stats only) and saves each one. The scheduled workflow then fills in the actual points. Past slates cannot be recorded after the fact: once games are played, DraftKings updates its averages and clears injury statuses, so re-solving them would build in hindsight. The page footer shows the optimizer version, derived from git as `<pyproject version>.<commits touching main.py or site/optimizer.js>+<sha>`.

One-time setup: in the repo go to **Settings → Pages** and set *Source* to **GitHub Actions**.

To preview locally (open it in a regular browser; DraftKings blocks headless ones):

```bash
npm ci && uv run site/build.py --out _site && mkdir -p _site/vendor \
  && cp node_modules/highs/build/highs.mjs node_modules/highs/build/highs.wasm _site/vendor/ \
  && cp site/index.html site/optimizer.js _site/ && python -m http.server -d _site 8000
```

Tests: `uv run python -m unittest discover -s tests` (Python) and `npm ci && npm test` (browser optimizer).

## Project Structure

```
main.py              Optimizer (API client, solvers, history/review, CLI)
history.csv          Saved lineups with projected and actual FPPG
site/                GitHub Pages site (build.py, index.html, optimizer.js)
tests/               Python and JS tests, with shared fixtures
.github/workflows/   Pages build & deploy workflow
pyproject.toml       Dependencies and project metadata
```

## License

MIT — see [LICENSE](LICENSE). For entertainment only; projections are DraftKings FPPG averages, not guarantees.
