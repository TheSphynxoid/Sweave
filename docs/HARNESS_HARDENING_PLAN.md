# Harness hardening — plan of record

**Status (refreshed 2026-11-30):** planned 2026-11-23 (user-ruled
reshuffle), resliced the same day. **Phase A is done** (A1, the A3
bypass, Step W, Step R, A2b, A3b, A4) and so is B2, so **dogfooding
resumed** (runs since 2026-11-23 are in
*Progress*, latest **run3** 2026-11-30). The cost pass that followed
run3 (batching line, history-size setting, reasoning replay
`4ea9741`) is not yet measured live: the next small run checks it.
Open here: Phase B's B1 (review flow), B3 (commit stamp + stats) and B4
(soft interrupt), checked against the code 2026-11-30; then Phases C, D.
Supersedes the order of the remaining `docs/CONCURRENT_TOOLS_PLAN.md`
work: Phase A and B here land before that plan's Steps 4, 5 and 7.

## Why

The first three dogfood runs (2026-11-23) showed that harness flaws cost
more than the features being built, and every run pays for them again:
the `bash` tool reported 170 of 174 test runs as successes while the
test hung; the history window slid every step once past its budget and
dropped the prompt-cache share from ~100% to ~1%; a 300-step ceiling
killed a specialist although the soft-cap ruling says ceilings ask; and
the review flow left the human with "needs input" and nothing to act on.
Most of these were already specified and never built (see Spec debt).

## Rulings (user-locked 2026-11-23)

1. **Order:** Phase A (harness honesty and waste), then Phase B
   (supervision), then the rest of the concurrency plan, then the
   differentiators. Small fixes slot in anywhere.
2. **Dogfooding pauses** after the in-flight Step 3 run and restarts at
   the resume gate below (resliced 2026-11-23: the gate is only what a
   run needs to survive and be measurable, not the whole of Phase A).
   During dogfooding, a run that dies of a *harness* flaw (not a model
   mistake) pauses dogfooding again until that flaw is fixed.
3. **Every run is measured** with the fields in "Measurement" and
   recorded in this document (until B3 moves collection into Sweave).
4. **No default step ceiling.** A per-project cost knob may set one; a
   set ceiling asks keep/stop, never kills. Any trip resumes the same
   session. (Supersedes the 2026-09-15 ceiling values.)
5. **The history budget derives from the model** (registry
   `limit.context`), as an overridable default fraction; an engine
   constant is wrong. Near the budget the engine compacts once into a
   stable prefix instead of sliding the window per step.
6. **"Always allow" outside the project scopes to the folder**, with
   the secret-store guard (ruled earlier the same day; see
   `CONCURRENT_TOOLS_PLAN.md` follow-ups and `SECURITY_PLAN.md` D2).
   **Clarified 2026-11-23 (B2 run):** the guard itself is an invariant,
   always on, with no off switch. What a project configures is where a
   folder becomes too significant to grant: a folder with more than N
   subfolders (the user folder is the example) stays exact-path, and N
   is a per-project setting with an evidenced default. Folders *inside*
   a secret store stay exact-path too (operator review finding).
7. **How work is done** (resliced 2026-11-23): Phase A is built
   directly in the operator session, tests first: A1 and the A3 bypass
   (done), then Step R, then A2b, A3b and A4. Dogfooding resumes after
   Step R on other plan steps, so the remaining Phase A items are
   measured against live runs as they land.
8. **Parallel or sequential is the model's question to the human, and
   the system facilitates rather than constrains** (user-locked
   2026-11-24, from the cmds1 run). When the orchestrator has two or
   more independent tasks it asks, every time, through `ask_human`,
   whether to run them in parallel (faster) or one after the other
   (slower, cheaper), naming the trade-off. No config knob: a standing
   preference lives in memory, because this is a question for the LLM,
   not the system. Sweave supplies true facts (where each turn runs,
   who else is working in the same tree) and does not queue writers or
   deny git commands to prevent clashes. See "Facilitation for parallel
   work" under Small fixes.

## Starting point (verified 2026-11-23 at `ed2b5ea`) and owners

| Invariant / question | Owner |
|---|---|
| What a `bash` call reports (status, output tail) | `runBash` in `sweave-engine/src/tools.js` |
| What history the provider sees per step | `capHistory` + `HISTORY_MAX_*` in `sweave-engine/src/sessions.js` |
| Model context limits | the model registry (`models.meta.json` `limit.context`, read through `sweave/config/`) |
| When a turn stops by count | `MAX_ITERATIONS*` in `sweave-engine/src/loop.js` (cost backstop) |
| Keep/stop on a ceiling trip | `_ceiling_hold`, `sweave/runtime/job_runner.py:1703`; reads the escalation store through `JobRunner._soft_store()` (bypass cause found and fixed 2026-11-23, see Progress) |
| The escalation store | `state.escalation_store` (built in `server.lifespan`); projections: `ChatLoop.escalation_store`, `SpecialistRuntime.escalation_store` |
| Loop health (doom, stuckness, failure volume) | guards in `runLoop`, `sweave-engine/src/loop.js`; the destination detector is specified in `docs/PLUGGABLES_PLAN.md` |
| Which kind of attention a record needs | `needs_attention` (one flag, two meanings), set in `runtime/job_runner.py:2559` |
| Where the human acts on it | `TurnDelegations.tsx` (chat card), Children/Plan pages |
| A review's verdict | reviewer output text only; `Delegation.verdict` stays empty |
| Permission grants | grant store in `sweave-engine/src/loop.js` (`resolveAsk`, `approvalMatches`) |
| Run stats | usage ledger, `/api/stats/summary` (`docs/USAGE_LEDGER_PLAN.md`) |

## Measurement

Per delegation, from its trace (until B3 makes Sweave record them):
steps, input tokens, cache-read share, wall time, tool calls, `bash`
calls, compactions (the engine's history summaries, counted apart
from steps), permission asks, how it ended. Per run: the Sweave commit the
server ran, the model, human stops.

### Baseline (all on `opencode-go/glm-5.3-flash`)

| Run (server commit) | Delegation | Steps | Input tokens | Cache read | Wall time | Tool calls | `bash` | Compactions | Asks | Ended |
|---|---|---|---|---|---|---|---|---|---|---|
| Step 2 (`5d61826`) | orchestrator | 42 | 2.45M | 92% | 55 min | 54 | 0 | — | 0 | done |
| | backend-specialist | 277 | 24.75M | 73% | 51 min | 281 | 188 | — | 15 | review (approved) |
| | reviewer | 39 | 1.31M | 91% | 19 min | 51 | 38 | — | 0 | APPROVE |
| Step 6 (`81c27d8`) | orchestrator | 15 | 0.49M | 82% | 31 min | 20 | 0 | — | 0 | done |
| | backend-specialist | 272 | 21.84M | 69% | 30 min | 281 | 224 | — | 0 | review (approved) |
| | reviewer | 61 | 2.11M | 95% | ~13 min | 70 | 63 | — | 0 | APPROVE |
| Step 3 (`7e62464`, CRLF fix in) | orchestrator | 42 | 2.99M | 86% | — | 64 | 0 | — | 0 | done (re-dispatched) |
| | software-engineer #1 | 300 | 27.92M | 71% (~2% over the last 20 steps) | 61 min | 309 | 222 | — | 0 | **killed at 300** |
| | software-engineer #2 (same engine session) | 192 | 14.02M | **1%** (whole run) | 1h53 (~1h20 of it waiting on ask 1) | 192 | 112 | — | 2 | review; cherry-picked as `c5bf9d5` + `8fd2759` |

Notes: Step 2's 15 asks were `%TEMP%` patch-script writes (the CRLF
bug, fixed in `d400c10`); from Step 3 on, `bash` is mostly test runs.
In Step 3 #1, 174 test runs were piped or redirected and 170 reported
success. (Corrected 2026-11-23 with the Step W fold: the first hand-made
row read 301 steps / 55.84M because it counted the trip boundary, which
carries the whole turn's totals, as one more step.) Rows from
2026-11-23 on carry a Compactions column (before it, compaction
boundaries inflated `steps`); the baseline rows above predate it
and show "—" there.
Step 3 had no reviewer: the orchestrator had already ended
its turn when #2 landed in review, so the operator review (gates +
diff) was the only gate. Both of #2's asks were commit-message files in
`%TEMP%` (`sweave-step3-commit1.txt`, then `...commit2.txt`); "always
allow" on the first did not cover the second (exact-path grant), a
live repro of B2. Both were answered by the operator: 2 human stops.

## Resume gate (dogfooding resumes when all hold)

Resliced 2026-11-23. What a run needs is that it cannot die of the
harness and that its measurements mean something; everything else is
cost or a backstop and lands alongside live runs.

1. **A1 (done, `4a64bd3`):** a failing earlier pipeline stage (incl.
   `timeout` 124) is named in the result. Test-pinned.
2. **A3 bypass (done, `2cf21ec`):** a ceiling trip files keep/stop in a
   real server instead of killing. Test-pinned (real lifespan).
3. **Step W:** a run is watched and measured from Sweave's own API,
   live, with the Measurement fields; the operator's watcher and the
   baseline row come from it, not from hand-parsed trace files.
   Test-pinned (see Step W).
4. **Step R:** the engine's history budget comes from the model's
   context limit, so a run the size of Step 3 (~300 steps, peak context
   ~121k tokens) never slides the window on glm-5.3-flash (~1M tokens).
   Test-pinned (see Step R).
5. **First resumed run** (the confirming measurement): no
   harness-caused death, cache-read share **≥ 70%** over the whole run,
   every timed-out test visible to the model as a failure. If it misses,
   dogfooding pauses again (ruling 2).

## Phases

### Phase A — the harness tells the truth and stops wasting

Order after the reslice: A1 (done) → A3 bypass (done) → **Step W** →
**Step R** → dogfooding resumes → A2b, A3b, A4 (built here, measured on
live runs). W goes first so R's effect on the cache share is read from
the new watcher.

- **Step W. Live run observation (user request 2026-11-23: "better
  observation, so you can have a better watcher"; B3's backend half,
  moved forward).** Question: what is a running delegation doing and
  costing right now? Starting point (verified at `c0ca631`): the
  session usage projector (`sweave/stats/session_usage.py`, served at
  `GET /api/sessions/{id}/usage`) folds only `tokens_used`, which a
  delegation writes **once, at the end** (the Step 3 #2 trace has one),
  so a running specialist shows nothing; the per-step data is already in
  the trace (`step.boundary` tokens + cache, `tool.*`, `permission.asked`,
  `status_changed`). Owners: the trace is the source (one writer, the
  runtime's `TraceLog`); the per-delegation fold is a new pure function
  beside the session projector in `sweave/stats/` (one owner of "what a
  run measured", consumed by the API, the watcher and later the Stats
  page); no new writer, no new store. Shape:
  - per delegation, live: status, steps, input tokens, cache-read share
    (whole run and the last 20 steps), peak context vs the model's
    limit, tool calls, `bash` calls and failures, permission asks
    (pending one named), last event and its age, the most repeated
    command and its count, how it ended;
  - served per delegation and per chat session (the session's tree);
  - `scripts/watch_run.py <session>`: polls that endpoint and prints
    one line per *change worth acting on* (status change, new ask, stall
    past N seconds, last-20 cache share under 50%, same command N times,
    ceiling question), and at the end prints the Measurement row for
    this document. The operator's Monitor runs this script.
  Gate: fold tests over a fixture trace (incl. the running case: no
  `tokens_used` yet, numbers still non-zero), one endpoint test, a
  watcher test on scripted snapshots (prints changes once, not every
  poll); then the first resumed run is watched with it.


- **Step R. Model-sized history budget (first half of A2; resumes
  dogfooding).** The engine's `HISTORY_MAX_CHARS` / `HISTORY_MAX_MESSAGES`
  become the fallback for an unknown model; for a known one the budget
  is a default fraction of the model's `limit.context` (registry),
  overridable. Owners (verified 2026-11-23 at `479f3bb`): the number is
  the registry's, read through `ConfigManager.get_model_meta`
  (`sweave/config/manager.py:230`, `limit.context`; `stats/session_usage.py`
  already reads it the same way); `SpecialistRuntime` resolves it per
  turn into message metadata (as it does `max_retries`,
  `specialist_runtime.py:1208`) through an injected lookup wired in
  `server.lifespan`, pinned by a real-lifespan test (the A3 lesson);
  `EngineHarness` forwards it on the `/run` body (additive field, no
  protocol bump; `validateRun` accepts it); `capHistory` in
  `sessions.js` is the one consumer (called from `loop.js`,
  `messages.js`, `responses.js`, `serve.js`). Unknown model or no
  registry = today's constants. Gate: engine test (a large-context budget keeps a
  Step-3-sized history whole; no limit given = today's constants);
  Python test (the run body carries the model's limit from the
  registry). The cache-share criterion is confirmed by the first
  resumed run, not by a hermetic test.
- **A1. Pipeline status in `bash` results.** Report each stage's exit
  status (e.g. `exit 0 (stages: 124, 0, 0)`) and state in the tool
  description that the tool keeps the output tail, so filtering test
  output is unnecessary. Owner: `runBash`. Gate: engine tests incl. a
  masked `timeout` pipeline.
- **A2b. Compaction (done 2026-11-23)** (second half of A2). When near the model-sized
  budget, compact once into a summary that keeps files read, decisions
  and open work, then keep that prefix stable. Owner: `sessions.js`.
  Gate: in a long scripted session past the budget, cache-read share
  stays **≥ 70%** on the steps after compaction, and files read before
  compaction are named in the compacted prefix.
- **A3b. Ceiling redesign, rest (done 2026-11-23, `1942a02` +
  `73e7984`).** Remove the default total ceiling; the per-project knob
  asks; resume the same session on any trip. Gate: tests for both.
- **A4. Repeated-command detector (done 2026-11-23, `5c6d114` +
  `d8b3b47`; first slice of the `PLUGGABLES_PLAN` loop detector,
  nudge-only — ruling 4; amended same day, user ruling B
  "outcome-inclusive").** The detection key counts CONSECUTIVE runs of
  the same normalized command core WHATEVER the tool reported —
  buckets "ok" (tool-reported success), "timed_out", "exit N" and
  "failed" (an unparseable error is still a loop; a rejection loop is
  a loop) — reaching 5 asks the human, naming the agent, the
  normalized core (200 chars), the count and the bucket ("reported
  success" / "timed out" / "exit N"); options "Keep waiting" /
  "Stop it" (no "always allow" — a loop verdict is per-occurrence,
  never a grant). Fires at the step boundary, ONCE per key per turn.
  **Why outcome-inclusive (the ruling's evidence):** the Step 3 #1
  doomed stretch was 77 consecutive same-core probes the TOOL
  reported as SUCCESS — each a `;`-chain ending `echo "exit=$?"`, so
  the chain exited 0 while the wrapped test run was the thing timing
  out; a failure-keyed detector cannot see exactly the run A4 exists
  for ("nobody was told it was stuck"). The core is the HEAD segment
  of the `;`-chain with the --test-name-pattern VALUE masked (the
  stretch's own variation), cd prefixes and redirections stripped;
  the timeout value stays (a different timeout is a different probe);
  reads never reset the streak, but a successful write or edit does
  (operator fix `02e0725`: the A4 run's own reviewer alternated
  write-probe / run-probe and the no-reset key fired on it; resetting
  keeps all four firings on the Step 3 #1 trace). Acceptance fixture CUT FROM THE REAL TRACE
  (user-ruled): `sweave-engine/test/fixtures/step3-repeat-cut.json` —
  the tool.started + tool.completed events of 6 consecutive doomed
  probes (raw indices 10691-10707 of `5f08a13b8ba0`, all
  tool-reported exit 0, provenance header committed with the cut); it
  fires once at count 5 with outcome "ok". Threshold: evidenced
  default 5 (above the doom guard's 3; matched the doomed stretch;
  healthy stretches run distinct probes), overridable per run with
  `repeat_command_threshold` (int ≥ 2, additive run field, no
  protocol bump). Gate: engine tests 15 (the cut replay; success
  FIRES with the honest question; distinct successes never fire;
  mixed outcomes never fire; genuinely different commands never
  fire; override 2 / absent 5; keep continues; stop = reject shape;
  once-per-turn; asked→answered in stream; write/edit resets);
  pytest 2008 (validator, harness forwarding, fold fields, watcher);
  ruff 0.

### Phase B — supervision the human can act on

- **B1. Review flow.** The record carries the attention kind (`answer`
  | `review`); the chat card names it and holds its action; a running
  review shows on the card it reviews; the reviewer's verdict settles
  the reviewer and lands on the reviewed record.
  Evidence from the B2 and A4 runs (2026-11-23), all to fold in here:
  (1) an ask from a grandchild (a reviewer under a specialist) has no
  card in the chat: the lanes look one level down, so the reviewer's
  permission ask (B2 run) and its keep/stop question (A4 run) were
  invisible and answerable only from the Children page or the API;
  (2) the Children page answers permission asks with a free-text box,
  not the three options; (3) "needs input" on a card means "a review
  is owed", the same badge a pending question would get; (4) a notice
  for the orchestrator shows as "Notice (pending)" in amber, which
  reads as waiting on the human.
- **B2. Permissions (done 2026-11-23, `96679e6`/`c298c97`/`006b135`;
  amended same day by the round-2 ruling, `efb536f`/`57bb402`).**
  Folder-scoped always-allow EVERYWHERE (the old project-subtree bound
  removed) with the guard (drive root / home folder / a protected
  store in all three directions — IS, CONTAINS, IS INSIDE — and, from
  the round-2 ruling, any folder with more direct subfolders than the
  breadth limit stays exact-path, reason on the card); per-delegation
  scratch folder (`%TEMP%/sweave/<delegation_id>/`) pre-granted
  read+write and named in the prompt; per-project `permissions`
  overlay knobs (`folder_scope`, `max_subfolders_for_folder_grant`).
  Acceptance check (Step 3 repro, closed): "always allow" on
  `%TEMP%\sweave-step3-commit1.txt` covers a later write of
  `%TEMP%\sweave-step3-commit2.txt` with no second ask — pinned
  end-to-end in `sweave-engine/test/permission-folder-scope.test.mjs`.
- **B3. Commit stamp and stats.** `built_from` (version + short commit +
  dirty) on `/api/version`, every delegation record and trace; the Stats
  page gains the Measurement fields above, comparable run over run.
  **Split 2026-11-30 (user):** the `built_from` half is **run4**'s brief
  (also the live check of the cost pass: reasoning replay, batching);
  the Stats half is a later run. Run4 brief, as sent:
  > Every run we measure should say exactly which Sweave build produced
  > it, and today I write that down by hand. Add a build stamp: the
  > backend version, the short git commit, and whether the working tree
  > had uncommitted changes. Show it on `GET /api/version` (and
  > `sweave version`), write it onto every new delegation record, and put
  > it in each delegation's trace. Records written before this must still
  > load. Leave the Stats page alone for now. Keep it small, with tests,
  > and have it reviewed.
  **Done** (run4, cherry-picked 2026-11-30; operator fix `a0480e3`:
  read once at server start). The Stats half is still open.

- **B5. Cost pass 2 + review policy (user, 2026-11-30, from run4).**
  Run4 spent 12.1M where about 4–5M should do: the specialist took
  ~2× the steps it needed, and the same task was reviewed twice.
  Evidence (run4 journals): 31 of the specialist's 67 edits renumbered
  the schema 18→19 across 13 test files; 91 of 111 steps made one call
  (`edit` carries one replacement); the orchestrator's own reviewer
  (parented to the chat turn, so no `verdict`) and the runtime backstop
  reviewer (parented to the task, filed the approve) both reviewed it;
  the first reviewer ran the full suite serially for 23 min.
  Owners: `SCHEMA_VERSION` (`sweave/runtime/delegation_store.py`; ONE
  test pins its number); `editPath` (`sweave-engine/src/tools.js`; a
  batch stays one file, so the permission check is unchanged);
  starting a review: the runtime (`ChatLoop._backstop_review_target`),
  with the orchestrator's request and the size/contract rule as inputs
  (user ruling 2026-11-30, after a literature pass: selective
  verification — SWE-Verifier — keeps quality at lower cost, the
  implementer must not judge its own need for review, and change-level
  risk is read from the change itself, as in JIT defect prediction).
  1. **Prep, built in the operator session before run5:** tests read
     `SCHEMA_VERSION` (one pin stays); `edit` takes `edits: [...]`
     (several replacements in one file, all-or-nothing); the reviewer
     runs the tests the change touches, then the full suite once with
     `-n auto`.
     *Done 2026-11-30:* `a076bc0` (tests compare against
     `SCHEMA_VERSION`; a guard test flags a literal of the current
     number), `cd03a85` (`edit` takes `edits: [...]`, 9 engine tests),
     and the reviewer brief + seed reviewer prompt (targeted tests
     first, full suite at most once, parallel; 2 tests pin the text).
  2. **Run5's brief — review policy:** `defer` gains a review request
     (the orchestrator decides before the work starts); the runtime
     starts the review when asked, or when a **backstop** fires on the
     finished change — over a size threshold or touching a contract
     owner (engine protocol, delegation schema, delegation tools/skill)
     — and posts a notice saying which; the orchestrator no longer
     starts reviewers itself; every decision (asked? measured? fired?)
     is recorded. Thresholds are a B2 policy: evidenced default + knob.
     A contract change: skill, drift guard and security row in the same
     commit.
     **Sliced 2026-11-30 (user: run4-sized):** run5 takes the first
     slice only — the review choice on `defer` (opt-out, default
     unchanged) and its record. The size/contract backstop with its
     notice and knob, and the orchestrator no longer starting reviewers
     itself, are later slices. Run5 brief, as sent (session
     `dogfood-run5-20261130-151347-b1beed`, branch
     `dogfood/run5-review-choice`, build `469d8e1`):
     > Right now every task a specialist finishes is reviewed
     > automatically, and for small work that costs more than it saves.
     > I want the orchestrator to decide this when it hands the work
     > off: give `defer` an optional review choice. If it's left out,
     > nothing changes and the work is reviewed as today. If the
     > orchestrator says no review, it gives a short reason, and Sweave
     > doesn't start a reviewer for that task when it finishes. Either
     > way, record the choice (and the reason, if any) on the delegation
     > record, so we can later see which tasks skipped review and why;
     > records written before this must still load. Update the shipped
     > Sweave skill so agents know about the option, and keep its drift
     > test passing. Keep it small, with tests, and have it reviewed.
  3. **Later:** review during a run (after B4: needs B4's channel into a
     running turn; a reviewer can already read the live worktree), and
     the study harness (review policy as a recorded setting, outcome
     labels, a fixed brief set, audit sampling of skipped reviews).

- **B4. Soft interrupt (user request 2026-11-23).** Two ways to stop a
  running specialist: *hard* (exists: `POST /abort` on the sidecar
  kills the turn, record `turn_stopped_by_user`) and *soft*: the
  specialist gets one chance to report before it stops.
  Starting point: there is no channel into a running turn; the loop only
  ends by finishing, by a trip (with the `step.boundary` handoff payload),
  or by abort. Owners: the stop request belongs to the engine loop
  (`runLoop`, checked at a step boundary); the report and the final
  status belong to the delegation record (`JobRunner`).
  Proposed shape (defaults, not yet ruled):
  - a per-session wrap-up flag on the sidecar; the loop checks it at the
    next step boundary, lets an in-flight tool call finish, then sends
    one final model call **with tools off** asking for a report: what was
    done, what is left, the state of the tree, how to resume;
  - that reply becomes the delegation's result, and the record says it
    was stopped with a report (a status distinct from `failed` and from
    a hard stop: A2, one word per meaning);
  - a grace deadline (default to be evidenced; overridable) falls back
    to a hard abort if the report never comes;
  - the same session stays resumable, so a later "continue" picks up
    from the report;
  - the ceiling keep/stop question (A3) gains a third answer, "wrap up",
    using the same path; opencode, which has no such hook, falls back
    to a hard stop and says so.
  Evidence (B2 run, 2026-11-23): a wrong human answer reached the
  orchestrator, which re-delegated on it at once; the only remedy was
  a hard cancel of the whole turn. The cancelled specialist left 9
  uncommitted files in the worktree (the operator saved them as a patch
  and reset them), and the review backstop it had triggered kept
  running. A soft interrupt would have stopped the child with a report
  and left the tree in a known state.
  Open (ask-user): whether this needs an engine protocol bump
  (user-locked) or fits as an additive route; whether the orchestrator
  may soft-stop its own children, or only the human.
  Gate: an engine test where a scripted provider is mid-run, the flag is
  set, the next call has no tools and its text lands as the result; a
  runner test for the status; a grace-deadline test that ends in a hard
  abort.

### Phase C — the rest of `CONCURRENT_TOOLS_PLAN.md`

Step 3 (done 2026-11-23 by the dogfood run, cherry-picked `c5bf9d5` + `8fd2759`), Step 4 (error
remedies), Step 5 (question tool v2), Step 7 (live gate).

### Phase D — the differentiators (DESIGN.md §1)

Specialist memory that measurably pays off; integration preview
surface; observability export (labels and provenance first); the
security sweep (`docs/SECURITY_PLAN.md`), required before the
web-search tool.

### Small fixes (anytime)

**Facilitation for parallel work (ruling 8; found in the cmds1 run,
2026-11-23).** The orchestrator ran two independent tasks in parallel;
both specialists had `worktree_policy: none` (the dogfood home's
`agents.yaml`), so they shared the project root. The Task 1
specialist's custom prompt hard-codes "You run in an isolated git
worktree", so "a parallel specialist owns those files" read as work
happening elsewhere, and it ran `git stash` / `git stash pop` about 34
times on the shared tree to compare against HEAD. The Task 2 specialist
got the seed's honest `{{workspace}}` sentence ("the live tree; be
careful"), saw the other's files, left them alone and escalated. Owner
of "where does this turn run": `build_workspace_line`
(`sweave/runtime/prompt_template.py`); a prompt that omits
`{{workspace}}` bypasses it today. To build (one dogfood step, after
the slash-command runs):
1. The runtime adds the workspace sentence to every specialist turn,
   whether or not the prompt uses `{{workspace}}`, so no prompt can
   contradict it.
2. For a shared tree, the sentence names the live delegations working
   in the same tree at dispatch (the job runner knows them) and says
   plainly that a stash or reset there touches their work.
3. `list_specialists` returns each specialist's workspace policy, so
   the orchestrator can say what parallel means ("both share the
   project root"). A contract change: the `sweave-harness` skill and
   the drift guard update in the same commit.
4. The orchestrator's prompt: with two or more independent tasks, ask
   parallel or sequential before dispatching, with the trade-off;
   honour a preference recalled from memory instead of asking.
Not built, by the ruling: queuing writers, denying `git stash` or
branch switches, a config default.

Found in the A4 run (2026-11-23): the soft-limit question says
"running 14400s with no new defer activity" for a reviewer that had
run 14 minutes in one long tool call. 14400 is the budget, not the
elapsed time, and a reviewer never defers (`_ask_soft_limit` in
`job_runner.py`). **The soft-limit half is fixed 2026-11-23**: the
question now says how long the turn has actually run (the trace's
first ts) and what it was last doing (the newest pulse event, e.g.
"tool.started bash `pytest -q …` (8 minutes ago)"), with honest
fallbacks; the
measured facts ride the record metadata and the
`turn_soft_limit_asked` event. **The watcher stall-line half is fixed
2026-11-23 too**: the stall line names the open call
(`… (last 10 steps, in: bash `pytest -q …`)`), `open_detail` rides
`fold_run`'s output beside `open_tool`, and compactions (the engine's
`step.boundary` with `reason: "compaction"`) are counted separately
from steps and surface as a `compact:` line per increase and a
Measurement column; their summary calls' tokens count into the run's
input and cache totals (they are billed) but not into the per-step
window. Both halves were built by the parallel1 dogfood run (below). A batched
`ask_human`
mojibakes em dashes (`â€”`), seen a second time this run.

Tests that need the gitignored `models.yaml` / `models.meta.json`;
package data for `sweave/skills/**`.
**`;`-chain status honesty (candidate, found 2026-11-23 by the A4
acceptance cut — BUILT 2026-11-30, `f8ce21f` on
`dogfood/run3-chainstatus`):** a `;`-chain (unlike a pipeline)
reports only its LAST command's status, so a hung inner test run
reads as tool-reported success (`timeout 35 node --test … ;
echo "exit=$?"` exits 0). A1's stage trailer covers pipelines under
bash (`runBash` PIPESTATUS), not `;`/`&&` chains — the A4 detector
now sees these loops, but the model still reads a masked failure as
a green result. Candidate fix: runBash names each `;`/`&&` chain
segment's exit the way it already names pipeline stages. Do NOT
build inside A4; name an owner first. Built (owner: `runBash`): a
DEBUG trap records `$?` per list member and the merged status
trailer names a failing earlier segment (`an earlier command
exited N`, `124` worded as a timeout) without changing the chain's
own ok/not-ok status; cmd.exe path untouched. Known residual,
pinned by test: a pipeline buried mid-chain stays invisible to
both notes. Tests: `sweave-engine/test/bash-chainstatus.test.mjs`.

## Spec debt (specified, not built or broken)

| Item | Specified | Status 2026-11-23 |
|---|---|---|
| Soft cap: ceilings ask, never kill | 2026-09-16 (`76de385`) | built; dead in production until 2026-11-23 (store never wired into the runtime), fixed in A3 |
| Reasoning-loop detector | 2026-09-15, `docs/PLUGGABLES_PLAN.md` | not built (A4 is the first slice) |
| History handling for long sessions | hygiene B5 | sliding cap only; no compaction, not model-aware (A2) |
| Integration branches for testing | DESIGN §1 principle 4, 2026-08-29 | not built as a preview surface (Phase D) |
| Credentials vault/encryption | `docs/R4_4_PLAN.md` step 5 | not built (`SECURITY_PLAN.md` E3) |

## Progress

- **A1 done (2026-11-23).** `runBash` appends a PIPESTATUS trailer under
  bash and names every failing earlier stage (`124` reads "timed out",
  `141`/SIGPIPE is ignored); the pipeline's own status is unchanged; the
  tool description says filtering output is unnecessary. POSIX now runs
  `/bin/bash` explicitly when present. Tests:
  `sweave-engine/test/bash-pipestatus.test.mjs`.
- **A3 bypass found and fixed (2026-11-23).** `server.lifespan` gave the
  escalation store to the chat loop only; `SpecialistRuntime.escalation_store`
  stayed `None`, so `JobRunner._soft_store()` returned `None` and every
  runner-side hold bypassed in production since M1.12 (ceiling keep/stop,
  pulsed re-run, soft limit, the opencode stall/permission bridge). Unit
  tests injected the store on doubles, so nothing caught it. Fix: one
  line wiring the same store; pinned by a real-lifespan test
  (`tests/test_soft_store_wiring.py`). Remaining A3 (no default
  ceiling, the per-project knob) is still to build. Note for the restart
  run: the pulsed re-run gate is now live too, so a wire death with a
  recent beacon asks keep/stop instead of failing.

- **Step W done (2026-11-23).** `sweave/stats/run_watch.py` (the fold,
  `ac6640f`), `GET /api/stats/watch` (`dc63d31`, security row F4),
  `scripts/watch_run.py` (`cb2fbb2`). Checked against the Step 3 traces:
  it reproduces the hand counts and caught the double-counted baseline
  row above. Not yet run live (the dogfood server predates it); the
  first resumed run is its live check.
- **Step R done (2026-11-23).** Engine: `historyBudgetFor` +
  `capHistory(entries, budget)` in all three mappers and the single-shot
  path; `context_limit` / `history_fraction` are additive run fields
  (no bump), mirrored in `validate_run_request` (`04ae1d8`). Python: the
  runtime sends the registry's `limit.context` per turn, wired in the
  lifespan and pinned by a real-lifespan test (`bc43668`). Defaults:
  fraction 0.5, 3 chars/token, no message cap when the window is known
  (evidence in `sessions.js`). Not done: a per-project config knob for
  `history_fraction` (the engine accepts it; nothing in config sets it
  yet).
- **B2 done (2026-11-23, `96679e6` + `c298c97` + `006b135`).** The
  Step 3 two-human-stop repro is closed: `resolveAsk` grants the
  containing folder EVERYWHERE (the `insideRoot(projectDir, ...)`
  bound removed), except `grantFolderGuard` folders — a drive root,
  the home folder itself, or any folder that IS or CONTAINS a secret
  store (`~/.sweave`, `~/.ssh`, `~/.aws`, `~/.gnupg`,
  `~/.config/gcloud`, `~/.kube`) — which stay exact-path with the
  reason riding `scope_guard` on the ask (the card renders it; the
  question text always names what an always-grant would cover).
  Per-delegation scratch folder `<temp>/sweave/<delegation_id>/`
  pre-granted read+write (map rules appended after the rendered
  roots, last-match-wins) and named in the turn prompt for both
  roles (trace: `scratch_folder`); a failed mkdir degrades to
  no-pre-grant, never a dead turn. Per-project knobs
  (`permissions.folder_scope` / `guard_secret_stores`) overlayable
  via `{project}/.sweave/config.yaml` (evidenced defaults, both True);
  the Python side decides both and sends only a non-default
  `folder_scope` on the run body — the engine's guard has no wire
  knob (protocol.py documents the split), so "folder scope without
  the guard" is not a wire shape. No protocol bump (additive field,
  `RUN_REQUEST_OPTIONAL`). Tests: engine
  `sweave-engine/test/permission-folder-scope.test.mjs` (9, incl. the
  commit1/commit2 acceptance end-to-end); Python
  `tests/test_permissions_b2.py` (14), `tests/test_project_config.py`
  (+5), `tests/test_soft_store_wiring.py` (+1 real-lifespan),
  `tests/test_engine_retry.py` (+2 wire); UI
  `TurnQuestions.test.tsx` (+3). Security register D2/D5 now ✅.
- **B2 amendment (user ruling round 2, 2026-11-23; `efb536f` +
  `57bb402`).** "For the guard, what I wanted configurable was the
  limit at which a folder is considered significant ... not the guard
  itself. A folder with a lot of subfolders (the user folder is the
  example) should not get a folder grant, and projects can configure
  the number of subfolders at which the guard applies."
  Interpretation (surfaced for review): "the limit at which a folder
  is considered significant" = a BREADTH rule on the folder an
  always-grant would cover — DIRECT subfolders only (the threat
  model is about direct children, and a bounded one-level count is
  O(limit) on any folder size); ancestor containment for stores stays
  UNBOUNDED by design (a bounded-depth rule would make "protected"
  depend on where the ask landed).
  - **The guard is an INVARIANT**: `guard_secret_stores` removed from
    `PermissionsConfig` (it shipped in B2 part 2 as a NO-OP — nothing
    consumed it; gone before any release). Always on, no on/off knob
    in config, no wire boolean; drive-root and home-folder rules are
    invariants too.
  - **The breadth rule (the actual knob)**: a folder with MORE
    direct subfolders than `max_subfolders_for_folder_grant` stays
    exact-path ("has N subfolders (over the M folder-grant limit)").
    0 = never folder-grant. The count is bounded (stops at limit+1
    entries) and never cached (fresh per ask). Measured evidence
    (Windows dev machine, 2026-11-23, direct children):
    `os.tmpdir()` **6,027**; `C:\Users\user` (the ruling's example)
    **96**; `AppData\Local` **180**; a fresh mkdtemp **0**; repo
    roots **~10-30**. **Default 64**: between the user folder (96,
    refused — per the ruling) and the project/scratch scale; the
    acceptance case survives because the Step 3 repro targets a fresh
    mkdtemp (0 subfolders) and every delegation's own scratch folder
    is pre-granted by the runtime regardless. What would change the
    default: a measured temp/project tree exceeding 64 on a user
    machine (the commit1/commit2 acceptance is the binding
    constraint — re-measure before raising).
  - **Inside-a-store hole closed**: the guard now refuses a folder
    that IS a store, CONTAINS one, or IS INSIDE one (the round-2
    closure — "always allow" on `~/.ssh/keys/id` must not grant
    `~/.ssh/keys`).
  - **Opencode path shares the rule (divergence closed, not
    noted)**: `permission_bridge.scope_folder_for` now applies the
    same guard via a Python port (`guard_folder_grant`), with the
    marker list + default limit pinned equal to the engine's by
    drift-guard tests (`tests/test_permissions_b2.py`). The
    inside-a-store hole existed there too (a project at the user's
    home makes `~/.sweave` a subtree member); it had no breadth limit.
  - Tests: engine `permission-folder-scope.test.mjs` now 14 (breadth
    over/at/under, the 0-edge, a bounded-counter proof on a real
    30-dir tree, `max_subfolders` through the run body, inside-store
    units); Python `tests/test_permissions_b2.py` 19 (incl. TWO drift
    guards), `tests/test_project_config.py` +2, bridge tests +6
    (three store directions, breadth, inside-store through
    `scope_folder_for`).
- **Resume gate:** items 1-4 hold. Dogfooding may resume; item 5 is the
  first resumed run, watched with `scripts/watch_run.py`, and needs a
  dogfood server rebuilt from master (the current one runs `7e62464`).

- **B2 run (2026-11-23), done; cherry-picked to master.** First resumed run: 5 commits
  on `dogfood/stepB2` (folder-scoped always-allow with the guard,
  per-delegation scratch folder, per-project knob, ask-card wording,
  docs); the specialist ran 322 steps over one ceiling keep at 99%
  cache reads (95% in the resumed window after a cold first step); no
  permission asks. The orchestrator then asked for a ruling on a no-op
  `guard_secret_stores` knob; the operator relayed a wrong reading,
  cancelled the turn when the user corrected it, and sent the clarified
  ruling 6 above plus the inside-a-store gap as the next message.
  Follow-ups found: em dashes in a batched `ask_human` arrive
  mojibaked (`â€”`, UTF-8 read as cp1252 somewhere on that path); a
  turn cancel leaves the cancelled child's edits uncommitted in the
  worktree.
  Round 2 (the corrected ruling): 3 commits; the specialist ran 196
  steps (61.1M input, 99% cache, 1h25, 119 bash, 3 permission asks,
  context peak 357k); the orchestrator 25 steps. The operator found
  three small faults (an engine count that read the whole folder, a
  wrong limit-0 reason, a docstring that contradicted the validator)
  and fixed them on master (`5175350`).
  **No reviewer verdict for round 2.** Its reviewer died at once on
  engine `turn_active`: the cancelled turn had spawned a backstop
  reviewer 196 ms AFTER the stop (the Stop-race gates return the
  stopped bubble, so the turn reached the normal-completion
  backstop). Nothing owned that reviewer, so nothing could cancel
  it; it sat on a permission ask holding the session's one reviewer
  conversation. Fixed on master (`34a42a0`: a stopped turn spawns
  nothing). Still open: a stray same-agent delegation from another
  turn still collides on the shared conversation (the per-chain busy
  check cannot see it; per-run conversations are the real fix, see
  `delegation_manager.py`).
  UI gaps found (fold into B1): a grandchild's permission ask has no
  answer card in the chat (the lanes look one level down), and the
  Children page answers permission asks with free text instead of
  the three options. Master's exact-path grants outside the project
  made every new %TEMP% file ask again (6 asks this run), the
  behaviour B2 now changes.

- **A4 done (2026-11-23, `5c6d114` engine + `d8b3b47` Python).**
  What shipped: the pure detection surface in `sweave-engine/src/loop.js`
  (`normalizeCommand`, `bashOutcome`, `repeatKey` — exported,
  test-pinned), a bounded per-turn tracker in `runLoop` counting
  CONSECUTIVE same-(normalized bash command core, outcome) pairs, and
  the nudge: at the step boundary, once per key per turn, through
  `callEnginePermission` — "Keep waiting" / "Stop it", the stop ending
  the turn via the doom-guard reject shape (`step.boundary` reason
  `repeated_command` + typed error). Trace events
  `loop_repeat_asked` {command, count, outcome, threshold} /
  `loop_repeat_answered` {answer} (orchestrator-side vocabulary,
  free-form). Python: `repeat_command_threshold` additive run field
  (int ≥ 2; `RUN_REQUEST_OPTIONAL`, `validate_run_request`, the
  `max_subfolders` precedent, no bump) folded through
  `sweave/harness/engine.py`; `fold_run` counts the two events into
  `repeat_command_asked` / `repeat_command_answered` (+ `last_repeat`);
  the watcher prints a new ask once. Default 5, evidenced (see A4).
  **Runner-hold verification (no change made):** a pending escalation
  suspends the turn fuse — `_bounded_turn`'s hold branch
  `sweave/runtime/job_runner.py:1225-1248` reads
  `_soft_record(delegation)` each slice and, on `status == "pending"`,
  counts a hold, slides the deadline by exactly the waited time and
  re-arms; `_await_soft_verdict`
  (`sweave/runtime/job_runner.py:1613-1630`) polls unbounded (holds
  are unbounded by ruling) and maps answered keep→keep /
  stop-skip-timeout→stop / vanished→gone. The engine's ask creates
  exactly such a pending record (`POST /api/engine/permission`,
  `wait: false`, kind=permission — `sweave/web/routers/engine.py:156`),
  so the hold branch covers it unchanged. **Acceptance result (first
  ship):** the then-synthetic fixture fired once at count 5 with
  outcome `exit 1` (that key was failure-keyed).
  **Amended same day (user ruling B, "outcome-inclusive").** The key
  now counts WHATEVER the tool reported — "ok" included — because the
  real doomed stretch was 77 same-core probes masked as success by
  their `; echo "exit=$?"` chains (a failure-keyed key cannot see the
  run A4 exists for). The acceptance fixture was replaced by a cut of
  the real trace (see the A4 bullet's fixture provenance); it fires
  once at count 5 with outcome `ok` and the question says "reported
  success". Gates after the amendment: `npm test` 137 pass / 0 fail;
  `pytest tests -n auto -q` (with the three standing deselects)
  2008 passed; `ruff check .` 0 errors.

- **A4 run (2026-11-23), done; cherry-picked with three operator
  fixes.** The second dogfood run on the rebuilt server, first live use
  of B2. The orchestrator found the masked-success hole in its own
  specialist's work before reporting and asked a ruling (user: B,
  outcome-inclusive); a second specialist amended it. The backstop
  reviewer verified the gates and found that the harness did not
  forward the detector's events, then died at the 300-step ceiling
  with no keep/stop question and no verdict: its own pending notice to
  the orchestrator held the one escalation slot, and the ceiling flow
  read it as a live ask. Operator fixes on master: `02e0725` (a write
  or edit resets the streak), `64597de` (the harness forwards
  `loop_repeat_*`), `ce40462` (a pending notice never blocks a human
  ask; it rides the new record as `superseded_notice` and synthesis
  still shows it). Replay of the final detector over 12 traces: fires
  on Step 3 #1 at bash calls 76, 129, 142, 221; silent on the other 11.

  | Delegation | Steps | Input | Cache | Time | Tools | `bash` | Asks | Ended |
  |---|---|---|---|---|---|---|---|---|
  | orchestrator | 79 | 7.45M | 93% | 1h31 | 99 | 0 | 0 | done |
  | backend-specialist #1 | 230 | 34.59M | 98% | 32 min | 234 | 99 | 0 | review |
  | backend-specialist #2 (ruling B) | 171 | 47.53M | 98% | 36 min | 170 | 98 | 0 | review |
  | reviewer | 300 | 25.14M | 99% | 1h06 | 306 | 261 | 0 | died at the ceiling, no verdict |

  Zero permission asks (the B2 scratch folder held: the reviewer
  wrote and ran its probes in `%TEMP%\sweave\<id>\`). Human stops: 2
  (the ruling, and the soft-limit question). The orchestrator's own
  catch of the masked-success hole is the first time a dogfood run's
  orchestrator reviewed its specialist against the evidence.

- **A3b done (2026-11-23, `1942a02` + `73e7984`).** No default step
  ceiling: `loop.js` drops the 150/300 values, and a run has a ceiling
  only when the body carries `max_steps` (int >= 1, an additive run
  field, validated in `serve.js` and `protocol.py`). The knob is
  `limits.max_steps` (`LimitsConfig`, global config or project overlay;
  `null` = no ceiling), resolved per turn through the lifespan-injected
  `SpecialistRuntime.limits_config` reader and sent only when set. A
  set ceiling trips exactly as before, and `_ceiling_hold` asks
  keep/stop. "Any trip resumes": the pulsed keep/stop gate (health
  trips, pulsed wire deaths) used to fail with nobody asked when a
  pending notice or an *answered* earlier question (a soft-limit keep)
  sat on the delegation. Now only a live human ask holds the slot, and
  a notice rides the new record.
  Tests: `tests/test_step_limit_a3b.py` (13),
  `tests/test_trip_resume_a3b.py` (2), and two engine tests in
  `tests/test_engine_tools.py` (a 160-step orchestrator and a 310-step
  specialist complete; `max_steps: 20` trips at 20 with a handoff).
  Gates: pytest 2032, engine 138, ruff clean, `run.py` 14/14.
  Every trip asks again (user ruling 2026-11-23, follow-up commit):
  each pulsed death files a new keep/stop, as the ceiling always did;
  only a question still pending blocks a new one. This reverses the
  supervisor step 2 rule "never a second question" (pinned now by
  `test_every_pulsed_death_asks_again`).

- **A2b done (2026-11-23).** Near the history budget (0.8 of it) the
  engine compacts instead of sliding. Owner: `sessions.js`. The journal
  is never rewritten: a compaction is a record on the engine session
  (`session.compactions`: `throughId`, pinned live prompt, summary,
  files read/changed), and `effectiveHistory` is the one projection
  that swaps the covered range for one byte-stable summary entry. A
  compaction whose `throughId` was reverted away is ignored and the next
  older one applies, so undo keeps working on the journal. The summary
  is one model call over the same history and tool defs as the step it
  precedes (the provider can serve the prefix from cache), with one
  instruction appended; the engine adds the files read and changed
  (deterministic, carried forward across compactions), so the gate's
  "files read are named" does not depend on the model. A failed or
  empty summary call falls back to the assistant's own last notes and
  says so; it never fails the turn. The newest 0.25 of the budget stays
  verbatim; the first kept entry is never a tool result. Single-shot
  turns read the same compacted history. Telemetry: `step.boundary`
  reason `compaction` with the call's tokens and
  `{coveredMessages, filesRead, filesChanged, fallback}`. Defaults
  (0.8 / 0.25 / 20k-char summary cap) are evidenced in `sessions.js`.
  Gate (hermetic, `tests/test_engine_tools.py`): a 60-step scripted
  session on a 30k-char budget compacted twice, the cap never slid, the
  summary named `big0.txt` read before it, and each step after a
  compaction repeated 88-97% of the previous request (the stand-in for
  the cache-read share; the real share is measured on the next dogfood
  run). Tests: `sweave-engine/test/compaction.test.mjs` (13), two
  integration tests. Amended the same day (user ruling, after comparing
  with Claude Code's compaction): the summary instruction asks for eight
  fixed sections (request and intent, decisions, files and code, errors
  and fixes, done, open work, current state, next step), and every user
  message in the covered range stays verbatim beside the summary (newest
  first, up to 0.25 of the budget; the live prompt always), since the
  human's corrections are what a summary most often loses. Considered
  and not built: re-attaching the content of recently read files (costs
  budget, needs a cap; the files list names them). Not done: a
  per-project knob for the thresholds. (`scripts/watch_run.py` counts
  compactions since the parallel1 run.)

- **parallel1 run (2026-11-23, server `cb5c7d1`), done; cherry-picked
  with operator fixes.** First run after Phase A, and a training case:
  the brief named two unrelated fixes (the soft-limit question's text,
  and the watcher's stall line + compaction count) to see whether the
  orchestrator runs independent work in parallel. **It did not**: it
  read the context, wrote both briefs, then ran the specialists one
  after the other (the second `defer` only after the first returned),
  verified read-only and ended. Nothing in its prompt or tools tells it
  that independent work may run at once; that is the finding to act on
  (a planning step that marks independent steps, or prompt guidance),
  not a defect of this run. The backstop reviewer approved as-is with
  two nits (N1 "1 minutes"; N2 a tz-aware trace stamp made
  `_turn_elapsed` raise `TypeError`, so the question was never filed;
  unreachable today, TraceLog stamps naive). Cherry-picked as `9a36de8`
  and `25ff1f5`. Operator fixes on master, test-first: the summary
  calls' tokens count into the run totals (the fold dropped them, so a
  compacting run would read cheaper than it was); the soft-limit
  question names the open bash command, as the brief asked (it said
  only "tool.started bash"); N1 and N2 (`_last_pulse` had the same
  `TypeError` hole); the baseline table rows padded for the new
  column. No compactions happened (the runs were too small), so the
  real cache-read share after a compaction is still unmeasured.

  | Delegation | Steps | Input | Cache | Time | Tools | `bash` | Compactions | Asks | Ended |
  |---|---|---|---|---|---|---|---|---|---|
  | orchestrator | 38 | 1.69M | 89% | 23 min | 57 | 0 | 0 | 0 | done |
  | backend-specialist #1 | 54 | 2.28M | 97% | 10 min | 74 | 17 | 0 | 0 | review |
  | backend-specialist #2 | 58 | 4.97M | 99% | 5 min | 62 | 19 | 0 | 0 | review |
  | reviewer | 72 | 2.53M | 96% | 33 min | 92 | 65 | 0 | 0 | review (approve as-is) |

  Human stops: 0. Gates in the run's worktree: pytest 2046 passed plus
  the 3 known `models.yaml` failures (also failing at `cb5c7d1`), ruff
  clean.

- **run3 (2026-11-30, laptop, server `2fb23c0`), done; cherry-picked
  as `f7fe1e9` + `0868813`, operator fix: the unused `withPipeStatus`
  removed.** A deliberately small brief (the `;`-chain
  status honesty item above), run to measure the batching line
  (`ef48551`) and the review rework (R1–R3, built 2026-11-29). The
  specialist built it as `f8ce21f` (a DEBUG trap records `$?` per list
  member, merged into A1's trailer; 9 new tests) plus `4c4c37f` (plan
  note). Operator gate: engine suite 175/175 on the branch. Nit: the old
  `withPipeStatus` is now unused (dead code).

  | Delegation | Steps | Input | Cache | Time | Tools | `bash` | Compactions | Asks | Ended |
  |---|---|---|---|---|---|---|---|---|---|
  | orchestrator | 144 | 9.21M | 97% | 35 min | 153 | 0 | 0 | 0 | done |
  | software-engineer | 73 | 2.60M | 98% | 22 min | 92 | 36 | 0 | 0 | review |
  | reviewer | 25 | 0.41M | 94% | 6 min | 36 | 20 | 0 | 1 | APPROVE (by escalation) |

  Findings:
  1. **The verdict tool is unreachable (bug, from `aab3ce3`).**
     `verdict` is offered to the reviewer, but the loop's offered-set
     gate checks Sweave tools against a hand-kept `SWEAVE_TOOL_NAMES`
     in `loop.js` that lacks it, so the call falls through to the exec
     set and is rejected as `unknown tool "verdict"` while the same
     message lists it as offered. The reviewer escalated its APPROVE
     instead: 1 human stop. Owner question (A3): the list of Sweave
     tool names should come from `sweave.js`'s definitions, not a second
     copy in the loop. **Fixed 2026-11-30:** `sweave.js` exports
     `SWEAVE_TOOL_NAMES` derived from its definitions and the loop
     imports it. A loop-level test in `verdict-tool.test.mjs` pins it
     (a reviewer's `verdict` call reaches the Sweave tool); the earlier
     tests covered offering and calling but never the gate between them.
  2. **The orchestrator's reads loop, and that was 75% of the run's
     input.** 132 of its 153 calls were `read`, 57 steps before the
     `defer` and 86 more after it (verifying). It re-read the head of
     the same file with growing or shrinking `limit` (70, 70, 70; 55,
     50, 45, 40; 180, 220, 260, 320, 420), ignoring the result's
     "Use offset=N to continue", one call per step with no text. The
     doom guard only catches byte-identical arguments, so a changing
     `limit` slips past it. This is a far bigger lever than code mode
     (measured at ~5%, see the code-mode design §8).
     **Cause (investigated 2026-11-30; a guard on `limit` was ruled
     out by the user as treating the symptom):**
     - Not the verdict bug: the loop began at step 4, and the
       orchestrator ended (01:56:06) before the reviewer started
       (01:56:51).
     - Not the batching line: replaying step 2 with and without it,
       10/10 replays read at `offset` ~395.
     - Not the read tool or history: every result reached the model
       whole.
     - Onset: a sampled read without `offset` (about 1 in 14 in
       replays). The model then stopped thinking: 8 of its 143 steps
       reasoned, against 25–72% for earlier glm orchestrators, and it
       repeated 25-token single-call steps. At step 16 it wrote "this
       looks like the environment is feeding truncated context".
     - Why it couldn't recover: the engine dropped every step's
       reasoning from the chat history it sends (`mapChatMessage`),
       although the journal kept it. opencode replays it as
       `reasoning_content` (its `protocols/openai-chat.ts`), and a probe
       showed opencode-go passes replayed reasoning to glm (prompt
       tokens 45 without it, 1,005 with it).
     - **Fixed 2026-11-30:** each step records the field its reasoning
       arrived in, and the next request replays it there, only to the
       same provider (`reasoning-replay.test.mjs`).
     - Unmeasured until the next run: whether the orchestrator keeps
       reasoning on long turns. The routing-session effect seen in
       replays (no reasoning in 4 of 8 with the live session id, 0 of
       14 with fresh ids) is not acted on.
  3. **Review rework holds on a small task:** 25 steps / 0.41M against
     run 2's 930 / 177.2M (a much larger change; not a like-for-like
     comparison).
  4. **Batching uptake is partial:** the share of steps with more than
     one call is 7% for the orchestrator, 15% for the specialist and 50%
     for the reviewer, against 8% across the earlier dogfood journals.

  Human stops: 1 (the reviewer's escalation, from finding 1).

- **run4 (2026-11-30, laptop, server `a5b1b19`), done; NOT yet
  cherry-picked** (branch `dogfood/run4-builtfrom`: `212b98c` stamp,
  `c882709` backend 0.7.0, `d65d60f` docs, `c9c3ebc` review fixes).
  Brief: B3's `built_from` half (above). Also the first live check of
  the cost pass (`ef48551` batching line, `4ea9741` reasoning replay).

  | Delegation | Steps | Input | Cache | Time | Tools | `bash` | Compactions | Asks | Ended |
  |---|---|---|---|---|---|---|---|---|---|
  | orchestrator | 15 | 0.56M | 80% | 1h10 | 33 | 0 | 0 | 0 | done |
  | backend-specialist | 111 | 9.16M | 94% | 1h05 | 156 | 62 | 0 | 0 | review |
  | reviewer-specialist | 23 | 0.86M | 78% | 23 min | 39 | 29 | 0 | 0 | review |
  | backend-specialist (fix round) | 9 | 1.14M | 88% | 1 min | 12 | 6 | 0 | 0 | review |
  | reviewer (backstop) | 5 | 0.36M | 79% | 0 min | 6 | 5 | 0 | 0 | review |

  Total input 12.1M (run3 12.2M) for a larger change (26 files, +535).
  Engine journals, run3 → run4:

  | Role | Multi-call steps | Steps that reasoned |
  |---|---|---|
  | orchestrator | 7% → **73%** | 6% → **93%** |
  | specialist | 15% → 18% | 51% → 65% |
  | reviewer | 48% → 68% | 64% → 100% |

  Findings:
  1. **The cost pass works for the orchestrator.** No read loop: it
     deferred after ~10 steps (run3: 57 single-call steps first) and
     its input fell from 9.21M to 0.56M. Reasoning replay is the likely
     cause (reasoning share 6% → 93%); not isolated from the batching
     line.
  2. **The specialist is now the cost.** 111 steps at ~82K input per
     step (peak context 96K), 76% of the run's input; batching barely
     moved (18% multi-call). The next lever is the specialist's step
     count, not the orchestrator.
  3. **The task was reviewed twice** (corrected 2026-11-30: a first
     read said no verdict landed — it did). The orchestrator's own
     reviewer was parented to the chat turn, so `verdict` was not
     offered and its approval stayed text; the runtime backstop saw no
     reviewer on the task and started a second one, which filed the
     approve. The orchestrator then sent the fixes as a new task, not a
     fix round, and that task was never judged. See B5.
  4. **A soft-limit question outlived its delegation.** The reviewer
     tripped the soft limit at 12 min (running the full suite without
     `-n auto`); the question named the last *completed* call (a grep
     9 min earlier) while the watcher showed the open `pytest` call,
     and it stayed `pending` after the reviewer ended.
  5. **Operator gates:** pytest 2344 passed, 4 failed — the 4 are
     `tests/test_variant_offered.py`, which fail on master too in a
     fresh checkout (they read the gitignored `models.yaml`; model
     variants Task 6, not run4; **fixed 2026-11-30**: the tests pin
     their own registry); ruff clean.
  6. **Design question on the stamp (operator review):** it reads the
     checkout's git state at every mint, not the build the process
     loaded, so a server whose checkout moves or is edited while it
     runs stamps code it is not running; and each mint / first trace
     append runs two `git` subprocesses synchronously.

  Human stops: 1 (the soft-limit question; unanswered, moot once the
  reviewer ended).

- **run5 (2026-11-30, laptop, server `469d8e1`), done; cherry-picked
  2026-11-30** as `ad305ee`..`837e3ef` (branch
  `dogfood/run5-review-choice`, 7 commits `ee145c7`..`ae277ce`; tags
  `backend-v0.8.0`/`engine-v0.8.0` on `7c028fd`, `-v0.8.1` on
  `837e3ef`; master gates: pytest 2369, ruff clean, smoke 16/16,
  engine 222/222): schema 20 `review_choice` + reason, `defer`
  review choice on both mirrors, the backstop guard, skill, security
  row, backend/engine 0.8.1). Brief: B5 item 2, first slice (above).
  Operator gates on the branch: pytest 2368 passed, ruff clean,
  `run.py --check` 15/15 (no `dist/` in the worktree), engine 222/222.

  | Delegation | Steps | Input | Cache | Time | Tools | `bash` | Compactions | Asks | Ended |
  |---|---|---|---|---|---|---|---|---|---|
  | orchestrator | 29 | 1.83M | 76% | 1h03 | 42 | 0 | 0 | 1 | done |
  | backend-specialist | 109 | 12.96M | 98% | 1h01 | 142 | 86 | 0 | 0 | review |
  | reviewer-specialist | 23 | 0.73M | 76% | 11 min | 34 | 14 | 0 | 1 | review |
  | backend-specialist (nits) | 13 | 2.34M | 84% | 13 min | 16 | 11 | 0 | 0 | review |
  | reviewer (backstop) | 7 | 0.47M | 85% | 8 min | 12 | 10 | 0 | 0 | review |

  Total input 18.3M (run4 12.1M) for a change of similar size (17
  files, +1085, of which ~700 tests).

  Findings:
  1. **The B5 prep worked where it aimed.** The schema bump 19→20
     touched one test pin (run4: 31 renumber edits). Every `edit` used
     `edits: [...]` (19 edit calls vs run4's 67). The first reviewer
     ran covering tests, then the full suite once with `-n auto`:
     11 min vs run4's 23, no soft-limit trip.
  2. **The specialist's step count did not fall; reading took the
     edits' place.** 109 steps (run4 111); of its calls, 65 were
     `grep`/`sed`/`cat` through `bash` and 31 `read`/`grep` — ~60%
     reading. Context peaked at 170K (run4 96K), so each step cost
     more: specialist input 12.96M (run4 9.16M). Next lever: how the
     specialist reads (whole-region reads, a search tool it prefers to
     `bash`), not how it edits.
  3. **The orchestrator read the code before deferring** (19 `read`,
     13 `grep`): input 1.83M (run4 0.56M). It used the reading to ask
     a good scope question (`review: false` → `done` or `review`?;
     ruled: keep `review`, no reviewer).
  4. **Reviewed twice again, as predicted** (run4 finding 3): the
     orchestrator's reviewer was parented to the chat turn (no
     `verdict` offered; it approved in prose), and the backstop
     started a second reviewer on the task at turn end, which filed
     the approve. The server ran the pre-run5 build, so the new choice
     was not live. Fix: B5's later slice (the orchestrator stops
     starting reviewers).
  5. **Non-blocking nits got their own specialist task** (13 steps,
     2.34M), not linked as a fix round (`fix_of` empty); the backstop
     rejected reviewing it. Policy question for B5: are nits worth a
     task?
  6. **`/tmp` is two folders.** In the engine's Git Bash `$TEMP` is
     `/tmp` (the user's temp folder); the `read` tool resolved
     `/tmp/...` to `C:\tmp\...`, outside the project, and asked for
     permission (allowed once by the user; the file was not there).
  7. **Operator-found regression on master** (not run5's code):
     `GET /api/models` read `models.meta.json` once per model per
     harness — ~7s with 635 models, failing `run.py --check`'s 5s
     timeout on a checkout with the user's `models.yaml`. Fixed in
     `f89bb02` (one read per request; test pins it).
  8. The run's code dated the ruling "2026-12-01"; it was 2026-11-30
     (corrected at the cherry-pick).

  Human stops: 2 (the scope question; the reviewer's permission ask).

## Non-goals

No engine protocol bump unless a step proves it necessary. No new
harness. Phase A does not change the delegation contract (the skill
stays as is).

## Risks

- Compaction quality: a summary that drops a needed fact costs a
  re-read; the files-read list in the prefix is the mitigation.
- Removing the ceiling without the A4 detector would let a blind loop
  run longer; A3b and A4 land together. **Both have landed
  (2026-11-23); the text below is the pre-A3b state, kept for the
  record** — the pairing still binds in one direction: until A3b
  removes the default ceiling, the 300-step ceiling stays and, with
  the bypass fixed, asks. The detector's ask is a third, more
  specific nudge on the same keep/stop surface; it never kills, so a
  blind loop that survives it (repeated "Keep waiting") still ends at
  the ceiling's ask.
