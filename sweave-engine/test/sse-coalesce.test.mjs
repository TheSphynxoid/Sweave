/**
 * Token coalescing on the engine's SSE stream (load bench 2026-11-22).
 *
 * One HTTP write per streamed token was ~12% of engine CPU at 200
 * sessions with 20-delta replies (real replies carry hundreds). The
 * orchestrator joins token texts (sweave/harness/engine.py), so merging
 * consecutive deltas changes no meaning: same text, same order, fewer
 * frames.
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { sseEvent, TOKEN_COALESCE_MS } from "../src/sse.js";

function fakeRes() {
  const frames = [];
  return {
    frames,
    writableEnded: false,
    destroyed: false,
    write(s) {
      if (this.writableEnded) throw new Error("write after end");
      frames.push(JSON.parse(s.slice(6)));
      return true;
    },
    end() {
      this.writableEnded = true;
    },
  };
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

test("consecutive tokens merge into one frame", async () => {
  const res = fakeRes();
  for (const t of ["a", "b", "c"]) sseEvent(res, { event: "token", text: t });
  assert.equal(res.frames.length, 0, "tokens written before the window closed");
  await sleep(TOKEN_COALESCE_MS + 30);
  assert.deepEqual(res.frames, [{ event: "token", text: "abc" }]);
});

test("any other event flushes pending text first, order kept", () => {
  const res = fakeRes();
  sseEvent(res, { event: "reasoning", text: "think " });
  sseEvent(res, { event: "reasoning", text: "more" });
  sseEvent(res, { event: "token", text: "hi" });
  sseEvent(res, { event: "tool_call", name: "read" });
  assert.deepEqual(res.frames, [
    { event: "reasoning", text: "think more" },
    { event: "token", text: "hi" },
    { event: "tool_call", name: "read" },
  ]);
});

test("ending the stream flushes pending text before the end", () => {
  const res = fakeRes();
  sseEvent(res, { event: "token", text: "last words" });
  res.end();
  assert.deepEqual(res.frames, [{ event: "token", text: "last words" }]);
  assert.equal(res.writableEnded, true);
});

test("a token event with extra fields is written as is", () => {
  const res = fakeRes();
  sseEvent(res, { event: "token", text: "x", part: 2 });
  assert.deepEqual(res.frames, [{ event: "token", text: "x", part: 2 }]);
});

test("a stream closed by the client drops pending text silently", async () => {
  const res = fakeRes();
  sseEvent(res, { event: "token", text: "lost" });
  res.destroyed = true;
  await sleep(TOKEN_COALESCE_MS + 30);
  assert.deepEqual(res.frames, []);
});
