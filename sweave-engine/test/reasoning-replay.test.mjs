/**
 * Reasoning replay on the chat/completions path (dogfood run 3, 2026-11-30).
 *
 * Question: does a model on an OpenAI-compatible route see its own
 * earlier thinking on later steps? Owner: the history -> provider mapping
 * in src/loop.js (`historyToProviderMessages`). The journal already kept
 * each step's reasoning; the mapping dropped it, so a long tool-heavy
 * turn showed glm-5.3-flash a transcript of itself acting without
 * thinking, and it drifted into 25-token steps with no reasoning (run 3:
 * 8 of 143 orchestrator steps reasoned, 95% of its reads were re-reads).
 *
 * Rule (opencode's): replay the text in the field it ARRIVED in, so a
 * provider that never streams reasoning (OpenAI's own API) never receives
 * an unknown field. Structured `reasoning_details` are not replayed: only
 * their text is kept, and that dialect must be replayed unmodified.
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import http from "node:http";
import { promises as fs } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { SessionStore } from "../src/sessions.js";
import { historyToProviderMessages, runLoop } from "../src/loop.js";

process.env.SWEAVE_API_URL = "http://127.0.0.1:9";

const call = { id: "c1", name: "read", args: { filePath: "a.txt" } };
const assistant = (extra) => ({ id: "m2", role: "assistant", content: "", toolCalls: [call], at: 2, ...extra });
const history = (extra) => [
  { id: "m1", role: "user", content: "go", at: 1 },
  assistant(extra),
  { id: "m3", role: "tool", toolCallId: "c1", name: "read", content: "1: hello", at: 3 },
];
const assistantMsg = (entries) => historyToProviderMessages(entries).find((m) => m.role === "assistant");

test("reasoning is replayed in the field it arrived in", () => {
  assert.equal(assistantMsg(history({ reasoning: "read a first", reasoningField: "reasoning_content" })).reasoning_content, "read a first");
  assert.equal(assistantMsg(history({ reasoning: "read a first", reasoningField: "reasoning" })).reasoning, "read a first");
});

test("no recorded field (legacy entry or a provider that never streamed one): nothing is added", () => {
  const msg = assistantMsg(history({ reasoning: "read a first" }));
  assert.equal("reasoning_content" in msg, false);
  assert.equal("reasoning" in msg, false);
});

test("reasoning from another provider is not replayed (a session that switched model)", () => {
  const entries = history({ reasoning: "think", reasoningField: "reasoning_content", model: "opencode-go/glm-5.3-flash" });
  const msg = (p) => historyToProviderMessages(entries, null, { reasoningProvider: p }).find((m) => m.role === "assistant");
  assert.equal(msg("opencode-go").reasoning_content, "think");
  assert.equal("reasoning_content" in msg("openai"), false);
});

test("structured reasoning_details are not replayed as text", () => {
  const msg = assistantMsg(history({ reasoning: "x", reasoningField: "reasoning_details" }));
  assert.equal("reasoning_details" in msg, false);
  assert.equal("reasoning_content" in msg, false);
});

test("a live turn records the field and the next step's request carries the reasoning", async () => {
  const dir = await fs.mkdtemp(join(tmpdir(), "sweave-reason-"));
  await fs.writeFile(join(dir, "a.txt"), "hello\n");
  const store = new SessionStore(await fs.mkdtemp(join(tmpdir(), "sweave-reason-store-")));
  const session = { id: "eng_reason", messages: [], revert: null, created: Date.now() };
  store.sessions.set(session.id, session);
  store.known.add(session.id);
  store.append(session, { id: "msg_live", role: "user", content: "go", at: Date.now() });
  const frames = [
    [
      JSON.stringify({ choices: [{ delta: { reasoning_content: "read a.txt " } }] }),
      JSON.stringify({ choices: [{ delta: { reasoning_content: "first" } }] }),
      JSON.stringify({ choices: [{ delta: { tool_calls: [{ index: 0, id: "c1", type: "function", function: { name: "read", arguments: "{\"filePath\":\"a.txt\"}" } }] } }] }),
    ],
    [JSON.stringify({ choices: [{ delta: { content: "done" } }] })],
  ];
  const bodies = [];
  let n = 0;
  const server = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (c) => (raw += c));
    req.on("end", () => {
      bodies.push(JSON.parse(raw));
      const step = frames[Math.min(n++, frames.length - 1)];
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      for (const f of step) res.write(`data: ${f}\n\n`);
      res.end("data: [DONE]\n\n");
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  try {
    await runLoop({
      session, saveSession: async () => {}, store, emit: () => {},
      body: {
        role: "specialist", mode: "direct", tools: ["read"],
        model: { provider: "test-provider", model_id: "test-model", variant: null },
        permission_map: { read: "allow" }, max_retries: 0, delegation_id: "d_reason",
      },
      resolved: { baseURL: `http://127.0.0.1:${server.address().port}`, key: "k", flavor: "chat", anthropicAuth: null },
      cwd: dir, signal: new AbortController().signal, isAborted: () => false, liveMessageId: "msg_live",
    });
  } finally {
    server.close();
  }
  const stored = session.messages.find((m) => m.role === "assistant" && m.toolCalls?.length);
  assert.equal(stored.reasoning, "read a.txt first");
  assert.equal(stored.reasoningField, "reasoning_content");
  assert.equal(bodies.length, 2);
  const replayed = bodies[1].messages.find((m) => m.role === "assistant");
  assert.equal(replayed.reasoning_content, "read a.txt first");
});
