import assert from "node:assert/strict";
import { test } from "node:test";
import { promises as fs } from "node:fs";
import { join } from "node:path";
import { tmpdir } from "node:os";
import { runSearch, SearchError } from "../src/search-core.js";

async function withTree(fn) {
  const root = await fs.mkdtemp(join(tmpdir(), "sweave-search-"));
  try {
    return await fn(root);
  } finally {
    await fs.rm(root, { recursive: true, force: true });
  }
}

async function write(root, name, content) {
  const path = join(root, name);
  await fs.mkdir(join(path, ".."), { recursive: true });
  await fs.writeFile(path, content);
}

test("grep respects source scope and include patterns", async () => {
  await withTree(async (root) => {
    await write(root, ".gitignore", "ignored.txt\nignored-dir/\n");
    await write(root, ".ignore", "ignored-by-ignore.txt\n");
    await write(root, "src/a.ts", "needle\n");
    await write(root, "src/b.js", "needle\n");
    await write(root, "ignored.txt", "needle\n");
    await write(root, "ignored-by-ignore.txt", "needle\n");
    await write(root, ".hidden.txt", "needle\n");
    await write(root, "node_modules/dep.js", "needle\n");
    await write(root, ".sweave/secret.txt", "needle\n");

    const all = await runSearch(
      { kind: "grep", cwd: root, pattern: "needle" },
      { inProcess: true },
    );
    assert.deepEqual(all.rows.map((row) => row.path), ["src/a.ts", "src/b.js"]);

    const included = await runSearch(
      { kind: "grep", cwd: root, pattern: "needle", include: "*.js" },
      { inProcess: true },
    );
    assert.deepEqual(included.rows.map((row) => row.path), ["src/b.js"]);

    const ignored = await runSearch(
      { kind: "grep", cwd: root, pattern: "needle", includeIgnored: true },
      { inProcess: true },
    );
    assert.ok(ignored.rows.some((row) => row.path === "ignored.txt"));
    assert.ok(ignored.rows.some((row) => row.path === "ignored-by-ignore.txt"));
    assert.ok(!ignored.rows.some((row) => row.path === ".sweave/secret.txt"));
  });
});

test("grep handles file targets, literals, multiline, and encodings", async () => {
  await withTree(async (root) => {
    await write(root, "literal.txt", "a.b\naxb\n");
    await write(root, "crlf.txt", "foo\r\nbar\r\nneedle\r\n");
    await write(root, "utf8-bom.txt", Buffer.concat([
      Buffer.from([0xef, 0xbb, 0xbf]),
      Buffer.from("needle\n", "utf8"),
    ]));
    const utf16 = Buffer.concat([
      Buffer.from([0xff, 0xfe]),
      Buffer.from("needle\n", "utf16le"),
    ]);
    await write(root, "utf16.txt", utf16);
    await write(root, "binary.bin", Buffer.from([0, 110, 101, 101, 100, 108, 101]));

    const literal = await runSearch(
      { kind: "grep", cwd: root, path: "literal.txt", pattern: "a.b", literal: true },
      { inProcess: true },
    );
    assert.equal(literal.rows.length, 1);
    assert.equal(literal.rows[0].line, 1);

    const multiline = await runSearch(
      { kind: "grep", cwd: root, path: "crlf.txt", pattern: "foo\\r?\\nbar", multiline: true },
      { inProcess: true },
    );
    assert.deepEqual(multiline.rows.map((row) => row.line), [1, 2]);
    assert.ok(!multiline.rows.some((row) => row.line === 4));

    const encodings = await runSearch(
      { kind: "grep", cwd: root, pattern: "needle" },
      { inProcess: true },
    );
    const paths = encodings.rows.map((row) => row.path);
    assert.ok(paths.includes("crlf.txt"));
    assert.ok(paths.includes("utf8-bom.txt"));
    assert.ok(paths.includes("utf16.txt"));
    assert.ok(!paths.includes("binary.bin"));
    assert.equal(encodings.stats.skippedReasons.binary, 1);
  });
});

test("missing targets and invalid patterns are typed failures", async () => {
  await withTree(async (root) => {
    await assert.rejects(
      runSearch({ kind: "grep", cwd: root, path: "missing.txt", pattern: "x" }, { inProcess: true }),
      (error) => error instanceof SearchError && /not found/i.test(error.message),
    );
    await assert.rejects(
      runSearch({ kind: "grep", cwd: root, pattern: "[" }, { inProcess: true }),
      (error) => error instanceof SearchError && /pattern/i.test(error.message),
    );
    await assert.rejects(
      runSearch({ kind: "grep", cwd: root, pattern: "" }, { inProcess: true }),
      (error) => error instanceof SearchError && /pattern/i.test(error.message),
    );
  });
});

test("symlinks are skipped by default and checked when followed", async () => {
  await withTree(async (root) => {
    const outside = await fs.mkdtemp(join(tmpdir(), "sweave-outside-"));
    try {
      await write(outside, "secret.txt", "needle\n");
      const link = join(root, "link.txt");
      try {
        await fs.symlink(join(outside, "secret.txt"), link, "file");
      } catch {
        return;
      }
      const skipped = await runSearch(
        { kind: "grep", cwd: root, pattern: "needle" },
        { inProcess: true },
      );
      assert.ok(!skipped.rows.some((row) => row.path.includes("link.txt")));

      const followed = await runSearch(
        { kind: "grep", cwd: root, pattern: "needle", follow: true, allowOutside: true },
        { inProcess: true },
      );
      assert.ok(followed.rows.some((row) => row.path.includes("link.txt")));
    } finally {
      await fs.rm(outside, { recursive: true, force: true });
    }
  });
});

test("grep and glob share limits, truncation, and deterministic file scope", async () => {
  await withTree(async (root) => {
    const lines = Array.from({ length: 501 }, (_, index) => `needle ${index}`).join("\n");
    await write(root, "many.txt", `${lines}\n`);
    await write(root, "z.txt", "needle\n");
    await write(root, "a.txt", "needle\n");

    const grep = await runSearch(
      { kind: "grep", cwd: root, pattern: "needle" },
      { inProcess: true },
    );
    assert.equal(grep.rows.length, 500);
    assert.equal(grep.stats.matchCount, 500);
    assert.equal(grep.stats.truncated, true);

    const glob = await runSearch(
      { kind: "glob", cwd: root, pattern: "*.txt" },
      { inProcess: true },
    );
    assert.deepEqual(glob.files.map((file) => file.path).sort(), ["a.txt", "many.txt", "z.txt"]);
    assert.equal(glob.stats.truncated, false);
  });
});

test("worker timeout returns a bounded partial result", async () => {
  await withTree(async (root) => {
    await write(root, "hostile.txt", `${"a".repeat(100000)}!`);
    const result = await runSearch(
      { kind: "grep", cwd: root, pattern: "(a+)+$" },
      { timeoutMs: 75 },
    );
    assert.equal(result.timedOut, true);
    assert.equal(result.partial, true);
    assert.ok(Array.isArray(result.rows));
  });
});
