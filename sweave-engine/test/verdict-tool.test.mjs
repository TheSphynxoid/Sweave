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
import { callSweaveTool, sweaveToolsFor } from "../src/sweave.js";
import { toolDefsFor } from "../src/loop.js";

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
