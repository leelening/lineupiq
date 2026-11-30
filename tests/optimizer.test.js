// Tests for site/optimizer.js. Run with `npm test`. The fixtures' expected
// totals come from main.py (tests/fixtures/make_fixtures.py), so these pin the
// browser optimizer to the Python one.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import loadHighs from "highs";
import {
  NoLineupError, ROSTER_SLOTS, SALARY_CAP, captainLineup, classicLineup, parsePlayers,
  parseUtc, resolveSlate, round1, solveAll,
} from "../site/optimizer.js";

const highs = await loadHighs();
const fixture = name => JSON.parse(readFileSync(new URL(`fixtures/${name}.json`, import.meta.url), "utf8"));
const total = lineup => round1(lineup.reduce((t, p) => t + p.projected_fppg, 0));
const slate = (draft_group, mode, start_time, in_game = false) => ({
  draft_group, mode, start_time, in_game, slate: `Slate ${draft_group}`, game_count: 1, lobby_url: `#${draft_group}`,
});
// A fixed "now": 2026-01-16 03:00 UTC (22:00 ET on Jan 15).
const NOW = Date.parse("2026-01-16T03:00:00Z");

test("Classic lineup matches main.py and obeys the roster rules", () => {
  const data = fixture("classic");
  const { players } = parsePlayers(data, "Classic");
  const lineup = classicLineup(highs, players);

  assert.equal(total(lineup), data.expected.total_projected_fppg);
  assert.deepEqual(lineup.map(p => p.name).sort(), data.expected.players);
  assert.deepEqual(lineup.map(p => p.role), Object.keys(ROSTER_SLOTS));
  const byName = new Map(players.map(p => [p.name, p]).reverse()); // first entry wins
  for (const p of lineup) {
    const positions = byName.get(p.name).position.split("/");
    assert.ok(ROSTER_SLOTS[p.role].some(pos => positions.includes(pos)), `${p.name} can't play ${p.role}`);
  }
  assert.ok(lineup.reduce((t, p) => t + p.salary, 0) <= SALARY_CAP);
  assert.ok(new Set(lineup.map(p => byName.get(p.name).gameId)).size >= 2, "needs 2+ games");
  assert.ok(!lineup.some(p => p.name.startsWith("Star")), "OUT/Q players excluded");
  assert.ok(!lineup.some(p => p.salary === 3000 && p.name === "NYK PG 0"), "duplicate name uses first entry");
});

test("Captain lineup matches main.py and obeys the Showdown rules", () => {
  const data = fixture("captain");
  const { players } = parsePlayers(data, "Captain");
  const lineup = captainLineup(highs, players);

  assert.equal(total(lineup), data.expected.total_projected_fppg);
  assert.deepEqual(lineup.map(p => p.name).sort(), data.expected.players);
  assert.deepEqual(lineup.map(p => p.role), ["Captain", "Util", "Util", "Util", "Util", "Util"]);
  const util = new Map(players.filter(p => p.rosterPosition === "UTIL").map(p => [p.name, p]));
  const [cpt] = lineup;
  assert.equal(cpt.salary, Math.trunc(1.5 * util.get(cpt.name).salary));
  assert.equal(cpt.projected_fppg, round1(1.5 * util.get(cpt.name).fppg));
  assert.ok(lineup.reduce((t, p) => t + p.salary, 0) <= SALARY_CAP);
  assert.ok(new Set(lineup.map(p => p.team)).size >= 2, "needs 2+ teams");
  assert.equal(new Set(lineup.map(p => p.name)).size, 6, "no player twice");
  assert.ok(!lineup.some(p => p.name.startsWith("Star")), "OUT players excluded");
});

test("infeasible Classic slate reports no_lineup", () => {
  const data = fixture("classic");
  const centersOnly = { ...data, draftables: data.draftables.filter(p => p.position === "C") };
  assert.throws(() => classicLineup(highs, parsePlayers(centersOnly, "Classic").players), NoLineupError);
});

test("solveAll skips an In-Game Showdown of a game that tipped before midnight ET", async () => {
  const data = fixture("captain");
  const slates = [
    slate(1, "Captain", "2026-01-16T04:00:00Z"), // 23:00 ET tip, still open at NOW
    slate(2, "Captain", "2026-01-16T05:00:00Z", true), // 2H Showdown, 00:00 ET next day
    slate(3, "Captain", "2026-01-18T04:00:00Z"), // same teams, two days later
  ];
  const events = [];
  const results = await solveAll(highs, slates, async () => data, { now: NOW, onResult: e => events.push(e) });
  assert.deepEqual(results.map(r => [r.draft_group, r.status, r.locked]), [[1, "ok", false], [3, "ok", false]]);
  assert.deepEqual(events.map(e => [e.draft_group, e.status]), [[1, "ok"], [2, "skipped"], [3, "ok"]]);
});

test("once the pre-game Showdown locks, its In-Game Showdown replaces it", async () => {
  const data = fixture("captain");
  const slates = [
    slate(1, "Captain", "2026-01-16T02:00:00Z"), // tipped an hour before NOW: locked
    slate(2, "Captain", "2026-01-16T03:15:00Z", true), // second half: still open
  ];
  const results = await solveAll(highs, slates, async () => data, { now: NOW });
  assert.deepEqual(results.map(r => [r.draft_group, r.locked, r.replaces]), [[2, false, 1]]);
});

test("without start times, Showdowns of the same teams and date are one game", async () => {
  const data = fixture("captain");
  const results = await solveAll(highs, [slate(1, "Captain", null), slate(2, "Captain", null)], async () => data);
  assert.deepEqual(results.map(r => r.draft_group), [1]);
});

test("a failing slate does not block the rest; open slates first, by start time", async () => {
  const data = { 1: fixture("classic"), 2: fixture("captain"), 4: fixture("captain") };
  const results = await solveAll(
    highs,
    [
      slate(2, "Captain", "2026-01-16T00:30:00Z"), // locked at NOW
      slate(4, "Captain", "2026-01-17T00:00:00Z"), // tomorrow
      slate(3, "Captain", "2026-01-16T03:30:00Z"),
      slate(1, "Classic", "2026-01-16T03:30:00Z"), // same start: after the Showdown
    ],
    async dg => {
      if (dg === 3) throw new Error("DraftKings returned HTTP 403");
      return data[dg];
    },
    { now: NOW },
  );
  assert.deepEqual(results.map(r => [r.draft_group, r.status, r.locked]),
    [[3, "error", false], [1, "ok", false], [4, "ok", false], [2, "ok", true]]);
  assert.equal(results[0].message, "DraftKings returned HTTP 403");
  assert.equal(results[1].total_projected_fppg, data[1].expected.total_projected_fppg);
  assert.equal(results[1].teams, data[1].expected.teams);
  assert.equal(results[2].teams, "DET @ BOS"); // the game's own name (away @ home), not sorted
  assert.equal(results[2].teams, data[4].expected.teams);
});

test("the game id is read from DraftKings' nested competition (top level as a fallback)", () => {
  const data = fixture("classic");
  assert.ok(data.draftables.every(p => p.competition && !("competitionId" in p)), "fixture uses the real shape");
  const nested = parsePlayers(data, "Classic").players;
  assert.ok(nested.every(p => p.gameId != null));
  const flat = { ...data, draftables: data.draftables.map(({ competition, ...p }) => ({ ...p, competitionId: competition.competitionId })) };
  assert.deepEqual(parsePlayers(flat, "Classic").players.map(p => p.gameId), nested.map(p => p.gameId));
});

test("excluded players are listed; questionable ones can be kept in the pool", () => {
  const data = fixture("classic");
  const names = lineup => lineup.map(p => p.name);
  assert.deepEqual(parsePlayers(data, "Classic").excluded.map(p => [p.name, p.status]), [
    ["Postponed Center", "POSTPONED"], ["Postponed Star", "POSTPONED"], ["Star Disabled", "DISABLED"],
    ["Star Doubtful", "D"], ["Star GTD", "GTD"], ["Star Out", "OUT"], ["Star Questionable", "Q"],
  ]);
  const withQ = parsePlayers(data, "Classic", { includeQuestionable: true });
  assert.deepEqual(withQ.excluded.map(p => p.name),
    ["Postponed Center", "Postponed Star", "Star Disabled", "Star Doubtful", "Star Out"]);
  assert.ok(names(classicLineup(highs, withQ.players)).includes("Star Questionable"));
  assert.ok(!names(classicLineup(highs, parsePlayers(data, "Classic").players)).includes("Star Questionable"));
});

test("excluding a player re-solves without them", () => {
  const sl = slate(1, "Captain", null);
  const base = resolveSlate(highs, sl, fixture("captain"));
  const captain = base.lineup[0].name;
  const next = resolveSlate(highs, sl, fixture("captain"), { exclude: [captain] });
  assert.equal(next.status, "ok");
  assert.ok(!next.lineup.some(p => p.name === captain));
  assert.ok(next.total_projected_fppg <= base.total_projected_fppg);
  assert.deepEqual(next.settings, { includeQuestionable: false, lock: [], exclude: [captain] });
});

test("locking a player forces them into the lineup", () => {
  for (const [name, mode] of [["classic", "Classic"], ["captain", "Captain"]]) {
    const sl = slate(1, mode, null);
    const base = resolveSlate(highs, sl, fixture(name));
    const inLineup = new Set(base.lineup.map(p => p.name));
    const pick = parsePlayers(fixture(name), mode).players.find(p => !inLineup.has(p.name) && p.salary < 6000).name;
    const next = resolveSlate(highs, sl, fixture(name), { lock: [pick] });
    assert.ok(next.lineup.some(p => p.name === pick), `${mode}: ${pick} locked in`);
    assert.ok(next.total_projected_fppg <= base.total_projected_fppg);
  }
});

test("impossible locks come back as no_lineup with the settings to undo", () => {
  const data = fixture("classic");
  const nine = [...new Set(parsePlayers(data, "Classic").players.map(p => p.name))].slice(0, 9);
  const r = resolveSlate(highs, slate(1, "Classic", null), data, { lock: nine });
  assert.equal(r.status, "no_lineup");
  assert.deepEqual(r.settings.lock, nine);
});

test("solveAll applies each slate's settings", async () => {
  const data = fixture("captain");
  const base = await solveAll(highs, [slate(1, "Captain", null)], async () => data);
  const captain = base[0].lineup[0].name;
  const [r] = await solveAll(highs, [slate(1, "Captain", null)], async () => data,
    { settings: dg => (dg === 1 ? { exclude: [captain] } : {}) });
  assert.ok(!r.lineup.some(p => p.name === captain));
});

test("round1 matches Python's round(x, 1)", () => {
  assert.equal(round1(45.25), 45.2); // exact tie -> even
  assert.equal(round1(45.75), 45.8);
  assert.equal(round1(0.15), 0.1); // 0.1499999... in binary
  assert.equal(round1(1.5 * 45.3), 67.9);
  assert.equal(round1(67.85), 67.8);
});

test("parseUtc accepts DraftKings' 7-digit fractions", () => {
  assert.equal(parseUtc("2026-12-02T05:00:00.0000000Z").toISOString(), "2026-12-02T05:00:00.000Z");
  assert.equal(parseUtc(""), null);
});
