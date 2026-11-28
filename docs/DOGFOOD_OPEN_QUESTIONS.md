# Dogfooding: two open questions (for the user)

**Status:** open, 2026-11-28. Both come from slash-commands run 2
(`docs/superpowers/plans/2026-11-23-slash-commands-compact.md`, run-2
findings 3 and 4). Both are about *how much work an agent should do*.
That is policy, which AGENTS.md B1/B2 reserve for the user. The other
run-2 findings are fixed on master (the reviewer's `verdict` tool, the
model on the record, step text separation, `/compact` hygiene).

## Q1. What should a review cost? (run-2 finding 4)

### Evidence

| Run 2 | Steps | Input | Cache share | Time | `bash` |
|---|---|---|---|---|---|
| software-engineer (the work) | 252 | 42.5M | 100% | 28 min | 105 |
| reviewer (the backstop) | 930 | 177.2M | 100% | 1h12 | 847 |

**Where the cost comes from: the size of its history.**
- The reviewer's input averages **~190K tokens per step**. Every step
  re-reads a near-full history (cached, but the provider's weekly
  limit counts cached tokens too).
- So the cost is *steps × history size*. The history is mostly `bash`
  output: greps, targeted pytest runs, probes.

**Why the depth was worth it:**
- Its blocking finding was real, and the tests had missed it: a fake
  engine invented an `id` the real one never sends.
- It found it by running probes against the real engine.

**What it cost:** the weekly provider budget. The follow-up fix turn
then failed on a 429.

### Options

| Option | Kind (B1) | Cost effect | Risk |
|---|---|---|---|
| **A. Smaller history per step.** Compact the reviewer earlier (a lower `history_fraction` for the reviewer role), so its probe output is summarised instead of re-read 900 times | mechanism | Large: per-step input falls with no cap on depth | A summary can drop a detail the reviewer needed. Compaction is now visible and measured (A2b) |
| **B. A review budget with an ask.** At N steps (or N tokens), ask the human "keep reviewing or stop?". The turn soft limit (A4) already works this way | policy: default + knob (B2) | Bounded by the default | The human may be away (run 2's 48-min ask). The default needs evidence |
| **C. Two-tier review.** A cheap first pass reads the bundle and runs the task's own tests. Deep review (probes) only when the first pass finds something, or when the diff touches risky areas (security rows, the protocol, the engine) | policy + mechanism | Large on clean work, unchanged on risky work | Defining "risky"; two reviewer kinds to maintain |
| **D. A cheaper model for the reviewer** | policy | Proportional to price | Quality: the finding that mattered needed real probing |

### Recommendation

**A first, then B as a backstop. Hold C. Skip D.**
- **A** treats the cause without limiting depth. B1 says a cap is
  suspect when it only hides a mechanism problem, and here the
  mechanism is the history size.
- **B** catches what A doesn't. Its default should come from run 3's
  measured reviewer steps, not a guess.
- **C** may be right later, once we have more than one review to
  compare.

**What would change this:** if run 3's reviewer, with A, still
exceeds ~50M input on a normal task, C becomes the next step.

### User direction (2026-11-28)

A static budget is blind: a massive change needs a long review. Find
the underlying condition and fix that, slowly. Candidates the user
raised: carry tool results to the reviewer; use the diff system.
Options B and D are set aside.

### The underlying condition (measured on trace `2de699f7e17f`)

Each step re-sends the whole history. So a result costs
*its size × the steps that follow it*, and nothing ever leaves the
history. That makes the cost quadratic in review length.

- This model gives 168M against the measured 177M.
- Total tool output was only ~820 KB (~200K tokens). The 177M is that
  content re-read, not new content.

Where the cost came from:

| Source | Share of the re-read cost |
|---|---|
| Results that entered in steps 0–30 (orientation) | 31% |
| — of which: a 32 KB dump of the implementer's record | 4% |
| — of which: the plan, the spec, and the diff re-split per file and read again (the bundle's diff `.sweave/reviews/<id>.diff` was already read) | most of the rest |
| Old reasoning text | 17% |

The steps themselves: 573 of the 930 were one `grep` each. Each was
cheap in output but paid for the full history.

Simulation: keep a result verbatim for K steps, then replace it with a
one-line pointer (what it was, where to re-read it).

| Variant | Modelled input | vs as run |
|---|---|---|
| as run | 170M | 100% |
| pointer after 100 steps | 67M | 39% |
| pointer after 25 steps | 55M | 32% |
| pointer after 10 steps | 52M | 31% |
| pointer after 25 + old reasoning dropped | 28M | 16% |

The simulation assumes no re-reads. A real run would buy some back.
The low sensitivity to K means K can be generous.

**Why this answers "a static budget is blind":** the per-step history
becomes bounded by the *working set* (the last K steps plus the
reviewer's own notes), not by everything read so far. A massive review
costs roughly linear in its length, not quadratic, and nothing caps
its depth.

It is also A1's own lesson. The history holds *copies* of things that
already have an address (a file on disk, the bundle's diff). The
mechanism replaces a stale copy with its address.

### The candidates, re-framed

| # | Mechanism | What it removes | Notes |
|---|---|---|---|
| M1 | **Stale-result pointers** in the engine's provider view (every role, not only the reviewer). Output that has no address (a probe's run) is saved to the scratch folder first, so every pointer can be followed | the quadratic term (~⅔ here) | Owner: the engine's history assembly. The journal stays complete; the provider view is a projection of it (A3). Pointers are applied in batches, not every step, so the prompt prefix stays cacheable between batches |
| M2 | **A structured review bundle from Sweave.** It holds facts Sweave *witnessed*: the diff split per file and addressable, the diff stat, the plan section the task named, which tests the implementer ran and their exit codes as recorded in the trace | most of orientation (steps 0–30) and duplicate reads | Only witnessed facts, never the implementer's narrative. Run 2's real bug was a wrong test that passed, so the reviewer must still read the tests; it just doesn't have to rediscover where they are |
| M3 | Old reasoning dropped from the provider view | 17% | Provider-dependent; check what each provider expects back |
| — | Carrying the implementer's tool *results* (its greps, its reads) | little | They answer the implementer's questions, not the reviewer's. They are copies again, and they would weaken the review's independence |

**Open for the user:** M1 first (general, measured), then M2? And
should M1 apply to every role from the start, or to the reviewer first
as a trial?

## Q2. When should the orchestrator stop exploring and delegate? (run-2 finding 3)

### Evidence

| Run | Brief | Orchestrator steps before the first `defer` | Orchestrator input |
|---|---|---|---|
| 1 | "Build Tasks 1 and 2 of <plan>" | ~8 | 0.15M |
| 2 | Task 3 + a second fix, naming three layers | ~176 read/grep calls, ~75 min, one compaction | 30.0M |

In run 2 the orchestrator designed the work itself before delegating.
The specialist then built it in 28 minutes. Two runs are not enough to
tell whether the brief or the model's habit caused this. Under C1
(evidence before culprit), the cheap test is to run 3 with a
plan-backed brief like run 1's, and measure.

### Options

| Option | Kind | Effect | Risk |
|---|---|---|---|
| **A. Measure first.** Add "steps before the first `defer`" to the run measurement (`sweave watch --session`). Change nothing until run 3 shows the pattern again | evidence | None yet | One more run at the run-2 cost if it repeats |
| **B. Charter wording.** The orchestrator's prompt says to read only enough to write the brief and leave design exploration to the specialist | prompt | Unknown; prompts drift | The orchestrator's knowledge also feeds its synthesis; too little reading makes worse briefs |
| **C. A nudge.** After N read/grep steps with no `defer`, the engine adds one reminder to the turn (like the repeated-command detector) | mechanism with a default | Bounded | A default with no evidence yet (B2) |

### Recommendation

**A, then B if run 3 repeats it.**
- Run 3's brief points at a plan with numbered tasks, which is the run-1
  shape.
- If the orchestrator still explores for more than ~30 steps first,
  the brief was not the cause, and B is cheap to try.
- C only if B fails.

**Ruling (user, 2026-11-28): measure first (option A).** Count steps
before the first `defer` in run 3; commit to nothing until then. A
second suspect, beside the brief: the orchestrator may have explored
because it doubted the plan it was handed. Run 3 should show which.
The question of whether design work may stay with the orchestrator
waits for that evidence.
