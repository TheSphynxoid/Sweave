// sweave-engine sidecar: zero-dependency Node HTTP server speaking the
// versioned engine protocol (frozen in ../sweave/engine/protocol.py).
// The Python orchestrator keeps ALL knowledge; this process owns
// execution only (LLM call, token stream, tool execution in cwd).
//
// Step-1 scope: chat path, no tools. Sessions persist to disk
// (restarts don't drop them). Every response carries
// X-Sweave-Engine-Protocol.

import { createServer } from "node:http";
import { readFileSync } from "node:fs";
import { homedir } from "node:os";
import { sseEvent } from "./sse.js";
import { providerFetch } from "./http-client.js";
import { join } from "node:path";
import { withProviderRetry, providerHttpError, DEFAULT_MAX_RETRIES } from "./retry.js";
import { SessionStore, newMessageId, capHistory, historyBudgetFor, sanitizeHistory, historyTruncationNote, REASONING_MAX_CHARS, effectiveHistory } from "./sessions.js";
import { resolveProvider, flavorFor, KNOWN_TOOLS, TOOL_BASELINE, SWEAVE_NATIVE_TOOLS, ENGINE_USER_AGENT, SESSION_HEADER, shouldStripReasoningFeatures } from "./providers.js";
import { variantFields, variantGate, offeredVariants } from "./variants.js";
import {
  historyToResponsesInput,
  providerResponsesStream,
} from "./responses.js";
import {
  historyToMessagesInput,
  providerMessagesStream,
} from "./messages.js";
import { chatRequestBody, extractReasoningDelta, historyToProviderMessages, needsLoop, runLoop } from "./loop.js";

// Owner: sweave/engine/protocol.py PROTOCOL_VERSION. This literal is its
// projection; tests/test_engine_protocol.py asserts they agree. No env
// override: an engine must not be able to report a version it does not speak.
const PROTOCOL_VERSION = "6";
const VERSION_HEADER = "X-Sweave-Engine-Protocol";

// Sidecar part version (versioning ruling 2026-09-20): read once at
// boot from the adjacent package.json so GET /health names the
// running sidecar for bug reports. Missing/unparseable degrades to
// 0.0.0 — version telemetry, never a boot gate.
const ENGINE_VERSION = (() => {
  try {
    const pkg = JSON.parse(readFileSync(new URL("../package.json", import.meta.url), "utf8"));
    return typeof pkg.version === "string" && pkg.version ? pkg.version : "0.0.0";
  } catch {
    return "0.0.0";
  }
})();

const args = process.argv.slice(2);
function arg(name, fallback) {
  const i = args.indexOf(name);
  return i !== -1 && args[i + 1] ? args[i + 1] : fallback;
}
const DATA_DIR =
  arg("--data-dir", null) ||
  process.env.SWEAVE_ENGINE_DATA_DIR ||
  join(homedir(), ".sweave", "engine");
const store = new SessionStore(DATA_DIR);
// One live turn per engine session (busy-guard parity with opencode's
// assertNotBusy + our TurnActiveError): sessionId -> { controller, done }.
const live = new Map();

function sendJson(res, status, obj) {
  const body = JSON.stringify(obj);
  res.writeHead(status, {
    "Content-Type": "application/json",
    [VERSION_HEADER]: PROTOCOL_VERSION,
  });
  res.end(body);
}

function readBody(req) {
  return new Promise((resolve, reject) => {
    let raw = "";
    req.on("data", (c) => {
      raw += c;
      if (raw.length > 4 * 1024 * 1024) reject(new Error("body too large"));
    });
    req.on("end", () => {
      try {
        resolve(raw ? JSON.parse(raw) : {});
      } catch {
        reject(new Error("bad JSON body"));
      }
    });
    req.on("error", reject);
  });
}

function validateRun(body) {
  if (!body || typeof body !== "object") return "bad:body (must be an object)";
  for (const f of ["session_id", "composed_prompt", "tools", "permission_map", "model", "turn_timeout", "cwd"]) {
    // composed_prompt is optional ONLY when a compact field rides along
    // (a manual compaction sends no user text at all).
    if (f === "composed_prompt" && body.compact !== undefined) continue;
    if (body[f] === undefined || body[f] === null) return `missing:${f}`;
  }
  if (!Array.isArray(body.tools) || !body.tools.every((t) => typeof t === "string")) {
    return "bad:tools (must be a list of tool names)";
  }
  const unknown = body.tools.filter((t) => !KNOWN_TOOLS.has(t));
  if (unknown.length > 0) return `bad:tools (unknown: ${[...new Set(unknown)].sort().join(",")})`;
  if (typeof body.permission_map !== "object") return "bad:permission_map (must be an object)";
  if (!body.model || typeof body.model !== "object") return "bad:model (must be a ModelRef object)";
  if (!body.model.provider) return "bad:model (engine needs a resolved provider)";
  if (!body.model.model_id) return "bad:model (engine needs a model_id)";
  // The variant is a NAME src/variants.js expands (protocol v6); it
  // must be a string when present (never an object — that shape would
  // serialize garbage into the provider body) and never a +suffix.
  if (body.model.variant !== undefined && typeof body.model.variant !== "string") {
    return "bad:model (variant must be a string when present)";
  }
  if (typeof body.model.variant === "string" && body.model.variant.includes("+")) {
    return "bad:model (variant must be a name, not a +suffix)";
  }
  if (
    body.model.reasoning_options !== undefined &&
    !(Array.isArray(body.model.reasoning_options) &&
      body.model.reasoning_options.every((o) => o && typeof o === "object" && !Array.isArray(o)))
  ) {
    return "bad:model (reasoning_options must be a list of objects when present)";
  }
  if (typeof body.turn_timeout !== "number" || !(body.turn_timeout > 0)) {
    return "bad:turn_timeout (must be > 0 seconds)";
  }
  // loop.js resolvePath(cwd, ...) throws TypeError on non-string cwd
  // (turn-fatal + journal poison past the assistant entry) — reject
  // at the gate with a name, never inside the turn.
  if (typeof body.cwd !== "string") {
    return "bad:cwd (must be a string path when present)";
  }
  // Retry budget (additive): retries AFTER the first provider attempt
  // (default 3). Absent keeps the default; the orchestrator sends its
  // configured value per turn.
  if (body.context_limit !== undefined && (typeof body.context_limit !== "number" || !(body.context_limit > 0))) {
    return "bad:context_limit (tokens, must be > 0 when present)";
  }
  if (
    body.history_fraction !== undefined &&
    (typeof body.history_fraction !== "number" || !(body.history_fraction > 0 && body.history_fraction <= 1))
  ) {
    return "bad:history_fraction (must be in (0, 1] when present)";
  }
  if (body.max_retries !== undefined && (typeof body.max_retries !== "number" || !(body.max_retries >= 0))) {
    return "bad:max_retries (must be >= 0 when present)";
  }
  // Step-2 additions (optional, additive — absence keeps step-1 behavior):
  // delegation_id links sweave-tool calls (defer/escalate/ask) to the
  // owning delegation; role ("orchestrator"|"specialist", default
  // specialist = least privilege) gates which sweave tools are offered.
  // project_dir bounds always-grants to the project subtree (2026-09-15
  // ruling; absent keeps the old exact-path behavior — fail closed).
  // Unknown keys stay tolerated-and-ignored (forward compatibility).
  if (body.delegation_id !== undefined && typeof body.delegation_id !== "string") {
    return "bad:delegation_id (must be a string when present)";
  }
  if (body.project_dir !== undefined && typeof body.project_dir !== "string") {
    return "bad:project_dir (must be a string when present)";
  }
  if (body.turn_id !== undefined && typeof body.turn_id !== "string") {
    return "bad:turn_id (must be a string when present)";
  }
  if (body.mode !== undefined && body.mode !== "orchestrate" && body.mode !== "direct") {
    return "bad:mode (must be orchestrate|direct when present)";
  }
  if (body.write_scope !== undefined && typeof body.write_scope !== "string") {
    return "bad:write_scope (must be a string when present)";
  }
  if (body.role !== undefined && body.role !== "orchestrator" && body.role !== "specialist") {
    return "bad:role (must be orchestrator|specialist when present)";
  }
  // B2 (HARNESS_HARDENING_PLAN + the round-2 ruling 2026-11-23): the
  // per-project knobs, additive + optional. The engine is a policy
  // consumer; the guard CHECK has NO wire knob (always on engine-side;
  // a project tunes the breadth limit, not the guard's existence) —
  // see sweave/engine/protocol.py for the owner split.
  if (body.folder_scope !== undefined && typeof body.folder_scope !== "boolean") {
    return "bad:folder_scope (must be a bool when present)";
  }
  // v5 spend gate switch (sweave/engine/protocol.py owns the contract).
  if (body.spend_gate !== undefined && typeof body.spend_gate !== "boolean") {
    return "bad:spend_gate (must be a bool when present)";
  }
  if (body.max_subfolders !== undefined) {
    const n = body.max_subfolders;
    if (typeof n !== "number" || !Number.isInteger(n) || n < 0) {
      return "bad:max_subfolders (must be an integer >= 0 when present)";
    }
  }
  // A4 (HARNESS_HARDENING_PLAN): the repeated-command detector's
  // threshold, an additive optional run field (max_subfolders
  // precedent, no protocol bump). >= 2 (a threshold of 1 would ask on
  // the first failing call); absent = the engine's evidenced default 5.
  if (body.repeat_command_threshold !== undefined) {
    const t = body.repeat_command_threshold;
    if (typeof t !== "number" || !Number.isInteger(t) || t < 2) {
      return "bad:repeat_command_threshold (must be an integer >= 2 when present)";
    }
  }
  // A3b: the per-project step ceiling, additive optional run field
  // (same precedent). Absent = no ceiling (the default).
  if (body.max_steps !== undefined) {
    const m = body.max_steps;
    if (typeof m !== "number" || !Number.isInteger(m) || m < 1) {
      return "bad:max_steps (must be an integer >= 1 when present)";
    }
  }
  // Manual compaction (slash-commands plan Task 1): an additive
  // optional run field, `compact: { focus?: string }`. When present
  // the run compacts and ends done without a model step, and
  // `composed_prompt` may be "" (no user message is appended). focus
  // is length-capped (2000) and only ever appended to the summary
  // instruction.
  if (body.compact !== undefined) {
    if (!body.compact || typeof body.compact !== "object" || Array.isArray(body.compact)) {
      return "bad:compact (must be an object when present)";
    }
    if (
      body.compact.focus !== undefined &&
      (typeof body.compact.focus !== "string" || body.compact.focus.length > 2000)
    ) {
      return "bad:compact (focus must be a string <= 2000 chars when present)";
    }
  }
  return null;
}

function approxTokens(text) {
  if (!text) return 0;
  return Math.max(1, Math.floor(text.split(/\s+/).length * 4 / 3));
}

// sseEvent (src/sse.js) coalesces token/reasoning deltas per stream.

async function runLoopTurn(sessionId, session, body, res, turn, finish, timer, userMessageId, sessionFresh) {
  const emit = (obj) => {
    try {
      sseEvent(res, obj);
    } catch {
      // Client gone mid-turn; the catch below finishes silently.
    }
  };
  try {
    const resolved = resolveProvider(body.model.provider, body.model.model_id);
    if (!resolved.ok) {
      // Same named turn-start gate as the single-shot path: a failed
      // resolution (auth_missing, pending-transport flavor) surfaces
      // here, never cryptically inside the first loop fetch.
      emit({ event: "error", code: resolved.code, message: resolved.reason, provider: body.model.provider });
      clearTimeout(timer);
      finish();
      try {
        res.end();
      } catch {}
      return;
    }
    const { output, usage, variantStripped } = await runLoop({
      session,
      saveSession: () => store.save(session.id),
      store,
      emit,
      body,
      resolved,
      cwd: body.cwd || ".",
      // The live prompt's id: historyForRun must never slice THIS
      // message away, or the provider gets an empty request and 400s
      // (see sessions.js historyForRun).
      liveMessageId: userMessageId,
      signal: turn.controller.signal,
      isAborted: () => turn.finished,
    });
    clearTimeout(timer);
    if (turn.finished) return; // timeout/abort path already answered
    finish();
    // user_message_id (protocol v3): lets the orchestrator name this
    // turn's prompt in a later /revert (edit = history rewrite, never
    // a session rotation).
    emit({ event: "done", output, user_message_id: userMessageId || null, model_used: { provider: body.model.provider, model_id: body.model.model_id }, session_fresh: Boolean(sessionFresh), ...(variantStripped ? { variant_stripped: variantStripped } : {}) });
    const hasUsage = usage && (usage.input > 0 || usage.output > 0);
    emit({
      event: "tokens_used",
      input: usage.input,
      output: usage.output,
      reasoning: usage.reasoning,
      cache_read: usage.cache_read || 0,
      cache_write: usage.cache_write || 0,
      // Peak live context (loop-reported max single-step prompt).
      // input stays the billed sum across steps; context_input is
      // the fire-risk size. Compaction triggers read this.
      context_input: usage.context_input || 0,
      // No provider costing on the native path (hygiene B6): a
      // numeric 0 reads as provider-certified Free downstream and
      // hides real spend. null = unknown → rates estimate/unpriced.
      cost: null,
      // Turn anchor (hygiene B6): names the prompt unit so readers
      // join tokens by id instead of position (failed turns emit no
      // anchor, which used to shift every later turn's attribution).
      user_message_id: userMessageId || null,
      ...(hasUsage ? {} : { estimated: true }),
    });
    try {
      res.end();
    } catch {}
  } catch (err) {
    clearTimeout(timer);
    if (turn.finished) return;
    const code = (err && err.code) || "provider_error";
    store.append(session, {
      id: newMessageId("msg"),
      role: "assistant",
      content: "",
      failed: true,
      error: code === "aborted" ? "turn aborted" : String((err && err.message) || err),
      at: Date.now(),
    });
    // Append-then-finish (see finish()): the failed record is
    // journaled before the turn-end flush runs.
    finish();
    emit({ event: "error", code, message: String((err && err.message) || err).slice(0, 500) });
    try {
      res.end();
    } catch {}
  }
}

async function runTurn(sessionId, body, res) {
  // Journal-loss signal (hygiene B5): ensure() silently recreates a
  // missing session, and the orchestrator would trace a resume that
  // never happened (silent amnesia — model loses mid-task context,
  // no charter, trace claims session_resumed). Capture freshness
  // BEFORE ensure so every done event can name it.
  const sessionFresh = !store.get(sessionId);
  const model = body.model;
  const turnTimeoutMs = Math.max(1, body.turn_timeout) * 1000;

  const resolved = resolveProvider(model.provider, model.model_id);
  if (!resolved.ok) {
    // Named turn-start failure (auth_missing) — loud, before any token.
    sseEvent(res, { event: "error", code: resolved.code, message: resolved.reason, provider: model.provider });
    res.end();
    return;
  }
  // Variant gate (user ruling 2026-11-30): a name the resolver cannot
  // expand for this model on this transport is refused before any
  // provider call — and before ensure(), so no session is minted.
  const variantProblem = variantGate(model, resolved.flavor);
  if (variantProblem) {
    sseEvent(res, { event: "error", code: "bad_request", message: variantProblem, provider: model.provider });
    res.end();
    return;
  }
  // ensure AFTER validation (hygiene 2026-09-20): auth/validation
  // failures used to mint permanent zero-msg sessions (116/358 in
  // the live journal) — a failed turn must not create a session.
  const session = store.ensure(sessionId);

  // Manual compaction (Task 1): no user message is appended — the run
  // compacts and ends done (runLoop's compact branch); a compaction
  // record is the only journal change.
  const userMsg = body.compact
    ? null
    : {
        id: newMessageId("msg"),
        role: "user",
        content: body.composed_prompt,
        at: Date.now(),
        ...(body.turn_id ? { turn_id: body.turn_id } : {}),
        ...(body.mode ? { mode: body.mode } : {}),
        ...(body.role ? { envelope_role: body.role } : {}),
      };
  if (userMsg) store.append(session, userMsg);

  const controller = new AbortController();
  const turn = { controller, finished: false };
  live.set(sessionId, turn);

  const finish = () => {
    turn.finished = true;
    if (live.get(sessionId) === turn) live.delete(sessionId);
    // Turn-end flush (journal surgery 2026-09-20): appends ride a
    // 250ms debounce, so the window never outlives the turn — every
    // end path runs through here AFTER its journal writes (catch
    // sites append-then-finish, never the reverse).
    try {
      store.flush(sessionId);
    } catch {}
  };

  let timer = null;
  const onTimeout = () => {
    if (turn.finished) return;
    controller.abort(new Error("turn_timeout"));
    sseEvent(res, {
      event: "error",
      code: "turn_timeout",
      message: `turn_timeout_exceeded_${body.turn_timeout}s`,
    });
    try {
      res.end();
    } catch {}
    finish();
  };
  timer = setTimeout(onTimeout, turnTimeoutMs);

  // Step-2 agentic loop (execution and/or orchestrator sweave tools
  // requested). The legacy single-shot chat path below stays
  // byte-identical for tool-less non-orchestrator turns.
  if (body.compact || needsLoop(body)) {
    await runLoopTurn(sessionId, session, body, res, turn, finish, timer, userMsg ? userMsg.id : null, sessionFresh);
    return;
  }

  // Single-shot chat path: the inline map strips tool calls (so it
  // is poison-immune), and the pre-flight history ceiling applies —
  // same budgets as the loop mappers. Sanitize first so orphan tool
  // outputs (never-completed calls) don't ride as noise text: the
  // map below flattens every surviving tool result into a user
  // message, so only surviving pairs cost context. The live prompt
  // is capped WITH history (newest-first survival keeps it; the cap
  // never drops the final message), so both flavors wire ≤401
  // messages identically.
  // A2b: single-shot turns see the same compacted history the loop
  // left (they never compact themselves: no tool loop to outgrow).
  const _base = effectiveHistory(store.historyForRun(session), session)
    .filter((m) => m.id !== userMsg.id); // appended above; re-add below in order
  _base.push({ role: "user", content: body.composed_prompt });
  const _capped = capHistory(_base, historyBudgetFor(body.context_limit, body.history_fraction));
  const _clean = sanitizeHistory(_capped.entries);
  const history = _clean.map((m) => ({
    role: m.role === "assistant" ? "assistant" : "user",
    content: m.failed ? `[previous error: ${m.error || "unknown"}]` : m.content,
  }));
  const _omitted = _base.length - _clean.length;
  if (_omitted > 0) {
    history.unshift({
      role: "user",
      content: historyTruncationNote(
        _omitted, _capped.droppedChars, _capped.droppedTurns
      ),
    });
  }

  const assistantId = newMessageId("msg");
  let output = "";
  let usage = null;
  // Single-shot thinking capture (agent parity, same as the loop):
  // reasoning persists on the journal entry for resume replay.
  let singleReasoning = "";
  // Compat-strip signal for the failure taxonomy (function scope:
  // `step` below lives inside the try block).
  let ssCompatStripped = null;
  if (resolved.flavor === "responses" || resolved.flavor === "messages") {
    // Responses + Messages flavors: same downstream events,
    // different wire. The small tail below mirrors the chat path's
    // (append + done + tokens) deliberately — restructuring the
    // chat try/catch to share it risks the timeout/abort semantics;
    // duplication is the honest trade.
    const entries = effectiveHistory(store.historyForRun(session), session)
      .filter((m) => m.id !== userMsg.id);
    entries.push({ role: "user", content: body.composed_prompt });
    const isMessages = resolved.flavor === "messages";
    const budget = historyBudgetFor(body.context_limit, body.history_fraction);
    const mappedInput = isMessages
      ? historyToMessagesInput(entries, budget)
      : historyToResponsesInput(entries, budget);
    try {
      const maxRetries = body.max_retries ?? DEFAULT_MAX_RETRIES;
      const streamOnce = isMessages
        ? () =>
            providerMessagesStream({
              baseURL: resolved.baseURL,
              key: resolved.key,
              provider: body.model.provider,
              modelId: body.model.model_id,
              modelVariant: body.model.variant,
              reasoningOptions: body.model.reasoning_options,
              anthropicAuth: resolved.anthropicAuth,
              anthropicApi: resolved.anthropicApi,
              sessionId,
              input: mappedInput,
              defs: [],
              signal: controller.signal,
              onToken: (t) => {
                sseEvent(res, { event: "token", text: t });
              },
              onReasoning: (t) => {
                singleReasoning += t;
                sseEvent(res, { event: "reasoning", text: t });
              },
            })
        : () =>
            providerResponsesStream({
              baseURL: resolved.baseURL,
              key: resolved.key,
              provider: body.model.provider,
              modelId: body.model.model_id,
              modelVariant: body.model.variant,
              reasoningOptions: body.model.reasoning_options,
              sessionId,
              input: mappedInput,
              defs: [],
              signal: controller.signal,
              onToken: (t) => {
                // Forward-only: the attempt's full text comes back as
                // step.text. Accumulating here would duplicate the prefix
                // across retries (each attempt replays from zero).
                sseEvent(res, { event: "token", text: t });
              },
              onReasoning: (t) => {
                singleReasoning += t;
                sseEvent(res, { event: "reasoning", text: t });
              },
            });
      const step = await withProviderRetry(streamOnce, {
        maxRetries,
        signal: controller.signal,
        onRetry: ({ attempt, waitMs, error }) => {
          try {
            process.stderr.write(
              `sweave-engine:${sessionId}: provider retry ${attempt} in ${waitMs}ms (${String((error && error.message) || error).slice(0, 160)})\n`
            );
          } catch {}
        },
      });
      output = step.text;
      usage = step.usage;
      if (step.reasoningCompatStripped) {
        ssCompatStripped = step.reasoningCompatStripped;
      }
    } catch (err) {
      // Terminal provider failure on the responses/messages flavor:
      // end the turn loudly HERE (failed record + error SSE + res.end),
      // never re-throw past the already-committed SSE headers — a
      // throw lands in the request catch whose sendJson(500) cannot
      // run after headers, leaving the client blocked until the
      // turn timeout (the 2026-09-14 zen-suite hang: ~30 min of
      // silence on a provider 404). Mirrors the chat branch below.
      clearTimeout(timer);
      if (turn.finished) return; // timeout/abort path already answered
      const failed = err && err.message === "turn_timeout";
      const text = `provider ${String((err && err.message) || err).slice(0, 300)}`;
      store.append(session, {
        id: assistantId,
        role: "assistant",
        content: "",
        failed: true,
        error: failed ? `turn_timeout_exceeded_${body.turn_timeout}s` : text,
        at: Date.now(),
      });
      // Append-then-finish (see finish()): the failed record is
      // journaled before the turn-end flush runs.
      finish();
      if (!(err && err.name === "AbortError") && !failed) {
        sseEvent(res, { event: "error", code: "provider_error", message: text });
      }
      try {
        res.end();
      } catch {}
      return;
    }
    clearTimeout(timer);
    if (turn.finished) return; // timeout/abort path already answered
    finish();
    store.append(session, {
      id: assistantId,
      role: "assistant",
      content: output,
      model: `${model.provider}/${model.model_id}`,
      at: Date.now(),
      ...(singleReasoning
        ? { reasoning: singleReasoning.slice(0, REASONING_MAX_CHARS) }
        : {}),
    });
    sseEvent(res, {
      event: "done",
      output,
      message_id: assistantId,
      user_message_id: userMsg.id,
      model_used: { provider: model.provider, model_id: model.model_id },
      session_fresh: sessionFresh,
      ...(ssCompatStripped ? { variant_stripped: ssCompatStripped } : {}),
    });
    sseEvent(res, {
      event: "tokens_used",
      // Turn anchor (hygiene B6): the prompt unit id for id-keyed
      // token attribution downstream.
      user_message_id: userMsg.id,
      ...(usage
        ? {
            input: usage.prompt_tokens || 0,
            output: usage.completion_tokens || 0,
            reasoning: usage.completion_tokens_details?.reasoning_tokens || 0,
            cache_read: usage.prompt_tokens_details?.cached_tokens || 0,
            cache_write: usage.prompt_tokens_details?.cache_write_tokens || 0,
            // Single-shot turn: one request, so peak context == billed.
            context_input: usage.prompt_tokens || 0,
            // Native path has no provider costing (hygiene B6):
            // null = unknown (rates estimate), never certified Free.
            cost: null,
          }
        : {
            input: 0,
            output: approxTokens(output),
            reasoning: 0,
            cache_read: 0,
            cache_write: 0,
            context_input: 0,
            cost: null,
            estimated: true,
          }),
    });
    res.end();
  } else {
  try {
    // Pre-stream retry: 429/5xx/network failures at request time wait
    // and retry inside the turn (same history, no rotation). A cut
    // MID-stream stays terminal — loud, session kept, and a user retry
    // continues the same session (the no-rotation backstop).
    const maxRetries = body.max_retries ?? DEFAULT_MAX_RETRIES;
    // The variant's request fields (src/variants.js owns their
    // meaning). Same strip-and-retry fallback as the loop's chat
    // transport (serve.js deliberately duplicates the small shape
    // instead of sharing it — see the responses branch above).
    const ssVf = variantFields({
      provider: body.model.provider,
      modelId: body.model.model_id,
      transport: "chat",
      variant: body.model.variant,
      reasoningOptions: body.model.reasoning_options,
    });
    const ssFetchChat = (withEffort) =>
      providerFetch(`${resolved.baseURL}/chat/completions`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Authorization: `Bearer ${resolved.key || "no-key"}`,
          "User-Agent": ENGINE_USER_AGENT,
          [SESSION_HEADER]: sessionId,
          ...(model.provider === "openrouter"
            ? { "HTTP-Referer": "https://github.com/sweave", "X-Title": "Sweave Engine" }
            : {}),
        },
        body: chatRequestBody(
          {
            model: body.model.model_id,
            stream: true,
            stream_options: { include_usage: true },
            ...(withEffort ? ssVf : {}),
          },
          history,
        ),
        signal: controller.signal,
      });
    const ssFetchOnce = async (withEffort) => {
      const resp = await ssFetchChat(withEffort);
      if (!resp.ok || !resp.body) {
        const text = await resp.text().catch(() => "");
        throw providerHttpError(resp.status, resp.headers, text.slice(0, 300), {
          flavor: "chat",
          path: "/chat/completions",
          modelId: model.model_id,
        });
      }
      return resp;
    };
    const retryOpts = {
      maxRetries,
      signal: controller.signal,
      onRetry: ({ attempt, waitMs, error }) => {
        try {
          process.stderr.write(
            `sweave-engine:${sessionId}: provider retry ${attempt} in ${waitMs}ms (${String((error && error.message) || error).slice(0, 160)})\n`
          );
        } catch {}
      },
    };
    let upstream;
    // Compat-strip signal (same taxonomy as the loop transports).
    let ssStripped = null;
    try {
      upstream = await withProviderRetry(() => ssFetchOnce(true), retryOpts);
    } catch (err) {
      if (
        Object.keys(ssVf).length > 0 &&
        shouldStripReasoningFeatures(err, true)
      ) {
        try {
          process.stderr.write(
            `sweave-engine:${sessionId}: reasoning_effort rejected (400); ` +
              `retrying default-effort once\n`
          );
        } catch {}
        upstream = await withProviderRetry(() => ssFetchOnce(false), retryOpts);
        ssStripped = { variant: body.model.variant, fields: Object.keys(ssVf) };
      } else {
        throw err;
      }
    }
    const reader = upstream.body.getReader();
    const decoder = new TextDecoder();
    let buf = "";
    let closed = false;
    const pump = async () => {
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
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
          const delta = obj?.choices?.[0]?.delta?.content || "";
          if (delta) {
            output += delta;
            sseEvent(res, { event: "token", text: delta });
          }
          // Thinking capture (single-shot chat path mirrors the
          // loop's providerStream): reasoning never joins output.
          // Persisted on the journal entry for resume replay (chat
          // flavor does not replay it — no standard field — but the
          // transcript and future turns on responses flavors use it).
          const rdelta = extractReasoningDelta(obj?.choices?.[0]?.delta);
          if (rdelta) {
            singleReasoning += rdelta;
            sseEvent(res, { event: "reasoning", text: rdelta });
          }
          if (obj?.usage) usage = obj.usage;
        }
        if (turn.finished) {
          try {
            await reader.cancel();
          } catch {}
          closed = true;
          break;
        }
      }
      return closed;
    };
    const abortedRemotely = await pump();
    clearTimeout(timer);
    if (turn.finished) return; // timeout/abort path already answered
    finish();
    const assistantMsg = {
      id: assistantId,
      role: "assistant",
      content: output,
      model: `${model.provider}/${model.model_id}`,
      at: Date.now(),
      ...(singleReasoning
        ? { reasoning: singleReasoning.slice(0, REASONING_MAX_CHARS) }
        : {}),
    };
    store.append(session, assistantMsg);
    sseEvent(res, {
      event: "done",
      output,
      message_id: assistantId,
      user_message_id: userMsg.id,
      model_used: { provider: model.provider, model_id: model.model_id },
      session_fresh: sessionFresh,
      ...(ssStripped ? { variant_stripped: ssStripped } : {}),
    });
    // tokens_used terminal — identical shape to the M1.9 audit anchor.
    // cost is null (unknown) until provider costing lands — a numeric
    // 0 would read as certified Free downstream (hygiene B6).
    let tokens;
    if (usage) {
      tokens = {
        input: usage.prompt_tokens || 0,
        output: usage.completion_tokens || 0,
        reasoning: usage.completion_tokens_details?.reasoning_tokens || 0,
        cache_read: usage.prompt_tokens_details?.cached_tokens || 0,
        cache_write: usage.prompt_tokens_details?.cache_write_tokens || 0,
        // Single-shot turn: one request, so peak context == billed.
        context_input: usage.prompt_tokens || 0,
        cost: null,
      };
    } else {
      tokens = {
        input: 0,
        output: approxTokens(output),
        reasoning: 0,
        cache_read: 0,
        cache_write: 0,
        context_input: 0,
        cost: null,
        estimated: true,
      };
    }
    sseEvent(res, { event: "tokens_used", ...tokens, user_message_id: userMsg.id });
    res.end();
    void abortedRemotely;
  } catch (err) {
    clearTimeout(timer);
    if (turn.finished) return;
    const failed = err && err.message === "turn_timeout";
    store.append(session, {
      id: assistantId,
      role: "assistant",
      content: "",
      failed: true,
      error: failed ? `turn_timeout_exceeded_${body.turn_timeout}s` : String((err && err.message) || err),
      at: Date.now(),
    });
    // Append-then-finish (see finish()): the failed record is
    // journaled before the turn-end flush runs.
    finish();
    if (err && err.name === "AbortError" && !failed) {
      sseEvent(res, { event: "error", code: "aborted", message: "turn aborted" });
    } else if (!failed) {
      sseEvent(res, { event: "error", code: "provider_error", message: String((err && err.message) || err).slice(0, 500) });
    }
    try {
      res.end();
    } catch {}
  }
  } // end else (chat flavor) — the responses branch above is self-contained
}

const server = createServer(async (req, res) => {
  try {
    const url = new URL(req.url || "/", "http://localhost");
    if (req.method === "GET" && url.pathname === "/health") {
      return sendJson(res, 200, {
        protocol_version: PROTOCOL_VERSION,
        name: "sweave-engine",
        version: ENGINE_VERSION,
        tools: TOOL_BASELINE,
        sweave_tools: SWEAVE_NATIVE_TOOLS,
      });
    }
    if (req.method === "POST" && url.pathname === "/run") {
      let body;
      try {
        body = await readBody(req);
      } catch (e) {
        return sendJson(res, 400, { error: "bad_request", reason: String((e && e.message) || e) });
      }
      const problem = validateRun(body);
      if (problem) return sendJson(res, 400, { error: "bad_request", reason: problem });
      if (live.has(body.session_id)) {
        return sendJson(res, 409, { error: "turn_active", reason: "session already has a live turn" });
      }
      res.writeHead(200, {
        "Content-Type": "text/event-stream",
        "Cache-Control": "no-cache",
        Connection: "keep-alive",
        [VERSION_HEADER]: PROTOCOL_VERSION,
      });
      req.on("close", () => {
        const turn = live.get(body.session_id);
        if (turn && !turn.finished) turn.controller.abort(new Error("client-closed"));
      });
      // Hang backstop (incident 2026-09-19 night: a ReferenceError
      // past committed SSE headers skipped every res.end below and
      // held the client's socket until the turn timeout — the same
      // shape as the 2026-09-14 zen-suite hang this file already
      // guards in two places). Whatever runTurn does or throws, the
      // stream always ends here; already-ended is a no-op via the
      // writableEnded guard.
      try {
        await runTurn(body.session_id, body, res);
      } finally {
        try {
          if (!res.writableEnded) res.end();
        } catch {}
      }
      return;
    }
    if (req.method === "POST" && url.pathname === "/variants") {
      // Which variant names each model offers through this engine
      // (protocol v6). Read-only, never touches a credential: the
      // transport comes from flavorFor, the meaning from variants.js.
      let body;
      try {
        body = await readBody(req);
      } catch (e) {
        return sendJson(res, 400, { error: "bad_request", reason: String((e && e.message) || e) });
      }
      const models = body && body.models;
      if (!Array.isArray(models) || !models.every((m) => m && typeof m.provider === "string" && typeof m.model_id === "string")) {
        return sendJson(res, 400, { error: "bad_request", reason: "bad:models (must be a list of {provider, model_id})" });
      }
      const variants = {};
      for (const m of models) {
        const f = flavorFor(m.provider, m.model_id);
        variants[`${m.provider}/${m.model_id}`] = f.ok
          ? offeredVariants({
              provider: m.provider,
              modelId: m.model_id,
              transport: f.flavor,
              reasoningOptions: Array.isArray(m.reasoning_options) ? m.reasoning_options : [],
            })
          : [];
      }
      return sendJson(res, 200, { variants });
    }
    if (req.method === "POST" && url.pathname === "/abort") {
      let body;
      try {
        body = await readBody(req);
      } catch (e) {
        return sendJson(res, 400, { error: "bad_request", reason: String((e && e.message) || e) });
      }
      if (!body.session_id) return sendJson(res, 400, { error: "bad_request", reason: "missing:session_id" });
      const turn = live.get(body.session_id);
      if (!turn || turn.finished) {
        return sendJson(res, 409, { error: "no_live_turn", reason: "session has no live turn" });
      }
      turn.controller.abort(new Error("user-abort"));
      // Reap wait (user ruling: no unconfirmed state — a stop is
      // acknowledged or the turn was never live, never limbo). The
      // abort signal is delivered synchronously above and the loop
      // cannot start new work past it (every gate is abort-aware;
      // tools settle explicitly; provider calls carry the signal),
      // so acknowledged means delivered + unwinding. The wait below
      // (10s — covers the <=2s-granularity abort-aware sleeps) is
      // hygiene for a clean stream close; a stderr line marks the
      // wedged-I/O case without inventing a third outcome.
      const deadline = Date.now() + 10000;
      while (!turn.finished && Date.now() < deadline) {
        await new Promise((r) => setTimeout(r, 50));
      }
      if (!turn.finished) {
        try {
          process.stderr.write(
            `sweave-engine:${body.session_id}: abort delivered but turn still unwinding after 10s\n`
          );
        } catch {}
      }
      return sendJson(res, 200, { outcome: "acknowledged", session_id: body.session_id });
    }
    if (req.method === "POST" && url.pathname === "/revert") {
      let body;
      try {
        body = await readBody(req);
      } catch (e) {
        return sendJson(res, 400, { error: "bad_request", reason: String((e && e.message) || e) });
      }
      if (!body.session_id) return sendJson(res, 400, { error: "bad_request", reason: "missing:session_id" });
      // Rewrite mode (no-rotation invariant): `before_message` drops
      // the named message itself too — the old prompt must not survive
      // alongside its replacement. Plain `to_message` keeps opencode
      // pointer semantics (keep named, drop after).
      const target = body.before_message || body.to_message;
      if (!target) return sendJson(res, 400, { error: "bad_request", reason: "missing:to_message" });
      const session = store.get(body.session_id);
      if (!session) return sendJson(res, 404, { error: "unknown_session", reason: body.session_id });
      if (live.has(body.session_id)) {
        return sendJson(res, 409, { error: "turn_active", reason: "cannot revert mid-turn" });
      }
      if (!session.messages.some((m) => m.id === target)) {
        return sendJson(res, 400, { error: "unknown_message", reason: target });
      }
      session.revert = { to_message: target, exclusive: Boolean(body.before_message), at: Date.now() };
      store.save(body.session_id);
      return sendJson(res, 200, { ok: true, to_message: target });
    }
    return sendJson(res, 404, { error: "not_found", reason: url.pathname });
  } catch (e) {
    try {
      sendJson(res, 500, { error: "internal", reason: String((e && e.message) || e) });
    } catch {}
  }
});

const listenPort = parseInt(arg("--port", "0"), 10) || 0;
server.listen(listenPort, "127.0.0.1", () => {
  const addr = server.address();
  const port = typeof addr === "object" && addr ? addr.port : listenPort;
  // Port discovery line on stdout (logs go to stderr) — mirrors the
  // opencode log-file discovery pattern, minus the log scraping.
  process.stdout.write(`SWEAVE_ENGINE_PORT=${port}\n`);
});
server.on("error", (e) => {
  process.stderr.write(`sweave-engine: listen failed: ${(e && e.message) || e}\n`);
  process.exit(1);
});
