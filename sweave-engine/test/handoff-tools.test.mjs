/**
 * Session handoff v1: engine-native `hand_off` / `report_back`.
 *
 * Both are orchestrator-only; `report_back` is offered only on a turn
 * whose run request carries `handoff_id` (the session was started by a
 * handoff). Calls POST the same internal routes the MCP server uses and
 * return the server's contract line verbatim.
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { createServer } from "node:http";
import { callSweaveTool, sweaveToolsFor } from "../src/sweave.js";
import { toolDefsFor } from "../src/loop.js";

const names = (defs) => defs.map((d) => d.name).sort();

test("orchestrator without handoffId has hand_off but no report_back", () => {
  const n = names(sweaveToolsFor("orchestrator"));
  assert.ok(n.includes("hand_off"));
  assert.ok(!n.includes("report_back"));
});

test("orchestrator with handoffId has report_back", () => {
  assert.ok(names(sweaveToolsFor("orchestrator", { handoffId: "h1" })).includes("report_back"));
  assert.ok(!names(sweaveToolsFor("orchestrator", { handoffId: "" })).includes("report_back"));
});

test("orchestrator is not offered escalate: it would be a notice to itself", () => {
  assert.ok(!names(sweaveToolsFor("orchestrator")).includes("escalate"));
  assert.ok(!names(sweaveToolsFor("orchestrator", { handoffId: "h1" })).includes("escalate"));
});

test("a reported: line counts as success", async () => {
  const line = "reported: h9 (delivered to the session that handed off; do not call report_back again)";
  await withStub({ text: line }, async () => {
    const out = await callSweaveTool(
      "report_back", { status: "completed", summary: "done" }, { delegationId: "t" },
    );
    assert.deepEqual(out, { ok: true, text: line });
  });
});

test("specialist gets escalate only, handoffId or not", () => {
  assert.deepEqual(names(sweaveToolsFor("specialist", { handoffId: "h1" })), ["escalate"]);
});

test("toolDefsFor reads handoff_id from the run body", () => {
  const offered = names(toolDefsFor({ role: "orchestrator", tools: [], handoff_id: "h1" }).sweave);
  assert.ok(offered.includes("report_back"));
});

async function withStub(reply, fn) {
  const seen = [];
  const server = createServer((req, res) => {
    let body = "";
    // Drain unconditionally (keep-alive trap: an unread body corrupts
    // the next request on the same connection).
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

test("callHandOff posts brief and returns server text", async () => {
  await withStub({ text: "queued: h9 session s2" }, async (seen) => {
    const out = await callSweaveTool(
      "hand_off",
      { brief: "Write docs", title: "Docs", reason: "separate" },
      { delegationId: "turn1" },
    );
    assert.deepEqual(out, { ok: true, text: "queued: h9 session s2" });
    assert.equal(seen[0].url, "/api/mcp/handoffs");
    assert.deepEqual(seen[0].body, {
      brief: "Write docs", title: "Docs", reason: "separate", caller_delegation_id: "turn1",
    });
  });
});

test("callReportBack posts report fields; rejected text is not ok", async () => {
  await withStub({ text: "rejected: already reported" }, async (seen) => {
    const out = await callSweaveTool(
      "report_back",
      { status: "completed", summary: "done", outcomes: ["a"] },
      { delegationId: "turn2" },
    );
    assert.deepEqual(out, { ok: false, text: "rejected: already reported" });
    assert.equal(seen[0].url, "/api/mcp/handoffs/report");
    assert.equal(seen[0].body.caller_delegation_id, "turn2");
    assert.equal(seen[0].body.summary, "done");
  });
});

test("hand_off without a brief or identity is rejected locally", async () => {
  let out = await callSweaveTool("hand_off", { brief: "  " }, { delegationId: "t" });
  assert.equal(out.ok, false);
  assert.match(out.text, /^rejected: 'brief'/);
  out = await callSweaveTool("hand_off", { brief: "x" }, { delegationId: null });
  assert.equal(out.ok, false);
  assert.match(out.text, /^rejected: no delegation identity/);
});
