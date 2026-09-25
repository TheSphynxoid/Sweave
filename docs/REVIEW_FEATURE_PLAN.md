# Review as a feature — plan of record

Status: execution STALLED 2026-09-18/19 — see "Execution status
(handoff, 2026-09-19)" at the bottom before dispatching anything.
Backend endpoints + resolver exist only as UNCOMMITTED worktree
content; the endpoint test file was never written (four fix
attempts died on infra); frontend has zero landed work; nothing
from this plan has landed beyond the 09-17/18 session's commits.
Rulings round 2 locked 2026-09-18 (Q1–Q8); execution order: step 0
(backstop live-verify) → step 1 (list summary + badge + Review
tab) → step 3 (bundle endpoint + eyes-on diff) → step 2 (human
request flow). Orchestrator owns order from here (Q8 ruling).
Review today is not a feature (a status + a promote button);
this plan makes it one. Scope locked with user: Verdict UI +
Request flow + pre-promote Diff review. Fix-round tracking stays
with chat/specialist (out of scope here).

Thread: verdicts (`decision/comments/confidence/reviewer/
gotcha_hits/fix_assignee`) are write-only today — submitted via
`POST …/verdict`, served by the detail fold, rendered nowhere
(zero frontend references to `verdict`/`review_request`/
`review_bundle`). `review_request` is system-built at settle
(`build_review_request` + reviewer hint); no human-driven request
flow exists. The diff bundle is captured but never shown before
Mark done.

## Rulings (user-locked 2026-09-17 — read first)

- **Scope = three slices, nothing else.** Verdict display,
  request flow, diff-before-done. Fix-round chains, lanes, and
  synthesis behavior are other features' business.
- **Verdict stays advisory.** Recording never changes status,
  never clears attention, never promotes (M2.2 contract holds).
  Display only; no new write paths except the request flow.
- **Promote stays human-only.** The diff gate informs, never
  auto-approves; no auto-promote on approve verdict.

## Rulings round 2 (user-locked 2026-09-18 — Q1–Q4)

- **Q1 — Verdict badge data path: lightweight summary on the
  list row.** The `GET /api/delegations` row gains additive
  summary keys (`verdict_decision` / `verdict_reviewer` /
  `verdict_findings` count or equivalent) so every `review` row
  renders its verdict state at a glance with no extra fetch.
  Full verdict stays on the detail fold. Rationale: per-row
  detail fetches are N round-trips; badge-on-expand breaks the
  goal state. Detail-fold weight risk stays closed: rows carry
  the summary only, never the bundle body.
  `verdict_findings` formula (locked so both tracks agree):
  `len(gotcha_hits)` when non-empty, else 1 when comments are
  non-empty, else 0. Endpoint shapes locked for parallel
  tracks: `GET /api/delegations/{id}/review-bundle` →
  `{diff, files, stats, scope}`;
  `PATCH /api/delegations/{id}/verdict` with body
  `{fix_assignee}` only (judgment immutable);
  `POST /api/delegations/{id}/request-review` with body
  `{reviewer?}` → the child record (409 on chain rejection
  with reason).
- **Q2 — Diff read path: new capped endpoint over the existing
  file.** The bundle body already lives off-record at
  `{project}/.sweave/reviews/{id}.diff` (pointer-only on the
  record so `delegations.json` stays small — the "offload to
  another file" question is already answered yes by the current
  design; no new storage, no inline-in-DB alternative). This
  plan adds `GET …/review-bundle` (or equivalent) returning
  capped `{diff, files, stats, scope}` read from that file
  through the existing caps/redaction. Folding the body into
  `GET …/detail` is rejected (detail-fold weight); static file
  serve is rejected (needs auth + caps + redaction anyway).
- **Q3 — `fix_assignee` meaning + edit path.** Yes:
  `fix_assignee` is the reviewer's call for WHO does the fix
  round (named on the `request_changes` verdict; a human may
  substitute at verdict time or at the fix-round endpoint; None
  = the original agent). Edit path locked: assignee-only PATCH
  (judgment immutable) — verdict re-POST overwrites the whole
  judgment and is rejected for edits.
- **Q4 — Request-review semantics (plain words).** "Request
  review" = spawn a reviewer child UNDER the review row (same
  shape as the automatic backstop: chain-validated
  `job_runner.submit` parented to the review target, kind task,
  no fix lineage). It is NOT the fix-round endpoint (that one
  requires a `request_changes` verdict and writes `fix_of`
  lineage — wrong tool for asking a question). Self-request as
  a note is out (notes don't exist). Fix-round chains stay out
  of scope.

## 0. Starting point (re-verified 2026-09-17 against code)

- Backend (done, untouched by this plan): `review` status on
  implementation success; `POST …/promote` (409 unless review);
  `POST …/verdict` (`decision: approve|request_changes`,
  comments, confidence, reviewer, gotcha_hits,
  output_claims_checked, fix_assignee; advisory only);
  `POST …/fix-round` (supervised path); `review_fix_mode`
  direct/supervised + `review_fix_max_rounds`; `review_request`
  auto-built with reviewer hint; `review_bundle` diff pointer;
  all folded into `GET …/detail` (`detail_view.py`).
- Frontend (the gap): Children `LiveTree` review rows carry
  Mark done + Answer gating + escalation preview only. No
  verdict badge/section, no findings list, no request affordance,
  no diff surface. `DetailView` has Transcript/Tools/Tokens tabs;
  no review tab.

## 1. Goal state

- Every `review` row shows its verdict state at a glance
  (unreviewed / approve by X / request_changes by X with
  finding count), and the detail view carries a Review tab:
  decision + reviewer + confidence + comments + gotcha hits +
  linked fix rounds.
- A human can request review work: ask a reviewer (specialist
  or self-note) for a verdict on a `review` row, and assign the
  fix worker (`fix_assignee`) — through the existing verdict /
  fix-round endpoints, surfaced, not reinvented.
- Mark done happens with the diff in view: the review row /
  detail shows the bundle diff inline (collapsed, capped),
  so promotion is eyes-on, never blind.

## 2. Steps

### Step 0 — Backstop live-verify (ops, first)

1. Restart the server (picks up `12656bb`), run a review-owed
   turn, and check the reviewer's `parent_task_id` == the review
   TARGET's id (not the chat turn). Evidence session
   `Sweave-20260918-002816-34a49c` ran pre-restart: reviewer
   `4e6868a49400` chat-parented, no verdict — the old pattern.
2. Done-gate: one probe turn with correct parentage; then steps
   1/3 build on real data.

### Step 1 — Verdict display (thin backend: list-row summary; UI)

> Amendment 2026-09-18 (Q1 ruling): the badge needs per-row
> verdict state with no extra fetch, so this step gains a thin
> backend half — additive summary keys on the list row
> (`verdict_decision` / `verdict_reviewer` / `verdict_findings`
> count or equivalent; full verdict stays on the detail fold).
> Rows carry the summary only, never the bundle body.

1. Backend: summary keys on `GET /api/delegations` rows
   (additive, nulls when unjudged; schema gate untouched —
   summary is a projection, not a record field).
2. `LiveTree` review rows: verdict badge (Approve green /
   Request-changes amber / Unreviewed grey) + reviewer name +
   finding count from the row summary (no per-row detail
   fetch; detail fetch only on open, as before).
3. `DetailView` Review tab: full verdict (decision, reviewer,
   confidence, comments rendered markdown, gotcha hits as
   chips, fix_assignee + fix-round count linking the child).
   Absent verdict degrades to today's row (no empty tab).
4. Done-gate: vitest (badge per decision, absent-verdict
   degrade, findings count), `npm run build` green.

### Step 2 — Request flow (thin backend, UI)

> Amendment 2026-09-17 (system side landed first): the turn-end
> backstop (`ChatLoop._backstop_uncovered_reviews`) now dispatches
> reviewer coverage itself — uncovered `review_request`s get a
> reviewer delegation parented to the review target, validated
> through the chain rules, no model follow-up needed. What remains
> in this step is the HUMAN side below (affordance + assignee);
> the dispatch half is done and pinned by
> `tests/test_review_backstop.py`.
>
> Amendment 2026-09-18 (fix lineage landed): fix children cut
> their tree FROM the reviewed branch (`_fix_base_branch` — the
> fixer's tree contains the code under review; unverifiable base
> falls back to HEAD with a trace event), and the fix brief
> carries the branch/worktree pointer. Pinned by
> `tests/test_fix_lineage.py` (incl. a real-git proof). The fix
> endpoint / verdict contract is unchanged.

1. Contract check first: `review_request` auto-build covers
   the system side; the human side needs "ask X for a verdict"
   = verdict endpoint is reviewer-agnostic (anyone POSTs), so
   the flow is UI + one spawn path: requesting from a
   *specialist* reviewer spawns a reviewer child UNDER the
   review row — the backstop submit pattern
   (`ChatLoop._backstop_uncovered_reviews`: chain-validated
   `job_runner.submit` parented to the review target, kind
   task, no fix lineage), NOT the fix-round endpoint (that
   one requires a `request_changes` verdict + writes `fix_of`
   lineage — wrong tool for asking a question). Requesting
   from *self* is a note (no endpoint — out, notes don't
   exist). Lock this semantic before building.
2. UI: review row "Request review" affordance (reviewer pick:
   reviewer-specialist / custom agent list) → spawns + links;
   `fix_assignee` editable on the verdict via assignee-only
   PATCH — judgment immutable (Q3 ruling; verdict re-POST is
   rejected for edits).
3. Done-gate: pytest (spawn links parent, assignee persists),
   `run.py --check`, vitest (affordance states).

### Step 3 — Diff-before-done (thin backend: bundle read endpoint; UI)

> Amendment 2026-09-18 (Q2 ruling): the pointer is served but
> the `.diff` body has no read path — nothing serves
> `{project}/.sweave/reviews/{id}.diff`. This step gains a
> thin backend half: `GET …/review-bundle` (or equivalent)
> returning capped `{diff, files, stats, scope}` from the
> existing file through the existing caps/redaction. The
> storage question is settled: off-record file stays (pointer
> on the record keeps `delegations.json` small); no
> inline-in-DB alternative.

1. Backend: bundle read endpoint (capped, redacted, degraded
   pointer → honest why-empty, never 500).
2. Review row expander + detail Review tab embed the bundle
   diff (reuse `EditTool` diff card / `ToolDetailMeta`
   patterns from TOOL_CARDS step 2; caps hold).
3. Mark done stays one click — the gate is presence of the
   diff, not a checkbox (locked: inform, never block).
4. Done-gate: vitest (diff renders capped, absent-bundle
   degrade), Playwright only if the repo gate demands.

## 3. Explicit non-goals

- No fix-round chain UI (chat/specialist feature).
- No auto-promote, no verdict-gated promotion, no status
  changes from display (advisory contract holds).
- No new reviewer agent semantics (reviewer-specialist
  charter untouched).
- No lanes/synthesis/turn changes.

## 4. Risks

- Step 2 semantic drift (request = spawn vs note) → locked
  up front, test first.
- Detail-fold weight (verdict + bundle on every row fetch)
  → rows fetch verdict lazily (detail/open only), never in
  the tree list query.
- Duplicating TOOL_CARDS diff renderers → reuse, never fork
  (`EditTool`, `ToolDetailMeta`).

## Execution status (handoff, 2026-09-19)

State at handoff, verified against branch refs + delegation traces
(NOT the orchestrator board, which drifted). Read this before any
dispatch:

- **On master already** (from the 09-17/18 session): backstop
  `12656bb` + fix-round lineage `bb0bd26` +
  `tests/test_review_backstop.py` + `tests/test_fix_lineage.py`.
  Step 0's live-verify probe turn (restart + parentage check) is
  still owed.
- **Backend endpoints (Step 1 thin half + Step 2 + Step 3 thin
  half)**: written but UNCOMMITTED. Branch
  `sweave/be46b2af/backend-specialist` has zero unique commits;
  the content lives in worktree
  `.worktrees/be46b2af-backend-specialist/` (review-bundle read
  endpoint, assignee-only PATCH, request-review spawn, list-row
  verdict summary, `_project_dir_for_delegation` resolver).
  TWO COPIES EXIST and they DISAGREE on one function:
  (a) the worktree file
  `sweave/web/routers/delegations.py` lines 1421–1435 —
  `_project_dir_for_delegation` still reads
  `state.project_manager` (the ORIGINAL BUG the reviewer flagged;
  `AppState` has no such field → every bundle read degrades to
  `missing:project_dir_unresolvable`), and
  (b) the scratch copy `C:\tmp\review_feature_ep.py` (284 lines,
  the same block) — identical except its resolver reads
  `state.project_dir_resolver` (also WRONG — `AppState` has no
  such attribute either; fix round 2's "singleton fix" never
  actually landed the singleton form `from sweave.projects import
  project_manager` anywhere). THE CORRECT BODY is
  `_effective_review_fix`'s inner block (lines 1448–1460 in the
  same file): `from sweave.projects import project_manager` →
  `project_manager.get_project(rec.project_name)` → `.path`.
  Recovery is a 6-line function body; both copies are salvageable
  with the same edit. Everything else in the block (all three
  endpoints, both models) is consistent across both copies.
  The scratch copy exists because fix round 1 asked for and got
  `always allow` on `C:\tmp\review_feature_ep.py` (escalation
  `esc-83fe205749`, answered 2026-09-18 08:47) — a permission
  grant made before the no-scratch rule was written; the
  ANSWER is already banked, so the pattern
  `C:\tmp\review_feature_ep.py` is pre-approved for that
  specialist and will not ask again.
- **The missing piece everywhere: `tests/test_review_feature_endpoints.py`.**
  Four fix attempts (42a848a03cf0 → 5db183d6 → e1bf43b8f289 →
  6ec18f1b9dfe) all died on infra before writing it: (r1) invisible
  engine permission ask (GOTCHAS wire item 1–5), (r2) provider
  fetch failed mid-work, (r3) muse-spark+xhigh 400 pre-work,
  (r4) deepseek-v4.1-flash+max 400 pre-work (GOTCHAS wire item 6).
  Test coverage owed (locked shapes): Q1 summary keys + findings
  formula; Q2 bundle `{diff, files, stats, scope}` + degraded
  pointer + 404; Q3 PATCH persists assignee, smuggled fields
  ignored, 404/409; Q4 spawn parented to target, kind task, no
  fix_of, 409 already-covered / non-review / chain-rejection.
- **Frontend (Steps 1–3 UI halves)**: nothing landed. Branch
  `sweave/ab1bcc4b/reviewer-frontend` == master (zero commits),
  matching the reviewer verdict "delivers none of the claimed
  work". Possible uncommitted work sits in the main tree's dirty
  sweave-web/ files — verify before assuming either way.
- **Resume order** (handoff recommendation, respects Q8):
  1. In worktree `.worktrees/be46b2af-backend-specialist/`, fix
     `_project_dir_for_delegation` (lines ~1421–1435) to the
     singleton body (see above — 6 lines, mirrors
     `_effective_review_fix`), then commit ALL worktree content
     onto `sweave/be46b2af/backend-specialist`. py_compile first.
  2. One fix round for the endpoint tests, on a bare-model
     specialist pin (GOTCHAS wire item 6) — done-gate: endpoint
     pytest green, full suite minus known env failures,
     `run.py --check`.
  3. Reviewer re-verdicts the branch.
  4. Then frontend steps 1→3 (badge/Review tab → diff embed →
     affordance + PATCH UI), each with vitest + build gates.
  5. Step 0's live backstop probe can ride any restart that
     happens along the way (needs a review-owed turn + parentage
     check, per Step 0's gate).
