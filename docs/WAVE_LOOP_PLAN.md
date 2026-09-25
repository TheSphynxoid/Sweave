# Sequential orchestration waves — locked decisions + plan stub

Status: decided 2026-09-17, not yet planned. The planning session
formalizes steps/gates from this record; the executor does not
redesign the budget model below.

Thread: single-pass turns are structural today (straight-line body:
round 0 → join → synthesis → finish), not ruled — a synthesis-round
`defer` is accepted but never joined (orphans to Children by the
not-auto-joined rule). The fix-round workaround (review ping-pong
via fix modes/endpoints) is a wave by another name. This record
makes waves real instead.

## Rulings (user-locked 2026-09-17 — read first)

1. **Budget shape 1 + 2 + sponsored-fix per turn.** Round 0 free
   (initial dispatch, parallel or not). The orchestrator owns a
   margin of **2 extra waves** for follow-up dispatches —
   sequential passes with real contracts (backend settles →
   results ride the synthesis → frontend dispatched on them),
   parallel preserved as a per-round choice, never forced.
2. **Fix rounds are off-budget, never self-certified (proof, not
   claim).** A follow-up wave is a *fix* round iff its dispatches
   target review-flagged work sponsored by a blocking verdict
   (`request_changes`, reviewer or human) on record; the loop
   verifies sponsorship from records, never from the
   orchestrator's claim. No verdict → work wave → spends margin
   (or rejected with a clear line when margin is gone).
3. **Ping-pong fuse.** Sponsored-but-endless still spins in
   principle (finding → fix → finding …), so fix rounds get a
   generous circuit breaker per turn — a fuse, not a budget.
   Blow it and the turn escalates to human, never loops silently.
4. **Attribution at spawn.** Children render under the round that
   deferred them. The spawn round is stamped on the child record
   at defer time (resolved from the loop's live round registry,
   never the model) — a Delegation schema addition (version bump
   + migration per the store gate). The round-0 lanes gate is
   today's approximation only and dies with this feature.

## Goal state (sketch for the planner)

- `_run_turn_body` loops wait → synthesize → continue while the
  synthesis deferred new blocking work and budget remains; each
  cycle is `round += 1` with its own persisted round message.
- Charter defer contract rewritten to wave discipline (defer
  follow-ups, end turn, loop re-invokes); the end-your-turn
  wording that forbids waves goes away.
- Stop stays subtree-wide per delegation id (spans rounds, no new
  cancel machinery); turn_timeout fuse + depth/budget caps ride
  unchanged.
- Trace gains wave-boundary events (join set per wave).

## Explicit non-goals (locked)

- No unbounded waves (cap + fuse are the design, not tuning).
- No self-certified fix rounds (sponsorship check is load-bearing,
  not advisory).
- No lanes change beyond spawn-round attribution (the duplicate
  dies as a consequence).

## Rulings round 2 (user-locked 2026-09-18 — Q5–Q8)

- **Q5 — Fuse trip = escalation, never fail-loud.** Blowing the
  ping-pong fuse files the turn to the human (the ceiling
  keep/stop precedent), never a hard failure, never a silent
  loop. Escalation over interruption.
- **Q6 — Wave trigger + sponsorship (locked).** Only
  **blocking** synthesis defers trigger a wave — fire-and-forget
  children never do. Sponsorship is verified from records: a
  follow-up wave is a *fix* round iff a `request_changes`
  verdict sits on the target's record; the loop reads the
  verdict, never the orchestrator's claim. No verdict → work
  wave → spends the 2-margin (or a clear rejection when the
  margin is gone).
- **Q7 — Attribution field (locked).** New `Delegation.spawn_round`
  (int, schema v13→v14 + `_migrate_v13_to_v14` per the store
  gate), stamped from the loop's live round registry at defer
  time (never the model). The round-0 lanes approximation dies;
  lanes render under the spawn round.
- **Q8 — Order: review feature first, waves as own milestone.**
  Orchestrator owns execution order from here; waves formalize
  after the user-visible review slice lands.

## Wave/backstop ordering (locked 2026-09-18)

The backstop runs at turn end; under waves "turn end" moves to
after the FINAL wave. The backstop therefore runs after the
loop, never after round 0 — intermediate waves must not trigger
it (their `review` children are wave inputs, not uncovered
leftovers). Timer scope: `turn_timeout` bounds the whole turn
across waves (fuse rides unchanged); per-wave waits stay bounded
by the same scope.

## Open points for the planning session

- Field fossil (2026-09-18, session
  `Sweave-20260918-002816-34a49c`): reviewer `4e6868a49400`
  created 01:01:10 during the synthesis round, turn closed
  01:01:27 without joining it — the accepted-but-never-joined
  middle in the wild. The loop must join synthesis-round defers
  or reject them; silent orphaning ends here.
- Fuse threshold number (generous; escalate on trip per Q5).
- Sponsorship scope matching details (verdict → target matching
  is record-id direct: the verdict sits ON the target).
- Prompt deltas beyond the defer contract.
- Test matrix shape (wave loop, cap, sponsorship positive +
  negative, attribution, stop mid-wave-N).

## Handoff note (2026-09-19)

Untouched by design — Q8 keeps waves behind the review feature,
which is itself stalled (see REVIEW_FEATURE_PLAN "Execution status
(handoff, 2026-09-19)"). No execution, no commits, no branches from
this plan. The formalization session (planning, not execution)
still owes: step/gate detail from the locked budget model, the four
open points above, and a decision on whether the synthesis-round
join-or-reject fix (field fossil) ships as part of this milestone
or as a stopgap ahead of it.
