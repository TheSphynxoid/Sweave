# Concurrent tool calls + blocking defer — plan

**Status:** planned 2026-11-22. Step 1 done 2026-11-22. Step 2 done
2026-11-23 (record + endpoint + ChatLoop exclusion + /api/v2/tasks
blocking). Forks F1-F4 ruled
2026-11-22 (recommendations accepted; F1 refined to worktree-scoped
writes). Question tool v2 added the same day (Step 5).

> **Reordered 2026-11-23:** `docs/HARNESS_HARDENING_PLAN.md` Phases A
> and B land before this plan's Steps 4, 5 and 7; Step 3 is in flight.
> The follow-up section below is the source those phases were drawn from.

## Why

Live session `live-gate-20261122-222415-bfd3fc` (2026-11-22): the engine
orchestrator called `defer` with `blocking: true`, got `queued:` back
instantly, and re-read `.sweave/delegations.json` 19 times in 30 s
waiting for the child. Its own reasoning: blocking "apparently didn't
block in this harness ... so I need to poll". It read us correctly — the
`blocking` parameter (`sweave-engine/src/sweave.js:86`) and the prompt
(`sweave/agents/orchestrator/config.yaml:57`) both say "your turn waits",
while the tool description and the follow-up rules say "never blocks, end
your turn". One word, two referents (AGENTS.md A2), and an instruction
("stop after the call returned") that nothing in the turn enforces.

The user's ruling is that the definition is right and the implementation
should match it.

## Rulings (user-locked 2026-11-22)

1. **`blocking` means the turn waits.** On the engine path a joined
   `defer` returns the child's result as its tool result, in the same
   turn. The orchestrator keeps its full reasoning and can chain (defer A,
   read it, defer B).
2. **No defer-specific cap on the child's output.** The tool result is the
   child's final report (`output`), already a summary by design; the child
   session stays inspectable under the orchestrator. Context size stays
   owned by the engine's history management (`capHistory`,
   `MAX_OUTPUT_CHARS`). The 8k synthesis cap exists only because the
   synthesis round rebuilds a prompt from scratch (B1: a symptom of that
   mechanism, not a property of child output).
3. **Parallel waiting comes from concurrent tool execution.** The engine
   runs a step's tool calls concurrently; a joined `defer` simply awaits
   inside its own call. The same mechanism is the batched-tool-calls
   feature the user wants. One plan for both.
4. **An on-demand harness skill and error strings that carry their
   remedy** — agreed; ordered after the contract change so the skill
   teaches the new contract, not the one being replaced.
5. **Forks F1-F4: recommendations accepted.** F1 is refined by the user:
   the write hazard is scoped to a **worktree**, not to a tool. Specialists
   are worktree-isolated, so writes in different worktrees never conflict;
   writes only contend inside one worktree, which across agents happens
   only when agents share a tree (a specialist spawning sub-agents, a
   reviewer in its parent's tree). See Step 1.
6. **Question tool v2 is part of this plan** (Step 5): asking several
   questions and a more polished card.

## Forks — ruled 2026-11-22 (recommendations accepted)

| # | Question | Options | Recommendation |
|---|---|---|---|
| F1 | How are a step's calls grouped? | (a) wait-for-all: every call starts at once; (b) per-tool `concurrent` flag (Claude Code style): consecutive safe calls run together, an unsafe call runs alone in order | **(b), refined (ruling 5):** a write is ordered only against other work in the *same worktree* (Step 1). |
| F2 | How does the ChatLoop know a child was already delivered in-turn (so it does not run a synthesis round on it)? | (a) a record field written by one endpoint the engine calls after reading the settled result; (b) skip synthesis by harness ("engine turns never synthesize") | **(a)**. (b) is a "but only if engine" branch (A3 smell) and is wrong when an engine wait timed out and the child is still running. |
| F3 | Explicit `batch` tool for providers that cannot emit parallel tool calls? | build now / non-goal until a provider needs it | **Non-goal** until a live provider is measured not emitting parallel calls. |
| F4 | Engine protocol bump? | bump to v5 / no bump | **No bump.** The `/run` wire and event shapes are unchanged; events for different `callID`s may interleave, and every consumer already keys by `callID` (`chat/loop.py` `tools_by_call`; `TurnAttributor.observe` accumulates per event). New tool-result prefixes are tool-contract strings, not protocol. Bumps are user-locked, hence asked. |

## Starting point (verified against code 2026-11-22, HEAD `9f7fbaf`)

**Engine step loop** — `sweave-engine/src/loop.js:921-1046`. A step's
calls run strictly one after another in a `for` loop. Per call, in order:
offered-set gate, doom-repeat check (`DOOM_REPEATS = 3`, keyed on the
previous call), then either the Sweave-tool branch (`callSweaveTool`,
no budget) or the exec branch (permission gate → possible `resolveAsk`
human prompt → `executeTool` under `PER_TOOL_BUDGET_MS = 1200000` raced
against abort). Each result is emitted (`tool.started` / `tool.completed`
/ `tool.failed`, keyed by `callID`) and appended to history immediately.

**defer** — `sweave-engine/src/sweave.js:254-295` (`callDefer`). POSTs
`/api/v2/tasks` and returns `queued: <id> (target=<name>)` at once,
regardless of `blocking`. `ask_human` on the same file already waits
inside its call (polls `GET /api/delegations/{id}/escalation` every 2 s,
abort-aware, no timeout — the M1.11 ruling): the in-call wait pattern
exists.

**Join + synthesis** — `sweave/chat/loop.py:4083` calls
`_wait_for_children` (`:1320`) after round 0 whenever the turn has
children; it joins records with `blocking == True`
(`runtime/delegation_store.py:126` `in_join_set`), settled =
`{done, failed, review}` (`:110`), bounded by the turn timeout except
while a joined child has a pending escalation (deadline slides). A
non-empty result runs synthesis round 1 (`:4276`).

**Default for omitted `blocking`** — resolved server-side at submit,
`resolve_blocking(request.blocking, parent)`
(`web/routers/delegations.py:499`): a chat-turn defer joins by default
(2026-09-14 ruling).

**Child record** — `GET /api/delegations/{id}` (`delegations.py:653`)
returns the full record (`status`, `output`, `error`).

**Skills** — `sweave/chat/context.py:400` `discover_skills` reads
`<project>/skills/*/SKILL.md` then `~/.sweave/skills/`. There is no root
for skills that ship with Sweave itself.

**Question tool (`ask_human`)** — batching already ships (TOOL_CARDS
step 3, `docs/TOOL_CARDS_PLAN.md`; its status header still says
"planned", stale): `questions: [{question, options?}]`, max 5, one record,
one card, all answered before the turn continues — engine
(`sweave.js:103`, `callAskHuman` `:361`), MCP (`mcp/__init__.py:402`),
store (`runtime/escalation.py`: `questions[]` + `answers: list[str]`).
`multiSelect` was locked OUT for v1 on 2026-09-16 (no surface carried it
then). The chat card is `sweave-web/src/components/thread/TurnQuestions.tsx`
(stacked sections, option buttons, free text, "Send all", system-confirmed
Skip). A richer component already exists and is used only by the input
bar: `components/agent-elements/question/question-prompt.tsx`
(`QuestionPrompt`: single/multi/text kinds, option descriptions, custom
answer, min/max selections, previous/next stepping, letter badges).

**opencode path** — `defer` goes over MCP (`sweave/mcp/`); MCP tools
cannot wait for minutes. It keeps `queued:` + the synthesis round.

### Owners of the invariants this plan touches

| Invariant | Owner | Consumers |
|---|---|---|
| Tool results enter history in call order | engine step loop (`loop.js`) | provider replay, transcript |
| At most one human prompt (permission ask / `ask_human` card) open per turn at a time | engine step loop's gate phase (sequential) | UI ask cards, `resolveAsk` |
| Which children a turn joins (`blocking`) | server at submit (`resolve_blocking`) — one writer | engine wait (reads the resolved value from the submit response), ChatLoop join |
| A joined child's result has been delivered to its parent in-turn | delegation record field (F2), one writer: the new `joined` endpoint | ChatLoop synthesis input |
| When a child counts as settled | `JOIN_SETTLED_STATUSES` (`delegation_store.py`) | engine wait (via the record's `status`), ChatLoop join |
| How long a turn waits on a joined child | the existing turn-timeout policy, with the escalation slide | engine wait mirrors it; it does not invent a second number |
| Context size of the orchestrator | engine history management (`capHistory`) | defer result (ruling 2) |
| What a contract string means | the server's response text; `sweave.js` passes it through | skill (Step 6), orchestrator prompt |
| Which writes may overlap | the engine step loop, keyed by resolved worktree root | tools declare `free`/`reads`/`writes`/`serial`; they do not decide ordering |
| Question/answer shape | `EscalationStore` record (`questions[]`, `answers[]`), one writer per delegation | engine + MCP `ask_human` (identical `rejected:` strings), router, `TurnQuestions` card |

## Goal state

* An engine step with several tool calls runs the concurrency-safe ones
  together; history order is unchanged (call order).
* An engine-path `defer` that joins returns `done: <id> (target=…,
  status=<done|review>)` followed by the child's output, or `failed: …`,
  in the same turn. Several joined defers in one step run in parallel.
  No synthesis round runs for a child delivered in-turn.
* Fire-and-forget (`blocking: false`) and the opencode path are
  unchanged (`queued:` + synthesis).
* The tool schema and prompt describe one meaning of `blocking`, keyed
  on what the call returns, so one prompt serves both harnesses.
* Rejection strings name the cause and whether retrying helps.
* `ask_human` asks several questions with per-question multi-select and
  option descriptions, in a polished card built on the existing
  `QuestionPrompt`.
* A shipped `sweave-harness` skill teaches the contract on demand.

## Steps

### Step 1 — Concurrent execution within a step (engine) · ~1 day · DONE 2026-11-22

Split the per-call body in `loop.js` into two phases:

* **Gate phase — sequential, call order.** Offered-set check, doom-repeat
  check, permission gate and any `resolveAsk`. Keeping asks here is what
  holds "one prompt open at a time".
* **Run phase — ordering by resource, not by tool (ruling 5).** Each tool
  declares one of:
  * `free` — touches no worktree state: `list_specialists`, `defer`.
  * `reads(tree)` — `read`, `glob`, `grep`, `git` (inspection).
  * `writes(tree)` — `edit`, `write`, and `bash` (its writes are unknown,
    so it counts as a write to the worktree of its cwd).
  * `serial` — session or human state, runs alone in call order: `todo`,
    `ask_human`, `escalate`, `hand_off`, `report_back`.

  `tree` is the resolved worktree root of the call's target. Within one
  step, a call waits only for **earlier calls in the same tree that
  conflict with it**: a write waits for earlier reads and writes there; a
  read waits for earlier writes there (so `[edit a, read a]` still reads
  the edit). Calls in different trees, and reads after reads, run
  together. A specialist works in one worktree, so its own writes stay in
  call order; concurrency gains come from reads, from `defer`, and from
  calls that span trees.
* **Across agents** the same key is the hook: agents in different
  worktrees already never contend. Agents sharing a tree need a
  per-worktree write lock held in the sidecar process (one process serves
  every engine session). Today no specialist spawns sub-agents, so the
  cross-agent lock is **not built here**; Step 1 only verifies whether the
  reviewer — the one agent that runs in its parent's tree — has write
  tools, and records the answer in the plan. If it does, the lock moves
  into Step 1.
* Events stream as each call settles; **history entries are appended in
  call order** after the group settles. One abort settles every in-flight
  call (each already races `abortThrow`). `iterSuccess` and the stuckness
  counters count per call as today.

**Execution notes (2026-11-22).**
* Reviewer check: agents already share a tree today through the
  `worktree_policy` values `inherit` (parent's tree) and `none` (project
  root), and those agents already run in parallel as separate sessions.
  Step 1 changes ordering only *within one agent's step*, so it neither
  creates nor worsens that hazard. The cross-agent lock stays out of
  scope; recorded as a pre-existing hazard for when sub-agents land.
* Shipped as planned: `TOOL_ACCESS` / `toolAccess` in `tools.js` (unlisted
  = `serial`); `callsConflict` + `worktreeKey` (nearest `.git` ancestor,
  case-folded on Windows, else the agent's cwd) in `loop.js`; test seams
  `loopCtx.executeTool` / `callSweaveTool` / `resolveAsk`.
* Behavior visible beyond the tests: every call of a step is announced
  (`tool.started`) up front; a later call's permission ask can appear
  before an earlier call has run (asks happen in the gate phase, still one
  at a time, in call order); tool results enter history when the step
  settles, not one by one (on abort, the settled ones are kept).
* Side fix: `withTimeout` unrefs its budget timer, which otherwise held
  the process for `PER_TOOL_BUDGET_MS` after an abort won the race.

**Done gate (engine `npm test`):** two fake tools gated on promises the
test resolves in reverse order both finish before either history entry is
written, and the entries come out in call order (no wall-clock
assertions); `[edit a, read a]` reads the edit; writes to two different
trees overlap, two writes to one tree do not; two calls needing permission
asks never have two asks open; abort during a group settles the turn;
existing loop tests green.

### Step 2 — "Delivered in-turn" record + endpoint (Python) · ~0.5 day · DONE 2026-11-23

* Additive delegation field `joined_in_turn_at: str | None` (schema
  bump, read the "Delegation & Session schema" gotcha group first).
* `POST /api/delegations/{child_id}/joined` with the caller's delegation
  id: refuses unless the caller is the child's `parent_task_id` and the
  child is join-settled; idempotent. The only writer of the field.
* `/api/v2/tasks` response carries the resolved `blocking` (if it does
  not already) so the engine never re-derives the default.
* ChatLoop: children with `joined_in_turn_at` set are excluded from the
  synthesis input; if none remain (and no escalation note), the turn
  takes the existing fast path.

**Done gate (pytest):** endpoint refusals (wrong caller, unsettled,
unknown), idempotency; a turn whose only joined child was delivered
in-turn runs no synthesis round; a mixed turn synthesizes only the
undelivered child.

### Step 3 — Blocking defer on the engine path · ~1 day · DONE 2026-11-23

* `callDefer`: when the submit response says the child joins, poll
  `GET /api/delegations/{id}` every 2 s (the `ask_human` pattern,
  abort-aware) until settled, POST `joined`, return
  `done: <id> (target=<name>, status=<status>)\n<output>` or
  `failed: <id> (target=<name>)\n<error>`.
* Bound: the turn's timeout, sliding while the child has a pending
  escalation (the same policy `_wait_for_children` applies; read the
  value from the turn, not a new constant). On expiry return
  `timeout: <id> still running — it lands in the Children lane; do not
  re-defer` and do not mark it joined (so the ChatLoop still joins it).
* Wording, harness-agnostic, keyed on the result: the `blocking`
  parameter and `config.yaml` say "true = joins this turn: if `defer`
  returns `done:`/`failed:` the result is in hand, continue; if it
  returns `queued:` end your turn and the follow-up turn delivers it.
  Never poll (re-deferring or re-reading delegation state)." The polling
  rule gains the state-file loophole the live session used.
* **Verify first:** how the `/run` stream (`harness/engine.py:649`,
  `timeout=turn_timeout + 30`) survives a long `ask_human` wait, and that
  a long child wait survives the same way.

**Done gate:** engine tests (stub server): joined defer returns the
child's output; fire-and-forget still `queued:`; abort mid-wait;
timeout path; two joined defers in one step overlap (Step 1). pytest for
the prompt/schema wording parity.

**Execution notes (2026-11-23).**
* Shipped: `waitDeferJoin` in `sweave-engine/src/sweave.js` (2 s poll
  of `GET /api/delegations/{id}`, abort-aware via `isAborted()` +
  `runCtx.signal`, GET 404 rethrows — child vanished, do not spin —
  deadline slides +2000 ms while the child holds a pending escalation,
  the `_wait_for_children` mirror); `callDefer` joins when the SUBMIT
  response's resolved `blocking` is truthy and returns
  `done: <id> (target=<n>, status=<s>)\n<output>` /
  `failed: <id> (target=<n>)\n<error>` / `timeout: <id> still running
  — it lands in the Children lane; do not re-defer` (all ok:true);
  best-effort `POST .../joined` `{caller_task_id}` before returning
  the settled result (never on timeout, so the ChatLoop's join still
  delivers).
* `turnDeadlineMs` wiring: `loop.js` computes it once at runLoop
  entry (`Date.now() + body.turn_timeout*1000` when positive, else
  null) and hands it through `sweaveCtx`. Timeout-vs-sidecar-timer:
  the httpx read timeout (`harness/engine.py:649`,
  `turn_timeout + 30`) is PER-OPERATION (the max silent gap, not a
  total), so a joined-defer wait bounded by the turn's own
  `turn_timeout` survives the stream the same way a long `ask_human`
  wait does; the sidecar's TOTAL turn timer (`serve.js:313`) is the
  hard backstop on the same number and aborts the wait from outside.
* The reviewer-item fix chosen: `delivered_in_turn_note`
  (sweave/chat/synthesis.py, beside `fire_and_forget_skip_note`) +
  wiring in `loop.py` after `_wait_for_children` — the "name
  delivered children in the note" option, NOT a fast-path
  restructure. Test is deterministic (no mid-wait race): two
  children seeded after the turn delegation registers — one
  delivered join child + one running fire-and-forget sibling — and
  the synthesis body must carry BOTH the delivered-in-turn note and
  the skip note.
* Skill + prompt moved in the SAME commit as the engine change
  (AGENTS.md): SKILL.md's contract section keyed on the result,
  config.yaml spans (dispatch guidance, `blocking` bullet, follow-up
  rules, outcomes list, Workflow step 4) reworded, the drift guard
  extended with `done:`/`failed:`/`timeout:`, and two wording-parity
  tests pin the skill/prompt/sweave.js descriptions together.
* Inherited-work note: the first executor for this step died at its
  loop ceiling with the engine work (sweave.js join + loop.js
  turnDeadlineMs + the test file) uncommitted; this run completed
  the work from that tree. Two inherited-test fixes were needed: the
  submit-rejection stub re-drained an already-consumed request body
  (the response never fired; the test hung — the keep-alive trap in
  GOTCHAS, in test form) and pinned a `rejected:` prefix the engine
  never produces (specialist-busy maps to `error:`; only
  loop/depth/budget rejections keep `rejected:`); the overlap test
  now records when its 3 s fail-safe released the gate and fails a
  serial scheduler (`safetyFired`).

### Step 4 — Error strings that carry their remedy · ~0.5 day

Enumerate the rejection texts `defer` / `hand_off` / `report_back` can
return (`web/routers/delegations.py` submit path, `runtime/handoff.py`,
`sweave.js` local rejections). Each names the cause and one of: *fix your
call and retry* / *do not retry, tell the user (harness fault)* / *wait,
it is still running*. Example: `parent delegation 'chat-…' not found` →
`… not found — harness fault (the turn's identity is unknown to this
server); do not retry; tell the user`. The server owns the text; the
engine passes it through.

**Done gate:** a test that every enumerated rejection carries a remedy
clause.

### Step 5 — Question tool v2 · ~1.5 days

Batching exists (Starting point), so this step is about what the batch
can express and how the card feels, not about adding batching.

* **Contract (additive, all layers same shape, single `question` stays
  byte-identical):** per question, optional `header` (short chip label),
  `multiSelect: bool` (lifts the 2026-09-16 v1 lock; the user asked for
  it), and options as `string | {label, description}`. Free text stays
  available on every question. Store: `answers` becomes
  `list[str | list[str]]` (a multi-select answer is the list of chosen
  labels; old records read unchanged). Engine and MCP keep identical
  `rejected:` strings. The max-5 cap is a policy default (B2) — kept; its
  evidence is the 2026-09-16 one-card-per-ask design, and a live batch
  that needs more is what would change it.
* **Card (UI):** `TurnQuestions` renders each question through the
  existing `QuestionPrompt` instead of its own markup (one component, not
  two — A1). Proposed polish, to confirm against a screenshot of today's
  card before building: header chips; option descriptions; multi-select
  checkboxes; keyboard answering (letter badges / number keys, Enter to
  send); a per-question answered state and a progress count on batches;
  the answered card collapsing to a compact summary in the transcript;
  Skip unchanged (system-confirmed, whole batch).
* **Prompt:** the orchestrator charter and the specialists' `escalate`
  guidance say "batch related questions in one `ask_human` call"; with
  Step 1, two `ask_human` calls in one step run one after another (they
  are `serial`), so batching is the way to get one card.

**Done gate:** pytest (compat single, multi-select answer round-trip,
option-object round-trip, legacy record projection, identical rejections
engine/MCP); vitest (each kind renders via `QuestionPrompt`, multi-select
posts a list, keyboard answer, compact answered summary); Playwright e2e
stays green.

### Step 6 — Shipped `sweave-harness` skill · ~0.5 day · DONE 2026-11-23

* Add a third skill root for skills that ship with Sweave
  (`sweave/skills/`, lowest precedence: project, then global, then
  built-in), via `discover_skills`.
* `sweave/skills/sweave-harness/SKILL.md`: the delegation contract
  (`blocking`, the result prefixes, the Children lane), what each status
  means (`review` = waiting on the human, not on you), the error table
  from Step 4, and how to ask well (batching, `multiSelect`, from Step 5).
* **Drift guard:** a test that every result prefix `sweave.js` can return
  and every Step-4 remedy class appears in the skill.

**Done gate:** pytest (discovery order, drift guard); the skill appears
in the orchestrator's skill index.

**Executed 2026-11-23** (per the amendment below — before Step 3):
* Third root shipped in `sweave/chat/context.py`
  (`PACKAGE_SKILLS_DIR`, resolved from the package so worktrees and
  installed checkouts find it; `SkillRecord.source == "builtin"`;
  project shadows global shadows builtin unchanged). No consumer
  branched on the source labels, so no consumer changes were needed.
* `sweave/skills/sweave-harness/SKILL.md` (~90 lines) documents
  today's contract: `queued:` + never-poll, join-settled
  statuses (`done`/`failed`/`review`), the per-tool result-prefix
  table, the remedy classes (fix-and-retry / harness-fault
  do-not-retry / follow-up turn), and the ask_human shape
  (single + batch, max 5, no multiSelect).
* Tests in `tests/test_engine_context.py`: discovery order against
  the real package root, the drift guard (hardcoded prefix list +
  remedy markers), and the skill-index/body reachability.
  Drift-guard scope: covers the prefixes `sweave.js` returns
  **today** (Steps 3/4/5 will extend it in their own commits, as
  the amendment already writes).

**Amendment 2026-11-23 (user-ruled): Step 6 runs before Step 3.** The
skill helps every later dogfood run, so it lands first and documents the
contract **as it is today**: `defer` returns `queued:`, a joined child
is delivered by the follow-up synthesis turn, never poll (neither
re-deferring nor re-reading `delegations.json` or other state files),
`review` = waiting on the human. The drift guard covers the result
prefixes `sweave.js` returns today. Steps 3, 4 and 5 each update the
skill and extend the guard in their own commit (`done:`/`failed:`/
`timeout:`; the remedy table; batching and `multiSelect`). Scope: the
skill ships with Sweave for **every** project, so it holds harness
knowledge only; facts about Sweave's own repo (e.g. tests that need the
gitignored `models.yaml`) belong in this repo's AGENTS.md/GOTCHAS, not
in the skill.

### Step 7 — Live gate

On a running server with the user's working model: one engine
orchestrator turn defers two specialists in one step. Pass when both
children's `started_at`/`completed_at` overlap, both results arrive in
that turn's tool results, no synthesis round runs, and the orchestrator
makes no `delegations.json` reads. Then one opencode-path turn shows the
old `queued:` + synthesis still works. Then one turn asks a batch of two
questions (one multi-select) and the answers reach the model.

## Non-goals

* An explicit `batch` tool (F3).
* Changing the opencode path or the MCP `defer` contract.
* Retiring the synthesis round — it still serves the opencode path and
  timed-out engine waits.
* Changing fire-and-forget, `resolve_blocking`'s default, or
  `JOIN_SETTLED_STATUSES`.
* Review/promotion of read-only answers (a question still ends in
  `review`; that belongs to `docs/REVIEW_FEATURE_PLAN.md`).

## Risks

* **Prompt-cache expiry during long waits.** The step after a long child
  wait re-reads the full history uncached; today's synthesis round sends
  a capped prompt instead. Measure on the live gate (cache-read tokens
  are already in `step.boundary`), do not cap pre-emptively (ruling 2).
* **Hidden ordering assumptions.** A tool or test that assumed calls
  finish in order. Step 1's gate phase keeps every side-effecting
  decision sequential; the run phase only overlaps concurrent-safe tools.
* **`/run` read timeout** during a long in-call wait (Step 3's
  verify-first item).
* **Stale-sidecar mixes.** A sidecar from before Step 3 still returns
  `queued:`; the harness-agnostic wording keeps that correct.

## Follow-ups from the Step 2 dogfood run (2026-11-23)

Step 2 is being run inside Sweave itself (isolated 8100 server, project
on branch `dogfood/step2`, orchestrator + `backend-specialist` on
glm-5.3-flash) and serves as the **before** measurement for Steps 3/6.
Items found so far; not yet ordered into steps.

* **DONE (B2, 2026-11-23): always-allow outside the project scopes to
  the folder** (user-locked
  2026-11-23; supersedes the exact-path half of the 2026-09-15 ruling).
  Evidence: the run's five `%TEMP%` script writes each re-asked after
  "always allow" (`scope_folder: null`), so "always" behaved as "once".
  "Always allow" grants the target's folder and its subfolders. Guard:
  if that folder is a drive/filesystem root, the home directory itself,
  or contains `~/.sweave`, `~/.ssh` or a similar secret store, the grant
  stays exact-path and the ask card says why. The card always names the
  folder being granted. The guard is the default; per-project override
  is allowed via the project overlay (`{project}/.sweave/config.yaml`,
  `OVERRIDABLE_SECTIONS` in `config/manager.py` gains a permissions
  section). Owner: the grant store in `sweave-engine/src/loop.js`
  (`resolveAsk` / `approvalMatches`). Landed in
  `96679e6`/`c298c97`/`006b135` (HARNESS_HARDENING_PLAN B2): the
  project-subtree bound removed everywhere, guard + reason on the
  card, `permissions` overlay section live, commit1/commit2 repro
  pinned in `sweave-engine/test/permission-folder-scope.test.mjs`.
* **DONE (B2, 2026-11-23): per-run scratch folder** (policy default,
  B2): each delegation gets
  `%TEMP%/sweave/<delegation_id>/`, read+write pre-granted and named in
  the prompt, so agent-created scratch files never ask. Other `%TEMP%`
  writes keep asking. Landed in `c298c97`
  (`sweave/runtime/specialist_runtime.py` renders the rules + prompt
  line per delegation, both roles; engine consumption pinned in
  `sweave-engine/test/permission-folder-scope.test.mjs` and
  `tests/test_permissions_b2.py`).
* **Tests depend on gitignored repo-root files.**
  `test_engine_selection.py::test_variant_refused_verified_means_drift`
  and `test_routers_smoke.py::test_api_models` fail in any fresh
  checkout or worktree (no `models.yaml` / `models.meta.json`);
  reproduced at `5d61826`. Every specialist in a worktree hits this.
* **Re-read reduction** (tokens, cost, latency): measure first from this
  run's traces (files read per agent, orchestrator/specialist overlap,
  same-agent re-reads, re-send cost), then choose among: unchanged-read
  stub within a session (correct only while the earlier read is still in
  history), excerpt hand-off in the brief (policy default), shared-prefix
  ordering for provider prompt caching, files attached to `defer`.
* **Agent test runs saturate the CPU.** `pytest -n auto` from a
  specialist uses every core for ~5 min; consider a worker-count default
  for agent-run suites and showing the long-running command in the UI.
* **FIXED 2026-11-23, before Step 3 (user-ruled, outside the plan's
  steps):** `edit`/`write` keep a pure-CRLF file's line endings
  (`isPureCrlf`/`toCrlf` in `sweave-engine/src/tools.js`, tests in
  `sweave-engine/test/crlf-edit.test.mjs`); mixed-EOL files stay
  exact-match. The Step 3 run measures the effect on step count.
* **Engine `edit` rejects CRLF regions.** Every repo file is CRLF, so
  the specialist did every edit through a `%TEMP%` patch script (the
  source of the temp-file asks and many of its 172 `bash` calls).
* **Review flow, three seams.** (a) The orchestrator's final answer asked
  the user whether to dispatch a reviewer while the system had already
  auto-dispatched one at the same instant. (b) The reviewer's brief named
  the task id (`309490df`) as if it were a commit; it had to work out
  that HEAD was the work. (c) The reviewer's APPROVE stayed in its text:
  the record's `verdict` is empty and the reviewer itself sits in
  `review` status.
* **"needs input" has two referents and no action beside it** (A2).
  `needs_attention` means "answer a pending escalation" OR "promote a
  review" (set on every success landing in `review`,
  `runtime/job_runner.py:2559`), but the thread's delegation card
  (`TurnDelegations.tsx:248`) always says "needs input" and offers only
  the escalation preview; the promote action lives on the Children/Plan
  pages. The reviewer itself also lands in `review`, so a finished
  review asks for review. Direction: the record/projection carries the
  kind (`answer` | `review`), the pill names it, and its action sits on
  the card where the pill is (answer inline / approve or open the diff);
  a reviewer's verdict settles the reviewer and lands on the reviewed
  record.
* **A running review is invisible in the chat** (Step 6 run). While
  the auto-dispatched reviewer worked (02:22-02:3x), the session showed
  only the specialist's "needs input" and the orchestrator's finished
  reply: nothing said a review was in progress, so the run looked done.
  The reviewer should show on the card it reviews, with its state.
* **Packaging gap (Step 6 reviewer):** no `[build-system]` /
  package-data in `pyproject.toml`, so a non-editable install drops
  `sweave/skills/**/SKILL.md` and the built-in root is silently skipped.
  Source and editable runs are unaffected.
* **Step 3 input from the reviewer:** a child marked delivered after the
  round-0 scan but before the wait settles leaves `_wait_for_children`
  returning `[]`, and synthesis runs with an empty Child Results section
  and no skip note. Unreachable until Step 3 wires the caller; Step 3
  must fast-path that case or name delivered children in the note.
  **FIXED 2026-11-23 (Step 3):** the "name delivered children in the
  note" option — `delivered_in_turn_note` (sweave/chat/synthesis.py)
  is appended to `extra_sections` when the wait returns no children
  and delivered-in-turn siblings exist; deterministic two-child test
  in `tests/test_concurrent_tools_joined.py`. The fast path at the
  round-0 scan is untouched.
* **Run cost (before measurement).** Orchestrator 41 steps / 2.36M input
  tokens (92% cached); specialist 277 steps / 24.7M (73% cached), 51 min;
  reviewer 19 min. The cost driver is steps x context, not single reads;
  the orchestrator read the same core files the specialist re-read.
* **Integration preview surface (track of its own; after the review-flow
  fixes).** Worktree isolation is off for Sweave-on-Sweave on purpose
  (project worktree policy `none`, user-set): testing N specialist
  branches meant switching branches by hand. Build on DESIGN §1
  principle 4's per-task integration branches (user-locked 2026-08-29):
  accepted specialist branches collect on one integration branch per
  task/session (on reviewer APPROVE or the human's pick; conflicts
  escalate, never auto-resolve), and one preview worktree on it is the
  single place to run the app and tests. Promotion to the base branch
  stays human. `none` remains a valid setting; it just stops being the
  workaround. Adds the outcome labels "landed on integration" and
  "promoted".
* **Expand stats collection and the Stats page (minor goal).** Today's
  ledger (`docs/USAGE_LEDGER_PLAN.md`, `/api/stats/summary`) covers
  tokens, cost, per-model splits, outcomes and error classes, counts
  only. Add what the dogfood runs had to compute by hand from traces:
  steps per delegation, cache-read share, tool mix (`bash` share),
  re-reads per file, wall time, human stops (asks, approvals), and the
  Sweave commit that ran it, comparable run over run. Stays counts and
  shapes only (no prompt/response text), per the ledger's rule.
* **Step ceiling redesign (user-ruled 2026-11-23; supersedes the
  2026-09-15 ceiling values).** Evidence (Step 3 run): the first
  specialist died at 300 steps; the soft cap (2026-09-16 "ceilings ask,
  never kill") did not fire: no `turn_ceiling_asked`, no escalation
  record, `_ceiling_hold` (`runtime/job_runner.py:1703`) took its
  bypass branch (cause not yet found). Rulings: (1) no total ceiling by
  default; a per-project cost knob may set one, and it asks, never
  kills; (2) fix the bypass so a set ceiling really asks; (3) every trip
  resumes the same session instead of a fresh dispatch.
* **Loop detection is specified but not built.** The reasoning-loop
  detector is LOCKED in `docs/PLUGGABLES_PLAN.md` (2026-09-15) with
  static guards as "bootstrap" (doom = identical calls, stuckness =
  all-fail bursts, failure volume). Tonight's loop was invisible to all
  three: the specialist ran the same hanging test file 177 times under
  `timeout`, and exit 124 counts as a successful `bash` call. First
  addition: a repeated-command / repeated-timeout detector that
  escalates. The Step 3 trace is seed data for the detector's own
  acceptance gate.
* **History cap breaks the prompt cache and causes the re-reads
  (biggest cost finding so far).** `capHistory`
  (`sweave-engine/src/sessions.js`, 400 messages / 500k chars) drops
  the oldest messages on every step once over budget, so the provider
  prefix changes every step: in the Step 3 run the cache-read share
  fell from ~100% to ~1% at step ~205 and stayed there, while the
  model lost its earliest reads (the file reads) and re-read them. The
  resumed specialist DID reuse the same engine session
  (`eng_811ce2b98dcb`, 611 messages), but saw a ~57k-token window with
  1,152 tokens cached, i.e. effectively a fresh start. Direction:
  compact once when near the budget (a summary that keeps files read
  and key facts), producing a new stable prefix, instead of sliding
  the window every step.
* **The history budget ignores the model** (user ruling 2026-11-23: an
  engine cap that is neither configurable nor model-aware is wrong).
  `HISTORY_MAX_MESSAGES = 400` / `HISTORY_MAX_CHARS = 500000` are
  constants, while the registry already knows each model's window
  (`models.meta.json` `limit.context`; glm-5.3-flash: ~1M tokens vs a
  ~125k-token engine budget). The budget derives from the model's
  context limit (a default fraction, overridable), and compaction
  (above) replaces the per-step slide.
* **The bash tool hides pipeline failures.** In the Step 3 run all 174
  test runs were piped or redirected (`| grep`, `| tail`, `> log`), and
  the tool reported 170 of them as successes: a pipeline's status is
  its last command's, so `timeout` (124) and test failures vanished,
  and the model's own filters cut the cause out of the output it got
  back. The tool already keeps the output tail itself, so the pipes
  bought nothing. Direction: report every pipeline stage's status
  (`PIPESTATUS`) in the result, and say in the tool description that
  filtering test output is unnecessary.
* **Spec debt.** The ceiling soft cap, the loop detector, history
  compaction and isolation previews were all specified before tonight
  and are unbuilt or broken. A "specified, not built" list (owner,
  ruling date, status) belongs in PROJECT_STATE so the gap stays
  visible instead of being rediscovered by incident.
* **Step order:** consider moving Step 6 (`sweave-harness` skill) before
  Step 3; the gitignored-config failure is its first real entry.
