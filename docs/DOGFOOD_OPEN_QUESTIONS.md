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

### Root cause (trace `2de699f7e17f` and the run-2 records)

The reviewer was handed nothing it could use. It rebuilt the review
from scratch, and then had no rule for when it was finished.

1. **Wrong task text.** The brief's "Original task" was
   `manifest.intent`. That field holds the orchestrator's *reason for
   delegating* ("…a specialist should own end-to-end"), not the task.
   The real task was on the record: the plan's line ranges, the
   constraints, the review focus. The brief did not include it, so the
   reviewer dumped `delegations.json` (32 KB) to find it.
   This is referent drift (A2): `intent` means two things.
2. **No diff address.** `diff_ref` was all null. The work ran in place
   on a branch, with no worktree and no branch recorded on the
   delegation. The bundle file `.sweave/reviews/<id>.diff` is 307
   bytes and has no diff in it. (An earlier note here said the
   bundle's diff was already there. That was wrong.) The reviewer had
   to find the commits through `git log` and split them by hand.
3. **No stopping rule.** The charter lists six generic dimensions
   (performance, supply chain, docs…) and says "be thorough". The
   brief never says what is being claimed, so nothing defines done.
   The reviewer's own todo list marked its planned review finished at
   step 459. It then spent 453 more steps, one `grep` each with little
   reasoning text, fact-checking every sentence of its summary, far
   outside the diff.
4. **No way to end.** It had no `verdict` tool. That is fixed on master
   (`aab3ce3`).

The cost is a symptom: steps × history, and the step count came from
1–3. The engine's history handling is the same for every role. The
implementer, which had a real brief, took 252 steps.

### The fix: rework the review step (built 2026-11-29, measured in run 3)

| # | Change | Owner |
|---|---|---|
| R1 | **Review packet from the record.** It holds the target's real task text; its commit range (base at start, head at finish), addressed by git rather than copied; and the diff stat. It is written into the bundle and the brief | `build_review_request` (job_runner), the one writer. The record must capture the base commit at start |
| R2 | **One meaning for the manifest.** The orchestrator's delegation reason and the implementer's report become separate fields. The report says what was done and how it was verified (gates run) | the delegation record schema |
| R3 | **A bounded review question.** Check the implementer's claims and the plan's review focus (if the task names one) against the diff. Done = every claim and focus item has a finding, then file the verdict. The generic dimensions apply to the diff, not the codebase | the backstop brief (`_build_review_task`) + the reviewer charter |
| R4 | The terminal action: the `verdict` tool | done (`aab3ce3`) |

R1–R3 are built: v17 `base_commit` + `reason`, bundle scope `commits`,
`sweave/runtime/review.py` `build_review_brief`, the reviewer charter.
What would show it failed: run 3's reviewer still spends more than ~30
steps orienting, or still re-checks findings after its checklist is
done.

With this, a review's length tracks the size of the change and of its
claims, not the size of the codebase. A large change still gets a long
review, which is right, and nothing caps it.

The stale-result view (pointers in place of old tool results) is a
general engine efficiency for every role. It is not the fix for this
finding, so it is parked.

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
