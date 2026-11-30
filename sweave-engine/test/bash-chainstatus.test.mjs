/**
 * `;`-chain status honesty in `bash` results (HARNESS_HARDENING_PLAN
 * candidate, found 2026-11-23 by the A4 acceptance cut).
 *
 * Question: does a model learn that an earlier command in a `;` or
 * `&&` chain failed, when the chain's own exit status is only the
 * LAST command's? Owner: `runBash` in src/tools.js. Evidence for the
 * step: `timeout 35 node --test … ; echo "exit=$?"` exits 0 while
 * the test run hung, so a masked failure reads as tool-reported
 * green. The chain's own exit status is unchanged (the last
 * command's, exactly as today); the result just names every
 * non-zero earlier segment the way A1 names pipeline stages — bash
 * itself reports the per-command statuses through a DEBUG trap
 * tracking `$?`, so no shell parser is involved and `;` inside
 * quotes cannot produce a phantom segment.
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { tmpdir } from "node:os";
import { executeTool, UNIX_SHELL, bashDescriptionFor } from "../src/tools.js";

const hasBash = process.platform !== "win32" || !!UNIX_SHELL;
const run = (command) => executeTool("bash", { command }, { cwd: tmpdir() });
const text = (r) => String(r.output ?? "") + String(r.error ?? "");

test("a failing earlier command in a `;` chain is named, chain status unchanged", { skip: !hasBash }, async () => {
  const r = await run("sh -c 'exit 3' ; echo hi");
  assert.equal(r.ok, true, "the chain's own status (last command) is unchanged");
  assert.match(text(r), /chain statuses: 3 0/);
  assert.match(text(r), /an earlier command exited 3/);
});

test("a failing first command of a `&&` chain is not ok (unchanged) and not double-named", { skip: !hasBash }, async () => {
  const r = await run("sh -c 'exit 3' && echo hi");
  assert.equal(r.ok, false, "the && chain already aborts — today's error path stands");
  assert.match(r.error, /^bash: exit 3: /);
  assert.doesNotMatch(text(r), /an earlier command exited 3/, "the exit-3 IS the chain's own status, not an earlier one");
});

test("a timeout (124) in an earlier `;`-chain segment is worded as a timeout", { skip: !hasBash }, async () => {
  const r = await run("sh -c 'exit 124' ; echo hi");
  assert.equal(r.ok, true, "the masked-success shape: the chain exits 0 via its last command");
  assert.match(text(r), /chain statuses: 124 0/);
  assert.match(text(r), /an earlier command timed out/);
});

test("a clean `;`/`&&` chain carries no annotation and no marker", { skip: !hasBash }, async () => {
  const r = await run("echo a ; echo b && echo c");
  assert.equal(r.ok, true);
  assert.equal(r.output.trim(), "a\nb\nc");
  assert.doesNotMatch(text(r), /chain statuses/);
  assert.doesNotMatch(text(r), /SWEAVE_CHAINSTATUS/);
});

test("a `;` inside quotes adds no phantom segment (bash reports, no parser)", { skip: !hasBash }, async () => {
  const r = await run("echo 'a;b' ; echo hi");
  assert.equal(r.ok, true);
  assert.equal(r.output.trim(), "a;b\nhi");
  assert.doesNotMatch(text(r), /chain statuses/);
});

test("no chain marker leaks into the result of a single failing command", { skip: !hasBash }, async () => {
  const r = await run("sh -c 'echo boom; exit 2'");
  assert.equal(r.ok, false);
  assert.match(r.error, /^bash: exit 2: /);
  assert.doesNotMatch(text(r), /SWEAVE_CHAINSTATUS/);
  assert.doesNotMatch(text(r), /an earlier command/, "a lone command has no earlier segment to name");
});

test("a chain ending in a failing pipeline is named by the pipeline note, not doubly", { skip: !hasBash }, async () => {
  const r = await run("echo start ; sh -c 'exit 5' | cat");
  assert.equal(r.ok, true, "the pipeline's own status (last stage) is unchanged");
  assert.match(text(r), /pipeline stages exited: 5 0/, "A1's stage note intact under the chain trailer");
  assert.doesNotMatch(text(r), /chain statuses/, "the chain's own segments all exited 0 — no double note");
});

test("residual: a pipeline buried mid-chain stays invisible to both notes", { skip: !hasBash }, async () => {
  // Known limit, pinned on purpose: A1's PIPESTATUS is the LAST
  // pipeline's, and a pipeline's own status is its last stage's — so
  // `sh -c 'exit 5' | cat` mid-chain reads 0 in the chain entries
  // too. Extending the trailer to per-entry PIPESTATUS would name
  // pipeline-internal stages inside chains; out of scope here.
  const r = await run("sh -c 'exit 5' | cat ; echo hi");
  assert.equal(r.ok, true);
  assert.doesNotMatch(text(r), /pipeline stages exited/);
  assert.doesNotMatch(text(r), /chain statuses/);
});

test("the bash description says filtering output is unnecessary", () => {
  const d = bashDescriptionFor("C:\\Program Files\\Git\\bin\\bash.exe", "win32");
  assert.match(d, /stage/i);
  assert.match(d, /chain/i);
  assert.match(d, /keeps the tail/i);
  assert.match(d, /unnecessary/i);
});
