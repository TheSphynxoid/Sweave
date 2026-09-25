import assert from "node:assert/strict";
import { test } from "node:test";
import { promises as fs } from "node:fs";
import { join, resolve } from "node:path";
import { tmpdir } from "node:os";
import { executeTool, gateToolCall, matchTarget, toolStateExtra } from "../src/tools.js";

async function withTree(fn) {
  const root = await fs.mkdtemp(join(tmpdir(), "sweave-tools-"));
  try {
    return await fn(root);
  } finally {
    await fs.rm(root, { recursive: true, force: true });
  }
}

test("grep path participates in external-directory permission checks", () => {
  const cwd = resolve("C:\\sweave-test-root");
  const outside = resolve(cwd, "..", "outside.txt");
  const match = matchTarget("grep", { pattern: "needle", path: outside });
  assert.equal(match.target, "needle");
  assert.equal(match.pathTarget, outside);
  const asked = gateToolCall({ grep: "allow" }, "grep", match.target, {
    isPath: match.isPath,
    pathTarget: match.pathTarget,
    cwd,
    absPath: outside,
  });
  assert.equal(asked.verdict, "ask");
  assert.equal(asked.permission, "external_directory");
  const allowed = gateToolCall(
    { grep: "allow", external_directory: "allow" },
    "grep",
    match.target,
    { isPath: match.isPath, pathTarget: match.pathTarget, cwd, absPath: outside },
  );
  assert.equal(allowed.verdict, "allow");
  assert.equal(allowed.externalAllowed, true);
  const both = gateToolCall({ grep: "ask", external_directory: "allow" }, "grep", match.target, {
    isPath: match.isPath,
    pathTarget: match.pathTarget,
    cwd,
    absPath: outside,
  });
  assert.equal(both.verdict, "ask");
  assert.equal(both.externalVerdict, "allow");
  assert.equal(both.externalAllowed, true);
});

test("direct write scope blocks paths outside the session workspace", () => {
  const cwd = resolve("sweave-test-root");
  const inside = resolve(cwd, "src", "file.txt");
  const outside = resolve(cwd, "..", "main", "file.txt");
  const options = (path) => ({
    isPath: true,
    pathTarget: path,
    cwd,
    absPath: path,
    writeScope: cwd,
  });
  const denied = gateToolCall(
    { edit: "allow", external_directory: "allow" },
    "edit",
    outside,
    options(outside),
  );
  assert.equal(denied.verdict, "deny");
  assert.equal(denied.permission, "write_scope");
  const allowed = gateToolCall(
    { edit: "allow", external_directory: "allow" },
    "edit",
    inside,
    options(inside),
  );
  assert.equal(allowed.verdict, "allow");
});

test("grep and glob expose structured search state", async () => {
  await withTree(async (root) => {
    await fs.writeFile(join(root, "a.txt"), "needle\n");
    await fs.writeFile(join(root, "b.js"), "needle\n");
    const grep = await executeTool("grep", { pattern: "needle", include: "*.txt" }, { cwd: root });
    assert.equal(grep.ok, true);
    assert.match(grep.output, /a\.txt:1:needle/);
    assert.equal(grep._search.matchCount, 1);
    const state = toolStateExtra("grep", { pattern: "needle" }, grep);
    assert.equal(state.matchCount, 1);
    assert.equal(state.searchedFiles, 1);
    assert.equal(state.truncated, false);

    const glob = await executeTool("glob", { pattern: "*.js" }, { cwd: root });
    assert.equal(glob.ok, true);
    assert.equal(glob.output, "b.js");
    const globState = toolStateExtra("glob", { pattern: "*.js" }, glob);
    assert.equal(globState.count, 1);
    assert.equal(globState.searchedFiles, 2);
  });
});

test("grep can explicitly include ignored log files", async () => {
  await withTree(async (root) => {
    await fs.writeFile(join(root, ".gitignore"), "*.log\n");
    await fs.writeFile(join(root, "web.log"), "needle\n");
    const result = await executeTool(
      "grep",
      { pattern: "needle", include_ignored: true },
      { cwd: root },
    );
    assert.equal(result.ok, true);
    assert.match(result.output, /web\.log:1:needle/);
  });
});

test("search output caps preserve structured truncation state", async () => {
  await withTree(async (root) => {
    const line = `${"x".repeat(1000)}needle`;
    await fs.writeFile(join(root, "large.txt"), `${Array.from({ length: 200 }, () => line).join("\n")}\n`);
    const result = await executeTool("grep", { pattern: "needle" }, { cwd: root });
    assert.equal(result.ok, true);
    assert.equal(result._search.truncated, true);
    assert.ok(result.output.length <= 128 * 1024 + 100);
    assert.match(result.output, /\[truncated \d+ chars\]/);
  });
});

test("search executors reject outside targets unless authorized", async () => {
  await withTree(async (root) => {
    const outside = await fs.mkdtemp(join(tmpdir(), "sweave-tools-outside-"));
    try {
      await fs.writeFile(join(outside, "secret.txt"), "needle\n");
      const grep = await executeTool("grep", { pattern: "needle", path: outside }, { cwd: root });
      assert.equal(grep.ok, false);
      assert.match(grep.error, /outside the authorized root/);
      const glob = await executeTool("glob", { pattern: "*.txt", path: outside }, { cwd: root });
      assert.equal(glob.ok, false);
      assert.match(glob.error, /outside the authorized root/);
      const allowed = await executeTool(
        "grep",
        { pattern: "needle", path: outside },
        { cwd: root, allowOutside: true },
      );
      assert.equal(allowed.ok, true);
      assert.match(allowed.output, /secret\.txt:1:needle/);
    } finally {
      await fs.rm(outside, { recursive: true, force: true });
    }
  });
});

test("search errors stay typed and do not become empty successes", async () => {
  await withTree(async (root) => {
    const missing = await executeTool("grep", { pattern: "needle", path: "missing.txt" }, { cwd: root });
    assert.equal(missing.ok, false);
    assert.match(missing.error, /not found/);
    const invalid = await executeTool("grep", { pattern: "[" }, { cwd: root });
    assert.equal(invalid.ok, false);
    assert.match(invalid.error, /pattern/);
  });
});
