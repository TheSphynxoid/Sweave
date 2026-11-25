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
import { dirname, join, resolve, sep } from "node:path";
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
  // Litter discipline: the writes land in the real home dir, so the
  // targets are cleaned in finally - the user's home is never left
  // with test files.
  const home = process.env.USERPROFILE || process.env.HOME;
  assert.ok(home, "this test needs a real HOME to be meaningful");
  const f1 = join(home, "sweave-b2-guard1.txt");
  const f2 = join(home, "sweave-b2-guard2.txt");
  try {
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
    assert.equal(
      asks.length,
      2,
      "asks: " + JSON.stringify(asks.map((a) => a.metadata.patterns)),
    );
    for (const a of asks) {
      assert.equal(a.metadata.scope_folder, null, "guarded folder must not carry a folder scope");
      assert.match(a.metadata.scope_guard, /(home folder|secret store)/);
      assert.match(a.question, /'Always allow' would cover only /);
      assert.match(a.question, new RegExp(a.metadata.scope_guard.replace(/[()]/g, "\\$&")));
    }
  } finally {
    for (const f of [f1, f2]) await fs.rm(f, { force: true }).catch(() => {});
  }
});

test("guard: drive root, home itself, secret stores — pure unit, injected home", () => {
  const home = resolve("C:\\sweave-test-home") || "/sweave-test-home";
  const win = process.platform === "win32";
  // The counter seam: these unit cases use INJECTED paths that do not
  // exist on disk, so the real bounded readdir would (correctly) fail
  // closed — inject an always-0 counter to isolate the path rules
  // from the breadth rule (which has its own cases below).
  const noSubs = () => 0;
  // (a) drive/filesystem root
  const root = win ? "C:\\" : "/";
  assert.equal(grantFolderGuard(root, { home, countSubfolders: noSubs }).folderGrant, null);
  assert.match(grantFolderGuard(root, { home, countSubfolders: noSubs }).reason, /drive root/);
  if (win) {
    const bare = grantFolderGuard("C:", { home, countSubfolders: noSubs });
    assert.equal(bare.folderGrant, null);
    assert.match(bare.reason, /drive root/);
  } else {
    assert.equal(grantFolderGuard("/", { home, countSubfolders: noSubs }).folderGrant, null);
  }
  // (b) the home folder itself
  const h = grantFolderGuard(home, { home, countSubfolders: noSubs });
  assert.equal(h.folderGrant, null);
  assert.match(h.reason, /home folder/);
  // (c) IS a secret store (every marker)
  for (const marker of [".sweave", ".ssh", ".aws", ".gnupg", ".kube", ".config/gcloud"]) {
    const store = join(home, marker);
    const g = grantFolderGuard(store, { home, countSubfolders: noSubs });
    assert.equal(g.folderGrant, null, `${store} should stay exact-path`);
    assert.match(g.reason, /secret store/, `${store} reason should name the store`);
  }
  // (c2) CONTAINS a secret store: the store path is an ancestor of
  // the asked folder — e.g. the home folder itself (pinned above) and
  // any folder between the drive root and the store.
  const outer = dirname(home);
  if (outer && dirname(outer) !== outer && outer !== (win ? "C:\\" : "/")) {
    const o = grantFolderGuard(outer, { home, countSubfolders: noSubs });
    assert.equal(o.folderGrant, null, `${outer} contains ${home}\\.sweave`);
    assert.match(o.reason, /secret store/);
  }
  // (c3) IS INSIDE a secret store (round-2 closure): a folder UNDER
  // ~/.ssh stays exact-path — "always allow" on ~/.ssh/keys/id must
  // not grant ~/.ssh/keys.
  const inside = grantFolderGuard(join(home, ".ssh", "keys"), { home, countSubfolders: noSubs });
  assert.equal(inside.folderGrant, null);
  assert.match(inside.reason, /inside a secret store \(~\/\.ssh\)/);
  const deeper = grantFolderGuard(join(home, ".ssh", "keys", "id"), { home, countSubfolders: noSubs });
  assert.equal(deeper.folderGrant, null);
  assert.match(deeper.reason, /inside a secret store/);
  // (d) a sibling of the store is folder-scoped (the guard is narrow,
  // not a home-wide blanket)
  const sibling = join(home, "projects", "proj", "sub");
  const s = grantFolderGuard(sibling, { home, countSubfolders: noSubs });
  assert.equal(s.reason, null);
  assert.equal(s.folderGrant, sibling);
  // (e) the temp root is NOT guarded (the Step 3 acceptance folder):
  // a grant whose containing folder IS os.tmpdir() is folder-scoped.
  const temp = grantFolderGuard(tmpdir(), { home, countSubfolders: noSubs });
  assert.equal(temp.reason, null);
  assert.equal(temp.folderGrant, resolve(tmpdir()));
  // (e2) pathological temp == home: the home rule wins (the guard
  // outranks the temp-root exception).
  const pathologicalHome = grantFolderGuard(home, { home, countSubfolders: noSubs });
  assert.equal(pathologicalHome.folderGrant, null);
  assert.match(pathologicalHome.reason, /home folder/);
});

test("breadth rule: a folder over the limit stays exact-path; under it gets the grant", () => {
  const home = resolve("C:\\sweave-test-home");
  const folder = join(home, "big");
  // Over the limit: exact-path, the reason names BOTH numbers.
  const over = grantFolderGuard(folder, { home, maxSubfolders: 2, countSubfolders: () => 3 });
  assert.equal(over.folderGrant, null);
  assert.equal(over.reason, "has 3 subfolders (over the 2 folder-grant limit)");
  // At the limit: still a grant (MORE THAN N trips, N itself is fine).
  const at = grantFolderGuard(folder, { home, maxSubfolders: 3, countSubfolders: () => 3 });
  assert.equal(at.folderGrant, folder);
  assert.equal(at.reason, null);
  // Under the limit: grant.
  const under = grantFolderGuard(folder, { home, maxSubfolders: 4, countSubfolders: () => 3 });
  assert.equal(under.folderGrant, folder);
  // The real measured scale (evidence recorded in PermissionsConfig):
  // the user folder (96 direct children) must be refused at the
  // default limit (64) — the ruling's motivating example.
  const userFolder = grantFolderGuard(join(home, "user"), {
    home,
    countSubfolders: () => 96,
  });
  assert.equal(userFolder.folderGrant, null);
  assert.equal(
    userFolder.reason,
    "has 96 subfolders (over the 64 folder-grant limit)",
  );
});

test("breadth rule edge: maxSubfolders 0 = never folder-grant (even an empty folder)", () => {
  const home = resolve("C:\\sweave-test-home");
  const g = grantFolderGuard(join(home, "tiny"), {
    home,
    maxSubfolders: 0,
    countSubfolders: () => 0,
  });
  assert.equal(g.folderGrant, null);
  assert.equal(g.reason, "folder grants are off for this project (limit 0)");
});

test("breadth rule: an unreadable folder fails closed; the counter is bounded", async () => {
  const home = resolve("C:\\sweave-test-home");
  // Fail closed: the real counter returns null on a missing folder.
  const missing = grantFolderGuard(join(home, "nope"), { home });
  assert.equal(missing.folderGrant, null);
  assert.match(missing.reason, /could not count/);
  // Bounded: the production counter stops at limit+1 entries — prove
  // it against a real tree with 30 dirs but a limit of 2 (it must
  // not enumerate all 30).
  const root = await fs.mkdtemp(join(tmpdir(), "sweave-breadth-"));
  try {
    for (let i = 0; i < 30; i += 1) {
      await fs.mkdir(join(root, `d${i}`), { recursive: true });
    }
    // 30 dirs over a limit of 2 -> refused; the reason caps the count
    // at limit+1 = 3 (the early exit), not 30.
    const g = grantFolderGuard(root, { maxSubfolders: 2 });
    assert.equal(g.folderGrant, null);
    assert.equal(g.reason, "has 3 subfolders (over the 2 folder-grant limit)");
    // The default limit (64): 30 dirs is under it -> the folder grant
    // stands (a real project tree passes; the acceptance scale).
    const g2 = grantFolderGuard(root);
    assert.equal(g2.folderGrant, resolve(root));
    assert.equal(g2.reason, null);
    // Over the default: refused, and the reason caps the count at
    // limit+1 = 11 (the early exit; the exact over-count number is
    // deliberately not spent enumerating the rest of the folder).
    const g3 = grantFolderGuard(root, { maxSubfolders: 10 });
    assert.equal(g3.folderGrant, null);
    assert.equal(g3.reason, "has 11 subfolders (over the 10 folder-grant limit)");
  } finally {
    await fs.rm(root, { recursive: true, force: true });
  }
});

test("max_subfolders rides the run body and narrows the grant (production seam)", async () => {
  // A fresh mkdtemp has 0 subfolders, so the DEFAULT limit grants it
  // (the acceptance case above). With max_subfolders: 0 the same
  // folder is refused — the per-project knob reaching the engine.
  const tempRoot = await fs.mkdtemp(join(tmpdir(), "sweave-maxsub-"));
  const target = join(tempRoot, "commit.txt");
  const { asks } = await driveTurn({
    calls: [["write", { filePath: target, content: "x" }, "c1"]],
    answer: "always allow",
    body: { max_subfolders: 0 },
  });
  assert.equal(asks.length, 1);
  assert.equal(asks[0].metadata.scope_folder, null);
  assert.match(
    asks[0].metadata.scope_guard,
    /folder grants are off for this project \(limit 0\)/,
  );
});

test("the engine default limit keeps the temp-root acceptance green", async () => {
  // No max_subfolders on the body = the engine default (64): a fresh
  // mkdtemp (0 subfolders) is folder-scoped — the commit1/commit2
  // acceptance case must not regress.
  const tempRoot = await fs.mkdtemp(join(tmpdir(), "sweave-default-"));
  const target = join(tempRoot, "commit.txt");
  const { asks } = await driveTurn({
    calls: [["write", { filePath: target, content: "x" }, "c1"]],
    answer: "always allow",
  });
  assert.equal(asks.length, 1);
  assert.ok(asks[0].metadata.scope_folder, "default limit must keep the temp grant");
  assert.equal(asks[0].metadata.scope_guard, null);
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
  // every machine this suite runs on). Litter discipline: cleaned in
  // finally (the real home is not a test dump).
  const home = process.env.USERPROFILE || process.env.HOME;
  const target = join(home, "sweave-b2-meta.txt");
  try {
    const { asks } = await driveTurn({
      calls: [["write", { filePath: target, content: "x" }, "c1"]],
      answer: "always allow",
    });
    assert.equal(asks.length, 1);
    assert.equal(asks[0].metadata.scope_folder, null);
    assert.match(asks[0].metadata.scope_guard, /(home folder|secret store)/);
    assert.equal(asks[0].metadata.scope_once, "this turn");
  } finally {
    await fs.rm(target, { force: true }).catch(() => {});
  }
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
  // Rules use os.sep, as the runtime renders them (a hard-coded "\\"
  // never matched on Linux: the first non-Windows run, 2026-11-25).
  const scratch = join(tmpdir(), "sweave", "d-scratch-1");
  const map = {
    external_directory: {
      "*": "ask",
      [scratch]: "allow",
      [scratch + sep + "*"]: "allow",
      [scratch + sep + "**"]: "allow",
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
