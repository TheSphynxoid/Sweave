# Session Tree and Specialist Conversations Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Show each session's specialist conversations and sub-sessions in the sidebar tree, render a specialist's whole conversation read-only with task markers, let any row pop out into a tabbed side panel, and let the user detach a sub-session.

**Architecture:** A pure backend reader (`sweave/web/conversations.py`) lists a session's conversations from delegation records (keyed by `Delegation.engine_session_id`) and renders one through the existing `render_transcript_blocks`; a thin router exposes it. `HandoffService` gains `detach`. The UI adds conversation rows to `ProjectSessionTree`, a read-only conversation page built on the existing `TranscriptBlockView`, and a Zustand-backed pop-out panel in `Layout`.

**Tech Stack:** Python 3.14, FastAPI, pydantic v2, pytest (+xdist); React 18, TypeScript, React Query, Zustand, Tailwind, vitest, Playwright.

**Spec:** `docs/superpowers/specs/2026-11-22-session-tree-specialist-chats-design.md` (approved 2026-11-22). Read it first; this plan argues from it.

## Global Constraints

- No route, URL or UI key ever carries a specialist's **name**; conversations are keyed by the opaque engine session id (spec §3.2).
- The conversation view is **read-only**: no composer, no undo / rerun / edit affordances (spec §4.2).
- OpenCode banner copy, exact: `Full transcript unavailable on OpenCode.` (spec §4.4).
- Detach refusal copy, exact: `this session was detached` (spec §6).
- Detach is **quiet**: no system message, no `handoff.reported`, no what's-new block in the origin (spec §6).
- Schema bumps, additive: delegation `SCHEMA_VERSION` 14 → 15 (`detached_at`), session `SESSION_SCHEMA_VERSION` 3 → 4 (`handoff_detached_at`). `from_dict` defaults both to `None`.
- `HandoffService` stays the **only** writer of hand-off links and of both `detached_at` fields.
- No new WS event names for live conversation updates; one new invalidation event `session.detached` for the tree.
- Python: ruff line length 100, `from __future__ import annotations`, pydantic v2. Ruff binary: `C:\Users\user\AppData\Local\Programs\Python\Python312\Scripts\ruff.exe`.
- Every commit message states the question answered and the owner of the invariant touched (AGENTS.md anti-confusion fallback).
- Gates per task: the named tests; before the last commit, `python -m pytest tests -n auto -q`, `cd sweave-web && npm test`, `cd sweave-web && npm run build`, ruff clean.

## Plan amendments to the spec (author's own calls, made while planning)

1. **Renderer.** Spec §4.2 proposed reusing the orchestrator's `Thread` read-only. `Thread` is bound to a Sweave session and the assistant-ui runtime; the renderer that already draws engine transcript blocks is `TranscriptBlockView` in `sweave-web/src/pages/children/detail/sections.tsx:363`. The conversation view reuses that instead. Same intent (one renderer, no composer), smaller change.
2. **Live updates.** Spec §4.3 proposed subscribing to `specialist.delta/tool/thinking`. The UI has no consumer of those events today; the delegation detail view stays live by polling every 4 s while a record is running (`DetailView.tsx:47-67`). The conversation view uses the same polling rule (live while any task is `queued`/`running`). Still no new event names.

Record both in the spec's own text in Task 8.

## Review Focus

1. **A conversation id that belongs to another session or project** (pasted URL, stale tab) must 404, never render someone else's engine session. → Task 2 test `test_foreign_conversation_id_is_404`.
2. **A new task starting while the conversation is open** must appear without a reload. → Task 6 test `refetches while a task is running and shows the new marker`.
3. **`localStorage` throwing or holding corrupt JSON** must leave the panel working and empty. → Task 7 test `panel store survives throwing and corrupt storage`.
4. **Detaching twice, or detaching a hand-off that never launched or already failed**, must be idempotent / a clear refusal, never a half-write. → Task 3 tests `test_detach_is_idempotent`, `test_detach_refuses_unlaunched_and_failed`.
5. **An engine conversation whose journal is missing** must show the banner and still list its tasks. → Task 1 test `test_missing_journal_lists_tasks_and_flags_unavailable`.

---

### Task 1: Conversation reader (backend, pure)

**Files:**
- Create: `sweave/web/conversations.py`
- Test: `tests/test_conversations_view.py`

**Interfaces:**
- Consumes: `Delegation` (`sweave/runtime/delegation_store.py`: `delegation_id`, `kind`, `agent`, `task`, `status`, `branch`, `created_at`, `parent_session_id`, `engine_session_id`); `render_transcript_blocks(engine_session_id, trace_events, *, journal_path)` (`sweave/web/transcript_view.py:212`, blocks carry `user_message_id`); `_read_trace_events(trace_dir, delegation_id)` (`sweave/web/detail_view.py:75`).
- Produces:
  - `harness_of(conversation_id: str) -> Literal["engine", "opencode", "unknown"]` — `eng_` → engine, `ses_` → opencode.
  - `list_conversations(records: Iterable[Delegation], session_id: str) -> list[dict]` — each `{conversation_id, agent, harness, latest_status, task_count, last_activity, earlier: bool}`, newest activity first.
  - `render_conversation(records: Iterable[Delegation], session_id: str, conversation_id: str, *, trace_dir: Path, journal_path: Path | None = None) -> dict | None` — `None` when the id is not one of the session's conversations; else `{conversation_id, agent, harness, transcript_available, blocks, tasks}`; each task `{delegation_id, title, status, branch, block_index: int | None, placement: "exact" | "approximate" | "unplaced"}`.

Membership rule: records with `kind == "task"`, `parent_session_id == session_id`, non-empty `engine_session_id`. `earlier` is `True` for every conversation of an agent except its most recent one. `title` is the first line of `task`, clipped to 80 chars.

- [ ] **Step 1: Write the failing tests** in `tests/test_conversations_view.py`, building `Delegation` objects directly and a tiny journal file per the shape `tests/test_transcript_view.py` already uses:
  - `test_lists_one_row_per_engine_session` — two tasks for `backend` on `eng_a`, one for `reviewer` on `eng_b`, one chat-kind record, one task in another session → two rows; `backend` row has `task_count == 2`.
  - `test_rebind_gives_two_rows_older_marked_earlier` — `backend` on `eng_a` (older) and `eng_c` (newer) → two rows, `eng_a` has `earlier is True`, `eng_c` has `earlier is False`.
  - `test_records_without_engine_session_are_skipped`.
  - `test_render_places_tasks_by_traced_user_message_id` — trace events `{"event": "engine_user_message", "id": "m2"}` for the second task; journal turns `m1`, `m2` → that task `block_index == 1`, `placement == "exact"`.
  - `test_render_places_untraced_tasks_by_order_as_approximate` — no trace ids → tasks take blocks 0, 1 in `created_at` order with `placement == "approximate"`; a third task with no block left → `block_index is None`, `placement == "unplaced"`.
  - `test_render_returns_none_for_foreign_conversation`.
  - `test_opencode_conversation_is_not_transcript_available` — `ses_x` → `harness == "opencode"`, `transcript_available is False`, tasks still listed.
  - `test_missing_journal_lists_tasks_and_flags_unavailable` (Review Focus 5) — `eng_z` with no journal entry → `blocks == []`, `transcript_available is False`, tasks listed.

- [ ] **Step 2: Run to verify they fail**
Run: `python -m pytest tests/test_conversations_view.py -q`
Expected: FAIL (`ModuleNotFoundError: sweave.web.conversations`).

- [ ] **Step 3: Implement the three functions in `sweave/web/conversations.py`.** Placement algorithm (the tests do not fully determine it):

```python
# tasks sorted by created_at; claimed = set()
# pass 1: for each task, first traced engine_user_message id that equals a
#         block's user_message_id -> exact, claim that index
# pass 2: cursor = -1; for each task in order:
#           if exact: cursor = its index; continue
#           next = smallest unclaimed index > cursor
#           if next exists: approximate, claim, cursor = next
#           else: block_index None, unplaced
```
`blocks` is `render_transcript_blocks(...) or []`; `transcript_available = harness == "engine" and bool(blocks)`. Never raises on a missing trace or journal.

- [ ] **Step 4: Run to verify they pass**
Run: `python -m pytest tests/test_conversations_view.py -q`
Expected: 8 passed.

- [ ] **Step 5: Commit**
```bash
git add sweave/web/conversations.py tests/test_conversations_view.py
git commit -m "feat(web): conversation reader keyed by engine session id

Question: which specialist conversations does a session have, and what is in one?
Owner: delegation records (engine_session_id) list them; the engine journal via
render_transcript_blocks is their content. This module only reads."
```

---

### Task 2: Conversation routes

**Files:**
- Create: `sweave/web/routers/conversations.py`
- Modify: `sweave/web/server.py` (import beside the other `sweave.web.routers` imports ~880, add `_conversations_router.router` to the router list ~905)
- Modify: `tests/tiers.py` only if the test spawns a subprocess (it should not)
- Test: `tests/test_conversations_api.py`

**Interfaces:**
- Consumes: Task 1's `list_conversations`, `render_conversation`; `state.project_manager.get_session_meta(session_id)`; the session's project store via `state.delegation_stores.for_project(Path(project.path))` (same resolution `HandoffService` uses); `state.traces_dir`; `require_safe_identifier` (`sweave/security.py`).
- Produces:
  - `GET /api/sessions/{session_id}/conversations` → `list[dict]` (Task 1 row shape).
  - `GET /api/sessions/{session_id}/conversations/{conversation_id}` → Task 1 render shape.
  - 404 for an unknown session or a conversation not in it; 400 for an unsafe identifier.

- [ ] **Step 1: Write the failing tests** using the app/client fixture pattern of `tests/test_handoff_api.py` (auth opt-out is autouse), seeding delegations into the project's store:
  - `test_list_conversations_returns_rows` — two tasks → 200, two rows.
  - `test_get_conversation_returns_blocks_and_tasks`.
  - `test_foreign_conversation_id_is_404` (Review Focus 1) — an `eng_` id that belongs to a task of **another** session → 404.
  - `test_unknown_session_is_404`.
  - `test_unsafe_conversation_id_is_400` — `..%5Cx`.

- [ ] **Step 2: Run to verify they fail**
Run: `python -m pytest tests/test_conversations_api.py -q`
Expected: FAIL (404 on the list route: router not registered).

- [ ] **Step 3: Implement the router** (thin: resolve session → project store → call Task 1) **and register it in `server.py`.**

- [ ] **Step 4: Run to verify they pass**
Run: `python -m pytest tests/test_conversations_api.py tests/test_conversations_view.py -q`
Expected: 13 passed.

- [ ] **Step 5: Commit**
```bash
git add sweave/web/routers/conversations.py sweave/web/server.py tests/test_conversations_api.py
git commit -m "feat(api): session conversation routes, keyed by engine session id

Question: how does the UI reach one specialist conversation without a name key?
Owner: sweave/web/conversations.py answers; the router only resolves the store."
```

---

### Task 3: Detach (backend)

**Files:**
- Modify: `sweave/runtime/delegation_store.py` (field `detached_at: datetime | None = None` beside `report_seen_at`; `to_dict`/`from_dict`; `SCHEMA_VERSION = 15` with a v15 line in the module docstring)
- Modify: `sweave/projects.py` (`Session.handoff_detached_at: datetime | None = None` beside `handoff_origin` ~193; `to_dict` ~306; `from_dict` ~363; `SESSION_SCHEMA_VERSION = 4` with a docstring line)
- Modify: `sweave/runtime/handoff.py` (`detach`; `report` refuses detached; `owed_report_origin` returns `None` when detached; `session_view` leaves detached hand-offs out of `outgoing`)
- Modify: `sweave/web/routers/handoffs.py` (route)
- Test: `tests/test_handoff_detach.py`

**Interfaces:**
- Consumes: `HandoffService._find`, `store.update_if`, `self._pm.get_session_meta` / `save_session`, `self._publish`.
- Produces:
  - `HandoffService.detach(delegation_id: str) -> HandoffOutcome` — outcome `"detached"`, or `_rejected(...)` with reasons `"unknown handoff"`, `"not launched"` (no `target_session_id`), `"already closed"` (status `failed`).
  - Effects: hand-off record `detached_at = now`; if status was `running` → `status="done"`, `completed_at=now`; a reported (`review`) record keeps its status. Target session `handoff_detached_at = now`, saved. Publishes `session.detached` `{project_name, id, origin_id}`. Idempotent: an already-detached record returns `"detached"` and writes nothing.
  - `report(...)` on a detached record → `_rejected("this session was detached", delegation_id)`, checked before every other refusal.
  - `POST /api/handoffs/{delegation_id}/detach` → 200 `{outcome, delegation_id, target_session_id}`; rejected → 409 with the reason, mirroring how the existing `/report` route maps rejections.

- [ ] **Step 1: Write the failing tests** in `tests/test_handoff_detach.py`, reusing the service fixture style of `tests/test_handoff_service.py`:
  - `test_detach_running_handoff_marks_done_and_session` — `detached_at` set on both; record `status == "done"`.
  - `test_detach_is_quiet` — origin message count unchanged; no `handoff.reported` published; `session.detached` published once.
  - `test_detach_is_idempotent` (Review Focus 4) — second call returns `"detached"`, `detached_at` unchanged.
  - `test_detach_refuses_unlaunched_and_failed` (Review Focus 4) — queued with no target → `"not launched"`; failed → `"already closed"`; nothing written.
  - `test_detach_after_report_keeps_review_status`.
  - `test_report_back_refused_after_detach` — reason is exactly `this session was detached`.
  - `test_owed_report_origin_none_after_detach`.
  - `test_session_view_outgoing_excludes_detached` and `incoming["detached_at"]` is set for the target.
  - `test_records_round_trip_new_fields` — old dicts without the fields load as `None`; schema versions are 15 and 4.
  - `test_detach_route_409_on_refusal` via the API client.

- [ ] **Step 2: Run to verify they fail**
Run: `python -m pytest tests/test_handoff_detach.py -q`
Expected: FAIL (`AttributeError: 'HandoffService' object has no attribute 'detach'`).

- [ ] **Step 3: Implement fields, `detach`, the three reader changes and the route.** Claim the write with `store.update_if(..., lambda r: r.detached_at is None and r.target_session_id and r.status != "failed", ...)` so two racing detaches write once.

- [ ] **Step 4: Run to verify they pass, plus the existing hand-off suites**
Run: `python -m pytest tests/test_handoff_detach.py tests/test_handoff_service.py tests/test_handoff_api.py tests/test_handoff_records.py tests/test_handoff_lifecycle.py -q`
Expected: all pass (existing schema-version assertions, if any, updated to 15/4 in this commit).

- [ ] **Step 5: Commit**
```bash
git add sweave/runtime/delegation_store.py sweave/projects.py sweave/runtime/handoff.py sweave/web/routers/handoffs.py tests/test_handoff_detach.py
git commit -m "feat(handoff): detach cuts a sub-session's link, quietly

Question: how does a user end a sub-session's tie to its origin without an
abandonment notice? Owner: HandoffService, still the sole writer of hand-off
links; detached_at is the one later write the link allows (spec amended)."
```

---

### Task 4: UI types, client and invalidation

**Files:**
- Modify: `sweave-web/src/types/index.ts` (add `ConversationSummary`, `ConversationTask`, `Conversation`; `SessionSummary.handoff_detached_at?: string | null`; `detached_at?: string | null` on the hand-off record type)
- Modify: `sweave-web/src/api/client.ts` (beside the hand-off methods ~400)
- Modify: `sweave-web/src/context/wsInvalidations.ts`
- Test: `sweave-web/src/context/__tests__/wsInvalidations.test.ts`, `sweave-web/src/api/__tests__/` (if a client test file exists for hand-off calls, extend it; otherwise skip a client test)

**Interfaces:**
- Produces:
  - `api.listConversations(sessionId: string): Promise<ConversationSummary[]>`
  - `api.getConversation(sessionId: string, conversationId: string): Promise<Conversation>`
  - `api.detachHandoff(delegationId: string): Promise<{ outcome: string; delegation_id: string; target_session_id: string | null }>`
  - Types mirror Task 1's shapes field for field (`placement: "exact" | "approximate" | "unplaced"`, `harness: "engine" | "opencode" | "unknown"`).
  - Query keys used by later tasks: `["conversations", sessionId]`, `["conversation", sessionId, conversationId]`.
  - `session.detached` → `[["sessions", project_name], ["session-handoffs", id], ["session-handoffs", origin_id]]`.

- [ ] **Step 1: Write the failing test** `session.detached invalidates sessions and both handoff panels` in `wsInvalidations.test.ts`.
- [ ] **Step 2: Run** `cd sweave-web && npx vitest run src/context/__tests__/wsInvalidations.test.ts` — Expected: FAIL.
- [ ] **Step 3: Add the types, three client methods and the invalidation case.**
- [ ] **Step 4: Run the same command** — Expected: PASS; `npx tsc --noEmit -p .` clean.
- [ ] **Step 5: Commit** `feat(web): conversation + detach client, session.detached invalidation` (message names the question and that the backend owns both shapes).

---

### Task 5: Tree rows and detach action

**Files:**
- Modify: `sweave-web/src/components/ProjectSessionTree.tsx` (`orderSessionsForTree` ~43; session row rendering ~453)
- Test: `sweave-web/src/components/__tests__/ProjectSessionTree.test.tsx` (create if absent)

**Interfaces:**
- Consumes: Task 4 client methods and query keys.
- Produces:
  - `orderSessionsForTree` treats a session with `handoff_detached_at` as a root.
  - An expanded session row renders its conversation rows from `useQuery(["conversations", id], ...)`, fetched only while expanded. Each row: agent label (+ ` (earlier)` when `earlier`), status chip, link to `/chat/:sessionId/conversations/:conversationId`, and a pop-out button calling Task 7's `openTab` (wire the button in Task 7; render it disabled-free here as a no-op prop `onPopOut?`).
  - Sub-session rows (depth > 0, not detached) get a **Detach** item that calls `api.detachHandoff(session.handoff_of)` after a confirm dialog ("Detach this session? It will stop reporting to <origin>. This can't be undone.").

- [ ] **Step 1: Write failing tests:**
  - `orderSessionsForTree puts a detached sub-session at the top level`.
  - `expanding a session lists its conversations by agent label` (mock `api.listConversations`; assert no fetch before expand).
  - `earlier conversations are labelled`.
  - `detach confirms, calls detachHandoff with handoff_of, and is absent on top-level rows`.
- [ ] **Step 2: Run** `cd sweave-web && npx vitest run src/components/__tests__/ProjectSessionTree.test.tsx` — Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run the same command** — Expected: PASS.
- [ ] **Step 5: Commit** `feat(web): session tree shows conversations; detach sub-sessions`.

---

### Task 6: Read-only conversation view

**Files:**
- Create: `sweave-web/src/pages/conversation/ConversationView.tsx`
- Modify: `sweave-web/src/pages/children/detail/sections.tsx` (export `TranscriptBlockView`, currently module-private at 363)
- Modify: `sweave-web/src/App.tsx` (route `chat/:sessionId/conversations/:conversationId` inside the `Layout` route, with its own `RouteErrorBoundary`)
- Test: `sweave-web/src/pages/conversation/__tests__/ConversationView.test.tsx`

**Interfaces:**
- Consumes: Task 4 `api.getConversation`, `Conversation`; `TranscriptBlockView`.
- Produces: `ConversationView({ sessionId, conversationId }: { sessionId: string; conversationId: string })` — used by the route here and by the panel in Task 7.
  - Header: agent, harness, "read-only".
  - Banner when `!transcript_available`: OpenCode → `Full transcript unavailable on OpenCode.`; engine → `Full transcript unavailable: the engine journal for this conversation is missing.`
  - Blocks in order; before block `i`, a task marker for every task with `block_index === i` (title, status chip, branch, link `/delegations/:id`, and "approximate position" note when `placement === "approximate"`). Tasks with `placement === "unplaced"` listed under the banner/at the end.
  - Polls every 4000 ms while any task is `queued` or `running` (same constant and rule shape as `DetailView.tsx:47-67`); otherwise idle.
  - No composer and no message actions rendered.

- [ ] **Step 1: Write failing tests:**
  - `renders blocks with task markers before their block`.
  - `shows the OpenCode banner with exact copy`.
  - `shows unplaced tasks and approximate notes`.
  - `has no composer or message actions`.
  - `refetches while a task is running and shows the new marker` (Review Focus 2; fake timers, first response one running task, second adds a task).
- [ ] **Step 2: Run** `cd sweave-web && npx vitest run src/pages/conversation` — Expected: FAIL.
- [ ] **Step 3: Implement, export `TranscriptBlockView`, add the route.**
- [ ] **Step 4: Run the same command plus** `npx vitest run src/pages/children` — Expected: PASS (the export changes nothing for the detail page).
- [ ] **Step 5: Commit** `feat(web): read-only specialist conversation view with task markers`.

---

### Task 7: Pop-out panel, dock, and detach in the hand-off panel

**Files:**
- Create: `sweave-web/src/store/panel.ts`
- Create: `sweave-web/src/components/PopoutPanel.tsx`
- Modify: `sweave-web/src/components/Layout.tsx` (render `PopoutPanel` to the right of the outlet when it has tabs)
- Modify: `sweave-web/src/components/ProjectSessionTree.tsx` (wire `onPopOut`)
- Modify: `sweave-web/src/components/thread/HandoffPanel.tsx` (Detach action on the incoming hand-off while not detached; detached line "Detached from <origin name> at <time>." when `incoming.detached_at`)
- Test: `sweave-web/src/store/__tests__/panel.test.ts`, `sweave-web/src/components/__tests__/PopoutPanel.test.tsx`, extend `sweave-web/src/components/thread/__tests__/Handoff.test.tsx`
- E2E: `sweave-web/e2e/conversation-popout.spec.ts`

**Interfaces:**
- Produces:
  - `type PanelTab = { kind: "conversation"; sessionId: string; conversationId: string; label: string } | { kind: "session"; sessionId: string; label: string }`
  - `usePanelStore`: `{ tabs: PanelTab[]; activeIndex: number; openTab(tab: PanelTab): void; closeTab(index: number): void; setActive(index: number): void }`. `openTab` focuses an existing equal tab instead of duplicating. Persisted under `localStorage["sweave.panel.v1"]`; every read and write in try/catch; corrupt or throwing storage → empty state.
  - `PopoutPanel`: tab strip (label + ✕), active tab body (`ConversationView` for conversations; `<Thread sessionId={tab.sessionId} mode=... />` from `components/thread/Thread.tsx:104` for sessions, with mode read from the session summary), **Dock** button that navigates the main view to the tab's route (`/chat/:sessionId/conversations/:conversationId` or `/chat/:sessionId`) and closes the tab.
  - Tree pop-out button and a pop-out button in `ConversationView`'s header call `openTab`.

- [ ] **Step 1: Write failing tests:**
  - `panel store opens, focuses duplicates, closes and persists`.
  - `panel store survives throwing and corrupt storage` (Review Focus 3).
  - `PopoutPanel docks by navigating and closing the tab`.
  - `Handoff panel detaches with confirm and shows the detached line`.
- [ ] **Step 2: Run** `cd sweave-web && npx vitest run src/store src/components` — Expected: FAIL.
- [ ] **Step 3: Implement store, panel, layout slot, wiring, hand-off panel changes.**
- [ ] **Step 4: Run the same command** — Expected: PASS.
- [ ] **Step 5: Write the e2e** `open a conversation from the tree, pop it out, dock it` following the existing specs' mock-server setup in `sweave-web/e2e/`; assert visibility with `offsetParent`, capture `pageerror`.
- [ ] **Step 6: Run** `cd sweave-web && npm run test:e2e -- conversation-popout` — Expected: PASS.
- [ ] **Step 7: Commit** `feat(web): pop out / dock panel; detach from the hand-off panel`.

---

### Task 8: Docs and full gates

**Files:**
- Modify: `docs/superpowers/specs/2026-11-22-session-tree-specialist-chats-design.md` (record plan amendments 1–2 in §4.2/§4.3; status → "implemented <date>")
- Modify: `docs/superpowers/specs/2026-11-04-session-handoff-design.md` (§1 owner paragraph: `detached_at` is the one permitted later write, pointing at the new spec)
- Modify: `DESIGN.md` §4 (new row "Session tree + specialist conversations + pop out" ✅; amend the hand-off row with detach)
- Modify: `PROJECT_STATE.md` ("What Works" entry)
- Modify: `docs/GOTCHAS.md` only if something bit during execution
- Modify: `AGENTS.md` test-count line if the counts it quotes changed materially

- [ ] **Step 1: Re-read each doc from disk, then edit** (AGENTS.md doc-editing discipline; write bytes with Python, never PowerShell redirection).
- [ ] **Step 2: Run the full gates**
  - `python -m pytest tests -n auto -q` — Expected: all pass (≈1,830).
  - `C:\Users\user\AppData\Local\Programs\Python\Python312\Scripts\ruff.exe check .` — Expected: 0 errors.
  - `cd sweave-web && npm test` — Expected: all pass, exit 0.
  - `cd sweave-web && npm run build` — Expected: success.
  - `python run.py --check` — Expected: 14/14.
- [ ] **Step 3: Commit** `docs: session tree + specialist conversations landed` (names the owners: delegation store lists, journal is content, HandoffService owns detach).
