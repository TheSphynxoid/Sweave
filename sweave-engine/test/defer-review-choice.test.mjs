/**
 * Defer review-choice validation on the engine path (v20, 2026-12-01).
 *
 * Contract: `defer` accepts an optional `review` boolean (omitted =
 * reviewed as today; true = explicit ask; false = no automatic
 * reviewer — the task still lands in review for the human to promote)
 * and an optional `review_reason` string. A skip without a non-empty
 * reason is refused at the boundary with the locked string; the
 * reason alone is refused (it only accompanies an explicit choice);
 * a reason over 2000 chars is refused (report_back's summary bound —
 * an LLM-supplied string persisted on the record).
 *
 * The reject strings here are IDENTICAL to the MCP server's
 * (sweave/mcp/__init__.py `_defer`) — contract parity, the ask_human
 * batch discipline. These tests pin both sides' wording: editing one
 * without the other fails a test on its own path.
 *
 * Hermetic: the validation rejections return before any HTTP call, so
 * they need no stub; the passthrough cases use a loopback stub that
 * plays POST /api/v2/tasks.
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import http from "node:http";
import { callDefer } from "../src/sweave.js";

const rc = (extra = {}) => ({
  delegationId: "parent-1",
  isAborted: () => false,
  signal: null,
  turnDeadlineMs: null,
  ...extra,
});

/** A stub answering POST /api/v2/tasks (queued, no join). */
async function withStub(fn) {
  const seen = [];
  const server = http.createServer((req, res) => {
    let body = "";
    // Drain unconditionally (keep-alive trap: an unread body corrupts
    // the next request on the same connection).
    req.on("data", (c) => (body += c));
    req.on("end", () => {
      seen.push({ method: req.method, url: req.url, body: JSON.parse(body) });
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ delegation_id: "child-1", blocking: false }));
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

const deferArgs = (extra = {}) => ({
  target: "backend",
  task: "do it",
  ...extra,
});

test("review false without a reason is refused with the locked string", async () => {
  const out = await callDefer(deferArgs({ review: false }), rc());
  assert.equal(out.ok, false);
  assert.equal(out.text, "rejected: 'review_reason' is required when review is false");
});

test("review false with a whitespace-only reason is refused the same way", async () => {
  const out = await callDefer(
    deferArgs({ review: false, review_reason: "   " }),
    rc(),
  );
  assert.equal(out.ok, false);
  assert.equal(out.text, "rejected: 'review_reason' is required when review is false");
});

test("review_reason without an explicit review is refused", async () => {
  const out = await callDefer(deferArgs({ review_reason: "why" }), rc());
  assert.equal(out.ok, false);
  assert.equal(
    out.text,
    "rejected: 'review_reason' is only valid when 'review' is stated (pass review: true or review: false)",
  );
});

test("non-bool review is refused", async () => {
  const out = await callDefer(deferArgs({ review: "yes please" }), rc());
  assert.equal(out.ok, false);
  assert.equal(
    out.text,
    "rejected: 'review' must be a boolean when present (true = reviewer starts as today, false = no automatic reviewer; omitted = reviewed as today)",
  );
});

test("non-string review_reason is refused", async () => {
  const out = await callDefer(
    deferArgs({ review: true, review_reason: 42 }),
    rc(),
  );
  assert.equal(out.ok, false);
  assert.equal(out.text, "rejected: 'review_reason' must be a string when present");
});

test("a reason over the 2000-char bound is refused; 2000 passes", async () => {
  const out = await callDefer(
    deferArgs({ review: false, review_reason: "x".repeat(2001) }),
    rc(),
  );
  assert.equal(out.ok, false);
  assert.equal(
    out.text,
    "rejected: 'review_reason' must be at most 2000 characters when present",
  );

  await withStub(async (seen) => {
    const ok = await callDefer(
      deferArgs({ review: false, review_reason: "x".repeat(2000) }),
      rc(),
    );
    assert.equal(ok.ok, true, ok.text);
    assert.equal(seen[0].body.review, false);
    assert.equal(seen[0].body.review_reason, "x".repeat(2000));
  });
});

test("review false with a reason posts both and returns queued:", async () => {
  await withStub(async (seen) => {
    const out = await callDefer(
      deferArgs({ review: false, review_reason: "cosmetic; human reviews it" }),
      rc(),
    );
    assert.equal(out.ok, true, out.text);
    assert.ok(out.text.startsWith("queued: child-1 (target=backend)"), out.text);
    assert.equal(seen[0].body.review, false);
    assert.equal(seen[0].body.review_reason, "cosmetic; human reviews it");
  });
});

test("review true without a reason posts review only (no reason slot)", async () => {
  await withStub(async (seen) => {
    const out = await callDefer(deferArgs({ review: true }), rc());
    assert.equal(out.ok, true, out.text);
    assert.equal(seen[0].body.review, true);
    assert.equal("review_reason" in seen[0].body, false);
  });
});

test("an omitted choice posts neither slot (unchanged behavior)", async () => {
  await withStub(async (seen) => {
    const out = await callDefer(deferArgs(), rc());
    assert.equal(out.ok, true, out.text);
    assert.equal("review" in seen[0].body, false);
    assert.equal("review_reason" in seen[0].body, false);
  });
});

// JSON null reads as ABSENT on both mirrors (N1, patch 2026-12-01):
// MCP's args.get() maps null to None; the engine's nullish checks
// match, so the two defer surfaces cannot fork the accept/reject
// decision on an explicit null.

test("review null alone is absent — queued, no slots posted", async () => {
  await withStub(async (seen) => {
    const out = await callDefer(deferArgs({ review: null }), rc());
    assert.equal(out.ok, true, out.text);
    assert.equal("review" in seen[0].body, false);
    assert.equal("review_reason" in seen[0].body, false);
  });
});

test("review_reason null alone is absent too — queued, no slots posted", async () => {
  await withStub(async (seen) => {
    const out = await callDefer(deferArgs({ review_reason: null }), rc());
    assert.equal(out.ok, true, out.text);
    assert.equal("review" in seen[0].body, false);
    assert.equal("review_reason" in seen[0].body, false);
  });
});

test("review null and review_reason null together are both absent", async () => {
  await withStub(async (seen) => {
    const out = await callDefer(
      deferArgs({ review: null, review_reason: null }),
      rc(),
    );
    assert.equal(out.ok, true, out.text);
    assert.equal("review" in seen[0].body, false);
    assert.equal("review_reason" in seen[0].body, false);
  });
});

test("review null is ABSENT, so a real reason beside it is still an orphan", async () => {
  const out = await callDefer(
    deferArgs({ review: null, review_reason: "why" }),
    rc(),
  );
  assert.equal(out.ok, false);
  assert.equal(
    out.text,
    "rejected: 'review_reason' is only valid when 'review' is stated (pass review: true or review: false)",
  );
});

test("review false with a null reason is refused with the locked string", async () => {
  const out = await callDefer(
    deferArgs({ review: false, review_reason: null }),
    rc(),
  );
  assert.equal(out.ok, false);
  assert.equal(out.text, "rejected: 'review_reason' is required when review is false");
});

test("review true with a null reason posts review only (no reason slot)", async () => {
  await withStub(async (seen) => {
    const out = await callDefer(
      deferArgs({ review: true, review_reason: null }),
      rc(),
    );
    assert.equal(out.ok, true, out.text);
    assert.equal(seen[0].body.review, true);
    assert.equal("review_reason" in seen[0].body, false);
  });
});
