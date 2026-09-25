/**
 * Revert pointer vs the LIVE prompt (2026-09-25 live-gate finding).
 *
 * `POST /revert` records a pointer; the next `/run` truncates history at
 * it. `runTurn` appends the CURRENT prompt to the journal BEFORE the
 * loop maps history, so a pointer that lands at or after that prompt
 * slices the prompt away and the provider receives `messages: []` --
 * a hard 400 on every later turn, forever (the pointer is never
 * cleared). `loop.js` documents the invariant it depends on:
 * "Full live history every iteration (base + this turn's user message
 * + the loop's own assistant/tool entries) ... a stale slice once
 * dropped the current prompt entirely: provider 400".
 *
 * Sweave reaches this whenever an undo's range starts at the session's
 * FIRST turn: the commit calls /revert with `before_message` = that
 * first user message (exclusive), so the next turn has neither history
 * nor prompt. Proven live: fresh /run -> /revert(before_message=first)
 * -> /run = provider 400, reproducible with no Sweave code involved.
 *
 * The cut must therefore never remove the live prompt: keep the tail
 * from the live prompt onward, whatever the pointer says.
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { promises as fs } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { SessionStore } from "../src/sessions.js";

// A throwaway data dir per store: SessionStore's constructor indexes
// shards and migrates on disk.
async function storeWith(messages) {
  const dir = await fs.mkdtemp(join(tmpdir(), "sweave-revert-"));
  const store = new SessionStore(dir);
  const session = { id: "eng_test", messages, revert: null, created: Date.now() };
  store.sessions.set(session.id, session);
  store.known.add(session.id);
  return { store, session };
}

const user = (id, content) => ({ id, role: "user", content, at: 1 });
const assistant = (id, content) => ({ id, role: "assistant", content, at: 2 });
const ids = (list) => list.map((m) => m.id);

test("no pointer: history is the whole journal", async () => {
  const { store, session } = await storeWith([user("m1", "one"), assistant("m2", "two")]);
  assert.deepEqual(ids(store.historyForRun(session)), ["m1", "m2"]);
});

test("pointer keeps the named message and drops the tail (opencode semantics)", async () => {
  const { store, session } = await storeWith([
    user("m1", "one"), assistant("m2", "two"), user("m3", "three"),
  ]);
  session.revert = { to_message: "m2", exclusive: false, at: 1 };
  assert.deepEqual(ids(store.historyForRun(session)), ["m1", "m2"]);
});

test("exclusive pointer drops the named message too (history rewrite)", async () => {
  const { store, session } = await storeWith([
    user("m1", "one"), assistant("m2", "two"), user("m3", "three"),
  ]);
  session.revert = { to_message: "m2", exclusive: true, at: 1 };
  assert.deepEqual(ids(store.historyForRun(session)), ["m1"]);
});

test("THE BUG: an exclusive pointer at the FIRST message keeps the live prompt", async () => {
  // What Sweave's undo commit sends when the undone range starts at
  // turn 1: before_message = that first user message.
  const live = user("m_live", "replacement prompt");
  const { store, session } = await storeWith([
    user("m1", "undone prompt"), assistant("m2", "undone reply"), live,
  ]);
  session.revert = { to_message: "m1", exclusive: true, at: 1 };

  const history = store.historyForRun(session, live.id);
  assert.deepEqual(
    ids(history),
    ["m_live"],
    "the live prompt must survive the cut; an empty history is a provider 400",
  );
  assert.equal(history[0].content, "replacement prompt");
});

test("the live prompt survives a pointer that lands after it", async () => {
  const live = user("m_live", "current");
  const { store, session } = await storeWith([
    live, assistant("m2", "reply"), user("m3", "later"),
  ]);
  // A pointer naming a message at/after the live prompt would empty the
  // request. Keep the live prompt; drop the reverted tail behind it.
  session.revert = { to_message: "m3", exclusive: true, at: 1 };
  const history = store.historyForRun(session, live.id);
  assert.ok(
    history.some((m) => m.id === "m_live"),
    "the live prompt must never be sliced away",
  );
});

test("without a live id the historical cut is unchanged", async () => {
  // Callers that cannot name the live prompt (listing paths) keep the
  // plain semantics -- the guard is opt-in by id, never guessed.
  const { store, session } = await storeWith([user("m1", "one"), assistant("m2", "two")]);
  session.revert = { to_message: "m1", exclusive: true, at: 1 };
  assert.deepEqual(ids(store.historyForRun(session)), []);
});

test("a pointer naming an unknown message keeps everything", async () => {
  const { store, session } = await storeWith([user("m1", "one"), user("m2", "two")]);
  session.revert = { to_message: "gone", exclusive: true, at: 1 };
  assert.deepEqual(ids(store.historyForRun(session, "m2")), ["m1", "m2"]);
});
