# Session handoff + report — design (v1)

Status: **implemented** (2026-11-05; live engine gate pending, §5). Brainstormed
with the user in sections; sections 1–4 approved in chat. Source of the need:
`docs/GAP_AUDIT_2026-11-03.md` §1.1 (no session ↔ session communication) and
§4 item 4.

## 0. Intent

**What the user asked for:** sessions can hand work to a new session and get a
structured report back — the way Claude Code sessions hand off work. Both the
human and the orchestrator can start a handoff.

**Success:** from session S, the user (button) or S's orchestrator
(`hand_off` tool) creates session T with a brief; T runs as an ordinary
Sweave session the user can open and steer; when T reports (tool or button),
S shows a report card and S's next orchestrator turn sees the report in its
composed prompt.

**Assumptions carried in (stated to the user, not contradicted):** same project
only; T is a normal session with its own orchestrator and specialists; the
report shape is the same contract a future external caller (Prospector) reads.

**Precondition:** the uncommitted 2026-10-02 security pass is committed first
(gap audit G0.1) — this work edits `sweave/mcp/__init__.py`,
`sweave/chat/transcript.py`, `sweave/chat/loop.py` and `sweave-engine/src/`,
all of which that diff touches.

## 1. Record, report, lifecycle

### Record
A handoff is a `Delegation` with `kind="handoff"` (third kind beside `task` /
`chat`; `runtime/delegation_store.py:395`). Delegation schema **v13 → v14**,
additive:

| Field | Value for a handoff |
|---|---|
| `kind` | `"handoff"` |
| `agent` | `"orchestrator"` |
| `parent_task_id` | the originating chat-turn delegation; `None` when the human started it |
| `worktree_path`, `branch` | `None` — T manages its own trees |
| `target_session_id` (new) | T's id |
| `report` (new) | `HandoffReport \| None` |
| `report_seen_at` (new) | `datetime \| None` — set when S's orchestrator consumed the report (§2) |

`Session` gains `handoff_of: str | None` (the handoff delegation id). Session
schema **v2 → v3**, additive (`projects.py:22`). `from_dict` defaults both new
fields to `None`; no data rewrite.

**Invariant owner** (AGENTS.md A3): `HandoffService` is the single writer of
`target_session_id`, `Session.handoff_of`, `report` and `report_seen_at`. Both links are written
once, at creation, and never mutated. Every other surface is a reader.
**Amended 2026-11-22** (`docs/superpowers/specs/2026-11-22-session-tree-specialist-chats-design.md` §6):
`detached_at` (on the delegation, mirrored as `Session.handoff_detached_at`) is the one
permitted later write. `HandoffService.detach` is its sole writer; the links themselves stay
as written, and every reader treats a detached link as absent.

### Report
```
HandoffReport {
  status: "completed" | "partial" | "abandoned"
  summary: str                 # capped at 2,000 chars; longer input rejected
  outcomes: list[str]
  artifacts: list[{kind: "branch" | "pr" | "file" | "delegation", ref: str}]
  open_questions: list[str]
  cost: {tokens: int, price: float | None}   # rolled up from T's turns
  reported_by: "orchestrator" | "human"
  reported_at: datetime
}
```
`cost` is computed by the service from T's turn delegations (the existing
usage ledger fold), never supplied by the caller.

### Lifecycle
1. `queued` → `running` when T is created and the brief is persisted as T's
   first user message (which starts T's first turn through the normal chat
   path).
2. Stays `running` across any number of T's turns, including human-driven ones.
   A turn ending without a report delivers nothing.
3. A report (from `report_back` or **Send report**) sets `report` and moves the
   record to `review`. Exactly one report is accepted; later attempts are
   rejected (`rejected: already reported`).
4. `review` → `done` by the existing human promote endpoint only.
5. Cancel of the handoff, deletion of T, or a declined `confirm` →
   `failed` with a service-written `abandoned` report.

## 2. Entry points, policy, delivery

### HandoffService (`sweave/runtime/handoff.py`, new)
Methods: `create(origin_session, brief, title, mode, initiator)`,
`report(handoff_id, report_fields, reported_by)`, `abandon(handoff_id, reason)`,
`unseen_reports(session_id)`, `mark_seen(handoff_ids)`. Wired once in
`web/state.py`. `chat/loop.py` gains no handoff logic beyond calling
`mark_seen` after a successful turn (one call site).

### Starting a handoff
- **Human:** `POST /api/sessions/{id}/handoffs` `{brief, title?, mode?}` →
  `{delegation_id, target_session_id}`; **Hand off** action in the session
  header. Human-initiated handoffs bypass policy.
- **Orchestrator:** tool `hand_off(brief, title, reason)`:
  - MCP server beside `defer` (`mcp/__init__.py` `_list_tools_handler` +
    dispatcher);
  - engine-native in `sweave-engine/src/sweave.js`, added to
    `SWEAVE_TOOL_NAMES` (`loop.js:594`);
  - both POST to an internal endpoint guarded by the existing MCP token;
  - return lines reuse `defer`'s vocabulary: `queued: <id> session <sid>`,
    `rejected: <reason>`, `escalated: awaiting human confirmation`;
  - offered to the orchestrator role only; specialists never see it.
- **`handoff_policy`:** `auto | confirm | disabled`, resolved session →
  project config → global config → default **`confirm`**. `confirm` files an
  escalation (`kind=question`, audience `human`) through the existing
  `EscalationStore`; approval runs `create`, decline runs `abandon`.
  `disabled` returns `rejected: handoff disabled by policy` and creates nothing.
- **Depth cap:** a session whose `handoff_of` chain is already 2 deep cannot
  hand off (`rejected: handoff depth limit`).

### Reporting
- `report_back(status, summary, outcomes, artifacts, open_questions)` — offered
  only to the orchestrator of a session with `handoff_of` set on the engine.
  **Amendment (2026-11-05):** MCP's tool list cannot vary per session, so on
  opencode it is always listed for the orchestrator and the server answers
  `rejected: not a handed-off session` elsewhere.
- **Send report** button in T calls the same service method with
  `reported_by: "human"`; the form pre-fills `summary` from T's last assistant
  message.

### Delivery to the origin session S
On an accepted report the service:
1. writes `report` on the delegation and moves it to `review`;
2. appends a `system` message to S (`metadata.handoff_report = <delegation_id>`)
   that the UI renders as a report card;
3. emits WS `handoff.reported {session_id, delegation_id}`.

On S's next turn, `chat/transcript.py` adds one "what's new" source:
`unseen_reports(S)`, rendered under a header that labels the content as
untrusted session-authored text (security-pass labelling convention). After a
**successful** turn, `mark_seen` resolves them; a failed turn leaves them
pending. Seen state lives on the delegation (`report_seen_at`), owned by the
service.

**No auto-wake in v1:** a report never starts a turn by itself.

## 3. UI (sweave-web)
- `ProjectSessionTree`: T nests under S with a status pill
  (running / review / done / failed).
- S's thread: a handoff card at the creating turn (links to T); the
  report system message renders as a report card (summary, outcomes,
  artifacts, open questions, link to delegation detail).
- T: banner "Handed off from ‹S›" with the brief, plus **Send report**
  (disabled with a note when S no longer exists).
- `confirm` approvals use the existing escalation lane — no new UI.
- **Amendments (2026-11-05):** the cards and banner live in a `HandoffPanel`
  above the thread rather than inline in the message timeline (the system
  message is persisted, but the thread UI
  does not render system rows, so the card is what the human sees); the panel
  reads a new `GET /api/sessions/{id}/handoffs`; `Session.handoff_origin` (the
  origin session id, written once beside `handoff_of`) lets the sidebar nest T;
  the status pill lives on the origin's card, not in the sidebar (a sidebar row
  has no handoff status, and fetching one per row is not worth it in v1).

## 4. Failure handling
| Case | Behavior |
|---|---|
| Policy `disabled` | `rejected:`, no record |
| `confirm` declined | `failed` + `abandoned` report; S's orchestrator sees it next turn |
| Second report | `rejected: already reported` |
| T deleted / handoff cancelled before report | `failed` + `abandoned`; system note in S |
| S deleted | handoff archived (existing archive cascade); T keeps running; Send report disabled |
| Report write fails | error surfaced to the caller and traced; never swallowed |
| Depth > 2 | `rejected: handoff depth limit` |

## 5. Testing
- pytest `HandoffService`: create writes both links; policy resolution order;
  confirm approve/decline; one-report rule; cancel / T-delete / S-delete paths;
  depth cap; cost rollup.
- pytest migrations: delegation v13→v14, session v2→v3 (old records load
  unchanged).
- pytest composer: unseen reports appear with the untrusted label; marked seen
  only after a successful turn; still pending after a failed one.
- Contract tests: `hand_off` / `report_back` on MCP and engine — return
  vocabulary, orchestrator-only gating, `report_back` only with `handoff_of`.
- Vitest: report card, T banner + Send report, tree nesting.
- Live gate (engine): S hands off → T works → T reports → S's next turn uses
  the report. OpenCode: MCP contract tests only ("engine is the spec").

## 6. Non-goals (v1)
Live messaging between running sessions; auto-wake on report; cross-project
handoffs; specialist-initiated handoffs; memory writes (memory v1 is a separate
sub-project); Prospector's external run API, sandbox, egress and budget
controls (gap audit item 6 — this spec only fixes the shared report shape).

## 7. Risks
- **Naming collision:** "handoff" already names the engine max-steps resume
  note (`read_handoff`, `chat/loop.py:1411`) and the synthesis
  `fire_and_forget_handoff`. This spec's records always carry
  `kind="handoff"`; the plan should rename the two existing uses
  (e.g. `resume_note`, `skip_note`) in a separate first commit (AGENTS.md A2).
- **Composer growth:** the new "what's new" source must respect the existing
  section budget; reports over budget are truncated with a pointer to the
  delegation detail, never dropped silently.
- **Uncommitted base:** see Precondition.
