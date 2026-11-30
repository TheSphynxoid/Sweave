// Agentic loop (step 2). The engine owns execution only: the
// orchestrator's composed prompt arrives as the user message, the
// loop drives provider tool-calls against the worktree cwd, and the
// finished text returns as the turn output.
//
// Execution model: single-threaded async (structured iterations);
// blocking bash runs as a non-blocking child process with a captured
// partial-output timeout; fs tools are microsecond promise ops. A
// wedged native call trips its per-tool timeout, never the loop (a
// stuck loop wedges EVERY session — the failure mode subprocesses
// never had). Provider streaming stays native: text deltas forward
// as token events while tool_call deltas accumulate per index.
//
// Doom-loop: 3rd consecutive identical call is rejected WITHOUT
// executing (typed error the model can adjust to — the native
// direction; opencode routes this through a permission ask).

import { newMessageId, sanitizeHistory, capHistory, historyBudgetFor, historyTruncationNote, REASONING_MAX_CHARS, effectiveHistory, compactionPlan, compactionFiles, fallbackSummary, COMPACTION_INSTRUCTION } from "./sessions.js";
import { providerFetch } from "./http-client.js";
import {
  resolve as resolvePath,
  sep,
  dirname,
  relative,
  join as joinPath,
  isAbsolute as isAbs,
} from "node:path";
import { existsSync, opendirSync } from "node:fs";
import { homedir, tmpdir } from "node:os";
import {
  providerHttpError,
  withProviderRetry,
  DEFAULT_MAX_RETRIES,
} from "./retry.js";
import {
  EXEC_TOOL_DEFS,
  PER_TOOL_BUDGET_MS,
  executeTool,
  gateToolCall,
  matchTarget,
  permissionKey,
  toolAccess,
  toolStateExtra,
} from "./tools.js";
import { SWEAVE_TOOL_NAMES, callEnginePermission, callSpendGate, callSweaveTool, sweaveToolsFor } from "./sweave.js";
import { ENGINE_USER_AGENT, SESSION_HEADER, shouldStripReasoningFeatures } from "./providers.js";
import { variantFields } from "./variants.js";
import {
  historyToResponsesInput,
  providerResponsesStream,
} from "./responses.js";
import {
  historyToMessagesInput,
  providerMessagesStream,
} from "./messages.js";

const DOOM_REPEATS = 3;
// NO DEFAULT STEP CEILING (A3b, HARNESS_HARDENING_PLAN ruling 4,
// user-locked 2026-11-23): a run has no total step ceiling unless the
// run body carries `max_steps` (int >= 1, additive run field — the
// per-project cost knob, `limits.max_steps`, resolved Python-side).
// A set ceiling still trips with code "max_steps" and a handoff
// record; the runtime turns that trip into a keep/stop ask, never a
// kill. Evidence: the 300 default killed (or, since the soft cap,
// stopped to ask) healthy specialists in the Step 3, B2 and A4
// dogfood runs (322 steps over one keep; a reviewer at 300). Health
// is governed by the guards below (doom, stuckness, failure volume,
// the repeated-command ask), never by totals. History of the removed
// values, kept for the record:
// Role-aware ceiling (2026-09-14): the flat 50 killed healthy
// implementation turns (two confirmed max_steps deaths on
// succeeding read/edit/probe loops). Specialists doing
// implementation get headroom (raised 150 -> 300 on 2026-09-15);
// the orchestrator rose 50 -> 150 on 2026-09-16 after the same
// death class hit it: a healthy planning turn (chat-295a73694c49,
// SPECIALIST_VIEW amendment doc work — 76 tool calls, 41 reads,
// only 5 failed) died at 50. The old "orchestrator turns never
// need more than ~20" assumption predates the 2026-09-15
// orchestrator `.md` + `todo` widening — planning sessions now
// do dozens of read/edit/grep iterations per turn. The ceiling
// is a pure COST backstop — health is governed by the failure
// guards below + the supervisor's pulses, never by totals.
// Explicitly NOT a loop guard (that conflation caused the
// f774d84b-class deaths; see the locked reasoning-loop
// detector in docs/PLUGGABLES_PLAN.md for the destination).
// (Removed: MAX_ITERATIONS = 150, MAX_ITERATIONS_SPECIALIST = 300.)
// Failure-volume trip (2026-09-15): cumulative tool iterations
// with zero successes beyond a generous bound. Catches the
// slow-bleed the streak misses (succeed sometimes, fail often —
// the varying-attempts shape a learned detector will own);
// healthy work barely fails, so it runs unbounded. Bound ≈ 1/3
// of the role's total ceiling (same headroom rule, both roles).
const MAX_FAILED_ITERATIONS = 50;
const MAX_FAILED_ITERATIONS_SPECIALIST = 50;
// Stuckness trip (2026-09-14): consecutive tool iterations with
// zero successes (every executed call errored/denied/rejected).
// Catches the A-B-A-B alternation the identical-call doom guard
// misses. Thinking-only iterations break the streak (reconsidering
// is not stuck); successful sweave-tool calls (defer/escalate)
// count as progress (handing work off is forward motion).
const NO_PROGRESS_LIMIT = 5;
// Burst rule (2026-09-15, incident b8544168fa59: 39 successes
// over 12 min died on 5 failures in 23s — too harsh). The streak
// trips only when the failures arrive as a burst (span at or
// under this window: a tight loop, genuinely stuck). Slower
// accumulations feed the volume counter only — the
// failure-volume trip + the supervisor bound them. Starting
// point, tunable.
const NO_PROGRESS_BURST_SECONDS = 120;
// Empty-step guard (2026-10-05, EspritMarket-20261002-114256-77b487).
// A provider step that returns no tool calls AND no text AND no
// reasoning is not a completion — it is a severed stream. `stepCalls
// .length === 0` alone cannot tell those apart, so the turn used to
// resolve as a SUCCESS with `error: null` and only the previous
// steps' narration as its output (4 live occurrences, the newest three
// all in that one session). Retrying is free here: an empty step
// appends nothing to history and runs no tool, so the replay is
// clean. Bounded because a deterministic blank (a gateway body the SSE
// parser drops) would otherwise loop forever; on exhaustion the turn
// fails LOUD with a handoffPayload, like every other trip path.
const EMPTY_STEP_RETRIES = 3;
// Per-attempt silence bound, in ms. This is NOT a turn-length cap and
// not a cost cap: it bounds how long the socket may deliver NOTHING
// mid-stream. The engine had no such bound, so a gateway that accepted
// the connection and went quiet held `reader.read()` for as long as
// the upstream cared to keep the socket — 420s, 400s and 153s observed
// — with no error for the retry layer to act on (it is a 200).
// 120s sits far above any productive gap between real steps (~10s) and
// far below the stalls it exists to break. Override per run with
// `provider_idle_timeout_ms` (0 disables).
const PROVIDER_IDLE_TIMEOUT_MS = 120000;

// Repeated-command detector (HARNESS_HARDENING_PLAN A4, first slice of
// the PLUGGABLES_PLAN reasoning-loop detector; nudge-only, NEVER a new
// kill path — ruling 4). DEFAULT_REPEAT_THRESHOLD = 5, an evidenced
// default (B2): byte-identical repeats are already the doom guard's
// job (DOOM_REPEATS = 3 above) and never fired in the Step 3 #1
// trace (5f08a13b8ba0 — 222 bash calls, max byte-identical run 1),
// while 77 consecutive `timeout 35 node --test test/defer-join...`
// probes (the doomed stretch) shared one command core under cosmetic
// variation. 5 sits above the doom guard and matched that stretch;
// a healthy stretch runs distinct probes. Override per run with
// `repeat_command_threshold` (int >= 2, additive run field — the
// max_subfolders precedent; no protocol bump).
// OUTCOME-INCLUSIVE (user ruling B, 2026-11-23): the key counts
// WHATEVER the tool reported, success included. That trace's doomed
// stretch is exactly the shape a failure-keyed detector cannot see:
// each probe was a `;`-chain ending `echo "exit=$?"`, so the chain
// exited 0 and the TOOL reported success while the wrapped test was
// the thing timing out — 77 same-core probes and nobody was told it
// was stuck. "ok" is a bucket, not an exemption. The core itself is
// the HEAD segment with the pattern value masked, so those 77 probes
// key the same (the committed cut pins 6 of them).
const DEFAULT_REPEAT_THRESHOLD = 5;

// Tools whose success changes a file and so resets the repeat streak
// (a rerun after a change is iteration, not a loop).
const FILE_CHANGING_TOOLS = new Set(["write", "edit"]);

/**
 * Same command = normalized (pure, exported for tests). Lowercase;
 * strip ALL leading "cd ... &&" / "cd ...;" prefixes (chained too);
 * keep only the HEAD segment (everything before the first `;` — the
 * echo/grep tail is the probe reading its own log, not the command;
 * this runs BEFORE the redirection strip, whose filename token would
 * otherwise swallow the `;`); strip redirections ("> /tmp/x.log
 * 2>&1", bare "2>&1", "2>file"); mask the --test-name-pattern VALUE
 * (re-cutting the grep to find the failing test is the loop's own
 * flailing, not a new command — the doomed stretch varied exactly
 * that); collapse whitespace runs; trim. Deliberately NOT normalized
 * away: the timeout wrapper (a different timeout is a different probe
 * — the dbg-noop probe at timeout 15 genuinely differs) and the flag
 * shape itself. A pipeline (`|`) is NOT a segment break: `a | b` is
 * one command.
 */
export function normalizeCommand(raw) {
  let s = String(raw == null ? "" : raw).trim();
  s = s.toLowerCase();
  // Chained leading "cd <dir> &&" / "cd <dir>;" — repeatedly, so
  // "cd a && cd b && cmd" strips both. [^;&|] keeps the match on one
  // segment; the value itself may be quoted or bare.
  for (;;) {
    const m = /^cd\s+[^;&|]+?\s*(?:&&|;)\s*/.exec(s);
    if (!m) break;
    s = s.slice(m[0].length);
  }
  // The `;`-chain tail (echo "exit=$?", the grep of the log, the head)
  // is how the probe READ its result — not what ran. Everything after
  // the first `;` is dropped BEFORE redirections are stripped (their
  // filename token would eat the `;`); `&&` and `|` never split.
  const semi = s.indexOf(";");
  if (semi !== -1) s = s.slice(0, semi);
  // Redirections: "2>&1", "2>file", ">>file", ">file", with or
  // without a leading space. File descriptors other than 0/1/2 are
  // out of scope (the models here never emit them).
  s = s.replace(/2>&1/g, " ");
  s = s.replace(/\d?>>?\s*\S+/g, " ");
  // The --test-name-pattern VALUE: re-cutting the grep to find the
  // failing test is the doomed stretch's own variation (77 probes,
  // one core). The flag stays; the value is masked.
  s = s.replace(/--test-name-pattern=(?:"[^"]*"|\S+)/g, "--test-name-pattern=*");
  // Whitespace runs + trim.
  return s.replace(/\s+/g, " ").trim();
}

/**
 * The outcome bucket of ONE bash call (pure, exported for tests), from
 * the tool result's own fields — never from output text. `settled` is
 * the { ok, error, output } shape runBash resolves.
 * - "ok"        settled.ok true (the tool reported success — a bucket
 *               like any other, NOT an exemption: the Step 3 #1 doomed
 *               stretch was tool-reported success, masked by the
 *               `; echo "exit=$?"` chain);
 * - "timed_out" the engine's own kill (`bash: timed out after Nms`);
 * - "exit N"    a named non-zero exit (`bash: exit N: ...`);
 * - "failed"    ok:false with an unparseable error — still a loop
 *               (a rejection loop is a loop).
 * Only a non-object settled (a missing result) returns null, so every
 * real call lands in a bucket and can count.
 */
export function bashOutcome(settled) {
  if (!settled || typeof settled !== "object") return null;
  if (settled.ok) return "ok";
  const err = String(settled.error == null ? "" : settled.error);
  const timeout = /bash: timed out after\s+(\d+)ms/.exec(err);
  if (timeout) return "timed_out";
  const code = /bash: exit (-?\d+):/.exec(err);
  if (code) return `exit ${Number(code[1])}`;
  return "failed";
}

/**
 * The repeat key for a settled bash call (pure, exported for tests):
 * the normalized command + the outcome bucket. Consecutive same keys
 * = the detector's streak; a different bucket (ok -> exit 1 -> ok) or
 * a different normalized core breaks it. Only a non-object settled or
 * a command that normalizes to nothing returns null (not a pair) —
 * every real call counts.
 */
export function repeatKey(settled, rawCommand) {
  const outcome = bashOutcome(settled);
  if (!outcome) return null;
  const cmd = normalizeCommand(rawCommand);
  if (!cmd) return null;
  return `${outcome}|${cmd}`;
}

// Internal aliases (call sites in runLoop's tool slot) — the exported
// names above are the test-facing surface.
const bashOutcomeFor = bashOutcome;
const repeatKeyFor = repeatKey;

function approxTokens(text) {
  if (!text) return 0;
  return Math.max(1, Math.floor(String(text).split(/\s+/).length * 4 / 3));
}

/**
 * Settles (rejects with an `aborted` error) the moment `signal`
 * fires; never settles otherwise. Races tool execution so a turn
 * stop can't wait out a long tool — the kill is prompt, and the
 * tool's own signal handling stops the underlying work.
 */
function abortThrow(signal) {
  return new Promise((_, reject) => {
    if (!signal) return; // no signal: never settles, race keeps the tool
    if (signal.aborted) {
      reject(Object.assign(new Error("aborted"), { code: "aborted" }));
      return;
    }
    signal.addEventListener(
      "abort",
      () => reject(Object.assign(new Error("aborted"), { code: "aborted" })),
      { once: true }
    );
  });
}

function withTimeout(promise, ms, onTimeout) {
  let timer = null;
  const timeout = new Promise((resolve) => {
    timer = setTimeout(() => resolve({ __timeout: true }), ms);
    if (timer && typeof timer.unref === "function") timer.unref();
  });
  return Promise.race([promise, timeout]).then((v) => {
    clearTimeout(timer);
    if (v && v.__timeout) return onTimeout();
    return v;
  });
}

/**
 * Concurrency within one step (CONCURRENT_TOOLS_PLAN Step 1, ruling 5).
 * Ordering is owned here, keyed by the worktree a call targets; tools only
 * declare what they touch (`toolAccess`). A call waits for an earlier call
 * of the same step only when they conflict:
 *   serial  vs anything                -> conflict (runs alone, in order)
 *   free    vs non-serial              -> no conflict
 *   reads/writes in different trees    -> no conflict
 *   same tree, at least one write      -> conflict
 */
function callsConflict(a, b) {
  if (a.access === "serial" || b.access === "serial") return true;
  if (a.access === "free" || b.access === "free") return false;
  if (a.tree !== b.tree) return false;
  return a.access === "writes" || b.access === "writes";
}

/** Nearest ancestor of *p* holding `.git` (dir or worktree file); else
 *  *fallback*. Case-folded on Windows so one tree has one key. */
function worktreeKey(p, fallback, cache) {
  const start = resolvePath(p);
  if (cache.has(start)) return cache.get(start);
  let dir = start;
  let found = null;
  for (;;) {
    if (existsSync(joinPath(dir, ".git"))) { found = dir; break; }
    const up = dirname(dir);
    if (up === dir) break;
    dir = up;
  }
  let key = found || resolvePath(fallback);
  if (process.platform === "win32") key = key.toLowerCase();
  cache.set(start, key);
  return key;
}

/**
 * `reasoningProvider` (the provider this request goes to): an entry's
 * recorded reasoning is replayed only when the entry came from the same
 * provider, so a session that switched model never sends a field the new
 * provider did not stream (opencode applies the same rule). Omitted =
 * no provider filter (unit tests).
 */
export function historyToProviderMessages(entries, budget = null, { reasoningProvider } = {}) {
  // Cap FIRST, sanitize SECOND (sessions.js ordering rule): capping
  // a sanitized history severs validated pairs into replay poison.
  const capped = capHistory(entries || [], budget);
  const clean = sanitizeHistory(capped.entries);
  const omitted = (entries || []).length - clean.length;
  const out = [];
  if (omitted > 0) {
    out.push({ role: "user", content: historyTruncationNote(omitted, capped.droppedChars, capped.droppedTurns) });
  }
  for (const m of clean) {
    const foreign =
      reasoningProvider &&
      m && m.reasoningField &&
      !(typeof m.model === "string" && m.model.startsWith(`${reasoningProvider}/`));
    const msg = chatMessageFor(foreign ? { ...m, reasoningField: undefined } : m);
    if (msg) out.push(msg);
    // failed assistant entries stay out of provider history (their
    // error text already surfaced as the turn error).
  }
  return out;
}

// Serialized-form cache for chat messages (load bench 2026-11-22:
// re-stringifying the whole history on every provider step was ~16% of
// engine CPU at 200 sessions). History entries are append-only, so an
// entry maps to the same message every step; the mapped message and its
// JSON are kept per entry object, and re-derived whenever a field the
// mapping reads is no longer the same value. A copied entry (capHistory
// / sanitizeHistory may copy) is simply a cache miss.
const SERIALIZED = Symbol("sweave.serializedMessage");
const chatMessageCache = new WeakMap(); // history entry -> { role, content, toolCalls, toolCallId, failed, msg }

function mapChatMessage(m) {
  if (m.role === "user") return { role: "user", content: m.content || "" };
  if (m.role === "assistant" && !m.failed) {
    // The model's own earlier thinking, in the field it arrived in
    // (dogfood run 3: without it a long turn showed glm a transcript
    // of itself acting without thinking, and it stopped thinking).
    const thought =
      typeof m.reasoning === "string" && m.reasoning && REPLAYABLE_REASONING_FIELDS.has(m.reasoningField)
        ? { [m.reasoningField]: m.reasoning }
        : {};
    if (m.toolCalls && m.toolCalls.length > 0) {
      return {
        role: "assistant",
        content: m.content || "",
        ...thought,
        tool_calls: m.toolCalls.map((tc) => ({
          id: tc.id,
          type: "function",
          function: { name: tc.name, arguments: JSON.stringify(tc.args || {}) },
        })),
      };
    }
    return { role: "assistant", content: m.content || "", ...thought };
  }
  if (m.role === "tool") return { role: "tool", tool_call_id: m.toolCallId, content: m.content || "" };
  return null;
}

function chatMessageFor(m) {
  if (!m || typeof m !== "object") return mapChatMessage(m || {});
  const hit = chatMessageCache.get(m);
  if (
    hit &&
    hit.role === m.role &&
    hit.content === m.content &&
    hit.toolCalls === m.toolCalls &&
    hit.toolCallId === m.toolCallId &&
    hit.failed === m.failed &&
    hit.reasoning === m.reasoning &&
    hit.reasoningField === m.reasoningField
  ) {
    return hit.msg;
  }
  const msg = mapChatMessage(m);
  if (msg) Object.defineProperty(msg, SERIALIZED, { value: JSON.stringify(msg) });
  chatMessageCache.set(m, {
    role: m.role,
    content: m.content,
    toolCalls: m.toolCalls,
    toolCallId: m.toolCallId,
    failed: m.failed,
    reasoning: m.reasoning,
    reasoningField: m.reasoningField,
    msg,
  });
  return msg;
}

/**
 * The chat/completions request body: `fields` (model, stream, tools,
 * ...) plus `messages`, serialized exactly as JSON.stringify of the
 * whole object would, but reusing each cached message's JSON instead of
 * re-stringifying the history. `messages` lands second, after `model`.
 */
export function chatRequestBody(fields, messages) {
  const { model, ...rest } = fields;
  const list = `[${messages.map((m) => (m && m[SERIALIZED]) || JSON.stringify(m)).join(",")}]`;
  const head = JSON.stringify({ model });
  const tail = JSON.stringify(rest);
  return `${head.slice(0, -1)},"messages":${list}${tail === "{}" ? "}" : `,${tail.slice(1)}`}`;
}

export function toolDefsFor(body) {
  const execNames = new Set(body.tools || []);
  const exec = EXEC_TOOL_DEFS.filter((d) => execNames.has(d.name));
  const sweave = sweaveToolsFor(
    body.role === "orchestrator" ? "orchestrator" : "specialist",
    { handoffId: body.handoff_id || null, reviewTarget: body.review_target || null },
  );
  return { exec, sweave, all: [...exec, ...sweave] };
}

export function needsLoop(body) {
  if ((body.tools || []).length > 0) return true;
  if (body.role === "orchestrator") return true; // sweave tools offered
  return false;
}

async function providerStream({ baseURL, key, provider, modelId, modelVariant, reasoningOptions, flavor, anthropicAuth, anthropicApi, sessionId, messages, defs, signal, onToken, onReasoning, onToolDelta, maxRetries, logPrefix, idleTimeoutMs }) {
  // `messages` is flavor-appropriate input (chat messages or Responses
  // input items — the caller maps history for the resolved flavor).
  // Both transports return { text, calls: [{id, name, args}], usage }.
  //
  // Transient provider/network failures retry inside the turn
  // (opencode retry.ts lesson): the SAME history replays, no session
  // rotation, no duplicate user message. Caveat: tokens streamed
  // before a mid-stream cut were already forwarded — a retry replays
  // the prefix live, but the returned (persisted) text is exactly the
  // final attempt's. Auth/bad-request/context errors never retry.
  //
  // Idle guard: each attempt also carries its OWN silence bound. A
  // stall is invisible from here by construction — the fetch returned
  // 200, so the transport is parked in `reader.read()` with nothing to
  // fail on, and it used to sit there until the gateway reaped the
  // socket (420s / 400s / 153s observed). The child controller exists
  // only to unblock that read; the outer `signal` (user stop, shutdown)
  // still aborts it, and an outer abort is reported as an abort, never
  // as a stall.
  const idleMs = Number.isFinite(idleTimeoutMs) ? idleTimeoutMs : PROVIDER_IDLE_TIMEOUT_MS;
  const runOnce = async () => {
    const ac = new AbortController();
    const onOuterAbort = () => ac.abort();
    if (signal) {
      if (signal.aborted) throw Object.assign(new Error("aborted"), { code: "aborted" });
      signal.addEventListener("abort", onOuterAbort, { once: true });
    }
    let idleTimer = null;
    let stalled = false;
    // Armed on every socket read, not on every recognised delta: a
    // body the SSE parser drops frame-by-frame must still count as
    // traffic, or a 200-streaming-garbage provider looks identical to
    // a dead one (the b4bd827b7207 shape).
    const armIdle = () => {
      if (!(idleMs > 0)) return;
      if (idleTimer) clearTimeout(idleTimer);
      idleTimer = setTimeout(() => {
        stalled = true;
        ac.abort();
      }, idleMs);
      if (typeof idleTimer.unref === "function") idleTimer.unref();
    };
    const shared = { baseURL, key, provider, modelId, modelVariant, reasoningOptions, sessionId, defs, onToken, onReasoning, onChunk: armIdle, signal: ac.signal };
    try {
      armIdle();
      if (flavor === "responses") {
        return await providerResponsesStream({ ...shared, input: messages });
      }
      if (flavor === "messages") {
        return await providerMessagesStream({ ...shared, anthropicAuth, anthropicApi, input: messages });
      }
      return await providerChatStream({ ...shared, messages });
    } catch (err) {
      if (stalled) {
        // Retryable-shaped on purpose: the abort above is OUR doing, so
        // reporting it raw would read as a terminal AbortError and skip
        // the backoff the stall actually deserves.
        throw new Error(`provider stream stalled: no bytes for ${Math.round(idleMs / 1000)}s`);
      }
      throw err;
    } finally {
      if (idleTimer) clearTimeout(idleTimer);
      if (signal) signal.removeEventListener("abort", onOuterAbort);
    }
  };
  return withProviderRetry(runOnce, {
    maxRetries: maxRetries ?? DEFAULT_MAX_RETRIES,
    signal,
    onRetry: ({ attempt, waitMs, error }) => {
      try {
        process.stderr.write(
          `${logPrefix || "sweave-engine"}: provider retry ${attempt} in ${waitMs}ms (${String((error && error.message) || error).slice(0, 160)})\n`
        );
      } catch {}
    },
  });
}

async function providerChatStream({ baseURL, key, provider, modelId, modelVariant, reasoningOptions, sessionId, messages, defs, signal, onToken, onReasoning, onToolDelta, onChunk }) {
  // The variant's request fields (src/variants.js owns their meaning),
  // with a strip-and-retry fallback below for gateways that reject them.
  const vf = variantFields({ provider, modelId, transport: "chat", variant: modelVariant, reasoningOptions });
  const doFetch = (withEffort) =>
    providerFetch(`${baseURL}/chat/completions`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${key || "no-key"}`,
        "User-Agent": ENGINE_USER_AGENT,
        [SESSION_HEADER]: sessionId || "unknown",
        ...(provider === "openrouter"
          ? { "HTTP-Referer": "https://github.com/sweave", "X-Title": "Sweave Engine" }
          : {}),
      },
      body: chatRequestBody(
        {
          model: modelId,
          stream: true,
          stream_options: { include_usage: true },
          ...(withEffort ? vf : {}),
          ...(defs.length > 0 ? { tools: defs.map((d) => ({ type: "function", function: d })) } : {}),
        },
        messages,
      ),
      signal,
    });
  let resp = await doFetch(true);
  // Compat-strip signal for the orchestrator's failure taxonomy
  // (provider-fault vs out-of-sync needs the stripped value).
  let compatStripped = null;
  if (!resp.ok && resp.status === 400 && Object.keys(vf).length > 0) {
    const probe = await resp.text().catch(() => "");
    if (shouldStripReasoningFeatures(
      { status: 400, message: probe, body: probe }, true
    )) {
      try {
        process.stderr.write(
          `sweave-engine:${sessionId || "unknown"}: variant fields rejected (400); ` +
            `retrying without them once\n`
        );
      } catch {}
      resp = await doFetch(false);
      compatStripped = { variant: modelVariant, fields: Object.keys(vf) };
    } else {
      throw providerHttpError(resp.status, resp.headers, probe.slice(0, 300));
    }
  }
  if (!resp.ok || !resp.body) {
    const text = await resp.text().catch(() => "");
    throw providerHttpError(resp.status, resp.headers, text.slice(0, 300), {
      flavor: "chat",
      path: "/chat/completions",
      modelId,
    });
  }
  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buf = "";
  let text = "";
  const toolDeltas = new Map(); // index -> { id, name, arguments }
  let usage = null;
  let reasoningField = null;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    if (onChunk) onChunk();
    buf += decoder.decode(value, { stream: true });
    let idx;
    while ((idx = buf.indexOf("\n")) !== -1) {
      const line = buf.slice(0, idx).trim();
      buf = buf.slice(idx + 1);
      if (!line.startsWith("data:")) continue;
      const payload = line.slice(5).trim();
      if (payload === "[DONE]") continue;
      let obj;
      try {
        obj = JSON.parse(payload);
      } catch {
        continue;
      }
      const delta = obj?.choices?.[0]?.delta || {};
      if (typeof delta.content === "string" && delta.content) {
        text += delta.content;
        onToken(delta.content);
      }
      // Thinking capture: reasoning deltas ride the same stream in a
      // provider-specific field (see extractReasoningDelta). Forwarded
      // as-is; never mixed into `text` (the turn output).
      const rtext = extractReasoningDelta(delta);
      if (rtext && onReasoning) onReasoning(rtext);
      if (rtext && !reasoningField) reasoningField = reasoningFieldOf(delta);
      for (const tc of Array.isArray(delta.tool_calls) ? delta.tool_calls : []) {
        const slot = toolDeltas.get(tc.index ?? 0) || { id: "", name: "", arguments: "" };
        if (tc.id) slot.id = tc.id;
        if (tc.type) slot.type = tc.type;
        if (tc.function?.name) slot.name += tc.function.name;
        if (tc.function?.arguments) slot.arguments += tc.function.arguments;
        toolDeltas.set(tc.index ?? 0, slot);
      }
      if (obj?.usage) usage = obj.usage;
    }
  }
  const calls = [...toolDeltas.values()]
    .filter((c) => c.name)
    .map((c, i) => {
      let args = {};
      try {
        args = c.arguments ? JSON.parse(c.arguments) : {};
      } catch {
        args = { _raw: c.arguments };
      }
      return { id: c.id || `call_${Date.now().toString(36)}_${i}`, name: c.name, args };
    });
  if (onToolDelta) onToolDelta(calls);
  return { text, calls, usage, reasoningField, reasoningCompatStripped: compatStripped };
}

let callCounter = 0;
function newCallId() {
  callCounter += 1;
  return `call_${Date.now().toString(36)}_${callCounter}`;
}

function approvalMatches(approvals, permission, target) {
  return (approvals || []).some((a) => {
    if (!a || a.permission !== permission) return false;
    // Legacy exact grants (pre-folder semantics) + the "*" escape.
    if (a.pattern === "*") return true;
    if (typeof a.pattern === "string" && a.pattern && a.pattern === target) {
      return true;
    }
    // Folder grants (2026-09-15 ruling): an always-allow covers the
    // asked path's containing folder and everything under it.
    if (typeof a.folder === "string" && a.folder && folderCovers(a.folder, target)) {
      return true;
    }
    return false;
  });
}

// True when `target` is `folder` itself or descends from it.
// Separator-normalized, case-insensitive on Windows (opencode parity:
// the engine evaluates what the map means, never policy itself).
function folderCovers(folder, target) {
  const norm = (p) => {
    const s = String(p || "").replace(/\//g, sep).replace(new RegExp(`\\${sep}+$`), "");
    return process.platform === "win32" ? s.toLowerCase() : s;
  };
  const f = norm(folder);
  const t = norm(target);
  if (!f || !t) return false;
  return t === f || t.startsWith(f + sep);
}

// Secret stores an "always allow" folder grant must never swallow
// (D2 ruling 2026-11-23). `~/.sweave` holds the credentials file
// (SECURITY_PLAN E3), the rest are the standard credential paths.
// Kept here, next to the grant store, so the list can never drift
// from the only code that refuses folder grants. Plain names, joined
// under the home dir by the guard. The guard is an INVARIANT (B2
// amendment round 2, 2026-11-23): always on, no on/off knob anywhere.
const SECRET_STORE_MARKERS = [".sweave", ".ssh", ".aws", ".gnupg", ".config/gcloud", ".kube"];

// The breadth limit (the per-project "significance" knob, B2
// amendment round 2): a folder with more direct subfolders than this
// stays exact-path. Engine-side default mirrors
// `PermissionsConfig.max_subfolders_for_folder_grant` (64); the
// per-project value rides the run body (`max_subfolders`) and
// replaces it. Evidence for 64 (measured 2026-11-23, direct
// children): os.tmpdir() 6027, C:\Users\user 96 (the ruling's
// example — refused), AppData\Local 180, a fresh mkdtemp 0, a repo
// root ~10-30. Between the user folder and the project scale.
const DEFAULT_MAX_SUBFOLDERS = 64;

// The bounded subfolder counter: stop at limit+1 entries — a decision
// never needs to know more than "over the limit or not", so a folder
// with 100k children costs O(limit) not O(children). No caching: a
// fresh count per ask (cheap; staleness here is a security value —
// a folder that just grew past the limit must re-guard immediately).
function countSubfoldersBounded(dir, limit) {
  // opendirSync streams entries; readdirSync would read the whole
  // folder (6k+ entries in %TEMP%) before the early exit could help.
  let handle = null;
  try {
    handle = opendirSync(dir);
    let n = 0;
    let e;
    while ((e = handle.readSync()) !== null) {
      if (!e.isDirectory()) continue;
      n += 1;
      if (n > limit) return n; // early exit at limit+1
    }
    return n;
  } catch {
    return null; // unreadable folder -> fail closed (callers decide)
  } finally {
    try {
      handle?.closeSync();
    } catch {
      // already closed
    }
  }
}

/**
 * Guard for the B2 folder-scope rule (HARNESS_HARDENING_PLAN ruling 6
 * + the user ruling round 2, 2026-11-23: "always allow" scopes to the
 * folder everywhere, with a guard; what is configurable is the LIMIT
 * at which a folder is considered significant, not the guard).
 *
 * Given the containing folder an always-grant would cover, decide
 * whether folder scope is safe here. Returns
 * `{ folderGrant: string|null, reason: string|null }`:
 * - `folderGrant` = folder (folder-scoped grant) when safe;
 * - `folderGrant` = null with a reason string when the folder is
 *   (a) a drive/filesystem root, (b) the user's home folder itself,
 *   (c) a folder that IS a protected store, CONTAINS one, or IS
 *   INSIDE one (all three directions — "always allow" on
 *   ~/.ssh/keys/id must not grant ~/.ssh/keys), or (d) a folder with
 *   MORE than `maxSubfolders` direct subfolders (the breadth rule —
 *   the per-project significance knob; the count is bounded to
 *   limit+1 entries so the cost is O(limit) on any folder size).
 *
 * INVARIANT: the guard itself can never be turned off (no config
 * knob, no wire field). `maxSubfolders` (0 = never folder-grant) and
 * the marker list are the only tunables, and they only ever NARROW
 * what a folder grant may cover.
 *
 * Pure, fail-closed, injectable for tests (`home` defaults to
 * os.homedir(); `countSubfolders` replaces the bounded readdir so
 * unit cases need no real trees; `maxSubfolders` defaults to
 * DEFAULT_MAX_SUBFOLDERS, null/undefined = that default, 0 = never
 * folder-grant). The temp root is NOT a guard rule by itself: a
 * folder grant on %TEMP% is the exact Step 3 acceptance case, and a
 * pathological temp==home still trips rule (b).
 */
export function grantFolderGuard(
  folder,
  { home, maxSubfolders, countSubfolders = countSubfoldersBounded } = {},
) {
  // The raw string is checked BEFORE resolution: a bare drive letter
  // ("C:") resolves to the drive's CURRENT DIRECTORY on win32 (a
  // real folder, so the drive-root rule would miss it). A bare "/" is
  // the posix root either way.
  const raw = typeof folder === "string" ? folder.trim() : "";
  if (!raw) return { folderGrant: null, reason: "no folder to cover" };
  if (/^[A-Za-z]:\\?$/.test(raw) || raw === "/") {
    return { folderGrant: null, reason: "is a drive root" };
  }
  const safe = (p) => {
    try {
      return resolvePath(String(p || ""));
    } catch {
      return null;
    }
  };
  const f = safe(raw);
  if (!f) return { folderGrant: null, reason: "could not resolve the folder" };
  const homeDir = home != null ? safe(home) : homedir();
  // The guard rules are the home-relative ones below; a pathological
  // temp==home trips rule (b), and %TEMP% itself is NEVER guarded
  // (the Step 3 acceptance folder).
  // (a) Drive/filesystem root: dirname(folder) === folder.
  if (dirname(f) === f) {
    return { folderGrant: null, reason: "is a drive root" };
  }
  // (b) The home folder itself (also covers a pathological temp==home).
  if (homeDir && f === homeDir) {
    return { folderGrant: null, reason: "is the home folder" };
  }
  // (c) IS a store, CONTAINS one, or IS INSIDE one: the store path
  // and the folder stand in any containment relation. Before the B2
  // amendment only folder-contains-store and folder==store were
  // checked; the inside direction (a folder under ~/.ssh) is the
  // round-2 closure — "always allow" on ~/.ssh/keys/id must not
  // grant ~/.ssh/keys.
  for (const marker of SECRET_STORE_MARKERS) {
    const store =
      homeDir && homeDir !== "/"
        ? safe(joinPath(homeDir, marker))
        : null;
    if (!store) continue;
    const down = relative(f, store); // store under folder? (contains)
    const up = relative(store, f); // folder under store? (inside)
    // rel === "" (same path), or a relative result that neither
    // climbs ("..") nor switches drive (still parses absolute) means
    // contained in the checked direction.
    const contained = (rel) => rel === "" || !(rel.startsWith("..") || isAbs(rel));
    if (contained(down)) {
      return {
        folderGrant: null,
        reason: `contains a secret store (~/${marker})`,
      };
    }
    if (contained(up)) {
      return {
        folderGrant: null,
        reason: `is inside a secret store (~/${marker})`,
      };
    }
  }
  // (d) The breadth rule (round 2): a folder with more direct
  // subfolders than the limit is "significant" — a grant would cover
  // too much of the machine. maxSubfolders 0 = never folder-grant
  // (the explicit stricter posture; even an empty folder refuses).
  // Fail closed on an unreadable folder (null count -> exact-path).
  const limit =
    maxSubfolders == null ? DEFAULT_MAX_SUBFOLDERS : Number(maxSubfolders);
  if (Number.isFinite(limit) && limit >= 0) {
    if (limit === 0) {
      return {
        folderGrant: null,
        reason: "folder grants are off for this project (limit 0)",
      };
    }
    const seen = countSubfolders(f, limit);
    if (seen === null) {
      return {
        folderGrant: null,
        reason: "could not count the folder's subfolders",
      };
    }
    if (seen > limit) {
      return {
        folderGrant: null,
        reason: `has ${seen} subfolders (over the ${limit} folder-grant limit)`,
      };
    }
  }
  return { folderGrant: f, reason: null };
}

// Always-grants live HERE, never on the session object: per-run +
// per-specialist by construction (memory only — a restart wipes the
// map, and each engine session id has its own list). The session
// journal (sessions.json) must never see them; SessionStore scrubs
// legacy `approvals` arrays on load for the same guarantee.
const sessionApprovals = new Map();

function approvalsFor(sessionId, scopeKey = sessionId) {
  let list = sessionApprovals.get(scopeKey);
  if (!list) {
    list = [];
    sessionApprovals.set(scopeKey, list);
  }
  return list;
}

// Turn-scoped once-grants: "allow once" covers the same folder for the
// rest of the turn — a single-call once re-asks every sibling file.
// Cleared at each runLoop entry (one /run = one turn; the busy-guard
// guarantees no overlapping turns per session). Same memory-only,
// per-specialist discipline as the session map above.
const turnApprovals = new Map();

function turnApprovalsFor(sessionId, scopeKey = sessionId) {
  let list = turnApprovals.get(scopeKey);
  if (!list) {
    list = [];
    turnApprovals.set(scopeKey, list);
  }
  return list;
}

/**
 * Reasoning-delta extractor (vercel/ai-pattern baseline, pinned
 * v7.0.99 — re-implemented, no dependency). Providers disagree on
 * the chat-completions field: DeepSeek-native sends
 * `reasoning_content`, OpenRouter sends `reasoning` plus a
 * structured `reasoning_details` array carrying the same text.
 * Structured details win when present (they distinguish text vs
 * summary and let us skip opaque `encrypted` entries); otherwise
 * first non-empty string wins so thinking is never doubled.
 */
export function extractReasoningDelta(delta) {
  if (!delta || typeof delta !== "object") return "";
  const details = delta.reasoning_details;
  if (Array.isArray(details)) {
    let out = "";
    for (const d of details) {
      if (!d || typeof d !== "object") continue;
      if (typeof d.text === "string") out += d.text;
      else if (typeof d.summary === "string") out += d.summary;
    }
    if (out) return out;
  }
  if (typeof delta.reasoning === "string" && delta.reasoning) return delta.reasoning;
  if (typeof delta.reasoning_content === "string" && delta.reasoning_content) {
    return delta.reasoning_content;
  }
  return "";
}

/**
 * Which wire field carried this delta's reasoning, by the same
 * precedence as `extractReasoningDelta`, or null. The step records it so
 * the reasoning is replayed in the field it arrived in (see
 * `mapChatMessage`): a provider that never streams reasoning never gets
 * an unknown field back.
 */
export function reasoningFieldOf(delta) {
  if (!delta || typeof delta !== "object") return null;
  if (Array.isArray(delta.reasoning_details) && delta.reasoning_details.some((d) => d && (typeof d.text === "string" || typeof d.summary === "string"))) {
    return "reasoning_details";
  }
  if (typeof delta.reasoning === "string" && delta.reasoning) return "reasoning";
  if (typeof delta.reasoning_content === "string" && delta.reasoning_content) return "reasoning_content";
  return null;
}

/** Fields a recorded reasoning text is replayed in (scalar only; the
 *  structured `reasoning_details` dialect must be replayed unmodified,
 *  and only its text is kept, so it is not replayed). */
const REPLAYABLE_REASONING_FIELDS = new Set(["reasoning_content", "reasoning"]);

async function resolveAsk(execCtx, gate, toolName, callId, input) {
  const { session, emit, sweaveCtx, isAborted } = execCtx;
  if (
    approvalMatches(approvalsFor(session.id, sweaveCtx.approvalScope), gate.permission, gate.patterns[0]) ||
    approvalMatches(turnApprovalsFor(session.id, sweaveCtx.approvalScope), gate.permission, gate.patterns[0])
  ) {
    return "once";
  }
  const requestId = `eng_${Date.now().toString(36)}_${Math.floor(Math.random() * 1e6)}`;
  emit({ event: "permission.asked", request_id: requestId, permission: gate.permission, patterns: gate.patterns, tool: toolName, call_id: callId, input });
  const delegationId = sweaveCtx.delegationId;
  if (!delegationId) return "reject"; // no delegation, no human: fail closed
  // Folder grant (B2, ruling 6 2026-11-23): "always" on a path-keyed
  // external_directory ask covers the asked path's containing folder
  // and everything under it — EVERYWHERE (in-project or not; the old
  // project-subtree bound is what made "always" behave as "once" for
  // %TEMP% sibling files in the Step 3 dogfood run), except guarded
  // folders (grantFolderGuard: drive roots, the home folder, secret
  // stores) which stay exact-path, and non-path permissions which
  // never had a folder grant. `body.folder_scope === false` (the
  // per-project overlay knob, computed Python-side) narrows scope
  // back to exact-path; the guard runs regardless. The folder AND
  // the guard reason ride `scope_folder` / `scope_guard` in the
  // permission metadata so the ask card states the always-scope
  // honestly (null scope_folder = exact-path, with scope_guard = why).
  let folderGrant = null;
  let scopeGuard = null;
  if (gate.permission === "external_directory" && gate.patterns[0] && sweaveCtx.folderScope !== false) {
    const folder = dirname(String(gate.patterns[0]));
    // Fail closed: any path-computation error keeps the exact-path
    // grant (folderGrant null), never throws.
    try {
      const guarded = grantFolderGuard(folder, {
        maxSubfolders: sweaveCtx.maxSubfolders,
      });
      folderGrant = guarded.folderGrant;
      scopeGuard = guarded.reason;
    } catch {
      folderGrant = null;
      scopeGuard = "could not evaluate the folder";
    }
  }
  const question =
    `Engine asks ${gate.permission} for ${gate.patterns.join(", ")}` +
    (toolName === "bash" ? ` (command: ${JSON.stringify(input.command || "").slice(0, 300)})` : "") +
    // The card ALWAYS names what an always-grant would cover: the
    // folder + everything under it when folder-scoped, the exact
    // path + the reason when guarded.
    (folderGrant
      ? `. 'Always allow' covers ${folderGrant} and everything under it; 'allow once' covers it for this turn`
      : scopeGuard
        ? `. 'Always allow' would cover only ${gate.patterns[0]} — ${scopeGuard}; 'allow once' covers it for this turn`
        : `. 'Allow once' covers this for the rest of the turn`) +
    ". Answer 'allow once' / 'always allow' / 'deny' (or skip = deny).";
  // Fail closed, never turn-fatal: a permission-create failure
  // (server restart/deploy, expired token, validation 400) used to
  // reject runLoop outright — whole turn dead AND an unanswered
  // assistant call left in the journal (the 2026-09-19 poison
  // class). Only abort control signals propagate.
  let response;
  try {
    response = await callEnginePermission(
      { delegationId, question, options: ["allow once", "always allow", "deny"], metadata: { requestId, permission: gate.permission, patterns: gate.patterns, tool: toolName, scope_folder: folderGrant, scope_guard: scopeGuard, scope_once: "this turn" } },
      isAborted,
      sweaveCtx.signal
    );
  } catch (e) {
    if (e && (e.code === "aborted" || e.name === "AbortError")) throw e;
    return "reject";
  }
  // NOTE: compare the MAPPED answer, not the raw string — the human
  // picks the multi-word "always allow" option, which never `===`
  // "always" (the pre-folder bug that made always-allow store
  // nothing at all, for any permission).
  if (mapPermissionResponse(response) === "always") {
    // Per-run + per-specialist (2026-09-15 ruling): grants live in
    // the memory-only map keyed by engine session id — never on the
    // session object (the journal must not persist them; a restart
    // wipes them and one specialist's grant never leaks to another).
    const list = approvalsFor(session.id, sweaveCtx.approvalScope);
    if (folderGrant) {
      if (!list.some((a) => a.permission === gate.permission && a.folder === folderGrant)) {
        list.push({ permission: gate.permission, folder: folderGrant });
      }
    } else if (!list.some((a) => a.permission === gate.permission && a.pattern === gate.patterns[0])) {
      list.push({ permission: gate.permission, pattern: gate.patterns[0] });
    }
  } else if (mapPermissionResponse(response) === "once") {
    // Turn-scoped once-grant (same folder rule as always): answering
    // "allow once" silences sibling files under the folder for the
    // rest of THIS turn only — the next turn asks again (that is what
    // keeps "once" distinct from "always"). Guarded folders stay
    // exact-path (fail closed), like always.
    const list = turnApprovalsFor(session.id, sweaveCtx.approvalScope);
    if (folderGrant) {
      if (!list.some((a) => a.permission === gate.permission && a.folder === folderGrant)) {
        list.push({ permission: gate.permission, folder: folderGrant });
      }
    } else if (!list.some((a) => a.permission === gate.permission && a.pattern === gate.patterns[0])) {
      list.push({ permission: gate.permission, pattern: gate.patterns[0] });
    }
  }
  return response;
}

function mapPermissionResponse(response) {
  const low = String(response || "").trim().toLowerCase();
  if (low.includes("always")) return "always";
  if (low.includes("deny") || low.includes("reject") || low === "no" || low === "skip") return "reject";
  return "once";
}

/**
 * The repeated-command ask (A4, ruling 4): AN ASK, NOT A KILL. One
 * bounded per-turn question through the same engine-permission
 * round-trip a permission gate uses (callEnginePermission: POST
 * create + poll — never a held-open socket), options "Keep waiting" /
 * "Stop it"; "always allow" must NOT appear (a loop is not a path
 * grant — the answer is consumed here, never stored as an approval).
 * Maps to the doom-guard reject shape: "Stop it" (or any non-keep /
 * refused / lost ask — fail closed) ends the turn through the
 * existing reject path; "Keep waiting" lets the loop continue.
 */
async function askRepeatCommand(execCtx, { agent, command, count, outcome, threshold }) {
  const { emit, sweaveCtx } = execCtx;
  const delegationId = sweaveCtx.delegationId;
  if (!delegationId) return "reject"; // no delegation, no human: fail closed
  const shown = String(command || "").slice(0, 200);
  // The human must see the loop AS THE TOOL REPORTED it — "ok" says
  // the runs came back reported success (ruling B's whole point: the
  // Step 3 #1 stretch looked green and nobody was told it was stuck).
  const outcomeText =
    outcome === "timed_out"
      ? "timed out"
      : outcome === "ok"
        ? "reported success"
        : outcome;
  const question =
    `Repeated command: agent '${agent}' has run the same command ${count} times ` +
    `with the same outcome — every run ${outcomeText} — over the repeat ` +
    `threshold of ${threshold}. ` +
    `Command: ${shown}. Keep waiting or stop it?`;
  emit({
    event: "loop_repeat_asked",
    command: shown,
    count,
    outcome,
    threshold,
  });
  let response;
  try {
    response = await callEnginePermission(
      {
        delegationId,
        question,
        // No "always allow": a loop verdict is per-occurrence, never a
        // standing grant.
        options: ["Keep waiting", "Stop it"],
        metadata: { kind: "loop_repeat", agent, command: shown, count, outcome, threshold },
      },
      execCtx.isAborted,
      sweaveCtx.signal,
    );
  } catch (e) {
    if (e && (e.code === "aborted" || e.name === "AbortError")) throw e;
    return "reject";
  }
  const low = String(response || "").trim().toLowerCase();
  const answer = low.includes("stop") ? "stop" : low.includes("keep") ? "keep" : "stop";
  emit({ event: "loop_repeat_answered", answer });
  return answer;
}


/**
 * Run one compaction (the summary call) and record it on the session.
 * Extracted from the inline A2b block (slash-commands plan Task 1) so
 * BOTH triggers call it: the automatic threshold inside the loop
 * (trigger "auto") and a /run `compact` field (trigger "manual").
 *
 * Emits the visible `compaction` events around the call: `started`
 * (id, trigger, focus?), then the summary call's own `reasoning` /
 * `text` deltas as `compaction` events of the same phases, then `done`
 * (summary = the stored summary; fallback names a failed/empty call).
 * The `step.boundary` reason `compaction` still carries the token/cost
 * record — this function only adds the visible layer.
 *
 * Abort during the summary call throws before `store.addCompaction`
 * (no record for an aborted compaction — the session stays usable).
 */
async function runCompaction({ session, store, effective, plan, trigger, focus, emit, resolved, model, defs, body, signal, isAborted, mapHistory }) {
  // The compaction id is minted up front: `started` carries it (the UI
  // block opens on this id) and the record closes `done` with the same.
  const compId = newMessageId("cmp");
  const covered = effective.slice(1, plan.coveredIdx + 1);
  const prior = (session.compactions || []).find(
    (c) => effective[1] && c.id === effective[1].id,
  );
  // started names the compaction before any text moves (the UI block
  // opens on this).
  emit({
    event: "compaction",
    phase: "started",
    id: compId,
    trigger,
    ...(focus ? { focus } : {}),
  });
  let summary = "";
  let cUsage = null;
  let fallbackReason = null;
  try {
    const res = await providerStream({
      baseURL: resolved.baseURL,
      key: resolved.key,
      provider: model.provider,
      modelId: model.model_id,
      modelVariant: model.variant,
      reasoningOptions: model.reasoning_options,
      flavor: resolved.flavor,
      anthropicAuth: resolved.anthropicAuth,
      anthropicApi: resolved.anthropicApi,
      sessionId: session.id,
      // The SAME history (and tool defs) as the step it replaces,
      // plus one instruction: the provider can serve the whole
      // prefix from cache. The focus (a manual compaction's steering
      // text) is appended to the instruction — its only destination.
      messages: mapHistory([
        ...effective,
        {
          id: newMessageId("msg"),
          role: "user",
          content: COMPACTION_INSTRUCTION + (focus ? `\n\nFocus from the user: ${focus}` : ""),
        },
      ]),
      defs,
      signal,
      onToken: (t) => emit({ event: "compaction", phase: "text", id: compId, text: t }),
      onReasoning: (t) => emit({ event: "compaction", phase: "reasoning", id: compId, text: t }),
      maxRetries: body.max_retries,
      logPrefix: `sweave-engine:${session.id}:compaction`,
      idleTimeoutMs: body.provider_idle_timeout_ms,
    });
    summary = String(res.text || "").trim();
    cUsage = res.usage;
    if (!summary) fallbackReason = "the model returned no text";
  } catch (e) {
    // An abort (the loop's typed error, or the transport's AbortError
    // when the socket died mid-read) is NEVER a fallback: it throws
    // before addCompaction — no record for an aborted compaction.
    if (isAborted() || (e && (e.code === "aborted" || e.name === "AbortError"))) throw e;
    fallbackReason = `the summary call failed (${String((e && e.message) || e).slice(0, 200)})`;
  }
  if (fallbackReason) summary = fallbackSummary(covered, fallbackReason);
  const comp = {
    id: compId,
    throughId: plan.throughId,
    pinIds: plan.pinIds,
    summary,
    files: compactionFiles(covered, prior ? prior.files : null),
    coveredMessages:
      covered.filter((m) => m && !m.compaction).length + (prior ? prior.coveredMessages || 0 : 0),
    fallback: Boolean(fallbackReason),
    at: Date.now(),
  };
  store.addCompaction(session, comp);
  const cIn = cUsage?.prompt_tokens || 0;
  const cOut = cUsage?.completion_tokens || 0;
  const cReason = cUsage?.completion_tokens_details?.reasoning_tokens || 0;
  const cCache = cUsage?.prompt_tokens_details?.cached_tokens || 0;
  const cCacheWrite = cUsage?.prompt_tokens_details?.cache_write_tokens || 0;
  const stats = {
    coveredMessages: comp.coveredMessages,
    filesRead: comp.files.read.length,
    filesChanged: comp.files.changed.length,
    fallback: comp.fallback,
  };
  emit({
    event: "step.boundary",
    reason: "compaction",
    cost: 0,
    tokens: { input: cIn, output: cOut, reasoning: cReason, cache: { read: cCache, write: cCacheWrite } },
    compaction: stats,
  });
  // done names the finished compaction (the UI block folds on this);
  // the id pairs it with `started`.
  emit({ event: "compaction", phase: "done", id: comp.id, ...stats, summary: comp.summary });
  // The summary call's tokens: the caller adds them to the turn's totals.
  return { comp, usage: { in: cIn, out: cOut, reason: cReason, cacheRead: cCache, cacheWrite: cCacheWrite } };
}

/**
 * Run the agentic loop for one turn. Emits token, tool lifecycle,
 * step.boundary, permission.asked, done and tokens_used events via
 * emit(); appends the finished exchange to the session store.
 */
export async function runLoop(loopCtx) {
  const { session, saveSession, store, emit, body, resolved, cwd, signal, isAborted, liveMessageId = null } = loopCtx;
  // Tool seams (tests only; production never passes them): the step
  // scheduler is what is under test, so the tools are faked, not the loop.
  const execToolFn = typeof loopCtx.executeTool === "function" ? loopCtx.executeTool : executeTool;
  const sweaveToolFn = typeof loopCtx.callSweaveTool === "function" ? loopCtx.callSweaveTool : callSweaveTool;
  const askFn = typeof loopCtx.resolveAsk === "function" ? loopCtx.resolveAsk : resolveAsk;
  const treeCache = new Map();
  // Clock seam for the time-window rules (burst rule below). Tests
  // inject a fake clock instead of waiting out a real 120s window;
  // production never passes one.
  const now = typeof loopCtx.now === "function" ? loopCtx.now : Date.now;
  // Turn boundary: one /run = one turn. Once-grants die here ("allow
  // once" covers the folder for the turn that blessed it, never the
  // next); always-grants in the session map survive across turns.
  const approvalScope = [
    session.id,
    body.role || "",
    body.mode || "",
    cwd,
    body.project_dir || "",
    body.write_scope || "",
  ].join("|");
  turnApprovals.delete(approvalScope);
  const model = body.model;
  const { exec, sweave, all } = toolDefsFor(body);
  const execNames = new Set(exec.map((d) => d.name));
  const offeredSweave = new Set(sweave.map((d) => d.name));
  // Model-sized history budget (Step R): null = engine constants.
  const historyBudget = historyBudgetFor(body.context_limit, body.history_fraction);
  // Joined-defer deadline (Concurrent tools Step 3): the turn's OWN
  // timeout, computed once at entry (no second constant — the
  // sidecar's turn timer at serve.js stays the hard backstop on the
  // same number). null = unbounded (abort signals still live).
  const turnDeadlineMs =
    typeof body.turn_timeout === "number" && body.turn_timeout > 0
      ? Date.now() + body.turn_timeout * 1000
      : null;
  const sweaveCtx = {
    delegationId: body.delegation_id || null,
    // Project root for bounding always-grants (additive wire field;
    // absent keeps the old exact-path behavior — fail closed).
    projectDir: body.project_dir || null,
    // B2 (ruling 6): the per-project folder-scope knob arrives as an
    // additive run field (Python computes it from the overlay).
    // absent/true = folder scope everywhere; false = exact-path only.
    // The guard CHECK has no knob (round-2 ruling: the guard is an
    // invariant); what arrives is the BREADTH LIMIT below.
    folderScope: body.folder_scope === false ? false : true,
    // The breadth limit — the "limit at which a folder is considered
    // significant" (round-2 ruling): a folder with more direct
    // subfolders than this stays exact-path. absent = the engine
    // default (64); 0 = never folder-grant. serve.js validateRun
    // already refused non-integer/negative shapes.
    maxSubfolders: body.max_subfolders,
    approvalScope,
    isAborted,
    signal,
    turnDeadlineMs,
  };
  const execCtxBase = { session, saveSession, emit, sweaveCtx, isAborted, cwd, signal };

  // Pre-call spend gate (protocol v5, spend limits): before EVERY
  // provider call the engine asks Sweave go / wait / halt. On only when
  // Python says so (`spend_gate: true`, always sent by a v5 orchestrator)
  // and the turn has a delegation id. Fails closed: a gate Sweave cannot
  // answer means no provider call (spend_gate_unreachable). The verdict
  // is Sweave's (sweave/spend/gate.py); the engine only obeys.
  const spendGateOn = body.spend_gate === true && !!sweaveCtx.delegationId;
  const spendPollMs = typeof loopCtx.spendPollMs === "number" ? loopCtx.spendPollMs : 2000;
  const spendRetryMs = typeof loopCtx.spendRetryMs === "number" ? loopCtx.spendRetryMs : 1000;
  let spendAtStart = true;
  const spendGate = async () => {
    if (!spendGateOn) return;
    let waiting = false;
    for (;;) {
      if (isAborted()) throw Object.assign(new Error("aborted"), { code: "aborted" });
      const atStart = spendAtStart;
      let v;
      try {
        v = await callSpendGate(
          { delegationId: sweaveCtx.delegationId, atStart },
          { signal, retries: 3, retryMs: spendRetryMs },
        );
      } catch (e) {
        if (e && (e.code === "aborted" || e.name === "AbortError")) throw e;
        throw Object.assign(
          new Error(`spend gate unreachable (${String((e && e.message) || e).slice(0, 200)}) — no provider call was made; partial work is kept`),
          { code: "spend_gate_unreachable" },
        );
      }
      spendAtStart = false;
      if (v.verdict === "go") {
        if (waiting) emit({ event: "spend.resumed", spent_usd: v.spent_usd ?? null, limit_usd: v.limit_usd ?? null });
        return;
      }
      if (v.verdict === "halt") {
        throw Object.assign(
          new Error(`${v.reason || "spending limit reached"} — partial work is kept`),
          { code: v.code || "spend_halted" },
        );
      }
      if (!waiting) {
        waiting = true;
        emit({ event: "spend.waiting", reason: v.reason || "", spent_usd: v.spent_usd ?? null, limit_usd: v.limit_usd ?? null });
      }
      await new Promise((r) => setTimeout(r, spendPollMs));
    }
  };

  // Compat-strip signal for the orchestrator's failure taxonomy
  // (provider-fault vs out-of-sync needs the stripped value, not
  // just the fact). Declared beside the other turn totals.
  let variantStripped = null;
  let totalIn = 0;
  let totalOut = 0;
  let totalReason = 0;
  let totalCacheRead = 0;
  // Cache writes: only the Messages flavor reports them
  // (prompt_tokens_details.cache_write_tokens, normalized in
  // messages.js); billed at a premium, so the turn shows them.
  let totalCacheWrite = 0;
  // Peak single-step prompt_tokens in this turn (= the live context
  // size at its largest). totalIn SUMS cumulative per-step prompts
  // (each iteration re-bills full history — honest billing, but
  // steps×context, not size); maxIn is the fire-risk number
  // (compaction triggers read this, never the sum).
  let maxIn = 0;
  const turnUsage = () => ({
    input: totalIn,
    output: totalOut,
    reasoning: totalReason,
    cache_read: totalCacheRead,
    cache_write: totalCacheWrite,
    context_input: maxIn,
  });
  // Both compaction triggers (auto near the budget, manual /compact)
  // run the summary call here and bill it to the turn.
  const compactNow = async (effective, plan, trigger, focus) => {
    await spendGate();
    const { usage: u } = await runCompaction({
      session, store, effective, plan, trigger, focus, emit, resolved, model,
      defs: all, body, signal, isAborted, mapHistory,
    });
    totalIn += u.in;
    if (u.in > maxIn) maxIn = u.in;
    totalOut += u.out;
    totalReason += u.reason;
    totalCacheRead += u.cacheRead;
    totalCacheWrite += u.cacheWrite;
  };
  // History mapped for the resolved flavor (chat messages vs Responses
  // input items vs Anthropic messages blocks); fixed for the turn.
  const mapHistory = (h) =>
    resolved.flavor === "responses"
      ? historyToResponsesInput(h, historyBudget)
      : resolved.flavor === "messages"
        ? historyToMessagesInput(h, historyBudget)
        : historyToProviderMessages(h, historyBudget, { reasoningProvider: model.provider });
  let lastRepeat = { key: "", count: 0 };
  // Repeated-command detector state (A4): the CONSECUTIVE same
  // (normalized command core + outcome bucket) streak for bash calls
  // only, plus the fire-once latch per key. Per-turn by construction
  // (local). OUTCOME-INCLUSIVE (ruling B): "ok" counts like any
  // bucket. Reads never touch this tracker; a successful write or
  // edit RESETS it (operator ruling 2026-11-23): a run that changes a
  // file between probes is iterating, not stuck. Evidence: the A4
  // run's reviewer (831932403cc4) alternated write probe -> run probe
  // six times and the no-reset detector fired on it; resetting keeps
  // all four firings on the Step 3 #1 trace (no write falls inside a
  // firing streak).
  const repeatThreshold = Number.isInteger(body.repeat_command_threshold) && body.repeat_command_threshold >= 2
    ? body.repeat_command_threshold
    : DEFAULT_REPEAT_THRESHOLD;
  let bashRepeat = { key: null, count: 0, command: "", outcome: "" };
  const repeatFired = new Set();
  let finalText = "";
  let iterations = 0;
  // Trip state (2026-09-14 rework): role-aware ceiling +
  // stuckness streak + resumption handoff. toolCallCount counts
  // every processed call; filesTouched collects executed file
  // targets in first-seen order (capped) for the handoff record.
  // null = no ceiling (the default); a set knob is a positive int.
  const maxIterations = Number.isInteger(body.max_steps) && body.max_steps >= 1
    ? body.max_steps
    : null;
  const maxFailed = body.role === "orchestrator" ? MAX_FAILED_ITERATIONS : MAX_FAILED_ITERATIONS_SPECIALIST;
  let noProgressStreak = 0;
  let streakStart = 0;
  let failedIters = 0;
  // Consecutive blank provider steps (2026-10-05 empty-step guard).
  // Reset by the first step that produces anything.
  let emptySteps = 0;
  let toolCallCount = 0;
  // Last failing tool's error text (capped) for the resumption
  // handoff: a keep/stop follow-up (or human) resumes from the
  // actual wall, not from totals alone.
  let lastToolError = "";
  const noteToolError = (t) => {
    const s = String(t === undefined || t === null ? "" : t);
    if (s) lastToolError = s.slice(0, 500);
  };
  const filesTouched = [];
  const noteFile = (p) => {
    if (!p || filesTouched.length >= 50 || filesTouched.includes(p)) return;
    filesTouched.push(p);
  };
  // Resumption handoff (graceful trip): the turn still fails loud
  // (fail-loud ruling — no silent continuation), but the trace keeps
  // a machine-readable record of what ran so a follow-up turn (or a
  // human) resumes instead of re-walking the ground. Turn totals
  // ride along (per-iteration tokens are already on the boundary).
  const handoffPayload = (reason) => ({
    event: "step.boundary",
    reason,
    cost: 0,
    tokens: { input: totalIn, output: totalOut, reasoning: totalReason, cache: { read: totalCacheRead, write: totalCacheWrite }, context_input: maxIn },
    handoff: {
      iterations,
      toolCalls: toolCallCount,
      filesTouched: [...filesTouched],
      failedIterations: failedIters,
      lastError: lastToolError || null,
    },
  });
  // Duplicate call-id guard: providers occasionally reuse an id
  // across indices, and a replayed duplicate `tool_call_id` /
  // `call_id` 400s deterministically on every resume until revert
  // (sanitizeHistory matches by id-set, so dups pass it). Rewrite
  // collisions to fresh ids BEFORE the assistant entry is appended,
  // so tool outputs stay consistent within the turn.
  const seenCallIds = new Set();
  for (const m of store.historyForRun(session, liveMessageId)) {
    if (m && m.role === "tool" && m.toolCallId) seenCallIds.add(m.toolCallId);
    if (m && m.role === "assistant" && Array.isArray(m.toolCalls)) {
      for (const tc of m.toolCalls) {
        if (tc && tc.id) seenCallIds.add(tc.id);
      }
    }
  }

  // Manual compaction (slash-commands plan Task 1): a /run carrying
  // `compact: { focus? }` compacts NOW and ends done without a model
  // step. The plan skips the threshold (manual) and keeps only the
  // newest complete step verbatim; nothing to cover answers `skipped`
  // and still ends done (a no-op compaction is not a failure). Abort
  // during the summary call throws before addCompaction (runCompaction's
  // own rule) — the run ends in the abort path, the session usable.
  // The FIRST gate call of the turn carries at_start (Sweave refuses an
  // unpriceable model while a limit is armed). A manual compaction asks
  // up front so a halted run does no compaction work at all.
  if (body.compact) {
    await spendGate();
    const rawHistory = store.historyForRun(session, liveMessageId);
    const effective = effectiveHistory(rawHistory, session);
    const plan = compactionPlan(effective, historyBudget, liveMessageId, { manual: true });
    if (!plan) {
      emit({ event: "compaction", phase: "skipped", reason: "nothing to compact" });
    } else {
      // serve.js validateRun already typed focus (string <= 2000 or absent).
      await compactNow(effective, plan, "manual", body.compact.focus || null);
    }
    return { output: "", usage: turnUsage(), variantStripped: null };
  }

  for (;;) {
    if (isAborted()) throw Object.assign(new Error("aborted"), { code: "aborted" });
    if (maxIterations !== null && iterations >= maxIterations) {
      emit(handoffPayload("max_steps"));
      throw Object.assign(new Error(`max loop iterations (${maxIterations}) exceeded — partial work is kept; a keep/stop question may follow (keep continues the same session), else re-dispatch with narrower scope`), { code: "max_steps" });
    }
    iterations += 1;
    // Full live history every iteration (base + this turn's user
    // message + the loop's own assistant/tool entries). The store is
    // the single source — no cached slices to desync (a stale slice
    // once dropped the current prompt entirely: provider 400). The
    // live prompt's id rides along so a revert pointer landing at or
    // after it cannot slice it away (sessions.js historyForRun).
    // Mapped for the resolved flavor (chat messages vs Responses
    // input items vs Anthropic messages blocks) — providerStream
    // only transports.
    const rawHistory = store.historyForRun(session, liveMessageId);
    // Compaction (A2b): the provider sees the EFFECTIVE history (the
    // latest compaction's summary in place of what it covers). Near the
    // budget, compact once more instead of letting the cap slide.
    let effective = effectiveHistory(rawHistory, session);
    const plan = compactionPlan(effective, historyBudget, liveMessageId);
    if (plan) {
      await compactNow(effective, plan, "auto", null);
      effective = effectiveHistory(rawHistory, session);
    }
    const messages = mapHistory(effective);
    let stepText = "";
    let stepCalls = [];
    let stepUsage = null;
    // Per-iteration thinking capture (agent parity): reasoning deltas
    // persist on the journal assistant entry (capped) so resumed
    // turns re-read prior thinking instead of reconstructing it from
    // bare tool calls. Forwarded live exactly as before.
    let stepReasoning = "";
    await spendGate();
    const stepResult = await providerStream({
      baseURL: resolved.baseURL,
      key: resolved.key,
      provider: model.provider,
      modelId: model.model_id,
      modelVariant: model.variant,
      reasoningOptions: model.reasoning_options,
      flavor: resolved.flavor,
      anthropicAuth: resolved.anthropicAuth,
      anthropicApi: resolved.anthropicApi,
      sessionId: session.id,
      messages,
      defs: all,
      signal,
      onToken: (t) => emit({ event: "token", text: t }),
      onReasoning: (t) => {
        stepReasoning += t;
        emit({ event: "reasoning", text: t });
      },
      maxRetries: body.max_retries,
      logPrefix: `sweave-engine:${session.id}`,
      idleTimeoutMs: body.provider_idle_timeout_ms,
    });
    stepText = stepResult.text;
    stepCalls = stepResult.calls;
    // Compat-strip signal for the orchestrator's failure taxonomy
    // (first strip wins; later steps ride the stripped shape).
    if (!variantStripped && stepResult.reasoningCompatStripped) {
      variantStripped = stepResult.reasoningCompatStripped;
    }
    for (const c of stepCalls) {
      // Fill missing ids BEFORE the collision check: an id-less call
      // would otherwise diverge between the appended assistant entry
      // (undefined) and the tool result (generated) — an unmatchable
      // orphan pair downstream.
      if (c && !c.id) c.id = newCallId();
      if (c && c.id && seenCallIds.has(c.id)) c.id = newCallId();
      if (c && c.id) seenCallIds.add(c.id);
    }
    stepUsage = stepResult.usage;
    const inTok = stepUsage?.prompt_tokens || 0;
    const outTok = stepUsage?.completion_tokens || 0;
    const reasonTok = stepUsage?.completion_tokens_details?.reasoning_tokens || 0;
    // Cache telemetry (real numbers, not the hardcoded zeros the
    // terminal anchor used to emit): prompt_tokens_details is the
    // normalized shape on both flavors (missing = 0, honest).
    const cacheReadTok = stepUsage?.prompt_tokens_details?.cached_tokens || 0;
    const cacheWriteTok = stepUsage?.prompt_tokens_details?.cache_write_tokens || 0;
    totalIn += inTok;
    if (inTok > maxIn) maxIn = inTok;
    totalOut += outTok;
    totalReason += reasonTok;
    totalCacheRead += cacheReadTok;
    totalCacheWrite += cacheWriteTok;
    // Never let a blank step erase the last real answer: the retry
    // below can end the turn, and the handoff should carry the text
    // the turn actually produced, not "".
    if (stepText) finalText = stepText;

    // Empty step (2026-10-05): no tool call, no text, no reasoning —
    // the provider returned nothing at all. Not a completion. Retried
    // here (free: nothing appended, no tool run) and tripped LOUD
    // below once the budget is spent, because a deterministic blank
    // would otherwise spin to the iteration ceiling.
    const stepIsEmpty = stepCalls.length === 0 && !stepText && !stepReasoning;
    if (stepIsEmpty) {
      emptySteps += 1;
      noteToolError(
        `empty provider step: no text, no reasoning, no tool call` +
          (stepUsage ? " (usage reported)" : " (no usage)"),
      );
      emit({
        event: "step.boundary",
        reason: "empty",
        cost: 0,
        tokens: { input: inTok, output: outTok, reasoning: reasonTok, cache: { read: cacheReadTok, write: cacheWriteTok } },
      });
      if (emptySteps > EMPTY_STEP_RETRIES) {
        emit(handoffPayload("empty_step"));
        throw Object.assign(
          new Error(`provider returned ${emptySteps} consecutive empty steps (no text, no reasoning, no tool call) — partial work is kept; a keep/stop question may follow (keep continues the same session), else re-dispatch with narrower scope`),
          { code: "empty_step" },
        );
      }
      continue;
    }
    emptySteps = 0;

    if (stepCalls.length === 0) {
      emit({
        event: "step.boundary",
        reason: "done",
        cost: 0,
        tokens: { input: inTok, output: outTok, reasoning: reasonTok, cache: { read: cacheReadTok, write: cacheWriteTok } },
      });
      store.append(session, {
        id: newMessageId("msg"),
        role: "assistant",
        content: stepText,
        model: `${model.provider}/${model.model_id}`,
        at: Date.now(),
        ...(stepReasoning
          ? { reasoning: stepReasoning.slice(0, REASONING_MAX_CHARS) }
          : {}),
        ...(stepReasoning && stepResult.reasoningField ? { reasoningField: stepResult.reasoningField } : {}),
      });
      break;
    }

    const assistantEntry = {
      id: newMessageId("msg"),
      role: "assistant",
      content: stepText,
      toolCalls: stepCalls.map((c) => ({ id: c.id, name: c.name, args: c.args })),
      model: `${model.provider}/${model.model_id}`,
      at: Date.now(),
    };
    if (stepReasoning) {
      assistantEntry.reasoning = stepReasoning.slice(0, REASONING_MAX_CHARS);
      if (stepResult.reasoningField) assistantEntry.reasoningField = stepResult.reasoningField;
    }
    store.append(session, assistantEntry);

    let iterSuccess = 0;
    // Gate phase (sequential, call order): offered-set, doom-repeat,
    // permission gate and any human ask -- so at most one ask is ever
    // open. Each call becomes a slot: an immediate result, or a `run`
    // the run phase schedules. History is appended in CALL order after
    // the step settles, whatever order the runs finish in.
    const slots = [];
    for (const call of stepCalls) {
      if (isAborted()) throw Object.assign(new Error("aborted"), { code: "aborted" });
      const callId = call.id || newCallId();
      toolCallCount += 1;
      const isSweaveKnown = SWEAVE_TOOL_NAMES.has(call.name);
      // Offered-set gate (structural, per role): a tool the loop did
      // not offer does not exist for this turn — specialists calling
      // defer/list/ask_human land here, never at the API.
      const offered = isSweaveKnown ? offeredSweave.has(call.name) : execNames.has(call.name);
      const isSweave = isSweaveKnown && offered;
      if (!offered) {
        // Name what IS offered: a guessing model burns a full round
        // per unknown name without it.
        const offeredNames = [...execNames, ...offeredSweave].sort().join(", ");
        const errText = `rejected: unknown tool ${JSON.stringify(call.name)} (offered this turn: ${offeredNames || "none"})`;
        noteToolError(errText);
        emit({ event: "tool.started", callID: callId, tool: call.name, state: { status: "pending", input: call.args } });
        emit({ event: "tool.failed", callID: callId, tool: call.name, state: { status: "error", input: call.args, error: errText, ...toolStateExtra(call.name, call.args) } });
        slots.push({ callId, name: call.name, content: errText });
        continue;
      }
      const repeatKey = `${call.name}:${JSON.stringify(call.args || {})}`;
      if (repeatKey === lastRepeat.key) {
        lastRepeat.count += 1;
      } else {
        lastRepeat = { key: repeatKey, count: 1 };
      }
      if (lastRepeat.count >= DOOM_REPEATS && !isSweave) {
        // Name the stuck call and point at concrete outs: a bare
        // "try something else" re-roll cost the 2026-09-15 turn 20
        // wasted iterations on whitespace-identical edits.
        const errText = `rejected: doom_loop suspected — ${call.name} with identical arguments ${DOOM_REPEATS}x in a row (the last result stands). Try a different approach: read the target first, narrow the scope, or pick another tool`;
        noteToolError(errText);
        emit({ event: "tool.started", callID: callId, tool: call.name, state: { status: "pending", input: call.args } });
        emit({ event: "tool.failed", callID: callId, tool: call.name, state: { status: "error", input: call.args, error: errText, ...toolStateExtra(call.name, call.args) } });
        slots.push({ callId, name: call.name, content: errText });
        continue;
      }

      if (isSweave) {
        emit({ event: "tool.started", callID: callId, tool: call.name, state: { status: "pending", input: call.args } });
        slots.push({
          callId,
          name: call.name,
          access: toolAccess(call.name),
          tree: null,
          run: async () => {
            const result = await sweaveToolFn(call.name, call.args, { ...sweaveCtx, session });
            const text = result.text;
            if (result.ok) {
              iterSuccess += 1;
              emit({ event: "tool.completed", callID: callId, tool: call.name, state: { status: "completed", input: call.args, output: text, ...toolStateExtra(call.name, call.args, { ok: true, output: text }) } });
            } else {
              noteToolError(text);
              emit({ event: "tool.failed", callID: callId, tool: call.name, state: { status: "error", input: call.args, error: text, ...toolStateExtra(call.name, call.args, { ok: false, error: text }) } });
            }
            return text;
          },
        });
        continue;
      }

      // Execution tool: permission gate first.
      const key = permissionKey(call.name);
      const { target, isPath, pathTarget } = matchTarget(call.name, call.args);
      const effectivePath = pathTarget || (isPath ? target : null);
      const absPath = effectivePath ? resolvePath(cwd, effectivePath) : null;
      const gate = gateToolCall(body.permission_map || {}, key, target, {
        isPath,
        cwd,
        absPath,
        pathTarget,
        writeScope: body.write_scope || null,
      });
      let allowExternal = gate.externalAllowed;
      emit({ event: "tool.started", callID: callId, tool: call.name, state: { status: "pending", input: call.args } });
      if (gate.verdict === "deny") {
        const errText = `permission denied: ${gate.permission} for ${gate.patterns.join(", ")}`;
        noteToolError(errText);
        emit({ event: "tool.failed", callID: callId, tool: call.name, state: { status: "error", input: call.args, error: errText, ...toolStateExtra(call.name, call.args) } });
        slots.push({ callId, name: call.name, content: errText });
        continue;
      }
      if (gate.verdict === "ask") {
        const answer = mapPermissionResponse(await askFn({ ...execCtxBase }, gate, call.name, callId, call.args || {}));
        if (answer === "reject") {
          const errText = `permission rejected: ${gate.permission} for ${gate.patterns.join(", ")}`;
          noteToolError(errText);
          emit({ event: "tool.failed", callID: callId, tool: call.name, state: { status: "error", input: call.args, error: errText, ...toolStateExtra(call.name, call.args) } });
          slots.push({ callId, name: call.name, content: errText });
          continue;
        }
        if (gate.permission === "external_directory") allowExternal = true;
      }
      if (gate.permission !== "external_directory" && gate.externalVerdict && gate.externalVerdict !== "allow") {
        const externalGate = { verdict: gate.externalVerdict, permission: "external_directory", patterns: [absPath] };
        const answer = gate.externalVerdict === "deny"
          ? "reject"
          : mapPermissionResponse(await askFn({ ...execCtxBase }, externalGate, call.name, callId, call.args || {}));
        if (answer === "reject") {
          const errText = gate.externalVerdict === "deny"
            ? `permission denied: external_directory for ${absPath}`
            : `permission rejected: external_directory for ${absPath}`;
          noteToolError(errText);
          emit({ event: "tool.failed", callID: callId, tool: call.name, state: { status: "error", input: call.args, error: errText, ...toolStateExtra(call.name, call.args) } });
          slots.push({ callId, name: call.name, content: errText });
          continue;
        }
        allowExternal = true;
      }
      const tree = worktreeKey(absPath || cwd, cwd, treeCache);
      const isBash = call.name === "bash";
      slots.push({
        callId,
        name: call.name,
        access: toolAccess(call.name),
        tree,
        isBash,
        run: async () => {
          const runExec = () => execToolFn(call.name, call.args || {}, { cwd, session, signal, saveSession, allowOutside: allowExternal }, callId);
          // No blind work: an abort during a tool settles the turn now —
          // the tool's own signal handling (bash kill) stops the work.
          const settled = await Promise.race([
            withTimeout(runExec(), PER_TOOL_BUDGET_MS, () => ({
              ok: false,
              error: `tool budget exceeded (${PER_TOOL_BUDGET_MS}ms) — partial output kept`,
              partial: "",
            })),
            abortThrow(signal),
          ]);
          // A4 (nudge-only, asked at the step boundary — never
          // mid-step): remember the settled bash outcome — success
          // included (ruling B: "ok" is a bucket; the doomed stretch
          // was tool-reported success). Both branches run this, then
          // fall through to their own emit; the ask fires after the
          // whole step's runs settle.
          if (isBash) {
            const rkey = repeatKeyFor(settled, (call.args || {}).command);
            if (rkey) {
              if (bashRepeat.key === rkey) bashRepeat.count += 1;
              // The ask names the NORMALIZED command (cosmetic
              // variation — cd prefix, log file — stripped; the brief's
              // ~200-char truncation).
              else bashRepeat = { key: rkey, count: 1, command: normalizeCommand((call.args || {}).command), outcome: bashOutcomeFor(settled) || "" };
            } else {
              bashRepeat = { key: null, count: 0, command: "", outcome: "" };
            }
          }
          if (settled.ok) {
            iterSuccess += 1;
            if (isPath && target) noteFile(absPath || target);
            if (FILE_CHANGING_TOOLS.has(call.name)) {
              bashRepeat = { key: null, count: 0, command: "", outcome: "" };
            }
            const out = settled.output || "";
            emit({ event: "tool.completed", callID: callId, tool: call.name, state: { status: "completed", input: call.args, output: out, ...toolStateExtra(call.name, call.args, settled) } });
            return out || "(no output)";
          }
          if (isPath && target) noteFile(absPath || target);
          const errText = settled.partial ? `${settled.error}\nPartial output:\n${settled.partial}` : settled.error;
          noteToolError(errText);
          emit({ event: "tool.failed", callID: callId, tool: call.name, state: { status: "error", input: call.args, error: errText, ...toolStateExtra(call.name, call.args, settled) } });
          return errText;
        },
      });
    }

    // Run phase: each run waits only for the earlier runs it conflicts
    // with (callsConflict), so independent calls overlap. An abort
    // rejects the group; the results that DID settle are still written
    // (call order), then the abort propagates.
    const runs = slots.map(() => null);
    for (let i = 0; i < slots.length; i += 1) {
      const s = slots[i];
      if (!s.run) continue;
      const deps = [];
      for (let j = 0; j < i; j += 1) {
        if (slots[j].run && callsConflict(slots[j], s)) deps.push(runs[j]);
      }
      runs[i] = Promise.all(deps)
        .then(() => s.run())
        .then((content) => {
          s.content = content;
          return content;
        });
    }
    try {
      await Promise.all(runs.filter(Boolean));
    } finally {
      for (const s of slots) {
        if (s.content === undefined) continue;
        store.append(session, { id: newMessageId("msg"), role: "tool", toolCallId: s.callId, name: s.name, content: s.content, at: Date.now() });
      }
    }
    emit({
      event: "step.boundary",
      reason: "tool",
      cost: 0,
      tokens: { input: inTok, output: outTok, reasoning: reasonTok, cache: { read: cacheReadTok, write: cacheWriteTok } },
    });
    // Stuckness trip: iterations that executed tools with zero
    // successes lengthen the streak; any success resets it.
    // (Thinking-only iterations exit via the done branch above, so
    // everything reaching here ran at least one call.) Trips loud
    // with a handoff, like the ceiling — never a silent stall.
    // Doom rejections feed the streak (ignoring five straight tells
    // trips); they feed the volume counter below the same way.
    // Burst rule (2026-09-15): only a tight burst trips — slow
    // accumulations are flailing, not stuckness, and belong to the
    // volume trip + the supervisor's human surface.
    // ORDER (A4): the repeated-command ask runs BEFORE the
    // stuckness/volume trips — a 5-failure streak is ALSO a
    // no_progress burst (NO_PROGRESS_LIMIT = 5), and the nudge must
    // win: it is the more specific question, and tripping first
    // would make the detector unreachable exactly where it matters.
    if (iterSuccess > 0) {
      noProgressStreak = 0;
      streakStart = 0;
    } else {
      if (noProgressStreak === 0) streakStart = now();
      noProgressStreak += 1;
    }
    if (iterSuccess === 0) failedIters += 1;
    // Repeated-command detector (A4): the ask fires at the STEP
    // BOUNDARY (never mid-step, never inside a tool), ONCE per key
    // per turn — a keep must not re-ask on every further repeat; the
    // human already answered for this exact loop. "Stop it" ends the
    // turn through the doom-guard reject shape (typed error, the
    // failed tool entry already journaled); "Keep waiting" continues.
    if (
      bashRepeat.key &&
      bashRepeat.count >= repeatThreshold &&
      !repeatFired.has(bashRepeat.key)
    ) {
      repeatFired.add(bashRepeat.key);
      const verdict = await askRepeatCommand(execCtxBase, {
        agent: body.role === "orchestrator" ? "orchestrator" : (body.delegation_id || "specialist"),
        command: bashRepeat.command,
        count: bashRepeat.count,
        outcome: bashRepeat.outcome,
        threshold: repeatThreshold,
      });
      if (verdict === "stop") {
        const errText = `rejected: repeated_command — the same command ran ${bashRepeat.count}x with the same outcome (${bashRepeat.outcome}) and the human stopped it. Try a different approach: read the target first, narrow the scope, or pick another tool`;
        noteToolError(errText);
        emit(handoffPayload("repeated_command"));
        throw Object.assign(
          new Error(`${errText} (the last result stands)`),
          { code: "repeated_command" },
        );
      }
      // Keep: buy the loop a clean fuse re-arm for the next window
      // (same rule the answered-permission re-arm uses below) so the
      // human's "keep waiting" is not cut off by the 5-failure burst
      // the very next iteration.
      noProgressStreak = 0;
      streakStart = 0;
    }
    if (
      noProgressStreak >= NO_PROGRESS_LIMIT &&
      now() - streakStart <= NO_PROGRESS_BURST_SECONDS * 1000
    ) {
      emit(handoffPayload("no_progress"));
      throw Object.assign(
        new Error(`no progress after ${NO_PROGRESS_LIMIT} quick tool iterations (every executed call failed) — partial work is kept; a keep/stop question may follow (keep continues the same session), else re-dispatch with narrower scope`),
        { code: "no_progress" },
      );
    }
    if (failedIters >= maxFailed) {
      emit(handoffPayload("failure_volume"));
      throw Object.assign(
        new Error(`no progress after ${failedIters} failed tool iterations (cumulative; successes reset only the consecutive streak) — partial work is kept; a keep/stop question may follow (keep continues the same session), else re-dispatch with narrower scope`),
        { code: "failure_volume" },
      );
    }
  }

  return {
    output: finalText,
    usage: turnUsage(),
    variantStripped,
  };
}
