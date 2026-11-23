/**
 * Model-sized history budget (HARNESS_HARDENING_PLAN Step R).
 *
 * Question: how much history may a step re-send to this model?
 * Owner: the number is the registry's (`limit.context`, forwarded on
 * the run body as `context_limit`); `historyBudgetFor` turns it into a
 * budget and `capHistory` is the one consumer. Evidence: in the Step 3
 * dogfood run both engine constants (400 messages / 500k chars) tripped
 * around step 200 on a ~1M-token model, the window slid every step after
 * that and the cache-read share fell to ~1%. That session's whole
 * journal was 996 messages / 969k chars.
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  capHistory,
  historyBudgetFor,
  HISTORY_MAX_CHARS,
  HISTORY_MAX_MESSAGES,
} from "../src/sessions.js";
import { historyToProviderMessages } from "../src/loop.js";

const msgs = (n, size = 900) =>
  Array.from({ length: n }, (_, i) => ({
    role: i % 2 === 0 ? "user" : "assistant",
    content: `${i}:` + "x".repeat(size),
  }));

test("no context limit keeps today's constants", () => {
  assert.equal(historyBudgetFor(undefined), null);
  assert.equal(historyBudgetFor(0), null);
  const capped = capHistory(msgs(HISTORY_MAX_MESSAGES + 10, 10));
  assert.equal(capped.entries.length, HISTORY_MAX_MESSAGES);
  assert.equal(capHistory(msgs(10), null).droppedMessages, 0);
});

test("a ~1M-token model keeps a Step-3-sized session whole", () => {
  const budget = historyBudgetFor(1_000_000);
  const session = msgs(996, 970); // ~969k chars, 996 messages
  const capped = capHistory(session, budget);
  assert.equal(capped.droppedMessages, 0);
  assert.equal(capped.entries.length, 996);
});

test("a small model gets a tighter char budget than the engine constant", () => {
  const budget = historyBudgetFor(32_000);
  assert.ok(budget.maxChars < HISTORY_MAX_CHARS);
  const capped = capHistory(msgs(200, 2000), budget);
  const kept = capped.entries.reduce((n, m) => n + m.content.length, 0);
  assert.ok(kept <= budget.maxChars, `${kept} > ${budget.maxChars}`);
  assert.ok(capped.droppedMessages > 0);
  // the charter anchor and the live prompt survive
  assert.equal(capped.entries[0].content.startsWith("0:"), true);
  assert.equal(capped.entries.at(-1).content.startsWith("199:"), true);
});

test("the fraction is a default with a knob", () => {
  const def = historyBudgetFor(100_000);
  const half = historyBudgetFor(100_000, 0.25);
  assert.equal(half.maxChars * 2, def.maxChars);
  assert.deepEqual(historyBudgetFor(100_000, 7), def, "an out-of-range knob falls back");
});

test("the provider mapper applies the budget it is given", () => {
  const session = msgs(600, 500);
  const capped = historyToProviderMessages(session);
  assert.match(capped[0].content, /history note/);
  const whole = historyToProviderMessages(session, historyBudgetFor(1_000_000));
  assert.equal(whole.length, 600);
  assert.doesNotMatch(whole[0].content, /history note/);
});
