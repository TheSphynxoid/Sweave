// Execution-tool implementations (step 2). Zero dependencies.
//
// Permission model (opencode parity, enforced blindly from the
// orchestrator-rendered map — the engine never invents policy):
//   map = { tool: "allow"|"ask"|"deny" | { pattern: action } }
//   - string form = blanket verdict for the tool
//   - object form = pattern rules, LAST match wins (opencode rule)
//   - unknown tool key = "allow", except external_directory = "ask"
// Match targets mirror opencode: read/edit/write -> file path,
// glob -> pattern, grep -> regex, bash -> full command string,
// todo -> "*". Paths resolving OUTSIDE the turn cwd additionally
// consult the external_directory entry (default ask).
//
// ask -> ctx.askPermission({ permission, patterns, detail }) which
// the loop implements via SSE permission.asked + the Sweave
// POST /api/engine/permission round-trip. "Always" grants live in
// loop.js's memory-only per-session map (per-run + per-specialist;
// the journal never persists them).

import { exec, spawn } from "node:child_process";
import { promises as fsp, existsSync, statSync } from "node:fs";
import { join, resolve, relative, sep, isAbsolute } from "node:path";
import { runSearch } from "./search-core.js";

export const DEFAULT_BASH_TIMEOUT_MS = 120000;
export const PER_TOOL_BUDGET_MS = 1200000; // proposed 1200s, view-plan parity
export const MAX_OUTPUT_CHARS = 32768;
export const SEARCH_OUTPUT_CHARS = 128 * 1024;
// Opencode parity: an omitted read limit pages (never whole-file).
export const DEFAULT_READ_LIMIT = 2000;

// Secret-key scrub for subprocess environments (2026-10-02 security
// pass). The engine process legitimately holds SWEAVE_* plumbing
// (MCP token, engine keys) and provider API keys — a `bash` child
// running `env` must not be able to print them into the transcript,
// model context or traces. The engine's OWN fetches are unaffected
// (they read process.env in-process, not the scrubbed copies).
const SECRET_ENV_RE =
  /^SWEAVE_|_API_KEY$|_TOKEN$|_SECRET$|_PASSWORD$|_PASSWD$/i;
export function scrubEnv(env = process.env) {
  const out = {};
  for (const [k, v] of Object.entries(env)) {
    if (SECRET_ENV_RE.test(k)) continue;
    out[k] = v;
  }
  return out;
}

// Shell grounding (2026-09-15, incident b8544168fa59: a model
// emitted Unix pipes on Windows CMD for 12 minutes — 24 failures
// — because nothing named the shell). Best-offer Git Bash:
// explicit Git locations first (PATH order would grab WSL/Store
// stubs, verified live); SWEAVE_BASH_PATH overrides;
// non-Windows keeps the platform shell. Null = platform default
// (cmd.exe on Windows). Resolved once at boot, injected
// read-only for tests.
export function detectUnixShell({ platform, env, exists } = {}) {
  const plat = platform ?? process.platform;
  if (plat !== "win32") return null;
  const E = env ?? process.env;
  const candidates = [];
  if (E.SWEAVE_BASH_PATH) candidates.push(E.SWEAVE_BASH_PATH);
  const pf = E.ProgramFiles || "C:\\Program Files";
  const pfx = E["ProgramFiles(x86)"] || "C:\\Program Files (x86)";
  candidates.push(`${pf}\\Git\\bin\\bash.exe`, `${pfx}\\Git\\bin\\bash.exe`);
  const isThere = exists ?? existsSync;
  for (const c of candidates) {
    try {
      if (isThere(c)) return c;
    } catch {
      // next candidate
    }
  }
  return null;
}
export const UNIX_SHELL = detectUnixShell();

// The bash description names the shell (the model's only shell
// contract — charters stay static, this is per-boot truth).
// Pure over the detected shell + platform so tests pin both
// variants deterministically.
export function bashDescriptionFor(shell, platform) {
  const tail =
    "Oversized output keeps the tail (most recent), and every pipeline stage's and every `;`/`&&`-chain segment's exit status is reported, so piping test or build output through grep/head/tail is unnecessary (and hides failures); redirect to a file only for logs you will grep, and prefer the OS temp dir.";
  if (shell)
    return `Run a shell command in the turn cwd via Git Bash on Windows (Unix syntax: pipes, grep, head all work; prefer relative paths). ${tail}`;
  if ((platform ?? process.platform) === "win32")
    return `Run a shell command in the turn cwd via cmd.exe on Windows (no head/tail/grep pipes; prefer the read/grep tools for inspection). ${tail}`;
  return `Run a shell command in the turn cwd. ${tail}`;
}
export function bashDescription() {
  return bashDescriptionFor(UNIX_SHELL);
}

function globBody(pattern) {
  // Pragmatic glob (*, ?, **) -> regex body. Mirrors the shapes
  // opencode renders ("git commit*", "<root>\*", "<root>/**").
  let out = "";
  for (let i = 0; i < pattern.length; i++) {
    const c = pattern[i];
    if (c === "*") {
      if (pattern[i + 1] === "*") i++;
      out += ".*";
    } else if (c === "?") {
      out += ".";
    } else {
      out += c.replace(/[.+^${}()|[\]\\]/, "\\$&");
    }
  }
  return out;
}

function patternMatches(pattern, target, isPath) {
  if (pattern === "*") return true;
  try {
    const ci = isPath && process.platform === "win32";
    return new RegExp(`^${globBody(pattern)}$`, ci ? "si" : "s").test(target);
  } catch {
    return false;
  }
}

/**
 * Evaluate one permission. Returns "allow"|"ask"|"deny".
 * @param {object} map permission map from /run
 * @param {string} tool tool name
 * @param {string} target match target (path / command / pattern / "*")
 * @param {boolean} isPath whether target is a filesystem path
 */
export function evaluatePermission(map, tool, target, isPath) {
  const entry = map ? map[tool] : undefined;
  const defaults = tool === "external_directory" ? "ask" : "allow";
  if (entry === undefined) return defaults;
  if (typeof entry === "string") {
    return entry === "allow" || entry === "ask" || entry === "deny" ? entry : defaults;
  }
  if (entry && typeof entry === "object") {
    let verdict = null;
    for (const [pattern, action] of Object.entries(entry)) {
      if (patternMatches(pattern, target, isPath)) verdict = action;
    }
    if (verdict === "allow" || verdict === "ask" || verdict === "deny") return verdict;
  }
  return defaults;
}

function isOutsideCwd(cwd, absPath) {
  const rel = relative(cwd, absPath);
  return rel === ".." || rel.startsWith(`..${sep}`) || isAbsolute(rel);
}

/**
 * Gate one tool call. Returns { verdict, permission?, patterns? }.
 * Path tools additionally consult external_directory when the
 * resolved path escapes the turn cwd.
 */
export function gateToolCall(
  map,
  tool,
  target,
  { isPath = false, cwd = null, absPath = null, pathTarget = null, writeScope = null } = {},
) {
  const verdict = evaluatePermission(map, tool, target, isPath);
  const pathIsRelevant = isPath || Boolean(pathTarget);
  const outside = Boolean(pathIsRelevant && cwd && absPath && isOutsideCwd(cwd, absPath));
  const outsideWriteScope = Boolean(
    (tool === "edit" || tool === "write") &&
      writeScope &&
      cwd &&
      absPath &&
      isOutsideCwd(writeScope, absPath)
  );
  if (outsideWriteScope) {
    return {
      verdict: "deny",
      permission: "write_scope",
      patterns: [target],
      externalVerdict: "deny",
      externalAllowed: false,
    };
  }
  const externalVerdict = outside
    ? evaluatePermission(map, "external_directory", absPath, true)
    : "allow";
  if (verdict !== "allow") {
    return {
      verdict,
      permission: tool,
      patterns: [target],
      externalVerdict,
      externalAllowed: outside && externalVerdict === "allow",
    };
  }
  if (externalVerdict !== "allow") {
    return { verdict: externalVerdict, permission: "external_directory", patterns: [absPath], externalVerdict };
  }
  return {
    verdict: "allow",
    externalVerdict: "allow",
    externalAllowed: outside,
  };
}

function ok(output) {
  return { ok: true, output: String(output === undefined ? "" : output) };
}

function fail(error) {
  return { ok: false, error: String(error) };
}

/**
 * Map a filesystem throw to a typed tool failure (never a turn kill).
 *
 * A wrong path (directory as a file, missing file, denied file) is a
 * NORMAL tool error the model adjusts to — not a turn failure. Before
 * this mapping, any fs throw past the narrow pre-checks (EISDIR on
 * `write`, TOCTOU deletes, EACCES) escaped `executeTool` as a
 * rejection, and loop.js treats a rejected tool as turn-fatal: the
 * whole turn failed AND the journal kept an unanswered assistant
 * call (the 2026-09-19 session-poison class). Errno shapes:
 * EISDIR (used a directory as a file), EACCES/EPERM, ENOENT, ENOSPC,
 * ENAMETOOLONG; anything else rides the raw first line.
 */
function fsFail(verb, target, err) {
  const code = (err && (err.code || (err.cause && err.cause.code))) || "";
  const where = target ? `: ${target}` : "";
  switch (code) {
    case "EISDIR":
      return fail(`${verb}: is a directory${where}`);
    case "EACCES":
    case "EPERM":
      return fail(`${verb}: permission denied${where}`);
    case "ENOENT":
      return fail(`${verb}: no such file or directory${where}`);
    case "ENOSPC":
      return fail(`${verb}: disk full${where}`);
    case "ENAMETOOLONG":
      return fail(`${verb}: name too long${where}`);
    default: {
      const msg = err && err.message ? String(err.message).split("\n")[0] : String(err);
      return fail(`${verb}: ${msg}${where}`);
    }
  }
}

function truncateOutput(text, limit = MAX_OUTPUT_CHARS) {
  if (text.length <= limit) return { text, truncated: false };
  return {
    text: text.slice(0, limit) + `\n... [truncated ${text.length - limit} chars]`,
    truncated: true,
  };
}

/**
 * Tail-cut for streaming-style outputs (bash): failures and verdicts
 * live at the END, so an oversized result keeps the most recent
 * bytes and names the head cut. Opencode-parity direction.
 */
function truncateTail(text) {
  if (text.length <= MAX_OUTPUT_CHARS) return { text, truncated: false };
  const cut = text.length - MAX_OUTPUT_CHARS;
  return {
    text: `... [truncated ${cut} chars from the start — showing the tail]\n` + text.slice(cut),
    truncated: true,
  };
}

async function readPath(cwd, filePath, offset, limit) {
  const abs = resolve(cwd, filePath);
  let st;
  try {
    st = statSync(abs);
  } catch {
    return fail(`read: no such file or directory: ${filePath}`);
  }
  if (st.isDirectory()) {
    const entries = await fsp.readdir(abs, { withFileTypes: true });
    const lines = entries.map((e) => `${e.isDirectory() ? e.name + "/" : e.name}`);
    return ok(lines.join("\n"));
  }
  if (st.size > 4 * 1024 * 1024) return fail("read: file too large (>4MB)");
  let raw;
  try {
    raw = await fsp.readFile(abs, "utf8");
  } catch (e) {
    // TOCTOU delete, EACCES, or a stat-raced directory: a normal
    // tool failure, never a turn kill.
    return fsFail("read", filePath, e);
  }
  if (raw.includes("\0")) return fail("read: binary file");
  const lines = raw.split("\n");
  // A trailing newline is a terminator, not a line: without this a
  // 3-line file reports 4 lines and numbers a phantom empty "4: ".
  if (lines.length > 1 && lines[lines.length - 1] === "") lines.pop();
  const total = lines.length;
  const start = Math.max(0, (offset || 1) - 1);
  // Opencode parity: omitted limit pages (default window), it never
  // means whole-file — the 2026-09-14 incident was a limit-less read
  // dumping 607K chars into history. Explicit limits still win.
  const effLimit = limit || DEFAULT_READ_LIMIT;
  const slice = lines.slice(start, start + effLimit);
  // 1-based line numbers ride every content line (hygiene 2026-09-20:
  // models hand-counted lines to build edit oldStrings — a 16% miss
  // rate in the live journal). Reference only: the N: prefix is NOT
  // file content and must never be copied into edit oldString (the
  // read description says so; the edit hint names the line range).
  const numbered = slice.map((ln, i) => `${start + i + 1}: ${ln}`);
  let text = numbered.join("\n");
  const last = start + slice.length;
  if (last < total) {
    text += `\n\n(Showing lines ${start + 1}-${last} of ${total}. Use offset=${last + 1} to continue.)`;
  }
  return ok(text);
}

// `edits` (B5, 2026-11-30): several replacements in one file, applied
// in order to the in-memory text and written once — all or nothing. A
// batch stays ONE file, so the permission check (matchTarget on
// filePath) is unchanged. Run4's specialist spent 91 of 111 steps on
// single calls; a one-replacement `edit` could not carry a batch.
async function editPath(cwd, filePath, oldString, newString, replaceAll, edits) {
  const abs = resolve(cwd, filePath);
  let raw;
  try {
    raw = await fsp.readFile(abs, "utf8");
  } catch (e) {
    // EISDIR here is the "used a directory as a file" case — name
    // it, don't misreport "no such file".
    return fsFail("edit", filePath, e);
  }
  const batch = edits !== undefined && edits !== null;
  if (batch) {
    if (typeof oldString === "string" && oldString) {
      return fail("edit: give either oldString/newString or edits, not both");
    }
    if (!Array.isArray(edits) || edits.length === 0) {
      return fail("edit: edits must be a non-empty list of {oldString, newString}");
    }
  }
  const list = batch ? edits : [{ oldString, newString, replaceAll }];
  // The file owns its line endings (dogfood 2026-11-23): on a pure
  // CRLF file a model's `\n` text can never match byte-for-byte, so
  // both sides are spoken in the file's EOL. Mixed files stay exact.
  const crlf = isPureCrlf(raw);
  let text = raw;
  let total = 0;
  for (let i = 0; i < list.length; i++) {
    const entry = list[i] && typeof list[i] === "object" ? list[i] : {};
    const tag = batch ? `edit: edits[${i}]: ` : "edit: ";
    let oldText = entry.oldString;
    let newText = String(entry.newString ?? "");
    if (typeof oldText !== "string" || !oldText) return fail(`${tag}oldString must be non-empty`);
    if (crlf) {
      oldText = toCrlf(oldText);
      newText = toCrlf(newText);
    }
    const count = text.split(oldText).length - 1;
    if (count === 0) {
      // Close-match hint (EDIT_HINT_PLAN, 2026-09-16): a near-miss
      // stays a failure — the text just names where and how close,
      // with visible whitespace so the model verifies instead of
      // blind re-reading. Compare-only: normalization never reaches
      // the write path (exact application below still runs on raw
      // bytes). Far-miss keeps the bare contract string verbatim.
      const hint = editCloseMatchHint(text, oldText);
      if (hint) return fail(batch ? hint.replace(/^edit: /, tag) : hint);
      return fail(`${tag}oldString not found in file`);
    }
    if (count > 1 && !entry.replaceAll) {
      return fail(`${tag}oldString matches ${count} times; use replaceAll or add context`);
    }
    // split/join, never String.replace with a string: a `$&` or `$$` in
    // the model's newString is text to write, not a replacement pattern.
    if (entry.replaceAll) {
      text = text.split(oldText).join(newText);
    } else {
      const at = text.indexOf(oldText);
      text = text.slice(0, at) + newText + text.slice(at + oldText.length);
    }
    total += count;
  }
  try {
    await fsp.writeFile(abs, text, "utf8");
  } catch (e) {
    return fsFail("edit", filePath, e);
  }
  const reps = `${total} replacement${total === 1 ? "" : "s"}`;
  return ok(batch ? `edited ${filePath} (${list.length} edits, ${reps})` : `edited ${filePath} (${reps})`);
}

// Visible-whitespace rendering for the edit close-match hint:
// the model verifies the shown region against its text instead
// of trusting a claim. Non-ASCII markers ride the error string
// (tool results already carry UTF-8; capResult bounds the size).
function showWhitespace(text) {
  return String(text).replace(/\r/g, "␍").replace(/\t/g, "→").replace(/ /g, "·");
}

function normWsLine(line) {
  return line.replace(/[ \t]+/g, " ").trim();
}

function lineOf(text, index) {
  let n = 1;
  for (let i = 0; i < index && i < text.length; i++) {
    if (text[i] === "\n") n++;
  }
  return n;
}

// Best-effort near-miss explanation for an edit with zero exact
// matches. Returns a hint string or null (far-miss → caller keeps
// the bare contract string). Never applies anything.
function editCloseMatchHint(raw, oldString) {
  const rawLf = raw.replace(/\r\n/g, "\n");
  const oldLf = oldString.replace(/\r\n/g, "\n");
  // 1) Line-ending retry (compare-only): LF-sent oldString against
  // a CRLF file. Line numbers are identical on both sides (the
  // fold drops no newlines).
  if (rawLf !== raw || oldLf !== oldString) {
    const idx = oldLf ? rawLf.indexOf(oldLf) : -1;
    if (idx >= 0) {
      const l1 = lineOf(rawLf, idx);
      // Trailing newlines don't extend the region (an oldString of
      // "line two\n" matched line 2, not "lines 2-3").
      const l2 = l1 + oldLf.replace(/\n+$/, "").split("\n").length - 1;
      return `edit: oldString not found (line-ending mismatch — the file uses CRLF around lines ${l1}-${l2}; resend oldString with \\r\\n endings, copied exactly as read)`;
    }
  }
  // 2) Whitespace-insensitive window search: every normalized
  // oldString line must equal the file window's normalized lines
  // ("differs in whitespace only" — the high threshold; anything
  // looser would mislead more than a bare failure). Bounded: huge
  // files and huge oldStrings keep the bare failure.
  if (raw.length > 1000000) return null;
  const HINT_MAX_LINES = 20;
  const HINT_MAX_CHARS = 2000;
  const rawLines = raw.split("\n");
  const normed = rawLines.map(normWsLine);
  const normOld = oldLf.split("\n").map(normWsLine);
  if (normOld.length > HINT_MAX_LINES) return null;
  // Trailing blank lines don't extend the region (an oldString of
  // "foo\n" names line N, not "lines N-N+1").
  while (normOld.length > 1 && normOld[normOld.length - 1] === "") normOld.pop();
  const anchor = normOld.findIndex((l) => l !== "");
  if (anchor < 0) return null;
  for (let s = 0; s + normOld.length <= normed.length; s++) {
    if (normed[s + anchor] !== normOld[anchor]) continue;
    let all = true;
    for (let k = 0; k < normOld.length; k++) {
      if (normed[s + k] !== normOld[k]) { all = false; break; }
    }
    if (!all) continue;
    const a = s + 1;
    const b = s + normOld.length;
    const region = rawLines.slice(s, s + normOld.length).join("\n").slice(0, HINT_MAX_CHARS);
    return `edit: oldString not found; closest region lines ${a}-${b} (whitespace differs — space=· tab=→ CR=␍; copy exactly as read):\n${showWhitespace(region)}`;
  }
      return null;
}

// TOOL_CARDS 2b (2026-09-17): the overwrite diff needs the PRE-WRITE
// bytes. Captured here (the site that owns the write window, racing
// nothing else in this turn), so toolStateExtra can project
// mode/linesRemoved/old_capture WITHOUT a second read. Best-effort:
// a missing file means a create, an unreadable or too-big old file
// means NO capture (the detail degrades to preview + stats), and
// NOTHING here can fail the turn (writePath still writes).
const WRITE_OLD_CAPTURE_CHARS = 200000;

async function captureOldWrite(abs) {
  try {
    const pre = await fsp.readFile(abs, "utf8");
    if (!pre) return null;
    return pre.length <= WRITE_OLD_CAPTURE_CHARS ? pre : null;
  } catch {
    // No pre-existing file (or unreadable) -> the write is a create
    // (or degrades to preview + stats). Never fails the turn.
    return null;
  }
}

/** True when every line break in *text* is CRLF (and there is one). */
function isPureCrlf(text) {
  return text.includes("\r\n") && !/(^|[^\r])\n/.test(text);
}

/** Every bare `\n` (and existing `\r\n`) becomes `\r\n`. */
function toCrlf(text) {
  return String(text).replace(/\r?\n/g, "\r\n");
}

async function writePath(cwd, filePath, content) {
  // Missing content writes nothing (hygiene 2026-09-20: the old
  // coerce-to-empty silently created empty files on arg drops).
  if (content === undefined || content === null) {
    return fail(`write: 'content' is required (missing — nothing was written${filePath ? ` to ${filePath}` : ""})`);
  }
  const abs = resolve(cwd, filePath);
  // Pre-write old-capture BEFORE the bytes change (never after).
  const old = await captureOldWrite(abs);
  // Overwriting a pure-CRLF file keeps CRLF (the file owns its EOL);
  // a new file is written exactly as given.
  let text = String(content);
  let pre = null;
  try {
    pre = await fsp.readFile(abs, "utf8");
  } catch {}
  if (pre && isPureCrlf(pre)) text = toCrlf(text);
  try {
    await fsp.mkdir(join(abs, ".."), { recursive: true });
    await fsp.writeFile(abs, text, "utf8");
  } catch (e) {
    // The "used a directory as a file" case lands here as EISDIR —
    // a normal tool failure, never a turn kill.
    return fsFail("write", filePath, e);
  }
  return { ...ok(`wrote ${filePath}`), _old: old };
}

/**
 * True when a bash command uses a heredoc (`<<`/`<<-` with an
 * UPPERCASE delimiter: `<<EOF`, `<<'PY'`). Herestrings (`<<<`),
 * shifts (`x<<2`), and lowercase redirections (`<< b`) return
 * false. Exported for tests (pure predicate over the command
 * string — no shell involved).
 */
export function bashHeredocRejected(command) {
  return (
    typeof command === "string" &&
    /(?<!<)<<-?\s*['"]?[A-Z][A-Z0-9_]*['"]?/.test(command)
  );
}

// Pipeline status (HARNESS_HARDENING_PLAN A1, 2026-11-23): a
// pipeline's exit status is its LAST stage's, so `timeout 60 node
// --test x | grep ... | head` reports success while the test hung
// (Step 3 dogfood: 170 of 174 piped test runs). Under bash the
// command is followed by a trailer that prints PIPESTATUS to stderr
// behind a marker and re-exits with the last stage's status, so the
// pipeline's meaning is unchanged; the marker is stripped and any
// failing earlier stage is named in the result. Heredocs are
// rejected before this point, so appending a line is safe. 141
// (SIGPIPE: the reader closed early, e.g. `| head`) is not a failure.
const PIPESTATUS_MARK = "__SWEAVE_PIPESTATUS__";
const STATUS_SHELL =
  UNIX_SHELL || (process.platform !== "win32" && existsSync("/bin/bash") ? "/bin/bash" : null);

// Chain status (HARNESS_HARDENING_PLAN candidate, 2026-11-30): a
// `;`/`&&` chain's exit status is its LAST command's, so `timeout 35
// node --test … ; echo "exit=$?"` exits 0 while the test hung (the
// A4 acceptance cut, 2026-11-23). No shell parser: under bash the
// command is PREPENDED with a DEBUG trap that records $? before
// every list member (bash restores $? after the trap body, so the
// model's own `echo "exit=$?"` still reads the real status; quoted
// `;` is never seen because bash — not a regex — walks the text).
// The trap's fire model (verified live, probes p1-q4): it fires
// before EACH member — pipeline elements, subshells, skipped-`&&`
// branches included — always reading the PREVIOUS member's status,
// so a pipeline's internal stage failure never enters the list (A1
// names that; no double note). Extras in the list (the first fire
// before any user command ran, stale repeats, trailer reads) are
// why a failing entry is named without claiming which segment: a
// non-zero value can only come from a command bash actually ran.
// The chain's own status (its last command's) is unchanged; 141
// (SIGPIPE) is not a failure, mirroring A1. The cmd.exe path
// (STATUS_SHELL null) is untouched.
const CHAINSTATUS_MARK = "__SWEAVE_CHAINSTATUS__";

// One trailer for both notes: a chain wrapper cannot nest around A1's
// (A1's former standalone trailer ended on its own exit, which would
// strand anything appended after it), and the order inside is load-bearing — PIPESTATUS is read by
// the FIRST command after the user command (the trap's own last
// assignment does not clobber it, verified live: probe p7), the two
// markers print after `trap - DEBUG` (the trap must be off before
// the prints, or the print line itself would be recorded and the
// chain marker would not sit at the end of stderr), and the final
// exit carries the pipeline's/chain's own status — ending on a
// printf would re-exit 0 over a failing chain. The chain marker
// prints LAST, so takeChainStatus strips first.
function withStatusTrailer(command) {
  return (
    `__sweave_cs=(); trap '__sweave_cs+=("$?")' DEBUG; ` +
    `${command}\n` +
    `__sweave_ps=("\${PIPESTATUS[@]}"); trap - DEBUG; ` +
    `printf '\\n${PIPESTATUS_MARK}%s\\n' "\${__sweave_ps[*]}" >&2; ` +
    `printf '\\n${CHAINSTATUS_MARK}%s\\n' "\${__sweave_cs[*]:1}" >&2; ` +
    `exit "\${__sweave_ps[\${#__sweave_ps[@]}-1]}"`
  );
}

/** Strip the chain marker; return [cleanStderr, chainNote|null]. */
function takeChainStatus(stderr) {
  const re = new RegExp(`\\r?\\n?${CHAINSTATUS_MARK}([0-9 ]*)\\r?\\n?$`);
  const m = re.exec(stderr || "");
  if (!m) return [stderr || "", null];
  const clean = (stderr || "").slice(0, m.index);
  // The printed list skipped the first fire (`:1`), so it holds the
  // user statuses read one step behind: each segment's status, then
  // the chain's own final status (read just before the PIPESTATUS
  // capture), then the capture assignment's own constant 0. Drop
  // that trailing artifact; the rest are the segment statuses, the
  // last of which IS the chain's own status (== the trailer's exit).
  const entries = m[1].trim().split(/\s+/).filter(Boolean).map(Number);
  const segs = entries.slice(0, -1);
  if (segs.length < 2) return [clean, null];
  const earlier = segs
    .slice(0, -1)
    .filter((code) => code !== 0 && code !== 141);
  if (!earlier.length) return [clean, null];
  const named = earlier
    .map((code) => (code === 124 ? "an earlier command timed out" : `an earlier command exited ${code}`))
    .join(", ");
  return [clean, `[chain statuses: ${segs.join(" ")} — ${named}; the chain's own status is its last command's]`];
}


/** Strip the marker; return [cleanStderr, stagesNote|null]. */
function takePipeStatus(stderr) {
  const re = new RegExp(`\\r?\\n?${PIPESTATUS_MARK}([0-9 ]*)\\r?\\n?$`);
  const m = re.exec(stderr || "");
  if (!m) return [stderr || "", null];
  const clean = (stderr || "").slice(0, m.index);
  const stages = m[1].trim().split(/\s+/).filter(Boolean).map(Number);
  if (stages.length < 2) return [clean, null];
  const bad = stages
    .slice(0, -1)
    .map((code, i) => ({ code, i }))
    .filter(({ code }) => code !== 0 && code !== 141);
  if (!bad.length) return [clean, null];
  const named = bad
    .map(({ code, i }) => (code === 124 ? `stage ${i + 1} timed out` : `stage ${i + 1} exited ${code}`))
    .join(", ");
  return [
    clean,
    `[pipeline stages exited: ${stages.join(" ")} — ${named}; the pipeline's own status is its last stage's]`,
  ];
}

function runBash(cwd, command, timeoutMs, signal) {
  return new Promise((resolvePromise) => {
    // Heredoc guard (agent parity): `cat <<EOF ...` file authoring
    // through bash burns rounds on quoting (Git-Bash heredocs cost a
    // live turn six attempts once) and bypasses the gated write
    // path. Reject with a typed pointer to the write tool instead of
    // executing (see bashHeredocRejected for the exact shape).
    if (bashHeredocRejected(command)) {
      resolvePromise({
        ok: false,
        error:
          "rejected: bash heredocs (<<) are not executed — author file content " +
          "with the write tool (gated, quoted correctly), or feed stdin with " +
          "printf/a pipe instead",
      });
      return;
    }
    // No-rotation invariant: a kill must actually kill. An aborted
    // turn leaves no blind work behind — the child dies here, not at
    // its own timeout.
    if (signal && signal.aborted) {
      resolvePromise({ ok: false, error: "bash: aborted before start" });
      return;
    }
    const timeout = Math.max(1000, timeoutMs || DEFAULT_BASH_TIMEOUT_MS);
    const onAbort = () => {
      try {
        child.kill("SIGKILL");
      } catch {}
      // The callback above may never fire after a kill on some
      // platforms — settle explicitly so /abort never waits.
      settle({ ok: false, error: "bash: aborted (killed on turn stop)" });
    };
    const settle = (value) => {
      if (signal) {
        try {
          signal.removeEventListener("abort", onAbort);
        } catch {}
      }
      resolvePromise(value);
    };
    const child = exec(
      STATUS_SHELL ? withStatusTrailer(command) : command,
      {
        cwd,
        timeout,
        maxBuffer: 4 * 1024 * 1024,
        windowsHide: true,
        // Secret scrub (2026-10-02): children never see the engine's
        // token/provider keys — `env` in bash output used to carry
        // them straight into the model context and traces.
        env: scrubEnv(),
        // Best-offer shell (2026-09-15): Git Bash on Windows when
        // detected (verified live: pipes + exit codes propagate;
        // abort still kills the direct child — grandchildren may
        // orphan exactly as under cmd, no worse). Undefined keeps
        // the platform default.
        // POSIX: bash explicitly (PIPESTATUS), when present.
        ...(STATUS_SHELL ? { shell: STATUS_SHELL } : {}),
      },
      (error, stdout, stderr) => {
        // Strip in print order: the chain marker sits at the end
        // of stderr (printed last by the trailer), so takeChainStatus
        // peels it off first and takePipeStatus then sees the pipe
        // line as the tail, exactly as before.
        const [pipeClean, chainNote] = takeChainStatus(stderr);
        const [cleanErr, stagesNote] = takePipeStatus(pipeClean);
        const out = truncateTail(
          (stdout || "") +
            (cleanErr ? `\n[stderr]\n${cleanErr}` : "") +
            (stagesNote ? `\n${stagesNote}` : "") +
            (chainNote ? `\n${chainNote}` : "")
        );
        if (error) {
          if (error.killed && (error.signal === "SIGTERM" || error.signal === "SIGKILL")) {
            settle({
              ok: false,
              error: `bash: timed out after ${timeout}ms (partial output kept)`,
              partial: out.text,
            });
        } else {
          let errText = `bash: exit ${error.code}: ${out.text.slice(-2000)}`;
          // cmd.exe Unix-ism pointer (hygiene 2026-09-20: 89
          // head/pwd-class failures on 09-14/09-15, zero since the
          // shell grounding landed — this is the backstop, not the
          // fix; it fires only on cmd's own diagnostic).
          if (/is not recognized as an internal/i.test(out.text)) {
            errText += `\n(hint: this shell has no Unix tools (head/tail/grep/pwd do not exist here) — use the read/grep tools for inspection, and match the shell named in the bash tool description)`;
          }
          settle({ ok: false, error: errText });
        }
        } else {
          settle(ok(out.text));
        }
      }
    );
    if (signal) {
      signal.addEventListener("abort", onAbort, { once: true });
    }
    void child;
  });
}


function searchOutput(kind, result) {
  if (kind === "glob") return result.files.map((file) => file.path).join("\n");
  return result.rows.map((row) => `${row.path}:${row.line}:${row.text}`).join("\n");
}

async function executeSearchTool(kind, args, execCtx) {
  const pattern = String(args.pattern ?? "");
  if (!pattern) return fail(`${kind}: pattern is required`);
  const result = await runSearch({
    kind,
    cwd: execCtx.cwd,
    path: args.path,
    pattern,
    include: args.include,
    literal: args.literal,
    caseInsensitive: args.case_insensitive,
    multiline: args.multiline,
    dotAll: args.dot_all,
    unicode: args.unicode,
    hidden: args.hidden,
    includeIgnored: args.include_ignored,
    follow: args.follow,
    allowOutside: execCtx.allowOutside,
    restrictFollowToTarget: true,
  }, { signal: execCtx.signal });
  const output = searchOutput(kind, result);
  const payload = {
    ok: !result.timedOut && !result.aborted,
    output,
    _search: {
      ...result.stats,
      resultCount: kind === "glob" ? result.files.length : result.rows.length,
    },
  };
  if (result.timedOut) {
    payload.error = `${kind}: search budget exceeded`;
    payload.partial = output;
  }
  if (result.aborted) {
    payload.error = `${kind}: search aborted`;
    payload.partial = output;
  }
  return payload;
}

const TODO_STATUSES = new Set(["pending", "in_progress", "completed", "cancelled"]);
const TODO_PRIORITIES = new Set(["high", "medium", "low"]);

function todoWrite(session, todos) {
  if (!Array.isArray(todos)) return fail("todo: todos must be a list");
  for (const t of todos) {
    if (!t || typeof t.content !== "string" || !t.content) {
      return fail("todo: every item needs a non-empty content string");
    }
    if (!TODO_STATUSES.has(t.status)) {
      return fail(`todo: bad status ${JSON.stringify(t.status)} (pending|in_progress|completed|cancelled)`);
    }
    if (!TODO_PRIORITIES.has(t.priority)) {
      return fail(`todo: bad priority ${JSON.stringify(t.priority)} (high|medium|low)`);
    }
  }
  session.todos = todos.map((t) => ({ content: t.content, status: t.status, priority: t.priority }));
  return ok(JSON.stringify(session.todos, null, 2));
}

// Read-only git inspection (argv-exec, never a shell string).
const GIT_VERBS = new Set(["log", "show", "status", "diff", "branch", "ls-files", "rev-parse"]);
// Bounds: git must never hang the turn on a credential prompt or
// pager, and must never accumulate unbounded bytes. The shared
// 1200s per-tool race is the backstop, not the plan: 60s per git
// call, ignored stdin (prompts read EOF), no TTY (pipes never page),
// askpass neutered, 1MB accumulation cap (capResult's 32K still
// applies downstream).
const GIT_TIMEOUT_MS = 60000;
const GIT_ACCUMULATE_CAP = 1024 * 1024;
// Args starting with "-" are denied except this allowlist (structural,
// not a parser). Dangerous git flags are denied explicitly below.
const GIT_FLAG_ALLOW = new Set(["--stat", "--oneline", "-n", "--name-only", "--porcelain"]);
const GIT_FLAG_DENY_PREFIX = ["--upload-pack", "--exec", "-c", "--config"];

function runGit(cwd, verb, args, signal) {
  return new Promise((resolvePromise) => {
    // Omitted verb defaults to status (hygiene 2026-09-20: 4 live
    // turns called git with no verb at all — all wanted read-only
    // state, and status is the safe shape of that).
    const v = verb || "status";
    if (!GIT_VERBS.has(v)) {
      resolvePromise({ ok: false, error: `rejected: unknown git verb ${JSON.stringify(verb)} (allowed: ${[...GIT_VERBS].join(", ")})` });
      return;
    }
    const rawArgs = Array.isArray(args) ? args : [];
    for (const a of rawArgs) {
      if (typeof a !== "string") {
        resolvePromise({ ok: false, error: `rejected: git args must be strings (e.g. ["--oneline"], not ${JSON.stringify(a)})` });
        return;
      }
      if (GIT_FLAG_DENY_PREFIX.some((d) => a === d || a.startsWith(d + "="))) {
        resolvePromise({ ok: false, error: `rejected: git flag denied: ${a} (allowed flags: ${[...GIT_FLAG_ALLOW].join(", ")}; fused -n20 / --flag=value forms ok)` });
        return;
      }
      // Bare "-n"/"--flag value" splits ride as separate argv entries;
      // "-n20"/"--flag=value" fused forms carry their payload inline.
      const fused = a.startsWith("-") && !GIT_FLAG_ALLOW.has(a) && !/^(-n\d+|--[A-Za-z-]+=.+)$/.test(a);
      if (fused) {
        resolvePromise({ ok: false, error: `rejected: git flag denied: ${a} (allowed flags: ${[...GIT_FLAG_ALLOW].join(", ")}; fused -n20 / --flag=value forms ok)` });
        return;
      }
    }
    // Default paging (read->2000 doctrine): `log` pages -n 20
    // --oneline unless args say otherwise; explicit wins.
    let finalArgs = [...rawArgs];
    if (v === "log") {
      const hasN = finalArgs.some((a) => /^-n(\d+)?$/.test(a) || a === "--max-count");
      if (!hasN) finalArgs = ["-n", "20", "--oneline", ...finalArgs];
    }
    if (signal && signal.aborted) {
      resolvePromise({ ok: false, error: "git: aborted before start" });
      return;
    }
    const settle = (value) => resolvePromise(value);
    let child;
    try {
      const spawnOpts = {
        cwd,
        windowsHide: true,
        stdio: ["ignore", "pipe", "pipe"],
        timeout: GIT_TIMEOUT_MS,
        env: {
          ...scrubEnv(),
          GIT_ASKPASS: "echo",
          GIT_TERMINAL_PROMPT: "0",
        },
      };
      if (signal && typeof AbortSignal !== "undefined" && signal instanceof AbortSignal) {
        spawnOpts.signal = signal;
      }
      child = spawn("git", [v, ...finalArgs], spawnOpts);
    } catch (e) {
      resolvePromise({ ok: false, error: `git: failed to start (${e && e.message ? e.message : e}) — is git installed and on PATH?` });
      return;
    }
    let out = "";
    let err = "";
    let capped = false;
    const onData = (buf, acc) => {
      if (capped) return acc;
      const next = acc + String(buf);
      if (next.length > GIT_ACCUMULATE_CAP) {
        capped = true;
        return next.slice(0, GIT_ACCUMULATE_CAP);
      }
      return next;
    };
    if (child.stdout) child.stdout.on("data", (d) => { out = onData(d, out); });
    if (child.stderr) child.stderr.on("data", (d) => { err = onData(d, err); });
    child.on("error", (e) => {
      const msg = e && e.code === "ENOENT"
        ? "git: git executable not found — install git and ensure it is on PATH"
        : `git: failed to start (${e && e.message ? e.message : e})`;
      settle({ ok: false, error: msg });
    });
    child.on("close", (code, signalName) => {
      const text = (out + (err ? `\n[stderr]\n${err}` : "")).trim();
      const tail = capped ? `\n... [accumulation capped at ${GIT_ACCUMULATE_CAP} chars]` : "";
      if (signal && signal.aborted) {
        settle({ ok: false, error: "git: aborted (killed on turn stop)" });
      } else if (signalName === "SIGTERM" && code === null) {
        settle({ ok: false, error: `git: timed out after ${GIT_TIMEOUT_MS}ms${tail}` });
      } else if (code === 0) {
        settle(ok(text + tail));
      } else if (/not a git repository/i.test(text)) {
        settle({ ok: false, error: `git: not a git repository (${cwd})` });
      } else {
        settle({ ok: false, error: `git: exit ${code}: ${text.slice(-2000)}${tail}` });
      }
    });
  });
}

// OpenAI function schemas. Descriptions stay reference-tight: the
// orchestrator prompt already teaches the contract (tool-context
// budget standing rule). The todo discipline rides here because no
// prompt teaches it — the documented budget exception.
/**
 * What each tool touches, for the step scheduler in loop.js (which owns
 * ordering; CONCURRENT_TOOLS_PLAN Step 1). `reads`/`writes` are scoped to
 * the worktree of the call's target; `bash` writes are unknown, so it
 * counts as a write to its cwd's tree. `serial` = session or human state:
 * runs alone, in call order. Anything unlisted is `serial` (safe default).
 */
export const TOOL_ACCESS = Object.freeze({
  read: "reads",
  glob: "reads",
  grep: "reads",
  git: "reads",
  edit: "writes",
  write: "writes",
  bash: "writes",
  todo: "serial",
  // Sweave tools (sweave.js): defer/list touch no tree; the rest carry
  // human or session state.
  defer: "free",
  list_specialists: "free",
  ask_human: "serial",
  escalate: "serial",
  hand_off: "serial",
  report_back: "serial",
});

export function toolAccess(name) {
  return TOOL_ACCESS[name] || "serial";
}

export const EXEC_TOOL_DEFS = [
  {
    name: "read",
    description:
      "Read a file (offset/limit, 1-based; omitted limit pages 2000 lines — use offset to continue) or list a directory. File lines carry N: numbers for reference (never include the prefix in edit oldString).",
    parameters: {
      type: "object",
      properties: {
        filePath: { type: "string", description: "Path relative to the turn cwd" },
        offset: { type: "number" },
        limit: { type: "number", description: "Max lines (default 2000)" },
      },
      required: ["filePath"],
    },
  },
  {
    name: "edit",
    description: "Exact-string file edit (oldString must match verbatim — read the region first and copy content exactly, without N: line-number prefixes). To change several places in one file, pass edits: [{oldString, newString, replaceAll?}] instead of oldString/newString: applied in order, all or nothing, in one call. Edits to different files can go as separate edit calls in the same step.",
    parameters: {
      type: "object",
      properties: {
        filePath: { type: "string" },
        oldString: { type: "string" },
        newString: { type: "string" },
        replaceAll: { type: "boolean" },
        edits: {
          type: "array",
          items: {
            type: "object",
            properties: {
              oldString: { type: "string" },
              newString: { type: "string" },
              replaceAll: { type: "boolean" },
            },
            required: ["oldString", "newString"],
          },
        },
      },
      required: ["filePath"],
    },
  },
  {
    name: "write",
    description: "Create or overwrite a file (gated by the edit permission).",
    parameters: {
      type: "object",
      properties: {
        filePath: { type: "string" },
        content: { type: "string" },
      },
      required: ["filePath", "content"],
    },
  },
  {
    name: "bash",
    description: bashDescription(),
    parameters: {
      type: "object",
      properties: {
        command: { type: "string" },
        timeout: { type: "number", description: "Timeout in ms" },
      },
      required: ["command"],
    },
  },
  {
    name: "glob",
    description: "Find files by pattern (sorted by modification time). Patterns match the basename or repo-relative path; hidden and ignored files are excluded by default.",
    parameters: {
      type: "object",
      properties: {
        pattern: { type: "string" },
        path: { type: "string" },
        literal: { type: "boolean", description: "Match pattern verbatim, not as a glob" },
        hidden: { type: "boolean", description: "Include hidden source files" },
        include_ignored: { type: "boolean", description: "Include files excluded by ignore rules" },
        follow: { type: "boolean", description: "Follow authorized symlinks" },
      },
      required: ["pattern"],
    },
  },
  {
    name: "grep",
    description:
      "Regex search across source files (up to 500 matching lines). Hidden and ignored files are excluded by default; pass literal:true for plain text.",
    parameters: {
      type: "object",
      properties: {
        pattern: { type: "string" },
        path: { type: "string" },
        include: { type: "string" },
        literal: { type: "boolean", description: "Match pattern verbatim, not as regex" },
        case_insensitive: { type: "boolean" },
        multiline: { type: "boolean" },
        dot_all: { type: "boolean" },
        unicode: { type: "boolean" },
        hidden: { type: "boolean", description: "Include hidden source files" },
        include_ignored: { type: "boolean", description: "Include files excluded by ignore rules" },
        follow: { type: "boolean", description: "Follow authorized symlinks" },
      },
      required: ["pattern"],
    },
  },
  {
    name: "todo",
    description:
      "Session task list (full-list replace). Mark in_progress exactly one at a time; mark completed only after verification.",
    parameters: {
      type: "object",
      properties: {
        todos: {
          type: "array",
          items: {
            type: "object",
            properties: {
              content: { type: "string" },
              status: { type: "string" },
              priority: { type: "string" },
            },
            required: ["content", "status", "priority"],
          },
        },
      },
      required: ["todos"],
    },
  },
  {
    name: "git",
    description:
      "Read-only git inspection in the turn cwd (log/show/status/diff/branch/ls-files/rev-parse). Defaults: log pages -n 20 --oneline.",
    parameters: {
      type: "object",
      properties: {
        verb: {
          type: "string",
          enum: ["log", "show", "status", "diff", "branch", "ls-files", "rev-parse"],
        },
        args: { type: "array", items: { type: "string" } },
      },
      required: ["verb"],
    },
  },
];

/**
 * TOOL_CARDS step 1 (2026-09-16): structured per-tool state
 * extras — additive fields on the tool.* emit `state` payloads
 * so the Python side's `detail` builder projects them WITHOUT
 * parsing the free-text output (the footer stays for the model;
 * the chat cards render from these keys — ruling F3's
 * "never parse the footer" bar). Additive only: provider-visible
 * text outputs unchanged; unknown keys ignored downstream (the
 * degrade contract holds on both harnesses).
 */
export function toolStateExtra(name, args = {}, settled) {
  const a = args || {};
  const r = settled || {};
  const extras = {};
  switch (name) {
    case "read": {
      if (r.ok && typeof r.output === "string") {
        const m = r.output.match(/\(Showing lines (\d+)-(\d+) of (\d+)\. Use offset=(\d+)/);
        if (m) {
          extras.window = {
            shownFrom: Number(m[1]),
            shownTo: Number(m[2]),
            total: Number(m[3]),
            nextOffset: Number(m[4]),
          };
        }
      }
      break;
    }
    case "write": {
      const content = typeof a.content === "string" ? a.content : "";
      // 2b: the pre-write capture rides `settled._old` (see writePath).
      // Overwrite = old present (mode flips, linesRemoved + the diff
      // payload name it); create = nothing else is carried.
      const old = r && typeof r._old === "string" ? r._old : null;
      if (old) {
        extras.mode = "overwrite";
        extras.linesRemoved = old.split("\n").length;
        extras.old_capture = old;
      } else {
        extras.mode = "create";
      }
      extras.linesAdded = content ? content.split("\n").length : 0;
      if (content) extras.preview = content.slice(0, 200);
      break;
    }
case "edit": {
      const pairs = Array.isArray(a.edits) ? a.edits : [a];
      let added = 0;
      let removed = 0;
      for (const e of pairs) {
        const oldText = e && typeof e.oldString === "string" ? e.oldString : "";
        const newText = e && typeof e.newString === "string" ? e.newString : "";
        added += newText.split("\n").length;
        removed += oldText.split("\n").length;
      }
      extras.linesAdded = added;
      extras.linesRemoved = removed;
      break;
    }
    case "bash": {
      extras.command = a.command || "";
      const err = settled && settled.error ? String(settled.error) : "";
      const m = /\bexit (-?\d+)/.exec(err);
      extras.exit = m ? Number(m[1]) : settled && settled.ok ? 0 : null;
      if (settled && typeof settled.output === "string" && settled.output) {
        extras.output_excerpt = settled.output.slice(-2000);
        extras.truncated = settled.output.length > 2000;
      }
      break;
    }
    case "grep": {
      const search = r._search || {};
      if (Number.isFinite(search.matchCount)) extras.matchCount = search.matchCount;
      if (Number.isFinite(search.occurrenceCount)) extras.occurrenceCount = search.occurrenceCount;
      if (Number.isFinite(search.searchedFiles)) extras.searchedFiles = search.searchedFiles;
      if (Number.isFinite(search.skippedFiles)) extras.skippedFiles = search.skippedFiles;
      if (search.truncated !== undefined) extras.truncated = Boolean(search.truncated);
      if (search.partial !== undefined) extras.partial = Boolean(search.partial);
      if (search.timedOut !== undefined) extras.timedOut = Boolean(search.timedOut);
      if (search.skippedReasons) extras.skippedReasons = search.skippedReasons;
      break;
    }
    case "glob": {
      const search = r._search || {};
      if (Number.isFinite(search.resultCount)) extras.count = search.resultCount;
      if (Number.isFinite(search.searchedFiles)) extras.searchedFiles = search.searchedFiles;
      if (Number.isFinite(search.skippedFiles)) extras.skippedFiles = search.skippedFiles;
      if (search.truncated !== undefined) extras.truncated = Boolean(search.truncated);
      if (search.partial !== undefined) extras.partial = Boolean(search.partial);
      if (search.timedOut !== undefined) extras.timedOut = Boolean(search.timedOut);
      if (search.skippedReasons) extras.skippedReasons = search.skippedReasons;
      break;
    }
    case "git":
    case "todo":
      break;
    default:
      break;
  }
  return extras;
}

/**
 * Execute one execution tool (permission already decided by the
 * caller — pass the gate verdict for ask flows).
 * @returns { { ok, output?|error?, partial? } }
 *
 * Output hygiene (token-bloat guard, 2026-09-14): every exec-tool
 * result is capped at MAX_OUTPUT_CHARS before it enters session
 * history — a limit-less `read` of a 600KB file once dumped 607K
 * chars into history and re-billed it on all ~20 remaining
 * iterations (~2M of a 5.4M-token turn from ONE read). `bash`
 * truncates at the source (tail-cut), so it is excluded here (a
 * second pass would stack truncation markers). `read` pages by
 * default (DEFAULT_READ_LIMIT, opencode parity) and teaches
 * `offset` continuation, so models page instead of redirecting
 * test output to files (review-hardening step 2, 2026-09-15).
 */
export async function executeTool(name, args, execCtx) {
  // Totality guard: NO tool failure may escape as a rejection. loop.js
  // treats a rejected tool as turn-fatal (whole turn dies + the
  // journal keeps an unanswered assistant call — the 2026-09-19
  // poison class). Every throw below becomes a typed `fail` the
  // model adjusts to; only abort control signals propagate (the
  // turn-stop race owns them, never the tool result).
  try {
    const { cwd, session, signal, saveSession, allowOutside } = execCtx || {};
    return await executeToolInner(name, args || {}, { cwd, session, signal, saveSession, allowOutside });
  } catch (e) {
    if (e && (e.code === "aborted" || e.name === "AbortError")) throw e;
    const msg = e && e.message ? String(e.message).split("\n")[0] : String(e);
    return fail(`${name}: ${msg}`);
  }
}

async function executeToolInner(name, a, { cwd, session, signal, saveSession, allowOutside }) {
  let result;
  switch (name) {
    case "read": {
      const abs = resolve(cwd, a.filePath || "");
      result = await readPath(cwd, a.filePath || "", a.offset, a.limit).then((r) => ({ ...r, _abs: abs }));
      break;
    }
    case "edit": {
      const abs = resolve(cwd, a.filePath || "");
      // write-equivalent: gated by the edit permission key (opencode parity).
      result = await editPath(cwd, a.filePath || "", a.oldString, a.newString, a.replaceAll, a.edits).then((r) => ({ ...r, _abs: abs }));
      break;
    }
    case "write": {
      const abs = resolve(cwd, a.filePath || "");
      result = await writePath(cwd, a.filePath || "", a.content).then((r) => ({ ...r, _abs: abs }));
      break;
    }
    case "bash":
      return runBash(cwd, a.command || "", a.timeout, signal);
    case "glob":
      result = await executeSearchTool("glob", a, { cwd, signal, allowOutside });
      break;
    case "grep":
      result = await executeSearchTool("grep", a, { cwd, signal, allowOutside });
      break;
    case "todo": {
      result = await todoWrite(session, a.todos);
      // Durability: todoWrite mutates the in-memory session only;
      // the next store.append would persist it, but a crash before
      // then reverts the list. Persist here (best-effort — a save
      // failure must not fail the tool).
      if (result && result.ok && typeof saveSession === "function") {
        try {
          await saveSession();
        } catch {}
      }
      break;
    }
    case "git":
      result = await runGit(cwd, a.verb, a.args, signal);
      break;
    default:
      return fail(`unknown execution tool: ${name}`);
  }
  return capResult(result, name);
}

/**
 * Cap one tool result at MAX_OUTPUT_CHARS (output and error text).
 * Small results pass through byte-identical; oversized ones keep a
 * head + an honest `... [truncated N chars]` marker naming the cut.
 */
export function capResult(result, name) {
  if (!result || typeof result !== "object") return result;
  const limit = name === "grep" || name === "glob" ? SEARCH_OUTPUT_CHARS : MAX_OUTPUT_CHARS;
  const out = result.output;
  if (typeof out === "string" && out.length > limit) {
    const capped = truncateOutput(out, limit);
    const search = result._search;
    return {
      ...result,
      output: capped.text,
      ...(search && typeof search === "object"
        ? { _search: { ...search, truncated: true } }
        : {}),
    };
  }
  const err = result.error;
  if (typeof err === "string" && err.length > limit) {
    return { ...result, error: truncateOutput(err, limit).text };
  }
  return result;
}

/** Match target for a tool call (opencode parity per tool). */
export function matchTarget(name, args) {
  const a = args || {};
  switch (name) {
    case "read":
    case "edit":
    case "write":
      return { target: String(a.filePath || ""), isPath: true, pathTarget: String(a.filePath || "") };
    case "glob":
      return { target: String(a.pattern || ""), isPath: true, pathTarget: a.path ? String(a.path) : null };
    case "grep":
      return { target: String(a.pattern || ""), isPath: false, pathTarget: a.path ? String(a.path) : null };
    case "bash":
      return { target: String(a.command || ""), isPath: false };
    case "git":
      return { target: String(a.verb || ""), isPath: false };
    case "todo":
      return { target: "*", isPath: false };
    default:
      return { target: "*", isPath: false };
  }
}

/** Permission key actually evaluated (write shares edit's key). */
export function permissionKey(name) {
  if (name === "write") return "edit";
  return name;
}
