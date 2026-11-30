/**
 * Domain types (M1.9 Step 1).
 *
 * The previous version of this file held v1-era ``any``-typed
 * shapes. This rewrite uses the M1.9 v2 surface (delegations,
 * specialists, sessions, escalations, detail) with strict types
 * throughout. Unknown fields are still tolerated on the wire
 * (the API client returns narrow shapes; the unknown fields
 * simply aren't surfaced).
 *
 * The shapes mirror ``sweave/api/projects.py``,
 * ``sweave/web/routers/delegations.py``, etc. The Pydantic
 * models on the server are the source of truth; this file
 * mirrors them with hand-rolled interfaces (no codegen; the
 * surface is small and stable enough to hand-maintain).
 */

// ---------- Projects ----------

export interface ProjectSummary {
  name: string;
  path: string;
  description: string;
  created_at: string;
  updated_at: string;
  default_harness: string;
  memory_bank: string;
  model_overrides: Record<string, string>;
  routing_rules: RoutingRule[];
  /** M1.9 step 2: per-project worktree_base override. */
  worktree_base: string | null;
  active: boolean;
}

export interface ProjectCreate {
  name: string;
  path: string;
  description?: string;
  worktree_base?: string | null;
}

export interface RoutingRule {
  pattern: string;
  agent: string;
  model?: string;
}

// ---------- Sessions ----------

export type SessionMode = "orchestrate" | "direct";

export interface SessionSummary {
  id: string;
  name: string;
  project_name: string;
  created_at: string;
  updated_at: string;
  /** M1.7 step 1: per-Session orchestrator session id. */
  orchestrator_session_id: string | null;
  revision?: number;
  undo_state?: Record<string, unknown> | null;
  /** The resolved execution envelope of the most recent turn (plan §2):
   * mode, profile, harness, model, cwd/worktree/branch, base commit,
   * write scope + policy, permission roots, session revision, engine
   * binding, and the system-context epoch fingerprint. Null for a
   * session that has not run a turn since this shape existed. */
  last_turn_envelope?: Record<string, unknown> | null;
  mode?: SessionMode;
  direct_worktree_path?: string | null;
  direct_branch?: string | null;
  /** Session handoff: the handoff record that created this session and
   * the session that handed off (both null = not a handoff target). */
  handoff_of?: string | null;
  handoff_origin?: string | null;
  /** Set when the user detached this session from its origin: the tree
   * and every hand-off reader then treat the link as absent. */
  handoff_detached_at?: string | null;
  status: "active" | "paused" | "completed";
  message_count: number;
  child_count: number;
  memory_bank: string;
  active: boolean;
}

export interface SessionMessage {
  id: string;
  role: "user" | "assistant" | "system" | "tool";
  content: string;
  timestamp: string;
  agent: string | null;
  tool_name: string | null;
  tool_result: string | null;
  metadata: Record<string, unknown>;
}

export interface SessionChild {
  id: string;
  parent_session_id: string;
  agent_name: string;
  task: string;
  worktree_path: string | null;
  status: "running" | "completed" | "failed";
  created_at: string;
  completed_at: string | null;
  output: string;
  error: string | null;
  /** M1.1: link to the runtime Delegation record. */
  delegation_id: string | null;
}

export interface SessionDetail extends SessionSummary {
  messages: SessionMessage[];
  children: SessionChild[];
}

/**
 * Active-turn snapshot (2026-09-10 recovery contract). From
 * `GET /api/sessions/{id}/turn` (``turn`` field when ``active``) or
 * the HTTP 409 body of a second POST while a turn is running
 * (``detail.turn``). In-memory only: never durable across a server
 * restart (``active: false`` then, always).
 */
export interface TurnSnapshot {
  session_id: string;
  delegation_id: string | null;
  status: string;
  /** waiting | streaming | question */
  phase: string;
  started_at: string;
  stream_text: string;
  thinking_text: string;
  pending_question: boolean;
  /** Multi-message turns (2026-09-11): the live round (0 = first
      turn, 1 = synthesis). Absent on old servers — readers default
      to 0. */
  round?: number | null;
  /** Tool transparency: the live round's compact tool rows (latest
      status wins per callID). Absent on old servers — readers
      default to []. */
  tools?: ChatToolRow[] | null;
}

/**
 * Compact tool-call row (chat transparency, opencode-style).
 * From the ``chat.tool`` WS event (live) or the assistant message's
 * ``metadata.tools[]`` (persisted). UI-only: the composer never
 * reads it, so it cannot leak into the model context.
 */
/**
 * Per-tool additive `detail` blob (TOOL_CARDS plan step 2, 2026-09-16).
 *
 * One builder (`sweave/chat/tools.py:build_tool_detail`) serves BOTH the
 * chat rows (`ChatToolRow.detail`) and the detail surface
 * (`ToolTimelineEntry.detail`), so the two renderers never diverge.
 * Every field is OPTIONAL: legacy servers (pre step-1) emit NO `detail`
 * key at all, and the chat card degrades to today's one-liner. The bash
 * `output_excerpt` rides its own optional field so a 32K result stays
 * 2K in the thread; the full text already lands in the trace / detail
 * surface. Never a crash, never a leak (composer isolation holds).
 */
export interface ToolRowDetail {
  // read: structured window (F3 — render from this, never the footer).
  window?: {
    shownFrom?: number | null;
    shownTo?: number | null;
    total?: number | null;
    nextOffset?: number | null;
    from_footer?: boolean | null;
  } | null;
  // write: create-vs-overwrite + churn stats (F4).
  mode?: "create" | "overwrite" | null;
  linesAdded?: number | null;
  linesRemoved?: number | null;
  preview?: string | null;
  old_capture?: string | null;
  // edit: churn stats (old/new already in `input`).
  // bash: command ALWAYS visible (F2) + structured exit + 2K excerpt.
  command?: string | null;
  exit?: number | null;
  output_excerpt?: string | null;
  truncated?: boolean | null;
  // grep: pattern (+ path/include, match count) — NEVER match content.
  pattern?: string | null;
  path?: string | null;
  include?: string | null;
  matchCount?: number | null;
  // glob: pattern + count.
  count?: number | null;
  // git: verb + args.
  verb?: string | null;
  args?: unknown;
  // todo: titles list.
  titles?: string[] | null;
  // Fail-safe: the detail blob was clipped to DETAIL_JSON_CHARS.
  clipped?: boolean | null;
}

export interface ChatToolRow {
  callID: string;
  tool: string;
  /** pending | running | completed | error | unknown */
  status: string;
  /** One-liner detail (path / command / pattern). */
  summary: string;
  title?: string | null;
  /** Capped input JSON (edit/write rows only — the expandable diff). */
  input?: Record<string, unknown> | null;
  round?: number | null;
  /**
   * TOOL_CARDS step 2: additive per-tool detail (see {@link ToolRowDetail}).
   * Absent on legacy servers — readers MUST degrade to the one-liner.
   */
  detail?: ToolRowDetail | null;
  /**
   * TOOL_CARDS step 2: the 2K inline bash tail (F2). Absent on legacy
   * servers and on non-bash rows. `detail.output_excerpt` is the
   * capped source-of-truth; this mirrors it on the row for cheap
   * access. Readers fall back to `detail.output_excerpt` when absent.
   */
  output_excerpt?: string | null;
}

/**
 * One ordered timeline item (chat transparency, opencode-style).
 * Text/reasoning carry their slice; tool markers carry the callID
 * (the row lookup is the message's `metadata.tools[]` / the live
 * entry's tools). The renderer joins contiguous same-kind runs.
 */
export type ChatSegment =
  | { kind: "text"; text: string }
  | { kind: "thinking"; text: string }
  | { kind: "tool"; callID: string };

export interface SessionCreate {
  name: string;
  project_name?: string;
}

// ---------- Specialists ----------

export interface SpecialistSummary {
  name: string;
  scope: "project" | "global" | "seed";
  is_orchestrator: boolean;
  role_ref: string | null;
  description: string;
  system_prompt: string;
  harness: string;
  /** Worktree isolation policy (per-specialist user toggle, never an
      LLM parameter): isolated | inherit | absent on legacy payloads. */
  worktree_policy?: string;
  current_model: string | null;
  /** The variant chosen beside current_model (never a + suffix). */
  current_variant?: string | null;
}

export interface SpecialistCreate {
  name: string;
  description?: string;
  system_prompt?: string;
  harness?: string;
  role_ref?: string;
  current_model?: string;
  current_variant?: string;
  worktree_policy?: string;
}

// ---------- Delegations + escalations + detail ----------

export type DelegationStatus =
  | "queued"
  | "running"
  | "review"
  | "done"
  | "failed";

export interface Delegation {
  schema_version: number;
  delegation_id: string;
  task_id: string;
  agent: string;
  model: string;
  task: string;
  status: DelegationStatus;
  created_at: string;
  updated_at: string;
  started_at: string | null;
  completed_at: string | null;
  parent_session_id: string | null;
  project_name: string | null;
  output: string;
  error: string | null;
  worktree_path: string | null;
  branch: string | null;
  pr_url: string | null;
  parent_task_id: string | null;
  manifest: Record<string, unknown> | null;
  /** v17: the delegator's reason for handing the work off (it used to ride in manifest.intent). */
  reason?: string | null;
  /** v17: the tree's HEAD when the work started; the review bundle diffs against it. */
  base_commit?: string | null;
  depth: number;
  chain_root_id: string | null;
  coordination_tokens: number;
  kind: "task" | "chat";
  needs_attention: boolean;
  /** M1.13 step 4 ARCHIVE-not-delete (ruling 2026-09-11); backend exposes the flag on every row. */
  archived?: boolean;
  archived_at?: string | null;
  /** The record's escalation, summarised by the list route (2026-11-27); null = none. */
  escalation?: EscalationSummary | null;
  verdict?: ReviewVerdict | null;
  review_request?: {
    reviewer_hint?: string | null;
    requested_at?: string | null;
  } | null;
  review_bundle?: ReviewBundle | null;
  fix_of?: string | null;
  fix_round?: number;
  engine_session_id?: string | null;
  target_session_id?: string | null;
}

/** `GET /api/delegations` row summary of an escalation record. */
export interface EscalationSummary {
  status: "pending" | "answered" | "skipped" | "timeout";
  kind: "question" | "escalation" | "permission";
  audience: "human" | "orchestrator";
  /** First 300 chars; the full record is `GET .../escalation`. */
  question: string;
  created_at: string | null;
}

export interface ReviewVerdict {
  decision: string;
  comments?: string | null;
  confidence?: number | null;
  reviewer?: string | null;
  decided_at?: string | null;
  gotcha_hits?: string[];
  fix_assignee?: string | null;
}

export interface ReviewBundle {
  path: string | null;
  bytes?: number | null;
  truncated?: boolean;
  scope?: string | null;
}

/**
 * M1.13 step 5: compact per-project archive aggregate
 * (``GET /api/delegations?include_archived=true`` ->
 * ``archived_projects[]``; shape mirrors sweave/runtime/
 * delegation_archive.py ``archive_group_entry``). No token sum
 * is exposed; live-store rows read ``source: "store"``, the
 * persisted ``~/.sweave/archived`` index rows ``"index"``.
 */
export interface ArchivedProjectSummary {
  project_name: string;
  workdir: string | null;
  total: number;
  by_status: Record<string, number>;
  by_kind: Record<string, number>;
  archived_at: string | null;
  last_created_at: string | null;
  source: "store" | "index";
}

/**
 * Transcript block — rescoped Step 2a (engine-first read path).
 *
 * One block per specialist turn (chronological conversation order),
 * projected from the engine sidecar journal into an additive detail
 * key. The backend thread locks the wire key name; this slice binds
 * to `transcript` (the plan default) and degrades gracefully when
 * the key is absent or empty (opencode turns that have not hardened
 * their capture yet). Never a crash, never an empty promise: a
 * present-but-empty transcript renders the frozen-state notice, not
 * a blank tab.
 */
export interface TranscriptBlock {
  /** Stable id for the block (turn id / user_message_id). */
  id: string;
  role: "prompt" | "assistant" | "system" | "tool";
  /** The prompt actually sent (system render + preamble + task). */
  prompt?: string | null;
  /** Assistant text slice. */
  text?: string | null;
  /** Reasoning slice (when captured). */
  reasoning?: string | null;
  /** Tool calls with lifecycle (callID-keyed, snapshot state). */
  tools?: ToolTimelineEntry[];
  /** Per-block token usage (counts only). */
  tokens?: {
    input?: number;
    output?: number;
    reasoning?: number;
    cache_read?: number;
    cache_write?: number;
  } | null;
}
export interface DelegationDetail {
  delegation_id: string;
  composed_prompt: ComposedPrompt | null;
  tool_timeline: ToolTimelineEntry[];
  tokens: Tokens | null;
  status_timeline: StatusChange[];
  /** Engine journal blocks, one per turn (wire shape: `user_message_id`,
   *  no `id`/`role`). Absent/empty = nothing projected (opencode turns,
   *  pre-change records); readers degrade to the frozen-state copy. */
  transcript?: ConversationBlock[] | null;
  /** False when the trace names no turn the journal knows, so the
   *  transcript is the whole engine session (2026-11-27). */
  transcript_scoped?: boolean;
  engine_session_id?: string | null;
  estimate_vs_actual?: {
    estimate: { tokens?: number; seconds?: number } | null;
    actual: { tokens: (Tokens & { context_input?: number }) | null; seconds: number | null };
  } | null;
  price?: {
    model: string | null;
    estimated_cost: number | null;
    free: boolean | null;
    source: string;
  } | null;
  verdict?: ReviewVerdict | null;
  review_bundle?: ReviewBundle | null;
  fix_rounds?: Array<{ delegation_id: string; agent: string; status: DelegationStatus; fix_round: number }>;
}

export interface ComposedPrompt {
  memory_chars: number;
  whats_new_chars: number;
  synthesis_chars: number;
  transcript_ref_chars: number;
  user_chars: number;
  dropped_memory: number;
  dropped_whats_new: number;
  dropped_synthesis: number;
}

export interface ToolTimelineEntry {
  callID: string;
  tool: string | null;
  status: string | null;
  output?: unknown;
  error?: string | null;
  title?: string | null;
  input?: unknown;
  time?: { start?: number; end?: number } | null;
  /** Dropped from the detail payload (2026-11-27): every lifecycle
   *  state repeated the output. */
  states?: Array<Record<string, unknown>>;
  started_at?: string | null;
  /** Full output length; with `output_truncated` the payload carries a
   *  preview and `api.getDelegationToolCall` the rest. */
  output_chars?: number;
  output_truncated?: boolean;
  /**
   * TOOL_CARDS step 2: additive per-tool detail (see {@link ToolRowDetail}).
   * The detail-view builder projects it from the latest tool state so the
   * Tools tab + Transcript tab render the enriched window/counts/stats.
   * Absent on legacy traces — readers degrade to the raw output card.
   */
  detail?: ToolRowDetail | null;
}

export interface Tokens {
  input: number;
  output: number;
  reasoning: number;
  cache_read: number;
  cache_write: number;
  cost: number;
  /** Peak live context (max single-step prompt). Optional for
   * pre-split payloads; readers must `?? 0`. */
  context_input?: number;
}

/**
 * Usage-ledger cell (counts and shapes only — never text).
 * From `GET /api/stats/summary` (`sweave/stats/ledger.py`).
 * Phase 1b cost fields: `estimated_cost` (summed per turn via the
 * shared `sweave/stats/pricing.py` fold), `cost_source` (worst turn
 * source: none > rates > provider), `unpriced` (no turn priced —
 * display "unpriced", never $0). Optional: pre-1b servers omit them;
 * readers must default (missing cost reads as unpriced, never crash).
 */
export interface StatsCell extends Tokens {
  turns: number;
  failed: number;
  estimated_cost?: number;
  cost_source?: "provider" | "rates" | "none";
  unpriced?: boolean;
  // Activity (run_watch.fold_run, rolled up per cell; 2026-11-26).
  // Optional: an older server sends none of them.
  wall_seconds?: number;
  completed_turns?: number;
  steps?: number;
  tool_calls?: number;
  tool_failures?: number;
  bash_calls?: number;
  bash_failures?: number;
  compactions?: number;
  permission_asks?: number;
}

export interface StatsSummary {
  window_days: number;
  generated_at: string;
  totals: StatsCell & { wall_seconds: number; completed_turns: number };
  /** Calls per tool across the window, most-used first (optional: older servers). */
  by_tool?: Array<{ tool: string; calls: number }>;
  by_day: Array<{ day: string } & StatsCell>;
  by_model: Array<{ model: string } & StatsCell>;
  by_project: Array<{ project: string } & StatsCell>;
  by_agent: Array<{ agent: string } & StatsCell>;
  by_kind: Array<{ kind: string } & StatsCell>;
  by_status: Record<string, number>;
  by_error: Array<{ error: string; count: number }>;
}

export interface StatusChange {
  status: DelegationStatus;
  source: string | null;
  ts: string;
}

/**
 * One additive question in a batched (TOOL_CARDS Step 3) escalation.
 * The batch holds a single `questions[]` (≤5) on one record; a
 * legacy single-question record has NO `questions[]` and instead
 * uses the top-level `question` / `options` fields. Readers MUST
 * degrade: absent `questions` → render as the today's single card
 * via the top-level fields.
 */
export interface EscalationQuestion {
  question: string;
  /** Optional single-pick options (render as buttons). */
  options?: string[] | null;
}

export interface EscalationRecord {
  escalation_id: string;
  delegation_id: string;
  question: string;
  options: string[] | null;
  kind: "question" | "escalation" | "permission";
  audience: "human" | "orchestrator";
  status: "pending" | "answered" | "skipped" | "timeout";
  created_at: string;
  deadline_at: string | null;
  answered_at: string | null;
  response: string | null;
  /** M1.12: structured detail for permission questions (requestID,
   *  patterns, command, scope_folder — the folder a grant covers,
   *  null/absent = exact-path grant; scope_guard — WHY the grant
   *  stayed exact-path (drive root / home folder / inside or contains
   *  a secret store / the breadth limit), present only when refused;
   *  scope_once — how long an "allow once" keeps the folder, e.g.
   *  "this turn"). */
  metadata?: Record<string, unknown> | null;
  /**
   * TOOL_CARDS Step 3 (additive): batched questions on ONE record
   * (the ask_human `questions[]` payload, ≤5). Absent on legacy
   * single-question records — those degrade to the top-level
   * `question` / `options` fields. Render per-question state from
   * the answers array below; never assume all-or-nothing.
   */
  questions?: EscalationQuestion[] | null;
  /**
   * TOOL_CARDS Step 3 (additive): parallel to `questions[]`. Index
   * `i` holds the answer to `questions[i]` (or `null` when still
   * pending). Absent / shorter-than-questions on legacy payloads —
   * readers extend with `null`s. Partials persist WITHOUT resolving
   * the record until every slot is filled (all-at-once flip).
   */
  answers?: (string | null)[] | null;
}

// ---------- Models + rules + config ----------

export interface ModelsConfig {
  providers: Record<string, string[]>;
  all_models?: string[];
  /** Global default (orchestrator + specialists without a model). */
  default?: string | null;
  /**
   * Variant names each harness offers, per qualified model id (model
   * variants, 2026-11-30). A harness that cannot answer (the engine
   * sidecar not running yet) is absent.
   */
  variants?: Record<string, Record<string, string[]>>;
}

export interface HarnessInfo {
  name: string;
  display_name: string;
  command: string;
  version: string;
  providers: string[];
  models: string[];
}

/**
 * Part + contract version matrix (per-part versioning ruling
 * 2026-09-20). From `GET /api/version`: parts identify
 * (backend/engine/web), contracts gate compatibility
 * (engine_protocol, delegation_schema). Null = unreadable server-side.
 */
export interface VersionMatrix {
  backend: string | null;
  engine: string | null;
  web: string | null;
  engine_protocol: string;
  delegation_schema: number;
}

/**
 * Provider credential availability (2026-09-14 credential-ownership:
 * `~/.sweave/credentials.json` canonical). From `GET /api/providers`:
 * the absolute catalog (universe) annotated with availability.
 * Secrets never leave the server — only suffix + tier source.
 */
export interface ProviderAvailability {
  id: string;
  models: string[];
  /** true = credential in some tier, false = none, null = local/keyless. */
  connected: boolean | null;
  /** Credential tier: env | sweave | opencode-legacy (null when unconnected). */
  via: string | null;
  key_suffix: string | null;
  local: boolean;
}

export interface PendingImport {
  provider: string;
  source: string;
  /** Why it is pending ("new in opencode" | "rotated in opencode" | oauth…). */
  reason?: string;
  /** Opencode-store paths that disagree (isolated copy + real store). */
  sources?: string[];
}

export interface Worktree {
  path: string;
  branch: string;
  task_id: string;
  agent: string;
  created_at: string;
  pr_url: string | null;
  pr_number: number | null;
}

// ---------- Session usage (chat detail header) ----------

/**
 * One extendible pill in the chat session-detail bar.
 *
 * The backend owns this list (`sweave/stats/session_usage.py`):
 * new metrics append here with zero frontend changes. The bar
 * renders known keys (`context`/`cost`/`turns`) richly and unknown
 * keys as plain pills — never a crash, never a missing-metric
 * mystery. `display` is pre-formatted server-side; absent on stale
 * servers (readers fall back to `value`).
 */
export interface SessionUsageItem {
  key: string;
  label: string;
  value: number | null;
  display?: string | null;
  hint?: string | null;
  tone?: "default" | "warning" | "critical" | string | null;
}

export interface SessionUsageModelRow {
  model: string;
  turns: number;
  input: number;
  output: number;
  context_used: number;
  context_limit: number | null;
  context_pct: number | null;
  /** Per-model price (additive — absent on stale servers). */
  estimated_cost?: number | null;
  unpriced?: boolean | null;
}

/**
 * One prompt section in the in-depth composition breakdown
 * (chars + share of the composed total).
 */
export interface SessionUsageSection {
  key: string;
  label: string;
  chars: number;
  pct: number;
}

/** Freshest chat turn's prompt makeup (null = no telemetry yet). */
export interface SessionUsageComposition {
  delegation_id: string;
  sections: SessionUsageSection[];
  total_chars: number;
  dropped: Record<string, number>;
}

/** One tool row in the in-depth tool-share breakdown. */
export interface SessionUsageToolRow {
  tool: string;
  calls: number;
  errors: number;
  output_chars: number;
  /** Share of total tool-output volume (0–1). */
  share: number;
}

/** Tool-call share across the session's traces. */
export interface SessionUsageTools {
  total_calls: number;
  total_errors: number;
  output_chars: number;
  by_tool: SessionUsageToolRow[];
}

export interface SessionUsage {
  session_id: string;
  turns: number;
  chat_turns: number;
  task_turns: number;
  tokens: {
    input: number;
    output: number;
    reasoning: number;
    cache_read: number;
    cache_write: number;
    context_input: number;
  };
  price: {
    estimated_cost: number;
    cost_source: "provider" | "rates" | "none";
    unpriced: boolean;
    free: boolean;
  };
  context: {
    used: number;
    limit: number | null;
    model: string | null;
    pct: number | null;
    per_model: SessionUsageModelRow[];
  };
  by_model: SessionUsageModelRow[];
  /** In-depth breakdown (additive — absent/null on stale servers). */
  prompt_composition?: SessionUsageComposition | null;
  tools?: SessionUsageTools | null;
  items: SessionUsageItem[];
  generated_at: string;
}

// ---------- WS envelope ----------

export interface WSEnvelope {
  event: string;
  data: Record<string, unknown>;
  timestamp: string;
}

export type WSHandler = (envelope: WSEnvelope) => void;

/** Session handoff v1 (GET /api/sessions/{id}/handoffs). */
export interface HandoffArtifact {
  kind: "branch" | "pr" | "file" | "delegation";
  ref: string;
}

export interface HandoffReport {
  status: "completed" | "partial" | "abandoned";
  summary: string;
  outcomes: string[];
  artifacts: HandoffArtifact[];
  open_questions: string[];
  cost: { tokens?: number; price?: number | null };
  reported_by: "orchestrator" | "human";
  reported_at: string;
}

/** POST /api/models/regenerate. Optional fields: a stale server omits them. */
export interface ModelSyncReport {
  success: boolean;
  providers: number;
  models: number;
  added: number;
  removed: number;
  /** Removed rows by provider, for this sync only. */
  removed_models?: Record<string, string[]>;
  /** Models models.dev lists that sync leaves out, by reason. */
  excluded?: { deprecated?: number; non_chat?: number };
  /** Saved selections naming a model this sync removed. */
  still_selected?: { used_by: string; model: string }[];
  source: string;
  path: string;
}

export interface HandoffRecord {
  delegation_id: string;
  task: string;
  status: string;
  target_session_id: string | null;
  report: HandoffReport | null;
  /** Set once a turn in the origin session has read the report. */
  report_seen_at?: string | null;
  /** Set when the user detached the target session (link cut, quietly). */
  detached_at?: string | null;
  /** Outgoing only: the target session still exists. A stale server omits it. */
  target_exists?: boolean;
}

export interface IncomingHandoff extends HandoffRecord {
  origin_session_id: string | null;
  origin_name: string | null;
  origin_exists: boolean;
  /** The session's last assistant message: the Send report draft. */
  suggested_summary?: string;
}

/** One specialist's engine conversation inside a session (session-tree
 * spec §3). Keyed by the opaque engine session id, never the name. */
export interface ConversationSummary {
  conversation_id: string;
  agent: string;
  harness: "engine" | "opencode" | "unknown";
  latest_status: string;
  task_count: number;
  last_activity: string;
  /** An older conversation of the same agent (left behind by a rebind). */
  earlier: boolean;
}

export interface ConversationTask {
  delegation_id: string;
  title: string;
  status: string;
  branch: string | null;
  /** Index into `blocks` where this task starts; null when unplaced. */
  block_index: number | null;
  placement: "exact" | "approximate" | "unplaced";
}

/** One block as `render_transcript_blocks` serves it: keyed by the
 * engine's `user_message_id`, with no `id`/`role` (the view adds those). */
export interface ConversationBlock
  extends Omit<TranscriptBlock, "id" | "role" | "tools"> {
  user_message_id?: string | null;
  tools?: TranscriptBlock["tools"];
  /** Detail payload only: the turn's call count when its calls were
   *  dropped because the trace's timeline lists them (2026-11-27). */
  tool_count?: number;
  failed?: boolean;
  error?: string | null;
}

export interface Conversation {
  conversation_id: string;
  agent: string;
  harness: ConversationSummary["harness"];
  transcript_available: boolean;
  blocks: ConversationBlock[];
  tasks: ConversationTask[];
}

export interface SessionHandoffs {
  incoming: IncomingHandoff | null;
  outgoing: HandoffRecord[];
}

export interface HandoffReportInput {
  status: HandoffReport["status"];
  summary: string;
  outcomes?: string[];
  artifacts?: HandoffArtifact[];
  open_questions?: string[];
}

// ---- Spend limits (2026-11-29) ----

export type BillingType = "pay_per_use" | "subscription";
export type SpendPeriod = "day" | "month" | "manual";

export interface SpendGlobal {
  limit_usd: number | null;
  period: SpendPeriod;
  reset_at: string | null;
  window_start: string | null;
  spent_usd: number;
  subscription_usd: number;
  warn_at: number;
  halted: boolean;
}

export interface SpendStatus {
  global: SpendGlobal;
  per_run_default_usd: number | null;
  billing: Record<string, BillingType>;
}

export interface SpendConfigInput {
  global?: { limit_usd?: number | null; period?: SpendPeriod; warn_at?: number };
  per_run?: { limit_usd?: number | null };
}

export interface SessionSpendRun {
  chain_root_id: string;
  spent_usd: number;
  limit_usd: number | null;
  armed: boolean;
  waiting: boolean;
}

export interface SessionSpend {
  run: SessionSpendRun | null;
  global: SpendGlobal;
  meter_visible: boolean;
  run_limit_armed: boolean | null;
  run_limit_override_usd: number | null;
}

export interface SessionSpendPatch {
  spend_meter_visible?: boolean;
  run_limit_armed?: boolean | null;
  run_limit_override_usd?: number | null;
}

export interface ProviderModelRow {
  id: string;
  context: number | null;
  max_output: number | null;
  rates: { input: number | null; output: number | null; cache_read: number | null; cache_write: number | null };
  variants: string[];
}

export interface ProviderDetail {
  id: string;
  connected: boolean;
  via: string | null;
  billing: BillingType;
  models: ProviderModelRow[];
  spend: { today: number; month: number; all_time: number; source: string };
  last_allowance: { billing_source: string; allowance_usd: number | null; seen_at: string } | null;
}

export interface ProviderBalance {
  available: boolean;
  limit_usd?: number | null;
  remaining_usd?: number | null;
  used_usd?: number | null;
  fetched_at?: string;
  error?: string;
}

/** The history summary point (GET/PUT /api/config/history). */
export interface HistorySetting {
  /** null = the model default (default_share_of_context of the window). */
  compact_at_tokens: number | null;
  default_share_of_context: number;
}
