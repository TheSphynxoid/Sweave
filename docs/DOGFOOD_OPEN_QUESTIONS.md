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

**Your call:**
1. Is a review budget (B) acceptable at all, given it can stop a
   review that is finding real bugs?
2. If yes, should it ask, or stop and record "review incomplete"?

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

**Your call:** is it acceptable for the orchestrator to do design work
itself, at the cost of its own context, or should design exploration
always be delegated?
