/**
 * A provider response with NOTHING in it must not be scored as a
 * completed turn (2026-10-05, EspritMarket-20261002-114256-77b487).
 *
 * `runLoop`'s only completion test is `stepCalls.length === 0`
 * (loop.js:752). That is a ONE-SIDED test: "no tool calls" usually
 * means the model finished, but it cannot tell that apart from the
 * provider having returned an empty body. Every transport returns its
 * parse result unconditionally -- responses.js:305, messages.js:465,
 * loop.js:359 -- so a 200 whose stream carried no recognisable frame
 * arrives as `{ text: "", calls: [], usage: null }`, passes the
 * completion test, and the turn is recorded as a SUCCESS with
 * `error: null`.
 *
 * Observed live, four times, all laundered to success:
 *   5e183496321f  400s hang  last reasoning delta ends "…regression risk."
 *   a54fe3d57a99  153s hang  last reasoning delta ends "Wait, actually, let"
 *   d1e2bb47a7bb  420s hang  last reasoning delta ends "Let me read these files."
 *   b4bd827b7207   32s hang  zero deltas ever
 * A stream cut mid-word is not a model choosing to stop; the upstream
 * severed it and held the socket open. With no timeout anywhere in the
 * engine (responses.js:195 passes only the turn-abort signal), the read
 * blocks until the gateway reaps the idle connection.
 *
 * The harm is the REPORTING, not the lost work: the orchestrator read
 * three dead delegations as three successful ones and moved on. The
 * existing trip paths (loop.js:673 max_steps, :940 no_progress, :947
 * failure_volume) all fail loud WITH a handoffPayload; this path exits
 * through the one branch that claims success.
 *
 * A step that produced no text, no reasoning, no tool call and no usage
 * is not a completion. It must not resolve as one.
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import http from "node:http";
import { promises as fs } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { SessionStore } from "../src/sessions.js";
import { runLoop } from "../src/loop.js";

// One scripted provider response per request, in order.
const sse = (res, frames) => {
  res.writeHead(200, { "Content-Type": "text/event-stream" });
  for (const f of frames) res.write(`data: ${f}\n\n`);
  res.write("data: [DONE]\n\n");
  res.end();
};

const toolCallFrame = (name, args, id) =>
  JSON.stringify({
    choices: [{ delta: { tool_calls: [{ index: 0, id, type: "function", function: { name, arguments: JSON.stringify(args) } }] } }],
  });

const textFrame = (t) => JSON.stringify({ choices: [{ delta: { content: t } }] });

const SCRIPTS = {
  // A step that calls a tool -> the loop iterates (the "work" step).
  tool: (name = "grep", args = { pattern: "needle" }) => (res) => sse(res, [toolCallFrame(name, args, "call_1")]),
  // A normal final answer: text only, no tool calls.
  text: (t) => (res) => sse(res, [textFrame(t)]),
  // The bug: 200, stream opens, NOTHING recognisable arrives, socket closes.
  empty: (res) => {
    res.writeHead(200, { "Content-Type": "text/event-stream" });
    res.end();
  },
  // The parse-drop shape: frames arrive but none parse. loop.js:321-325
  // swallows an unparseable `data:` line with `continue`, so a gateway
  // body the parser does not understand becomes indistinguishable from
  // silence -- the b4bd827b7207 shape (32s, zero deltas).
  garbage: (res) => {
    res.writeHead(200, { "Content-Type": "text/event-stream" });
    res.write("data: <html>502 Bad Gateway</html>\n\n");
    res.write("data: not-json-at-all\n\n");
    res.write("data: [DONE]\n\n");
    res.end();
  },
  // The nvidia shape: headers sent, connection held open, nothing ever
  // arrives. Without an idle bound `reader.read()` parks here until the
  // gateway reaps the socket — 420s / 400s / 153s observed live.
  stallForever: (res) => {
    res.writeHead(200, { "Content-Type": "text/event-stream" });
    res.write(": keepalive\n\n"); // SSE comment: bytes, but no frame
  },
  // Bytes keep arriving, each gap under the idle bound. Must survive a
  // total duration many times the bound.
  dribble: (text, chunks, gapMs) => (res) => {
    res.writeHead(200, { "Content-Type": "text/event-stream" });
    const per = Math.ceil(text.length / chunks);
    let off = 0;
    const tick = () => {
      if (off >= text.length) {
        res.write("data: [DONE]\n\n");
        res.end();
        return;
      }
      res.write(`data: ${textFrame(text.slice(off, off + per))}\n\n`);
      off += per;
      setTimeout(tick, gapMs);
    };
    tick();
  },
};

/** Start a fake OpenAI-compatible /chat/completions endpoint. */
async function fakeProvider(steps) {
  const seen = [];
  let n = 0;
  const server = http.createServer((req, res) => {
    const step = steps[Math.min(n, steps.length - 1)];
    n += 1;
    seen.push(n);
    req.resume();
    req.on("end", () => step(res));
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  return { baseURL: `http://127.0.0.1:${server.address().port}`, seen, close: () => new Promise((r) => server.close(r)) };
}

async function drive(steps, opts = {}) {
  const dir = await fs.mkdtemp(join(tmpdir(), "sweave-empty-"));
  const store = new SessionStore(dir);
  const session = { id: "eng_empty", messages: [], revert: null, created: Date.now() };
  store.sessions.set(session.id, session);
  store.known.add(session.id);

  const provider = await fakeProvider(steps);
  const events = [];
  const controller = new AbortController();
  const liveMessageId = "msg_live";
  store.append(session, { id: liveMessageId, role: "user", content: "go", at: Date.now() });

  const loopCtx = {
    session,
    saveSession: async () => {},
    store,
    emit: (e) => events.push(e),
    body: {
      role: "specialist",
      mode: "direct",
      tools: ["grep"],
      model: { provider: "test-provider", model_id: "test-model", variant: null },
      permission_map: { grep: { allow: ["*"] } },
      max_retries: opts.maxRetries ?? 0,
      delegation_id: "d_test",
      ...(opts.idleTimeoutMs === undefined ? {} : { provider_idle_timeout_ms: opts.idleTimeoutMs }),
    },
    resolved: { baseURL: provider.baseURL, key: "test-key", flavor: "chat", anthropicAuth: null },
    cwd: dir,
    signal: controller.signal,
    isAborted: () => false,
    liveMessageId,
  };

  try {
    const result = await runLoop(loopCtx);
    return { ok: true, result, events, requests: provider.seen.length };
  } catch (err) {
    return { ok: false, error: err, events, requests: provider.seen.length };
  } finally {
    controller.abort();
    await provider.close();
  }
}

const boundaries = (events) => events.filter((e) => e.event === "step.boundary");
const finalBoundary = (events) => boundaries(events).slice(-1)[0];

// ---------------------------------------------------------------------
// THE REGRESSION. Fails today: runLoop resolves with output "".
// ---------------------------------------------------------------------
test("an empty provider step must NOT resolve as a completed turn", async () => {
  const run = await drive([SCRIPTS.tool(), SCRIPTS.empty]);
  assert.equal(
    run.ok,
    false,
    "runLoop resolved as SUCCESS on a provider step that produced no text, " +
      "no reasoning, no tool call and no usage -- the delegation would be " +
      "recorded done/review with error:null and only earlier narration as output",
  );
  assert.match(String(run.error?.message || ""), /empty|produced nothing|no output/i);
});

test("a step whose frames all fail to parse must NOT resolve as completed", async () => {
  const run = await drive([SCRIPTS.tool(), SCRIPTS.garbage]);
  assert.equal(run.ok, false, "runLoop resolved on a stream whose every frame was unparseable");
});

// ---------------------------------------------------------------------
// Controls: a real completion must keep working, and must still report
// reason "done". These are green today and must stay green.
// ---------------------------------------------------------------------
test("a normal text-only final answer still completes with reason=done", async () => {
  const run = await drive([SCRIPTS.tool(), SCRIPTS.text("VERDICT: the role claim checks out.")]);
  assert.equal(run.ok, true, `expected success, got: ${run.error?.message}`);
  assert.match(run.result.output, /VERDICT: the role claim checks out\./);
  assert.equal(finalBoundary(run.events).reason, "done");
});

test("an immediate empty first step must NOT resolve as completed", async () => {
  const run = await drive([SCRIPTS.empty]);
  assert.equal(run.ok, false, "runLoop resolved on an empty FIRST step (no prior work at all)");
});

// ---------------------------------------------------------------------
// The diagnostic that makes the failure legible: the trip must emit a
// handoff record like every other trip path, so the trace names what
// ran instead of showing a clean reason=done.
// ---------------------------------------------------------------------
test("the trip records a handoff, so the trace shows what ran", async () => {
  const run = await drive([SCRIPTS.tool(), SCRIPTS.empty]);
  assert.equal(run.ok, false);
  const last = finalBoundary(run.events);
  assert.notEqual(last.reason, "done", "boundary still says done");
  assert.ok(last.handoff, "no handoff record on the boundary");
  assert.ok(
    Number(last.handoff?.toolCalls) >= 1,
    `handoff lost the tool calls that DID run: ${JSON.stringify(last.handoff)}`,
  );
});

// ---------------------------------------------------------------------
// The retry budget: bounded, and actually spent before the trip. A
// deterministic blank must not spin to the iteration ceiling.
// ---------------------------------------------------------------------
test("the empty step is retried a bounded number of times, then trips", async () => {
  const run = await drive([SCRIPTS.tool(), SCRIPTS.empty]);
  assert.equal(run.ok, false);
  // 1 tool step + EMPTY_STEP_RETRIES(3) retries + the attempt that trips.
  assert.equal(run.requests, 5, `expected 5 provider requests, saw ${run.requests}`);
  const empties = boundaries(run.events).filter((b) => b.reason === "empty");
  assert.equal(empties.length, 4, `expected 4 empty boundaries, saw ${empties.length}`);
});

test("one blank between real work is absorbed, not fatal", async () => {
  // A single transient blank must not cost the turn: the guard is
  // consecutive-empty, and a productive step resets it.
  const run = await drive([SCRIPTS.tool(), SCRIPTS.empty, SCRIPTS.text("recovered")]);
  assert.equal(run.ok, true, `expected success, got: ${run.error?.message}`);
  assert.match(run.result.output, /recovered/);
});

// ---------------------------------------------------------------------
// The idle guard bounds SILENCE, not turn length. These two pin that
// distinction, because the wrong reading of the cap (total attempt
// duration) would kill every long generation.
// ---------------------------------------------------------------------
test("a stream that goes silent past the bound fails as a stall, not a completion", async () => {
  const run = await drive([SCRIPTS.stallForever], { idleTimeoutMs: 250, maxRetries: 0 });
  assert.equal(run.ok, false, "a silent stream resolved as a completed turn");
  assert.match(String(run.error?.message || ""), /stalled|no bytes/i);
});

test("a long stream that keeps delivering bytes is NOT killed", async () => {
  // Total duration (~400ms) exceeds the idle bound (200ms); the gap
  // between chunks (40ms) is far under it. Measures the gap, not the
  // clock. The headroom is deliberate: the bound has no tolerance, so
  // a gap EQUAL to it trips — which is why the shipped default sits
  // two orders of magnitude above any observed productive gap.
  const run = await drive([SCRIPTS.dribble("a slow but live answer", 10, 40)], {
    idleTimeoutMs: 200,
    maxRetries: 0,
  });
  assert.equal(run.ok, true, `a progressing stream was killed: ${run.error?.message}`);
  assert.match(run.result.output, /a slow but live answer/);
});