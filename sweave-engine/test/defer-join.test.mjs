/**
 * Joined defer on the engine path (CONCURRENT_TOOLS_PLAN Step 3).
 *
 * Contract: when the submit response's resolved `blocking` is true,
 * `callDefer` waits inside its call for the child to settle (poll GET
 * /api/delegations/{id} every 2s, abort-aware), POSTs the `joined`
 * receipt best-effort, and returns the child's result as the tool
 * result: `done:` (output; status included), `failed:` (error) or
 * `timeout:` (still running; no joined POST — the ChatLoop's join
 * still delivers it). Fire-and-forget (`blocking` false/absent)
 * keeps `queued:` with no wait.
 *
 * Owners (AGENTS.md A3): join-settled rule = JOIN_SETTLED_STATUSES
 * (sweave/runtime/delegation_store.py) mirrored here as a named
 * projection (zero-dep Node cannot import it); wait duration = the
 * turn's own turn_timeout (turnDeadlineMs from loop.js's sweaveCtx),
 * never a second number; delivery receipt = the /joined endpoint.
 *
 * Hermetic: a loopback stub plays the Sweave API; no wall-clock
 * assertions (gates + an injected clock drive the deadline tests).
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import http from "node:http";
import { callDefer } from "../src/sweave.js";

/** Set the API base to a stub server for the duration of `fn`. */
async function withStub(handler, fn) {
  const seen = [];
  const server = http.createServer((req, res) => {
    let body = "";
    // Drain unconditionally (keep-alive trap: an unread body corrupts
    // the next request on the same connection).
    req.on("data", (c) => (body += c));
    req.on("end", () => {
      seen.push({
        method: req.method,
        url: req.url,
        body: body ? JSON.parse(body) : null,
      });
      handler(req, res, seen);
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

const json = (res, code, obj) => {
  res.writeHead(code, { "Content-Type": "application/json" });
  res.end(JSON.stringify(obj));
};

/** A stub answering /api/v2/tasks with `blocking` and GETs for the
 *  child record with successive `statuses` (last one repeats; the
 *  child's output/error ride the record as the real one does). */
function childStub({ blocking, statuses, escalationStatus = null }) {
  const childBody = {
    delegation_id: "child-1",
    agent: "backend",
    status: statuses[0],
    output: "built the thing",
    error: "the child's error",
  };
  return { handler, seen: [] };
  function handler(req, res, seen) {
    if (req.method === "POST" && req.url === "/api/v2/tasks") {
      return json(res, 200, { delegation_id: "child-1", blocking });
    }
    if (req.method === "GET" && req.url === "/api/delegations/child-1") {
      const status = statuses.length > 1 ? statuses.shift() : statuses[0];
      return json(res, 200, { ...childBody, status });
    }
    if (
      req.method === "GET" &&
      req.url === "/api/delegations/child-1/escalation"
    ) {
      if (!escalationStatus) return json(res, 404, { detail: "none" });
      return json(res, 200, { status: escalationStatus });
    }
    if (req.method === "POST" && req.url === "/api/delegations/child-1/joined") {
      return json(res, 200, { joined_in_turn: true, created: true });
    }
    return json(res, 404, { detail: "stub: unknown " + req.method + " " + req.url });
  }
}

const rc = (extra = {}) => ({
  delegationId: "parent-1",
  isAborted: () => false,
  signal: null,
  turnDeadlineMs: null,
  ...extra,
});

test("joined defer returns the child's output with the done: prefix and POSTs joined", async () => {
  const stub = childStub({ blocking: true, statuses: ["running", "done"] });
  await withStub(stub.handler, async (seen) => {
    const out = await callDefer(
      { target: "backend", task: "build it" },
      rc(),
    );
    assert.equal(out.ok, true, out.text);
    assert.ok(
      out.text.startsWith("done: child-1 (target=backend, status=done)\n"),
      out.text,
    );
    assert.ok(out.text.includes("built the thing"), out.text);
    const joined = seen.filter((s) => s.url.endsWith("/joined"));
    assert.equal(joined.length, 1, JSON.stringify(seen.map((s) => s.url)));
    assert.deepEqual(joined[0].body, { caller_task_id: "parent-1" });
  });
});

test("a failed child returns failed: with the error text (still ok:true)", async () => {
  const stub = childStub({ blocking: true, statuses: ["failed"] });
  await withStub(stub.handler, async (seen) => {
    const out = await callDefer(
      { target: "backend", task: "build it" },
      rc(),
    );
    assert.equal(out.ok, true, out.text);
    assert.ok(
      out.text.startsWith("failed: child-1 (target=backend)\n"),
      out.text,
    );
    assert.ok(out.text.includes("the child's error"), out.text);
    assert.equal(seen.filter((s) => s.url.endsWith("/joined")).length, 1);
  });
});

test("a review child returns done: with status=review spelled out", async () => {
  const stub = childStub({ blocking: true, statuses: ["review"] });
  await withStub(stub.handler, async () => {
    const out = await callDefer(
      { target: "reviewer", task: "review it" },
      rc(),
    );
    assert.equal(out.ok, true, out.text);
    assert.ok(
      out.text.startsWith("done: child-1 (target=reviewer, status=review)\n"),
      out.text,
    );
  });
});

test("deadline expiry returns timeout:, joined NOT posted", async () => {
  // Injected clock: the second poll reads past the deadline. No
  // wall-clock-margin assertions (the burst-rule clock precedent).
  const stub = childStub({ blocking: true, statuses: ["running"] });
  await withStub(stub.handler, async (seen) => {
    const clock = { t: 1_000_000, calls: 0 };
    const out = await callDefer(
      { target: "backend", task: "build it" },
      rc({
        turnDeadlineMs: 1_002_000,
        now: () => {
          clock.calls += 1;
          return clock.t + clock.calls * 3000; // each read: +3s past the 2s slides
        },
      }),
    );
    assert.equal(out.ok, true, out.text);
    assert.ok(
      out.text.startsWith("timeout: child-1 still running"),
      out.text,
    );
    assert.ok(out.text.includes("do not re-defer"), out.text);
    assert.equal(seen.filter((s) => s.url.endsWith("/joined")).length, 0);
  });
});

test("a pending escalation slides the deadline: no timeout while the child holds", async () => {
  // The child stays running but holds a PENDING escalation: the
  // deadline slides +2000 per poll (the _wait_for_children mirror),
  // so a clock that advances 3s per read never expires while held.
  // Once the escalation is answered, the child settles and the
  // result lands in-hand.
  const stub = childStub({
    blocking: true,
    statuses: ["running", "running", "done"],
    escalationStatus: "pending",
  });
  await withStub(stub.handler, async (seen) => {
    const clock = { calls: 0 };
    const out = await callDefer(
      { target: "backend", task: "build it" },
      rc({
        turnDeadlineMs: 1_002_000,
        now: () => {
          clock.calls += 1;
          return 1_000_000 + clock.calls * 3000;
        },
      }),
    );
    assert.equal(out.ok, true, out.text);
    assert.ok(out.text.startsWith("done: child-1"), out.text);
    assert.equal(seen.filter((s) => s.url.endsWith("/joined")).length, 1);
  });
});

test("fire-and-forget (blocking false) still returns queued:, no polls, no joined POST", async () => {
  const stub = childStub({ blocking: false, statuses: ["done"] });
  await withStub(stub.handler, async (seen) => {
    const out = await callDefer(
      { target: "backend", task: "build it", blocking: false },
      rc(),
    );
    assert.deepEqual(out, { ok: true, text: "queued: child-1 (target=backend)" });
    assert.deepEqual(
      seen.map((s) => s.url),
      ["/api/v2/tasks"],
    );
  });
});

test("the defer reason is posted as `reason`, never as a manifest (v17)", async () => {
  const stub = childStub({ blocking: false, statuses: ["done"] });
  await withStub(stub.handler, async (seen) => {
    await callDefer(
      { target: "backend", task: "build it", reason: "big build", blocking: false },
      rc(),
    );
    assert.equal(seen[0].body.reason, "big build");
    assert.equal(seen[0].body.manifest, undefined);
  });
});

test("abort mid-wait propagates AbortError; no joined POST", async () => {
  const stub = childStub({ blocking: true, statuses: ["running", "running", "running"] });
  await withStub(stub.handler, async (seen) => {
    const controller = new AbortController();
    const run = callDefer(
      { target: "backend", task: "build it" },
      rc({ signal: controller.signal }),
    );
    // Abort after the first unsettled poll has landed.
    const timer = setTimeout(() => controller.abort(), 50);
    await assert.rejects(run, (e) => e.name === "AbortError" || e.code === "aborted");
    clearTimeout(timer);
    assert.equal(seen.filter((s) => s.url.endsWith("/joined")).length, 0);
  });
});

test("submit-time rejection keeps today's pre-wait mapping (ok:false)", async () => {
  // The real server's specialist-busy detail is
  // "rejected: specialist busy: ..." — which carries no
  // loop-detected/depth/budget marker, so rejectedPrefix does NOT fire
  // and the call maps to `error: <detail>`, ok:false (the
  // depth/loop/budget rejections keep `rejected:`). Step 4 renames the
  // classes; today's mapping is pinned here as-is. NOTE: withStub has
  // already drained and JSON-parsed the body, so the handler answers
  // the (req, res) it was handed — it must NOT attach a second
  // data/end pair (that 'end' never fires and the fetch hangs).
  await withStub((req, res) => {
    json(res, 409, { detail: "rejected: specialist busy: backend is still working" });
  }, async (seen) => {
    const out = await callDefer({ target: "backend", task: "build it" }, rc());
    assert.equal(out.ok, false);
    assert.ok(out.text.startsWith("error: rejected: specialist busy"), out.text);
    assert.deepEqual(seen.map((s) => s.url), ["/api/v2/tasks"]);
  });
});

test("GET 404 mid-wait is an error:, not a spin", async () => {
  const stub = childStub({ blocking: true, statuses: ["running"] });
  const prev = stub.handler;
  stub.handler = (req, res, seen) => {
    if (req.method === "GET" && req.url === "/api/delegations/child-1") {
      return json(res, 404, { detail: "Delegation 'child-1' not found" });
    }
    return prev(req, res, seen);
  };
  await withStub(stub.handler, async () => {
    const out = await callDefer({ target: "backend", task: "build it" }, rc());
    assert.equal(out.ok, false);
    assert.ok(out.text.startsWith("error:"), out.text);
  });
});

// ---------------------------------------------------------------------------
// runLoop-driven tests (the real scheduler; defer is `free` in
// TOOL_ACCESS so Step 1's scheduler overlaps them). The stub plays
// BOTH the provider (SSE with tool_calls) and the Sweave API.
// ---------------------------------------------------------------------------

import { promises as fs } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { SessionStore } from "../src/sessions.js";
import { runLoop } from "../src/loop.js";

const sse = (res, frames) => {
  res.writeHead(200, { "Content-Type": "text/event-stream" });
  for (const f of frames) res.write(`data: ${f}\n\n`);
  res.write("data: [DONE]\n\n");
  res.end();
};

const multiCall = (calls) =>
  JSON.stringify({
    choices: [{
      delta: {
        tool_calls: calls.map(([name, args, id], index) => ({
          index, id, type: "function", function: { name, arguments: JSON.stringify(args) },
        })),
      },
    }],
  });
const text = (t) => JSON.stringify({ choices: [{ delta: { content: t } }] });

/** A gate for the child-stub: defer polls block until `open()`. */
function gate() {
  let open;
  const p = new Promise((r) => { open = r; });
  return { p, open };
}

/**
 * Drive runLoop with a stub that serves both the provider steps and
 * the Sweave API. `api(req, body)` answers non-/chat/completions
 * requests; the Sweave API handlers may await `gates` promises so the
 * test controls when children settle. Returns tool entries + seen
 * requests. No wall-clock assertions.
 */
async function driveOrchestrator({ providerSteps, api, body = {} }) {
  const dir = await fs.mkdtemp(join(tmpdir(), "sweave-defer-join-"));
  const store = new SessionStore(await fs.mkdtemp(join(tmpdir(), "sweave-defer-store-")));
  const session = { id: "eng_defer", messages: [], revert: null, created: Date.now() };
  store.sessions.set(session.id, session);
  store.known.add(session.id);

  const seen = [];
  let n = 0;
  const server = http.createServer((req, res) => {
    let reqBody = "";
    // Drain unconditionally (the keep-alive trap).
    req.on("data", (c) => (reqBody += c));
    req.on("end", () => {
      const parsed = reqBody ? JSON.parse(reqBody) : null;
      if (req.url === "/chat/completions") {
        const step = providerSteps[Math.min(n, providerSteps.length - 1)];
        n += 1;
        return step(res);
      }
      return api(req, res, parsed, seen);
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  // The sweave tools read the base from the env (never a live server:
  // a leaked request to the real 8100 answers "parent delegation not
  // found" and the test fails with a stranger's error text).
  const prevBase = process.env.SWEAVE_API_URL;
  process.env.SWEAVE_API_URL = `http://127.0.0.1:${server.address().port}`;

  const events = [];
  const controller = new AbortController();
  store.append(session, { id: "msg_live", role: "user", content: "go", at: Date.now() });
  const loopCtx = {
    session,
    saveSession: async () => {},
    store,
    emit: (e) => events.push(e),
    body: {
      role: "orchestrator", // so defer is offered
      mode: "direct",
      tools: [],
      model: { provider: "test-provider", model_id: "test-model", variant: null },
      permission_map: {},
      max_retries: 0,
      delegation_id: "parent-1",
      ...body,
    },
    resolved: { baseURL: `http://127.0.0.1:${server.address().port}`, key: "k", flavor: "chat", anthropicAuth: null },
    cwd: dir,
    signal: controller.signal,
    isAborted: () => false,
    liveMessageId: "msg_live",
  };
  try {
    const out = await runLoop(loopCtx).then((r) => ({ r }), (e) => ({ e }));
    return {
      ...out,
      events,
      seen,
      toolEntries: session.messages.filter((m) => m.role === "tool"),
    };
  } finally {
    controller.abort();
    if (prevBase === undefined) delete process.env.SWEAVE_API_URL;
    else process.env.SWEAVE_API_URL = prevBase;
    await new Promise((r) => server.close(r));
  }
}

test("runLoop: a tiny turn_timeout expires a still-running joined child into timeout:", async () => {
  // The child never settles while the gate holds; turn_timeout is a
  // fraction of a second, so the deadline expires on the real clock
  // fast (no margin assertion: the deadline either expires or the
  // safety release settles the child and the test fails loudly).
  const g = gate();
  setTimeout(() => g.open(), 2000); // safety release only
  const out = await driveOrchestrator({
    providerSteps: [(res) => sse(res, [multiCall([["defer", { target: "backend", task: "build it" }, "c1"]])]), (res) => sse(res, [text("done")])],
    api: (req, res) => {
      if (req.method === "POST" && req.url === "/api/v2/tasks") {
        return json(res, 200, { delegation_id: "child-t", blocking: true });
      }
      if (req.method === "GET" && req.url === "/api/delegations/child-t") {
        return json(res, 200, { delegation_id: "child-t", status: "running" });
      }
      return json(res, 404, { detail: "stub: unknown " + req.method + " " + req.url });
    },
    body: { turn_timeout: 0.2 }, // 200ms: expires while the child runs
  });
  assert.equal(out.e, undefined, String(out.e));
  const deferEntry = out.toolEntries.find((m) => m.name === "defer");
  assert.ok(deferEntry, "no defer tool entry");
  assert.ok(deferEntry.content.startsWith("timeout: child-t still running"), deferEntry.content);
  assert.ok(deferEntry.content.includes("do not re-defer"), deferEntry.content);
});

test("runLoop: two joined defers in one step overlap (defer is free)", async () => {
  // Both children settle only when BOTH have been polled at least
  // once: a serial scheduler deadlocks here (the second poll never
  // happens until the first defer returns), the scheduler Step 1
  // built overlaps the two waits and passes. The 3s timer is a
  // fail-safe ONLY (concurrent-steps.test.mjs precedent): it releases
  // the gates so a serial implementation FAILS the safetyFired assert
  // instead of hanging the suite. waitDeferJoin sleeps before the
  // first GET, so both first polls land ~2s after submit — inside the
  // fail-safe with headroom; no wall-clock margin is asserted.
  const polled = new Set();
  let submitCount = 0;
  let safetyFired = false;
  const g = gate();
  const release = setInterval(() => {
    if (polled.size >= 2) { clearInterval(release); g.open(); }
  }, 5);
  const safety = setTimeout(() => {
    safetyFired = true;
    clearInterval(release);
    g.open();
  }, 3000);
  const out = await driveOrchestrator({
    providerSteps: [
      (res) => sse(res, [multiCall([
        ["defer", { target: "backend", task: "A" }, "c1"],
        ["defer", { target: "frontend", task: "B" }, "c2"],
      ])]),
      (res) => sse(res, [text("done")]),
    ],
    api: (req, res) => {
      if (req.method === "POST" && req.url === "/api/v2/tasks") {
        // Distinct child ids per submit so each poll is attributable.
        submitCount += 1;
        return json(res, 200, { delegation_id: `child-${submitCount}`, blocking: true });
      }
      if (req.url.startsWith("/api/delegations/child-")) {
        const id = req.url.split("/")[3];
        polled.add(id);
        void g.p.then(() => {
          if (!res.writableEnded) json(res, 200, { delegation_id: id, status: "done", output: "A+B ok" });
        });
        return;
      }
      json(res, 404, { detail: "stub: unknown " + req.method + " " + req.url });
    },
  });
  clearTimeout(safety);
  assert.equal(out.e, undefined, String(out.e));
  assert.ok(!safetyFired, "the safety release fired: the two joined defers did NOT overlap (serial scheduler?)");
  const entries = out.toolEntries.filter((m) => m.name === "defer");
  assert.equal(entries.length, 2);
  assert.ok(entries[0].content.startsWith("done: child-"), entries[0].content);
  assert.ok(entries[1].content.startsWith("done: child-"), entries[1].content);
});
