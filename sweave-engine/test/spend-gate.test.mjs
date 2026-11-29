/**
 * Pre-call spend gate (engine protocol v5, spend limits Task 5).
 *
 * Question: does the engine ask Sweave before EVERY provider call, and
 * obey go / wait / halt — failing closed when Sweave cannot answer?
 * Owner of the verdict: sweave/spend/gate.py (POST /api/engine/spend-gate);
 * the engine only obeys. The run body's `spend_gate: true` switches the
 * check on (Python always sends it); without it the loop behaves as v4.
 *
 * Hermetic: one loopback stub serves the provider steps AND the Sweave
 * API; every request body is drained (the keep-alive trap). Poll and
 * retry intervals are shrunk through loopCtx seams; no wall-clock
 * margin assertions.
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import http from "node:http";
import { promises as fs } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { SessionStore } from "../src/sessions.js";
import { runLoop } from "../src/loop.js";

process.env.SWEAVE_API_URL = "http://127.0.0.1:9";

const sse = (res, frames) => {
  res.writeHead(200, { "Content-Type": "text/event-stream" });
  for (const f of frames) res.write(`data: ${f}\n\n`);
  res.write("data: [DONE]\n\n");
  res.end();
};
const text = (t) => JSON.stringify({ choices: [{ delta: { content: t } }] });
const readCall = (id) =>
  JSON.stringify({
    choices: [{ delta: { tool_calls: [{ index: 0, id, type: "function", function: { name: "read", arguments: JSON.stringify({ filePath: "a.txt" }) } }] } }],
  });
const json = (res, code, obj) => {
  res.writeHead(code, { "Content-Type": "application/json" });
  res.end(JSON.stringify(obj));
};

const GO = { verdict: "go", code: null, reason: "", spent_usd: 0, limit_usd: null };
const WAIT = { verdict: "wait", code: null, reason: "Waiting for you", spent_usd: 2, limit_usd: 2 };
const HALT = { verdict: "halt", code: "spend_halted", reason: "Global spending limit reached: $10.00 of $10.00", spent_usd: 10, limit_usd: 10 };

/**
 * `gate(callIndex, body)` returns [httpStatus, verdict] for the n-th
 * gate call; `steps` is the provider script.
 */
async function drive({ steps, gate, body = {} }) {
  const store = new SessionStore(await fs.mkdtemp(join(tmpdir(), "sweave-spend-store-")));
  const session = { id: "eng_spend", messages: [], revert: null, created: Date.now() };
  store.sessions.set(session.id, session);
  store.known.add(session.id);
  const gateCalls = [];
  let providerCalls = 0;
  const server = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (c) => (raw += c));
    req.on("end", () => {
      const parsed = raw ? JSON.parse(raw) : null;
      if (req.url === "/chat/completions") {
        const step = steps[Math.min(providerCalls, steps.length - 1)];
        providerCalls += 1;
        return step(res);
      }
      if (req.method === "POST" && req.url === "/api/engine/spend-gate") {
        gateCalls.push(parsed);
        const [code, verdict] = gate(gateCalls.length - 1, parsed);
        return json(res, code, verdict);
      }
      return json(res, 404, { detail: "stub: unknown " + req.url });
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  const port = server.address().port;
  const prevBase = process.env.SWEAVE_API_URL;
  process.env.SWEAVE_API_URL = `http://127.0.0.1:${port}`;
  const events = [];
  const controller = new AbortController();
  store.append(session, { id: "msg_live", role: "user", content: "go", at: Date.now() });
  try {
    const out = await runLoop({
      session,
      saveSession: async () => {},
      store,
      emit: (e) => events.push(e),
      body: {
        role: "specialist",
        mode: "direct",
        tools: ["read"],
        model: { provider: "test-provider", model_id: "test-model", variant: null },
        permission_map: { read: "allow" },
        max_retries: 0,
        delegation_id: "d_spend",
        spend_gate: true,
        ...body,
      },
      resolved: { baseURL: `http://127.0.0.1:${port}`, key: "k", flavor: "chat", anthropicAuth: null },
      cwd: await fs.mkdtemp(join(tmpdir(), "sweave-spend-")),
      signal: controller.signal,
      isAborted: () => false,
      liveMessageId: "msg_live",
      executeTool: async () => ({ ok: true, output: "file text" }),
      spendPollMs: 5,
      spendRetryMs: 5,
    }).then((r) => ({ r }), (e) => ({ e }));
    return { out, events, gateCalls, providerCalls: () => providerCalls, session };
  } finally {
    controller.abort();
    if (prevBase === undefined) delete process.env.SWEAVE_API_URL;
    else process.env.SWEAVE_API_URL = prevBase;
    await new Promise((r) => server.close(r));
  }
}

const twoSteps = [(res) => sse(res, [readCall("c1")]), (res) => sse(res, [text("done")])];

test("go: the gate is asked before every provider call, at_start first", async () => {
  const { out, gateCalls, providerCalls } = await drive({ steps: twoSteps, gate: () => [200, GO] });
  assert.equal(out.e, undefined, String(out.e));
  assert.equal(providerCalls(), 2);
  assert.equal(gateCalls.length, 2);
  assert.deepEqual(gateCalls[0], { delegation_id: "d_spend", at_start: true });
  assert.deepEqual(gateCalls[1], { delegation_id: "d_spend", at_start: false });
});

test("halt before step 2: spend_halted, one provider call, step 1 kept", async () => {
  const { out, providerCalls, session } = await drive({
    steps: twoSteps,
    gate: (n) => [200, n === 0 ? GO : HALT],
  });
  assert.equal(out.e && out.e.code, "spend_halted");
  assert.match(out.e.message, /Global spending limit reached/);
  assert.match(out.e.message, /partial work is kept/);
  assert.equal(providerCalls(), 1);
  assert.ok(session.messages.some((m) => m.role === "tool"), "step 1's tool result is journaled");
});

test("wait, wait, go: no provider call while waiting; waiting/resumed emitted once", async () => {
  const { out, events, providerCalls, gateCalls } = await drive({
    steps: [(res) => sse(res, [text("done")])],
    gate: (n) => [200, n < 2 ? WAIT : GO],
  });
  assert.equal(out.e, undefined, String(out.e));
  assert.equal(providerCalls(), 1);
  assert.equal(gateCalls.length, 3);
  assert.equal(gateCalls[1].at_start, false, "only the first call is at_start");
  const names = events.map((e) => e.event).filter((e) => e.startsWith("spend."));
  assert.deepEqual(names, ["spend.waiting", "spend.resumed"]);
  const waiting = events.find((e) => e.event === "spend.waiting");
  assert.equal(waiting.spent_usd, 2);
  assert.equal(waiting.limit_usd, 2);
});

test("gate unreachable: fails closed, provider never called", async () => {
  const { out, providerCalls, gateCalls } = await drive({
    steps: twoSteps,
    gate: () => [500, { detail: "boom" }],
  });
  assert.equal(out.e && out.e.code, "spend_gate_unreachable");
  assert.equal(providerCalls(), 0);
  assert.equal(gateCalls.length, 4, "one call + three retries");
});

test("manual compaction is gated: a halt at start means no summary call", async () => {
  const { out, providerCalls } = await drive({
    steps: twoSteps,
    gate: () => [200, HALT],
    body: { compact: {} },
  });
  assert.equal(out.e && out.e.code, "spend_halted");
  assert.equal(providerCalls(), 0);
});

test("no spend_gate flag (or no delegation id): the gate is never asked", async () => {
  const a = await drive({ steps: twoSteps, gate: () => [200, HALT], body: { spend_gate: undefined } });
  assert.equal(a.out.e, undefined, String(a.out.e));
  assert.equal(a.gateCalls.length, 0);
  const b = await drive({ steps: twoSteps, gate: () => [200, HALT], body: { delegation_id: undefined } });
  assert.equal(b.out.e, undefined, String(b.out.e));
  assert.equal(b.gateCalls.length, 0);
});
