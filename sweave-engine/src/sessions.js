// Durable engine session store (ruling 3: restarts without dropping
// sessions). One JSON file per session under `<dataDir>/sessions/`
// (journal surgery 2026-09-20: the old single `sessions.json` grew to
// 22MB and was rewritten synchronously on EVERY append — every tool
// call of every iteration blocked the whole sidecar on a 22MB sync
// write). Sessions load lazily (boot indexes ids only) and appends
// flush debounced (250ms); `ensure` still persists immediately (the
// harness binding depends on it) and every turn end flushes the
// turn's own session (async since 2026-11-22: writing every loaded
// session synchronously at each turn end froze all of them, see
// bench/load.mjs). A legacy single-file journal is imported once on
// first boot (non-empty sessions only — 116 zero-msg dead entries
// stayed behind in the live 22MB file) and renamed
// `sessions.json.migrated`. History entries carry engine message ids
// (msg_*) so POST /revert can name its target.
//
// Pointer semantics (opencode parity): revert records
// { to_message } — the listing still returns everything, and the NEXT
// /run builds history truncated after to_message (the prompt replaces
// the reverted tail).

import { readFileSync, writeFileSync, mkdirSync, existsSync, renameSync, readdirSync, unlinkSync } from "node:fs";
import { writeFile, rename, unlink } from "node:fs/promises";
import { join } from "node:path";

let counter = 0;
let tmpCounter = 0;

export function newMessageId(prefix) {
  counter += 1;
  return `${prefix}_${Date.now().toString(36)}_${counter}`;
}

export class SessionStore {
  constructor(dataDir) {
    this.dir = dataDir;
    this.shardDir = join(dataDir, "sessions");
    // Legacy single-file journal: migration source only (see below —
    // never written after the first sharded boot).
    this.file = join(dataDir, "sessions.json");
    // In-memory materializations (lazily loaded — boot indexes ids
    // only, so a 22MB journal costs one readdir, not a full parse).
    this.sessions = new Map();
    this.known = new Set();
    // Shards with unwritten appends + the debounce timer. The timer
    // is unref'd: a pending flush never holds the process open, and
    // every turn end flushes its session (serve.js finish()).
    this.dirty = new Set();
    this.saveTimer = null;
    // Async shard writes in flight (id -> promise) and the ids whose
    // state changed while theirs was in flight (see writeShardAsync).
    this.writing = new Map();
    this.again = new Set();
    try {
      mkdirSync(dataDir, { recursive: true });
      mkdirSync(this.shardDir, { recursive: true });
      this.migrateLegacy();
      for (const f of readdirSync(this.shardDir)) {
        // A write cut by a crash leaves its temp file; the shard it
        // was replacing is intact (temp + rename).
        if (typeof f === "string" && f.endsWith(".tmp")) {
          try {
            unlinkSync(join(this.shardDir, f));
          } catch {}
          continue;
        }
        if (typeof f === "string" && f.endsWith(".json")) {
          try {
            this.known.add(decodeURIComponent(f.slice(0, -5)));
          } catch {
            this.known.add(f.slice(0, -5));
          }
        }
      }
      this.gcEmpty();
    } catch {
      // Corrupt journal degrades to empty (sessions recreate on
      // demand, same as the opencode 404-recreate path) — never boot-fail.
    }
  }

  shardPath(id) {
    return join(this.shardDir, `${encodeURIComponent(id)}.json`);
  }

  // Unique temp name per write: a sync checkpoint and an in-flight
  // async write of the same shard must never share a temp file.
  tmpPath(id) {
    tmpCounter += 1;
    return `${this.shardPath(id)}.${process.pid}-${tmpCounter}.tmp`;
  }

  saveFailed(e) {
    // Loud, not silent: a lost journal means turns succeed and
    // then vanish on restart. The in-memory session still serves.
    try {
      process.stderr.write(`sweave-engine: journal save failed: ${(e && e.message) || e}\n`);
    } catch {}
  }

  // Synchronous write: session creation (ensure) and the full
  // checkpoint (save() with no id). Never on the per-turn path.
  writeShard(id) {
    const s = this.sessions.get(id);
    if (!s) return;
    const tmp = this.tmpPath(id);
    try {
      writeFileSync(tmp, JSON.stringify(s), "utf8");
      renameSync(tmp, this.shardPath(id));
    } catch (e) {
      try {
        unlinkSync(tmp);
      } catch {}
      this.saveFailed(e);
    }
    // An async write already in flight holds an older snapshot and
    // would rename it over this one: make it write once more.
    if (this.writing.has(id)) this.again.add(id);
  }

  // Asynchronous write of one shard (load bench 2026-11-22: writing
  // synchronously froze every session for the duration). One write
  // per session in flight; a save requested meanwhile re-runs once
  // after it, from the session's state at that moment, so the last
  // write always carries the newest state. The serialize itself stays
  // synchronous (one session, not the journal).
  writeShardAsync(id) {
    if (this.writing.has(id)) {
      this.again.add(id);
      return this.writing.get(id);
    }
    const run = async () => {
      try {
        do {
          this.again.delete(id);
          const s = this.sessions.get(id);
          if (!s) break;
          const tmp = this.tmpPath(id);
          try {
            await writeFile(tmp, JSON.stringify(s), "utf8");
            await rename(tmp, this.shardPath(id));
          } catch (e) {
            await unlink(tmp).catch(() => {});
            this.saveFailed(e);
          }
        } while (this.again.has(id));
      } finally {
        // Same synchronous step as the loop's last check: a save
        // requested after this point starts a new write.
        this.writing.delete(id);
      }
    };
    const p = run();
    this.writing.set(id, p);
    return p;
  }

  /** Resolves once no shard write is in flight (tests, shutdown). */
  async idle() {
    while (this.writing.size > 0) await Promise.all([...this.writing.values()]);
  }

  // save(id): persist that session now, without blocking — the
  // callers that mutate a session directly (todoWrite's `s.todos =`,
  // /revert's pointer) name it, because a direct mutation bypasses
  // append()'s dirty mark. The store is the one writer of shards;
  // callers only say which session changed.
  //
  // save() with no id: full synchronous checkpoint of every loaded
  // session (the pre-2026-11-22 contract). Kept for explicit callers
  // and tests; no per-turn path uses it, because with N live sessions
  // it writes N shards and freezes every one of them meanwhile.
  save(id) {
    if (id !== undefined) {
      this.dirty.delete(id);
      return this.writeShardAsync(id);
    }
    if (this.saveTimer) {
      try {
        clearTimeout(this.saveTimer);
      } catch {}
      this.saveTimer = null;
    }
    const ids = new Set([...this.dirty, ...this.sessions.keys()]);
    for (const sid of ids) this.writeShard(sid);
    this.dirty.clear();
  }

  // Turn-end flush (serve.js finish() calls this on every turn end
  // with the turn's session — the debounce window never outlives the
  // turn that filled it). Other sessions' appends stay on their own
  // debounce.
  flush(id) {
    if (id === undefined) return this.save();
    return this.save(id);
  }

  // Debounced write of the sessions append() marked dirty — only those.
  saveDirty() {
    const ids = [...this.dirty];
    this.dirty.clear();
    for (const id of ids) this.writeShardAsync(id);
  }

  scheduleSave() {
    if (this.saveTimer) return;
    try {
      this.saveTimer = setTimeout(() => {
        this.saveTimer = null;
        this.saveDirty();
      }, 250);
      if (this.saveTimer && typeof this.saveTimer.unref === "function") {
        this.saveTimer.unref();
      }
    } catch {
      this.saveTimer = null;
    }
  }

  // One-time import of a pre-shard single-file journal. Non-empty
  // valid sessions become shards (kept OUT of memory — get() loads
  // them on demand); empty/corrupt entries stay behind; an existing
  // shard always wins (it was written after any migration). The
  // legacy file is renamed away exactly once, so this never re-runs.
  migrateLegacy() {
    let raw;
    try {
      if (!existsSync(this.file)) return;
      raw = JSON.parse(readFileSync(this.file, "utf8"));
    } catch {
      try {
        renameSync(this.file, `${this.file}.corrupt-${Date.now()}`);
      } catch {}
      try {
        process.stderr.write("sweave-engine: legacy journal unparseable, quarantined\n");
      } catch {}
      return;
    }
    if (!raw || typeof raw !== "object") {
      try {
        renameSync(this.file, `${this.file}.corrupt-${Date.now()}`);
      } catch {}
      return;
    }
    let moved = 0;
    let skipped = 0;
    for (const [id, s] of Object.entries(raw)) {
      if (s && typeof s === "object" && "approvals" in s) delete s.approvals;
      if (!s || typeof s !== "object" || !Array.isArray(s.messages)) {
        skipped += 1;
        continue;
      }
      // Dead weight stays behind — unless it carries state (todos,
      // revert) worth keeping despite having no messages yet.
      const carriesState =
        s.messages.length > 0 ||
        (Array.isArray(s.todos) && s.todos.length > 0) ||
        s.revert;
      if (!carriesState || this.known.has(id)) {
        skipped += 1;
        continue;
      }
      this.sessions.set(id, s);
      this.writeShard(id);
      this.sessions.delete(id);
      this.known.add(id);
      moved += 1;
    }
    try {
      renameSync(this.file, `${this.file}.migrated`);
    } catch {}
    try {
      process.stderr.write(`sweave-engine: migrated legacy journal (${moved} sessions, ${skipped} empty/invalid skipped)\n`);
    } catch {}
  }

  // Drop dead-weight shards (hygiene 2026-09-20): every real turn
  // appends its user message immediately after ensure, so a shard
  // with no messages, no todos, and no revert pointer is a
  // validation/auth failure that minted a session and died — the
  // 116/358 class in the live journal. Anything carrying state
  // (todos, revert) survives regardless. Boot-only; turns never
  // create empties anymore (serve.js ensures after validation).
  gcEmpty() {
    let dropped = 0;
    const isEmpty = (s) =>
      Array.isArray(s.messages) &&
      s.messages.length === 0 &&
      (!Array.isArray(s.todos) || s.todos.length === 0) &&
      !s.revert;
    for (const id of [...this.known]) {
      let s = this.sessions.get(id);
      if (!s) s = this.loadShard(id, { retain: false });
      if (s && isEmpty(s)) {
        try {
          unlinkSync(this.shardPath(id));
        } catch {}
        this.sessions.delete(id);
        this.known.delete(id);
        dropped += 1;
      } else if (s) {
        this.sessions.delete(id); // index-only; reload on demand
      }
    }
    if (dropped > 0) {
      try {
        process.stderr.write(`sweave-engine: dropped ${dropped} empty sessions\n`);
      } catch {}
    }
  }

  // Read one shard into memory (null when absent/unusable — the
  // caller recreates on demand). Corrupt shards are quarantined
  // (renamed, never re-read) so one torn write can't poison every
  // later turn on that session.
  loadShard(id, { retain = true } = {}) {
    let s;
    try {
      s = JSON.parse(readFileSync(this.shardPath(id), "utf8"));
    } catch {
      return null;
    }
    if (s && typeof s === "object" && "approvals" in s) {
      delete s.approvals;
      if (retain) this.dirty.add(id);
    }
    // Shape validation (hygiene B5): a torn/hand-edited entry used
    // to poison every later append/historyForRun with a TypeError.
    // Quarantine it loudly — one corrupt session recreates on
    // demand, never bricks the boot.
    if (!s || typeof s !== "object" || !Array.isArray(s.messages)) {
      try {
        process.stderr.write(`sweave-engine: dropping corrupt session ${JSON.stringify(id)}\n`);
      } catch {}
      try {
        renameSync(this.shardPath(id), `${this.shardPath(id)}.corrupt-${Date.now()}`);
      } catch {}
      this.known.delete(id);
      return null;
    }
    if (retain) this.sessions.set(id, s);
    return s;
  }

  get(id) {
    const mem = this.sessions.get(id);
    if (mem) return mem;
    if (!this.known.has(id)) return null;
    return this.loadShard(id);
  }

  ensure(id) {
    let s = this.sessions.get(id);
    if (!s && this.known.has(id)) s = this.loadShard(id);
    if (!s) {
      s = { id, messages: [], revert: null, created: Date.now() };
      this.sessions.set(id, s);
      this.known.add(id);
      // Immediate (not debounced): the harness binding persists this
      // id before the turn runs — a crash must not lose the creation.
      // One small file, never the whole journal.
      this.writeShard(id);
    } else if (s && typeof s === "object" && "approvals" in s) {
      delete s.approvals;
      this.dirty.add(id);
      this.scheduleSave();
    }
    // An existing session is already on disk: rewriting it at every
    // turn start was one more whole-session write per turn.
    return s;
  }

  /** History for the next prompt: full listing cut after the revert pointer.
   *
   * No-rotation invariant (user ruling): sessions are immortal — a
   * revert rewrites history in place, never discards the session.
   * `exclusive: true` drops the named message itself too (edit =
   * history rewrite: the old user prompt must not survive alongside
   * its replacement). Absent/unknown target keeps everything (never
   * truncate blindly on a bad id).
   *
   * `liveMessageId` is the CURRENT turn's prompt id (the caller
   * appended it before mapping history). It is never removed: a
   * pointer at or after it would otherwise slice the live prompt out
   * and hand the provider `messages: []` — a hard 400 on this turn and
   * every later one, since the pointer is never cleared. Sweave hits
   * this whenever an undo's range starts at the session's first turn
   * (the commit reverts before that first user message, exclusive).
   * Without the id, the plain historical cut is returned unchanged.
   */
  historyForRun(session, liveMessageId = null) {
    if (!session.revert) return session.messages;
    const idx = session.messages.findIndex((m) => m.id === session.revert.to_message);
    if (idx === -1) return session.messages;
    const cut = session.revert.exclusive ? idx : idx + 1;
    const head = session.messages.slice(0, cut);
    if (!liveMessageId) return head;
    const liveIdx = session.messages.findIndex((m) => m.id === liveMessageId);
    // Already inside the kept head, or unknown/absent: nothing to rescue.
    if (liveIdx === -1 || liveIdx < cut) return head;
    return head.concat(session.messages.slice(liveIdx));
  }

  /**
   * Record a compaction (A2b) on the session: an additive field, never a
   * journal rewrite. Persisted like a message append (dirty + debounced
   * flush), so a resumed run projects the same prefix.
   */
  addCompaction(session, comp) {
    if (!Array.isArray(session.compactions)) session.compactions = [];
    session.compactions.push(comp);
    session.updated = Date.now();
    if (session && session.id) {
      if (this.sessions.get(session.id) !== session) {
        this.sessions.set(session.id, session);
        this.known.add(session.id);
      }
      this.dirty.add(session.id);
    }
    this.scheduleSave();
  }

  append(session, entry) {
    session.messages.push(entry);
    session.updated = Date.now();
    // Turn-hot path (every assistant/tool message of every
    // iteration): mark dirty + debounced flush. A crash inside the
    // window loses at most 250ms of tail — the read-time sanitize
    // (not write-time repair) is the load-bearing poison fix, and
    // every turn end flushes its session (serve.js finish()).
    if (session && session.id) {
      // Alias guard: persist the object the caller actually
      // mutated, never a stale stored twin.
      if (this.sessions.get(session.id) !== session) {
        this.sessions.set(session.id, session);
        this.known.add(session.id);
      }
      this.dirty.add(session.id);
    }
    this.scheduleSave();
  }
}

/**
 * Drop unanswered tool calls from replayed history (both flavors).
 * A turn that dies mid-tool-loop (abort, timeout, crash/restart after
 * the assistant entry was appended but before every tool output
 * landed) leaves an assistant function_call/tool_calls entry with no
 * matching tool output in the journal. Replaying it verbatim makes
 * the NEXT turn on that session fail deterministically before any
 * work: Console Go 400s the chat flavor ("assistant message with
 * 'tool_calls' must be followed by tool messages...") and the
 * Responses flavor ("No tool output found for function call ...").
 * Sessions are immortal and resumed across delegations, so one
 * poisoned turn bricks the session for every future specialist
 * (2026-09-19: 17/358 journals poisoned, two fix-round delegations
 * failing loud with truncated "[inval..." errors).
 *
 * Rule: keep only calls that have a matching tool output. An
 * assistant entry left with zero calls keeps its text (as plain
 * content) or is dropped when empty. A second pass drops orphan
 * tool outputs (a result whose call has no surviving assistant
 * entry — the context ceiling severs pairs oldest-first, and
 * replaying the output half alone 400s both flavors
 * deterministically). Failed assistant entries are already
 * excluded downstream; this covers the non-failed dangling
 * case. Write-time repair is deliberately NOT attempted: a
 * crash/restart poison can never be fixed at write time (the process
 * is gone), so the read-time sanitize is the load-bearing fix.
 *
 * ORDERING: callers must cap FIRST (capHistory) and sanitize
 * SECOND — capping a sanitized history severs pairs the sanitize
 * had just validated.
 *
 * Lives here (not loop.js) so both mappers — loop.js chat and
 * responses.js — share one choke point without an import cycle.
 */
export function sanitizeHistory(entries) {
  const answered = new Set();
  for (const m of entries || []) {
    if (m && m.role === "tool" && m.toolCallId) answered.add(m.toolCallId);
  }
  const out = [];
  for (const m of entries || []) {
    if (
      m &&
      m.role === "assistant" &&
      !m.failed &&
      Array.isArray(m.toolCalls) &&
      m.toolCalls.length > 0
    ) {
      const kept = m.toolCalls.filter((tc) => tc && answered.has(tc.id));
      if (kept.length === m.toolCalls.length) {
        out.push(m);
      } else if (kept.length > 0) {
        out.push({ ...m, toolCalls: kept });
      } else if (m.content) {
        const { toolCalls: _dropped, ...rest } = m;
        out.push({ ...rest, toolCalls: [] });
      }
      // else: empty + fully unanswered — drop the message entirely.
    } else {
      out.push(m);
    }
  }
  // Orphan-output pass: a tool result whose call has no surviving
  // assistant entry (ceiling-severed, or an id-less stray) replays
  // as an unattributed function_call_output / tool message — a
  // deterministic 400 on both flavors. Drop it; an output that
  // cannot be attributed is meaningless downstream.
  const keptIds = new Set();
  for (const m of out) {
    if (m && m.role === "assistant" && !m.failed && Array.isArray(m.toolCalls)) {
      for (const tc of m.toolCalls) {
        if (tc && tc.id) keptIds.add(tc.id);
      }
    }
  }
  return out.filter(
    (m) => !(m && m.role === "tool" && !keptIds.has(m.toolCallId))
  );
}

// Pre-flight history ceiling (hygiene B5): immortal sessions grow
// forever (live 1000–2395 msgs observed) and every loop iteration
// re-sends full history, so an old session eventually 400s on
// context length — deterministically, every turn, recoverable only
// by manual /revert. Cap the MAPPED history (journal truth is
// untouched): drop oldest first, keep at least the newest message
// (the live prompt always rides), and report what was cut so the
// mappers can name it honestly instead of silently narrowing
// context. Budgets are deliberately message+byte (tokenizers are a
// dependency the sidecar refuses).
export const HISTORY_MAX_MESSAGES = 400;
export const HISTORY_MAX_CHARS = 500000;
// Per-turn reasoning persistence bound (matches the transcript
// reader's cap): thinking is replayed from the journal, so it must
// be bounded like every other history bytes class.
export const REASONING_MAX_CHARS = 8000;

function entryChars(m) {
  let n = 0;
  if (m && typeof m.content === "string") n += m.content.length;
  if (m && typeof m.reasoning === "string") n += m.reasoning.length;
  if (m && Array.isArray(m.toolCalls)) {
    for (const tc of m.toolCalls) {
      try {
        n += JSON.stringify(tc && tc.args ? tc.args : {}).length;
      } catch {}
      if (tc && typeof tc.name === "string") n += tc.name.length;
    }
  }
  return n;
}

export function historyTruncationNote(omittedMessages, droppedChars, omittedTurns) {
  const turns = omittedTurns > 0 ? ` across ~${omittedTurns} earlier turn(s)` : "";
  return (
    `[sweave history note: ${omittedMessages} message(s) omitted ` +
    `to fit context (${droppedChars} chars${turns}; tool calls without ` +
    `answers are never replayed); earlier work is out of scope — ` +
    `continue from what is shown]`
  );
}

// Model-sized budget (HARNESS_HARDENING_PLAN Step R, ruling 5): the
// constants above are the FALLBACK for an unknown model. With the
// model's context window known (`context_limit` on the run body, read
// from the registry's `limit.context`), history may use a default
// FRACTION of it, overridable per run (`history_fraction`). Evidence
// for the defaults (AGENTS.md B2): 0.5 leaves half the window for the
// system prompt, tool definitions, the reply and the per-message
// overhead a char count misses; Step 3's peak live context was ~121k
// tokens on a ~1M window, so a run that size never slides. 3 chars per
// token is conservative for code and JSON (which tokenize denser than
// prose). Evidence that would change them: a provider context-length
// 400 under a model-sized budget (lower the fraction or the ratio), or
// a run that slides while the window is mostly empty (raise them).
// The message-count cap is dropped when the window is known: count is
// not a context measure, and in Step 3 it tripped together with the
// char cap at ~step 200.
export const HISTORY_CONTEXT_FRACTION = 0.5;
export const HISTORY_CHARS_PER_TOKEN = 3;

export function historyBudgetFor(contextLimit, fraction) {
  if (typeof contextLimit !== "number" || !(contextLimit > 0)) return null;
  const f =
    typeof fraction === "number" && fraction > 0 && fraction <= 1
      ? fraction
      : HISTORY_CONTEXT_FRACTION;
  return {
    maxChars: Math.floor(contextLimit * f * HISTORY_CHARS_PER_TOKEN),
    maxMessages: Infinity,
  };
}

export function capHistory(entries, budget = null) {
  const maxMessages = budget ? budget.maxMessages : HISTORY_MAX_MESSAGES;
  const maxChars = budget ? budget.maxChars : HISTORY_MAX_CHARS;
  const list = Array.isArray(entries) ? [...entries] : [];
  let chars = list.reduce((n, m) => n + entryChars(m), 0);
  let droppedMessages = 0;
  let droppedChars = 0;
  let droppedTurns = 0;
  // Charter pin: index 0 is the session's charter+task anchor (the
  // role prompt rides the first user message, never repeated). Drop
  // from index 1 while more than two messages remain; the anchor and
  // the live prompt are never capped away from the model.
  while (
    (list.length > maxMessages || chars > maxChars) &&
    list.length > 2
  ) {
    const m = list.splice(1, 1)[0];
    droppedMessages += 1;
    if (m && m.role === "user") droppedTurns += 1;
    const c = entryChars(m);
    droppedChars += c;
    chars -= c;
  }
  return { entries: list, droppedMessages, droppedChars, droppedTurns };
}

// ---------------------------------------------------------------------------
// Compaction (HARNESS_HARDENING_PLAN A2b, ruling 5).
//
// Question: once a run's history nears the model-sized budget, what does
// the provider see? Owner: this module. The journal (`session.messages`)
// is never rewritten — undo/revert and every Python reader keep the full
// record. A compaction is a record on the session (`session.compactions`,
// newest last) naming the last journal message it covers (`throughId`),
// the entries it pins (the live prompt), the summary text and the files
// read/changed before it. `effectiveHistory` is the one projection that
// swaps the covered range for one stable summary entry; a compaction
// whose `throughId` is no longer in the history (reverted away) is
// ignored and the next older one applies.
//
// Evidence for the defaults (AGENTS.md B2 — defaults, not constraints):
// compacting at 0.8 of the history budget leaves the sliding cap
// (`capHistory`, at 1.0) as a backstop that should not fire; keeping the
// newest 0.25 of the budget verbatim keeps the step the model is in the
// middle of (its last calls and their results) out of the summary.
// Step 3's sliding cap re-cut the prefix every step after ~step 200 and
// the cache-read share fell to ~1%; a compaction re-cuts once, then the
// prefix [anchor, summary, ...] stays byte-stable until the next one.
// Evidence that would change them: compactions every few steps (raise
// the threshold or shrink the tail), or a summary that drops what the
// next steps need (a re-read of a summarized file right after it).
export const COMPACT_AT_FRACTION = 0.8;
export const COMPACT_TAIL_FRACTION = 0.25;
// User messages kept verbatim through a compaction (the live prompt is
// always kept): up to this share of the budget, newest first. With the
// tail (0.25) and the summary cap the post-compaction history stays
// well under the 0.8 trigger, so a compaction never re-fires at once.
export const COMPACT_PIN_FRACTION = 0.25;
export const SUMMARY_MAX_CHARS = 20000;
const FILE_LIST_MAX = 200;
const READ_TOOLS = new Set(["read"]);
const CHANGE_TOOLS = new Set(["edit", "write"]);

function effectiveBudget(budget) {
  return budget || { maxChars: HISTORY_MAX_CHARS, maxMessages: HISTORY_MAX_MESSAGES };
}

export function historyChars(entries) {
  return (entries || []).reduce((n, m) => n + entryChars(m), 0);
}

/** Files read / changed in `entries`, carried forward from `prior`. */
export function compactionFiles(entries, prior) {
  const read = [...((prior && prior.read) || [])];
  const changed = [...((prior && prior.changed) || [])];
  const add = (list, p) => {
    if (typeof p !== "string" || !p || list.includes(p) || list.length >= FILE_LIST_MAX) return;
    list.push(p);
  };
  for (const m of entries || []) {
    if (!m || m.role !== "assistant" || !Array.isArray(m.toolCalls)) continue;
    for (const tc of m.toolCalls) {
      const path = tc && tc.args ? tc.args.filePath : null;
      if (READ_TOOLS.has(tc && tc.name)) add(read, path);
      else if (CHANGE_TOOLS.has(tc && tc.name)) add(changed, path);
    }
  }
  return { read, changed };
}

/** The one summary entry a compaction projects to (byte-stable). */
export function summaryEntryFor(comp) {
  const files = comp.files || { read: [], changed: [] };
  const lines = [
    `[sweave history summary: ${comp.coveredMessages || 0} earlier message(s) ` +
      `were compacted into this summary to fit context. The journal keeps ` +
      `them; continue from this summary and the messages after it.]`,
    "",
    String(comp.summary || "").slice(0, SUMMARY_MAX_CHARS),
    "",
    `Files read before this point: ${files.read.length ? files.read.join(", ") : "(none)"}`,
    `Files changed before this point: ${files.changed.length ? files.changed.join(", ") : "(none)"}`,
  ];
  return { id: comp.id, role: "user", content: lines.join("\n"), compaction: true };
}

/** History as the provider sees it: the latest applicable compaction applied. */
export function effectiveHistory(entries, session) {
  const list = Array.isArray(entries) ? entries : [];
  const comps = session && Array.isArray(session.compactions) ? session.compactions : [];
  for (let c = comps.length - 1; c >= 0; c--) {
    const comp = comps[c];
    const idx = list.findIndex((m) => m && m.id === comp.throughId);
    if (idx < 1) continue;
    const pins = new Set(comp.pinIds || []);
    const pinned = list.slice(1, idx + 1).filter((m) => m && pins.has(m.id));
    return [list[0], summaryEntryFor(comp), ...pinned, ...list.slice(idx + 1)];
  }
  return list;
}

/**
 * Whether to compact now, and what. `entries` is the EFFECTIVE history
 * (any earlier compaction already applied). Returns null, or
 * `{ throughId, pinIds, coveredIdx }`: cover entries[1..coveredIdx]
 * (index 0 is the session's charter anchor and is never covered).
 *
 * `opts.manual === true` (a /run `compact` field, the slash-commands
 * plan Task 1) compacts on request: the COMPACT_AT_FRACTION threshold
 * is skipped, and the verbatim tail is only the newest complete step
 * (from the last assistant entry onward — never starting the kept
 * range with a tool result). A history with nothing to cover (one
 * exchange, or everything after the last summary) returns null; the
 * caller answers `compaction` `skipped` / "nothing to compact".
 */
export function compactionPlan(entries, budget, liveMessageId = null, opts = {}) {
  const b = effectiveBudget(budget);
  const list = Array.isArray(entries) ? entries : [];
  if (!opts.manual) {
    const overChars = historyChars(list) > b.maxChars * COMPACT_AT_FRACTION;
    const overCount =
      Number.isFinite(b.maxMessages) && list.length > b.maxMessages * COMPACT_AT_FRACTION;
    if (!overChars && !overCount) return null;
  }
  // Keep the newest COMPACT_TAIL_FRACTION verbatim (by chars, and by
  // count when the budget counts messages). Manual keeps only the
  // newest complete step: from the last assistant entry onward, so the
  // summary has something verbatim after it (the design's "builder's
  // call" on the exact tail rule).
  let k = list.length;
  if (opts.manual) {
    for (let i = list.length - 1; i >= 1; i--) {
      if (list[i] && list[i].role === "assistant") {
        k = i;
        break;
      }
    }
  } else {
    const tailChars = b.maxChars * COMPACT_TAIL_FRACTION;
    const tailCount = Number.isFinite(b.maxMessages)
      ? Math.floor(b.maxMessages * COMPACT_TAIL_FRACTION)
      : Infinity;
    let acc = 0;
    while (k > 1) {
      const c = entryChars(list[k - 1]);
      if (acc + c > tailChars || list.length - (k - 1) > tailCount) break;
      acc += c;
      k -= 1;
    }
  }
  // The first kept entry never starts with a tool result (an orphan
  // without its call), and the last covered entry is a real journal
  // message (not an earlier summary, not an id-less entry).
  while (k < list.length && list[k] && list[k].role === "tool") k += 1;
  const lastSummary = list.findIndex((m) => m && m.compaction);
  let through = k - 1;
  while (through > 0 && !(list[through] && list[through].id && !list[through].compaction)) {
    through -= 1;
  }
  if (through < 1 || through <= lastSummary) return null;
  // Pins: the human's own words stay verbatim (corrections and
  // constraints are what a summary most often loses). The live prompt
  // always; every other user message in the covered range newest
  // first, while they fit COMPACT_PIN_FRACTION of the budget — older
  // ones are left to the summary.
  const pins = new Set();
  if (liveMessageId) {
    const liveIdx = list.findIndex((m) => m && m.id === liveMessageId);
    if (liveIdx >= 1 && liveIdx <= through) pins.add(liveMessageId);
  }
  let pinRoom = b.maxChars * COMPACT_PIN_FRACTION;
  for (let i = through; i >= 1; i--) {
    const m = list[i];
    if (!m || m.role !== "user" || m.compaction || !m.id || pins.has(m.id)) continue;
    const c = entryChars(m);
    if (c > pinRoom) break;
    pinRoom -= c;
    pins.add(m.id);
  }
  const pinIds = list
    .slice(1, through + 1)
    .filter((m) => m && pins.has(m.id))
    .map((m) => m.id);
  return { throughId: list[through].id, pinIds, coveredIdx: through };
}

/** Instruction appended to the summary request (the only extra message). */
// Fixed sections (the shape Claude Code's own compaction summary uses):
// a fresh instance resumes from named slots instead of free prose, and a
// missing section is visible. The user's messages are kept verbatim
// beside the summary, so the summary need not quote them.
export const COMPACTION_INSTRUCTION = [
  "[sweave compaction] Your context is nearly full. Everything before this",
  "message is about to be replaced by a summary that you write now; your",
  "user's messages and the most recent steps stay verbatim beside it.",
  "Reply with text only; do not call any tool. Use exactly these sections,",
  "each specific and brief (write 'none' for an empty one):",
  "1. Request and intent: what was asked, constraints, what done looks like.",
  "2. Decisions: what you decided and why, including rejected options.",
  "3. Files and code: each file read or changed and what matters in it",
  "   (names, signatures, short snippets you will need again).",
  "4. Errors and fixes: what failed, the cause, and the fix.",
  "5. Done: what is finished and verified (with the command that showed it).",
  "6. Open work: what is left, in order.",
  "7. Current state: exactly what you were doing when this was written,",
  "   including any test or command and its last result.",
  "8. Next step: the single next action.",
].join("\n");

/** Fallback summary when the model call fails: the assistant's own notes. */
export function fallbackSummary(entries, reason) {
  const notes = [];
  for (const m of entries || []) {
    if (m && m.role === "assistant" && typeof m.content === "string" && m.content.trim()) {
      notes.push(m.content.trim().slice(0, 1500));
    }
  }
  const kept = notes.slice(-8);
  return (
    `(No model summary: ${reason}.) The assistant's last notes before this point:\n` +
    (kept.length ? kept.map((n) => `- ${n}`).join("\n") : "(none)")
  );
}
