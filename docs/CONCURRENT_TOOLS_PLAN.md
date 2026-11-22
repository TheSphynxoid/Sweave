# Concurrent tool calls + blocking defer — plan

**Status:** planned 2026-11-22. Not started. Forks F1-F4 below need a
ruling before Step 1.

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

## Forks — need a ruling before Step 1

| # | Question | Options | Recommendation |
|---|---|---|---|
| F1 | How are a step's calls grouped? | (a) wait-for-all: every call starts at once; (b) per-tool `concurrent` flag (Claude Code style): consecutive safe calls run together, an unsafe call runs alone in order | **(b)**. (a) is safe for the orchestrator (read-only + defer) but specialists call `edit`/`bash`, and two edits to one file racing corrupt it. (b) costs one flag per tool. |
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
| What a contract string means | the server's response text; `sweave.js` passes it through | skill (Step 5), orchestrator prompt |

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
* A shipped `sweave-harness` skill teaches the contract on demand.

## Steps

### Step 1 — Concurrent execution within a step (engine) · ~1 day

Split the per-call body in `loop.js` into two phases:

* **Gate phase — sequential, call order.** Offered-set check, doom-repeat
  check, permission gate and any `resolveAsk`. Keeping asks here is what
  holds "one prompt open at a time".
* **Run phase.** Each tool declares `concurrent: true|false` (F1(b)).
  Proposed: `read`, `glob`, `grep`, `git` (inspection), `list_specialists`,
  `defer` = true; `edit`, `write`, `bash`, `todo`, `ask_human`, `escalate`,
  `hand_off`, `report_back` = false. A run of consecutive concurrent calls
  is awaited together; a non-concurrent call is a barrier that runs alone
  after the group before it settles.
* Events stream as each call settles; **history entries are appended in
  call order** after the group settles. One abort settles every in-flight
  call (each already races `abortThrow`). `iterSuccess` and the stuckness
  counters count per call as today.

**Done gate (engine `npm test`):** two fake tools gated on promises the
test resolves in reverse order both finish before either history entry is
written, and the entries come out in call order (no wall-clock
assertions); an `edit` between two `read`s is a barrier; two calls needing
permission asks never have two asks open; abort during a group settles the
turn; existing loop tests green.

### Step 2 — "Delivered in-turn" record + endpoint (Python) · ~0.5 day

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

### Step 3 — Blocking defer on the engine path · ~1 day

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

### Step 5 — Shipped `sweave-harness` skill · ~0.5 day

* Add a third skill root for skills that ship with Sweave
  (`sweave/skills/`, lowest precedence: project, then global, then
  built-in), via `discover_skills`.
* `sweave/skills/sweave-harness/SKILL.md`: the delegation contract
  (`blocking`, the result prefixes, the Children lane), what each status
  means (`review` = waiting on the human, not on you), and the error table
  from Step 4.
* **Drift guard:** a test that every result prefix `sweave.js` can return
  and every Step-4 remedy class appears in the skill.

**Done gate:** pytest (discovery order, drift guard); the skill appears
in the orchestrator's skill index.

### Step 6 — Live gate

On a running server with the user's working model: one engine
orchestrator turn defers two specialists in one step. Pass when both
children's `started_at`/`completed_at` overlap, both results arrive in
that turn's tool results, no synthesis round runs, and the orchestrator
makes no `delegations.json` reads. Then one opencode-path turn shows the
old `queued:` + synthesis still works.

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
