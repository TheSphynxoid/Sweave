/**
 * Chat request bodies reuse each history entry's serialized form
 * (load bench 2026-11-22: building the request re-stringified the
 * whole history on every provider step, ~16% of engine CPU at 200
 * sessions). The body must be exactly what JSON.stringify of the
 * plain messages produced, and a changed entry must never be served
 * from a stale cache.
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { historyToProviderMessages, chatRequestBody } from "../src/loop.js";

const history = () => [
  { id: "u1", role: "user", content: "read it" },
  { id: "a1", role: "assistant", content: "", toolCalls: [{ id: "c1", name: "read", args: { filePath: "x" } }] },
  { id: "t1", role: "tool", toolCallId: "c1", name: "read", content: "line \u0000 \"quoted\"   ok" },
  { id: "a2", role: "assistant", content: "done" },
];

const plain = (messages, extra = {}) =>
  JSON.stringify({ model: "m", messages: messages.map((m) => ({ ...m })), stream: true, ...extra });

test("the body equals a plain JSON.stringify of the same request", () => {
  const msgs = historyToProviderMessages(history());
  const body = chatRequestBody({ model: "m", stream: true, tools: [{ type: "function" }] }, msgs);
  assert.deepEqual(JSON.parse(body), JSON.parse(plain(msgs, { tools: [{ type: "function" }] })));
});

test("an unchanged entry is serialized once across steps", () => {
  const h = history();
  const first = historyToProviderMessages(h);
  const second = historyToProviderMessages(h);
  assert.equal(second[2], first[2], "the same entry did not reuse its mapped message");
});

test("a changed entry is re-serialized, never served stale", () => {
  const h = history();
  const before = chatRequestBody({ model: "m" }, historyToProviderMessages(h));
  h[3].content = "done, edited";
  const after = chatRequestBody({ model: "m" }, historyToProviderMessages(h));
  assert.equal(JSON.parse(before).messages[3].content, "done");
  assert.equal(JSON.parse(after).messages[3].content, "done, edited");
});

test("messages without a cached form (built elsewhere) still serialize", () => {
  const body = chatRequestBody({ model: "m" }, [{ role: "user", content: "hi" }]);
  assert.deepEqual(JSON.parse(body), { model: "m", messages: [{ role: "user", content: "hi" }] });
});
