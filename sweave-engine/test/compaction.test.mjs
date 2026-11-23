/**
 * History compaction (HARNESS_HARDENING_PLAN A2b, ruling 5).
 *
 * Question: when a run's history nears the model-sized budget, what does
 * the provider see from then on?
 * Owner: `sessions.js`. The journal (`session.messages`) is never
 * rewritten: a compaction is a record on the session
 * (`session.compactions`) naming the last journal message it covers, and
 * `effectiveHistory` is the one projection that replaces the covered
 * range with the summary. Revert and undo keep working on the journal; a
 * compaction whose covered message is no longer in the history is
 * ignored.
 * Evidence: Step 3's sliding cap re-cut the prefix every step past ~step
 * 200 and the cache-read share fell to ~1%. A compaction replaces the
 * prefix once, so later steps share it.
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  compactionPlan,
  compactionFiles,
  effectiveHistory,
  summaryEntryFor,
  COMPACT_AT_FRACTION,
} from "../src/sessions.js";

const budget = { maxChars: 1000, maxMessages: Infinity };

function u(id, content) {
  return { id, role: "user", content };
}
function a(id, content, toolCalls) {
  return { id, role: "assistant", content, ...(toolCalls ? { toolCalls } : {}) };
}
function t(id, callId, content) {
  return { id, role: "tool", toolCallId: callId, name: "read", content };
}
function readStep(n, path, size = 100) {
  return [
    a(`a${n}`, "", [{ id: `c${n}`, name: "read", args: { filePath: path } }]),
    t(`t${n}`, `c${n}`, "x".repeat(size)),
  ];
}

test("under the threshold there is no plan", () => {
  const entries = [u("u0", "task"), ...readStep(1, "a.txt"), ...readStep(2, "b.txt")];
  assert.equal(compactionPlan(entries, budget, "u0"), null);
});

test("past the threshold the plan covers the prefix and keeps a clean tail", () => {
  const entries = [u("u0", "task")];
  for (let i = 1; i <= 10; i++) entries.push(...readStep(i, `f${i}.txt`));
  // 10 x 100 chars of tool output alone is past 0.8 x 1000.
  assert.ok(COMPACT_AT_FRACTION < 1);
  const plan = compactionPlan(entries, budget, "u0");
  assert.ok(plan, "a plan past the threshold");
  const throughIdx = entries.findIndex((m) => m.id === plan.throughId);
  assert.ok(throughIdx >= 1);
  // The first kept entry never starts with a tool result (it would be
  // an orphan without its assistant call).
  assert.notEqual(entries[throughIdx + 1].role, "tool");
  // Something stays verbatim after the summary.
  assert.ok(throughIdx < entries.length - 1);
});

test("the live prompt is pinned when it falls inside the covered range", () => {
  const entries = [u("u0", "first task"), a("a0", "done"), u("live", "now do this")];
  for (let i = 1; i <= 10; i++) entries.push(...readStep(i, `f${i}.txt`));
  const plan = compactionPlan(entries, budget, "live");
  assert.ok(plan);
  assert.deepEqual(plan.pinIds, ["live"]);
});

test("files read and changed before compaction are named", () => {
  const entries = [
    u("u0", "task"),
    a("a1", "", [
      { id: "c1", name: "read", args: { filePath: "src/a.js" } },
      { id: "c2", name: "edit", args: { filePath: "src/b.js", oldString: "x", newString: "y" } },
    ]),
    t("t1", "c1", "..."),
    t("t2", "c2", "edited"),
    a("a2", "", [{ id: "c3", name: "write", args: { filePath: "notes.md", content: "n" } }]),
    t("t3", "c3", "wrote"),
  ];
  const files = compactionFiles(entries, null);
  assert.deepEqual(files.read, ["src/a.js"]);
  assert.deepEqual(files.changed, ["src/b.js", "notes.md"]);
  // Carried forward from an earlier compaction, without duplicates.
  const more = compactionFiles(entries, { read: ["old.txt", "src/a.js"], changed: [] });
  assert.deepEqual(more.read, ["old.txt", "src/a.js"]);
});

test("effectiveHistory replaces the covered range with the summary", () => {
  const entries = [u("u0", "task"), ...readStep(1, "a.txt"), ...readStep(2, "b.txt"), a("a9", "last")];
  const comp = {
    id: "cmp1",
    throughId: "t1",
    pinIds: [],
    summary: "SUMMARY: read a.txt, decided to keep b",
    files: { read: ["a.txt"], changed: [] },
    coveredMessages: 2,
  };
  const out = effectiveHistory(entries, { compactions: [comp] });
  assert.deepEqual(
    out.map((m) => m.id),
    ["u0", "cmp1", "a2", "t2", "a9"],
  );
  assert.match(out[1].content, /SUMMARY: read a\.txt/);
  assert.match(out[1].content, /a\.txt/);
  assert.equal(out[1].role, "user");
  // The summary entry is stable: the same object shape every step, so
  // the prefix the provider caches does not change.
  assert.deepEqual(summaryEntryFor(comp), summaryEntryFor({ ...comp }));
});

test("pinned entries survive inside the covered range, in order", () => {
  const entries = [u("u0", "old"), a("a0", "ok"), u("live", "new ask"), ...readStep(1, "a.txt"), a("a9", "tail")];
  const comp = { id: "cmp1", throughId: "t1", pinIds: ["live"], summary: "S", files: { read: [], changed: [] }, coveredMessages: 4 };
  const out = effectiveHistory(entries, { compactions: [comp] });
  assert.deepEqual(out.map((m) => m.id), ["u0", "cmp1", "live", "a9"]);
});

test("a compaction whose covered message was reverted away is ignored", () => {
  const entries = [u("u0", "task"), a("a1", "short")];
  const comp = { id: "cmp1", throughId: "t7", pinIds: [], summary: "S", files: { read: [], changed: [] }, coveredMessages: 9 };
  assert.deepEqual(effectiveHistory(entries, { compactions: [comp] }), entries);
});

test("the latest applicable compaction wins", () => {
  const entries = [u("u0", "task"), ...readStep(1, "a.txt"), ...readStep(2, "b.txt"), ...readStep(3, "c.txt")];
  const first = { id: "cmp1", throughId: "t1", pinIds: [], summary: "FIRST", files: { read: ["a.txt"], changed: [] }, coveredMessages: 2 };
  const second = { id: "cmp2", throughId: "t2", pinIds: [], summary: "SECOND", files: { read: ["a.txt", "b.txt"], changed: [] }, coveredMessages: 4 };
  const out = effectiveHistory(entries, { compactions: [first, second] });
  assert.deepEqual(out.map((m) => m.id), ["u0", "cmp2", "a3", "t3"]);
  // Revert past the second: the first applies again.
  const cut = entries.slice(0, 4); // u0 a1 t1 a2
  const out2 = effectiveHistory(cut, { compactions: [first, second] });
  assert.deepEqual(out2.map((m) => m.id), ["u0", "cmp1", "a2"]);
});

test("no plan when nothing new is left to cover after the last summary", () => {
  const big = [u("u0", "task"), summaryEntryFor({ id: "cmp1", summary: "y".repeat(900), files: { read: [], changed: [] }, coveredMessages: 3 }), a("a5", "z")];
  assert.equal(compactionPlan(big, budget, "u0"), null);
});

test("every user message in the covered range is pinned verbatim", () => {
  const entries = [u("u0", "task"), u("u1", "use tabs, not spaces"), a("a1", "ok")];
  for (let i = 1; i <= 5; i++) entries.push(...readStep(i, `f${i}.txt`));
  entries.push(u("u2", "actually skip the docs"), a("a2", "noted"));
  for (let i = 6; i <= 10; i++) entries.push(...readStep(i, `f${i}.txt`));
  const plan = compactionPlan(entries, budget, null);
  assert.ok(plan);
  assert.deepEqual(plan.pinIds, ["u1", "u2"]);
  const out = effectiveHistory(entries, { compactions: [{ id: "cmp1", ...plan, summary: "S", files: { read: [], changed: [] }, coveredMessages: 3 }] });
  assert.deepEqual(out.slice(0, 4).map((m) => m.id), ["u0", "cmp1", "u1", "u2"]);
});

test("pinned user messages are bounded: the newest fit, older ones go to the summary", () => {
  const entries = [u("u0", "task"), u("old", "o".repeat(200)), u("mid", "m".repeat(200)), u("new", "n".repeat(100))];
  for (let i = 1; i <= 10; i++) entries.push(...readStep(i, `f${i}.txt`));
  // pin budget = 0.25 x 1000 = 250 chars: "new" (100) fits, then "mid" (200) does not.
  const plan = compactionPlan(entries, budget, null);
  assert.ok(plan);
  assert.deepEqual(plan.pinIds, ["new"]);
});

test("the live prompt is pinned even past the user-message budget", () => {
  const entries = [u("u0", "task"), u("live", "L".repeat(400))];
  for (let i = 1; i <= 10; i++) entries.push(...readStep(i, `f${i}.txt`));
  const plan = compactionPlan(entries, budget, "live");
  assert.ok(plan);
  assert.deepEqual(plan.pinIds, ["live"]);
});

// Manual compaction (/run compact, the slash-commands plan Task 1):
// `opts.manual === true` skips the COMPACT_AT_FRACTION threshold — the
// user asked to compact now, whatever the history size — and keeps as
// tail only the newest complete step (from the last assistant entry
// onward, never starting the kept range with a tool result). Nothing
// to cover -> null (the run answers `skipped`, reason
// "nothing to compact").
test("manual plan ignores the threshold", () => {
  const entries = [u("u0", "task"), ...readStep(1, "a.txt"), ...readStep(2, "b.txt"), ...readStep(3, "c.txt")];
  // 3 x 100 chars of tool output is far under 0.8 x 1000: the automatic
  // plan returns null here.
  assert.equal(compactionPlan(entries, budget, null), null);
  const plan = compactionPlan(entries, budget, null, { manual: true });
  assert.ok(plan, "a manual plan under the threshold");
  const lastAssistant = entries.map((m) => m.role).lastIndexOf("assistant");
  const throughIdx = entries.findIndex((m) => m.id === plan.throughId);
  assert.ok(throughIdx < lastAssistant, "the newest step stays verbatim");
  assert.notEqual(entries[throughIdx + 1].role, "tool");
});

test("manual plan keeps the newest step and never starts on a tool result", () => {
  const entries = [u("u0", "task"), ...readStep(1, "a.txt"), ...readStep(2, "b.txt"), ...readStep(3, "c.txt")];
  const plan = compactionPlan(entries, budget, null, { manual: true });
  assert.ok(plan);
  const throughIdx = entries.findIndex((m) => m.id === plan.throughId);
  assert.equal(entries[throughIdx + 1].role, "assistant");
});

test("manual plan on a history with one exchange is null", () => {
  const entries = [u("u0", "task"), a("a1", "the whole answer")];
  assert.equal(compactionPlan(entries, budget, null, { manual: true }), null);
});

test("the summary instruction asks for the fixed sections", async () => {
  const { COMPACTION_INSTRUCTION } = await import("../src/sessions.js");
  for (const section of [
    "Request and intent",
    "Decisions",
    "Files and code",
    "Errors and fixes",
    "Done",
    "Open work",
    "Current state",
    "Next step",
  ]) {
    assert.ok(COMPACTION_INSTRUCTION.includes(section), section);
  }
});
