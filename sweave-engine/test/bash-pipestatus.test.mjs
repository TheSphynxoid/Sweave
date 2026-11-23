/**
 * Pipeline status in `bash` results (HARNESS_HARDENING_PLAN A1).
 *
 * Question: does a model learn that a stage of its pipeline failed?
 * Owner: `runBash` in src/tools.js. Evidence for the step: in the
 * Step 3 dogfood run, 170 of 174 piped test runs reported success
 * while the test hung (`timeout ... | grep ... | head` exits 0).
 * The pipeline's own exit status is unchanged (grep no-match etc.
 * keep today's meaning); the result just names every stage.
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { tmpdir } from "node:os";
import { executeTool, UNIX_SHELL, bashDescriptionFor } from "../src/tools.js";

const hasBash = process.platform !== "win32" || !!UNIX_SHELL;
const run = (command) => executeTool("bash", { command }, { cwd: tmpdir() });
const text = (r) => String(r.output ?? "") + String(r.error ?? "");

test("a failing first stage behind a succeeding pipe is named", { skip: !hasBash }, async () => {
  const r = await run("sh -c 'exit 3' | cat");
  assert.equal(r.ok, true, "the pipeline's own status (last stage) is unchanged");
  assert.match(text(r), /pipeline stages exited: 3 0/);
});

test("a timeout (124) in an earlier stage is called a timeout", { skip: !hasBash }, async () => {
  const r = await run("sh -c 'exit 124' | cat");
  assert.match(text(r), /pipeline stages exited: 124 0/);
  assert.match(text(r), /stage 1 timed out/);
});

test("a clean pipeline carries no annotation and no marker", { skip: !hasBash }, async () => {
  const r = await run("echo hi | cat");
  assert.equal(r.ok, true);
  assert.equal(r.output.trim(), "hi");
});

test("SIGPIPE from an early-closing reader is not reported as a failure", { skip: !hasBash }, async () => {
  const r = await run("yes | head -1");
  assert.equal(r.ok, true);
  assert.doesNotMatch(text(r), /pipeline stages exited/);
});

test("a single failing command keeps today's error and leaks no marker", { skip: !hasBash }, async () => {
  const r = await run("sh -c 'echo boom; exit 2'");
  assert.equal(r.ok, false);
  assert.match(r.error, /^bash: exit 2: /);
  assert.doesNotMatch(text(r), /SWEAVE_PIPESTATUS/);
});

test("the bash description says filtering output is unnecessary", () => {
  const d = bashDescriptionFor("C:\\Program Files\\Git\\bin\\bash.exe", "win32");
  assert.match(d, /stage/i);
  assert.match(d, /keeps the tail/i);
  assert.match(d, /unnecessary/i);
});
