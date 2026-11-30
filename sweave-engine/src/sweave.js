// Native Sweave-tool calls (step 2). Same HTTP surface the MCP
// server uses (SWEAVE_HOST/PORT + X-Sweave-MCP-Token from
// SWEAVE_MCP_TOKEN or ~/.sweave/mcp_token) with IDENTICAL contract
// strings (queued:/rejected:/escalated:) — no MCP hop, no
// sweave_ prefix mangling. Deltas from the MCP transport are
// documented per call: ask_human BLOCKS inside the tool call (the
// engine owns the wait the ChatLoop owns on the opencode path) and
// returns the human's answer as the tool result. Concurrent tools
// Step 3: a JOINED defer (blocking true, resolved server-side)
// blocks the same way — its tool result IS the child's result
// (done:/failed:/timeout:); the MCP/opencode path still returns
// queued: and is unchanged.
//
// Result prefixes this file can return (the drift guard
// tests/test_engine_context.py::_EXPECTED_RESULT_PREFIXES pins them
// against the sweave-harness skill):
//   defer (joined)   -> done: | failed: | timeout: | rejected: | error:
//   defer (queued)   -> queued: | rejected: | error:
//   hand_off         -> queued: | escalated: | rejected: | error:
//   report_back      -> reported: | rejected: | error:
//   ask_human        -> Human answer: | Human answers: |
//                       Question <status> — proceed with best judgment.
//   escalate         -> escalated: | rejected: | error:
//   verdict          -> verdict: | rejected: | error:
//   list_specialists -> plain text lines | (no specialists available)
//
// Join-settled statuses mirror JOIN_SETTLED_STATUSES
// (sweave/runtime/delegation_store.py — the ONE settled rule's
// owner; zero-dep Node cannot import it, this is the named
// projection): { done, failed, review }.

import { readFileSync, existsSync } from "node:fs";
import { join } from "node:path";
import { homedir } from "node:os";

export function sweaveApiBase() {
  if (process.env.SWEAVE_API_URL) return process.env.SWEAVE_API_URL.replace(/\/$/, "");
  const host = process.env.SWEAVE_HOST || "127.0.0.1";
  const port = process.env.SWEAVE_PORT || "8100";
  return `http://${host}:${port}`;
}

export function sweaveToken() {
  if (process.env.SWEAVE_MCP_TOKEN) return process.env.SWEAVE_MCP_TOKEN;
  try {
    const p = join(homedir(), ".sweave", "mcp_token");
    if (existsSync(p)) return readFileSync(p, "utf8").trim();
  } catch {}
  return null;
}

async function post(path, body, signal) {
  const token = sweaveToken();
  const resp = await fetch(`${sweaveApiBase()}${path}`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      ...(token ? { "X-Sweave-MCP-Token": token } : {}),
    },
    body: JSON.stringify(body),
    ...(signal ? { signal } : {}),
  });
  const text = await resp.text();
  let data = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {}
  if (!resp.ok) {
    const detail = (data && (data.detail || data.message)) || text || `HTTP ${resp.status}`;
    const err = new Error(String(detail).slice(0, 500));
    err.status = resp.status;
    throw err;
  }
  return data || {};
}

async function get(path, signal) {
  const token = sweaveToken();
  const resp = await fetch(`${sweaveApiBase()}${path}`, {
    headers: { ...(token ? { "X-Sweave-MCP-Token": token } : {}) },
    ...(signal ? { signal } : {}),
  });
  const text = await resp.text();
  let data = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {}
  if (!resp.ok) {
    const detail = (data && (data.detail || data.message)) || text || `HTTP ${resp.status}`;
    // .status rides so callers can distinguish a 404 (child vanished:
    // do not spin) from a transient GET failure (poll again).
    const err = new Error(String(detail).slice(0, 500));
    err.status = resp.status;
    throw err;
  }
  return data || {};
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

export const SWEAVE_TOOL_DEFS = [
  {
    name: "defer",
    description:
      "Hand implementation work to a specialist. Keyed on what the call returns: `done:`/`failed:` = the child's result is in hand (blocking true resolved the join) — continue; `queued:` = accepted, end your turn and the follow-up turn delivers it; `timeout:` = still running, it lands in the Children lane — do not re-defer. Never poll (re-deferring or re-reading delegation state files). Optional `review`: false skips the automatic reviewer for the child (it still lands in review for the human to promote) and requires `review_reason`.",
    parameters: {
      type: "object",
      properties: {
        target: { type: "string" },
        task: { type: "string" },
        reason: { type: "string" },
        estimate: { type: "object" },
        blocking: {
          type: "boolean",
          description:
            "true = joins this turn: if `defer` returns `done:`/`failed:` the result is in hand, continue; if it returns `queued:` end your turn and the follow-up turn delivers it. false = fire-and-forget into the Children lane (always `queued:`). Never poll (re-deferring or re-reading delegation state files).",
        },
        review: {
          type: "boolean",
          description:
            "Review choice. true = a reviewer may start as today; false = no automatic reviewer (the task still lands in review for the human to promote) — requires review_reason. Omitted = reviewed as today.",
        },
        review_reason: {
          type: "string",
          description:
            "Why the reviewer is skipped (required when review is false, at most 2000 chars).",
        },
      },
      required: ["target", "task"],
    },
  },
  {
    name: "list_specialists",
    description: "List available specialists (name -- description).",
    parameters: { type: "object", properties: {} },
  },
  {
    name: "ask_human",
    description:
      "Ask the human a blocking question (waits for the answer). Single: pass question (+ options). Batch: pass questions: [{question, options?}] (max 5) to ask several at once — one card, every question answered before the turn continues. Either question or questions is required.",
    parameters: {
      type: "object",
      properties: {
        question: { type: "string" },
        options: { type: "array", items: { type: "string" } },
        questions: {
          type: "array",
          maxItems: 5,
          items: {
            type: "object",
            properties: {
              question: { type: "string" },
              options: { type: "array", items: { type: "string" } },
            },
            required: ["question"],
          },
          description:
            "Optional batch form (max 5). Wins over question/options; the human answers every question before the turn proceeds.",
        },
      },
    },
  },
  {
    name: "escalate",
    description: "Send a non-blocking notice to the orchestrator.",
    parameters: {
      type: "object",
      properties: { message: { type: "string" } },
      required: ["message"],
    },
  },
];

/** Role gate (structural, never a deny-list): specialists reach only escalate. */
// Session handoff (orchestrator-only). report_back is offered only on a
// turn whose run request carries handoff_id: the session was started by
// a handoff and owes its origin exactly one report.
export const HANDOFF_TOOL_DEFS = [
  {
    name: "hand_off",
    description: "Start a NEW session for a separate stream of work you will not wait on (defer is for work this turn needs). Returns `queued: <id> session <sid>`, `escalated:` (the human must approve) or `rejected: <reason>`. Its report arrives in a later turn.",
    parameters: {
      type: "object",
      properties: {
        brief: { type: "string", description: "Everything the new session needs; it has no other context." },
        title: { type: "string", description: "Short session name." },
        reason: { type: "string", description: "Why a separate session (shown to the human)." },
      },
      required: ["brief", "reason"],
    },
  },
];

export const REPORT_BACK_TOOL_DEF = {
  name: "report_back",
  description: "Send this handed-off session's ONE report to the session that handed off. Call it when the brief is done (completed), partly done (partial) or impossible (abandoned).",
  parameters: {
    type: "object",
    properties: {
      status: { type: "string", enum: ["completed", "partial", "abandoned"] },
      summary: { type: "string", description: "What happened, at most 2000 chars." },
      outcomes: { type: "array", items: { type: "string" } },
      artifacts: {
        type: "array",
        items: {
          type: "object",
          properties: {
            kind: { type: "string", enum: ["branch", "pr", "file", "delegation"] },
            ref: { type: "string" },
          },
          required: ["kind", "ref"],
        },
      },
      open_questions: { type: "array", items: { type: "string" } },
    },
    required: ["status", "summary"],
  },
};

// The reviewer's verdict (slash-commands run 2 finding 1). Offered only
// on a run whose request carries review_target: a reviewer started on
// a finished task. The server derives the judged record from the
// caller's own record; review_target only decides the offer.
export const VERDICT_TOOL_DEF = {
  name: "verdict",
  description:
    "File your review decision on the finished task you were started to review. approve, or request_changes with the blocking findings as comments (that starts the fix round). Call it once, at the end. Returns `verdict:` or `rejected: <reason>`.",
  parameters: {
    type: "object",
    properties: {
      decision: { type: "string", enum: ["approve", "request_changes"] },
      comments: { type: "string", description: "The findings: blocking first, with file references. Required for request_changes." },
      confidence: { type: "number", description: "0 to 1, optional." },
    },
    required: ["decision"],
  },
};

/**
 * Every Sweave tool name the engine can offer, derived from the
 * definitions above so it cannot drift from them. The loop's
 * offered-set gate routes a call by this set (Sweave tool vs exec
 * tool); before 2026-11-30 the loop kept its own hand list, which
 * lacked `verdict`, so a reviewer's verdict was rejected as an unknown
 * tool while the same message listed it as offered (dogfood run 3).
 */
export const SWEAVE_TOOL_NAMES = new Set(
  [...SWEAVE_TOOL_DEFS, ...HANDOFF_TOOL_DEFS, REPORT_BACK_TOOL_DEF, VERDICT_TOOL_DEF].map((d) => d.name),
);

export function sweaveToolsFor(role, { handoffId = null, reviewTarget = null } = {}) {
  if (role !== "orchestrator") {
    const defs = SWEAVE_TOOL_DEFS.filter((t) => t.name === "escalate");
    if (typeof reviewTarget === "string" && reviewTarget) defs.push(VERDICT_TOOL_DEF);
    return defs;
  }
  // No escalate: from the orchestrator it would be a notice to itself.
  const defs = [...SWEAVE_TOOL_DEFS.filter((t) => t.name !== "escalate"), ...HANDOFF_TOOL_DEFS];
  if (typeof handoffId === "string" && handoffId) defs.push(REPORT_BACK_TOOL_DEF);
  return defs;
}

function noIdentity() {
  return {
    ok: false,
    text: "rejected: no delegation identity on this turn (runtime wiring — end your turn and report it; do not invent an id)",
  };
}

// The server answers with one contract line; only queued:/escalated:/reported: are ok.
async function postHandoff(path, body, runCtx) {
  try {
    const data = await post(path, body, runCtx.signal);
    const text = String(data.text || "error: empty response");
    const ok = ["queued:", "escalated:", "reported:"].some((p) => text.startsWith(p));
    return { ok, text };
  } catch (e) {
    rethrowAbort(e);
    return { ok: false, text: `error: ${e}` };
  }
}

export async function callHandOff(args, runCtx) {
  const a = args || {};
  if (typeof a.brief !== "string" || !a.brief.trim()) {
    return { ok: false, text: "rejected: 'brief' is required and must be a non-empty string" };
  }
  const caller = runCtx.delegationId;
  if (!caller) return noIdentity();
  return postHandoff("/api/mcp/handoffs", {
    brief: a.brief.trim(),
    title: typeof a.title === "string" ? a.title : null,
    reason: String(a.reason || ""),
    caller_delegation_id: caller.trim(),
  }, runCtx);
}

export async function callReportBack(args, runCtx) {
  const a = args || {};
  const caller = runCtx.delegationId;
  if (!caller) return noIdentity();
  return postHandoff("/api/mcp/handoffs/report", {
    status: a.status,
    summary: a.summary,
    outcomes: a.outcomes || [],
    artifacts: a.artifacts || [],
    open_questions: a.open_questions || [],
    caller_delegation_id: caller.trim(),
  }, runCtx);
}

function rejectedPrefix(msg) {
  const low = msg.toLowerCase();
  return low.includes("loop detected") || low.includes("depth") || low.includes("budget");
}

// Abort control signals always propagate: sweave-tool catches must
// rethrow them via rethrowAbort, or a turn stop during defer/list/
// ask/escalate degrades into "turn won't stop" (the loop keeps
// billing calls after abort).
function rethrowAbort(e) {
  if (e && (e.code === "aborted" || e.name === "AbortError")) throw e;
}

// Join-settled statuses: the named projection of JOIN_SETTLED_STATUSES
// (sweave/runtime/delegation_store.py — the owner; see header comment).
const JOIN_SETTLED = new Set(["done", "failed", "review"]);

// Poll cadence for the joined-defer wait (the waitEscalation pattern).
const DEFER_POLL_MS = 2000;

// Deadline slide per poll while the child holds a PENDING escalation
// (the mirror of ChatLoop._wait_for_children's slide — a joined child
// awaiting a human answer must not be abandoned at the deadline).
const DEFER_SLIDE_MS = 2000;

/**
 * Wait for one joined child to settle. Abort-aware (isAborted +
 * signal, rethrowAbort on AbortError), bounded by the turn's own
 * deadline (turnDeadlineMs — the turn's turn_timeout; no second
 * number), sliding while the child has a pending escalation.
 *
 * Returns the settled record, or null on deadline expiry (the child
 * keeps running; the ChatLoop's join still delivers it). A 404 GET
 * (child vanished) throws the tagged error — the caller maps it to
 * `error:`, never a spin.
 */
async function waitDeferJoin(childId, runCtx) {
  // Local deadline: runCtx is shared by every call of the turn (the
  // loop builds one sweaveCtx), so the slide never mutates it.
  let deadline = runCtx.turnDeadlineMs;
  const nowMs = typeof runCtx.now === "function" ? runCtx.now : Date.now;
  for (;;) {
    if (runCtx.isAborted()) throw Object.assign(new Error("aborted"), { code: "aborted" });
    if (runCtx.signal && runCtx.signal.aborted) {
      throw Object.assign(new Error("aborted"), { code: "aborted" });
    }
    await sleep(DEFER_POLL_MS);
    let rec = null;
    try {
      rec = await get(`/api/delegations/${encodeURIComponent(childId)}`, runCtx.signal);
    } catch (e) {
      rethrowAbort(e);
      if (e && e.status === 404) throw e; // child vanished: do not spin
      continue; // transient GET failure: poll again
    }
    if (rec && JOIN_SETTLED.has(rec.status)) return rec;
    // Deadline check happens AFTER the poll so a child that settled
    // in the same slice is never timed out of its own result.
    if (deadline != null) {
      let held = false;
      try {
        const esc = await get(
          `/api/delegations/${encodeURIComponent(childId)}/escalation`,
          runCtx.signal,
        );
        held = Boolean(esc && esc.status === "pending");
      } catch (e) {
        rethrowAbort(e);
        held = false; // no escalation record (404) = no hold
      }
      if (held) {
        deadline += DEFER_SLIDE_MS;
      } else if (nowMs() >= deadline) {
        return null;
      }
    }
  }
}

export async function callDefer(args, runCtx) {
  const a = args || {};
  const target = a.target;
  const task = a.task;
  if (typeof target !== "string" || !target.trim()) {
    return { ok: false, text: "rejected: 'target' is required and must be a non-empty string" };
  }
  if (typeof task !== "string" || !task.trim()) {
    return { ok: false, text: "rejected: 'task' is required and must be a non-empty string" };
  }
  const caller = runCtx.delegationId;
  if (!caller) {
    return {
      ok: false,
      text: "rejected: no delegation identity on this turn (runtime wiring — end your turn and report it; do not invent an id)",
    };
  }
  if (a.estimate !== undefined && (typeof a.estimate !== "object" || a.estimate === null)) {
    return {
      ok: false,
      text: "rejected: 'estimate' must be an object like {tokens: 1000, seconds: 60} when present",
    };
  }
  if (a.blocking !== undefined && typeof a.blocking !== "boolean") {
    return {
      ok: false,
      text: "rejected: 'blocking' must be a boolean when present (true = join the synthesis wait-set, false/absent = fire-and-forget)",
    };
  }
  // Review choice (v20, 2026-12-01): the strings below are IDENTICAL
  // to the MCP server's (_defer in sweave/mcp/__init__.py) — contract
  // parity, the ask_human batch discipline. JSON null reads as ABSENT
  // on both mirrors (patch 2026-12-01): MCP's args.get() maps null to
  // None; these nullish (!= null) checks match that lenient reading,
  // so "review": null cannot fork the accept/reject decision between
  // the two defer surfaces.
  if (a.review != null && typeof a.review !== "boolean") {
    return {
      ok: false,
      text: "rejected: 'review' must be a boolean when present (true = reviewer starts as today, false = no automatic reviewer; omitted = reviewed as today)",
    };
  }
  if (a.review_reason != null && typeof a.review_reason !== "string") {
    return {
      ok: false,
      text: "rejected: 'review_reason' must be a string when present",
    };
  }
  if (a.review_reason != null && a.review == null) {
    return {
      ok: false,
      text: "rejected: 'review_reason' is only valid when 'review' is stated (pass review: true or review: false)",
    };
  }
  if (a.review === false && !(a.review_reason && a.review_reason.trim())) {
    return {
      ok: false,
      text: "rejected: 'review_reason' is required when review is false",
    };
  }
  if (a.review_reason != null && a.review_reason.length > 2000) {
    return {
      ok: false,
      text: "rejected: 'review_reason' must be at most 2000 characters when present",
    };
  }
  const body = { task, agent: target, parent_task_id: caller };
  if (a.reason) body.reason = a.reason;
  if (a.estimate !== undefined) body.estimate = a.estimate;
  if (a.blocking !== undefined) body.blocking = a.blocking;
  if (a.review != null) {
    body.review = a.review;
    if (a.review_reason != null) body.review_reason = a.review_reason;
  }
  let childId = "?";
  try {
    const data = await post("/api/v2/tasks", body, runCtx.signal);
    childId = data.delegation_id || "?";
    // The submit response carries the RESOLVED blocking (one owner:
    // resolve_blocking; the response is the projection) — the engine
    // never re-derives the default.
    if (!data.blocking) {
      return { ok: true, text: `queued: ${childId} (target=${target})` };
    }
  } catch (e) {
    rethrowAbort(e);
    const msg = e.message || String(e);
    if (rejectedPrefix(msg)) return { ok: false, text: `rejected: ${msg}` };
    return { ok: false, text: `error: ${msg}` };
  }
  // Joined: the turn waits inside this call (the ask_human pattern).
  // `done:`/`failed:`/`timeout:` are ok:true — they are outcomes of a
  // successful call, like `queued:`; only `rejected:`/`error:` are
  // ok:false, so a long child never feeds the no-progress streak.
  try {
    const rec = await waitDeferJoin(childId, runCtx);
    if (rec === null) {
      // Deadline expiry: do NOT mark it joined — the ChatLoop's join
      // still delivers the result via the follow-up synthesis turn.
      return {
        ok: true,
        text: `timeout: ${childId} still running — it lands in the Children lane; do not re-defer`,
      };
    }
    // Best-effort receipt (Step 2's endpoint is the ONE writer of
    // joined_in_turn_at): a refusal or race must not lose the
    // in-hand result — the ChatLoop then still joins it (or its
    // exclusion is merely skipped once). One writer of the field
    // stays the endpoint.
    try {
      await post(`/api/delegations/${encodeURIComponent(childId)}/joined`, {
        caller_task_id: caller,
      }, runCtx.signal);
    } catch {
      // receipt is an optimization, not the result
    }
    if (rec.status === "failed") {
      return { ok: true, text: `failed: ${childId} (target=${target})\n${rec.error || "(no error)"}` };
    }
    // done or review: the output rides (review spelled out — a
    // review child waits on the human, not on the orchestrator).
    // NO cap on the child's output (ruling 2): engine history
    // management (capHistory) owns context size.
    return {
      ok: true,
      text: `done: ${childId} (target=${target}, status=${rec.status})\n${rec.output || "(no output)"}`,
    };
  } catch (e) {
    rethrowAbort(e);
    return { ok: false, text: `error: ${e.status === 404 ? `delegation '${childId}' not found (child vanished mid-wait)` : e.message || String(e)}` };
  }
}

export async function callListSpecialists() {
  try {
    const data = await get("/api/mcp/specialists");
    const specialists = data.specialists || [];
    if (!specialists.length) return { ok: true, text: "(no specialists available)" };
    return {
      ok: true,
      text: specialists
        .map((s) => `${s.name} -- ${(s.description || "").trim() || "(no description)"}`)
        .join("\n"),
    };
  } catch (e) {
    rethrowAbort(e);
    return { ok: false, text: `error: ${e.name || "Error"}: ${e.message}` };
  }
}
// Identity of an escalation record, as the waiter sees it over the
// GET projection. The store's canonical key is metadata.requestID;
// loop.js sends metadata.requestId. Both spellings are accepted so a
// record created by either caller still identifies itself.
export function escalationRequestId(rec) {
  if (!rec || typeof rec !== "object") return null;
  const meta = rec.metadata;
  if (!meta || typeof meta !== "object") return null;
  const id = meta.requestID || meta.requestId;
  return id ? String(id) : null;
}

/**
 * Wait for one escalation to settle, optionally pinned to an ask id.
 *
 * When ``requestId`` is set, ONLY a record carrying that id can ever
 * settle the wait. A record that is not this ask (another writer took
 * the one-record-per-delegation slot) is skipped and the wait
 * continues -- crucially, a record with NO id does NOT count as ours:
 * absence of evidence is not identity, and treating it as such is what
 * let a stranger's answer unblock a gated tool call (the engine
 * cross-talk this pinning closes). The caller therefore blocks rather
 * than grants on a slot it can no longer attribute.
 */
export async function waitEscalation(delegationId, isAborted, signal, requestId) {
  for (;;) {
    if (isAborted()) throw Object.assign(new Error("aborted"), { code: "aborted" });
    if (signal && signal.aborted) throw Object.assign(new Error("aborted"), { code: "aborted" });
    await sleep(2000);
    let rec = null;
    try {
      rec = await get(`/api/delegations/${encodeURIComponent(delegationId)}/escalation`, signal);
    } catch (e) {
      if (e && e.code === "aborted") throw e;
      if (signal && signal.aborted) throw Object.assign(new Error("aborted"), { code: "aborted" });
      continue;
    }
    if (requestId) {
      const recId = escalationRequestId(rec);
      if (recId !== String(requestId)) continue;
    }
    const status = rec && rec.status;
    if (status && status !== "pending") return rec;
  }
}

export async function callAskHuman(args, runCtx) {
  const a = args || {};
  // Batch validation (TOOL_CARDS step 3): questions[] <=5 wins over
  // the legacy question/options pair; rejected strings are IDENTICAL
  // to the MCP _ask_human (contract parity).
  let questions = null;
  if (a.questions !== undefined) {
    if (!Array.isArray(a.questions) || a.questions.length === 0) {
      return {
        ok: false,
        text:
          "rejected: 'questions' must be a non-empty list of {question, options?} objects when provided",
      };
    }
    if (a.questions.length > 5) {
      return {
        ok: false,
        text:
          "rejected: at most 5 questions per ask_human call (batch cap; split into multiple asks)",
      };
    }
    for (const item of a.questions) {
      if (
        !item ||
        typeof item !== "object" ||
        typeof item.question !== "string" ||
        !item.question.trim()
      ) {
        return {
          ok: false,
          text:
            "rejected: every 'questions' entry needs a non-empty 'question' string",
        };
      }
      if (
        item.options !== undefined &&
        item.options !== null &&
        (!Array.isArray(item.options) || !item.options.every((o) => typeof o === "string"))
      ) {
        return {
          ok: false,
          text:
            "rejected: every 'questions' entry 'options' must be a list of strings when provided",
        };
      }
    }
    questions = a.questions;
  }
  if (typeof a.question !== "string" || !a.question.trim()) {
    if (!questions) {
      return { ok: false, text: "rejected: 'question' is required and must be a non-empty string" };
    }
    a.question = ""; // batch present: questions[] wins
  }
  if (a.options !== undefined && (!Array.isArray(a.options) || !a.options.every((o) => typeof o === "string"))) {
    return { ok: false, text: "rejected: 'options' must be a list of strings when provided" };
  }
  const caller = runCtx.delegationId;
  if (!caller) {
    return {
      ok: false,
      text: "rejected: no delegation identity on this turn (runtime wiring — end your turn and report it; do not invent an id)",
    };
  }
  const body = { question: a.question, caller_delegation_id: caller, kind: "question", audience: "human" };
  if (a.options) body.options = [...a.options];
  if (questions) {
    body.questions = questions.map((item) => {
      const q = { question: item.question };
      if (item.options) q.options = [...item.options];
      return q;
    });
  }
  let escalationId = "?";
  try {
    const data = await post(`/api/delegations/${encodeURIComponent(caller)}/escalate`, body, runCtx.signal);
    escalationId = data.escalation_id || "?";
  } catch (e) {
    rethrowAbort(e);
    return { ok: false, text: `error: ${e.message}` };
  }
  // BLOCK inside the call (the engine owns the ChatLoop's hold-open
  // here): no timeout per the M1.11 ruling; abort-aware.
  try {
    const rec = await waitEscalation(caller, runCtx.isAborted, runCtx.signal);
    if (rec.status === "answered") {
      // Batch: quote every Q/A pair (one line per question) so the
      // synthesis turn sees each answer; legacy 1-elem stays the
      // bare-answer line ("1) " prefix only on multi-question rows).
      const qs = Array.isArray(rec.questions) ? rec.questions : null;
      const answers = Array.isArray(rec.answers) ? rec.answers : null;
      if (qs && qs.length > 1 && answers && answers.length) {
        const lines = qs.map(
          (q, i) => `${i + 1}) Q: ${q.question} A: ${answers[i] || "(empty)"}`
        );
        return { ok: true, text: `Human answers:\n${lines.join("\n")}` };
      }
      return { ok: true, text: `Human answer: ${rec.response || "(empty)"}` };
    }
    return { ok: true, text: `Question ${rec.status} — proceed with best judgment.` };
  } catch (e) {
    rethrowAbort(e);
    return { ok: false, text: `error: ${e.message}` };
  }
}

export async function callEscalate(args, runCtx) {
  const a = args || {};
  if (typeof a.message !== "string" || !a.message.trim()) {
    return { ok: false, text: "rejected: 'message' is required and must be a non-empty string" };
  }
  const caller = runCtx.delegationId;
  if (!caller) {
    return {
      ok: false,
      text: "rejected: no delegation identity on this turn (runtime wiring — end your turn and report it; do not invent an id)",
    };
  }
  const body = {
    question: a.message.trim(),
    caller_delegation_id: caller.trim(),
    kind: "escalation",
    audience: "orchestrator",
  };
  try {
    const data = await post(`/api/delegations/${encodeURIComponent(caller.trim())}/escalate`, body, runCtx.signal);
    return {
      ok: true,
      text: `escalated: ${data.escalation_id || "?"} (to orchestrator; your turn continues — state the block in your summary too)`,
    };
  } catch (e) {
    rethrowAbort(e);
    return { ok: false, text: `error: ${e}` };
  }
}

export async function callVerdict(args, runCtx) {
  const a = args || {};
  const caller = runCtx.delegationId;
  if (!caller) return noIdentity();
  const body = {
    caller_delegation_id: caller.trim(),
    decision: a.decision,
    comments: typeof a.comments === "string" ? a.comments : "",
  };
  if (typeof a.confidence === "number") body.confidence = a.confidence;
  try {
    const data = await post("/api/mcp/verdict", body, runCtx.signal);
    const text = String(data.text || "error: empty response");
    return { ok: text.startsWith("verdict:"), text };
  } catch (e) {
    rethrowAbort(e);
    return { ok: false, text: `error: ${e}` };
  }
}

/**
 * Permission ask round-trip: POST /api/engine/permission (create only,
 * returns the live escalation immediately) then poll
 * GET /api/delegations/{id}/escalation for the answer — the same
 * shape as ask_human's waitEscalation. NEVER a held-open POST: the
 * server waits indefinitely by design, and a socket held open for
 * minutes dies on the client's own idle timeout (undici ~300s;
 * incident 2026-09-16: a 5-minute-unnoticed question killed the
 * whole turn as provider_error while the server kept waiting).
 * Abort-aware: a turn stop settles the wait immediately (the server
 * side resolves the escalation as skipped via the cancel path, so no
 * orphaned question survives either).
 */
export async function callEnginePermission({ delegationId, question, options, metadata }, isAborted, signal) {
  const aborted = new Promise((_, reject) => {
    if (!signal) return;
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
  const created = await Promise.race([
    post("/api/engine/permission", {
      delegation_id: delegationId,
      question,
      options: options || ["allow once", "always allow", "deny"],
      metadata: metadata || {},
      wait: false,
    }, signal),
    aborted,
  ]);
  void isAborted;
  // A settled-on-create record (e.g. an already-answered reuse) maps
  // directly; otherwise the answer arrives via polling. Raw human
  // answers ("allow once"/"always allow"/"deny") flow through —
  // the loop's mapPermissionResponse maps them, same as before.
  if (created && created.status && created.status !== "pending") {
    return created.response || "reject";
  }
  // A refused claim (slot_occupied / unreadable store) is an ERROR, not
  // a pending ask: there is no record for us to wait on, so waiting
  // would hang the turn forever. Fail the tool closed instead.
  if (created && created.status === "error") return "reject";
  // Poll keyed on THIS ask's requestID (carried in metadata at the
  // create). waitEscalation ignores a record belonging to another ask,
  // so a stranger's answer can never unblock this gate.
  const rec = await waitEscalation(
    delegationId,
    isAborted,
    signal,
    (metadata && (metadata.requestId || metadata.requestID)) || null
  );
  if (!rec || rec.status !== "answered") return "reject";
  // An empty response still means a real answer, and mapPermissionResponse
  // maps "" to "once"; an UNANSWERED record never reaches here (the
  // branch above already returned), so this is not a fail-open.
  return rec.response || "once";
}

/**
 * The pre-call spend check (protocol v5): POST /api/engine/spend-gate,
 * never held open — the caller re-calls on `wait`. A transport or HTTP
 * failure is retried `retries` times `retryMs` apart, then THROWS
 * (the loop turns that into spend_gate_unreachable: fail closed).
 * Owner of the verdict: sweave/spend/gate.py; this only transports it.
 */
export async function callSpendGate({ delegationId, atStart }, { signal, retries = 3, retryMs = 1000 } = {}) {
  let lastErr = null;
  for (let attempt = 0; attempt <= retries; attempt += 1) {
    if (attempt > 0) await sleep(retryMs);
    if (signal && signal.aborted) throw Object.assign(new Error("aborted"), { code: "aborted" });
    try {
      const v = await post("/api/engine/spend-gate", { delegation_id: delegationId, at_start: !!atStart }, signal);
      if (v && (v.verdict === "go" || v.verdict === "wait" || v.verdict === "halt")) return v;
      lastErr = new Error("spend gate returned no verdict");
    } catch (e) {
      if (e && (e.code === "aborted" || e.name === "AbortError")) throw e;
      lastErr = e;
    }
  }
  throw lastErr || new Error("spend gate unreachable");
}

export async function callSweaveTool(name, args, runCtx) {
  switch (name) {
    case "defer":
      return callDefer(args, runCtx);
    case "list_specialists":
      return callListSpecialists();
    case "ask_human":
      return callAskHuman(args, runCtx);
    case "escalate":
      return callEscalate(args, runCtx);
    case "hand_off":
      return callHandOff(args, runCtx);
    case "report_back":
      return callReportBack(args, runCtx);
    case "verdict":
      return callVerdict(args, runCtx);
    default:
      return { ok: false, text: `rejected: unknown sweave tool: ${name}` };
  }
}
