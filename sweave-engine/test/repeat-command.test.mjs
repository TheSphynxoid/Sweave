/**
 * Repeated-command detector (HARNESS_HARDENING_PLAN A4 — first slice
 * of the PLUGGABLES_PLAN reasoning-loop detector; nudge-only, ruling 4;
 * outcome-inclusive per user ruling B, 2026-11-23).
 *
 * Question: does a doomed run of the same normalized command core —
 * WHATEVER the tool reported, success included — ASK a human
 * (keep/stop) instead of burning the window? Owner: runLoop's
 * per-turn bash tracker + the pure helpers in src/loop.js
 * (normalizeCommand, bashOutcome, repeatKey). The ask goes through
 * callEnginePermission (the permission round-trip — an ask, never a
 * kill); "Stop it" ends the turn via the doom-guard reject shape,
 * "Keep waiting" continues.
 *
 * WHY outcome-inclusive: the Step 3 #1 doomed stretch (trace
 * 5f08a13b8ba0) was 77 consecutive same-core probes the TOOL reported
 * as success — each a `;`-chain ending `echo "exit=$?"`, so the chain
 * exited 0 while the wrapped test was what timed out. A failure-keyed
 * detector cannot see exactly the run A4 exists for ("nobody was told
 * it was stuck"). "ok" is a bucket, not an exemption.
 *
 * Acceptance fixture (a): CUT FROM THE REAL TRACE (user-ruled) —
 * test/fixtures/step3-repeat-cut.json holds the tool.started +
 * tool.completed events of 6 consecutive doomed-stretch bash probes
 * (raw indices 10673-10695) with the interleaved write that sits
 * between two of them (it must NOT reset the streak). The test
 * replays the cut's (command, tool-reported outcome) pairs through
 * drive() via a fake exec; no other trace content is committed.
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
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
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
 *  + log file), then a final "done" text step. variant "patterns"
 *  varies the --test-name-pattern value instead — genuinely different
 *  probes under (d); variant "fixed" keeps identical args; variant
 *  "tails" varies only the `;`-tail (the head and pattern value stay —
 *  the same-core case the real stretch exhibits). */
function doomedSteps(n, { variant = "logs", tool = "bash" } = {}) {
  const steps = [];
  for (let i = 0; i < n; i += 1) {
    const call =
      variant === "logs"
        ? [tool, { command: `cd /worktrees/some-task && timeout 35 node --test test/defer-join.test.mjs > /tmp/log${i}.log 2>&1` }, `c${i}`]
        : variant === "patterns"
          ? [tool, { command: `cd /worktrees/some-task && timeout 35 node --test --test-name-pattern="case ${i}" test/defer-join.test.mjs` }, `c${i}`]
          : variant === "tails"
            ? [tool, { command: `cd /worktrees/some-task && timeout 35 node --test test/defer-join.test.mjs > /tmp/t${i}.log 2>&1; echo "exit=$?"; grep tests /tmp/t${i}.log | head -3` }, `c${i}`]
            : [tool, { command: `cd /worktrees/fixed && timeout 35 node --test test/defer-join.test.mjs` }, `c${i}`];
    steps.push((res) => sse(res, [multiCall([call])]));
  }
  steps.push((res) => sse(res, [text("giving up")]));
  return steps;
}

/** A fake executor: every bash call settles with the given shape
 *  (success or a named failure). Returns the commands seen. */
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

/** Read the committed trace cut (the acceptance fixture). */
async function loadCut() {
  const here = dirname(fileURLToPath(import.meta.url));
  const raw = await fs.readFile(join(here, "fixtures", "step3-repeat-cut.json"), "utf8");
  const arr = JSON.parse(raw);
  // Entry 0 is the provenance header; the rest are the raw trace events.
  return arr.slice(1);
}

/** Map a cut event's tool-reported outcome to a settled shape (the
 *  mapping the fake exec uses to replay the real trace): state.exit 0
 *  => success; state.exit N != 0 => `bash: exit N`; a completed event
 *  with no exit field but an error => mapped from the error text. */
function settledOf(ev) {
  const st = ev?.state || {};
  const exit = st.exit;
  if (typeof exit === "number" && exit !== 0) return { ok: false, error: `bash: exit ${exit}: (from trace)` };
  if (typeof exit === "number" && exit === 0) return { ok: true, output: st.output || "" };
  const err = typeof st.error === "string" ? st.error : "";
  return { ok: false, error: err || "unknown failure (from trace)" };
}

// ---------------------------------------------------------------------------
// Pure helpers (the normalization + OUTCOME-INCLUSIVE bucket contract)
// ---------------------------------------------------------------------------

test("normalizeCommand: case, cd prefixes (chained), redirections, `;` tail, pattern value", () => {
  assert.equal(
    normalizeCommand("  CD /c/Users/x && node --test test/a.test.mjs > /tmp/x.log 2>&1; echo done "),
    "node --test test/a.test.mjs",
  );
  assert.equal(normalizeCommand("cd a; cd b && pwd 2>&1"), "pwd");
  assert.equal(normalizeCommand("node --test x 2>/dev/null"), "node --test x");
  // The `;` tail is how the probe READ its result, not what ran.
  assert.equal(
    normalizeCommand('timeout 35 node --test x.mjs > /tmp/a.log 2>&1; echo "exit=$?"; grep tests /tmp/a.log | head -3'),
    "timeout 35 node --test x.mjs",
  );
  // The pattern VALUE is the doomed stretch's own variation; the flag stays.
  assert.equal(
    normalizeCommand('timeout 35 node --test --test-name-pattern="a" test/x.mjs'),
    normalizeCommand('timeout 35 node --test --test-name-pattern="b" test/x.mjs'),
  );
  // A pipeline is one command (no segment break), and a different
  // timeout value is a genuinely different probe.
  assert.notEqual(
    normalizeCommand("timeout 20 node --test test/x.mjs"),
    normalizeCommand("timeout 35 node --test test/x.mjs"),
  );
  assert.equal(
    normalizeCommand("node --test x.mjs 2>&1 | tail -30"),
    "node --test x.mjs | tail -30",
  );
});

test("bashOutcome: every real call lands in a bucket (ok counts too)", () => {
  assert.equal(bashOutcome({ ok: true, output: "exit 1 in text" }), "ok");
  assert.equal(bashOutcome({ ok: false, error: "bash: timed out after 90000ms (partial output kept)" }), "timed_out");
  assert.equal(bashOutcome({ ok: false, error: "bash: exit 1: boom" }), "exit 1");
  // Unparseable failure: still a loop (a rejection loop is a loop).
  assert.equal(bashOutcome({ ok: false, error: "rejected: bash heredocs (<<) are not executed" }), "failed");
  assert.equal(bashOutcome({ ok: false }), "failed");
  // Only a missing result is not a pair.
  assert.equal(bashOutcome(null), null);
});

test("repeatKey: normalized core + bucket; a different bucket is a different key", () => {
  const cmd = "CD /w && timeout 35 node --test test/a.test.mjs > /tmp/l3.log 2>&1";
  const k1 = repeatKey({ ok: false, error: "bash: exit 124: x" }, cmd);
  const k2 = repeatKey(
    { ok: false, error: "bash: exit 124: x" },
    "cd /w && timeout 35 node --test test/a.test.mjs 2>&1 > /tmp/other.log; echo done",
  );
  assert.equal(k1, k2);
  assert.ok(k1.startsWith("exit 124|"));
  // The `; echo done` tail is stripped (head-segment core), and the
  // redirection order does not matter.
  assert.equal(k1, "exit 124|timeout 35 node --test test/a.test.mjs");
  assert.equal(repeatKey({ ok: true }, cmd), `ok|timeout 35 node --test test/a.test.mjs`);
  // ok vs exit 1 on the SAME command: different keys (different buckets).
  assert.notEqual(
    repeatKey({ ok: true }, "node --test x.mjs"),
    repeatKey({ ok: false, error: "bash: exit 1: x" }, "node --test x.mjs"),
  );
  assert.equal(repeatKey(null, "node --test x.mjs"), null);
});

// ---------------------------------------------------------------------------
// (a) Acceptance: the REAL trace cut replays -> one ask, outcome "ok"
// ---------------------------------------------------------------------------

test("acceptance: the Step 3 trace cut (6 doomed probes, tool-reported ok) asks once with outcome 'ok'", async () => {
  const cut = await loadCut();
  // Sanity on the cut itself: 6 bash probes of the doomed core, all
  // tool-reported exit 0, sharing ONE normalized core (the head
  // segment with the pattern value masked).
  const bashEvents = cut.filter((e) => e.tool === "bash");
  const started = bashEvents.filter((e) => e.event === "tool.started");
  assert.equal(started.length, 6, `bash probes in the cut: ${started.length}`);
  for (const e of bashEvents.filter((e) => e.event === "tool.completed")) {
    assert.equal(e.state.exit, 0, "the cut's probes are tool-reported success");
  }
  const core = normalizeCommand(started[0].state.input.command);
  assert.equal(core, "timeout 35 node --test --test-name-pattern=* test/defer-join.test.mjs", core);
  for (const e of started) {
    assert.equal(normalizeCommand(e.state.input.command), core, "same normalized core across the cut");
  }
  // The cut's probes really are pattern/log/tail variants of one probe.
  assert.ok(
    new Set(started.map((e) => e.state.input.command)).size >= 5,
    "the raw commands vary (pattern value, log file, tail) while the core holds",
  );

  // Replay the cut's (command, tool-reported outcome) pairs through the
  // loop: the fake exec mirrors each event's tool-reported outcome.
  const outcomes = bashEvents
    .filter((e) => e.event === "tool.completed")
    .map((e) => settledOf(e));
  const commands = started.map((e) => e.state.input.command);
  const commandsRun = [];
  const steps = commands.map((cmd, k) =>
    ((res) => sse(res, [multiCall([bashCall(cmd, `c${k}`)])])),
  );
  steps.push((res) => sse(res, [text("giving up")]));
  const { out, events, seen } = await drive({
    steps,
    executeTool: async (name, args) => {
      if (name !== "bash") return { ok: true, output: "wrote it" };
      const settled = outcomes[commandsRun.length] || { ok: true, output: "" };
      commandsRun.push(String((args || {}).command || ""));
      return settled;
    },
  });
  // The replay really ran all six probes in cut order.
  assert.deepEqual(commandsRun, commands);
  assert.equal(out.e, undefined, String(out.e));
  const asked = events.filter((e) => e.event === "loop_repeat_asked");
  assert.equal(asked.length, 1, JSON.stringify(events.map((e) => e.event)));
  assert.equal(asked[0].count, 5, "fires at the threshold on the 5th same-core probe");
  assert.equal(asked[0].outcome, "ok");
  assert.equal(asked[0].threshold, 5);
  assert.equal(asked[0].command, "timeout 35 node --test --test-name-pattern=* test/defer-join.test.mjs");
  assert.ok(!asked[0].command.includes("cd /c/users/user"), "the ask names the normalized core, not the cd prefix");
  assert.ok(!asked[0].command.includes("echo"), "the ask names the head segment, not the echo/grep tail");
  // The question names agent + command + count + the honest outcome.
  const askPost = seen.find((s) => s.url === "/api/engine/permission");
  assert.ok(askPost, "no engine-permission POST");
  assert.deepEqual(askPost.body.options, ["Keep waiting", "Stop it"]);
  assert.ok(!JSON.stringify(askPost.body).toLowerCase().includes("always allow"), "the ask must not offer always-allow");
  assert.match(askPost.body.question, /same command 5 times/);
  assert.match(askPost.body.question, /reported success/);
  assert.match(askPost.body.question, /node --test --test-name-pattern=\* test\/defer-join\.test\.mjs/);
  assert.equal(askPost.body.metadata.kind, "loop_repeat");
  assert.equal(askPost.body.metadata.outcome, "ok");
  // The stub answered "Keep waiting": the loop continued and finished.
  assert.equal(out.r.output, "giving up");
});

test("the ask fires once per turn even when the streak continues past it", async () => {
  const fx = fakeExec({ ok: true });
  const { events } = await drive({
    steps: doomedSteps(9, { variant: "logs" }),
    executeTool: fx.exec,
  });
  const asked = events.filter((e) => e.event === "loop_repeat_asked");
  assert.equal(asked.length, 1, "one ask per key per turn");
  assert.equal(asked[0].count, 5);
  assert.equal(asked[0].outcome, "ok");
  const answered = events.filter((e) => e.event === "loop_repeat_answered");
  assert.deepEqual(answered.map((e) => e.answer), ["keep"]);
});

// ---------------------------------------------------------------------------
// (b) success now FIRES (the masked loop); distinct successes never do
// ---------------------------------------------------------------------------

test("(b) the same command tool-reported success 5x FIRES, and the question says 'reported success'", async () => {
  const fx = fakeExec({ ok: true });
  const { events, seen } = await drive({
    // "tails": same core (head segment), distinct args — identical
    // args would trip the doom guard at 3 and pre-empt this ask.
    steps: doomedSteps(5, { variant: "tails" }),
    executeTool: fx.exec,
  });
  const asked = events.filter((e) => e.event === "loop_repeat_asked");
  assert.equal(asked.length, 1, JSON.stringify(events.map((e) => e.event)));
  assert.equal(asked[0].outcome, "ok");
  assert.equal(asked[0].count, 5);
  const askPost = seen.find((s) => s.url === "/api/engine/permission");
  assert.ok(askPost, "no engine-permission POST");
  // The human must see the loop masked as success.
  assert.match(askPost.body.question, /reported success/);
  assert.equal(askPost.body.metadata.outcome, "ok");
});

test("(b) distinct successful commands (a healthy stretch) never fire", async () => {
  // Five genuinely different probe heads (different test files), all
  // tool-reported success: the healthy shape. Note the pattern VALUE
  // is masked, so pattern-only variation is NOT distinct anymore —
  // the head itself must differ.
  const cmds = [
    "cd /w && timeout 35 node --test test/a.test.mjs > /tmp/a.log 2>&1",
    "cd /w && timeout 35 node --test test/b.test.mjs > /tmp/b.log 2>&1",
    "cd /w && timeout 20 node --test test/c.test.mjs > /tmp/c.log 2>&1",
    "cd /w && timeout 35 node --input-type=module -e 'await import(\'./test/d.test.mjs\')'",
    "cd /w && git status --short > /tmp/gs.log 2>&1",
  ];
  const steps = cmds.map((cmd, k) => ((res) => sse(res, [multiCall([bashCall(cmd, `c${k}`)])])));
  steps.push((res) => sse(res, [text("done with the sweep")]));
  const { events } = await drive({
    steps,
    executeTool: async () => ({ ok: true, output: "fine" }),
  });
  assert.equal(events.filter((e) => e.event === "loop_repeat_asked").length, 0);
});

// ---------------------------------------------------------------------------
// (c) a changed bucket breaks the streak; (d) different commands never do
// ---------------------------------------------------------------------------

test("(c) the same command failing in different ways (exit 1, 124, 1) never fires", async () => {
  const outcomes = ["bash: exit 1: a", "bash: exit 124: a", "bash: exit 1: a"];
  let i = 0;
  const exec = async (name, args) => {
    if (name !== "bash") return { ok: true, output: "out" };
    const err = outcomes[Math.min(i, outcomes.length - 1)];
    i += 1;
    void args;
    return { ok: false, error: err };
  };
  const { events } = await drive({
    steps: doomedSteps(3, { variant: "fixed" }),
    executeTool: exec,
  });
  assert.equal(events.filter((e) => e.event === "loop_repeat_asked").length, 0);
});

test("(c) outcomes changing (ok, exit 1, ok) never fire — the streak is same core + SAME bucket", async () => {
  const shapes = [
    { ok: true, output: "fine" },
    { ok: false, error: "bash: exit 1: nope" },
    { ok: true, output: "fine again" },
  ];
  let i = 0;
  const exec = async (name, args) => {
    if (name !== "bash") return { ok: true, output: "out" };
    const s = shapes[Math.min(i, shapes.length - 1)];
    i += 1;
    void args;
    return s;
  };
  const { events } = await drive({
    steps: doomedSteps(3, { variant: "fixed" }),
    executeTool: exec,
  });
  assert.equal(events.filter((e) => e.event === "loop_repeat_asked").length, 0);
});

test("(d) the same failure but genuinely different commands (different test files) never fires", async () => {
  // The pattern VALUE is masked now (the doomed stretch's own
  // variation), so genuinely different commands need genuinely
  // different heads: five different test files, one failing outcome.
  const cmds = [
    "cd /w && timeout 35 node --test test/a.test.mjs > /tmp/a.log 2>&1",
    "cd /w && timeout 35 node --test test/b.test.mjs > /tmp/b.log 2>&1",
    "cd /w && timeout 35 node --test test/c.test.mjs > /tmp/c.log 2>&1",
    "cd /w && timeout 35 node --test test/d.test.mjs > /tmp/d.log 2>&1",
    "cd /w && timeout 35 node --test test/e.test.mjs > /tmp/e.log 2>&1",
  ];
  const steps = cmds.map((cmd, k) => ((res) => sse(res, [multiCall([bashCall(cmd, `c${k}`)])])));
  steps.push((res) => sse(res, [text("giving up")]));
  const seen = [];
  const { events } = await drive({
    steps,
    executeTool: async (name, args) => {
      if (name !== "bash") return { ok: true, output: "out" };
      seen.push(String((args || {}).command || ""));
      return { ok: false, error: "bash: exit 1: nope" };
    },
  });
  assert.equal(events.filter((e) => e.event === "loop_repeat_asked").length, 0);
  assert.equal(seen.length, 5, `bash calls seen: ${seen.length}`);
  assert.notEqual(normalizeCommand(seen[0]), normalizeCommand(seen[1]));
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

// ---------------------------------------------------------------------------
// The interleaved-non-bash rule, pinned directly (the doomed stretch
// interleaved edits between probes; the fixture carries one write)
// ---------------------------------------------------------------------------

test("an edit between same-core probes resets the streak (2 + 3 stays silent)", async () => {
  // Operator ruling 2026-11-23, from the A4 run's own reviewer: a
  // run that changes a file between probes is iterating, not stuck.
  // Measured: resetting on write/edit keeps all four firings on the
  // Step 3 #1 trace (76, 129, 142, 221 — no write falls inside a
  // firing streak) and removes the reviewer's false positive.
  const steps = [
    (res) => sse(res, [multiCall([bashCall("cd /w && timeout 35 node --test test/x.mjs > /tmp/a.log 2>&1", "c0")])]),
    (res) => sse(res, [multiCall([bashCall("cd /w && timeout 35 node --test test/x.mjs > /tmp/b.log 2>&1", "c1")])]),
    (res) => sse(res, [multiCall([["edit", { filePath: "notes.md", oldString: "a", newString: "b" }, "e1"]])]),
    (res) => sse(res, [multiCall([bashCall("cd /w && timeout 35 node --test test/x.mjs > /tmp/c.log 2>&1", "c2")])]),
    (res) => sse(res, [multiCall([bashCall("cd /w && timeout 35 node --test test/x.mjs > /tmp/d.log 2>&1", "c3")])]),
    (res) => sse(res, [multiCall([bashCall("cd /w && timeout 35 node --test test/x.mjs > /tmp/e.log 2>&1", "c4")])]),
    (res) => sse(res, [text("giving up")]),
  ];
  const { events } = await drive({
    steps,
    executeTool: async (name) => (name === "edit" ? { ok: true, output: "edited" } : { ok: true, output: "green" }),
  });
  const asked = events.filter((e) => e.event === "loop_repeat_asked");
  assert.equal(asked.length, 0, JSON.stringify(events.map((e) => e.event)));
});

test("write-then-rerun iteration never fires (the A4 reviewer's probe loop)", async () => {
  // The A4 run's reviewer (831932403cc4) alternated write probe.py ->
  // run probe.py six times; the detector without the reset fired at
  // the 5th run. Each run tested a changed file.
  const steps = [];
  for (let i = 0; i < 6; i += 1) {
    steps.push((res) => sse(res, [multiCall([["write", { filePath: "probe.py", content: `v${i}` }, `w${i}`]])]));
    steps.push((res) => sse(res, [multiCall([bashCall("python probe.py 2>&1 | tail -8", `p${i}`)])]));
  }
  steps.push((res) => sse(res, [text("done")]));
  const { events } = await drive({
    steps,
    executeTool: async () => ({ ok: true, output: "ok" }),
  });
  assert.equal(events.filter((e) => e.event === "loop_repeat_asked").length, 0);
});
