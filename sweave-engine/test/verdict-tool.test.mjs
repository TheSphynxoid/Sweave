/**
 * The reviewer's `verdict` tool (slash-commands run 2 finding 1).
 *
 * Offered only to a specialist whose run request carries
 * `review_target` (a reviewer started on a finished task). The call
 * posts /api/mcp/verdict with the caller's own id; the server derives
 * the judged record and answers one contract line.
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { createServer } from "node:http";
import { promises as fs } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { SessionStore } from "../src/sessions.js";
import { callSweaveTool, sweaveToolsFor } from "../src/sweave.js";
import { runLoop, toolDefsFor } from "../src/loop.js";

const names = (defs) => defs.map((d) => d.name).sort();

test("a reviewer with a review target is offered verdict", () => {
  assert.deepEqual(names(sweaveToolsFor("specialist", { reviewTarget: "t1" })), ["escalate", "verdict"]);
});

test("no review target, or the orchestrator: no verdict", () => {
  assert.deepEqual(names(sweaveToolsFor("specialist")), ["escalate"]);
  assert.deepEqual(names(sweaveToolsFor("specialist", { reviewTarget: "" })), ["escalate"]);
  assert.ok(!names(sweaveToolsFor("orchestrator", { reviewTarget: "t1" })).includes("verdict"));
});

test("toolDefsFor reads review_target from the run body", () => {
  const offered = names(toolDefsFor({ role: "specialist", tools: [], review_target: "t1" }).sweave);
  assert.ok(offered.includes("verdict"));
});

async function withStub(reply, fn) {
  const seen = [];
  const server = createServer((req, res) => {
    let body = "";
    // Drain unconditionally (keep-alive trap).
    req.on("data", (c) => (body += c));
    req.on("end", () => {
      seen.push({ url: req.url, body: body ? JSON.parse(body) : null });
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify(reply));
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  const prev = process.env.SWEAVE_API_URL;
  process.env.SWEAVE_API_URL = `http://127.0.0.1:${server.address().port}`;
  try {
    return await fn(seen);
  } finally {
    if (prev === undefined) delete process.env.SWEAVE_API_URL;
    else process.env.SWEAVE_API_URL = prev;
    await new Promise((r) => server.close(r));
  }
}

test("verdict posts the caller's id, never a target", async () => {
  await withStub({ text: "verdict: approve recorded on t1 (backend); the human promotes it." }, async (seen) => {
    const out = await callSweaveTool(
      "verdict",
      { decision: "approve", comments: "fine", confidence: 0.9, target: "someone-else" },
      { delegationId: "rev1" },
    );
    assert.equal(out.ok, true);
    assert.match(out.text, /^verdict: approve/);
    assert.equal(seen[0].url, "/api/mcp/verdict");
    assert.deepEqual(seen[0].body, {
      caller_delegation_id: "rev1", decision: "approve", comments: "fine", confidence: 0.9,
    });
  });
});

test("a rejected verdict is not ok; no identity is rejected locally", async () => {
  await withStub({ text: "rejected: only a reviewer can file a verdict" }, async () => {
    const out = await callSweaveTool("verdict", { decision: "approve" }, { delegationId: "x" });
    assert.equal(out.ok, false);
  });
  const out = await callSweaveTool("verdict", { decision: "approve" }, { delegationId: null });
  assert.equal(out.ok, false);
  assert.match(out.text, /^rejected: no delegation identity/);
});

// Run 3 finding 1 (2026-11-30): `verdict` was OFFERED (the definitions
// above) but the loop's offered-set gate kept its own hand list of
// Sweave tool names that lacked it, so the call was rejected as an
// unknown tool while the same message listed it as offered. The tests
// above covered offering and calling, never the gate between them.
async function reviewerTurnCalling(name, args) {
  const dir = await fs.mkdtemp(join(tmpdir(), "sweave-verdict-"));
  const store = new SessionStore(await fs.mkdtemp(join(tmpdir(), "sweave-verdict-store-")));
  const session = { id: "eng_verdict", messages: [], revert: null, created: Date.now() };
  store.sessions.set(session.id, session);
  store.known.add(session.id);
  store.append(session, { id: "msg_live", role: "user", content: "review", at: Date.now() });
  const call = JSON.stringify({ choices: [{ delta: { tool_calls: [{
    index: 0, id: "c1", type: "function", function: { name, arguments: JSON.stringify(args) },
  }] } }] });
  const done = JSON.stringify({ choices: [{ delta: { content: "filed" } }] });
  let n = 0;
  const server = createServer((req, res) => {
    const frame = n++ === 0 ? call : done;
    req.resume();
    req.on("end", () => {
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      res.write(`data: ${frame}

data: [DONE]

`);
      res.end();
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  const sweaveCalls = [];
  try {
    await runLoop({
      session, saveSession: async () => {}, store, emit: () => {},
      body: {
        role: "specialist", mode: "direct", tools: ["read"], review_target: "t1",
        model: { provider: "test-provider", model_id: "test-model", variant: null },
        permission_map: { read: "allow" }, max_retries: 0, delegation_id: "rev1",
      },
      resolved: { baseURL: `http://127.0.0.1:${server.address().port}`, key: "k", flavor: "chat", anthropicAuth: null },
      cwd: dir, signal: new AbortController().signal, isAborted: () => false, liveMessageId: "msg_live",
      callSweaveTool: async (toolName, toolArgs) => {
        sweaveCalls.push(toolName);
        return { ok: true, text: "verdict: approve recorded on t1" };
      },
    });
  } finally {
    server.close();
  }
  return { sweaveCalls, toolEntries: session.messages.filter((m) => m.role === "tool") };
}

test("a reviewer's verdict call passes the loop's gate and reaches the Sweave tool", async () => {
  const { sweaveCalls, toolEntries } = await reviewerTurnCalling("verdict", { decision: "approve", comments: "ok" });
  assert.deepEqual(sweaveCalls, ["verdict"]);
  assert.equal(toolEntries.length, 1);
  assert.doesNotMatch(toolEntries[0].content, /unknown tool/);
  assert.match(toolEntries[0].content, /^verdict: approve/);
});

