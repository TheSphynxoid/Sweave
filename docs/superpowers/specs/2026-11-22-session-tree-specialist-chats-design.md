# Session tree, specialist conversations, detach, pop out — design

Date: 2026-11-22. Status: **approved by the user 2026-11-22; implemented 2026-11-22**
(branch `feat/session-tree`; plan `docs/superpowers/plans/2026-11-22-session-tree-specialist-chats.md`;
two amendments recorded in §4.2 and §4.3). Brainstormed with the user in
the session that also detailed change-log Step 3b. This is the first of two
specs; the second (tiered messaging and steering between sessions) builds on
the relations and views this one introduces and is deliberately not here.

## 0. Intent

**Why (user's words, condensed):** transparency. A specialist's work today is
visible only as cards inside the orchestrator's chat. The user wants to see
what every specialist saw and did — its actual conversation — not the
orchestrator's summary of it, and to see how sessions relate to each other.

**Success:**
- The sidebar shows each session as an expandable row; under it, its
  specialists' conversations and its sub-sessions, recursively.
- Opening a specialist row shows that specialist's whole conversation in the
  session, read-only, live while it runs, with a marker at each delegated task.
- Any conversation or sub-session can be popped out into a side panel and
  docked back.
- A sub-session can be detached: the link to its origin is cut, quietly.

## 1. Vocabulary (AGENTS.md A2 — one word, one referent)

| Term | Means | Does NOT mean |
|---|---|---|
| **conversation** | one specialist's continuous engine conversation inside one Sweave session, identified by its **engine session id** | a delegation (one task), or a specialist (a config record) |
| **task marker** | the point in a conversation where one delegation's prompt starts | a separate view or slice |
| **sub-session** | a full Sweave session (own orchestrator) linked to an origin session; today only hand-off creates them | a specialist conversation |
| **pop out / dock** | move a view into the side panel / back into the main view. View state only; no record changes | detach |
| **detach** | cut a sub-session's link to its origin. A record change, one-way | pop out |

## 2. Goals, non-goals, anti-goals

**Goals**
- G1. Session tree with conversations and sub-sessions (§3).
- G2. Read-only specialist conversation view with task markers, live (§4).
- G3. Pop out / dock with one tabbed side panel (§5).
- G4. Detach for sub-sessions (§6).

**Non-goals**
- Typing into a specialist conversation (user ruling 2026-11-22: watch-only
  for now; talking to a specialist is a "steer"-tier message and belongs to
  the messaging spec).
- Any messaging, waking or steering between sessions (second spec).
- Rich transcripts for OpenCode specialists. The engine is the baseline;
  OpenCode is on hold until its V2 API is worth adopting (user, 2026-11-22).
- A real specialist id. Specialists are identified by name today; this spec
  never exposes the name as a key, so adding an id later is a lookup change.
- Reattaching a detached sub-session.
- Orchestrator-initiated detach.
- Multiple side-by-side panels (one tabbed panel for now; the user will judge
  it in use).

**Anti-goals** (would fail the "why" even if it works)
- A thin thread that looks complete. Anything the view cannot show must be
  stated on the view (§4.4).
- Keying anything a URL or the UI holds on a specialist's name (§3.2).
- A second owner for "what this conversation is" (e.g. the UI stitching
  delegation details client-side).

## 3. The tree

### 3.1 What appears under a session

```
▾ Refactor auth              (orchestrator)
    ⚙ backend-specialist     running
    ⚙ reviewer               done
  ▸ Migrate tests            (sub-session, own orchestrator)
      ⚙ backend-specialist
```

- **Conversations**: one row per conversation in the session, labelled with
  the specialist's name and the status of its latest task.
- **Sub-sessions**: nested as today (`ProjectSessionTree.tsx` already nests by
  `handoff_origin`), excluding detached ones (§6).
- Conversation rows load when a session row is expanded, not with the session
  list, so the sidebar's list call stays as cheap as it is now.

### 3.2 Identity: conversations are keyed by engine session id

User concern (2026-11-22): the key must not be the specialist's name. A name
breaks on rename, is inherited by a recreated specialist, and — because
`Session.specialist_sessions[name]` holds only the *current* binding — would
silently swap one conversation for another after a rebind (harness switch, or
the resume guard starting fresh).

**Rule:** the conversation id is the engine session id. It is opaque to the
UI; the name is a label only.

**Source of the list (A1 — the room already answers it):** every delegation
records the engine session it ran in (`Delegation.engine_session_id`, set in
`specialist_runtime.py` ~1164). The conversations of a session are therefore
the distinct `engine_session_id` values over the session's specialist
delegations (`kind="task"`, this session as parent), grouped with their agent
name. This also lists conversations from before a rebind, which the
`specialist_sessions` map alone cannot. *Builder's call (recorded as mine):* a
specialist with more than one conversation shows each as its own row, the
older ones labelled "(earlier)".

### 3.3 API

- `GET /api/sessions/{session_id}/conversations` →
  `[{conversation_id, agent, harness, latest_status, task_count, last_activity}]`.
- Owner: a small reader in the backend over the delegation store; no new
  persisted field.

## 4. Specialist conversation view

### 4.1 API

`GET /api/sessions/{session_id}/conversations/{conversation_id}` →
`{conversation_id, agent, harness, transcript_available, blocks, tasks}`

- `blocks`: `render_transcript_blocks(conversation_id, events)`
  (`sweave/web/transcript_view.py:212`) — it already renders a whole engine
  session, turn by turn, from the engine journal.
- `tasks`: one entry per delegation in this conversation —
  `{delegation_id, title, status, branch, review_link, user_message_id}` —
  placed by matching the delegation's traced `engine_user_message` id to a
  block's `user_message_id` (protocol v3). A delegation without a matching id
  (pre-v3 traces) is placed by order and flagged `placement: "approximate"`.
- 404 when the conversation id is not one of this session's conversations
  (§3.2) — the route never resolves an arbitrary engine session.
- Owner: one backend function; the UI renders, never assembles.

### 4.2 Rendering

- Reuses the orchestrator's thread view, read-only (no composer, no undo,
  rerun or edit affordances). *Builder's call.*
- **Amendment 1 (execution, 2026-11-22):** the view reuses the delegation
  detail's `TranscriptBlockView` (`pages/children/detail/sections.tsx`), not
  the orchestrator's assistant-ui `Thread`. The journal blocks are the
  engine's per-turn records (prompt, reasoning, text, tools, tokens); the
  `Thread` needs a live chat runtime and a message projection this view has
  no use for. The blocks carry `user_message_id` but no `id`/`role`, so the
  view maps `id = user_message_id` and labels them `prompt`. Read-only holds.
- Each task marker is a divider: task title, status, branch, link to the
  delegation's review/detail page.

### 4.3 Live updates

- Reuse the existing child events `specialist.delta` / `specialist.thinking`
  / `specialist.tool` (`sweave/runtime/job_runner.py` ~1968-2043, keyed by
  the child `delegation_id`). The view subscribes for the delegations in its
  `tasks` list; a new delegation in the same conversation triggers a refetch
  (the existing WS invalidation for delegations is enough).
- No new WS event names.
- **Amendment 2 (execution, 2026-11-22):** live updates poll
  `GET .../conversations/{id}` every 4 s while any task in it is `queued` or
  `running` (the delegation detail view's cadence, `LIVE_POLL_MS`), and stop
  once none is. The `specialist.*` stream events are deltas for a running
  bubble; the view renders whole journal blocks, so streaming deltas into it
  would need a second projection of the same turn. Polling stops on its own,
  needs no new event, and the journal stays the one source of the content.

### 4.4 Honest limits shown on the view

- **OpenCode specialist** (`harness != engine`): `transcript_available=false`;
  the view shows the tool rows and final replies the delegation records hold,
  under a banner: "Full transcript unavailable on OpenCode."
- **Missing journal** (pruned or never written): same banner, worded for the
  case.
- **Approximate task placement**: a small marker note on affected dividers.

## 5. Pop out / dock

- One side panel to the right of the main view, holding popped-out views as
  tabs (user ruling 2026-11-22; to be judged in use).

```
┌ sidebar ─────┬ main view ────────────────┬ popped out ─────────────┐
│▾ Refactor    │ Refactor auth             │ [backend ✕] [reviewer ✕] │
│   ⚙ backend  │ orchestrator thread…      │ backend-specialist       │
│   ⚙ reviewer │                           │ ── task: fix login ──    │
│ ▸ Migrate    │                           │ live thread, read-only…  │
└──────────────┴───────────────────────────┴──────────────────────────┘
```

- Any tree row (conversation or sub-session) has a pop-out action; a view
  open in the main area has one too. **Dock** moves the tab's view into the
  main view and closes the tab; ✕ just closes it.
- A popped-out sub-session is the full session view (it has its own
  orchestrator and composer); a popped-out conversation is the read-only
  view.
- Panel state (open tabs, active tab, width) is per browser, kept in
  `localStorage` wrapped in try/catch; losing it loses nothing but layout.
- Owner: a UI store (Zustand), no backend.

## 6. Detach

**Semantics (user rulings 2026-11-22):** cuts the link; quiet — detaching is
itself the clear decision, so no notice goes to the origin.

- **Who:** the user only, from the sub-session's tree row or its hand-off
  panel.
- **Record:** `HandoffService` (sole writer of hand-off links, unchanged)
  gains `detach(delegation_id)`. It writes `detached_at` on the hand-off
  delegation and on the sub-session (`Session.handoff_detached_at`); both
  additive, default `None`. The link fields stay, so "why is this top-level"
  stays answerable. This amends the hand-off spec's "links written once,
  never mutated" — `detached_at` is the one permitted later write.
- **Readers treat a detached link as absent:** the tree (sub-session goes
  top-level), report delivery, "owes a report", `report_back` and the
  **Report back** button (both refuse/disabled with "this session was
  detached").
- **Hand-off record status:** moves to `done` with no report. *Builder's
  call, recorded as mine:* not `failed`/`abandoned`, because the user ruled
  that detach is not an abandonment notice.
- **Origin:** gets no system message and no what's-new block.
- **Detached session:** its hand-off panel shows one line: detached from
  <origin> at <time>.
- **Route:** `POST /api/handoffs/{delegation_id}/detach` (thin; the service
  owns behaviour, as for the other hand-off routes). Idempotent.
- Schema: delegation v14 → v15 and session v3 → v4, additive.

## 7. Approaches considered (user picked 1)

1. **Backend conversation endpoint** keyed by engine session id; UI renders.
   One owner per answer; a new route and tests. **Picked.**
2. **Stitch in the browser** from delegation details. No backend work, but
   each detail already renders the whole engine session, so the UI would
   fetch the same conversation N times and de-duplicate — a second owner.
3. **One session-graph endpoint** returning the whole tree plus threads.
   Fetches threads nobody is viewing and overlaps the session list.

## 8. Invariant owners touched

| Invariant | Owner | Change |
|---|---|---|
| Which conversations a session has | delegation store (`engine_session_id` per delegation); read by the new conversations reader | new reader only |
| What a conversation contains | engine journal, projected by `render_transcript_blocks` | none; new caller |
| Where each task starts in a conversation | the conversation endpoint (traced `engine_user_message` ↔ block `user_message_id`) | new |
| Hand-off link and its detachment | `HandoffService` | adds `detach`, `detached_at` |
| Panel layout | UI store, per browser | new |

## 9. Testing

- Backend: conversations list from delegation records (incl. a rebind → two
  conversations); conversation endpoint blocks + task placement (exact and
  approximate); 404 for a foreign engine session id; OpenCode →
  `transcript_available=false`; detach writes `detached_at`, hides the link
  from delivery/owed-report, refuses `report_back`, idempotent, no origin
  message.
- Frontend (vitest): tree renders conversations + sub-sessions and hides
  detached ones; read-only thread has no composer; banners; pop out / dock /
  close; panel state survives a reload and tolerates `localStorage` throwing.
- Playwright: open a specialist conversation from the tree, pop it out, dock
  it.

## 10. Risks

- **Conversation list cost** on sessions with many delegations: one store
  scan per expand. Acceptable now; index later if measured.
- **Journal growth:** a long-lived conversation renders every turn. The
  existing per-block caps apply; the view may need pagination later.
- **Live events keyed by delegation, view keyed by conversation:** the
  subscription set must grow when a new task starts mid-view (covered by the
  refetch rule in §4.3, and by a test).

## 11. Edge cases settled in the builder check (all marked as the author's calls)

- **Nested specialists** (a specialist that delegates further): every task
  delegation whose `parent_session_id` is this session counts, at any depth.
  Each conversation row shows its agent; nesting specialists under
  specialists is not part of this spec.
- **Delegations with no `engine_session_id`** (pre-v9 records, or a run that
  failed before binding): no conversation row. They stay reachable through
  their delegation detail page, as today.
- **Detaching a sub-session that already reported:** allowed. The report
  already delivered stays in the origin's history; only the link is cut.
- **Detaching a sub-session that has its own sub-sessions:** they stay nested
  under it and move with it.
- **Detaching mid-turn:** allowed; the running turn is unaffected.
- **The orchestrator** is not a conversation row: its conversation is the
  session's main view.

## 12. Left to the builder

Exact component split, row icons and status chips, panel width defaults, the
label for older conversations, and how the thread view is parameterised for
read-only use.
