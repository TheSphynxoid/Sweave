# Session Handoff + Report Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A Sweave session (human button or orchestrator `hand_off` tool) creates a new session from a brief, and gets back one structured report that its next orchestrator turn consumes.

**Architecture:** A handoff is a `Delegation` with `kind="handoff"` pointing at a new `Session` (`handoff_of` back-link). One owner, `HandoffService` (`sweave/runtime/handoff.py`), creates, reports, abandons, and delivers. Reports reach the origin session as a system message + WS event, and enter its next composed prompt through a new "what's new" source; they are marked seen only after a successful turn.

**Tech Stack:** Python 3.11+ / FastAPI / pydantic v2 / pytest; Node ≥18 zero-dep sidecar (`node --test`); React 18 + TS + Vitest.

**Spec:** `docs/superpowers/specs/2026-11-04-session-handoff-design.md` (read it first; this plan argues from it).

**Starting point — invariant owners (AGENTS.md A):**
- `Delegation` records: `DelegationStore` (`runtime/delegation_store.py:678`) is the persistence owner; `HandoffService` is the sole writer of `target_session_id`, `report`, `report_seen_at` and of `Session.handoff_of`.
- `Session` records: `ProjectManager` (`projects.py`) persists; `HandoffService` writes `handoff_of` once at creation.
- Turn execution: `ChatLoop.run_turn` (`chat/loop.py:1623`) — the service only *calls* it.
- Escalations: `EscalationStore` (`runtime/escalation.py`) — used for `confirm`, unchanged.
- Engine wire: `sweave/engine/protocol.py` — one additive optional run field (`handoff_id`), no version bump (precedent: the git tool, DESIGN §4).

## Global Constraints

- Delegation `SCHEMA_VERSION` 13 → **14**; Session `SESSION_SCHEMA_VERSION` 2 → **3**. Both additive; old records load unchanged.
- `kind` values: `"task" | "chat" | "handoff"`.
- `HandoffReport.status`: `"completed" | "partial" | "abandoned"`; `artifacts[].kind`: `"branch" | "pr" | "file" | "delegation"`; `summary` ≤ **2,000** chars (longer → rejected, not truncated); `reported_by`: `"orchestrator" | "human"`.
- `handoff_policy`: `"auto" | "confirm" | "disabled"`, resolved session → project config → global config → default **`"confirm"`**. Human-initiated handoffs bypass policy.
- Handoff depth cap: **2** (`handoff_of` chain length).
- Tool return vocabulary reuses `defer`'s: `queued: …`, `rejected: …`, `escalated: …`.
- `hand_off` / `report_back` are orchestrator-role only; specialists never see them.
- No auto-wake: a report never starts a turn.
- Python: ruff line-length 100, `from __future__ import annotations`. Run `npm run build` after UI changes. Never pipe file content through PowerShell redirection.
- Each task commits on its own; commit message states the question answered and the invariant owner (AGENTS.md A fallback).

## Review Focus

1. **Server restart with a live handoff.** `DelegationStore.recover_interrupted` (`delegation_store.py:814`) fails `running` records on boot; a handoff is a long-lived session link, not a process — it must survive a restart as `running`/`queued`. Pinned in Task 2.
2. **A report lands while the origin session has a turn running.** That turn's prompt was already composed; only reports actually composed into a turn may be marked seen by it. Pinned in Task 8.
3. **T's first turn fails** (provider down, cancelled). The handoff stays `running` and Send report still works — a failed turn is not an abandoned handoff. Pinned in Task 4.
4. **Empty / whitespace brief, or a summary over 2,000 chars.** Rejected with a clear reason, no record created / no report accepted. Pinned in Task 4.
5. **`report_back` from the wrong caller** — a specialist inside T, or T's orchestrator after S was deleted — rejected (`rejected: …`), record unchanged. Pinned in Tasks 4 and 6.

---

### Task 0: Precondition gate (no code)

- [ ] **Step 1:** Run `git -C C:\Users\user\sweave status --short`. Expected: `sweave/security.py` and `sweave/web/auth.py` are tracked (not `??`), and none of `sweave/mcp/__init__.py`, `sweave/chat/transcript.py`, `sweave/chat/loop.py`, `sweave-engine/src/*.js` show ` M` from the 2026-10-02 security pass.
- [ ] **Step 2:** If not, **stop and ask the user** — committing the security pass is their call (gap audit G0.1). Do not stash, reset, or commit it yourself.
- [ ] **Step 3:** Baseline gates: `python -m pytest tests/ -q`, `cd sweave-engine && npm test`, `cd sweave-web && npm test`. Record the counts; later tasks must not reduce them.

### Task 1: Free the word "handoff" (rename, no behaviour change)

**Files:**
- Modify: `sweave/runtime/delegation_store.py:164` (`read_handoff` → `read_resume_note`), `sweave/chat/synthesis.py:67` (`fire_and_forget_handoff` → `fire_and_forget_skip_note`), callers in `sweave/chat/loop.py`, `sweave/runtime/job_runner.py`, `tests/test_m2_1_followup_hardening.py`.

**Interfaces:** Produces `read_resume_note(trace, reason="max_steps") -> dict`, `fire_and_forget_skip_note(skipped) -> str | None`. **Persisted trace event names (`handoff_note`, …) and the engine's `handoffPayload` wire key stay unchanged** — they are on-disk / on-wire data.

- [ ] **Step 1:** Rename symbols and local variables named `handoff`/`handoff_note` in those call sites to `resume_note`/`skip_note`.
- [ ] **Step 2:** `grep -rn "read_handoff\|fire_and_forget_handoff" sweave tests` → no hits.
- [ ] **Step 3:** `python -m pytest tests/ -q` → same count as Task 0, green.
- [ ] **Step 4:** Commit `refactor: rename resume/skip notes to free "handoff" (A2: one word, one referent)`.

### Task 2: Records — Delegation v14, HandoffReport, Session v3

**Files:**
- Create: `sweave/runtime/handoff_types.py` (`HandoffReport`, `HandoffArtifact`, constants)
- Modify: `sweave/runtime/delegation_store.py` (fields, `SCHEMA_VERSION = 14`, `_migrate_v13_to_v14`, `recover_interrupted`), `sweave/projects.py` (`Session.handoff_of`, `Session.handoff_policy`, `SESSION_SCHEMA_VERSION = 3`, `to_dict`/`from_dict`)
- Test: `tests/test_handoff_records.py`

**Interfaces — Produces:**
- `HandoffArtifact(kind: str, ref: str)`; `HandoffReport(status, summary, outcomes: list[str], artifacts: list[HandoffArtifact], open_questions: list[str], cost: dict, reported_by, reported_at: datetime)` with `to_dict()` / `from_dict()`; `HandoffReport.validate(fields: dict) -> str | None` returns a rejection reason or `None`.
- Constants: `HANDOFF_KIND = "handoff"`, `REPORT_STATUSES`, `ARTIFACT_KINDS`, `SUMMARY_MAX_CHARS = 2000`, `HANDOFF_POLICIES = ("auto", "confirm", "disabled")`, `DEFAULT_HANDOFF_POLICY = "confirm"`, `HANDOFF_DEPTH_CAP = 2`.
- `Delegation.target_session_id: str | None = None`, `Delegation.report: HandoffReport | None = None`, `Delegation.report_seen_at: datetime | None = None`.
- `Session.handoff_of: str | None = None`, `Session.handoff_policy: str | None = None`.

- [ ] **Step 1: Write failing tests**

```python
def test_v13_record_loads_as_v14_with_null_handoff_fields(): ...
    # from_dict({..., "schema_version": 13}) -> schema_version 14,
    # target_session_id None, report None, report_seen_at None
def test_handoff_record_round_trips_report():
    # kind="handoff", report with 1 artifact -> to_dict -> from_dict equal
def test_report_validate_rejects_long_summary():
    assert "2000" in HandoffReport.validate({"status": "completed", "summary": "x" * 2001})
def test_report_validate_rejects_unknown_status_and_artifact_kind(): ...
def test_v2_session_loads_with_handoff_of_none(): ...
def test_session_round_trips_handoff_of_and_policy(): ...
def test_recover_interrupted_leaves_handoff_records_alone():
    # store has one running task + one running handoff + one queued handoff
    # recover_interrupted() fails only the task; returns 1
```

- [ ] **Step 2:** `python -m pytest tests/test_handoff_records.py -v` → FAIL (import errors).
- [ ] **Step 3:** Implement. `_migrate_v13_to_v14` uses `setdefault` like `_migrate_v12_to_v13` (`delegation_store.py:665`); register it in the same chain `from_dict` walks. `recover_interrupted` skips `kind == "handoff"`. Update the `kind` comment at `:395` to list three kinds.
- [ ] **Step 4:** Test file passes; full pytest green.
- [ ] **Step 5:** Commit `feat(records): handoff kind, report, session back-link (owner: HandoffService, persisted by DelegationStore/ProjectManager)`.

### Task 3: `handoff_policy` config + resolver

**Files:**
- Modify: `sweave/config/schemas.py:99` (`RoutingConfig.handoff_policy: Literal["auto","confirm","disabled"] = "confirm"`), `sweave/config/manager.py` (project overlay already merges `routing` field-by-field — confirm it carries the new field), `config.example.yaml` (document the key).
- Test: `tests/test_handoff_policy.py`

**Interfaces — Produces:** `resolve_handoff_policy(session: Session, config_manager: ConfigManager, project_dir: Path | None) -> str` in `sweave/runtime/handoff.py` (file created here with only this function).

- [ ] **Step 1: Failing tests**

```python
def test_default_is_confirm(): assert resolve_handoff_policy(s, cm, None) == "confirm"
def test_global_config_overrides_default(): ...      # routing.handoff_policy: auto
def test_project_overlay_overrides_global(): ...     # {project}/.sweave/config.yaml disabled
def test_session_field_overrides_project(): ...      # session.handoff_policy = "auto"
def test_invalid_session_value_is_ignored(): ...     # "yes" -> falls through to project value
```

- [ ] **Step 2:** Run → FAIL.  **Step 3:** Implement (use `ConfigManager.get_for_project`). **Step 4:** Run → PASS.
- [ ] **Step 5:** Commit `feat(config): handoff_policy (owner: ConfigManager; resolver in handoff.py)`.

### Task 4: `HandoffService` core

**Files:**
- Modify: `sweave/runtime/handoff.py`
- Modify: `sweave/web/state.py` (construct once, field `handoff_service`)
- Test: `tests/test_handoff_service.py`

**Interfaces:**
- Consumes: Task 2 types; Task 3 resolver; `ProjectManager.create_session/get_session/append_message/save_session`; `PerProjectDelegationStores.for_project`; `EscalationStore.create(delegation_id=…, question=…, options=…, kind="question", audience="human", metadata=…)`; an injected `start_turn: Callable[[str, str], Awaitable[Any]]` (session_id, user_content) and `publish: Callable[[str, dict], Awaitable[None]]`.
- Produces:

```python
@dataclass
class HandoffOutcome:
    status: Literal["queued", "escalated", "rejected"]
    delegation_id: str | None
    target_session_id: str | None
    reason: str | None

class HandoffService:
    async def create(self, *, origin_session_id: str, brief: str, title: str | None,
                     mode: str | None, initiator: Literal["human", "orchestrator"],
                     reason: str | None = None,
                     caller_delegation_id: str | None = None) -> HandoffOutcome
    async def approve(self, delegation_id: str) -> HandoffOutcome   # confirm -> yes
    async def report(self, *, delegation_id: str, fields: dict,
                     reported_by: Literal["orchestrator", "human"]) -> HandoffOutcome
    async def abandon(self, delegation_id: str, reason: str) -> None
    async def report_for_session(self, *, target_session_id: str, fields: dict,
                                 reported_by: str) -> HandoffOutcome   # looks up handoff_of
    def unseen_reports(self, session_id: str) -> list[Delegation]
    async def mark_seen(self, delegation_ids: list[str]) -> None
```

Behaviour the tests pin (from spec §1–§4):
- `create`: empty/whitespace brief → `rejected: empty brief`; depth (`handoff_of` chain of the origin) ≥ 2 → `rejected: handoff depth limit`; orchestrator initiator with policy `disabled` → `rejected: handoff disabled by policy` and **no record**; `confirm` → record `queued` + escalation (metadata `{"handoff": True}`) → `escalated`; `auto` or human → `_launch`: create T named `title or "Handoff: <first 40 chars of brief>"`, set `T.handoff_of`, record `running` with `target_session_id`, `parent_task_id = caller_delegation_id`, `parent_session_id = origin`, `task = brief`, then `asyncio.create_task(start_turn(T.id, brief))` (never awaited inline — the caller may hold the origin's turn lock).
- A failed/cancelled first turn of T does **not** change the handoff record.
- `report`: record not `running` → `rejected: already reported` (or `rejected: not running`); `HandoffReport.validate` failure → `rejected: <reason>`; origin session gone → `rejected: origin session no longer exists`; otherwise set `report` (cost rolled up from T's `kind="chat"` delegations' recorded tokens/price via the existing usage-ledger helpers), status → `review`, append a `system` message to the origin with `metadata={"handoff_report": delegation_id}` and content = summary, `publish("handoff.reported", {"session_id": origin, "delegation_id": id})`. A write failure raises (traced), never swallowed.
- `abandon`: status → `failed`, report `{status: "abandoned", summary: reason, reported_by: "human"}`, system note in origin if it exists.
- `unseen_reports`: records with `kind="handoff"`, `parent_session_id == session_id`, `report` set, `report_seen_at is None`.

- [ ] **Step 1: Failing tests** (fake `start_turn`/`publish`, tmp project dir):

```python
async def test_human_create_launches_target_and_links_both_ways(): ...
    # outcome.status == "queued"; T.handoff_of == d.delegation_id; d.target_session_id == T.id
    # d.status == "running"; start_turn awaited once with (T.id, brief)
async def test_empty_brief_rejected_without_record(): ...
async def test_disabled_policy_rejects_orchestrator_but_not_human(): ...
async def test_confirm_policy_files_escalation_and_leaves_record_queued(): ...
async def test_depth_cap_rejects_third_level(): ...
async def test_failed_first_turn_keeps_handoff_running(): ...      # start_turn raises
async def test_report_moves_to_review_and_notifies_origin(): ...
    # origin gains system msg with metadata.handoff_report; publish("handoff.reported", ...)
async def test_second_report_rejected(): ...
async def test_report_over_2000_chars_rejected_and_record_unchanged(): ...
async def test_report_when_origin_deleted_rejected(): ...
async def test_abandon_writes_abandoned_report(): ...
async def test_unseen_and_mark_seen(): ...
```

- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement; wire in `state.py` with `start_turn=lambda sid, text: chat_loop.run_turn(session_id=sid, user_content=text)` and `publish=state.publish` (wired after `chat_loop` exists). **Step 4:** Run → PASS; full pytest green.
- [ ] **Step 5:** Commit `feat(runtime): HandoffService (sole writer of handoff links + report)`.

### Task 5: Confirm flow + lifecycle hooks

**Files:**
- Modify: `sweave/web/routers/delegations.py:900` (after `escalation_store.answer` resolves a record whose metadata has `handoff: True`: first option `"approve"` → `handoff_service.approve(id)`, `"decline"` → `abandon(id, "declined by human")`), `sweave/web/routers/projects.py` (session delete: abandon handoffs whose `target_session_id` is the deleted session; archive handoffs whose `parent_session_id` is it — existing archive cascade).
- Test: `tests/test_handoff_lifecycle.py`

**Interfaces:** escalation options for a handoff confirm are exactly `["approve", "decline"]`; question text `"Orchestrator wants to hand off: <brief first 200 chars> — reason: <reason>"`.

- [ ] **Step 1: Failing tests:** `test_approve_answer_launches_target`, `test_decline_answer_abandons`, `test_delete_target_session_abandons_handoff`, `test_delete_origin_session_archives_handoff_and_target_survives`.
- [ ] **Step 2–4:** FAIL → implement → PASS.
- [ ] **Step 5:** Commit `feat(api): handoff confirm + delete cascades (owner: HandoffService)`.

### Task 6: HTTP API (human + internal)

**Files:**
- Create: `sweave/web/routers/handoffs.py` (register in `server.py` with the other routers)
- Test: `tests/test_handoff_api.py`

**Interfaces — Produces:**
- `POST /api/sessions/{id}/handoffs` `{brief, title?, mode?}` → `200 {delegation_id, target_session_id, status}`; `400` on `rejected`; `404` unknown session.
- `POST /api/handoffs/{delegation_id}/report` `{status, summary, outcomes?, artifacts?, open_questions?}` → human report; `409` on `rejected:`.
- `POST /api/handoffs/{delegation_id}/cancel` → `abandon(id, "cancelled by user")`.
- Internal, guarded by `_check_mcp_token` (`routers/mcp.py:48`): `POST /api/mcp/handoffs` `{brief, title, reason, caller_delegation_id}` and `POST /api/mcp/handoffs/report` `{caller_delegation_id, …report fields}` → `{"text": "<queued:|rejected:|escalated: …>"}`. Caller resolution: `caller_delegation_id` → its record must be `kind="chat"` and `agent="orchestrator"` (else `rejected: only the orchestrator can hand off` / `… can report`); session = record's `parent_session_id`; validated with `require_safe_identifier` (`sweave/security.py`).

- [ ] **Step 1: Failing tests:** `test_human_handoff_endpoint`, `test_human_report_endpoint_409_on_second`, `test_cancel_endpoint`, `test_internal_requires_mcp_token`, `test_internal_rejects_specialist_caller`, `test_internal_report_from_non_handoff_session_rejected` (`rejected: not a handed-off session`).
- [ ] **Step 2–4:** FAIL → implement → PASS; `python run.py --check` still 14/14.
- [ ] **Step 5:** Commit `feat(api): handoff routes (thin; HandoffService owns behaviour)`.

### Task 7: MCP tools `hand_off` + `report_back`

**Files:**
- Modify: `sweave/mcp/__init__.py` (`_list_tools_handler` `:638`, `_call_tool_dispatcher` `:782`; handlers beside `_defer` `:268`), `sweave/agents/orchestrator/config.yaml` (tool contract text: when to hand off vs defer — hand off = a separate stream of work you won't wait on; defer = work this turn needs).
- Test: `tests/test_handoff_mcp.py`

**Interfaces:** schemas — `hand_off{brief: str (required), title: str, reason: str (required), caller_delegation_id: str}`; `report_back{status (enum), summary (required), outcomes: [str], artifacts: [{kind (enum), ref}], open_questions: [str], caller_delegation_id}`. Both POST to Task 6's internal routes and return the `text` verbatim via `_result_text`. **Spec amendment (record in the spec's §2 when this lands):** MCP's tool list cannot vary per session, so on the opencode path `report_back` is always listed for the orchestrator and the server rejects it outside a handed-off session; the engine path offers it only when `handoff_id` is set (Task 8).

- [ ] **Step 1: Failing tests:** `test_tools_listed_for_orchestrator`, `test_hand_off_posts_and_returns_text`, `test_report_back_posts_and_returns_text`, `test_bad_caller_id_rejected` (reuse `_caller_id_rejection`).
- [ ] **Step 2–4:** FAIL → implement → PASS; existing `tests/test_m1_6_step1_mcp_server.py` green (update its tool-count pin if it has one).
- [ ] **Step 5:** Commit `feat(mcp): hand_off + report_back tools`.

### Task 8: Engine-native tools + `handoff_id` passthrough

**Files:**
- Modify: `sweave-engine/src/sweave.js` (`SWEAVE_TOOL_DEFS`, `sweaveToolsFor(role, runCtx)`, `callHandOff`, `callReportBack`, `callSweaveTool` switch), `sweave-engine/src/loop.js:594` (`SWEAVE_TOOL_NAMES` gains both), `sweave/engine/protocol.py` (`RUN_REQUEST_OPTIONAL` gains `"handoff_id"`), `sweave/harness/engine.py:~557` (`body["handoff_id"]` from `message.metadata`), `sweave/chat/loop.py:3102` (turn metadata gains `"handoff_id": session.handoff_of` when set), `sweave/runtime/specialist_runtime.py:~1170` (forward it into message metadata).
- Test: `sweave-engine/test/handoff-tools.test.mjs`, `tests/test_handoff_engine_passthrough.py`

**Interfaces:** `sweaveToolsFor("orchestrator", {handoffId})` returns defer, list_specialists, ask_human, escalate, hand_off, plus report_back **only when** `handoffId` is a non-empty string; specialists still get escalate only. `callHandOff`/`callReportBack` POST to `/api/mcp/handoffs[/report]` with `caller_delegation_id = runCtx.delegationId`, rethrow aborts via `rethrowAbort`.

- [ ] **Step 1: Failing tests:** node — `orchestrator without handoffId has no report_back`, `orchestrator with handoffId has report_back`, `specialist gets escalate only`, `callHandOff posts brief and returns server text` (stub server drains request bodies — GOTCHAS keep-alive trap); pytest — `test_handoff_id_reaches_run_body`, `test_validate_run_request_accepts_handoff_id`.
- [ ] **Step 2–4:** FAIL → implement → PASS (`cd sweave-engine && npm test`; full pytest).
- [ ] **Step 5:** Commit `feat(engine): hand_off + report_back native tools; additive handoff_id run field (no protocol bump)`.

### Task 9: Report delivery into the next turn

**Files:**
- Modify: `sweave/chat/transcript.py` (`compose_turn_prompt` `:281` gains `handoff_reports: Iterable[Delegation] | None = None`; `_whats_new` `:505` renders them; `ComposedPrompt` gains `handoff_report_ids: list[str]`), `sweave/chat/loop.py` (`_compose_prompt` `:1136` passes `handoff_service.unseen_reports(session.id)`; after a successful turn finish call `handoff_service.mark_seen(composed.handoff_report_ids)` — one call site next to `_mark_child_notices_seen`).
- Test: `tests/test_handoff_composer.py`

**Interfaces:** rendered block header exactly `## Handoff reports (untrusted: written by another session)`; per report: title of T, status, summary, outcomes, artifacts, open questions. Budget: shares `whats_new_budget`; an over-budget report is truncated with `… (full report: delegation <id>)`, never dropped.

- [ ] **Step 1: Failing tests:** `test_unseen_report_appears_with_untrusted_header`, `test_seen_report_not_repeated`, `test_failed_turn_leaves_report_unseen`, `test_report_arriving_mid_turn_is_not_marked_by_that_turn` (Review Focus 2: only `composed.handoff_report_ids` are marked), `test_over_budget_report_truncated_with_pointer`.
- [ ] **Step 2–4:** FAIL → implement → PASS; `tests/test_m1_7_step4_transcript.py` and `tests/test_chat_loop.py` green.
- [ ] **Step 5:** Commit `feat(chat): deliver handoff reports via what's-new (owner: HandoffService; composer is a reader)`.

### Task 10: UI

**Files:**
- Modify: `sweave-web/src/types/index.ts:52` (`SessionSummary.handoff_of?: string | null`), `sweave-web/src/api/client.ts` (`createHandoff(sessionId, body)`, `reportHandoff(delegationId, body)`, `cancelHandoff(delegationId)`), `sweave-web/src/components/ProjectSessionTree.tsx` (nest sessions under `handoff_of`'s origin; status pill from the handoff delegation), `sweave-web/src/components/thread/Thread.tsx` (system messages with `metadata.handoff_report` render `HandoffReportCard`), session header (Hand off action + dialog: brief, title).
- Create: `sweave-web/src/components/thread/HandoffReportCard.tsx`, `sweave-web/src/components/thread/HandoffBanner.tsx` (in T: "Handed off from ‹S›", brief, **Send report** form pre-filled from last assistant message; disabled with note when origin is gone)
- Test: `sweave-web/src/components/thread/__tests__/Handoff.test.tsx`, tree test beside existing `ProjectSessionTree` tests
- WS: refetch the session + delegations on `handoff.reported`.

- [ ] **Step 1: Failing tests:** `renders report card with summary, outcomes, artifacts, open questions`, `banner shows origin and brief`, `send report posts and disables after success`, `send report disabled when origin missing`, `tree nests handed-off session under origin`.
- [ ] **Step 2–4:** FAIL → implement → PASS; `npm test` exit 0; `npm run build` green.
- [ ] **Step 5:** Commit `feat(web): handoff dialog, banner, report card, tree nesting`.

### Task 11: Docs + live gate

**Files:** `DESIGN.md` (§2 concepts: Handoff; §4 row ✅; §6 roadmap note), `PROJECT_STATE.md` (Current State bullet + gate counts), `AGENTS.md` (key files row for `runtime/handoff.py`), `docs/GOTCHAS.md` (new group "Handoffs": restart survival, mid-turn report rule, MCP list amendment), spec §2 amendment from Task 7, spec status → implemented.

- [ ] **Step 1:** Full gates: pytest, engine `npm test`, web `npm test` + build, `python run.py --check`, ruff 0. Counts ≥ Task 0 baseline.
- [ ] **Step 2: Live gate (engine):** restart the server (`python stop_server.py`, `python start_server.py 8100 127.0.0.1`); in session S ask the orchestrator to hand off a small doc task with policy `auto`; open T, let it work, have T's orchestrator call `report_back`; confirm S shows the card; send one message in S and confirm the trace's composed prompt contains the `## Handoff reports` block and the delegation has `report_seen_at` set. Repeat once with `confirm` (approve via the escalation lane).
- [ ] **Step 3:** Commit `docs: session handoff landed (DESIGN §4, PROJECT_STATE, GOTCHAS)`.
