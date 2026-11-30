/**
 * Several replacements in one `edit` call (B5, 2026-11-30).
 *
 * Question: how does a model change several places in one file in one
 * step? Owner: `editPath` in src/tools.js. Run4's specialist made 91
 * single-call steps of 111, and 31 of its 67 edits were one-line
 * renumbers: `edit` carried one replacement, so a batch could not ride
 * one call. `edits: [...]` applies in order to one file, all or nothing
 * — a batch stays one file, so the permission check is unchanged.
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { promises as fs } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { executeTool, EXEC_TOOL_DEFS, matchTarget } from "../src/tools.js";

async function fixture(name, content) {
  const dir = await fs.mkdtemp(join(tmpdir(), "sweave-medit-"));
  await fs.writeFile(join(dir, name), content, "utf8");
  return dir;
}
const readBack = (dir, name) => fs.readFile(join(dir, name), "utf8");

test("edits apply several replacements to one file in one call", async () => {
  const dir = await fixture("a.py", "A = 18\nB = 18\nC = 1\n");
  const r = await executeTool(
    "edit",
    {
      filePath: "a.py",
      edits: [
        { oldString: "A = 18", newString: "A = 19" },
        { oldString: "B = 18", newString: "B = 19" },
      ],
    },
    { cwd: dir },
  );
  assert.equal(r.ok, true, r.error);
  assert.equal(await readBack(dir, "a.py"), "A = 19\nB = 19\nC = 1\n");
  assert.match(r.output, /2 edits/);
});

test("edits apply in order: a later edit sees an earlier one's result", async () => {
  const dir = await fixture("b.txt", "x\n");
  const r = await executeTool(
    "edit",
    { filePath: "b.txt", edits: [{ oldString: "x", newString: "y" }, { oldString: "y", newString: "z" }] },
    { cwd: dir },
  );
  assert.equal(r.ok, true, r.error);
  assert.equal(await readBack(dir, "b.txt"), "z\n");
});

test("edits are all or nothing: one miss writes nothing and names the entry", async () => {
  const dir = await fixture("c.txt", "one\ntwo\n");
  const r = await executeTool(
    "edit",
    { filePath: "c.txt", edits: [{ oldString: "one", newString: "1" }, { oldString: "three", newString: "3" }] },
    { cwd: dir },
  );
  assert.equal(r.ok, false);
  assert.match(r.error, /edits\[1\]/);
  assert.equal(await readBack(dir, "c.txt"), "one\ntwo\n");
});

test("an ambiguous entry fails unless it says replaceAll", async () => {
  const dir = await fixture("d.txt", "v\nv\n");
  const bad = await executeTool("edit", { filePath: "d.txt", edits: [{ oldString: "v", newString: "w" }] }, { cwd: dir });
  assert.equal(bad.ok, false);
  assert.match(bad.error, /edits\[0\].*2 times/);
  const ok = await executeTool(
    "edit",
    { filePath: "d.txt", edits: [{ oldString: "v", newString: "w", replaceAll: true }] },
    { cwd: dir },
  );
  assert.equal(ok.ok, true, ok.error);
  assert.equal(await readBack(dir, "d.txt"), "w\nw\n");
});

test("edits keep a CRLF file's line endings", async () => {
  const dir = await fixture("e.py", "a = 1\r\nb = 2\r\n");
  const r = await executeTool(
    "edit",
    { filePath: "e.py", edits: [{ oldString: "a = 1\nb = 2\n", newString: "a = 3\nb = 4\n" }] },
    { cwd: dir },
  );
  assert.equal(r.ok, true, r.error);
  assert.equal(await readBack(dir, "e.py"), "a = 3\r\nb = 4\r\n");
});

test("edits and a single oldString are not mixed, and edits is never empty", async () => {
  const dir = await fixture("f.txt", "q\n");
  const mixed = await executeTool(
    "edit",
    { filePath: "f.txt", oldString: "q", newString: "r", edits: [{ oldString: "q", newString: "s" }] },
    { cwd: dir },
  );
  assert.equal(mixed.ok, false);
  const empty = await executeTool("edit", { filePath: "f.txt", edits: [] }, { cwd: dir });
  assert.equal(empty.ok, false);
  assert.equal(await readBack(dir, "f.txt"), "q\n");
});

test("the edit tool's schema offers edits and no longer requires oldString", () => {
  const def = EXEC_TOOL_DEFS.find((t) => t.name === "edit");
  assert.ok(def.parameters.properties.edits, "edits is offered");
  assert.deepEqual(def.parameters.required, ["filePath"]);
  assert.match(def.description, /edits/);
});

test("newString is written literally: $& and $$ are not replacement patterns", async () => {
  const dir = await fixture("g.sh", "PRICE=0\n");
  const r = await executeTool("edit", { filePath: "g.sh", oldString: "PRICE=0", newString: "PRICE=$$ and $&" }, { cwd: dir });
  assert.equal(r.ok, true, r.error);
  assert.equal(await readBack(dir, "g.sh"), "PRICE=$$ and $&\n");
});

test("a batch is gated as its one file: the permission target is filePath", () => {
  const m = matchTarget("edit", { filePath: "../outside.txt", edits: [{ oldString: "a", newString: "b" }] });
  assert.equal(m.target, "../outside.txt");
  assert.equal(m.isPath, true);
});
