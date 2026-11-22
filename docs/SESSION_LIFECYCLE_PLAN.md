# Session lifecycle, turn envelopes, and worktree undo/redo

Status: **partial** (audited 2026-11-22): steps 0-4 complete (closed 2026-09-27); step 5 (retry/edit/permission integration) and step 6 (UI/API contracts and migration) partial, see the end of this file.

Original status line: in progress (2026-09-25; Stop-race finding + Step 3 closed 2026-09-26; Step 4 closed 2026-09-27)

This is the plan of record for the current execution track. It covers the
session/mode/worktree lifecycle discovered while investigating
`Sweave-20260920-220744-890f9b`.

Execution progress (2026-09-25):
- Per-message Orchestrate/Direct capture, durable session revisions/operation receipts, and the v4 turn envelope are wired and covered by focused tests.
- The lossless Git snapshot store covers tracked, staged, unstaged, untracked, ignored, deleted, index, and linked-worktree state; it excludes its own ledger root and imports independently of the runtime package.
- Child worktrees are snapshotted before retirement, and the undo planner now aggregates every active Direct turn in the range, restores pre-turn state, removes trees created in the range, rewinds their kept branches, and rejects external edits or live descendants.
- Staged undo/redo, replacement-message commit, live-child 409 behavior, and the initial UI affordances are implemented.
- Step 1 closed 2026-09-25: cancel is a revisioned, `operation_id`-idempotent command with durable receipts, and the UI recovers from a stale-revision conflict by dropping optimistic state, refetching, and notifying (rulings 14-15).
- Step 2 closed 2026-09-25: the resolved envelope is built once per turn (`sweave/chat/envelope.py`), named by a write policy that shares one table with the runtime's permission map, and recorded as a `turn_envelope` trace event, the turn's user-message facts, and `Session.last_turn_envelope`; the epoch is a fingerprint (rulings 16-17). Legacy pre-capture turns are covered: un-undoable with an explicit reason, migrated in place by a rerun, hidden from the badge/undo affordances, and — new — excluded from the transcript reference together with any staged-undo tail.
- Step 3 closed 2026-09-26: the ledger is bounded and its bounds are declared (`excluded_files` + `policy` in every manifest), restore works by ownership rather than a blanket `git clean -fdx`, and retention is reachability-first with a loud pre-work refusal when a project is over budget (rulings 18-19).
- Step 4 closed 2026-09-27: the staged rollback is a WAL-backed transaction. The plan and its phase are durable before the first worktree moves, a cursor advances after each, and a resume finishes what a dead process started (rulings 20-23). The receipt a crash left in flight is settled by the recovery, and a receipt with no live turn behind it now answers honestly instead of fabricating a running turn.

Remaining gates: Step 5's recovery/conflict event vocabulary (beyond the
cursor's own), Step 5's full stream-hold matrix, and Step 6's migration plus
a live v4 mode-switch/undo/redo scenario. Steps 0-4 are closed; both live
findings are closed. No claim of full milestone completion is made yet.

Live gate (2026-09-25, scratch git repo in temp as the blast zone; real provider
turns, server restarted on the new code):

- PASS: a Direct turn spawns a **v4** sidecar, resolves the envelope
  (worktree cwd, `base_commit` = the pre-turn head, `direct_full`, epoch), writes
  only inside the session worktree, and leaves the main checkout untouched.
- PASS: staged undo hides the tail, restores the tree, carries the prompt for
  the composer, and creates no revert commit; redo restores exactly; the
  replacement message commits the rollback, clears the staged state, and keeps
  the same context epoch.
- PASS: an Orchestrate turn in the SAME session runs in the main checkout with
  no worktree/branch/write_scope/base commit, `md_only`, a MOVED epoch, and ONE
  durable engine session across the switch (no rotation).
- PASS: a Stop with a stale revision answers 409 `revision_conflict` and leaves
  the turn running; the same operation id retried without a revision stops it.
- FIXED (P0, found live): undo's commit calls `/revert` with `before_message` =
  the first user message when the undone range starts at turn 1. `historyForRun`
  then sliced the LIVE prompt out of the request, so the provider got
  `messages: []` and **every later turn in that engine session 400'd, forever**
  (the pointer is never cleared). Reproduced with no Sweave code involved
  (fresh `/run` -> `/revert(before_message=first)` -> `/run` = 400).
  `historyForRun(session, liveMessageId)` now keeps the live prompt whatever the
  pointer says; 7 hermetic Node tests pin it. The already-broken live session
  recovered on the next turn with no manual repair and no rotation.
- FIXED (P0, found live 2026-09-25): that
  same Stop persisted `[chat error: engine_failed_before_work: provider_error:
  user-abort]` instead of the `cancelled` "stopped by user" bubble. Mechanism
  pinned from the live turn's own trace + a hermetic repro; the cancel flag
  was set **after** the kill that actually ended the turn.
  * ESTABLISHED: the stop itself worked. The engine journal entry for the turn
    is `failed=True, err=user-abort`, and `user-abort` is emitted from exactly
    one place in the repo (`sweave-engine/src/serve.js:784`, the abort handler)
    — the sidecar received and delivered the abort.
  * FALSIFIED: "the sidecar rejected the abort". `abort_failed:sidecar_rejected`
    (`specialist_runtime.py:825`) is a misnomer: the harness returns `False` for
    ANY non-200 from its single `POST /abort`, and the sidecar's only non-200
    abort response is 409 `no_live_turn` ("already finished"); a client-side
    timeout (httpx 10s vs the sidecar's own 10s reap-wait) and "no sidecar" fold
    into the same string. None of those is a refusal.
  * FALSIFIED: "the routing gate missed because the engine path
    returns an unprefixed error". The delegation record's error carries the
    `[chat error:` prefix intact, so the textual gate did match.
  * FALSIFIED: "the flag was consumed by an earlier branch" (the
    CancelledError gate and the two `startswith("[chat error:")` gates).
    None of them ran — `_cancel_finalise` always traces `turn_cancelled` and the
    turn's trace has no such event, so the cancelled bubble was never written.
  * **ROOT CAUSE**: `JobRunner.cancel_subtree` aborts the engine session of every
    record in the subtree, **including the root chat turn**
    (`sweave/runtime/job_runner.py`, "Best-effort engine abort per live engine
    session"). That is the abort that ends a live provider call, and
    `cancel_subtree` is awaited at `loop.py:2436` — the cancel flag is now
    added at 2432, immediately above it (it used to sit twenty lines further
    down, directly above `_kill_parent_turn`, i.e. after this call). The
    2026-09-17 fix guarded the
    *second* kill and missed the *first*. The live ordering proves the window:
    the subtree abort's ~20 ms sidecar round trip let the body wake, return
    `provider_error: user-abort`, and reach its gate while the flag was still
    unset — bubble persisted at `20:34:43.828`, `turn_killed` (the *second*
    abort, 409 no_live_turn) only at `20:34:43.849`.
  * The miss was then laundered: `_cancel_results` was empty, so
    `_already_settled_turn_bubble` handed the Stop back the error bubble and
    logged "settled before the cancel handshake" — which is why the blast radius
    read as a clean stop rather than a routing failure.
  * FIX: the flag is now the FIRST statement of `_cancel_live_turn` (before
    `cancel_subtree`), and a Stop that fails to complete discards it
    (`cancel_turn`'s except path) so a still-running turn reports its own
    failures honestly. One hermetic test drives a real `cancel_turn` against a
    turn killed by the subtree abort and pins the stopped bubble, the
    `CANCELLED_BY_USER_ERROR` record, and single-writer flag consumption; it
    reproduced the exact live bubble byte-for-byte before the fix.
  * Blast radius was and remains: no data loss, no hole in the thread, the turn
    does stop. The deviation was the bubble's shape — a UX/contract defect, not
    a durability one.

Focused evidence (2026-09-27, refreshed after the apply cursor; per-file counts measured this round): **11 apply-cursor** (`tests/test_undo_apply_cursor.py`, new), 16 turn-cancel, 7 envelope, 4 legacy-history, 7 state/mode (2 in mode), **15 worktree-snapshot** (4 pin the scope), **14 snapshot-retention** (the plan said 13; one landed with the Step 3 close), 19 transcript, 6 per-session orchestrator binding. 504 frontend Vitest (1 pre-existing theme-token failure, 503 passed; +5 for the phase predicate) and 14/14 `run.py --check`. The full Python run is **1,518 passed / 6 failures** — the same pre-existing set (2 provider stubs, 4 design/vitest gates). Node sidecar: 27 tests (17 search, 7 revert/live-prompt, 3 tools-search); the engine suites are `node --test "test/*.test.mjs"` (the bare `node --test test/` form matches nothing in this Node build).

One gate failure was NOT pre-existing and is now fixed:
`tests/test_tool_lifecycle_2c.py::test_runtime_reader_unknown_part_degrades_too`
failed 1 run in 6 with a `TimeoutError`. It was a hermeticity bug in the
test, not in the product: it faked `process._client.stream` but not
`client.get`, so the reader's `_list_opencode_user_ids` audit call went to
the wire at `base_url="http://x"` twice, and the reader's `except: return
[]` swallowed a DNS/connect timeout — 5.5s or 10.2s against the test's own
10s budget. Stubbing `.get` made it 0.42s and deterministic. See
`docs/GOTCHAS.md` → "Writing runtime tests" #4.

## Current starting point (verified 2026-09-25)

The current code has the following durable lifecycle primitives:

- `Session.orchestrator_session_id` survives turns and restarts
  (`sweave/projects.py:204`, `sweave/chat/loop.py:2868-2873`).
- Engine sessions have durable journals and a history pointer
  (`sweave-engine/src/sessions.js:276-310`).
- `/run` receives a per-run `cwd`, permission map, model, and optional
  `write_scope`; the current v4 contract adds `turn_id`, `mode`, and
  `project_dir` (`sweave/harness/engine.py:511-561`).
- The legacy session-level `PATCH /api/sessions/{id}/mode` remains, but
  per-message mode is now the authoritative turn-selection path.
- The Direct worktree now has snapshot, restore, conflict, and staged
  undo/redo lifecycle coverage (`sweave/workspace/snapshots.py`,
  `sweave/chat/loop.py:449-777` — `_undo_turn_ids`,
  `_plan_snapshot_rollback`, `_restore_snapshot_pairs`, `undo_turn`,
  `redo_turn`, `_commit_staged_undo`).
- Rerun/edit remains a separate branch/supersede operation; it is not
  silently converted into staged undo.
- The existing `docs/M2_1_FOLLOWUP_PLAN.md:153-225` undo section remains
  superseded by this plan.

The OpenCode research used here is OpenCode Standalone only. Sweave's
active harness is `sweave-engine`; the standalone product is a behavioral
reference, not a Sweave harness assumption.

## Locked rulings

1. Mode selection is per submitted user message, matching the OpenCode
   Standalone user-message agent-selection model, not a server-authoritative
   session default. The composer selection is captured with that message;
   changing the selection later cannot alter an active or submitted turn.
2. Primary mode switching does not create a new Sweave conversation or
   engine conversation. One durable session/history remains.
3. Mode, agent profile, permissions, and location are resolved into a
   turn-scoped execution envelope at the safe boundary before each provider
   turn. Old context remains history; the current envelope is authoritative.
4. Only child/specialist runs are fresh delegated sessions. They are not the
   model for primary mode switching.
5. Undo targets an arbitrary user message; the latest-message action is a
   convenience shortcut. Repeated undo simply moves the active boundary
   farther back.
6. Undo is staged. Redo is available only before the next user message.
7. Submitting a new message after undo commits the rollback. The old work is
   absent from the active conversation and active Git branch history; no
   revert commit is created. Hidden recovery data may retain it losslessly.
8. Snapshot every isolated worktree turn, including committed and
   uncommitted state. Do not force a commit merely to create an undo point.
9. Orchestrate turns running in the main project checkout are protected and
   are not undoable in this milestone.
10. Undoing a parent chat turn rolls back every child worktree touched by
    that turn as one transaction. Independent child undo is not in scope.
11. The UI may render optimistic state, but the server owns every durable
    transition, ordering, comparison, and side effect.
12. Undo during a live turn is rejected with the existing conflict/409
    contract; it is not queued behind the turn.
13. Settled child worktrees are snapshotted before the existing removal step;
    the worktree may then be removed, and undo/redo recreates it from the
    immutable snapshot.
14. Cancel is a mutating command with an idempotent `operation_id`, but its
    `expected_revision` is OPTIONAL (user ruling 2026-09-25). A Stop is
    reactive: the live turn's own send already advanced the revision, so a
    client that always sent one could deadlock itself out of stopping a turn.
    A stale revision is rejected (409 `revision_conflict`) and the UI may
    then retry ONCE with the same operation id and no revision — safe
    because a Stop destroys no conversation state, unlike a retried undo.
15. A command the server rejected as out-of-order never ran, so the UI must
    drop the optimistic state it drew for it, refetch the authoritative
    session, and say so once. It never auto-resends user text and never
    replays undo/redo (user ruling 2026-09-25).
16. The system-context epoch is a FINGERPRINT, not a counter (user ruling
    2026-09-25): a short stable hash of the envelope's mode, cwd, worktree,
    write scope, profile and harness. Same epoch = same effective system
    context; a different epoch = the instructions or the location moved. No
    durable counter, so nothing drifts across restarts or two clients, and
    turn order already supplies the ordering a counter would have given.
    Model and session revision are deliberately NOT epoch inputs: a new turn
    is not a new system context.
17. The resolved envelope is recorded in exactly two places: a `turn_envelope`
    trace event (per turn, on disk) and `Session.last_turn_envelope` (the
    currently-authoritative envelope, exposed on the session detail). The
    Delegation schema is NOT bumped — its records stay as they are, and the
    per-turn facts the UI reads ride the user-message row
    (`context_epoch`/`profile`/`harness`/`location`/`write_policy`/
    `base_commit`). A pre-capture session simply has no envelope and no facts;
    migration is lazy, and nothing rewrites old rows.
18. The snapshot SCOPE is gitignore-adherent, and the caps are HIGH (user
    ruling 2026-09-26, revised twice the same day). The ledger covers what git
    tracks plus what git does NOT ignore. Gitignored entries are declared out
    of scope as a whole — never copied, never restored, never watched by the
    guard — and `manifest.out_of_scope` records the count and bytes. The
    project already wrote that rule in `.gitignore`, so this is a scope
    decision, not a budget one. A half-admitted ignored tree (some files in,
    some out, decided by size and name order) was rejected by the user as
    incoherent, and the objection is correct: it half-restores a build
    directory, and it leaves the guard watching churny SMALL artifacts like
    npm's in-tree lockfile. The byte caps (512 MiB per file, 8 GiB per
    snapshot, 16 GiB per project ledger) are deliberately high: gitignore
    adherence is what keeps the ledger small, so the budget is a last-resort
    valve for a project that ignores nothing, not the primary cost control. A
    4GB VM disk or a `node_modules` tree is gitignored and never reaches this
    code. The lesson from the user's own OpenCode incident — full-disk
    snapshots, 4GB per session — is honoured by the SCOPE, not by a tight
    ceiling: a budget tight enough to bite on ordinary work is a budget that
    silently eats undo points. Losslessness is therefore bounded and DECLARED
    (`out_of_scope`, `excluded_files`, `policy` in every manifest), and the
    accepted gap is explicit: an ignored file the turn deleted is not brought
    back, because it was never copied. A ledger is a per-session rollback, not
    a VCS; the honest contract is "undo this session's work", not "restore the
    universe".
19. Retention is REACHABILITY-first, and the budget is enforced by refusing
    new work (user ruling 2026-09-26). Because ruling 5 lets undo target any
    user message, every Direct turn's before/after pair in a live session is a
    potential target: a GC may remove only what is outside the reachable set
    AND outside a keep-count/age floor, and the operator's GC is the only
    thing that shrinks the ledger. A project over its byte budget has a
    Direct turn REFUSED with the reason, before any provider work — never
    quietly run without an undo point, and never made room by expiring
    something a session can still undo. An unreadable transcript or an
    unloaded `ProjectManager`     makes retention undecidable and collects
    nothing: an empty thread list must never read as "nothing to protect".
20. A staged rollback is a TRANSACTION with a write-ahead log, in all three
    of its directions (user ruling 2026-09-27): the undo apply, the redo
    apply, and the commit-on-next-message. The plan and its phase are
    persisted BEFORE the first mutation, a cursor advances durably after
    each worktree, and the conversation tail is hidden only after the last
    one lands. Redo and the commit are in scope because they have the
    identical crash hole and share the same pairs — leaving them out would
    have meant shipping a resumable undo beside two unresumable
    neighbours.
21. A crashed transaction is resumed EAGERLY at boot, with a per-command
    resume as the backstop (user ruling 2026-09-27). Boot finishes what the
    user already asked for rather than leaving the server sitting on
    worktrees it had already rolled back; a client that retries the command
    resumes it too. Completion is forward, never a compensating rollback:
    a `committing` transaction's engine cut is a pointer set, so replaying
    it reaches the same history, and an applied worktree is recognised at
    its target instead of being restored twice.
22. **SUPERSEDED 2026-09-27 by `docs/SESSION_CHANGE_LOG_PLAN.md`** (kept for
    the record; the original text follows). A worktree that is at NEITHER the
    pre- nor the post-transaction state when a resume reaches it is REFUSED,
    loudly, and the transaction stays in flight (user ruling 2026-09-27). A
    guard can refuse, never repair — forcing the restore would silently
    discard work made during the crash window. The refusal is traced
    (`undo_recovery_blocked`) and the applied half is neither finished nor
    undone behind the user's back.
    **What replaced it:** the refusal was the wrong answer to a permanent
    conflict. Waiting cannot make a drifted tree converge again, so refusing
    only ever produced a wedged session — a half-rolled-back worktree, a
    conversation that still shows the turn, and no way forward. The rule is
    now "reverse what you can attribute, record what you can't, never wedge"
    (see the change-log plan, §Failure policy). The guard still runs and
    still detects; only its consequence moved from refusing the command to
    recording the divergence, keeping the snapshot pinned so retention cannot
    collect the undo point for work that is still in the tree.
23. Only the cursor's OWN events land with the cursor (user ruling
    2026-09-27): `undo_recovery_started` / `_completed` / `_blocked` and
    `undo_conflict`, traced under `undo-{session_id}` (undo runs outside any
    chat turn, so it has no delegation to hang a trace off) and published on
    `session.undo_changed` so a live client refetches. The rest of the
    Step 5 vocabulary (staged / redo / commit / snapshot capture) stays in
    Step 5. The UI reads the phase, not a boolean: `staged` and
    `committing` are staged, `applying` is not (the tail is not hidden yet).


## Goal state

A user can submit alternating Orchestrate and Direct messages in one
conversation. The same Sweave session and engine history remain, while each
turn runs with the correct mode, cwd/worktree, profile, and permissions.
A user can undo any user message, optionally redo before continuing, and
then replace the undone branch with a new message. The active worktree and
active Git history exactly match the selected branch; recovery data remains
lossless but invisible to normal history.

## Feature design

### 1. Server-authoritative session state machine

Introduce a monotonically increasing session revision and operation IDs for
mutating commands. Mode selection, send, retry, edit, undo, redo, and cancel
carry an expected revision. The server accepts the first valid transition,
commits it durably, and returns the new revision/event sequence. Duplicate
operations are idempotent; stale operations receive a conflict response and
the UI refetches authoritative state.

The UI may optimistically show a provisional bubble or staged undo, but it
never decides whether a branch, worktree, permission, or commit transition
committed.

### 2. Per-message mode and per-turn execution envelope

Replace the current session-level mode mutation as the authoritative path.
The send request carries the selected mode for that message. The server
persists it on the user turn/message metadata and builds one execution
envelope containing:

- mode and effective agent profile
- model selection
- cwd/worktree identity and base commit
- project/permission scope
- write scope
- conversation branch/revision
- turn and session identifiers

The engine receives the current envelope on every run. The current profile
is rebuilt at the safe provider-turn boundary; a mode switch does not mint a
new engine session. A system-context revision/epoch may record instruction
or location changes, but the user conversation/session remains unchanged.

The mode toggle in the UI becomes a composer draft selection. It is captured
when the user submits, and the current turn displays the captured mode.

### 3. Worktree snapshot ledger

Introduce a server/engine-owned snapshot record for every isolated turn:

- worktree identity and branch
- base and resulting commit
- tracked diff and index state
- untracked, NOT-ignored files (the turn's own new source)
- deletions, renames, and modes
- parent turn/branch identity

**Scope is gitignore-adherent (ruling 18).** Gitignored entries are not part
of the record's content: they are declared out of scope in
`manifest.out_of_scope` (count + bytes) and are never copied, never restored,
and never watched by the change guard. The project already wrote that rule in
`.gitignore`, so this is a scope decision rather than a budget one. In-scope
extras are additionally bounded by a per-file cap and a per-snapshot budget,
with every drop declared in `manifest.excluded_files` and the limits recorded
in `manifest.policy`. The caps are high on purpose — see ruling 18.

Snapshots are immutable. They are never *expired* while a live session could
still undo or redo to them: retention collects only what is unreachable, and a
project over its byte budget refuses new snapshots loudly instead (ruling 19).
The active worktree is never restored by mutating an unrelated checkout. Dirty
external changes *within scope* are detected and never silently discarded;
changes to out-of-scope paths are neither detected nor restored, because a
restore cannot discard what it never writes. Settled child worktrees follow the
existing remove-after-settle lifecycle: capture the immutable snapshot first,
then remove the checkout; undo/redo recreates the checkout from that snapshot
when needed.

The ledger records commit ranges separately from snapshots. If a turn
created commits, undo moves the active branch pointer to the pre-turn commit;
if it did not, undo restores the tree snapshot. A revert commit is never
created.

### 4. Staged undo/redo transaction

Undo is a durable staged operation, not a branch creation:

1. Validate the target user message, session revision, worktree ownership,
   and idle turn state.
2. Capture/resolve the pre-target conversation boundary and all touched
   worktree snapshots.
3. Move the active view/pointer to the boundary and restore the worktrees.
4. Put the removed user prompt into the composer for edit/resend.
5. Keep the old branch and snapshots available for redo/recovery.

Redo before a new message restores the exact prior worktree, commit pointer,
and active conversation boundary. It creates no new commit.

The next submitted message atomically:

1. commits the staged rollback,
2. removes the undone tail from the active conversation,
3. moves the active branch to the pre-turn commit/tree,
4. appends the replacement message and runs it.

After this commit, normal redo is unavailable. Hidden recovery/audit data is
retained according to the snapshot retention policy.

A parent turn transaction includes the parent Direct worktree and every child
worktree touched by that turn. The main project checkout is never a target of
this transaction.

### 5. Retry, edit, and undo separation

Retry and edit remain branch/supersede operations on the same Sweave session:

- retry creates a new attempt while retaining the old branch as superseded;
- edit appends/forks a revision at the target user message;
- history sent to the engine is projected from the active branch only.

Undo is different: it stages a reversible rollback and is committed only by
the next user message. No implementation may silently turn undo into a
normal retry or vice versa.

### 6. Permission scope and stream state

Permission configuration is derived from the current turn envelope. Grants
are scoped to the active agent/profile and worktree/location, and cannot
leak across a mode or worktree transition. A pending permission is a
server-side turn state that blocks tool execution and resumes exactly once.
The UI cannot advance the turn by optimistically completing a permission
request.

### 7. Recovery and observability

Persist enough state to reconstruct:

- active branch and conversation boundary
- staged undo/redo operation
- current mode/envelope
- worktree snapshot identities
- last committed revision

Expose trace/WS events for envelope resolution, snapshot capture, staged
undo, redo, commit, conflict, and recovery. Session detail should show the
active mode/location and whether a rollback is staged without exposing
hidden recovery history as normal conversation content.

## Implementation sequence and gates

### Step 0: Contract and Git probes (0.5 session) — complete

- Verify the current engine can change `cwd`, profile, and permissions per
  `/run` while retaining one journal.
- Probe Git snapshot/restore for tracked, untracked, ignored, deleted, and
  committed states on Windows worktrees.
- Decide the additive engine protocol shape/version bump.
- Done gate: hermetic contract tests and a real-git probe demonstrate exact
  restore and active-history rewind.

Step 0 findings (baseline recorded 2026-09-25):

- Existing focused gates pass: 118 Python engine/protocol tests, 11
  Direct/rerun/edit chat tests, 2 real-Git worktree tests, and 20 Node
  search/permission tests. Engine syntax checks also pass.
- A real linked-worktree probe captured branch, staged diff, binary diff,
  index, untracked, and ignored inventory successfully.
- `/run` already carries a fresh `cwd`; persistent `always` grants are
  process-global and keyed only by engine session, so they can cross mode
  or location transitions. The envelope must add an explicit grant scope.
- The native engine journal has a history pointer but no file snapshot,
  redo, or staged transaction. The ledger belongs in Sweave, with the
  existing engine revert pointer reused only for the committed history cut.
- Protocol validation currently ignores unknown fields, so the envelope
  needs an explicit versioned contract rather than an unvalidated additive
  field.

### Step 1: Server state/revision protocol (1 session) — complete

- Add session revision, operation IDs, compare-and-swap transitions, and
  idempotent command handling.
- Make mode/send/rerun/undo/redo/cancel use the server state machine.
- Done gate: stale/duplicate/out-of-order command tests, restart tests, and
  existing busy-guard behavior.
- Closed 2026-09-25: cancel joined the state machine (optional revision per
  ruling 14, `operation_id` receipts that survive a reload) and the UI
  recovered from stale-revision conflicts (ruling 15). The whole
  `mode`-mutation path is deliberately NOT revisioned: it is a legacy
  compatibility endpoint superseded by per-message mode capture (Step 2),
  not a conversation transition.

### Step 2: Per-message mode and turn envelope (1 session) — complete

- Move mode capture to the submitted user turn.
- Build one envelope per turn and render it in records/traces/UI.
- Re-resolve current profile, cwd, and permissions on every provider turn.
- Done gate: Orchestrate -> Direct -> Orchestrate retains one session/history
  and uses the correct location/profile on each next turn.
- Closed 2026-09-25 (rulings 16-17): `sweave/chat/envelope.py` resolves the
  envelope once per turn in `_run_turn_body`; the `write_policy` it names
  comes from the same table the runtime applies (`ORCHESTRATOR_WRITE_POLICIES`),
  so the recorded name cannot describe a map that was not used. Recorded on
  the `turn_envelope` trace event, the turn's user-message facts, and
  `Session.last_turn_envelope`. Legacy coverage: a pre-capture turn is
  honestly un-undoable, gets migrated in place by a rerun, shows no mode
  badge/undo affordance, and — with staged-undo tails — is excluded from the
  prompt's transcript reference.

### Step 3: Worktree snapshot ledger (1.5 sessions) — complete

- Add immutable per-turn snapshot creation and retention.
- Record commit ranges and restore exact active tree state.
- Exclude/protect the main checkout from rollback.
- Done gate: real-Git tests for commits, untracked/ignored files, dirty
  trees, and parent/child worktree transactions.
- Closed 2026-09-26 (rulings 18-19). The two open items landed: the ledger
  is BOUNDED (per-file cap + per-snapshot budget, with every skip recorded
  in the manifest), restore works by OWNERSHIP instead of a blanket
  `git clean -fdx`, and retention is reachability-first with a loud budget
  refusal. `sweave snapshots <project>` is the operator entry point, dry run
  by default. See "Snapshot policy and retention" below.

### Step 4: Staged undo/redo (1.5 sessions) — complete

- Add server-side undo/redo commands and durable staged state.
- Implement target lookup, composer restoration, redo-before-submit, and
  atomic commit-on-next-message.
- Ensure the active branch contains neither the undone work nor an undo
  commit.
- Done gate: full lifecycle tests including two consecutive undos, redo,
  replacement message, restart, and live-turn 409.
- Closed 2026-09-27 (rulings 20-23): the staged rollback is a
  write-ahead-logged transaction in all three directions, with a durable
  apply cursor, an eager boot resume plus a per-command backstop, a
  fail-loud drift policy, and the cursor's own recovery/conflict events.
  Every done-gate item is covered, restart included (a new
  `ProjectManager` reads the transaction back off disk). See "The apply
  cursor" below.

### Step 5: Retry/edit/permission integration (1 session) — partial

- Keep retry/edit branch semantics separate from staged undo.
- Scope permission grants and pending asks to the turn/location envelope.
- Add recovery and conflict events.
- Done gate: branch isolation, permission leakage, and stream-hold tests.

### Step 6: UI/API contracts and migration (1 session) — partial

- Replace the session-mode mutation UX with per-message mode capture.
- Add undo/redo affordances and authoritative staged-state rendering.
- Migrate old sessions lazily; mark old worktrees/snapshots without
  destroying them.
- Done gate: UI unit tests, frontend build, smoke check, and a live
  mode-switch/undo/redo scenario.

Current status against the code (2026-09-27):

- Step 1 is complete: send, rerun, undo, redo, and cancel all use revisions
  and operation receipts (cancel with an OPTIONAL revision, ruling 14), the
  receipts are durable across a reload, a stale command is inert (no bump, no
  receipt), and the UI drops optimistic state + refetches + says so on a
  revision conflict (ruling 15).
- Step 2 is complete: per-message mode, the v4 `turn_id`/`mode`/
  `project_dir`/`write_scope` wire envelope, and the resolved envelope's
  observability (trace + session detail + per-turn facts, fingerprint epoch)
  are all wired, and legacy pre-capture history is covered on both sides
  (server: un-undoable, rerun-migrated, never leaked into the prompt
  reference; UI: no mode badge, no undo affordance).
- Step 3 is COMPLETE: the ledger, restore/remove, created-worktree metadata,
  external-change guard, and main-checkout protection, plus the two items
  that were open until 2026-09-26 — a bounded, declared capture policy and
  reachability-first retention with a loud budget refusal. Both are covered
  by real-Git tests.
- Step 4 is COMPLETE: staged undo/redo, descendant aggregation, branch rewind,
  replacement commit, and live-descendant rejection, plus the crash-resumable
  apply cursor across all three directions (rulings 20-23) — see "The apply
  cursor" below. Every item in its done gate is covered: two consecutive
  undos + redo + replacement (`tests/test_session_undo.py`), a real restart
  from disk, a live-turn 409, and the cursor's own crash/resume/refusal
  matrix (`tests/test_undo_apply_cursor.py`).
- Step 5 is partial: retry/edit remain separate and engine grants are scoped;
  the cursor's recovery/conflict events are in (ruling 23), and the wider
  event vocabulary plus the full stream-hold matrix remain open.
- Step 6 is partial: composer mode capture, undo/redo affordances,
  authoritative staged rendering (phase-aware, ruling 23), and
  stale-revision recovery are wired; a "recovery needed" affordance for a
  refused resume, migration, and a live v4 mode-switch/undo/redo scenario
  remain open.

Next step in order: **`docs/SESSION_CHANGE_LOG_PLAN.md`** — the recovery
substrate these steps stand on gets rebuilt as its own system (record /
attribute / apply, git-tree storage, tool-stream attribution with
reconciliation as the guarantee), and its §Failure policy replaces ruling 22.
Its Step 0 is a probe, not code. Steps 0-4 here are closed; Step 5's event
vocabulary and Step 6's migration are not blocked by that plan and not
sequenced by it either — their order is a planning-round call.

## The apply cursor (ruling 20-23, Step 4 close)

**The hole it fills.** `undo_turn` used to validate the whole plan, then
mutate N worktrees in a loop, and only THEN write `Session.undo_state`. A
crash in the loop left trees half-rolled-back with nothing on disk saying a
rollback was in flight, no redo target, and an operation receipt stuck at
`status="accepted"` — which a client retry read as a turn that was still
running, via a snapshot the server fabricated. The transaction is now
write-ahead logged in `undo_state` (a META field, so `save_session` is the
whole durability story):

| Phase | Meaning | Written by |
|---|---|---|
| `applying` | the plan is durable; worktrees may be partly rolled back; the tail is NOT hidden | before the first mutation |
| `staged` | every worktree is at its target and the tail is hidden; redo replays from here | after the last worktree |
| `committing` | the engine history cut is in flight | before the cut |

with `cursor` (the next worktree index), `direction`, `operation_id` (the
undo that created the state) and `driving_operation_id` (the command
currently applying it). The order inside a transaction is: validate all →
write `applying` + plan → apply one worktree, persisting the cursor after
each → hide the tail in the BODY → flip to `staged` in the META. Every step
is idempotent, so a crash anywhere replays into the same outcome.

**Two effects, not one.** The first implementation of the replay check
asked "is the worktree already at its target?" and, for a removal, answered
with `not path.exists()`. That is wrong, and the existing descendant test
caught it: `remove_worktree` also rewinds the branch to the recorded head,
so a resume that saw the checkout already gone skipped the rewind and kept
the exact work the rollback existed to discard. `WorktreeSnapshotStore.
at_target(snapshot_id, removed=True)` is the honest predicate — the
checkout gone AND the branch on the snapshot's head. A pair's apply is
whatever its method does, not what its first observable effect looks like.

**Recovery is forward, and it is visible.** The boot sweep
(`ChatLoop.resume_undo_transactions`, wired in the lifespan right after the
ChatLoop is built) finishes every in-flight transaction; each mutating
session command resumes one first, and a client's retry of the original
`operation_id` gets the finished transaction plus a settled receipt. A
`committing` transaction replays the engine cut, which is safe because
`POST /revert` only sets a pointer (`sweave-engine/src/serve.js:829`).
Refusals are loud: drift raises `UndoConflict`, leaves the phase in place,
and traces `undo_recovery_blocked` (ruling 22). One unwedged thread never
stops boot — the sweep reports it and moves on.

**The receipt honesty fix.** A receipt is written BEFORE the work, so a
receipt in flight with nothing running is the signature of a process that
died in between. That used to be answered with a fabricated
`TurnActiveError` snapshot — a fiction the client could not escape, since
every retry collected the same phantom. It is now `StaleOperationError`
(409 `operation_stale`), which names the one thing that moves it forward: a
fresh `operation_id`.

## Explicit non-goals

- No new user session for primary mode switches.
- No OpenCode harness migration or OpenCode Standalone file-state
  compatibility layer.
- No undo of main-checkout Orchestrate turns.
- No independent child-worktree undo.
- No forced commit, merge, push, or automatic PR creation.
- No destructive Git garbage collection as part of undo/redo.
- No UI-only branch, permission, or commit authority.
- **No capture, restore, or change-guard coverage of gitignored paths**
  (ruling 18). An ignored file the turn deleted is not brought back, and an
  ignored file the turn changed is not reverted. This is the declared scope
  boundary, not an oversight: the ledger is a per-session rollback of the
  worktree, not a VCS, and `.gitignore` is the project's own statement about
  what is not source.
- **No age-based expiry of undo points** (ruling 19). Retention collects
  unreachable snapshots only; a live session's reach is never traded for disk.

## Snapshot policy and retention (ruling 2026-09-26, Step 3 close)

**Why it was not cosmetic.** The ledger captured EVERY untracked and ignored
file with no bound. Measured on a real linked worktree: **10.4s and +98.4MB**
for a 1,501-file/98MB ignored payload, and 196.8MB after the second capture.
`capture` runs twice per Direct turn (pre + post) and `_fingerprint` re-reads
every byte of every file on each `matches()` guard. In this repo the ignored
set is **57,665 files / 447MB**, which put Direct mode out of reach. The same
probe showed the snapshot was in fact *lossless* for ignored state, so this
was a cost problem, not a correctness one — the policy bounds cost and
declares the gap rather than pretending.

**The policy.** SCOPE first: tracked files plus untracked, non-ignored extras.
Gitignored entries are declared out of scope wholesale (`out_of_scope`, with
count and bytes) and never copied — the project already wrote that rule. The
caps then bound the in-scope extras only, and they are high: 512 MiB per file,
8 GiB per snapshot. A budget tight enough to bite on ordinary work is a budget
that silently eats undo points; the size problem is solved by scope, not by a
ceiling. `manifest.policy` records the limits, `excluded_files` records what a
cap dropped, and both are declared rather than silent.

**Restore is the inverse, by ownership.** The old `git clean -fdx` deleted
every untracked+ignored file and only round-tripped because the ledger had
copied them all; under any bounded policy it would destroy state the ledger
cannot restore. Restore now: `reset --hard` + branch checkout for tracked
content, delete the extras neither snapshot claimed (the turn's own debris),
restore the extras that were captured, and leave everything declared out of
scope — ignored entries and cap-dropped files — exactly as it is. Ownership is
the union over BOTH snapshots, which matters: a file the turn *deleted* is
absent from the later manifest, and reading only that would flip "we never
claimed this" into "delete it", aiming the debris rule at our own history. The
ledger's own root is never touched. Declared gap: an ignored file the turn
deleted is not brought back, because it was never copied.

**The guard watches the in-scope tree only** (revised twice on 2026-09-26; both
earlier cuts were wrong). The guard exists to stop a restore from silently
overwriting work it did not expect, so its scope is what restore writes:
tracked files, captured extras, and extras present now that restore would
delete as debris (a human's new file must still trip it). Out of scope are the
cap-dropped files and every gitignored entry — neither can be discarded by a
restore, so neither may block one. Without this, an `npm install` between two
turns refused the undo with "worktree changed since the last snapshot". Two
implementation notes, both learned the hard way: `git status --ignored`
expands every ignored FILE into its own `!` line, so the status blob is
filtered by the same out-of-scope set (the ledger's own root is filtered as a
path PREFIX, since git lists the snapshot files, not the root); and the
out-of-scope normalisation was comparing paths against stringified dicts, so
it filtered nothing. Four tests pin the scope: install churn on SMALL ignored
files does not trip it, a new undeclared in-scope file does, tracked edits
do, and captured-extras edits do.

**Retention.** `sweave/workspace/retention.py` computes reachability from
durable state only — the `turn_id` on every active user-message row plus
`Session.undo_state` (including the `undo_current` capture redo replays
from) — so no Delegation schema bump is needed (ruling 17). `plan_gc` is a
pure dry run; `run_gc` deletes exactly what the plan listed. A snapshot is
collectable only when it is unreachable AND outside the newest-N floor AND
older than the age floor; the last two exist so a reachability bug can never
empty a ledger in one run. With no budget the walk collects every eligible
orphan (what an operator asking for a GC expects); with a budget it stops as
soon as the ledger fits.

**Fail-closed paths**, because an empty answer here deletes undo points:
`list_sessions` returns META shells (`.messages` empty), so bodies are faulted
with `get_session`; a session whose `message_count` is non-zero but whose
transcript reads back empty raises; and a project with session files on disk
but none loaded (an un-`load()`ed `ProjectManager` — `__init__` does not load)
raises. All three raise `RetentionUndecidable` and collect nothing.

**The loud refusal.** `enforce_budget` raises `SnapshotBudgetExceeded` on the
turn's `before` capture, so an over-budget Direct turn is turned away with the
reason and the remedy BEFORE any provider work — nothing is written, nothing is
lost, and the thread never grows a turn with a silently missing undo point.
The check rides the existing "snapshot unavailable" control flow, and the
after-capture's raise is swallowed by that path's blanket `except` after the
budget event is traced, so a mid-flight trip is recorded rather than silent.

## Risks

- Git snapshots must cover more than `git diff`; untracked and ignored state
  is required for losslessness. **Now bounded** (ruling 18): covered up to
  the policy's caps, with every skip declared in the manifest.
- Hidden recovery data needs a retention/GC policy that does not invalidate
  redo or audit guarantees. **Landed** (ruling 19): reachability-first, with
  the budget enforced by refusing new work rather than by expiring anything
  reachable.
- Engine protocol changes must be additive and versioned coherently with the
  frozen protocol policy.
- Existing dirty worktrees and concurrent lanes must not be mistaken for
  session-owned rollback state.
- A staged undo crossing a mode/location change must be rejected or resolved
  explicitly, never applied to the wrong worktree.

## Technical follow-ups

Resolved during execution:

- The v4 wire envelope carries `turn_id`, `mode`, `project_dir`, and
  `write_scope` without rotating the durable engine session.
- Per-run `cwd` variation and journal continuity are covered by the real
  sidecar tests.
- The snapshot manifest/restore format is implemented for Direct and child
  worktrees.
- Migration behavior for sessions created before per-message mode capture:
  LAZY, and that is the ruling. Nothing rewrites old rows; a pre-capture turn
  stays readable and rerunnable, a rerun migrates the row it touches in
  place, undo refuses it with an explicit reason (no ledger exists), and the
  UI shows no mode badge or undo affordance for it. The envelope/facts
  columns are simply absent, so every reader treats null as "not recorded".
- The 2026-09-25 Stop-bubble finding. Mechanism, evidence, and fix are in the
  live-gate section above. The transferable lesson: when a Stop is
  implemented, the cancel flag must be set before the FIRST thing that can
  kill provider-side work, and "which kill is first" has to be read off the
  code — `JobRunner.cancel_subtree` aborts the root chat record too, so it,
  not `_kill_parent_turn`, is the kill that races the turn body.
- The snapshot ignored-file policy and retention/GC (rulings 18-19), designed
  and measured in the section above.
- The apply cursor (rulings 20-23), designed in "The apply cursor" above. The
  transferable lesson: a multi-target mutation is a transaction or it is a
  bug, and "already done" has to be asked of the OPERATION, not of its first
  visible effect.

Still open:

- Server-side commit-range detection when a turn changes the branch.
- **A remedy for a REFUSED recovery — SUBSUMED 2026-09-27.** Ruling 22 (refuse
  a drifted resume, stay in flight) made this a dead end: the session stayed
  `applying`, every undo/redo was refused by the same guard, and the only
  exits were manual git or hand-editing `undo_state` out of the session json.
  Ruling 22 is now superseded by `docs/SESSION_CHANGE_LOG_PLAN.md`
  ("reverse what you can attribute, record what you can't, never wedge"), so a
  degraded rollback is a RECORD rather than a state to escape, and no
  `abandon` endpoint is needed. Not implemented here by ruling (substrate
  first, 2026-09-27): the refusal path is still in the code until the log
  lands.
- A "recovery needed" affordance in the composer for a session whose resume
  was refused. The server exposes it (`undo_state.status`, plus
  `undo_recovery_blocked` in the trace and `session.undo_changed` on the
  wire) and the UI reads the phase correctly, but nothing renders the
  blocked state. Step 6 territory; subsumed in spirit by the change log's
  degraded-state notice (its Step 5).
- A duplicate `operation_id` is resolved against the receipt only AFTER the
  target validation, so replaying a completed undo now fails with "Undo
  target is not active" instead of returning the recorded result. Harmless
  (the caller has its answer) and pre-existing, but the ordering reads oddly
  if a client ever retries blindly.
- The tracked-file copy in the ledger is largely redundant with the
  `head`/`index.bin`/diff trio Git already provides. Bounding it the way the
  in-scope extras are bounded is a plausible follow-up, but it changes restore
  mechanics, so it was deliberately left out of the policy commit.
- **A tool-derived change ledger instead of (or beside) point-in-time copies**
  (user idea, 2026-09-26 — recorded, not scheduled). Track the paths *we*
  touched through the tools and snapshot those, rather than copying tree state
  wholesale. Most of the data already exists: the engine reports every
  `tool.started`/`tool.completed`, chat turns persist compact `metadata.tools`
  rows (read window / write diff / bash command, capped), and the permission
  map already answers "what was this turn allowed to touch" — the orchestrator
  is `md_only` in the main checkout, `direct_full` in the Direct worktree,
  specialists have their own worktree policy. Why it is attractive: it is
  precise (exact paths, exact agent), cheap (no full-tree copy), and it
  inherits the scope ruling above for free, because a path no tool was granted
  is never captured. Why it is not a drop-in replacement, as the user
  anticipated: `bash` writes wherever it likes, so a tool-derived ledger is
  exact for read/edit/write and only best-effort once bash is in the loop — the
  same class of problem as a human editing between turns. The promising
  synthesis is a HYBRID: capture lazily, immediately before a tool writes a
  path, so only touched paths are ever copied, with the point-in-time snapshot
  demoted to a periodic safety net. That still needs the fingerprint guard to
  verify the result, and it is a larger change than a policy tweak.
- **Both of the two entries above are now SCHEDULED**, and in a bigger form
  than either was recorded: `docs/SESSION_CHANGE_LOG_PLAN.md` (2026-09-27)
  takes the tool-ledger idea as its attribution half, replaces the
  point-in-time file copy with git tree objects as its storage half, and
  replaces the fingerprint guard with a reconciliation diff as its guarantee.
  The "tracked-file copy is redundant with git" note above is that plan's
  storage thesis, and its Step 4 is where the copy store retires.
