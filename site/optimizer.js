// LineupIQ optimizer for the browser: a port of the Classic and Captain models
// in main.py, solved with HiGHS compiled to WebAssembly. Pure functions; the
// caller passes in a loaded HiGHS instance, so the page and the Node tests
// (tests/optimizer.test.js) share this file.

export const SALARY_CAP = 50_000;
const POSITIONS = ["PG", "SG", "SF", "PF", "C"];
// Classic roster: 8 named slots, each filled by exactly one eligible player.
export const ROSTER_SLOTS = {
  PG: ["PG"], SG: ["SG"], SF: ["SF"], PF: ["PF"], C: ["C"],
  G: ["PG", "SG"], F: ["SF", "PF"], UTIL: POSITIONS,
};
// Classic lineups need players from at least 2 games; Showdown from 2 teams.
const CLASSIC_MIN_GAMES = 2;
const CAPTAIN_MIN_TEAMS = 2;
// DraftKings statuses that mean the player will not play, plus DISABLED
// (DraftKings disabled the player) and POSTPONED (their game was postponed or
// cancelled). Same lists as OUT_STATUSES / QUESTIONABLE_STATUSES in main.py.
const OUT_STATUSES = new Set(["OUT", "O", "D", "SUSP", "NA", "IR", "INJ", "DISABLED", "POSTPONED"]);
// Questionable / game-time decision: left out unless includeQuestionable.
const QUESTIONABLE_STATUSES = new Set(["Q", "GTD"]);
// Any other status ("None" = healthy, or e.g. probable) counts as available.
const DEAD_GAME = /postpon|cancel|suspend/i;
// Showdowns of the same teams starting this close together cover one game: a
// late tip's second-half In-Game Showdown opens after midnight ET.
const SAME_GAME_WINDOW_MS = 12 * 60 * 60 * 1000;

export const draftablesUrl = id =>
  `https://api.draftkings.com/draftgroups/v1/draftgroups/${id}/draftables`;

/** The slate has no feasible lineup (main.py signals this with sys.exit). */
export class NoLineupError extends Error {}

// ── Parsing DraftKings draftables ──────────────────────────────────────────

/** "2026-12-02T05:00:00.0000000Z" -> Date. DraftKings sends 7 fractional
 * digits, which Date.parse does not reliably accept, so parse to the second. */
export function parseUtc(s) {
  const m = /^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})/.exec(s || "");
  const d = m ? new Date(m[1] + "Z") : null;
  return d && !isNaN(d) ? d : null;
}

const ET_DATE = new Intl.DateTimeFormat("en-CA", {
  timeZone: "America/New_York", year: "numeric", month: "2-digit", day: "2-digit",
});
const etDate = d => ET_DATE.format(d); // YYYY-MM-DD

/** competitionId -> game date (ET), plus the most common date as a fallback. */
function competitionDates(data) {
  const compDates = new Map(), counts = new Map();
  for (const c of data.competitions || []) {
    const start = parseUtc(c.startTime);
    if (!start) continue;
    const d = etDate(start);
    if (c.competitionId != null) compDates.set(c.competitionId, d);
    counts.set(d, (counts.get(d) || 0) + 1);
  }
  let fallback = null, best = 0;
  for (const [d, n] of counts) if (n > best) [fallback, best] = [d, n];
  return { compDates, fallback: fallback || etDate(new Date()) };
}

const toNumber = v => (Number.isFinite(Number(v)) ? Number(v) : 0);

// A draftable's game id: DraftKings nests it as p.competition.competitionId;
// a top-level competitionId is accepted as a fallback.
const competitionId = p => p.competition?.competitionId ?? p.competitionId ?? null;

function extractFppg(attrs, fppgId) {
  if (fppgId != null) {
    const a = attrs.find(a => a.id === fppgId);
    return a ? toNumber(a.value ?? 0) : 0;
  }
  for (const a of attrs) {
    if (a.sortValue != null && Number.isFinite(Number(a.sortValue))) return Number(a.sortValue);
  }
  return 0;
}

const firstByName = rows => {
  const seen = new Set();
  return rows.filter(r => !seen.has(r.name) && seen.add(r.name));
};

/** Player entries from a draftables response, minus players who won't play
 * and (unless includeQuestionable) questionable ones; `excluded` lists who
 * was left out. */
export function parsePlayers(data, mode, { includeQuestionable = false } = {}) {
  const leaveOut = includeQuestionable ? OUT_STATUSES : new Set([...OUT_STATUSES, ...QUESTIONABLE_STATUSES]);
  const deadGames = new Set((data.competitions || [])
    .filter(c => DEAD_GAME.test(c.competitionState || "")).map(c => c.competitionId));
  const draftables = data.draftables || [];
  const fppgId = (data.draftStats || []).find(s => String(s.abbr || "").toUpperCase() === "FPPG")?.id ?? null;
  const { compDates, fallback } = competitionDates(data);

  // Showdown lists each player twice: CPT (1.5x salary) and UTIL (base salary).
  const minSalary = new Map();
  if (mode === "Captain") {
    for (const p of draftables) {
      const name = p.displayName ?? "", sal = p.salary ?? 0;
      if (!minSalary.has(name) || sal < minSalary.get(name)) minSalary.set(name, sal);
    }
  }
  const all = draftables.map(p => {
    const name = p.displayName ?? "", salary = p.salary ?? 0;
    return {
      name, salary,
      position: p.position ?? "",
      fppg: extractFppg(p.draftStatAttributes || [], fppgId),
      rosterPosition: minSalary.size && salary > (minSalary.get(name) ?? salary) ? "CPT" : "UTIL",
      team: p.teamAbbreviation ?? "",
      status: p.isDisabled ? "DISABLED" : deadGames.has(competitionId(p)) ? "POSTPONED" : (p.status || "None"),
      gameDate: compDates.get(competitionId(p)) ?? fallback,
      gameId: competitionId(p),
    };
  });
  const players = all.filter(p => !leaveOut.has(p.status));
  const excluded = firstByName(all.filter(p => leaveOut.has(p.status)))
    .sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : 0))
    .map(({ name, team, status }) => ({ name, team, status }));
  const log = excluded.map(p => `  Excluding ${p.name} (${p.status})`);
  for (const status of [...new Set(players.map(p => p.status))].filter(s => s !== "None").sort()) {
    if (!QUESTIONABLE_STATUSES.has(status)) log.push(`  Note: status '${status}' counts as available`);
  }
  log.push(`Loaded ${players.length} player entries (${all.length - players.length} excluded).`);
  return { players, gameDate: fallback, log, excluded, competitions: data.competitions || [] };
}

/** The game's own name for a single game ('LAL @ HOU', away @ home), else 'ATL, BOS, ...'. */
function teamsLabel(players, competitions = []) {
  const names = competitions.map(c => c.name).filter(Boolean);
  if (names.length === 1 && names[0].includes(" @ ")) return names[0];
  const abbrevs = [...new Set(players.map(p => p.team).filter(Boolean))].sort();
  if (!abbrevs.length) return null;
  return abbrevs.length === 2 ? `${abbrevs[0]} @ ${abbrevs[1]}` : abbrevs.join(", ");
}

/** Python's round(x, 1): nearest by exact value, exact ties to even. */
export function round1(x) {
  const tie = Number.isInteger(x * 4) && Math.abs((x * 10) % 1) === 0.5;
  return tie ? (2 * Math.round((x * 10) / 2)) / 10 : Number(x.toFixed(1));
}

// ── Models (CPLEX LP text for HiGHS) ───────────────────────────────────────

const fmt = v => String(Math.round(v * 1e6) / 1e6);
const terms = ts =>
  ts.map(([c, v], k) => `${k && k % 8 === 0 ? "\n  " : ""}${c < 0 ? "-" : "+"} ${fmt(Math.abs(c))} ${v}`).join(" ");

function lpText(objective, constraints, binaries) {
  const rows = [];
  for (let k = 0; k < binaries.length; k += 12) rows.push(" " + binaries.slice(k, k + 12).join(" "));
  return [
    "Maximize", ` obj: ${terms(objective)}`,
    "Subject To", ...constraints.map(([name, ts, op, rhs]) => ` ${name}: ${terms(ts)} ${op} ${fmt(rhs)}`),
    "Binary", ...rows,
    "End",
  ].join("\n");
}

/** Solve and return a predicate telling whether a binary variable is set. */
function run(highs, lp) {
  const r = highs.solve(lp, { output_flag: false });
  if (r.Status !== "Optimal") throw new NoLineupError(`No feasible lineup found (status: ${r.Status}).`);
  return name => (r.Columns[name]?.Primal ?? 0) > 0.5;
}

/** Showdown: 1 Captain (1.5x salary and points) + 5 Util, $50k cap.
 * `lock` names must be in the lineup (either role); `exclude` names are left out. */
export function captainLineup(highs, players, { lock = [], exclude = [] } = {}) {
  const out = new Set(exclude), locked = new Set(lock);
  const pool = firstByName(players.filter(p => p.rosterPosition === "UTIL" && !out.has(p.name)));
  if (!pool.length) throw new NoLineupError("No UTIL players in roster; cannot build Captain lineup.");
  const I = pool.map((_, i) => i);
  const both = i => [[1, `u${i}`], [1, `c${i}`]];
  const constraints = [
    ["cap", I.flatMap(i => [[pool[i].salary, `u${i}`], [1.5 * pool[i].salary, `c${i}`]]), "<=", SALARY_CAP],
    ["nutil", I.map(i => [1, `u${i}`]), "=", 5],
    ["ncpt", I.map(i => [1, `c${i}`]), "=", 1],
    ...I.map(i => [`one${i}`, both(i), "<=", 1]),
    ...I.filter(i => locked.has(pool[i].name)).map(i => [`lock${i}`, both(i), "=", 1]),
  ];
  // At least CAPTAIN_MIN_TEAMS teams: no single team may fill every slot.
  const teams = [...new Set(pool.map(p => p.team))];
  if (teams.length >= CAPTAIN_MIN_TEAMS) {
    teams.forEach((t, k) => constraints.push(
      [`team${k}`, I.filter(i => pool[i].team === t).flatMap(both), "<=", 6 - (CAPTAIN_MIN_TEAMS - 1)]));
  }
  const picked = run(highs, lpText(
    I.flatMap(i => [[pool[i].fppg, `u${i}`], [1.5 * pool[i].fppg, `c${i}`]]),
    constraints,
    I.flatMap(i => [`u${i}`, `c${i}`]),
  ));
  const row = (p, role, k) => ({
    role, name: p.name, team: p.team, salary: Math.trunc(k * p.salary),
    projected_fppg: round1(k * p.fppg), game_date: p.gameDate, status: p.status,
  });
  return [
    ...I.filter(i => picked(`c${i}`)).map(i => row(pool[i], "Captain", 1.5)),
    ...I.filter(i => picked(`u${i}`)).map(i => row(pool[i], "Util", 1)),
  ];
}

const hasPosition = (positions, pos) => String(positions).split("/").includes(pos);

/** Classic: PG, SG, SF, PF, C, G, F, UTIL under a $50k cap, 2+ games.
 * `lock` names must be in the lineup; `exclude` names are left out. */
export function classicLineup(highs, players, { lock = [], exclude = [] } = {}) {
  const out = new Set(exclude), locked = new Set(lock);
  const pool = firstByName(players.filter(p => !out.has(p.name)))
    .filter(p => POSITIONS.some(pos => hasPosition(p.position, pos)));
  if (!pool.length) throw new NoLineupError("No players with recognized positions; cannot build Classic lineup.");
  const SLOTS = Object.keys(ROSTER_SLOTS);
  const I = pool.map((_, i) => i);
  const slotsOf = I.map(i => SLOTS.filter(s => ROSTER_SLOTS[s].some(pos => hasPosition(pool[i].position, pos))));
  for (const s of SLOTS) {
    if (!I.some(i => slotsOf[i].includes(s))) {
      throw new NoLineupError(`No players eligible for roster slot ${s}; cannot build a valid Classic lineup.`);
    }
  }
  const y = (i, s) => `y${i}_${s}`;
  const constraints = [
    ["cap", I.map(i => [pool[i].salary, `x${i}`]), "<=", SALARY_CAP],
    ["count", I.map(i => [1, `x${i}`]), "=", SLOTS.length],
    // Each slot is filled by exactly one player; each picked player fills one slot.
    ...SLOTS.map(s => [`slot_${s}`, I.filter(i => slotsOf[i].includes(s)).map(i => [1, y(i, s)]), "=", 1]),
    ...I.map(i => [`link${i}`, [...slotsOf[i].map(s => [1, y(i, s)]), [-1, `x${i}`]], "=", 0]),
    ...I.filter(i => locked.has(pool[i].name)).map(i => [`lock${i}`, [[1, `x${i}`]], "=", 1]),
  ];
  // At least CLASSIC_MIN_GAMES games: no single game may fill every slot.
  const games = [...new Set(pool.map(p => p.gameId).filter(g => g != null))];
  if (games.length >= CLASSIC_MIN_GAMES) {
    games.forEach((g, k) => constraints.push(
      [`game${k}`, I.filter(i => pool[i].gameId === g).map(i => [1, `x${i}`]), "<=", SLOTS.length - (CLASSIC_MIN_GAMES - 1)]));
  }
  const picked = run(highs, lpText(
    I.map(i => [pool[i].fppg, `x${i}`]),
    constraints,
    [...I.map(i => `x${i}`), ...I.flatMap(i => slotsOf[i].map(s => y(i, s)))],
  ));
  const slotOf = new Map();
  for (const i of I) for (const s of slotsOf[i]) if (picked(y(i, s))) slotOf.set(i, s);
  return I.filter(i => picked(`x${i}`))
    .sort((a, b) => SLOTS.indexOf(slotOf.get(a)) - SLOTS.indexOf(slotOf.get(b)))
    .map(i => ({
      role: slotOf.get(i), name: pool[i].name, team: pool[i].team, salary: pool[i].salary,
      projected_fppg: round1(pool[i].fppg), game_date: pool[i].gameDate, status: pool[i].status,
    }));
}

// ── All of today's slates ──────────────────────────────────────────────────

/** Whether two {teams, start, date} keys are one game: same teams, starting
 * within SAME_GAME_WINDOW_MS (same date if a start time is unknown). */
function sameGame(a, b) {
  if (a.teams.size !== b.teams.size || [...a.teams].some(t => !b.teams.has(t))) return false;
  if (a.start && b.start) return Math.abs(a.start - b.start) <= SAME_GAME_WINDOW_MS;
  return a.date === b.date;
}

const pickSettings = ({ includeQuestionable = false, lock = [], exclude = [] } = {}) =>
  ({ includeQuestionable, lock, exclude });

/** The page's entry for one solved slate (rendered by slateCard in index.html). */
function solveSlate(highs, slate, prepared, settings = {}) {
  const { players, gameDate, log, competitions, excluded } = prepared;
  const lineup = slate.mode === "Captain" ? captainLineup(highs, players, settings) : classicLineup(highs, players, settings);
  return {
    status: "ok",
    mode: slate.mode,
    game_date: gameDate,
    draft_group: slate.draft_group,
    slate: slate.slate,
    game_count: slate.game_count,
    teams: teamsLabel(players, competitions),
    lobby_url: slate.lobby_url,
    salary_cap: SALARY_CAP,
    total_salary: lineup.reduce((t, p) => t + p.salary, 0),
    total_projected_fppg: round1(lineup.reduce((t, p) => t + p.projected_fppg, 0)),
    player_pool: new Set(players.map(p => p.name)).size,
    lineup,
    log: log.join("\n"),
    excluded,
    settings: pickSettings(settings),
  };
}

/** solveSlate, but a lineup the rules or settings make impossible comes back
 * as status "no_lineup" (with the settings, so the page can offer an undo). */
function solvePrepared(highs, slate, prepared, settings) {
  try {
    return solveSlate(highs, slate, prepared, settings);
  } catch (e) {
    if (!(e instanceof NoLineupError)) throw e;
    return {
      status: "no_lineup", message: e.message,
      mode: slate.mode, draft_group: slate.draft_group, slate: slate.slate, lobby_url: slate.lobby_url,
      teams: teamsLabel(prepared.players, prepared.competitions),
      excluded: prepared.excluded, settings: pickSettings(settings),
    };
  }
}

/**
 * Re-solve one slate from its draftables with the viewer's settings:
 * includeQuestionable (keep Q players in the pool), lock (names that must be
 * in the lineup) and exclude (names to leave out).
 */
export function resolveSlate(highs, slate, data, settings = {}) {
  return solvePrepared(highs, slate, parsePlayers(data, slate.mode, settings), settings);
}

const startMs = r => parseUtc(r.start_time)?.getTime() ?? Infinity;

/** Open slates first, then locked ones; each by start time, Classic after
 * Showdowns that start at the same time. */
export function slateOrder(a, b) {
  return (a.locked - b.locked) || (startMs(a) - startMs(b)) || 0
    || ((a.mode === "Classic") - (b.mode === "Classic"));
}

/**
 * Solve every slate from data/slates.json. getDraftables(draftGroupId) returns
 * a draftables response; all are requested at once. A slate is `locked` once
 * its start_time has passed (`now`). onResult(entry) is called as each slate
 * is solved (status "ok", "no_lineup", "error", or "skipped") and may return a
 * promise, e.g. to let the page repaint. A slate that fails does not block the
 * rest. A Showdown of a game already shown is skipped, except an In-Game
 * Showdown whose game's pre-game Showdown has locked: it is then the only open
 * contest for that game, so it replaces that one (entry.replaces).
 * settings(draftGroupId) gives the viewer's settings for a slate (see
 * resolveSlate). Returns the shown entries in slateOrder.
 */
export async function solveAll(highs, slates, getDraftables,
  { now = Date.now(), onResult = () => {}, settings = () => ({}) } = {}) {
  const fetched = slates.map(s => Promise.resolve()
    .then(() => getDraftables(s.draft_group))
    .then(data => ({ data }), error => ({ error })));
  const results = [], games = []; // games: {key, entry} per Showdown game shown
  for (const [k, s] of slates.entries()) {
    const start = parseUtc(s.start_time);
    const meta = { start_time: s.start_time, locked: !!start && start.getTime() <= now, in_game: !!s.in_game };
    const base = { mode: s.mode, draft_group: s.draft_group, slate: s.slate, lobby_url: s.lobby_url, ...meta };
    const { data, error } = await fetched[k];
    let entry, game = null;
    if (error) {
      entry = { ...base, status: "error", message: error.message || String(error) };
    } else {
      try {
        const opts = settings(s.draft_group) || {};
        const prepared = parsePlayers(data, s.mode, opts);
        const teams = new Set(prepared.players.map(p => p.team).filter(Boolean));
        if (s.mode === "Captain" && teams.size) {
          const key = { teams, start, date: prepared.gameDate };
          game = games.find(g => sameGame(key, g.key));
          if (game && !(game.entry.locked && !meta.locked)) {
            await onResult({ ...base, status: "skipped" });
            continue;
          }
          if (!game) games.push(game = { key, entry: null });
        }
        entry = { ...solvePrepared(highs, s, prepared, opts), ...meta };
      } catch (e) {
        console.error(e);
        entry = { ...base, status: "error", message: e.message || String(e) };
      }
    }
    if (game?.entry) { // replaces the game's locked pre-game Showdown
      results.splice(results.indexOf(game.entry), 1);
      entry.replaces = game.entry.draft_group;
    }
    if (game) game.entry = entry;
    results.push(entry);
    await onResult(entry);
  }
  return results.sort(slateOrder);
}
