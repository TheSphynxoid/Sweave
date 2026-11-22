/**
 * Concurrent execution of one step's tool calls (CONCURRENT_TOOLS_PLAN Step 1).
 *
 * Owner of ordering: `runLoop` in src/loop.js. Tools only declare what they
 * touch (TOOL_ACCESS in src/tools.js); the loop orders by the worktree a
 * call targets. History entries always land in CALL order, whatever order
 * the calls settle in.
 *
 * Hermetic: a fake provider over loopback HTTP, and the loop's tool seams
 * (`loopCtx.executeTool`, `loopCtx.resolveAsk`) replaced by gated fakes.
 * No wall-clock assertions: overlap is observed directly (a call started
 * while another was still unsettled). The only timer is a fail-safe that
 * releases gates so a serial implementation FAILS instead of hanging.
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import http from "node:http";
import { promises as fs } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { SessionStore } from "../src/sessions.js";
import { runLoop } from "../src/loop.js";

// Never reach a live Sweave server: a real permission ask or Sweave tool
// that slips past a seam must fail fast against a dead port, not post to
// whatever server SWEAVE_API_URL names on this machine.
process.env.SWEAVE_API_URL = "http://127.0.0.1:9";

const sse = (res, frames) => {
  res.writeHead(200, { "Content-Type": "text/event-stream" });
  for (const f of frames) res.write(`data: ${f}\n\n`);
  res.write("data: [DONE]\n\n");
  res.end();
};

// One provider step carrying several tool calls (parallel tool calls).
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

function gate() {
  let open;
  const p = new Promise((r) => { open = r; });
  return { p, open };
}

/** A fake executor: each call id waits on its own gate; `log` records
 *  start/settle in order, `live` the set of calls running right now. */
function fakeExec() {
  const gates = new Map();
  const log = [];
  const live = new Set();
  let overlapSeen = false;
  const g = (id) => {
    if (!gates.has(id)) gates.set(id, gate());
    return gates.get(id);
  };
  const exec = async (name, args, ctx, callId) => {
    if (live.size > 0) overlapSeen = true;
    live.add(callId);
    log.push(`start:${callId}`);
    await g(callId).p;
    live.delete(callId);
    log.push(`end:${callId}`);
    return { ok: true, output: `out-${callId}` };
  };
  return { exec, g, log, live, overlap: () => overlapSeen };
}

async function drive(calls, { executeTool, resolveAsk, permission_map, cwd, abortAfter } = {}) {
  const dir = cwd || (await fs.mkdtemp(join(tmpdir(), "sweave-conc-")));
  const store = new SessionStore(await fs.mkdtemp(join(tmpdir(), "sweave-conc-store-")));
  const session = { id: "eng_conc", messages: [], revert: null, created: Date.now() };
  store.sessions.set(session.id, session);
  store.known.add(session.id);
  const steps = [(res) => sse(res, [multiCall(calls)]), (res) => sse(res, [text("done")])];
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
  let aborted = false;
  store.append(session, { id: "msg_live", role: "user", content: "go", at: Date.now() });
  const loopCtx = {
    session,
    saveSession: async () => {},
    store,
    emit: (e) => events.push(e),
    body: {
      role: "specialist",
      mode: "direct",
      tools: ["read", "edit", "write", "bash", "glob", "grep", "todo", "git"],
      model: { provider: "test-provider", model_id: "test-model", variant: null },
      permission_map: permission_map || {
        read: "allow", edit: "allow", bash: "allow", glob: "allow", grep: "allow", todo: "allow",
      },
      max_retries: 0,
      delegation_id: "d_conc",
    },
    resolved: { baseURL: `http://127.0.0.1:${server.address().port}`, key: "k", flavor: "chat", anthropicAuth: null },
    cwd: dir,
    signal: controller.signal,
    isAborted: () => aborted,
    liveMessageId: "msg_live",
    executeTool,
    ...(resolveAsk ? { resolveAsk } : {}),
  };
  if (abortAfter) abortAfter(() => { aborted = true; controller.abort(); });
  try {
    const out = await runLoop(loopCtx).then((r) => ({ r }), (e) => ({ e }));
    return { ...out, events, toolEntries: session.messages.filter((m) => m.role === "tool"), dir };
  } finally {
    server.close();
  }
}

/** Release gates in a chosen order once `ready()` holds; a fail-safe
 *  releases everything so a serial loop fails its assertion, not hangs. */
function releaseWhen(fx, ready, order) {
  const tick = setInterval(() => {
    if (ready()) {
      clearInterval(tick);
      clearTimeout(safety);
      for (const id of order) fx.g(id).open();
    }
  }, 5);
  const safety = setTimeout(() => {
    clearInterval(tick);
    for (const id of order) fx.g(id).open();
  }, 1500);
  // Serial fallback: keep releasing whatever is live.
  const drain = setInterval(() => {
    if (!ready() && fx.live.size === 1 && Date.now() > start + 1500) {
      for (const id of fx.live) fx.g(id).open();
    }
  }, 20);
  const start = Date.now();
  return () => { clearInterval(tick); clearInterval(drain); clearTimeout(safety); };
}

async function gitTree(root, name) {
  const t = join(root, name);
  await fs.mkdir(join(t, ".git"), { recursive: true });
  return t;
}

test("reads in one step run together; history stays in call order", async () => {
  const fx = fakeExec();
  const stop = releaseWhen(fx, () => fx.live.size === 2, ["c2", "c1"]);
  const { e, toolEntries } = await drive(
    [["read", { filePath: "a.txt" }, "c1"], ["read", { filePath: "b.txt" }, "c2"]],
    { executeTool: fx.exec },
  );
  stop();
  assert.equal(e, undefined, String(e));
  assert.ok(fx.overlap(), `reads did not overlap: ${fx.log.join(" ")}`);
  assert.deepEqual(fx.log.slice(-2), ["end:c2", "end:c1"]);
  assert.deepEqual(toolEntries.map((m) => m.toolCallId), ["c1", "c2"]);
  assert.deepEqual(toolEntries.map((m) => m.content), ["out-c1", "out-c2"]);
});

test("a read after an edit in the same tree waits for the edit", async () => {
  const fx = fakeExec();
  const stop = releaseWhen(fx, () => false, ["c1", "c2"]);
  const watcher = setInterval(() => {
    if (fx.log.includes("start:c1") && !fx.log.includes("end:c1")) fx.g("c1").open();
    if (fx.log.includes("start:c2")) fx.g("c2").open();
  }, 5);
  const { e, toolEntries } = await drive(
    [["edit", { filePath: "a.txt", oldString: "x", newString: "y" }, "c1"], ["read", { filePath: "a.txt" }, "c2"]],
    { executeTool: fx.exec },
  );
  clearInterval(watcher);
  stop();
  assert.equal(e, undefined, String(e));
  assert.deepEqual(fx.log, ["start:c1", "end:c1", "start:c2", "end:c2"]);
  assert.deepEqual(toolEntries.map((m) => m.toolCallId), ["c1", "c2"]);
});

test("writes to two different worktrees overlap", async () => {
  const root = await fs.mkdtemp(join(tmpdir(), "sweave-conc-trees-"));
  await gitTree(root, "A");
  await gitTree(root, "B");
  const fx = fakeExec();
  const stop = releaseWhen(fx, () => fx.live.size === 2, ["c1", "c2"]);
  const { e } = await drive(
    [
      ["write", { filePath: join(root, "A", "x.txt"), content: "1" }, "c1"],
      ["write", { filePath: join(root, "B", "y.txt"), content: "2" }, "c2"],
    ],
    { executeTool: fx.exec, cwd: root },
  );
  stop();
  assert.equal(e, undefined, String(e));
  assert.ok(fx.overlap(), `writes in different trees did not overlap: ${fx.log.join(" ")}`);
});

test("two writes to one worktree never overlap", async () => {
  const root = await fs.mkdtemp(join(tmpdir(), "sweave-conc-one-"));
  await gitTree(root, "A");
  const fx = fakeExec();
  const watcher = setInterval(() => { for (const id of fx.live) fx.g(id).open(); }, 5);
  const { e } = await drive(
    [
      ["write", { filePath: join(root, "A", "x.txt"), content: "1" }, "c1"],
      ["write", { filePath: join(root, "A", "y.txt"), content: "2" }, "c2"],
      ["bash", { command: "echo hi" }, "c3"],
    ],
    { executeTool: fx.exec, cwd: join(root, "A") },
  );
  clearInterval(watcher);
  assert.equal(e, undefined, String(e));
  assert.equal(fx.overlap(), false, fx.log.join(" "));
  assert.deepEqual(fx.log, ["start:c1", "end:c1", "start:c2", "end:c2", "start:c3", "end:c3"]);
});

test("permission asks are never open two at a time, and come in call order", async () => {
  const fx = fakeExec();
  const watcher = setInterval(() => { for (const id of fx.live) fx.g(id).open(); }, 5);
  let open = 0;
  let maxOpen = 0;
  const asked = [];
  const resolveAsk = async (_ctx, _gate, _tool, callId) => {
    open += 1;
    maxOpen = Math.max(maxOpen, open);
    asked.push(callId);
    await new Promise((r) => setTimeout(r, 10));
    open -= 1;
    return "once";
  };
  const { e } = await drive(
    [["read", { filePath: "a.txt" }, "c1"], ["read", { filePath: "b.txt" }, "c2"]],
    { executeTool: fx.exec, resolveAsk, permission_map: { read: "ask" } },
  );
  clearInterval(watcher);
  assert.equal(e, undefined, String(e));
  assert.equal(maxOpen, 1);
  assert.deepEqual(asked, ["c1", "c2"]);
});

test("abort during a concurrent group settles the turn and keeps settled results", async () => {
  const fx = fakeExec();
  let fire;
  const watcher = setInterval(() => {
    if (fx.live.size === 2) {
      clearInterval(watcher);
      fx.g("c1").open();
      setTimeout(() => fire(), 20);
    }
  }, 5);
  const safety = setTimeout(() => { clearInterval(watcher); fx.g("c1").open(); fx.g("c2").open(); }, 1500);
  const { e, toolEntries } = await drive(
    [["read", { filePath: "a.txt" }, "c1"], ["read", { filePath: "b.txt" }, "c2"]],
    { executeTool: fx.exec, abortAfter: (f) => { fire = f; } },
  );
  clearTimeout(safety);
  fx.g("c2").open();
  assert.ok(e, "turn should have thrown on abort");
  assert.equal(e.code, "aborted");
  assert.deepEqual(toolEntries.map((m) => m.toolCallId), ["c1"]);
});
