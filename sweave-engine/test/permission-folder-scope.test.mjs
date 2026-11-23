/**
 * B2 permissions (HARNESS_HARDENING_PLAN, ruling 6 2026-11-23):
 * folder-scoped always-allow EVERYWHERE, with the secret-store guard,
 * and the per-delegation scratch folder the runtime pre-grants.
 *
 * The question: why did "always allow" on
 * %TEMP%\sweave-step3-commit1.txt re-ask for
 * %TEMP%\sweave-step3-commit2.txt? — because the old project-subtree
 * bound (`insideRoot(projectDir, folder)`) left outside-project
 * targets exact-path, so "always" behaved as "once" (two human stops
 * in the Step 3 run). The ruled fix: the folder grant always applies
 * (in-project or not), guarded folders stay exact-path, and the
 * per-delegation scratch folder never asks at all.
 *
 * Owners asserted here:
 * - grant scope + the guard: the ENGINE grant store (resolveAsk /
 *   approvalMatches / grantFolderGuard in src/loop.js) — the only
 *   writer of grant entries;
 * - scratch never asks: the engine map (gateToolCall +
 *   evaluatePermission in src/tools.js) consumes the rendered allow
 *   rules.
 *
 * Hermetic: fake provider over loopback HTTP and a fake Sweave
 * permission endpoint (settled-on-create = the scripted human answer,
 * the production round-trip shape); no live server, no provider.
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import http from "node:http";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { promises as fs } from "node:fs";
import { SessionStore } from "../src/sessions.js";
import { runLoop, grantFolderGuard } from "../src/loop.js";
import { gateToolCall } from "../src/tools.js";

const sse = (res, frames) => {
  res.writeHead(200, { "Content-Type": "text/event-stream" });
  for (const f of frames) res.write(`data: ${f}\n\n`);
  res.write("data: [DONE]\n\n");
  res.end();
};

const callStep = (name, args, id) =>
  JSON.stringify({
    choices: [{
      delta: {
        tool_calls: [{ index: 0, id, type: "function", function: { name, arguments: JSON.stringify(args) } }],
      },
    }],
  });
const text = (t) => JSON.stringify({ choices: [{ delta: { content: t } }] });

/**
 * Drive a turn on a scripted provider. The engine's REAL resolveAsk
 * runs (that is the unit under test — it owns the grant store); the
 * human round-trip (POST /api/engine/permission) is a loopback fake
 * that answers `answer` settled-on-create and records every ask's
 * question metadata. `steps` are extra provider steps (default: one
 * write call, then a plain text step).
 */
async function driveTurn({
  calls,
  answer = "always allow",
  cwd,
  body: bodyExtra,
  extraSteps = 0,
  answeredAfter = 0,
}) {
  const root = await fs.mkdtemp(join(tmpdir(), "sweave-b2-"));
  const wd = join(root, "wd");
  await fs.mkdir(join(wd, ".git"), { recursive: true });
  const store = new SessionStore(await fs.mkdtemp(join(tmpdir(), "sweave-b2-store-")));
  const session = { id: `eng_b2_${Date.now().toString(36)}`, messages: [], revert: null, created: Date.now() };
  store.sessions.set(session.id, session);
  store.known.add(session.id);
  const steps = [
    (res) => sse(res, [multiCall(calls)]),
    ...Array.from({ length: extraSteps }, () => (res) => sse(res, [text("continue")])),
    (res) => sse(res, [text("done")]),
  ];
  let n = 0;
  const asks = []; // { question, metadata }
  const provider = http.createServer((req, res) => {
    if (req.url.startsWith("/api/engine/permission")) {
      let body = "";
      req.on("data", (c) => { body += c; });
      req.on("end", () => {
        const parsed = JSON.parse(body);
        asks.push({ question: parsed.question, metadata: parsed.metadata });
        const settle = asks.length > answeredAfter;
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(JSON.stringify(settle ? { escalation_id: "esc", status: "answered", response: answer } : { status: "pending" }));
      });
      return;
    }
    if (req.url.includes("/escalation")) {
      // Poll while the fake human has not answered yet (answeredAfter):
      // return pending; once answered, the create already settled.
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ status: "pending" }));
      return;
    }
    const step = steps[Math.min(n, steps.length - 1)];
    n += 1;
    req.resume();
    req.on("end", () => step(res));
  });
  await new Promise((r) => provider.listen(0, "127.0.0.1", r));
  const prevApiUrl = process.env.SWEAVE_API_URL;
  process.env.SWEAVE_API_URL = `http://127.0.0.1:${provider.address().port}`;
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
      tools: ["read", "edit", "write", "bash", "glob", "grep", "todo", "git"],
      model: { provider: "test-provider", model_id: "test-model", variant: null },
      permission_map: { write: "allow", read: "allow", edit: "allow", bash: "allow", glob: "allow", grep: "allow", todo: "allow" },
      max_retries: 0,
      delegation_id: "d_b2",
      ...(bodyExtra || {}),
    },
    resolved: { baseURL: `http://127.0.0.1:${provider.address().port}`, key: "k", flavor: "chat", anthropicAuth: null },
    cwd: wd,
    signal: controller.signal,
    isAborted: () => false,
    liveMessageId: "msg_live",
  };
  try {
    const out = await runLoop(loopCtx).then((r) => ({ r }), (e) => ({ e }));
    return { out, events, asks, root, wd };
  } finally {
    provider.close();
    if (prevApiUrl === undefined) delete process.env.SWEAVE_API_URL;
    else process.env.SWEAVE_API_URL = prevApiUrl;
    await fs.rm(root, { recursive: true, force: true }).catch(() => {});
  }
}

function multiCall(calls) {
  return JSON.stringify({
    choices: [{
      delta: {
        tool_calls: calls.map(([name, args, id], index) => ({
          index, id, type: "function", function: { name, arguments: JSON.stringify(args) },
        })),
      },
    }],
  });
}

test("commit1/commit2 acceptance: always-allow covers the sibling temp file", async () => {
  // Two sibling writes under %TEMP% — the Step 3 repro. The turn cwd
  // is a git-tree under the temp root, so both paths resolve OUTSIDE
  // cwd (external ask). The REAL resolveAsk stores the folder grant
  // after the first "always allow"; the second write must not ask.
  const tempRoot = await fs.mkdtemp(join(tmpdir(), "sweave-commit-"));
  const f1 = join(tempRoot, "sweave-step3-commit1.txt");
  const f2 = join(tempRoot, "sweave-step3-commit2.txt");
  const { out, asks } = await driveTurn({
    calls: [
      ["write", { filePath: f1, content: "c1" }, "c1"],
      ["write", { filePath: f2, content: "c2" }, "c2"],
    ],
    answer: "always allow",
    extraSteps: 1,
  });
  // The turn finished and the human was asked EXACTLY ONCE: the
  // second sibling write matched the stored folder grant.
  assert.equal(out.e, undefined, String(out.e));
  assert.equal(asks.length, 1, `asks: ${JSON.stringify(asks.map((a) => a.metadata.patterns))}`);
  assert.equal(asks[0].metadata.permission, "external_directory");
  assert.ok(asks[0].metadata.scope_folder, "the temp folder grant should be folder-scoped");
  assert.equal(asks[0].metadata.scope_guard, null);
  assert.ok(!out.e, String(out.e));
});

test("a guarded folder (a fake home with a ~/.sweave inside) stays exact-path; the sibling ASKS AGAIN", async () => {
  // The guard runs on the REAL home unless injected; resolveAsk does
  // not inject, so this pins the END-TO-END shape through the
  // production seam: a target whose containing folder contains a
  // secret store of the real machine. The real home always contains
  // ~/.sweave's parent (it IS the home), so a target directly under
  // the real home must stay exact-path and re-ask for the sibling.
  const realHome = tmpdir() === undefined ? null : null;
  const home = process.env.USERPROFILE || process.env.HOME;
  assert.ok(home, "this test needs a real HOME to be meaningful");
  const f1 = join(home, "sweave-b2-guard1.txt");
  const f2 = join(home, "sweave-b2-guard2.txt");
  const { out, asks } = await driveTurn({
    calls: [
      ["write", { filePath: f1, content: "c1" }, "c1"],
      ["write", { filePath: f2, content: "c2" }, "c2"],
    ],
    answer: "always allow",
    extraSteps: 1,
  });
  assert.equal(out.e, undefined, String(out.e));
  // Exact-path: both writes asked; the metadata carries the reason
  // and NO folder scope.
  assert.equal(asks.length, 2, `asks: ${JSON.stringify(asks.map((a) => a.metadata.patterns))}`);
  for (const a of asks) {
    assert.equal(a.metadata.scope_folder, null, "guarded folder must not carry a folder scope");
    assert.match(a.metadata.scope_guard, /(home folder|secret store)/);
    assert.match(a.question, /'Always allow' would cover only /);
    assert.match(a.question, new RegExp(a.metadata.scope_guard.replace(/[()]/g, "\\$&")));
  }
});

test("guard: drive root, home itself, secret stores — pure unit, injected home", () => {
  const home = resolve("C:\\sweave-test-home") || "/sweave-test-home";
  const win = process.platform === "win32";
  // (a) drive/filesystem root
  const root = win ? "C:\\" : "/";
  assert.equal(grantFolderGuard(root, { home }).folderGrant, null);
  assert.match(grantFolderGuard(root, { home }).reason, /drive root/);
  if (win) {
    const bare = grantFolderGuard("C:", { home });
    assert.equal(bare.folderGrant, null);
    assert.match(bare.reason, /drive root/);
  } else {
    assert.equal(grantFolderGuard("/", { home }).folderGrant, null);
  }
  // (b) the home folder itself
  const h = grantFolderGuard(home, { home });
  assert.equal(h.folderGrant, null);
  assert.match(h.reason, /home folder/);
  // (c) IS a secret store (every marker)
  for (const marker of [".sweave", ".ssh", ".aws", ".gnupg", ".kube", ".config/gcloud"]) {
    const store = join(home, marker);
    const g = grantFolderGuard(store, { home });
    assert.equal(g.folderGrant, null, `${store} should stay exact-path`);
    assert.match(g.reason, /secret store/, `${store} reason should name the store`);
  }
  // (c2) CONTAINS a secret store: the store path is an ancestor of
  // the asked folder — e.g. the home folder itself (pinned above) and
  // any folder between the drive root and the store.
  const outer = dirname(home);
  if (outer && dirname(outer) !== outer && outer !== (win ? "C:\\" : "/")) {
    const o = grantFolderGuard(outer, { home });
    assert.equal(o.folderGrant, null, `${outer} contains ${home}\\.sweave`);
    assert.match(o.reason, /secret store/);
  }
  // (d) a sibling of the store is folder-scoped (the guard is narrow,
  // not a home-wide blanket)
  const sibling = join(home, "projects", "proj", "sub");
  const s = grantFolderGuard(sibling, { home });
  assert.equal(s.reason, null);
  assert.equal(s.folderGrant, sibling);
  // (e) the temp root is NOT guarded (the Step 3 acceptance folder):
  // a grant whose containing folder IS os.tmpdir() is folder-scoped.
  const temp = grantFolderGuard(tmpdir(), { home, tempRoot: tmpdir() });
  assert.equal(temp.reason, null);
  assert.equal(temp.folderGrant, resolve(tmpdir()));
  // (e2) pathological temp == home: the home rule wins (the guard
  // outranks the temp-root exception).
  const pathologicalHome = grantFolderGuard(home, { home, tempRoot: home });
  assert.equal(pathologicalHome.folderGrant, null);
  assert.match(pathologicalHome.reason, /home folder/);
});

test("grantFolderGuard fails closed on junk input", () => {
  for (const junk of [null, undefined, "", "   ", 42, {}]) {
    const g = grantFolderGuard(junk);
    assert.equal(g.folderGrant, null, `${String(junk)} must stay exact-path`);
    assert.ok(typeof g.reason === "string" && g.reason.length > 0, `reason for ${String(junk)}`);
  }
});

test("guarded metadata rides the ask: scope_folder null + scope_guard reason (production seam)", async () => {
  // The commit1/commit2 test pins folder scope; this one pins the
  // guarded metadata through the same seam by asking INSIDE the real
  // home (a folder that IS or contains the ~/.sweave secret store on
  // every machine this suite runs on).
  const home = process.env.USERPROFILE || process.env.HOME;
  const { asks } = await driveTurn({
    calls: [["write", { filePath: join(home, "sweave-b2-meta.txt"), content: "x" }, "c1"]],
    answer: "always allow",
  });
  assert.equal(asks.length, 1);
  assert.equal(asks[0].metadata.scope_folder, null);
  assert.match(asks[0].metadata.scope_guard, /(home folder|secret store)/);
  assert.equal(asks[0].metadata.scope_once, "this turn");
});

test("a folder_scope:false run narrows the grant to exact-path (every sibling re-asks)", async () => {
  const tempRoot = await fs.mkdtemp(join(tmpdir(), "sweave-noscope-"));
  const { asks } = await driveTurn({
    calls: [
      ["write", { filePath: join(tempRoot, "a1.txt"), content: "1" }, "c1"],
      ["write", { filePath: join(tempRoot, "a2.txt"), content: "2" }, "c2"],
    ],
    answer: "always allow",
    body: { folder_scope: false },
    extraSteps: 1,
  });
  // Exact-path: every sibling write asks again.
  assert.equal(asks.length, 2, `asks: ${JSON.stringify(asks.map((a) => a.metadata.patterns))}`);
  for (const a of asks) assert.equal(a.metadata.scope_folder, null);
});

test("a bash ask (non-path permission) keeps the exact grant", async () => {
  const tempRoot = await fs.mkdtemp(join(tmpdir(), "sweave-bashperm-"));
  const { asks } = await driveTurn({
    calls: [
      ["bash", { command: "echo hi" }, "c1"],
      ["bash", { command: "echo hi2" }, "c2"],
    ],
    answer: "always allow",
    body: { permission_map: { bash: "ask", write: "allow" } },
    extraSteps: 1,
  });
  // Non-path permission: the ask rides permission=bash with the
  // command target; no folder scope (bash grants were never
  // folder-keyed and stay exact).
  assert.equal(asks.length, 2);
  for (const a of asks) {
    assert.equal(a.metadata.permission, "bash");
    assert.equal(a.metadata.scope_folder, null);
    assert.equal(a.metadata.scope_guard, null);
  }
});

test("scratch map: a write inside the pre-granted scratch folder never asks", () => {
  // The runtime appends scratch allow rules AFTER the catch-all ask
  // (last-match-wins). Pin the consumption: gateToolCall returns
  // allow for a write inside scratch, with NO external ask.
  const scratch = join(tmpdir(), "sweave", "d-scratch-1");
  const map = {
    external_directory: {
      "*": "ask",
      [scratch]: "allow",
      [`${scratch}\\*`]: "allow",
      [`${scratch}\\**`]: "allow",
    },
    write: "allow",
  };
  const inside = join(scratch, "patch.txt");
  const g = gateToolCall(map, "write", inside, {
    isPath: true,
    pathTarget: inside,
    cwd: resolve("C:\\proj\\wt"),
    absPath: inside,
  });
  assert.equal(g.verdict, "allow", JSON.stringify(g));
  assert.equal(g.externalVerdict, "allow");
  // A sibling temp path (NOT in scratch) still asks.
  const outside = join(tmpdir(), "other-d", "x.txt");
  const g2 = gateToolCall(map, "write", outside, {
    isPath: true,
    pathTarget: outside,
    cwd: resolve("C:\\proj\\wt"),
    absPath: outside,
  });
  assert.equal(g2.verdict, "ask");
  assert.equal(g2.permission, "external_directory");
});

test("scratch map matches on the current platform's separator convention", () => {
  // The runtime renders scratch rules with os.sep (same convention as
  // render_external_directory), so the shape that reaches the engine
  // always matches: allow inside scratch, ask outside it.
  const sep = process.platform === "win32" ? "\\" : "/";
  const scratch = join(tmpdir(), "sweave", "d-sep-1");
  const map = {
    external_directory: {
      "*": "ask",
      [scratch]: "allow",
      [scratch + sep + "*"]: "allow",
      [scratch + sep + "**"]: "allow",
    },
    write: "allow",
  };
  const inside = join(scratch, "x.txt");
  const g = gateToolCall(map, "write", inside, {
    isPath: true,
    pathTarget: inside,
    cwd: join(tmpdir(), "proj", "wt"),
    absPath: inside,
  });
  assert.equal(g.verdict, "allow", JSON.stringify(g));
  assert.equal(g.externalVerdict, "allow");
  const outside = join(tmpdir(), "not-scratch", "x.txt");
  const g2 = gateToolCall(map, "write", outside, {
    isPath: true,
    pathTarget: outside,
    cwd: join(tmpdir(), "proj", "wt"),
    absPath: outside,
  });
  assert.equal(g2.verdict, "ask");
  assert.equal(g2.permission, "external_directory");
});
