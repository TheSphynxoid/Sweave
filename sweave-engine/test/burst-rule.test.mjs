/**
 * Burst rule for the no-progress trip (2026-09-15, incident b8544168fa59).
 *
 * Five consecutive all-failed iterations trip `no_progress` only when they
 * arrive as a burst: span at or under NO_PROGRESS_BURST_SECONDS (120s). Slow
 * accumulations belong to the failure-volume trip, not the streak.
 *
 * Owner of the rule: `runLoop` in src/loop.js. These tests drive it with an
 * injected clock (`loopCtx.now`), so the 120s window costs no wall time. The
 * old Python test reached the same branch by waiting out a real bash timeout
 * (~120s, the slowest test in the suite by 4x).
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import http from "node:http";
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

const toolCall = (name, args, id) =>
  JSON.stringify({
    choices: [{ delta: { tool_calls: [{ index: 0, id, type: "function", function: { name, arguments: JSON.stringify(args) } }] } }],
  });

const text = (t) => JSON.stringify({ choices: [{ delta: { content: t } }] });

// A read of a file that does not exist: a clean, fast tool failure. Distinct
// paths so the doom-loop guard (identical calls) stays out of the picture.
const failingRead = (i) => (res) => sse(res, [toolCall("read", { filePath: `missing-${i}.txt` }, `call_${i}`)]);

async function drive(steps, clock) {
  const dir = await fs.mkdtemp(join(tmpdir(), "sweave-burst-"));
  const store = new SessionStore(dir);
  const session = { id: "eng_burst", messages: [], revert: null, created: Date.now() };
  store.sessions.set(session.id, session);
  store.known.add(session.id);

  let n = 0;
  const server = http.createServer((req, res) => {
    const step = steps[Math.min(n, steps.length - 1)];
    n += 1;
    req.resume();
    req.on("end", () => step(res));
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));

  const events = [];
  const controller = new AbortController();
  store.append(session, { id: "msg_live", role: "user", content: "go", at: Date.now() });
  const loopCtx = {
    session,
    saveSession: async () => {},
    store,
    emit: (e) => events.push(e),
    body: {
      role: "specialist",
      mode: "direct",
      tools: ["read"],
      model: { provider: "test-provider", model_id: "test-model", variant: null },
      permission_map: { read: { allow: ["*"] } },
      max_retries: 0,
      delegation_id: "d_burst",
    },
    resolved: { baseURL: `http://127.0.0.1:${server.address().port}`, key: "test-key", flavor: "chat", anthropicAuth: null },
    cwd: dir,
    signal: controller.signal,
    isAborted: () => false,
    liveMessageId: "msg_live",
    ...(clock ? { now: () => clock.t } : {}),
  };
  try {
    return { ok: true, result: await runLoop(loopCtx), events };
  } catch (err) {
    return { ok: false, error: err, events };
  } finally {
    controller.abort();
    await new Promise((r) => server.close(r));
  }
}

test("five quick failures trip no_progress", async () => {
  const clock = { t: 1_000_000 };
  const steps = [0, 1, 2, 3, 4].map((i) => (res) => {
    clock.t += 1000; // one second per iteration: a tight loop
    failingRead(i)(res);
  });
  steps.push((res) => sse(res, [text("should not get here")]));
  const run = await drive(steps, clock);
  assert.equal(run.ok, false, "a 5-failure burst inside the window must trip");
  assert.equal(run.error.code, "no_progress");
});

test("a slow fifth failure past the window does not trip", async () => {
  const clock = { t: 1_000_000 };
  const steps = [0, 1, 2, 3].map((i) => (res) => {
    clock.t += 1000;
    failingRead(i)(res);
  });
  steps.push((res) => {
    clock.t += 130_000; // the slow failure: streak span now > 120s
    failingRead(4)(res);
  });
  steps.push((res) => sse(res, [text("SLOW FLAIL SURVIVED")]));
  const run = await drive(steps, clock);
  assert.equal(run.ok, true, run.error?.message);
  assert.equal(run.result.output ?? run.result.text, "SLOW FLAIL SURVIVED");
});

test("with no injected clock the loop uses the real one", async () => {
  // Five instant failures are a burst under the real clock too, so this pins
  // the Date.now fallback without waiting.
  const steps = [0, 1, 2, 3, 4].map((i) => failingRead(i));
  steps.push((res) => sse(res, [text("should not get here")]));
  const run = await drive(steps, null);
  assert.equal(run.ok, false);
  assert.equal(run.error.code, "no_progress");
});
