// Tests for site/optimizer.js. Run with `npm test`. The fixtures' expected
// totals come from main.py (tests/fixtures/make_fixtures.py), so these pin the
// browser optimizer to the Python one.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import loadHighs from "highs";
import {
  NoLineupError, ROSTER_SLOTS, SALARY_CAP, captainLineup, classicLineup, parsePlayers,
  parseUtc, round1, solveAll,
} from "../site/optimizer.js";

const highs = await loadHighs();
const fixture = name => JSON.parse(readFileSync(new URL(`fixtures/${name}.json`, import.meta.url), "utf8"));
const total = lineup => round1(lineup.reduce((t, p) => t + p.projected_fppg, 0));
const slate = (draft_group, mode, start_time) => ({
  draft_group, mode, start_time, slate: `Slate ${draft_group}`, game_count: 1, lobby_url: `#${draft_group}`,
});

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
    slate(1, "Captain", "2026-01-16T04:00:00Z"), // 23:00 ET tip
    slate(2, "Captain", "2026-01-16T05:00:00Z"), // 2H Showdown, 00:00 ET next day
    slate(3, "Captain", "2026-01-18T04:00:00Z"), // same teams, two days later
  ];
  const results = await solveAll(highs, slates, async () => data);
  assert.deepEqual(results.map(r => [r.draft_group, r.status]), [[1, "ok"], [3, "ok"]]);
});

test("without start times, Showdowns of the same teams and date are one game", async () => {
  const data = fixture("captain");
  const results = await solveAll(highs, [slate(1, "Captain", null), slate(2, "Captain", null)], async () => data);
  assert.deepEqual(results.map(r => r.draft_group), [1]);
});

test("a failing slate does not block the rest; Classic sorts after Showdowns", async () => {
  const data = { 1: fixture("classic"), 2: fixture("captain") };
  const results = await solveAll(
    highs,
    [slate(1, "Classic", null), slate(2, "Captain", null), slate(3, "Captain", null)],
    async dg => {
      if (dg === 3) throw new Error("DraftKings returned HTTP 403");
      return data[dg];
    },
  );
  assert.deepEqual(results.map(r => [r.draft_group, r.status]), [[2, "ok"], [1, "ok"], [3, "error"]]);
  assert.equal(results[2].message, "DraftKings returned HTTP 403");
  assert.equal(results[1].total_projected_fppg, data[1].expected.total_projected_fppg);
  assert.equal(results[1].teams, data[1].expected.teams);
  assert.equal(results[0].teams, "DET @ BOS"); // the game's own name (away @ home), not sorted
  assert.equal(results[0].teams, data[2].expected.teams);
});

test("the game id is read from DraftKings' nested competition (top level as a fallback)", () => {
  const data = fixture("classic");
  assert.ok(data.draftables.every(p => p.competition && !("competitionId" in p)), "fixture uses the real shape");
  const nested = parsePlayers(data, "Classic").players;
  assert.ok(nested.every(p => p.gameId != null));
  const flat = { ...data, draftables: data.draftables.map(({ competition, ...p }) => ({ ...p, competitionId: competition.competitionId })) };
  assert.deepEqual(parsePlayers(flat, "Classic").players.map(p => p.gameId), nested.map(p => p.gameId));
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
