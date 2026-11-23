/**
 * Repeated-command detector (HARNESS_HARDENING_PLAN A4 — first slice
 * of the PLUGGABLES_PLAN reasoning-loop detector; nudge-only, ruling 4).
 *
 * Question: does a doomed run of the same normalized command with the
 * same outcome ASK a human (keep/stop) instead of burning the window?
 * Owner: runLoop's per-turn bash tracker + the pure helpers in
 * src/loop.js (normalizeCommand, bashOutcome, repeatKey). The ask goes
 * through callEnginePermission (the permission round-trip — an ask,
 * never a kill); "Stop it" ends the turn via the doom-guard reject
 * shape, "Keep waiting" continues.
 *
 * Acceptance fixture (a): synthetic, generated here — mirrors the
 * Step 3 #1 doomed stretch (5f08a13b8ba0): the SAME command core with
 * cosmetic variation (different cd prefix / log file), same outcome.
 * Real trace content is never committed; the shape is all this needs.
 *
 * Hermetic: one loopback stub serves BOTH the provider steps and the
 * Sweave API (the defer-join.test.mjs shape). Stub handlers drain
 * every request body (the keep-alive trap). No wall-clock-margin
 * assertions.
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import http from "node:http";
import { promises as fs } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { SessionStore } from "../src/sessions.js";
import { runLoop, normalizeCommand, bashOutcome, repeatKey } from "../src/loop.js";

// Never reach a live Sweave server (concurrent-steps.test.mjs rule).
process.env.SWEAVE_API_URL = "http://127.0.0.1:9";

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

const json = (res, code, obj) => {
  res.writeHead(code, { "Content-Type": "application/json" });
  res.end(JSON.stringify(obj));
};

/**
 * Drive runLoop against one loopback server that serves the provider
 * steps AND the Sweave API (the permission round-trip). `steps` is
 * the provider script; `answer` is the human's answer to the repeat
 * ask ("Keep waiting" | "Stop it"); `body` rides the /run body;
 * `executeTool` is the loop's tool seam (a fake executor; the real
 * bash tool is never run). Returns { out, events, seen, toolEntries }.
 */
async function drive({ steps, answer = "Keep waiting", body = {}, executeTool } = {}) {
  const dir = await fs.mkdtemp(join(tmpdir(), "sweave-repeat-"));
  const store = new SessionStore(await fs.mkdtemp(join(tmpdir(), "sweave-repeat-store-")));
  const session = { id: "eng_repeat", messages: [], revert: null, created: Date.now() };
  store.sessions.set(session.id, session);
  store.known.add(session.id);

  const seen = [];
  let n = 0;
  const server = http.createServer((req, res) => {
    let reqBody = "";
    // Drain unconditionally (the keep-alive trap — an unread body
    // corrupts the next request on the pooled connection).
    req.on("data", (c) => (reqBody += c));
    req.on("end", () => {
      const parsed = reqBody ? JSON.parse(reqBody) : null;
      if (req.url === "/chat/completions") {
        const step = steps[Math.min(n, steps.length - 1)];
        n += 1;
        return step(res);
      }
      seen.push({ method: req.method, url: req.url, body: parsed });
      if (req.method === "POST" && req.url === "/api/engine/permission") {
        // Poll mode (wait: false): the loop then polls the escalation.
        return json(res, 200, {
          status: "pending", response: null, escalation_id: "e1",
          delegation_id: parsed?.delegation_id ?? null,
        });
      }
      if (req.method === "GET" && req.url === "/api/delegations/d_repeat/escalation") {
        return json(res, 200, { status: "answered", response: answer });
      }
      return json(res, 404, { detail: "stub: unknown " + req.method + " " + req.url });
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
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
      role: "specialist",
      mode: "direct",
      tools: ["bash", "read", "edit", "write", "glob", "grep", "todo", "git"],
      model: { provider: "test-provider", model_id: "test-model", variant: null },
      permission_map: {
        bash: "allow", read: "allow", edit: "allow", write: "allow", glob: "allow", grep: "allow", todo: "allow",
      },
      max_retries: 0,
      delegation_id: "d_repeat",
      ...body,
    },
    resolved: { baseURL: `http://127.0.0.1:${server.address().port}`, key: "k", flavor: "chat", anthropicAuth: null },
    cwd: dir,
    signal: controller.signal,
    isAborted: () => false,
    liveMessageId: "msg_live",
    ...(executeTool ? { executeTool } : {}),
  };
  try {
    const out = await runLoop(loopCtx).then((r) => ({ r }), (e) => ({ e }));
    return {
      out,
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

const bashCall = (command, id) => ["bash", { command }, id];

/** The doomed stretch as a provider script: `n` steps, each one bash
 *  call of the same command core under cosmetic variation (cd prefix
 *  + log file), then a final "done" text step. Each call fails with
 *  the SAME outcome. variant "patterns" varies the --test-name-pattern
 *  value instead — genuinely different probes under (d). */
function doomedSteps(n, { variant = "logs", tool = "bash" } = {}) {
  const steps = [];
  for (let i = 0; i < n; i += 1) {
    const name = variant === "patterns" && i > 0 ? tool : tool;
    const call =
      variant === "logs"
        ? [name, { command: `cd /worktrees/some-task && timeout 35 node --test test/defer-join.test.mjs > /tmp/log${i}.log 2>&1` }, `c${i}`]
        : variant === "patterns"
          ? [name, { command: `cd /worktrees/some-task && timeout 35 node --test --test-name-pattern="case ${i}" test/defer-join.test.mjs` }, `c${i}`]
          : [name, { command: `cd /worktrees/fixed && timeout 35 node --test test/defer-join.test.mjs` }, `c${i}`];
    void name;
    steps.push((res) => sse(res, [multiCall([call])]));
  }
  steps.push((res) => sse(res, [text("giving up")]));
  return steps;
}

/** A fake executor: every bash call settles with the given failure
 *  shape (or success). Returns the executor and the commands seen. */
function fakeExec({ errorText, ok = false, output = "all green" } = {}) {
  const commands = [];
  const exec = async (name, args) => {
    if (name !== "bash") return { ok: true, output: "out" };
    commands.push(String((args || {}).command || ""));
    if (!ok && errorText !== undefined) return { ok: false, error: errorText };
    return { ok: true, output };
  };
  return { exec, commands };
}

// ---------------------------------------------------------------------------
// Pure helpers (the normalization contract, design points 1-2)
// ---------------------------------------------------------------------------

test("normalizeCommand: case, cd prefixes (chained), redirections, whitespace", () => {
  assert.equal(
    normalizeCommand("  CD /c/Users/x && node --test test/a.test.mjs > /tmp/x.log 2>&1; echo done "),
    "node --test test/a.test.mjs ; echo done",
  );
  assert.equal(normalizeCommand("cd a; cd b && pwd 2>&1"), "pwd");
  assert.equal(normalizeCommand("node --test x 2>/dev/null"), "node --test x");
  // Real variation stays distinct: pattern values and timeouts differ.
  assert.notEqual(
    normalizeCommand('timeout 35 node --test --test-name-pattern="a" test/x.mjs'),
    normalizeCommand('timeout 35 node --test --test-name-pattern="b" test/x.mjs'),
  );
  assert.notEqual(
    normalizeCommand("timeout 20 node --test test/x.mjs"),
    normalizeCommand("timeout 35 node --test test/x.mjs"),
  );
});

test("bashOutcome: timed_out / exit N; success and unknown never fingerprint", () => {
  assert.equal(bashOutcome({ ok: false, error: "bash: timed out after 90000ms (partial output kept)" }), "timed_out");
  assert.equal(bashOutcome({ ok: false, error: "bash: exit 1: boom" }), "exit 1");
  assert.equal(bashOutcome({ ok: true, output: "exit 1 in text" }), null);
  assert.equal(bashOutcome({ ok: false, error: "rejected: bash heredocs (<<) are not executed" }), null);
  assert.equal(bashOutcome(null), null);
});

test("repeatKey: same normalized command + outcome pairs; either half missing = null", () => {
  const cmd = "CD /w && timeout 35 node --test test/a.test.mjs > /tmp/l3.log 2>&1";
  const k1 = repeatKey({ ok: false, error: "bash: exit 124: x" }, cmd);
  const k2 = repeatKey(
    { ok: false, error: "bash: exit 124: x" },
    "cd /w && timeout 35 node --test test/a.test.mjs 2>&1 > /tmp/other.log",
  );
  assert.equal(k1, k2);
  assert.ok(k1.startsWith("exit 124|"));
  assert.equal(repeatKey({ ok: true }, cmd), null);
});

// ---------------------------------------------------------------------------
// (a) Acceptance fixture: 5 same-core failing bash calls -> ONE ask
// ---------------------------------------------------------------------------

test("acceptance: 5 same normalized commands, same outcome -> one ask naming command, count 5, outcome", async () => {
  const fx = fakeExec({ errorText: "bash: exit 1: nope" });
  const { out, events, seen } = await drive({
    steps: doomedSteps(5, { variant: "logs" }),
    executeTool: fx.exec,
  });
  assert.equal(out.e, undefined, String(out.e));
  const asked = events.filter((e) => e.event === "loop_repeat_asked");
  assert.equal(asked.length, 1, JSON.stringify(events.map((e) => e.event)));
  assert.equal(asked[0].count, 5);
  assert.equal(asked[0].outcome, "exit 1");
  assert.equal(asked[0].threshold, 5);
  assert.ok(asked[0].command.includes("node --test test/defer-join.test.mjs"), asked[0].command);
  assert.ok(!asked[0].command.includes("cd /worktrees"), "the ask names the normalized command, not the cd prefix");
  // The question names agent + command + count + outcome (the ask body).
  const askPost = seen.find((s) => s.url === "/api/engine/permission");
  assert.ok(askPost, "no engine-permission POST");
  assert.deepEqual(askPost.body.options, ["Keep waiting", "Stop it"]);
  assert.ok(!JSON.stringify(askPost.body).toLowerCase().includes("always allow"), "the ask must not offer always-allow");
  assert.match(askPost.body.question, /same command 5 times/);
  assert.match(askPost.body.question, /exit 1/);
  assert.match(askPost.body.question, /node --test test\/defer-join\.test\.mjs/);
  assert.equal(askPost.body.metadata.kind, "loop_repeat");
  // The stub answered "Keep waiting": the loop continued and finished.
  assert.equal(out.r.output, "giving up");
});

test("the ask fires once per turn even when the streak continues past it", async () => {
  const fx = fakeExec({ errorText: "bash: exit 1: nope" });
  const { events } = await drive({
    steps: doomedSteps(9, { variant: "logs" }),
    executeTool: fx.exec,
  });
  const asked = events.filter((e) => e.event === "loop_repeat_asked");
  assert.equal(asked.length, 1, "one ask per key per turn");
  assert.equal(asked[0].count, 5);
  const answered = events.filter((e) => e.event === "loop_repeat_answered");
  assert.deepEqual(answered.map((e) => e.answer), ["keep"]);
});

// ---------------------------------------------------------------------------
// (b) success never loops, (c) different outcomes, (d) different commands
// ---------------------------------------------------------------------------

test("(b) the same command succeeding 5x never fires", async () => {
  const fx = fakeExec({ ok: true });
  const { events, seen } = await drive({
    steps: doomedSteps(5, { variant: "fixed" }),
    executeTool: fx.exec,
  });
  assert.equal(events.filter((e) => e.event === "loop_repeat_asked").length, 0);
  assert.equal(seen.filter((s) => s.url === "/api/engine/permission").length, 0);
});

test("(c) the same command failing in different ways (exit 1, 124, 1) never fires", async () => {
  const outcomes = ["bash: exit 1: a", "bash: exit 124: a", "bash: exit 1: a"];
  let i = 0;
  const exec = async (name, args) => {
    if (name !== "bash") return { ok: true, output: "out" };
    const err = outcomes[Math.min(i, outcomes.length - 1)];
    i += 1;
    return { ok: false, error: err };
  };
  const { events } = await drive({
    steps: doomedSteps(3, { variant: "fixed" }),
    executeTool: exec,
  });
  assert.equal(events.filter((e) => e.event === "loop_repeat_asked").length, 0);
});

test("(d) the same failure but genuinely different commands (pattern varies) never fires", async () => {
  const fx = fakeExec({ errorText: "bash: exit 1: nope" });
  const { events } = await drive({
    steps: doomedSteps(6, { variant: "patterns" }),
    executeTool: fx.exec,
  });
  assert.equal(events.filter((e) => e.event === "loop_repeat_asked").length, 0);
  // NO_PROGRESS_LIMIT = 5 ends the turn after 5 failed iterations
  // (the volume trip outranks further probing), so exactly 5 bash
  // calls run here — the assert proves none of them looped.
  assert.equal(fx.commands.length, 5, `bash calls seen: ${fx.commands.length}`);
  assert.notEqual(normalizeCommand(fx.commands[0]), normalizeCommand(fx.commands[1]));
});

// ---------------------------------------------------------------------------
// (e) threshold override: 2 fires at 2; absent = 5
// ---------------------------------------------------------------------------

test("(e) a run-body threshold of 2 fires at 2", async () => {
  const fx = fakeExec({ errorText: "bash: exit 2: nope" });
  const { events } = await drive({
    steps: doomedSteps(2, { variant: "fixed" }),
    executeTool: fx.exec,
    body: { repeat_command_threshold: 2 },
  });
  const asked = events.filter((e) => e.event === "loop_repeat_asked");
  assert.equal(asked.length, 1);
  assert.equal(asked[0].threshold, 2);
  assert.equal(asked[0].count, 2);
});

test("(e) absent threshold = the default 5 (4 same calls stay silent)", async () => {
  const fx = fakeExec({ errorText: "bash: exit 3: nope" });
  const { events } = await drive({
    steps: doomedSteps(4, { variant: "fixed" }),
    executeTool: fx.exec,
  });
  assert.equal(events.filter((e) => e.event === "loop_repeat_asked").length, 0);
});

// ---------------------------------------------------------------------------
// (f) answer mapping: keep continues; stop ends the turn (reject shape)
// ---------------------------------------------------------------------------

test("(f) 'Stop it' ends the turn with the reject shape and emits answered", async () => {
  const fx = fakeExec({ errorText: "bash: exit 1: nope" });
  const { out, events } = await drive({
    // Distinct logs (the doomed-stretch shape): identical args would
    // trip the doom guard at 3 and pre-empt this detector.
    steps: doomedSteps(5, { variant: "logs" }),
    executeTool: fx.exec,
    answer: "Stop it",
  });
  assert.ok(out.e, "the turn should have thrown");
  assert.equal(out.e.code, "repeated_command");
  assert.match(String(out.e.message), /repeated_command/);
  assert.match(String(out.e.message), /5x/);
  assert.match(String(out.e.message), /exit 1/);
  const answered = events.filter((e) => e.event === "loop_repeat_answered");
  assert.deepEqual(answered.map((e) => e.answer), ["stop"]);
  // The handoff rides the trip (the doom-guard emit pattern).
  const handoff = events.find((e) => e.event === "step.boundary" && e.reason === "repeated_command");
  assert.ok(handoff, "no repeated_command handoff emitted");
  assert.ok(handoff.handoff, "the handoff payload carries the resumption record");
});

test("(f) asked + answered ride the emitted stream in order", async () => {
  const fx = fakeExec({ errorText: "bash: exit 1: nope" });
  const { events } = await drive({
    steps: doomedSteps(5, { variant: "logs" }),
    executeTool: fx.exec,
  });
  const names = events.map((e) => e.event);
  const ai = names.indexOf("loop_repeat_asked");
  const bi = names.indexOf("loop_repeat_answered");
  assert.ok(ai !== -1 && bi !== -1, `missing events: ${names.join(",")}`);
  assert.ok(ai < bi, "asked must precede answered");
});
