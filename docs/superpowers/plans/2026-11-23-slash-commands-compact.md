# Slash Commands and Visible `/compact` Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A `/` command surface in the chat box with a built-in `/compact [focus]` (native engine only) and `/skill-name args`, and every compaction (manual or automatic) visible in the thread as it happens.

**Architecture:** The engine learns one optional `/run` field (`compact`) and one event name (`compaction`, phased); the compaction block in `loop.js` becomes one function both triggers call. Python gets a command registry (`sweave/chat/commands.py`), a list route, a `command` field on the existing message route, and forwards compaction events to the chat WebSocket and the transcript. The UI adds a `/` menu to the composer and a compaction block to the thread.

**Tech Stack:** Node (zero-dep engine, `node:test`), Python 3.11+ / FastAPI / pydantic v2 / pytest, React 18 + TS + vitest.

**Spec:** `docs/superpowers/specs/2026-11-23-slash-commands-compact-design.md`

**Execution (standing method, AGENTS.md "Dogfooding"):** built by Sweave on the isolated dogfood server, one run per group below, cherry-picked to master by the operator between runs (the server is rebuilt on the new master before the next run).

| Run | Tasks | Why grouped |
|---|---|---|
| 1 | Task 1 (engine) + Task 2 (registry, skills) | Independent: no shared files or interfaces. The brief says so, to test again whether the orchestrator runs them in parallel (the parallel1 finding). |
| 2 | Task 3 (Python compact wiring) | Consumes Task 1's run field and events. |
| 4 | Task 4 (UI) + live gate | Consumes Task 2's list route and Task 3's WS events. Was run 3; moved to run 4 by user ruling 2026-11-28 (run 3 builds `docs/CLI_PLAN.md`). |

## Global Constraints

- `/compact` is native-engine only; on any other harness it is listed with `available: false` and reason `"compaction needs the native engine"`.
- No engine protocol version bump: `PROTOCOL_VERSION` stays `"4"`; `compact` is an additive optional run field and `compaction` an additive event name, mirrored in `serve.js`.
- The engine journal (`session.messages`) is never rewritten; compactions stay records in `session.compactions` (A2b).
- A manual compaction never runs while a turn runs on the same session (409 via the existing `TurnActiveError`).
- The persisted user message for a skill command is exactly what the user typed (`/name args`); only the model's prompt carries the skill body.
- `focus` is a string of at most 2000 characters, only ever appended to the summary instruction.
- Skill bodies come only from `discover_skills` roots (project, global, built-in), never from a path in a request.
- Repo rules: ruff line-length 100, `from __future__ import annotations`, commit messages carry `Question:` and `Owner:` lines, never `git merge`.
- New route and skill injection get rows in `docs/SECURITY_PLAN.md` in the same change, each with a pinned test.

## Review Focus

1. A `/`-prefixed line that is not a command (`/usr/bin/env python fails`) must send as plain text, not 400 — Task 4 test `unknown slash text sends as a plain message`, Task 2 test `test_unknown_command_is_400_and_persists_nothing` covers only the explicit `command` field.
2. A compaction transcript entry must never be fed back into a composed prompt (the M1.7 transcript composition reads session messages) — Task 3 test `test_compaction_entry_is_not_in_the_composed_transcript`.
3. `/compact` on a session that has never run a turn (no engine session yet) must answer "nothing to compact", not error — Task 3 test `test_compact_on_a_fresh_session_is_skipped`.
4. A user aborting during a manual compaction must leave no compaction record and the session usable — Task 1 test `abort during a manual compaction records nothing`.
5. A skill whose name equals `compact` must not shadow the built-in — Task 2 test `test_builtin_shadows_a_same_named_skill`.

---

### Task 1: Engine — `compact` run field and `compaction` events

**Files:**
- Modify: `sweave-engine/src/sessions.js` (`compactionPlan`, `COMPACTION_INSTRUCTION` use)
- Modify: `sweave-engine/src/loop.js` (extract the compaction block into `runCompaction`; manual path; events)
- Modify: `sweave-engine/src/serve.js` (`validateRun`, compact-only runs, vocabulary mirror)
- Modify: `sweave/engine/protocol.py` (`TRACE_EVENT_NAMES` + `"compaction"`, `RUN_REQUEST_OPTIONAL` + `"compact"`, validation)
- Test: `sweave-engine/test/compaction.test.mjs`, `tests/test_engine_tools.py`, the protocol drift test that compares `serve.js` and `protocol.py`

**Interfaces:**
- Produces (run body): optional `compact: { focus?: string }`; when present, `composed_prompt` may be `""` and no user message is appended.
- Produces (SSE): `{"event":"compaction","phase":"started","id":str,"trigger":"manual"|"auto","focus"?:str}`, `{"phase":"reasoning","id","text"}`, `{"phase":"text","id","text"}`, `{"phase":"done","id","coveredMessages":int,"filesRead":int,"filesChanged":int,"fallback":bool,"summary":str}`, `{"phase":"skipped","reason":str}`. The existing `step.boundary` reason `compaction` is still emitted (cost record) on `done`.
- Produces (sessions.js): `compactionPlan(entries, budget, liveMessageId, opts = {})`; `opts.manual === true` skips the `COMPACT_AT_FRACTION` threshold and keeps as tail only the newest complete step (from the last assistant entry onward), never starting the kept range with a tool result; returns `null` when nothing would be covered.

- [ ] **Step 1: Write the failing unit tests** in `compaction.test.mjs`:
  - `manual plan ignores the threshold` — 3 small read steps (far under 0.8 × 1000), `compactionPlan(entries, budget, null, { manual: true })` is non-null, `throughId` is before the last assistant entry.
  - `manual plan keeps the newest step and never starts on a tool result` — the entry after `throughId` has `role === "assistant"`.
  - `manual plan on a history with one exchange is null` — `[u0, a1]` → `null`.
- [ ] **Step 2: Run** `cd sweave-engine && node --test test/compaction.test.mjs` — Expected: the three new tests FAIL.
- [ ] **Step 3: Implement** `opts.manual` in `compactionPlan` (pins unchanged).
- [ ] **Step 4: Run** the same command — Expected: all compaction tests PASS.
- [ ] **Step 5: Write the failing integration tests** in `tests/test_engine_tools.py` (reuse the existing stub: `STUB["compact_reply"]`, `STUB["compact_fail"]`, `STUB["compactions"]`; extend the stub so a compaction request can stream reasoning):
  - `test_compact_run_compacts_without_a_user_message` — after a 6-step session, a `/run` with `compact: {}` and `composed_prompt: ""`: `STUB["compactions"]` has 1 entry; the engine session's journal gained no user message; SSE has `compaction` phases `started`, then ≥1 `text`, then `done` with `coveredMessages > 0`; the run ends `done`.
  - `test_compact_focus_reaches_the_summary_request` — `compact: {"focus": "keep the API decisions"}`: the recorded compaction request's last message contains `keep the API decisions`.
  - `test_compact_with_nothing_to_cover_is_skipped` — a fresh session: one `compaction` event with `phase == "skipped"`, no `STUB["compactions"]` entry, run ends `done`.
  - `test_failed_manual_summary_falls_back` — `STUB["compact_fail"] = True`: `done` has `fallback: true`, run ends `done`.
  - `test_auto_compaction_emits_the_same_events` — extend `test_compaction_keeps_the_prefix_stable_past_the_budget` to assert each compaction produced `started` (trigger `auto`) and `done`.
  - `test_abort_during_a_manual_compaction_records_nothing` (Review Focus 4) — stub delays the compaction reply; `/abort` mid-call; the session's `compactions` is unchanged and a following normal `/run` succeeds.
  - `test_bad_compact_field_is_400` — `compact: "x"` and `compact: {"focus": "a" * 2001}` → 400 `bad:compact`.
- [ ] **Step 6: Run** `python -m pytest tests/test_engine_tools.py -q -k "compact"` — Expected: the new tests FAIL.
- [ ] **Step 7: Implement.** In `loop.js`, extract `async function runCompaction({ session, effective, plan, trigger, focus, emit, signal, ... })` from today's inline block (the summary request is the same history + defs + `COMPACTION_INSTRUCTION`, plus `"\n\nFocus from the user: " + focus` when focus is set); wire the summary call's `onReasoning`/`onToken` to `compaction` `reasoning`/`text` events; emit `started` before and `done` after (`summary` = the stored summary). The automatic path calls it with `trigger: "auto"`. A run with `body.compact` computes `compactionPlan(..., { manual: true })`, runs `runCompaction` with `trigger: "manual"` or emits `skipped` (`reason: "nothing to compact"`), then ends the run with `done` without a model step. Abort during the call throws before `store.addCompaction` (today's behaviour — keep it). `validateRun` + `protocol.py` accept `compact` (object; `focus` optional string ≤ 2000) and make `composed_prompt` optional only when `compact` is present. Add `"compaction"` to both vocabularies.
- [ ] **Step 8: Run** `cd sweave-engine && npm test` and `python -m pytest tests -n auto -q` — Expected: all pass (the 3 known `models.yaml` failures in a fresh worktree excepted, by name).
- [ ] **Step 9: Commit** — `engine: /run compact field and visible compaction events` with `Question:` (how does a user compact now, and how does anyone see a compaction happen?) and `Owner:` (sessions.js owns what a compaction covers; protocol.py owns the vocabulary, serve.js mirrors it).

### Task 2: Command registry, list route, skills as commands

**Files:**
- Create: `sweave/chat/commands.py`
- Modify: `sweave/api/projects.py` (`MessageCreate.command: dict | None = None`)
- Modify: `sweave/web/routers/projects.py` (`GET /api/sessions/{session_id}/commands`; `command` handling in `api_add_message`)
- Modify: `sweave/chat/loop.py` (`run_turn(..., skill_prompt: str | None = None)`)
- Modify: `docs/SECURITY_PLAN.md` (rows: commands route; skill-body injection)
- Test: `tests/test_commands.py` (unit), `tests/test_commands_route.py`

**Interfaces:**
- Consumes: `discover_skills(project_dir, ...)` and `read_skill_body(name, ...)` in `sweave/chat/context.py`.
- Produces:
  - `@dataclass(frozen=True) class Command: name: str; kind: Literal["builtin", "skill"]; description: str; available: bool; reason: str | None`
  - `BUILTIN_COMMANDS: dict[str, str] = {"compact": "Summarize the conversation so far to free context. Optional: what to focus on."}`
  - `list_commands(*, project_dir: Path | None, harness: str | None, turn_active: bool) -> list[Command]` — built-ins first (sorted), then skills (sorted). `compact` is unavailable when `harness` is not the native engine (reason `"compaction needs the native engine"`) or `turn_active` (reason `"a turn is running"`). A skill named like a built-in is listed `available=False`, reason `"shadowed by the built-in /<name>"`.
  - `resolve_command(name: str, commands: list[Command]) -> Command | None`
  - `compose_skill_prompt(name: str, body: str, args: str) -> str` — `"[skill /{name}]\n\n{body}\n\n{args}"`, the args line omitted when empty.
  - Route: `GET /api/sessions/{id}/commands` → `{"commands": [ {name, kind, description, available, reason}, ... ]}`.
  - Route: `POST /api/sessions/{id}/messages` with `command: {"name": str, "args": str}` — a skill runs `run_turn(user_content=message.content, skill_prompt=compose_skill_prompt(...))`; `compact` is dispatched to `ChatLoop.run_compact` (Task 3; until it lands, the route returns 501 `"compact not wired yet"`); unknown/unavailable → 400 with the reason, nothing persisted.
  - `ChatLoop.run_turn(..., skill_prompt=...)`: the persisted user message keeps `user_content`; the orchestrator prompt uses `skill_prompt` in its place.

- [ ] **Step 1: Write the failing unit tests** (`tests/test_commands.py`, tmp project with `skills/review-diff/SKILL.md` and `skills/compact/SKILL.md`):
  - `test_lists_builtins_then_skills` — names `["compact", "compact", "review-diff"]` in that order by kind; first is `builtin`.
  - `test_compact_unavailable_off_engine` — `harness="opencode"` → `available is False`, reason `"compaction needs the native engine"`.
  - `test_compact_unavailable_during_a_turn` — `turn_active=True` → reason `"a turn is running"`.
  - `test_builtin_shadows_a_same_named_skill` (Review Focus 5) — the skill `compact` is `available=False`, reason `"shadowed by the built-in /compact"`; `resolve_command("compact", ...)` returns the built-in.
  - `test_compose_skill_prompt` — exact string for args `"src/"` and for empty args.
- [ ] **Step 2: Run** `python -m pytest tests/test_commands.py -q` — Expected: FAIL (module missing).
- [ ] **Step 3: Implement** `sweave/chat/commands.py` per Interfaces. "Native engine" is the harness value the runtime uses for the sweave engine (read it from `sweave/harness/detect.py` / the engine harness name constant; do not hard-code a second spelling).
- [ ] **Step 4: Run** the same command — Expected: PASS.
- [ ] **Step 5: Write the failing route tests** (`tests/test_commands_route.py`, the existing app/test-client fixtures and a stubbed `ChatLoop` turn runner):
  - `test_commands_route_lists_for_the_session` — 200, `commands[0]["name"] == "compact"`.
  - `test_skill_command_persists_typed_text_and_sends_the_body` — POST `{"role":"user","content":"/review-diff src/","command":{"name":"review-diff","args":"src/"}}`: the persisted user message content is `/review-diff src/`; the prompt the runner received starts with `[skill /review-diff]` and contains the SKILL.md body.
  - `test_unknown_command_is_400_and_persists_nothing` — `command.name="nope"` → 400; the session's message count unchanged.
  - `test_unavailable_command_is_400_with_reason` — `compact` on a non-engine session → 400 containing `"compaction needs the native engine"`.
- [ ] **Step 6: Run** `python -m pytest tests/test_commands_route.py -q` — Expected: FAIL.
- [ ] **Step 7: Implement** the route, `MessageCreate.command`, and `run_turn(skill_prompt=...)`. Add the two `SECURITY_PLAN.md` rows pointing at `test_unknown_command_is_400_and_persists_nothing` and `test_skill_command_persists_typed_text_and_sends_the_body`.
- [ ] **Step 8: Run** `python -m pytest tests -n auto -q` and `ruff check .` — Expected: green (known `models.yaml` failures excepted, by name).
- [ ] **Step 9: Commit** — `chat: command registry, /commands route, skills as slash commands` with `Question:` / `Owner:` (`sweave/chat/commands.py` owns which commands exist and whether one is available).

### Task 3: Python — `/compact` wiring and the compaction transcript entry

**Files:**
- Modify: `sweave/harness/engine.py` (`send(..., on_compaction=None)`; forward `compact` from `message.metadata` into the run body; trace `compaction` events)
- Modify: `sweave/runtime/specialist_runtime.py` (`run(..., on_compaction=None, compact: dict | None = None)`)
- Modify: `sweave/chat/loop.py` (`run_compact`, `chat.compaction` WS events, transcript entry, auto-compaction entries inside normal turns)
- Modify: `sweave/web/routers/projects.py` (replace Task 2's 501 with `run_compact`)
- Test: `tests/test_chat_compact.py`

**Interfaces:**
- Consumes: Task 1's run field and SSE events; Task 2's route dispatch and `list_commands`.
- Produces:
  - `ChatLoop.run_compact(*, session_id: str, focus: str) -> dict` — runs under the per-session lock (raises `TurnActiveError` when a turn is active); returns the persisted compaction entry.
  - WS `chat.compaction`: `{"session_id", "compaction_id", "phase", "text"?, "trigger"?, "focus"?, "covered"?, "files_read"?, "files_changed"?, "fallback"?, "summary"?, "reason"?}` — `reasoning`/`text` deltas through a coalescer like `chat.thinking`.
  - Transcript entry: `append_message(session_id, "system", summary_or_reason, metadata={"kind": "compaction", "compaction": {"id", "trigger", "focus", "summary", "thinking", "covered", "files_read", "files_changed", "fallback", "skipped_reason"}})`; for an automatic compaction inside a turn, appended before that turn's assistant message.

- [ ] **Step 1: Write the failing tests** (`tests/test_chat_compact.py`, harness stubbed at the `send` boundary so it replays a scripted SSE list):
  - `test_compact_command_persists_one_compaction_entry_and_no_user_message` — POST `command: {"name":"compact","args":"keep decisions"}`: messages gained exactly one `system` entry with `metadata.kind == "compaction"`, `focus == "keep decisions"`, `trigger == "manual"`; no user message; the harness received `metadata["compact"] == {"focus": "keep decisions"}`.
  - `test_compaction_events_stream_over_ws` — the WS recorder saw `chat.compaction` phases `started`, `reasoning`, `text`, `done` in order.
  - `test_compact_on_a_fresh_session_is_skipped` (Review Focus 3) — scripted `skipped`: the entry has `skipped_reason == "nothing to compact"`; status 200.
  - `test_compact_during_a_turn_is_409` — an active turn → 409.
  - `test_auto_compaction_inside_a_turn_is_recorded_before_the_reply` — a normal turn whose SSE carries `compaction` `started`/`done` (trigger `auto`) before tokens: the compaction entry precedes the assistant message.
  - `test_compaction_entry_is_not_in_the_composed_transcript` (Review Focus 2) — after a compaction entry, the next turn's composed prompt does not contain the summary text.
- [ ] **Step 2: Run** `python -m pytest tests/test_chat_compact.py -q` — Expected: FAIL.
- [ ] **Step 3: Implement** per Interfaces. The compact run uses the model the session's next turn would use and the orchestrator's engine session; it sends `composed_prompt=""` and no user message is persisted.
- [ ] **Step 4: Run** `python -m pytest tests -n auto -q` and `ruff check .` — Expected: green.
- [ ] **Step 5: Commit** — `chat: /compact runs a compact-only engine turn; compactions land in the transcript` with `Question:` / `Owner:` (sessions.js owns the compaction; ChatLoop owns the transcript entry, one writer).

### Task 4: UI — `/` menu and the compaction block

**Files:**
- Modify: `sweave-web/src/pages/chat/Composer.tsx` (menu, `command` on send)
- Create: `sweave-web/src/pages/chat/SlashMenu.tsx`
- Modify: `sweave-web/src/lib/chat/runtime.ts` / `useSweaveChatRuntime.ts` (`chat.compaction` events; render persisted entries)
- Create: `sweave-web/src/components/thread/CompactionBlock.tsx`; wire it in `Thread.tsx`
- Test: `sweave-web/src/pages/chat/__tests__/SlashMenu.test.tsx`, `sweave-web/src/components/thread/__tests__/CompactionBlock.test.tsx`

**Interfaces:**
- Consumes: `GET /api/sessions/{id}/commands`; POST `command: {name, args}`; WS `chat.compaction`; transcript entries with `metadata.kind === "compaction"` (Task 3).
- Produces: `parseSlash(text: string, commands: Command[]): { name: string; args: string } | null` — returns a match only for a known, available command at the start of the text.

- [ ] **Step 1: Write the failing tests:**
  - `menu opens on a leading slash and filters` — typing `/co` shows `compact` and not `review-diff`; unavailable rows show their reason and cannot be selected.
  - `enter fills the command and keeps args` — select `compact`, type `keep decisions`, send: the POST body has `command: {name: "compact", args: "keep decisions"}`.
  - `unknown slash text sends as a plain message` (Review Focus 1) — `/usr/bin/env python fails` posts with no `command` field.
  - `compaction block streams thinking then folds the summary` — fed `started`, `reasoning("thinking…")`, `done(summary "S", covered 12, files_read 3)`: running state shows "Compacting conversation (manual)" and the thinking; done shows "Compacted 12 messages · 3 files" with the summary collapsed.
  - `fallback and skipped render` — fallback badge visible; skipped shows the reason muted.
- [ ] **Step 2: Run** `cd sweave-web && npx vitest run src/pages/chat src/components/thread` — Expected: FAIL.
- [ ] **Step 3: Implement** per Interfaces (reuse the Thinking block's rendering for the live thinking).
- [ ] **Step 4: Run** `cd sweave-web && npm test && npm run build` — Expected: all pass, build succeeds.
- [ ] **Step 5: Commit** — `ui: slash menu and visible compaction block` with `Question:` / `Owner:`.

### Live gate (operator, after run 3 is cherry-picked)

On the rebuilt dogfood server: in a session with a few turns, type `/` (menu shows `compact` and the project's skills), run `/compact keep the decisions`, watch the block stream thinking and then fold; send one more message and record that step's cache-read share in `docs/HARNESS_HARDENING_PLAN.md` (the first real post-compaction measurement A2b lacks). Update `DESIGN.md` §4 status and `PROJECT_STATE.md`.

## Execution log

### Run 1 (2026-11-23/24, server `0218360`): Tasks 1 + 2, done

Session `dogfood-cmds1-20261123-224637-cef496`, branch `dogfood/cmds1`.
The orchestrator dispatched both tasks **in parallel** (the first
time; in parallel1 it ran them one after the other) and ended its turn
without waiting. Cherry-picked as `673ca5c` (Task 2) and `1a2f707`
(Task 1), then operator fixes on master (below).

| Delegation | Steps | Input | Cache | Time | Tools | `bash` | Compactions | Asks | Ended |
|---|---|---|---|---|---|---|---|---|---|
| orchestrator | 8 | 0.15M | 79% | 0 min | 10 | 0 | 0 | 0 | done |
| software-engineer (Task 1) | 437 | 77.48M | 100% | 1h23 | 444 | 301 | 0 | 0 | review |
| backend-specialist (Task 2) | 168 | 22.58M | 99% | 31 min | 171 | 70 | 0 | 0 | review |

Human stops: 0. Gates in the run's worktree: engine 154, pytest 2086
plus the 3 known `models.yaml` failures, ruff clean. The suite took
5.5 min there, but master took 5.9 min under the same load the same
hour (it was 93 s the day before): machine load, not the branch.

Findings:
1. **Shared tree and a prompt that claimed isolation.** Both
   specialists had `worktree_policy: none` (the dogfood home), so they
   shared the project root. The Task 1 specialist's custom prompt says
   "isolated git worktree", and it ran `git stash` / `pop` ~34 times on
   the shared tree to A/B a timing race in its own test. Ruling 8 of
   `docs/HARNESS_HARDENING_PLAN.md` (2026-11-24) answers it: the
   orchestrator asks parallel or sequential; Sweave states true
   workspace facts and does not constrain.
2. **No reviewer ran.** `ChatLoop._backstop_uncovered_reviews` runs
   once at the end of the orchestrator's turn and covers only children
   already in `review`. A fire-and-forget dispatch ends the turn while
   the children run, so nothing reviews them when they settle. The
   operator review was the only gate. **Fixed on master (2026-11-25):**
   `JobRunner._transition` calls `ChatLoop.review_entered` on every
   entry into `review`; a direct child of a chat turn that is already
   `done` gets the backstop then. A still-running turn keeps the
   turn-end path (the orchestrator may dispatch a reviewer itself).
   Both triggers go through `_backstop_review_target`, whose claim set
   keeps them from spawning two reviewers for one child.
3. **Test defect (Task 1), fixed on master.** `_journal_settled` only
   stopped early on a message count: two tests always waited the full
   10 s, one "nothing recorded" check passed trivially, and the compact
   run test could read the shard before the compaction record landed.
   It now takes an `until` condition (`_msgs_at_least`,
   `_has_compactions`); a negative check waits for a positive flush
   signal first.
4. **Interface nit (Task 1), fixed on master.** The `reasoning` and
   `text` compaction events lacked the `id` the interface names; every
   phase now carries it (pinned in
   `test_compact_run_compacts_without_a_user_message`).
5. **For Task 3: a rerun of a skill turn loses the skill.** The
   persisted user message is the typed `/name args` (by design), and a
   rerun or edit-and-resend recomposes from it, so the model sees the
   typed line without the SKILL.md body. Task 3 (or a follow-up) should
   re-expand a skill command on rerun, e.g. by keeping
   `{command: {name, args}}` in the user message's metadata.
   **Done in run 2** (`1eae150`).

### Run 2 (2026-11-26, server `3731da7` on the Linux box): Task 3 + finding 5, done

The first run on the remote box (`ns564357`, user `sweave`, server
home `~/dogfood/home`, reached through an SSH tunnel). Session
`dogfood-cmds2-20261126-002149-08cf98`, branch `dogfood/cmds2`. The
specialist made both commits; the backstop reviewer (finding 2's fix,
working live for the first time) requested a fix; a follow-up turn to
make it hit the provider's weekly usage limit, so the operator fixed it
on master. Cherry-picked as `eb81fe5` (Task 3) and `1eae150` (finding
5); operator fix `8a5f7c1`.

| Delegation | Steps | Input | Cache | Time | Tools | `bash` | Compactions | Asks | Ended |
|---|---|---|---|---|---|---|---|---|---|
| orchestrator | 198 | 30.01M | 97% | 1h32 | 222 | 0 | 1 | 0 | done |
| software-engineer | 252 | 42.54M | 100% | 28 min | 272 | 105 | 0 | 0 | review |
| reviewer (backstop) | 930 | 177.17M | 100% | 1h12 | 935 | 847 | 0 | 0 | review |
| orchestrator (fix turn) | 22 | 4.22M | 91% | 50 min | 25 | 0 | 0 | 1 | failed: provider 429 |

Human stops: 1 (the follow-up asking for the reviewer's fix). The fix
turn waited 48 min on a permission ask; the cache still served ~195K
of ~196K input tokens on the steps after it, so the wait cost nothing
and the limit was already spent (the reviewer alone used ~70% of the
run's input). Gates on master after the fix (box): pytest 2103, engine
154, `run.py --check` 16/16, ruff (0.6.8) clean.

Findings:
1. **A reviewer's verdict never reaches the orchestrator.** The
   backstop reviewer starts after the orchestrator's turn ended, and
   its "fix requested" escalation (audience orchestrator) sat pending
   with no reader. The next turn's prompt did not carry it (its id is
   absent from that turn's trace and the session messages), and the
   orchestrator has no tool that reads a delegation result or an
   escalation. Finding 2 of run 1 started the reviewer; nothing yet
   hands its verdict back. Fix direction: the verdict rides the next
   turn's children report like a deferred child's result, and a "fix
   requested" may need to start a follow-up turn itself.
   **Fixed on master (2026-11-28).** The root cause was one layer
   down: the M2.2 verdict route (with `direct` fix rounds) existed, but
   no agent tool reached it, so the reviewer could only `escalate`. A
   reviewer started on a finished task is now offered a `verdict`
   tool (engine and MCP; `POST /api/mcp/verdict`). The judged record
   is the caller's own parent (`sweave/runtime/review.py`), so a
   reviewer judges only what it was started on. `request_changes`
   starts the fix round itself (no orchestrator turn needed), and the
   session's next orchestrator turn gets a "Review verdicts since your
   last turn" block, once. Finding 2 goes with it; the skill says to
   use `verdict`, not `escalate`, for the outcome.
2. **Missing result → the orchestrator digs through files.** In the
   fix turn it read `escalation.py` and `server.py` to learn where
   escalations are stored, then globbed `sweave/escalations/*.json`,
   a Windows path from the docs (`C:\Users\user\.sweave\escalations`)
   and `/tmp/sweave/**/escalations/*.json` (a permission ask, denied).
   The cure is finding 1, not a wider permission.
3. **Long solo exploration before delegating.** The orchestrator spent
   ~75 min and 176 read/grep calls (one compaction) before its first
   `defer`; the specialist then built the task in 28 min. Run 1
   delegated within 8 steps. The brief named three layers plus a second
   fix; the orchestrator scoped the whole design itself first.
4. **The reviewer is the cost centre.** 930 steps, 177M input, 847
   `bash` calls (grep plus targeted pytest, and real probes: concurrent
   compacts, the real engine's `skipped` event, a mock-env A/B in a
   temp worktree). Its blocking finding was real and the tests missed
   it, so the depth paid; the price did not: it spent the weekly
   provider budget. A review budget, or a cheaper first pass, is a
   question for the planner (B1: is the cap policy or mechanism?).
5. **Blocking finding B1, fixed in `8a5f7c1`.** The engine's `skipped`
   compaction event has no `id`; the Python side treated "no id" as "no
   compaction happened", so a skipped `/compact` persisted nothing and
   answered 200 `{}`. The test passed because its fake engine invented
   an `id`. A test double must copy the wire, not the interface's
   intent.
6. **Review follow-ups not fixed here** (non-blocking, logged):
   a second concurrent `/compact` waits on the session lock (up to the
   turn budget) instead of a 409, and is invisible to
   `GET /api/sessions/{id}/turn`; after a `run_compact` timeout the
   shielded inner task keeps running with no record settlement;
   `chat.compaction` and the compaction entry are not in the
   `sweave/web/events.py` vocabulary header (Task 4 will look there);
   each `/compact` leaves a `/tmp/sweave/compact-*` scratch folder with
   no reaper (196 on the box), which belongs with the scratch-lifecycle
   follow-up. **Fixed on master (2026-11-28):** a second `/compact`
   is refused (409, phase `compacting`), and a compact-only run makes
   no scratch folder. Still open: the `GET …/turn` visibility, the
   timeout orphan, and the events vocabulary header. Fixed in `8a5f7c1`: the focus cap is a route 400; an
   engine failure or a run with no terminal event fails the record; the
   edit path saves the command record before the save; the compact
   suite pins `SWEAVE_MOCK_OPENCODE` off.
7. **Operator notes.** `POST /api/sessions/{id}/messages` blocks for
   the whole turn, so a scripted brief must not wait on the response.
   The Tailscale link to the box dropped once for a few minutes; the
   server kept running and the run was unaffected.

