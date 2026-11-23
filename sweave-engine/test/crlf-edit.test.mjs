/**
 * Line endings across edit/write (dogfood finding 2026-11-23: every
 * multi-line `edit` on this CRLF repo missed, so agents patched files
 * through temp scripts).
 *
 * Question: whose line endings win when a model's `\n` text meets a
 * CRLF file? Owner: the file. `editPath`/`writePath` in src/tools.js
 * keep an existing file's EOL style; they never convert a file.
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { promises as fs } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { executeTool } from "../src/tools.js";

async function fixture(name, content) {
  const dir = await fs.mkdtemp(join(tmpdir(), "sweave-eol-"));
  await fs.writeFile(join(dir, name), content, "utf8");
  return dir;
}
const readBack = (dir, name) => fs.readFile(join(dir, name), "utf8");

test("multi-line edit with \\n text matches a CRLF file and keeps CRLF", async () => {
  const dir = await fixture("a.py", "def f():\r\n    return 1\r\n\r\nx = 2\r\n");
  const r = await executeTool(
    "edit",
    { filePath: "a.py", oldString: "def f():\n    return 1\n", newString: "def f():\n    return 42\n    # done\n" },
    { cwd: dir },
  );
  assert.equal(r.ok, true, r.error);
  assert.equal(await readBack(dir, "a.py"), "def f():\r\n    return 42\r\n    # done\r\n\r\nx = 2\r\n");
});

test("single-line match on a CRLF file still writes multi-line newString as CRLF", async () => {
  const dir = await fixture("b.txt", "one\r\ntwo\r\n");
  const r = await executeTool("edit", { filePath: "b.txt", oldString: "two", newString: "two\nthree" }, { cwd: dir });
  assert.equal(r.ok, true, r.error);
  assert.equal(await readBack(dir, "b.txt"), "one\r\ntwo\r\nthree\r\n");
});

test("replaceAll counts and replaces every CRLF occurrence", async () => {
  const dir = await fixture("c.txt", "a\r\nb\r\na\r\nb\r\n");
  const r = await executeTool("edit", { filePath: "c.txt", oldString: "a\nb", newString: "z", replaceAll: true }, { cwd: dir });
  assert.equal(r.ok, true, r.error);
  assert.match(r.output, /2 replacements/);
  assert.equal(await readBack(dir, "c.txt"), "z\r\nz\r\n");
});

test("LF files are untouched by the normalization", async () => {
  const dir = await fixture("d.txt", "one\ntwo\n");
  const r = await executeTool("edit", { filePath: "d.txt", oldString: "one\ntwo", newString: "1\n2" }, { cwd: dir });
  assert.equal(r.ok, true, r.error);
  assert.equal(await readBack(dir, "d.txt"), "1\n2\n");
});

test("a mixed-EOL file is never rewritten wholesale: exact bytes only", async () => {
  const dir = await fixture("e.txt", "a\r\nb\nc\r\n");
  const miss = await executeTool("edit", { filePath: "e.txt", oldString: "a\nb", newString: "x" }, { cwd: dir });
  assert.equal(miss.ok, false);
  assert.equal(await readBack(dir, "e.txt"), "a\r\nb\nc\r\n");
});

test("write over an existing CRLF file keeps CRLF", async () => {
  const dir = await fixture("f.md", "old\r\ntext\r\n");
  const r = await executeTool("write", { filePath: "f.md", content: "new\ntext\n" }, { cwd: dir });
  assert.equal(r.ok, true, r.error);
  assert.equal(await readBack(dir, "f.md"), "new\r\ntext\r\n");
});

test("write creating a new file writes the content as given", async () => {
  const dir = await fs.mkdtemp(join(tmpdir(), "sweave-eol-"));
  const r = await executeTool("write", { filePath: "g.txt", content: "a\nb\n" }, { cwd: dir });
  assert.equal(r.ok, true, r.error);
  assert.equal(await readBack(dir, "g.txt"), "a\nb\n");
});
