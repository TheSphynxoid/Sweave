# Sweave - Project State for Future Agents

## Overview

**Sweave** is a multi-agent orchestration platform (CLI: `sweave`) with a **project-scoped** architecture:
- **Project** = a folder on disk (opened via backend file browser)
- **Session** = an orchestrated conversation within a project
  - Parent session runs the orchestrator
  - Spawns **child sessions** (specialist agent runs) for delegated work
- **Memory** is hierarchical: `global` → `project-{name}` → `session-{id}`

- **Python**: 3.11+
- **Project root**: `C:\Users\user\sweave\`
- **Git**: `master` on GitHub (`TheSphynxoid/Sweave`, pushed 2026-09-15;
  `sweave/*` worktree branches stay local-only)
- **Web server**: FastAPI + single-page application (SPA)

---

## Current State (Latest Build - Focused Gates)

> **Design**: `DESIGN.md` (architecture, component status, roadmap R0–R7).
> **Agent guide**: `AGENTS.md`. UI v2 plan is folded into DESIGN.md §6 R4.
> **pytest is the source of truth for logic tests**; root scripts are smoke gates.

### Ruling — harness premise narrowed (user-locked 2026-11-30)
Sweave is engine-first: `sweave-engine` is the product; OpenCode (and any
future Claude Code / Codex adapter) is a guest admitted behind a capability
contract, and a record names what its harness lacked. DESIGN.md §1
principle 5, §5.6, R3. Not yet done: the contract itself and pulling
opencode knowledge (45 files outside `sweave/harness/`) back into its
adapter.

### Review choice on defer — done 2026-11-30 (backend 0.8.0, engine 0.8.0)
The orchestrator decides at defer time whether a finished child gets an
automatic reviewer (user ruling, run5 review-choice): `defer` (MCP +
engine mirror, contract strings identical — verified mechanically and
pinned on both sides) takes optional `review` (omitted = reviewed
exactly as today; true = explicit ask; false = no automatic reviewer)
and `review_reason` (required non-empty when false — a skip without a
why is refused at the boundary; refused without an explicit `review`;
capped at 2000 chars, report_back's summary bound, because it is an
LLM-supplied string persisted on the record — SECURITY_PLAN C9).
`POST /api/v2/tasks` validates the pair (400, the harness-override
fail-fast discipline). Delegation schema **20**
(`review_choice` + `review_choice_reason`; pre-change records load with
None = unchanged). One writer (the v2 submit path), one consumer (the
review backstop — `ChatLoop._backstop_review_target` is the ONLY
automatic reviewer spawn, both triggers verified; choice=False is
treated as covered and traces `review_skipped`). The settle path is
UNTOUCHED by design: the record still lands in `review` with
review_request + bundle + `needs_attention`, and the human still
promotes — the choice skips the reviewer, not the review. Skill
updated in the same change; drift guards green. No engine protocol
change (tool args only); web untouched.

### Model variants — done 2026-11-30 (engine 0.6.0, backend 0.6.0, web 0.5.0)
The `+variant` suffix is gone (user, 2026-11-30: it was a quick fix,
never designed). A variant is a name chosen beside the model; the
harness owns which names a model offers and what each sends (engine:
`sweave-engine/src/variants.js`, protocol **v6** with `POST /variants`;
opencode: its serve's list). Delegation schema **18** stores
`variant`; specialists expose `current_variant`; `models.yaml` has one
row per model; legacy `+` strings are read once by
`sweave/models_ref.py`. Unknown names are refused at save (when the
harness answers) and always before any provider call. UI: a variant
select beside the model picker. Live gate on glm-5.3-flash caught a
wrong wire field in the first glm rule (`enable_thinking` silenced
reasoning) — fixed to Zhipu's `thinking` object and re-verified.
Behaviour to know: the engine's list appears only after its sidecar
starts (first engine turn); the global default stays bare (no default
variant). Spec/plan: `docs/superpowers/specs|plans/2026-11-30-model-variants*`.

### Ruling — open surface, two phases (user-locked 2026-11-30)
Observability is an open, secured surface Sweave publishes (no vendor
SDK in the core): Phase 1 observe, Phase 2 control hooks (veto-only)
after Phase 1 is validated. Planned, not started; its order against
run5 and B4 is open. Plan: `docs/OPEN_SURFACE_PLAN.md`; DESIGN R8.

### B5 prep — done 2026-11-30 (engine 0.7.0)
Three cuts for the specialist/reviewer cost run4 measured (hardening
plan B5 item 1): tests compare against `SCHEMA_VERSION` instead of its
number (one pin in `tests/test_delegation_store.py`, plus a guard), so a
schema bump no longer touches a dozen test files; the engine's `edit`
takes `edits: [{oldString, newString, replaceAll?}]` — several
replacements in one file, applied in order, all or nothing, one
permission check on `filePath`; the review brief and the seed reviewer
prompt say: covering tests first, full suite at most once, parallel.
Next: run5 builds the review policy (B5 item 2).

### Build stamp — done 2026-11-30 (backend 0.7.0)
Every measured run now says which Sweave build produced it:
`sweave.version.process_build_stamp` (backend version + short commit +
tracked-changes dirty flag, read ONCE at server start and reused, so a
checkout edited or moved while the server runs never changes it; never
raises — operator fix after the run4 review) renders
as the `build` key on `GET /api/version` + a `sweave version` row,
mints onto every new delegation record (schema **19**; pre-19 records
load with `build_stamp` None, never re-stamped) and opens every new
trace file. Built by dogfood run4 (hardening plan, Progress). The 4
`tests/test_variant_offered.py` failures run4 saw on a fresh checkout
(they read the gitignored `models.yaml`) are fixed: the tests pin their
own registry.

### Cost pass + dogfood run 3 — 2026-11-30 (engine 0.5.0, backend 0.5.0, web 0.4.0)
Goal: make dogfood runs, and later Claude runs, affordable (cost =
steps x per-step context; cache share was already 94-98%). Landed:
the engine invites independent tool calls into one step (`ef48551`);
a history-size setting (`b4623ab`, `/api/config/history` + Settings);
the reviewer's `verdict` call passes the offered-set gate (`eb5858e`,
Sweave tool names are now derived from the tool definitions); bash
names a failing earlier command in `;`/`&&` chains (`f7fe1e9`); and
the model's reasoning is replayed on the chat/completions path in the
field it arrived in (`4ea9741`, opencode's rule). Run 3's read loop
(95% re-reads, 8 of 143 orchestrator steps reasoned) is attributed to
the missing replay, not to `limit` — user ruling: do not guard the
model's read arguments. **Not yet measured live**: the next small run
checks that reasoning persists and multi-call steps rise. Code mode
(QuickJS -> WASM, restricted C++ layer) is designed and approved
(`docs/superpowers/specs/2026-11-30-code-mode-design.md`, measure
first); its plan waits on the batching and reasoning evidence. Run-3
numbers and findings: `docs/HARNESS_HARDENING_PLAN.md` (run 3).

### Provider spend limits — done 2026-11-29
Plan `docs/superpowers/plans/2026-11-29-provider-spend-limits.md`
(spec beside it in `docs/superpowers/specs/`). User rulings (2026-11-29):
a **global** spending limit is a hard stop for every running and future
session and cannot be overridden per session (the `spend:` config
section is global-only); a **per-run** limit pauses the run and asks
keep/stop; periods day / month / manual reset; subscription providers
are exempt from dollar limits (defaults: `opencode-go`,
`zai-coding-plan`; everything else pay per use); no Anthropic admin
key; live meter; per-session show/hide, arm/disarm and amount.
Engine protocol bumped to **v5** (user-authorized): the pre-call spend
gate, fail-closed. Live check (isolated server): global halt verified
end to end, provider pages and Settings → Spending render; the per-run
keep/stop pause was **not** verified live (OpenCode Go weekly usage
limit hit on the first call) — covered by unit tests only, pending a
live run. Known gaps: titling calls are unmetered (skipped while
halted); OpenCode's per-response allowance does not reach the trace.

### Next — plan of record (2026-11-23)
`docs/HARNESS_HARDENING_PLAN.md` (resliced 2026-11-23): A1 bash
pipeline status, the A3 ceiling-bypass fix, Step W (live run
observation: `GET /api/stats/watch`, `scripts/watch_run.py`), Step R
(model-sized history budget) and A4 (the repeated-command detector,
outcome-inclusive per the same-day user ruling B: it ASKS keep/stop
when the same command core repeats 5x with the same tool-reported
outcome — success included, the acceptance cut taken from the Step 3
#1 trace) are done, so the resume gate for
**dogfooding** (AGENTS.md) holds; the first resumed run confirms it.
A2b compaction and A3b ceiling redesign also landed 2026-11-23, so
Phase A is done, and B2 (permissions) too. Open (2026-11-30): Phase B's
B1 review flow, B3 commit stamp + stats, B4 soft interrupt, then the rest of `docs/CONCURRENT_TOOLS_PLAN.md`
(Steps 1, 2, 3, 6 done). Measurements and the spec-debt list live in
the hardening plan. Security
register: `docs/SECURITY_PLAN.md`.

### CLI pass — planned for run 3, not built (2026-11-28; status 2026-11-30)
*Run3 (2026-11-30) took a small measuring brief instead (results in the
hardening plan's Progress); the CLI pass is unbuilt and which run builds
it is open.* Plan of record `docs/CLI_PLAN.md` (user ruling 2026-11-28): the CLI
pass — one CLI client, `sweave server start|stop|status|logs`,
`sweave needs|answer|done`, `sweave watch --session`,
`sweave connect <ssh-host>` (SSH-only; a proxy / Sweave-served remote
access is deferred), an audit of the existing commands, and the
`sweave-harness` skill brought up to date with the CLI. It waits for
the provider's weekly limit reset. The slash-commands UI task moves to
run 4.

Fixed on master before run 3 (2026-11-28, from slash-commands run 2):
a reviewer started on a finished task files its decision with the new
`verdict` tool (`POST /api/mcp/verdict`; the judged record is the
caller's own parent, `sweave/runtime/review.py`), which starts the fix
round itself and reaches the session's next orchestrator turn once;
a task submitted without a model records the one it ran on; text from
separate model steps is separated in the recorded output; a compact
run makes no scratch folder and a second `/compact` is refused.

Review step reworked (2026-11-29, run-2 point 5; root cause in
`docs/DOGFOOD_OPEN_QUESTIONS.md` Q1). The reviewer used to get the
delegator's reason as "the task", no diff and no end. Now:
- the record carries `reason` (the delegator's) apart from `manifest`
  (the specialist's self-report), with migration v16 -> v17;
- the record carries `base_commit` (the tree's HEAD when the work
  starts), and the review bundle diffs against it, so committed
  in-place work is reviewed (scope `commits`);
- the brief (`sweave/runtime/review.py` `build_review_brief`) carries
  the task, the implementer's report (untrusted), where the change is,
  and a checklist method that ends with `verdict`.

Run 3 measures whether this holds. The orchestrator's solo exploration
(Q2) is ruled "measure first".

Where runs happen: the Linux box `ns564357` stops after 2026-11-29.
Run 3 and later run on the local laptop setup. Runs 1–2's evidence
(traces, engine journals, records) is archived outside the repo on the
operator's laptop. The `sweave connect` live gate uses another SSH host
the user provides.

### UI/UX pass (2026-11-27)
Stats (readable numbers and costs, the summary stamp carries its UTC
offset, the trend spans the window), Plan (a "Needs attention" filter
instead of a second list, columns that fit their cards, phone layout),
the sidebar as a drawer below `md`, gzip for responses over 1 KB, and
the Children redesign: a split view at `/children/:id` over one detail
surface (`DelegationBody`), with the detail payload slimmed from up to
6.8 MB to under 1 MB and tool outputs fetched per call. Record stamps
now carry their UTC offset on disk and on the wire (`sweave/timestamps.py`,
2026-11-28), so a browser in another time zone shows the right relative
times; in memory they stay naive server-local.

### What Works (Verified - focused gates)
- ✅ **B2 permissions: folder-scoped always-allow with the guard
  (an invariant) + the per-project breadth limit, per-delegation
  scratch folder (2026-11-23; amended same day by the round-2
  ruling)**: "always allow" on any path-keyed ask grants the
  containing folder EVERYWHERE (the Step 3 two-human-stop repro —
  `%TEMP%\sweave-step3-commit1.txt` then `...commit2.txt` — closed;
  pinned end-to-end); `grantFolderGuard` refuses a drive root, the
  home folder, a folder that IS/CONTAINS/IS-INSIDE a protected store
  (`~/.sweave`, `~/.ssh`, `~/.aws`, `~/.gnupg`, `~/.config/gcloud`,
  `~/.kube`), or a folder with more DIRECT subfolders than the
  breadth limit (default 64 — measured: `%TEMP%` 6027, the user
  folder 96 refused, a repo root ~10-30), leaving an exact-path grant
  whose reason rides the ask (`scope_guard`) and renders on the card;
  the guard is an INVARIANT (the `guard_secret_stores` knob shipped
  as a no-op and was removed before any release — user ruling round
  2); each delegation gets `%TEMP%/sweave/<delegation_id>/`
  pre-granted read+write and named in its turn prompt (both roles;
  failed mkdir degrades, never kills); the knobs (`folder_scope`,
  `max_subfolders_for_folder_grant`) live in a per-project
  `permissions` overlay section (evidenced defaults) and reach the
  engine as additive run fields; the opencode path shares the rule
  (`permission_bridge.guard_folder_grant`, literals drift-guarded
  equal to the engine's). Owners: grant store in
  `sweave-engine/src/loop.js` (`resolveAsk` + `grantFolderGuard`),
  scratch path in `sweave/runtime/specialist_runtime.py`, knobs in
  `sweave/config/{schemas,manager}.py`. Gates: engine 122/122, pytest
  27 new tests across 4 files, vitest 548/548, `run.py --check`
  14/14, ruff 0. Security register D2/D5 ✅.
- ✅ **Session tree + specialist conversations + detach + pop out (2026-11-22)**:
  each session in the sidebar expands to its specialists' conversations (one
  row per engine session id, task markers inline, read-only view at
  `/chat/:sessionId/conversations/:conversationId`); any conversation or
  session can pop out into one tabbed side panel and dock back; a handed-off
  sub-session can be **detached** (user-only, one-way, quiet) from its tree
  row or its hand-off panel. Owners: delegation store lists, engine journal
  is content, `HandoffService.detach` is the sole writer of `detached_at`.
  Spec `docs/superpowers/specs/2026-11-22-session-tree-specialist-chats-design.md`.
- ✅ **Session handoff + report v1 (2026-11-05)**: a session (human
  **Hand off** action in the session bar or orchestrator `hand_off` tool, gated by
  `handoff_policy`, default `confirm`) starts a new session from a brief;
  that session sends ONE structured report back (`report_back` tool or
  **Report back**), which reaches the origin as a system message and a
  what's-new block in its next turn. `runtime/handoff.py` owns it; design:
  `docs/superpowers/specs/2026-11-04-session-handoff-design.md`; DESIGN §4
  row. Live engine gate NOT run yet: it needs a real provider and the
  user's server, so it is the user's step (spec §5).
- ✅ **Security pass landed (2026-10-02)**: audit + live pentest +
  fixes, all gates green. Live-confirmed before: unauthenticated
  arbitrary `*.jsonl` read via `%5C` traversal on
  `/api/delegations/{id}/detail`, unauthenticated spawn/config/fs
  surface, forgeable + self-answerable escalations, secrets-reachable
  `GET /api/config`. Fixed: (1) `sweave/security.py` — one
  identifier-validation owner (`require_safe_identifier` /
  `require_strict_identifier`) wired into every identifier→path site
  (traces, projects rmtree, worktrees, escalation files, MCP caller
  ids, serve logs); `TraceLog.path_for` is the single trace-path
  writer. (2) `sweave/web/auth.py` — pure-ASGI token gate on every
  `/api` route + `/ws` (header or SPA cookie; cookie minted only for
  loopback Hosts; Origin check; 10 MiB body cap); suite opts out via
  one autouse fixture, `tests/test_api_auth.py` pins the gate;
  `run.py`/`sweave log` send the header. (3) Secret redaction shared
  by review bundles AND trace writes (`redact_secrets` moved to
  `sweave/security.py`; new `json_kv` pattern); `GET /api/config`
  values redacted. (4) Engine bash/git children get scrubbed env
  (`scrubEnv` strips `SWEAVE_*`/provider keys); PowerShell pid
  site int-coerces. (5) AI-side: child outputs labeled untrusted in
  synthesis, escalation Q/A provenance-labeled
  (child-authored vs human-supplied), memory header labels recalled
  claims, orchestrator persona gains untrusted-content discipline.
  (6) Docs off by default (`SWEAVE_EXPOSE_DOCS=1` opts in); WS
  subscriber cap 64; constant-time token compare. Deps: pip audit
  18→0 (pyjwt 2.15, urllib3 2.8, pip 26.2.1); npm prod vuln fixed
  (`react-router-dom` 6→7 — 504/504 Vitest + build green); vite/
  vitest major upgrades DEFERRED (dev-only chain: exploits need a
  running dev/UI server; follow-up). Rulings: `permission_watch.py`
  `timeout=None` and the `ask_human` no-timeout wait are INTENTIONAL.
  GOTCHAS §"Security pass (2026-10-02)". Gates: 1,707 pytest,
  504/504 Vitest, 14/14 `run.py --check` (with token headers), ruff
  0, live replay: all probed attacks 401/400. NOTE: a server
  started before 2026-10-02 runs the old surface — restart to pick
  the fixes up.
- ✅ **A deferred child inherits its parent's project (2026-10-03)**: found while
  triaging a "specialists run in the wrong directory" report on session
  `Sweave-20260927-160116-a03dec`. A chat turn in **Sweave** deferred to
  `backend-specialist` and the child landed in **EspritMarket**
  (`project_name="EspritMarket"`, `parent_task_id=chat-3c798a4aa246`), so with
  `worktree_policy: none` — where the project root *is* the working directory —
  it spent a whole turn `cd`-ing around an unrelated repo hunting for
  `sweave-engine/`. Cause: the MCP `defer` tool posts
  `{task, agent, parent_task_id}` with **no** `project_name`, and
  `POST /api/v2/tasks` fell back to `state.active_project_name()` — a property
  of whichever project the *browser* had focused. Pre-existing (that fallback
  dates to M1.1 step 4) and the same family as the specialist-session leak
  below: a runtime fact landing on the wrong owner. It also violated a ruling
  already documented in `job_runner.py` ("never the UI-focused active project —
  task scope, not focus scope"), and the in-process child submit already
  inherited from its target, so the HTTP route was the lone outlier. Precedence
  is now explicit request → parent's project → active project, the last kept for
  genuinely top-level submits (pinned by two control tests). 4 tests in
  `tests/test_defer_project_inheritance.py`; detail in GOTCHAS §"Delegation &
  Session schema" 6.
- ✅ **A rerun is a redo, retry included (2026-09-27)**: edit-and-resend and
  retry now both cut the engine's history at the target's own prompt and
  everything after it, then send the (possibly edited) content. Found by
  reading the traces of session `TP-20260927-214744-66d0b7`: two reruns logged
  `history_rewrite: "not_edited"`, `edited: false`, and `user_chars: 101` —
  identical to the original prompt — because the cut was gated on `edited`,
  so a **retry** re-posted its prompt into a session still holding the original
  prompt, the original answer and the rest of the thread, and continued from
  the state it was supposed to replace. The edit flavour was wrong too, less
  visibly: the cut was anchored on the superseded *tail*, so the target's
  prompt survived and the replacement landed directly after the superseded
  ask. The root confusion is worth naming: `metadata["superseded"]` is a
  RECORD annotation, and context is conversational — flagging rows in
  `messages.jsonl` cannot substitute for cutting the provider session. Those
  two concerns are now separate and asserted separately. Two pre-existing
  assertions pinned the defect (`history_rewrite == "not_edited"`) and were
  inverted rather than deleted; three new tests cover the retry cut, the
  target-anchored cut point, and the retry preamble fallback (a retry with no
  id mapping previously got neither a cut nor a preamble, so it was silently
  wrong). Detail in GOTCHAS §"Rerun / edit-and-resend". Gates: 1,599 pytest,
  504/504 Vitest, 14/14 `run.py --check`, ruff 0.
- ✅ **Specialist context is now owned by the chat Session (2026-09-27)**:
  a specialist's durable conversation is per **(Session, specialist)** on
  `Session.specialist_sessions[name]` — the same owner, unit and seam as
  `Session.orchestrator_session_id`. Found while investigating a live
  delegation: `79031df02e7b` (`software-engineer`, project **TP**) had
  attached to engine session `eng_be1457465ace`, minted on 2026-09-14 for
  the **Sweave** project, so the worker ran with 1040 messages of this
  repo's transcript and that session's stale charter ("isolated git
  worktree: `C:\Users\user\sweave`") while pointed at an unrelated Node
  course project. Cause: the name resolved to the `scope="global"` config
  record, and `Specialist.session_id` — a *runtime* id on a *config*
  record — can only ever name one project's conversation. There was no
  unit at all: a persisted record meant one conversation reused across
  every project forever, a seed view meant a fresh conversation per
  delegation (10 `reviewer-specialist` delegations → 10 sessions), and
  the designed `fresh=True` clean slate had **no caller**. Fixed by
  moving the binding to the Session, anchoring it on the chain ROOT
  (`chain_root_id`, pinned at every depth — it differs from
  `parent_task_id` at depth 2, so the parent task is the wrong anchor),
  deleting `Specialist.session_id`, and making `SpecialistResolver.update()`
  route on `rec.scope` rather than the caller's `project_dir` (which had
  been materialising `scope="global"` shadow copies inside project
  `agents.json` files). **No owner ⇒ no resume** — a fresh conversation is
  always safe, a wrong resume is not. DESIGN.md §2.1 amended (the old
  "per-project" wording could not be honoured by the record it was
  implemented on); detail + the charter-resume corollary in GOTCHAS
  §"Lifecycle & engine contracts" 25–26. Pinned by
  `tests/test_specialist_session_binding.py` (12 tests). Gates: 1,596
  pytest, 504/504 Vitest, 14/14 `run.py --check`, `npm run build`, ruff 0.
  ~~Open follow-up~~ **closed 2026-09-30** — the stale-chain-state defect was
  worse than the note above claimed; see the chain-reservation entry below.
- ✅ **The chain guard no longer lies — twice over (2026-09-30)**: found by
  reading the chain root in the 2026-09-18 trace (`submit_task_v2: chain
  loop_detected rejected ... active=['backend-specialist','reviewer-specialist']`
  after `backend-specialist` had failed). It reserved a specialist name inside
  `validate()` and released it only from `JobRunner._transition` — and only for
  `{done, failed}`. Since a **successful** delegation lands in `review`, success
  NEVER released, so the orchestrator could defer to a given specialist **once
  per turn**; the second attempt came back `409 rejected: loop detected` while
  the specialist sat in review owing the chain nothing. Failure was the
  well-behaved case. Three defects, not one:
  (a) **three disagreeing definitions of "settled"** in one process —
  `JOIN_SETTLED_STATUSES = {done,failed,review}` (the store, "the ONE settled
  rule"), `record_terminal`'s `{done,failed}`, and `rebuild_chain_state`'s
  `{queued,running,review}`-as-active; **ruled by the user: `review` is settled**,
  so the guard now consumes `is_join_settled` — the join's own predicate, no second
  vocabulary.
  (b) a reservation could outlive its delegation: `validate` reserved *before* the
  record existed, so anything raising in between (unknown harness override → 400,
  a store failure) stranded a target nothing backed. `validate` is now a **pure
  check** and `commit` — called after the record exists, taking the record
  `validate` returned so name and tokens cannot drift — is the single writer; the
  release is `record_settled` (renamed from `record_terminal`, which the ruling
  made a lie). Reservations are **counted**, not boolean: with `validate` pure,
  two defers to one agent can interleave before either commits, and a boolean
  would free the name when the first settled.
  (c) **the rule was mislabelled and the model was taught wrong.** The check is
  "is this agent name already engaged on this chain" — a flat per-chain set, not
  an ancestor walk — so the common refusal is a **busy specialist**, not a cycle,
  and at the shipped `max_depth=2` the depth cap makes a 3-cycle unreachable
  before this rule can see it (verified: `A→B→A` returns `depth_exceeded` at 2,
  `loop_detected` only from 3). **Ruled by the user: option (a) — keep the limit,
  fix the name.** `LoopDetectedError`/`loop_detected` → **`AgentBusyError`/
  `specialist_busy`**, the refusal reads `specialist busy: '<name>' already has
  an unsettled delegation on this chain …`, and the orchestrator charter now says
  explicitly that it is *not* a loop, that ending the turn and following up later
  works, and that a settled specialist may be deferred to again. Ancestor cycles
  remain caught as a corollary. The real cycle check (`target in
  ancestor_path(parent)`) — which would permit parallel fan-out to one
  specialist — is deliberately **not** implemented: a specialist's durable
  conversation is one per (Session, specialist), so two concurrent same-agent
  delegations would resolve to the SAME engine session and the second would die
  with `engine_failed_before_work: turn_active` (observed live). It needs the
  ephemeral-run ruling in `docs/SUBAGENT_TEMPLATES_PLAN.md` first — whose own
  ruling 2 rejected a spawn path that forks "past the DelegationManager gates",
  so weakening the gate ahead of that plan would reopen a hole on purpose.
  Three ChatLoop settle paths that write the store directly (crash cleanup, Stop
  backstop — both run when the turn body is gone — and `_finalise_turn`, the
  normal path, added 2026-10-06 after the audit found it was the one path that
  never released) now release the chain via
  `_release_chat_chain`, which also bounds the per-turn growth (a chat turn is its
  own chain root, so nothing else ever freed it). Left standing, honestly: the
  guard is still **per-process**, so a restart empties it and the check runs
  against an empty chain until `rebuild_chain_state` is called by hand (zero
  production callers — it is a repair tool and its docstring now says so, having
  previously claimed an automatic recovery that never existed). Deriving the
  active set from the store instead of keeping an in-memory copy is the obvious
  next simplification, unruled and unbuilt. Gates: **1,609 pytest**, 504/504
  Vitest, 14/14 `run.py --check`, ruff 0. Pinned by
  `tests/test_delegation_chain_release.py` (6, incl. a falsification check that
  the `review` case fails against the old gate) + 3 new in
  `tests/test_m1_6_step2_delegation_manager.py`; the old expectations that pinned
  the defect were inverted, not deleted. The rename additionally pins the charter
  wording (`tests/test_m1_6_step3_orchestrator_wiring.py`) and asserts the refusal
  text contains no "loop" at the HTTP, MCP and 409-log surfaces.
- ✅ **Gate hygiene + provider-error truth (2026-09-27)**: the repo is **green
  end to end** — 1,526 pytest, 504/504 Vitest (exit 0, 58/58 files), 14/14
  `run.py --check`, `npm run build`, and **ruff 0 errors** (was 852; config
  migrated to `[tool.ruff.lint]`, `sweave/web/server.py` carries a justified
  `E402` per-file ignore because router registration order is load-bearing).
  Every one of the six long-standing "pre-existing failures" was a real defect
  with a wrong label; the detail is in §Known issues below, including two
  shipped bugs the label had been hiding (the delegation-detail price fold that
  always degraded to null, and a duplicate `ConfigManager.resolve_model`).
  Engine-side, `providerHttpError` (`sweave-engine/src/retry.js`) is now the
  **single owner** of the provider-error shape — `messages.js` and
  `responses.js` had each been building their own inline copy past it — and
  every transport names itself on failure: `provider 404 on the messages
  transport (POST /messages); model "minimax-m3" is mapped to messages: …`.
  It deliberately does **not** diagnose the cause (a 404 on `/messages` can
  mean "no such endpoint" or "no such model"; asserting one is a claim the
  reader cannot check). With that, the two tests that claimed a turn-start
  rejection that never existed now assert the truth: an implemented transport
  IS called, and the failure names it. (The `google` flavor has no transport,
  so `test_zen_gemini_flavor_rejected_before_provider` is a real pre-flight
  rejection and stayed as-is.)
- ✅ **Native engine search replacement (2026-09-24)**: `sweave-engine` grep and glob share a bounded pure-JS walker with safe source scope, ignore/hidden policy, hard exclusions, symlink authorization, strict encodings, regex modes, worker timeout/abort, true pre-output counts, and structured tool state. Focused gates: 17 Node search tests, 60 Python engine/tool-card tests, 14/14 `run.py --check`, 17 ToolCards Vitest tests, and the frontend build.
- ✅ **Session Orchestrate/Direct mode (2026-09-25)**: the composer selection is captured per submitted user message while the Sweave session and durable engine history stay continuous; Direct uses the isolated session worktree and its edit/write scope, while Orchestrate remains delegation-first. The legacy session-level mode endpoint remains for compatibility. The turn's resolved envelope (mode, profile/harness, model, cwd/worktree/branch, base commit, write scope + policy, permission roots, session revision, engine binding, context-epoch fingerprint) is recorded per turn as a `turn_envelope` trace event, the user-message facts the UI reads, and `Session.last_turn_envelope`; the write policy it names comes from the same table the runtime applies. Pre-per-message-mode sessions stay lazy: readable, rerunnable (migrated in place), honestly un-undoable, no mode badge/undo affordance, and never leaked into the prompt's transcript reference. Focused gates include per-message mode, revision/idempotency, envelope, legacy-history, engine protocol, and frontend tests.
- ⚠️ **Session lifecycle worktree undo/redo (2026-09-27, Steps 0-4 closed)**: the lossless Git snapshot ledger, snapshot-before-remove child lifecycle, staged undo/redo, descendant-turn aggregation, created-worktree removal/branch rewind, external-edit conflict guard, and live-descendant rejection are implemented and covered by real-Git tests. Every mutating chat command (send, rerun, undo, redo, cancel) now runs the session revision/operation-receipt state machine: cancel is idempotent by operation id with an optional revision (a Stop is reactive, so the UI refetches and retries once without one), and a stale-revision conflict makes the UI drop its optimistic state, refetch, and say so — never auto-resend or replay an undo. Both live findings are CLOSED: the undo-commit history cut that 400'd every later turn in a session (pointer-vs-live-prompt, `historyForRun`), and the Stop that persisted `[chat error: engine_failed_before_work: provider_error: user-abort]` instead of the stopped bubble — `JobRunner.cancel_subtree` aborts the ROOT chat turn's engine session too, and it was awaited ~20 lines before the cancel flag was set, so the abort's round trip let the body reach its gate with the flag unset; the flag is now the first statement of `_cancel_live_turn`. Open: Step 5's wider recovery/conflict event vocabulary, a remedy for a refused recovery, and live v4/UI verification. **Snapshot scope + retention closed 2026-09-26** (rulings 18-19): the ledger's SCOPE is gitignore-adherent — tracked files plus untracked, non-ignored extras; gitignored entries are declared out of scope as a whole and never copied, restored, or guard-watched, which is what makes an `npm install` between two turns harmless to an undo (and a half-admitted ignored tree was rejected as incoherent: it half-rebuilds a build dir and leaves the guard watching npm's churny in-tree lockfile). The byte caps are deliberately HIGH (512 MiB/file, 8 GiB/snapshot, 16 GiB/project) and are a last-resort valve rather than the cost control — the user's own OpenCode incident (4GB full-disk snapshots per session) was a scope failure, not a budget failure. Losslessness is bounded and DECLARED; the accepted gap is that an ignored file the turn deleted is not brought back. restore works by OWNERSHIP instead of a blanket `git clean -fdx` (which would destroy state the ledger can't restore), unioned over both snapshots so a file the turn deleted isn't reclassified as debris. Retention is reachability-first (undo may target any message, so nothing live-reachable is ever expired) with keep-count/age floors, fail-closed on an unreadable transcript or an unloaded ProjectManager, and an over-budget Direct turn REFUSED with the reason before any provider work. `sweave snapshots <project>` is the operator entry point, dry run by default. 13 new retention tests + 5 new snapshot tests; see `docs/SESSION_LIFECYCLE_PLAN.md`. **Staged rollback is now a write-ahead-logged transaction (Step 4 closed 2026-09-27, rulings 20-23)**: the plan and its phase are durable in `Session.undo_state` BEFORE the first worktree moves, a cursor advances after each, and the conversation tail is hidden only after the last one lands — across the undo apply, the redo apply, AND the commit-on-next-message. A process that dies mid-apply is resumed eagerly at boot (`ChatLoop.resume_undo_transactions`, wired in the lifespan) and by the next session command; a client retrying the original `operation_id` gets the finished transaction and a settled receipt. Completion is forward: an applied worktree is recognised at its target (`WorktreeSnapshotStore.at_target`) instead of being restored twice, and a `committing` state replays the engine cut, which is safe because `/revert` only sets a pointer. A worktree that drifted during the crash window is REFUSED loudly and the transaction stays in flight — a guard can refuse, never repair. Two findings came out of it: a removal is TWO effects (delete the checkout AND rewind the branch), so "is the checkout gone" is not a settled test — the first version skipped the rewind and kept the very work the rollback existed to discard; and a receipt left in flight by a dead process is not a running turn, so it now answers `409 operation_stale` (`StaleOperationError`) naming the remedy instead of fabricating a live-turn snapshot. The composer reads the phase, not a boolean (`isStagedUndo`): `staged`/`committing` are staged, `applying` is not. Gates: 11 new tests (`tests/test_undo_apply_cursor.py`, real worktrees + a real restart read back off disk) + 5 vitest.
- 📐 **Session change log (2026-09-27, Step 0 closed — GATE PASSED)**: plan of record `docs/SESSION_CHANGE_LOG_PLAN.md`. The user's read on the shipped Step 4: the atomicity/WAL is a clean idea implemented in the wrong place (a minor point inside undo/redo instead of its own system), and it is tied to git for data git does not have. The plan rebuilds the recovery substrate as its own module — **record** (one immutable git tree per turn boundary, via a shadow index, so a tracked file that is already committed costs zero new bytes instead of a 98MB copy), **attribute** (the tool stream as the precise primary, an optional watcher for foreign writes, and a reconciliation diff as the actual guarantee), **apply** (undo/redo as a pure function over the log). It supersedes lifecycle ruling 22 with one rule: reverse what you can attribute, record what you can't, never wedge — a degraded rollback becomes a record instead of a wedged session, which subsumes the `abandon`-endpoint follow-up. The Step 4 apply cursor survives as the transaction half and moves into the new module in its Step 3. **Step 0's probe ran and the design survives it** (`scripts/probe_change_log_step0.py`): dedup HOLDS — a cold capture of an unchanged committed tree writes **0 bytes** at both 548 and 20,000 tracked files, where the copy store costs 5,871 ms/99.9 KB and 175,306 ms/3.63 MB respectively (**~696× faster, 3.63 MB → 0** at 20k). Marginal cost of one edited file is 1,413 B (548 files) / 16,114 B (20k) — O(path depth), not O(tree size). Three corrections the gate forced were put to the user and **RULED** (2026-09-27): (a) **persist** the shadow index per worktree in the sidecar, keyed by the worktree path and deleted with it — a `--force` checkout deliberately does not invalidate it, since that is ordinary worktree state and `add -A .` re-reads what changed (2,752 ms → 252 ms at 20k, identical trees); (b) the win is **bytes, not milliseconds** — `write-tree` is milliseconds, building the index is the cost; (c) the two new limits are **accepted and declared, not engineered around** — `core.fileMode=false` makes exec-bit changes invisible, and a rename into a gitignored name leaves the ledger. Plus (d) unresolvable attribution paths are **dropped and counted**, so `attributed_paths` is a set of real paths. Also confirmed: `autocrlf` round-trip is byte-exact (the one silent-Windows-corruption risk, cleared); capture from inside a linked worktree works; reconciliation is genuinely complete (41/41, zero sha mismatches); tree-to-tree diff shows added/untracked paths. Ruling 4 is settled: **watcher off** — the tool stream named 2 of 4 changed paths (every `bash` write, created and deleted, was missed), and since reconciliation already detects everything, a watcher's only remaining value would be *attributing* foreign writes. - ⚠️ **Session change log (2026-09-27, Steps 0-1 closed; Phase A, records only)**: plan of record `docs/SESSION_CHANGE_LOG_PLAN.md`. **Step 1 SHIPPED** `sweave/workspace/changes.py` — the granularity-agnostic `SessionChange` record, a per-project **sidecar** object store with `objects/info/alternates`, a **persisted** shadow index per worktree (keyed by path, swept with the worktree), capture that records an **explicitly incomplete** boundary rather than swallowing the failure, a query API, and ruling 5's **readiness query + phase switch** (default Phase A; an unreadable switch reads as Phase A; Phase B is refused unless the caller supplies both enumerated inputs and they come back clean — a gate that guesses is a gate that passes). The log is now **wired to every turn end** in `chat/loop.py`, and that is where the plan's two silent gaps close: the after-boundary is recorded in the turn's **`finally`**, not at a fourth call site, so the cancellation the user did *not* initiate (server shutdown, external `task.cancel()`) — the one interruption with no boundary — is covered by construction and the gap cannot reopen at the next exit path. Both call sites are guarded because a raise in a `finally` replaces whatever was propagating. **Phase A means nothing reads the log yet**, so no undo behaviour can have changed: the copy store still answers every undo. Cost of the overlap is ~430 ms on a turn already spending ~5.9 s in the copy store at 548 files. Gates: pytest **1559** (1526 + 33 new), ruff 0, `run.py --check` 14/14, and the gap test was verified to fail with the `finally` call removed before being accepted. **Step 2 SHIPPED** — `sweave/chat/attribution.py` (`TurnAttributor`, fed from the same `on_tool` chain as the chat tool rows, so one reader of the harness wire) and `ChangeLog.reconcile`/`reconcile_turn` returning a `Reconciliation` with `changed_paths` as the **authority** plus `unattributed` and `phantom`. The two are deliberately not conflated: attribution is a *belief*, the tree diff is the *answer*, and Step 0 measured the gap (the stream named 2 of 4 changed paths, missing every `bash` write). The answer was not to close the gap but to make it a **visible per-turn quantity**. `attributed_paths` rides the `after` boundary only, unresolvable paths are counted not kept (ruling 3e), reads never attribute, and the diff is **not** stored on the record (both tree shas are, so it is derivable). Ruling 3c meant the watcher was **not** built, so there is no flag and no dead code. One design error caught by its own test: `bash` was excluded before the pathless-write counter, which would have read zero on every ordinary turn while the turn changed files — "can change the filesystem" and "names what it wrote" are now three separate sets. Gates: pytest **1582** (+23), ruff 0. **Step 3 SPLIT by user ruling: relocate first, then build apply. Step 3a DONE** (`b00c542`) — `sweave/workspace/transaction.py` now owns the undo transaction half (intent, cursor, resume) as `RollbackTransaction`, moved out of `chat/loop.py` per the plan's owner table. Nothing redesigned, and the move IS the gate: the 15 apply-cursor tests pass with **zero test edits**, `undo_turn`/`redo_turn` have **zero changed lines** (moved methods became one-line delegations), and `server.py` is untouched. Ordering it this way keeps there from ever being two copies of the cursor/resume logic — the same shape as the copy-store/tree-log overlap the plan calls its top risk. Three things deliberately **not** moved: `undo_turn`/`redo_turn` (command surface), `begin_session_operation` (the shared operation receipt send/rerun/cancel also use), `Session.undo_state` (a session meta field) — the plan listed the last two as part of the half and the amendment records why they are not. Two things the move forced, both caught rather than shipped: `UndoNotAvailable(ValueError)`/`UndoConflict(RuntimeError)` were *defined* in loop.py and the router maps on those bases, so they moved with the half (a "pure move" that drops an exception's base class is not pure); every refusal string is byte-identical because error text is part of the contract. `SessionChange` gains `created: bool` (additive, default False) — the relocation surfaced that apply must **delete** a worktree the turn created, which the Step 1 record could not express. `SnapshotStoreBackend` is the Phase A side of a narrow `WorktreeBackend` protocol; `_worktree_backend_for` is the single reader decision. **Step 3b next** (apply over the log: `ChangeLogBackend`, phase-selected dispatch, child-worktree lifecycle, branch rewind, created-in-range removal, main-checkout protect) — still owed. Still open by choice: **ruling 5**, the copy-store retirement *policy*.
- 📐 **Grilling / red-teaming as a first-class step (2026-09-27, specified — not built)**: the `AGENTS.md` anti-confusion clause was hardened by one adversarial pass, and the attack list + per-attack verdicts are kept as its appendix so a later session re-attacks cheaply. Two things the user asked for that are NOT done yet: (a) a **Sweave port of the grilling skill** — the installed pair in `~/.agents/skills/` is `grilling` (the real method: a frontier-of-decisions interview, the agent's job is facts, the human's job is decisions) plus `grill-me`, a 7-line **explicit-only alias** (`disable-model-invocation: true`) that just calls it. That two-tier shape — auto-reachable method + user-forced alias — is the thing to copy, and a skill is markdown, so it adopts no framework and owns no agent loop (DESIGN §8 fine). Wiring is `sweave/chat/context.py`'s existing `discover_skills` / `render_skill_index` plus the seed charters in `sweave/agents/*/config.yaml`. (b) **A3's owner question has a real answer to record: the planner cannot own adversarial review of a plan** — the method says the planner audits execution, not its own design, so it would be marking its own homework; the owner is the executor's consistency audit or a dedicated review pass. **Human-in-the-loop rule (user ruling 2026-09-27): "be context aware, but give the user the hand" — the skill must ASK whether the user wants the session recorded, never record by default.** Also note the two referents must not be conflated: *grilling* = interrogate the human for decisions; *red-teaming* = attack an artifact until it breaks. The installed skill is the first, not the second.
- ✅ **App is VISIBLE** after loading (critical fix: `app.classList.remove('hidden')`)
- ✅ **Sidebar navigation WORKS** (5 tabs: Chat, Children, Agents, Memory, Settings)
- ✅ Full-screen layout (CSS: `height: 100vh; width: 100vw` on body and app)
- ✅ Backend file browser (drives, list, validate, create)
- ✅ Project welcome screen with 3 action cards
- ✅ Topbar shows project name and session name (clickable for quick switching)
- ✅ Sidebar toggle for collapsing
- ✅ All modals work (project, session, agent, detail)
- ✅ Theme system with 29 preset themes (6 light + 23 dark: + night-owl/ayu-mirage/poimandres/flexoki-dark/synthwave-84/vesper 2026-09-13, all WCAG-AA-pinned) and a 37-token grouped custom-color editor. **Carbon is the canonical dark default** (user ruling 2026-09-13: fresh installs + dark-OS "system" resolve to Carbon; the old "dark" slate stays selectable). Centralized `ThemeProvider` (preset + custom override, persisted, system-follow with live OS-change re-apply), generated no-FOUC inline script in `index.html` (exact stored preset pre-paint; regen via `sweave-web/scripts/gen-theme-inline.mjs`), bundled Inter Variable + JetBrains Mono (Fontsource, system fallbacks, swap), and persisted S/M/L/XL font-size control in Settings applied via `--sweave-root-scale` root var
- ✅ WebSocket real-time updates
- ✅ **Chat polish — agentic + smooth (2026-09-13 retry of a stalled
  R4.2 tail attempt)**: user turns = gradient bubbles; orchestrator turns =
  elevated cards with gradient-ring avatar + "working" pill + streaming
  caret; pending-turn row with typing dots + "orchestrator is thinking";
  pill-shaped TurnStatusBar (Streaming/Thinking phase + chars/elapsed +
  quiet Ns + live/reconnecting dot); specialist activity = vertical step
  timeline (nodes + running count); TurnQuestions = gradient card with
  permission shield; Markdown code blocks get a lang-label + copy header,
  tinted tables, quote/link styling; entrance/shimmer/typing/presence
  animations (all disabled under prefers-reduced-motion); soft ambient
  top-glow on the thread pane. Tests: `ChatPolish.test.tsx` pins the
  visual contracts; 261/261 vitest green; build green. (The R4.2
  code-block syntax highlighting + create/switch-in-thread remain
  unplanned/deferred.)
- ⚠️ Memory recall/reflect/retain operations (R4.4 re-cut 2026-09-10: page exists but POSTs 422 and no backend is usable by default — backend + contract are the plan)
- ✅ Global error handlers that show errors on screen for debugging
- ✅ Backend-driven file browser (no "Folder picker not supported" error)
- ✅ **Turn cancel — Stop button is live (2026-09-14)**: `POST
  /api/sessions/{id}/turn/cancel` stops the whole subtree (live
  children first, then the parent turn), resolves pending questions
  as skipped, kills live turns (sidecar abort; serve abort +
  serve-restart fallback on opencode), keeps the orchestrator binding
  always (no-rotation ruling — a stop kills the work, never the
   conversation), and persists the partial reply as a `cancelled`
   bubble — stopping never loses the thread (the 2026-09-14 incident:
   a wedged defer-loop turn with no stop path forced a server kill
   that lost the turn). 404 when idle.
- ✅ **UI render containment (2026-09-15)**: every route renders
  inside its own `RouteErrorBoundary` (hand-rolled, no new dep) plus a
  root guard — a render throw degrades one surface (named fallback +
  retry + back-to-chat), never blank-screens the app (the stale-server
  stats shape did exactly that). Stats cost cells also default missing
  fields to unpriced instead of throwing.
- ✅ **No-rotation invariant (user ruling)**: sessions are immortal —
  harness resources (serves, sidecar connections) rotate freely, the
  conversation never does. Pruned all three binding resets (cancel,
  stall, edit-rerun). Stall → kill + kept session (`stall_killed` /
  `turn_killed` traces; `KILL_ON_SILENCE=True`, reversing the
  2026-09-13 default-off). Edit → history rewrite in place (engine
  `/revert before_message`, protocol v3 with `user_message_id` on
  `done`; opencode native revert to predecessor; explicit rewrite
  preamble when no id mapping exists). Kill guarantee is
  sidecar-enforced (abort signal into tools, bash child kill,
  abort-aware permission/fetch). 993 pytest green (5 pre-existing
  seed/YAML failures from another thread, proven on clean HEAD).
- ✅ **Task worktree isolation restored (user ruling)**: specialists
  work in per-task git worktrees again (`sweave/{task}/{agent}` +
  tree at run start; record carries the pointer; runtime runs IN the
  tree with project scope). The live runtime path never created trees
  (only the legacy delegate tool did) — parallel specialists shared
  the live tree. Settle retires the tree (`done`/`failed`, incl.
  cancel + promote; branch kept, `review` keeps its tree); creation
  failure fails loud (non-git projects must init). No PR automation
  yet (phased). 6 new tests incl. a real-git proof.
- ✅ **Two-file config (user ruling)**: global `config.yaml` holds
  defaults; `{project}/.sweave/config.yaml` overlays `models` /
  `routing` / `harness` per field (`server` / `memory` / `git` never
  overridable; bad overlays fall back loudly). Task scope, not focus
  scope: specialist factories take `(agent, project)` and resolve
  against the delegation's/session's own project (the old closures
  read the UI-focused active project — cross-project leak, fixed),
  and per-turn timeout/retries/harness-tier/model-default come from
  the turn's project overlay (harness tier gains `project` between
  `specialist` and `config`).   `GET
  /api/projects/{name}/config/effective` + Settings honesty note;
  project editor deferred. `config.yaml` itself untracked (live
  working artifact; `config.example.yaml` is the template).
- ✅ **Chat-turn defers join synthesis by default (2026-09-14,
  user ruling)**: omitted `blocking` on a chat-turn defer resolves
  to True (`resolve_blocking`; explicit flags still win; record
  schema unchanged). Orchestrator owns read-only `read`/`grep`/
  `glob` for repo-factual Q&A (charter narrowed from "never
  implement" to "never edit/write/run"); defer contract gained the
   no-poll clause (queued → end the turn, never re-defer while the
   child runs).
- ✅ **Chat tool transparency — opencode-style tool rows in the
  thread (2026-09-14)**: assistant bubbles show what the turn did
  (`Read src/foo.ts` one-liners; `Edit …` with an expandable diff)
  via `chat.tool` WS events (live) + `metadata.tools` (persisted,
  reload-safe, per-round). Delegation-generic pipeline
  (harness `on_tool` → runtime → loop); UI-only — the composer
  never reads it, so rows can't leak into the model context
  (regression-pinned). 17 pytest (`tests/test_chat_tools.py`) +
  16 vitest (state machine + `TurnTools` render); 353 vitest +
  1046 pytest green (6 pre-existing failures on clean HEAD:
  broken orchestrator seed YAML, refactored SessionPicker, other
  thread's sidecar-spawn fake).
- ✅ **Ordered timeline + sticky lanes + modal portal
  (2026-09-14)**: tool rows render inline at arrival positions
  (think → read → think → answer, live and persisted, no
  finalize jump); children/question lanes stay mounted while the
  turn is live (specialist box survives the deferral gap, no
  reload needed; intermediate rounds auto-expand while live);
  detail modal portals to `document.body` (no longer under the
  composer). 361 vitest + 1054 pytest green (same 6 pre-existing
  failures); build green; 13/13 `run.py --check`.
- ✅ **Output cap + real cache telemetry + usage ledger
  (2026-09-14)**: `executeTool` caps ALL exec-tool outputs at 32K
  (only bash did — a 607K-char limit-less read caused ~2M of a
  5.4M-token turn); loop-turn `tokens_used` reports real
  `cached_tokens` (was hardcoded 0); `/stats` page over a pure
  projector (totals + day/model/project/agent splits + failure
  classes, counts only). Compaction stays limit-triggered future
  work, never blind.
- ✅ **Role-aware loop budget + stuckness trip + handoff
  (2026-09-14)**: flat 50-cap killed healthy work (2 confirmed
  deaths) — now orchestrator 50 / specialist 150, plus a
  5-straight-failed-iterations `no_progress` trip (catches the
  doom-guard-dodging alternation; doom rejections feed the
  streak) and a resumption handoff on every trip (totals + tool
  count + files touched, existing vocab). Trips stay loud.
- ✅ **Orchestrator mailbox — escalation auto-seen (2026-09-14)**:
  specialist notices (`audience: orchestrator`) resolve as `seen`
  once synthesis incorporates them — no more human ack on
  orchestrator mail; questions/permission untouched, failed
  synthesis keeps the human fallback. Notice cards render FYI
  with dismiss (was "skip = deny").
- ✅ **Per-specialist worktree policy (2026-09-14, user ruling:
  per-specialist toggle, never an LLM parameter)**: `isolated` /
  `inherit` (parent tree, else project root) / `none` (project
  root); reviewer seed flippable via override; creator-only
   retire (schema v11 `worktree_owned`); Agents dialogs + badges.
- ✅ **Review-hardening bundle (2026-09-15, user rulings: engine is
  the spec / reviewer is the load-bearing gate / inherit-fallback is
  intentional / fire-and-forget over plan-favoring)** — plan of
  record `docs/REVIEW_HARDENING_PLAN.md`, 4 step commits: (1)
  policy-aware seed workspace (`worktree_policy` + `workspace`
  template vars; all 3 seeds — fixes the single-brace `pwd`-echo
  bug); (2) engine truncation parity (paged `read` default +
  `offset` teaching, `bash` tail-cut — removes the cause of the
  `test_out*.txt` file habit); (3) scratch containment (shapes
  ignored, root cleared, gotcha); (4) settle commits stray WIP
  before removal (the `a5884977` leak class) + `prune` on clean
  paths. Sequenced-not-built: M2.2 verdict first, review-target
  resolution, reviewer kit, gated reads, gotcha system, progress
  supervisor (needs view track + engine streaming), full-capture
  test affordance.
- ✅ **M2.2 verdict payload (2026-09-15, advisory)** — schema
  v11→v12 (`verdict` record: decision/comments/confidence/
  reviewer/decided_at + reserved `gotcha_hits` /
  `output_claims_checked`);   `POST /api/delegations/{id}/verdict`
  on `review` only (409/404, comments-required 400);
  `verdict_recorded` trace + WS; flag/status/promotion untouched
  (human promotes); promote keeps history; detail fold carries it.
  10 new tests; version pins moved to v12. Fix-round spawn open
  (assignee defaults to the original agent, human-substitutable).
- ✅ **M2.2 fix rounds (2026-09-15 follow-up, user ruling:
  user-selectable `direct`/`supervised` posture)** — schema v12→v13
  (`fix_of` + `fix_round` lineage); routing `review_fix_mode` +
  `review_fix_max_rounds` (default direct/2, rules API + per-project
  overlay); verdict `fix_assignee` override; `POST
  /api/delegations/{id}/fix-round` manual path; bound + double-spawn
  guards (judgment never blocked, retry refuses); detail `fix_rounds`
  fold. 13 new tests; pins moved to v13.
- ✅ **Orchestrator `.md` + `todo` (2026-09-15, user ruling)** —
  engine offers edit/write (gated `*.md`-only, structural) + todo;
  charter narrowed + todo doctrine; Direct mode is the explicit
  user-selected exception for code edits; opencode charter-only
  (documented asymmetry); todo durability verified (journal +
  reload test). Same change repairs the broken orchestrator seed
  YAML (loader skipped it — charters fossilized; 4-role test
  green again). Locked next: handoff with symmetric freeze,
  title-path contract, opt-in slices.
- ✅ **Supervisor steps 1–2 (2026-09-15, incident f774d84b)** —
  one clock owner (budget forwarded into engine metadata,
  runner + chat; corpse guard `turn_corpse_collected`) +
  pulsed-dead keep/stop (one question, one keep re-run
  same-tree/resumed-session, stop taxonomy, silent fail-fast,
  legacy untouched). 17 new tests; 1164 pytest green; plan
  `docs/SUPERVISOR_PLAN.md` (steps 3–5 open; P1–P5 rulings owed).
- ✅ **Supervisor step 3 (2026-09-15)** — pulse windows (60s
  slices vs fuse deadline): healthy resets silent, quiet
  accumulates (capped by fuse), VERIFYING probes serve (certain
  death trips `turn_no_progress`, uncertain asks once or waits
  with progress), fuse last. 6 new tests; 1171 pytest green.
  Steps 4–5 open (opencode parity, fuse retune).
- ✅ **Supervisor step 4 (2026-09-15, ferry-not-gap)** —
  island plugin ferries `tool.execute.before` to
  `POST /api/activity/tool-started` → `tool.started` trace
  pulses (supervisor counts them, zero code change); live gate
  green on free tier. 6 new tests. Step 5 open (fuse retune).
- ✅ **Supervisor step 5 (2026-09-15, P3 close-out)** — fuse
  retune: `turn_timeout_s` default 1800→14400 (4h runaway fuse),
  runner + chat defaults aligned, pins moved, GOTCHAS rewritten.
  Supervisor DONE (plan `docs/SUPERVISOR_PLAN.md` → done).
- ✅ **Failure-cap bootstrap + loop-detector lock (2026-09-15,
  user ruling)** — totals no longer govern health: specialist
  ceiling 150→300 (cost backstop) + cumulative-failure trip
  (`failure_volume` 50/15, handoff gains `failedIterations`); the
  static cap marked scaffolding, not guard. Reasoning-loop
  detector extraction LOCKED (dataset M2.4, consumer R6,
  turn-boundary nudge-only; f774d84b joins seed data as a
   loop-negative). 3 new hermetic tests; 1174 pytest green.
- ✅ **Burst rule + shell grounding (2026-09-15, incident
  b8544168fa59)** — streak trips only on tight bursts
  (5-in-120s; slower feeds volume); best-offer Git Bash on
  Windows (verified pipes+codes) named in the dynamic bash
  description + charter contract in all 3 seeds; trip messages
  point at keep/stop. 5 new tests (incl. a 122s slow-burst live
  pin); 1185 effective green.
- 📐 **Subagent templates specified (2026-09-16)** — plan of
  record `docs/SUBAGENT_TEMPLATES_PLAN.md` (tier ruling
  proposed: template persists, runs ephemeral, reviewer first
  carrier; MCP defer stays the only spawn path). Motivated by
  tonight's synthesis-leaked reviewer (`blocking:true` but
  unjoined — single-wait design, working as coded). Execution
  waits on the user lock + tonight's live verdict flow.
- ✅ **Orchestrator ceiling 50→150 + volume 15→50 (2026-09-16,
  incident `chat-295a73694c49`)** — healthy planning turn died
  at 50 (76 calls, 41 reads = 38 unique windows, only 5 failed;
  ~11 min). The pre-widening "never needs >20" assumption died
  with the 2026-09-15 `.md`+`todo` grant. Same death class as
  the specialist 150→300 raise; health still governed by
  doom/streak/volume + supervisor. Waste half (≈15–20 iters on
  5 whitespace-failed edits + blind re-reads) BUILT same day
  (`docs/EDIT_HINT_PLAN.md` → done: `editPath` close-match hint
  — CRLF names lines, whitespace shows the region with visible
  markers, far-miss stays bare, hint-only never applies; 3 new
  hermetic tests). 1193 pytest green (2 deselected:
  pre-existing UI red + slow timing test); sidecar recycle
  needed to pick up (restart).
- ✅ **Iteration-ceiling soft cap (2026-09-16, user ruling:
  ceilings ask, never kill)** — the ceiling carries no proof
  of no-progress, so a trip now files the existing keep/stop
  question instead of failing (keep = another full window,
  same tree + resumed session, re-asked per hit — the human,
  not a counter, is the bound; stop = `turn_stopped_by_user`;
  no store / foreign pending ask / record gone = today's
  failure path, never overwrite a live ask). Runner turns +
  chat first/synthesis turns (answered ceiling Q&A is turn
  management — traced as `turn_ceiling_asked`, never
  synthesized). Same ruling closes the last timer-vs-question
  hole the audit found: join waits (chat synthesis + runner
  parent gate) hold open while a joined child has a pending
  escalation (`wait_join_held`) instead of expiring into a
  partial join (all other clocks already suspended under
  pending questions — verified, not assumed). Health trips
  (doom/stuckness/volume) still fail fast. 11 new tests
  (`tests/test_ceiling_soft_cap.py`); 1228 pytest green;
  `run.py --check` 13/13. Sidecar message now names the
   keep/stop follow-up; restart to pick up.
- ✅ **Engine sessions hygiene (2026-09-20, user ruling: run the
  whole thing)** — audit over the live journal (358 sessions,
  5,182 calls: bash 48% / read 28% / glob 2%) → 3 step commits:
  (1) tool-truth charters (orchestrator `{{tools}}` rendered
  per-turn on engine + at agent-map build on opencode;
  opencode-only tools labeled; caller_delegation_id fiction
  removed from charter + sweave.js errors; ask_human batch
  schema); (2) tool ergonomics (numbered read lines, teaching
  git rejections + status default, glob slash-walk + literal +
  scoping docs, cmd Unix-ism pointer, write content guard);
  (3) journal surgery (per-session shards, debounced appends,
  turn-end flush, legacy import + empty-GC,
  ensure-after-validate; transcript reader shard-first).
  Gates: 1369 pytest green (4 pre-existing failures, all
  outside the batch — UI-thread SessionPicker/vitest red, go/zen
  group interference proven on clean HEAD, lifecycle timing
   flake), `run.py --check` 13/13. Restart the sidecar to pick
   up (journal migrates itself on first boot).
- ✅ **Per-part versioning (2026-09-20, user-locked: per-part +
  contracts, automate mechanics, endpoint now)** — backend/engine/
  web bump independently via `scripts/bump_versions.py` (patch =
  fixes, minor = milestone/format/behavior, major reserved for
  1.0; protocol + schema never bumped there; tags
  `<part>-vX.Y.Z`); `sweave/version.py` is the single reader
  behind `GET /api/version` (14th `run.py --check` probe) +
  `sweave version`; sidecar `/health` names its part version.
  Seeded by the script itself: engine 0.2.0 (journal shards),
  backend 0.1.1, web 0.1.0 (`engine-v0.2.0`, `backend-v0.1.1`
   tags cut). Gates: 8 new tests (`tests/test_versioning.py`) +
   health version pin green, 14/14 `run.py --check`.
   Web surface (same day): Settings → System shows the matrix
   (`VersionMatrix` card over `GET /api/version`, 3 vitest,
   `npm run build` green).
- ✅ **Models sync without opencode (2026-09-20, sync button 500)** —
  the binary is gone from this box, and `sync_registry` raised
  before any work (plus the UI showed axios's bare status text
  instead of the server's reason). models.dev is the canonical
  source (the overlay only appends local-only rows), so a missing
  binary now skips the overlay with an honest `source`
  (`models.dev-only (no serve overlay: opencode not found)`) +
  `overlay_skipped` instead of failing; both layers missing still
  fails loud (empty registry never written). UI renders the
   server `detail` on failure. Gates: 2 new tests
   (`tests/test_models_sync_overlay.py`, watched red→green) + 3
   vitest (`ModelsSync.test.tsx`), endpoint funnel tests green,
   live proof on this box (222 providers / 7868 models, no binary),
   build green. Restart the server to pick up.
- ✅ **Session lazy-load (2026-09-20, user ruling: lazy-load before
  search)** — session schema v1→v2: `{id}.json` meta only (+
  `message_count`), bodies in `{id}.messages.jsonl`. Boot faults
  zero transcripts; `get_session` faults one (LRU 50); list/active
  stay meta-only (active returns Summary shape). Writes:
  `append_message` O(1) hot path, `save_session` meta-only,
  `save_messages` for history edits (rerun flags). Bridges +
  titling use `get_session_meta`. Gates: 8 new tests
  (`tests/test_session_lazy_load.py`) + migrated pins, 1420 pytest
  green (6 pre-existing failures, all outside the slice: go/zen
  suite-load flake proven solo-green, UI-thread vitest red
  documented), `run.py --check` 14/14, live migration proof (25
   sessions / 433 messages). Backend minor bump 0.1.2→0.2.0.
   Restart the server to pick up (live data already migrated).
- ✅ **Chat session-detail header (2026-09-20)** — sticky strip
  above the thread: context used vs limit (peak live context, e.g.
  245K/1.0M + tone-graded progress bar), session price (chat turns
  + transitive defer children — user ruling: all session work),
  turn count. Backend `sweave/stats/session_usage.py` + `GET
  /api/sessions/{id}/usage` (compute-on-read, meta wired so prices
  resolve); per-model limits all tracked (headline = most-recent
  chat model, `per_model[]` keeps every limit, expandable in the
  bar); `items[]` extendible contract (future metrics render with
  zero frontend change). Rulings: sticky-header placement,
  orchestrator-model headline + all-limits breakdown, all-work
  price scope. Gates: 8 new pytest
  (`tests/test_session_usage.py`) + 7 vitest
  (`SessionUsageBar.test.tsx`), full vitest 475/476 (1
  pre-existing UI-thread theme-inline red, untouched files),
  `run.py --check` 14/14, `npm run build` green. Restart the
  server to pick up.
- ✅ **Session usage in-depth breakdown (2026-09-21)** — the
  `Details` toggle under the pills opens 5 sections: prompt
  composition (freshest turn's section chars + shares + dropped
  notes, stacked bar), tokens (billed input/output/reasoning/cache
  + peak-context footnote), tool calls (per-tool calls/errors +
  output-volume share bars, top 8 + `other`), cost (total +
  per-model rows), per-model limits (chips, now with cost in the
  title). Backend adds `prompt_composition` + `tools` + per-model
  `estimated_cost` (additive, trace-cached, null-safe). Gates: 13
  pytest + 12 vitest, full vitest 481/482 (same 1 pre-existing
  theme red), `run.py --check` 14/14, build green. Restart the
  server to pick up.

### Test Results (All Passing - verified 2026-09-10)
- **602/602** in `pytest tests/` — fully green. The former "2 env
  failures" are both gone: the models-registry default was fixed
  (models.yaml drops the `+max` suffix; hermetic tmp-registry tests),
  and the M1.9 npm-wrapper tests needed explicit
  `encoding="utf-8", errors="replace"` in their `subprocess.run` calls
  (cp1252 choked on vitest's UTF-8 `✓` output, killing the reader
  thread and leaving `proc.stdout=None`). Includes the M1.12 suite
  (wire parser, scoped roots, roots endpoint, permission ask-flow),
  the bundled M1.11 execution tests, and the M1.12 amendment-1 bridge
  tests (`tests/test_m1_12_permission_bridge.py`)
- **13/13** in `run.py --check` (endpoint smoke + SPA mounted from sweave-web/dist)
- **203** vitest unit tests in `sweave-web/` (verified 2026-09-10;
  includes the TurnQuestions inline card for the M1.12 `permission`
  kind, the M1.11 question tests, and the in-flight turn-recovery
  tests from the parallel session's WIP)
- **2** Playwright e2e spec files in `sweave-web/e2e/` (CI gate; the
  R4.1 foundation-nav.spec.ts adds 6 tests but the chromium
  1243 dependency makes the suite CI-time per the wave-1 pattern);
  plus the local screenshot gates `npm run ui:shot` +
  `sweave-web/scripts/ui-chat-probe.mjs` (system Edge headless,
  need the backend on :8100)
- **LIVE GATE (M1.12)**: `scripts/m1_12_live_gate.py` green (3 scenes:
  scoped root silent pass; outside read → permission ask → allow-once →
  real file content; reject → loud abort, no content);
  **bridge gate** `scripts/m1_12_bridge_gate.py` green (2026-09-10,
  amendment 1: in-scope ask auto-allowed via the plugin ferry; out-of-
  scope ask → escalation → `allow once` → real content; deny → loud
  abort on a real 1.18.29 serve)
- **ALL GREEN** in `test_agents_loader.py` (24 checks)
- v1 vanilla UI tests (test_full.py, test_sidebar_nav.js, test_promote_ui.js) retired

### Currently Running
- **Web server**: not running (clean stop after final M1.2 sweep 2026-08-30)
- **Start with**: `python start_server.py 8100 127.0.0.1` (from repo root!)
- **Stop with**: `python stop_server.py` (from repo root — web.pid is CWD-relative)
- **Logs**: `web.log` / `web_err.log`

### M1 progress (after M1.prep + M1.0 + M1.1 + M1.2 + M1.3 + M1.4+M1.5)
- ▶ **Threads (2026-09-11): R4 sidelined, M2 started** —
  plan of record for the new thread: `docs/M2_PLAN.md`; taxonomy +
  locked mechanics live in `docs/PLUGGABLES_PLAN.md`.
  - **R4 thread — SIDELINED (parallel, user-driven).** State: wave 1 ✅,
    R4.0 ✅, R4.1 ✅, TRACKING Phase A ✅; R4.2 tail (2b/2c/3) gated on
    the user's own `/chat` visual sign-off; R4.3 is a table row with no
    plan file (unplanned); R4.4 re-cut planned (6 steps, backend-heavy —
    memory doubly broken: JSON-body 422s + no usable default backend).
    Rationale: UI has been user-derived since the R4.4 intervention, so
    a parallel UI track fits practice; nothing in M2 needs the memory
    backend. Coupling discipline: every M2 step ships API contracts +
    pytest so UI binds later without rework. Return condition: R4.4
    local memory backend comes back when group-memory/lore work starts
    (M3 at earliest).
  - **M2 thread — FAST-TRACK + M2.0 + M2.1 + REVIEW Phase 1 DONE
    (2026-09-12).**
    M2.0 estimation records → M2.1 wait-set + review-request (done,
    execution-ready spec at `docs/M2_1_PLAN.md`) → Review deepening
    Phase 1 (done, spec at `docs/REVIEW_PLAN.md`: transition-time
    diff bundle + detail record header + answer-OR-promote trigger;
    subsumes follow-up §B) → M2.2 contract
    record → M2.3 per-specialist tool
    policy → M2.4 golden-set v0 → M2.5 dogfood-minimal into R6.
    Beyond M2 (out): planner, group memory, reunion runtime, training
    env/export, audit export. Locks resolved: R4-deferral ruling locked
    2026-09-11 (M2 now, R4-remainder parallel — in M2_PLAN §0 +
    DESIGN §6 M2 section); M2.3 proposed defaults lock at the M2.3
    detailing round (default-off servers, locked reviewer,
    allow/deny-only).
  - Cleanup (2026-09-11, `3baf1e8`): removed retired v1 artifacts —
    empty root `agents.yaml` (home-anchored since M1.2), `test_page.html`,
    `test_m1_8_streaming_ui.js` (logic ported into tests/), root
    `test_projects.py` (superseded by `tests/`), `WEB_UI_README.md`
    (documented the removed vanilla UI), `tmp-debug-gate/`; cleared
    ignored runtime logs + stale `web.pid`. 674 tests collect clean.
    Versioning: no V1 was ever cut (`pyproject` still `0.1.0`, R5
    unshipped) — proposal is `0.2.0` for the M2 thread, `1.0` at first
    public cut. Not locked.
  - Timeout-rate finding (2026-09-12, trace-measured over 6,432 trace
    files): failure MODE flipped 09-10→09-12 from total-budget trips
    (30–39/day on 250–320-turn days) to header-silence deaths (3+3 on
    09-11, 2+2 on 09-12, all phase=headers at exactly 300s) as volume
     collapsed (324→6 turns/day) and the model mix went 100% to the
     free tier (`muse-spark-1.3-contributor-free`, incl. explicit rate
     limits 09-11). Small denominators + 5–22 min waits explain why it
     feels like "always". CORRECTION 09-13 (user): the free-tier mix is
     correlate, not cause — the "paid didn't help" test was void (the
     paid pick never reached the wire; precedence gap, see below), and
     the killer was our own 300s header bound on legit serve warmup.
     Fix direction, not tuning: liveness probe
    (silence → serve-state check → wait-with-progress vs abort) +
    progress heartbeats + provider fallback on slowness; bounds stay
    differentiated (chat snappy, execution patient).
  - REGRESSION found + pulled back (2026-09-13, user-identified):
    kill-on-silence (the abort wire-up) converted healthy slow turns
    into kills — the 05:20 frontend trip aborted an ALIVE turn 25
    model-steps deep with 9 file patches (serve DB proof). Rescue:
    `KILL_ON_SILENCE=False` default — the trip records the failure
    loudly, rotates for retry, and the specialist continues
    server-side (the pre-watchdog semantics: late-failed but
    completed). Abort mechanism intact behind the flag, re-enable
    the day the liveness probe lands. Session handoff: restart
    server to pick up this round + incident round 2 (v2 specialist-
    model precedence FIX — user paid picks reach the wire now; the
    09-13 "paid tier didn't help" was this precedence gap, never the
    zombie); supersede-via-revert spec (undo/redo, native opencode
    revert probed live, file-state restore confirmed);
     scripts/probe_revert_*.py stay as drift gates.
   - ▶ **Specialist live view (2026-09-13; amended 2026-09-16, Q1–Q6 — see plan Amendment): plan of record
     `docs/SPECIALIST_VIEW_PLAN.md`.** Full read-only transparency pane
     per running delegation (identity + elapsed + last-activity + current
     tool + partials + tool timeline + tokens); the ONLY side-effects are
     consented abort (`POST /api/delegations/{id}/abort`, NOT gated by
     `KILL_ON_SILENCE`) and permission/question answering (existing
     paths). No second input funnel — follow-ups stay orchestrator-only.
     Rulings locked 2026-09-13: probe-first (bus + hook inventory on a real
     long-tool turn branches the sensor choice); per-tool budget once
     `tool-started` is known (proposed 1200s, locked at execution); stall
     clock watches bytes today (`specialist_runtime.py:963-964` — parts
     parse only after a chunk lands, so byte-silence ≠ idle). Ruling 4
     (same day): transcript parity — every agent turn carries its
     transcript to the user, specialist turns like the orchestrator's
     (A record-side first: persist sent prompts + dropped tool parts,
     project a read-only subchat; B fetch-side engine-truth deferred to
     the custom engine). History gap found via grep: runtime emits zero
     `tool.*` events, so the timeline is structurally empty for
     specialist turns. Steps 0–5: probe → activity liveness → transcript
     → live block + abort → pane UI → gates. **Amendment 2026-09-16
     (user-locked Q1–Q6): Steps 2–4 rescoped engine-first** — engine
     journal already holds per-turn content (read path only, additive
     detail-fold key), opencode gains actually-sent prompt capture
     (trace, additive) + tool-lifecycle re-verification by grep; Step 4
     becomes tabbed `DetailView` (Overview | Transcript chronological |
     Tools newest-first UI-only | Prompt | Tokens/Status) + compact cards
     with tail preview + full-details affordance + child
     callback-forwarding with 3–5s poll fallback; tab content
     container-agnostic for the deferred UX-5 general dock (own future
     plan; one-specialist-at-a-time rule recorded). Steps 0–1 + 3 + 5
     stand.

     **Backend slice DONE 2026-09-16 (2a+2b+2c+4c-backend; 4
     step commits)** — 2a: the engine journal read path
     (`sweave/web/transcript_view.py`) + the ADDITIVE
     detail-fold key LOCKED as `transcript` (one block per
     `/run` turn, `user_message_id` names the prompt unit;
     tools joined via assistant `toolCalls` + journal tool
     results; reasoning trace-joined via `engine_user_message`
     boundaries; tokens from per-turn `tokens_used`; 20K/8K
     caps) — glyph-identical with the frontend's `12f2788`
     binding, landed in the same window. Degrade contract
     tested: pre-change records project contentless, never
     crash. 2b: opencode send sites trace `wire_prompt`
     (sizes + 200-char preview, mirroring the chat
     composed_prompt audit; full text stays in memory / rides
     `prompt_sent` — the locked full-text-vs-sizes ruling),
     templated renders get `system_render` while static
     prompts keep the legacy one-off path. 2c:
     `_emit_opencode_tool` lifecycle re-verified by grep
     (complete, incl. started-synthesis on error-only first
     parts) + the standing 'unknown parts traced raw'
     requirement CLOSED (both readers emit `unknown_part
     {type, raw}` once per type per turn, 300-char cap —
     version-bump drift degrades, never fails the turn).
     4c-backend: `JobRunner._run` forwards
     `on_chunk`/`on_reasoning`/`on_tool` for child turns (the
     freeze's second mechanism), ADDITIVE WS names locked —
     `specialist.delta`/`specialist.thinking`/
     `specialist.tool` keyed by the CHILD delegation_id (new
     names, no session_id; chat consumers could never sweep
     child fragments into the orchestrator bubble),
     text/thinking coalesced 200ms/64ch, tools
     latest-status-wins with a 100-new-calls cap; the other
     live half, `livePoll.ts` (~4s poll, idle on settle),
     landed from the frontend thread. WS vocab documented in
     `sweave/web/events.py`. Gates: full pytest 1216 passed
     (1 documented pre-existing UI red, invariant under
     stash); run.py --check 13/13 per step; suites 3x where
     the plan demands.
   - ▶ **Tool cards + ask batch (2026-09-16): plan of record `docs/TOOL_CARDS_PLAN.md`.** Enriched persisted tool rows (read window / write diff / bash cmd+collapsed output / grep pattern+count, all capped) in chat + specialist views, and additive `questions[]` (≤5) batching on `ask_human`. Rulings locked 2026-09-16 (F1–F7: enrich-the-row, bash-expander, structured window, write-diff-B, batch-5, enrich-all-badges, strict sequence). Steps: probe → backend → UI binding → batch. Multi-turn needs NO new infra (loop already runs 150/300-iter turns; batch = one call, one hold, one synthesis).
   - ▶ **Custom engine thread (2026-09-13): `docs/CUSTOM_ENGINE_PLAN.md`
      refreshed for side-by-side execution with the view track.**
      Solo-executed 2026-09-13 (no parallel worker): steps 0 (protocol
      freeze) + 3 (`build_context()` + basics standards) + 1 (zero-dep
      sidecar, true-streaming chat, live free-tier proof) + 2 (6-tool
      executor, permission enforcement, `POST /api/engine/permission`,
       hermetic 29 + live allow/deny scenes green) all DONE — 900 pytest
       green (1 deselected: `tests/test_m1_9_step2_chat.py::
       test_chat_surface_files_present`, a pre-existing
       UI-thread failure — SessionPicker.tsx refactored away, not engine-related). View probe 0 done inline (bus silent mid-tool →
       plugin-ferried `tool-started`-only sensor, unblocking step 2).
       Step 4 DONE 2026-09-13 (execution session): selection +
       fallback (`resolve_harness_name`, defaults flipped, per-task
       override, fallback-only-before-work guard, Agents badge,
       `SWEAVE_API_URL` export, 18 new tests) — 918 pytest green
       (same 1 deselected), 311 vitest, build green, 13/13 run.py.
       2026-09-14 rulings (user): (1) no automatic cross-harness
       fallback — fail loud across, fail over within; removal queued
       AFTER the Go slice (no outage window). (2) Go slice: `opencode-go`
       is a plain API-key gateway (public `/zen/go/v1` endpoints —
       user proven right, plan note corrected); chat/completions live
       (`ox-alpha-free` probe model), responses/messages fail loud
       naming the pending transport; loop-path `resolved.ok` gap
       closed; 5 hermetic tests green. Credential ownership DONE backend
       2026-09-14 (user ruling): `credentials.json` canonical, adopt-once +
       drift prompts + reverse-sync (backup), `GET /api/providers` universe
       × availability, sidecar Sweave tier, local/custom-endpoints out of
       scope; keychain UI next. Queued rule (user, 2026-09-14, NOT yet
       implemented): every external command (subprocess, provider call,
       test-sidecar spawn) gets a bounded timeout with a known trigger
       condition — no indefinite waits anywhere. Audit pending: opencode's
       own timeout conditions (15min/30min observed, trigger unknown) +
       our httpx turn_timeout+30 backstop + fixture spawns. Zen mapped too (user: same gateway family
       — proven: public /zen/v1, separate key, flavor table; hermetic green;
       live 2026-09-14: key valid/Bearer accepted, but free models fail
       server-side — deepseek-free 400 unavailable, muse-free 500, $0 spent;
       full native turn unproven). Found live: isolated vs real auth stores
        hold DIFFERENT opencode keys (fp-diverged silently — the drift-prompt
        earns its keep; boot sync converges going forward). Next: live Go probe ($0 free
        model, needs approval — spends Go quota) → responses transport
        (unlocks muse-spark-contributor) → fallback removal → step 5.
        2026-09-14 late session (execution, user-driven UI + engine round):
        fallback REMOVAL executed early (user ruling: clarity over
        obscurity — the retry caused silent amnesia + double bill +
        error misattribution, all three observed live the same night;
        pre-work engine death now fails loud single-wrapped) + protocol
        v1→v2 thinking inclusion (sidecar captures reasoning on all
        three stream paths, `reasoning` SSE, Python forwards to
        chat.thinking + metadata.thinking; vercel/ai-pattern baseline
        pinned v7.0.99, re-implemented zero-dep) + keychain UI
        (Providers tab, per-source resolve) + location-aware
        specialist lookup (fixes PUT 400/DELETE 404 on mis-scoped
        records) + seed harness overrides + engine/opencode session
        foreign-id guards both directions + sidecar CREATE_NO_WINDOW.
        Live notes: `Sweave-20260914-022215-630a55` proves native
        engine live but on CHAT flavor (opencode-go/deepseek) — the
        responses-flavor live proof is still open; free models 500
        server-side (known flake). Opencode serves cache auth at
        startup: key changes need serve recycle (restart), engine
        reads per turn; redo reuses the same serve (no reload).
       Remaining: step 5 (parity gates + docs, incl. the live
       mixed-fleet scene — needs an auth'd server window). Verdict:
     run both — with a coupling discipline, not just good intentions.
     Shared seams have single owners (trace vocabulary + detail payload →
     transparency track, engine adopts; permission semantics → orchestrator).
     Sequence gates: engine steps 0–1 + 3 free immediately; engine step 2
     (tool executor) waits for the view step-1 sensor decision; engine step
     4 (`specialist.harness` field) coordinates with the view live-block
     work (same record, one migration). Stale facts corrected (timers now
     300s body + 950s pre-model + 1800s soft total, KILL_ON_SILENCE off).
     Coverage appendix added (every opencode seam Sweave depends on mapped
     to planned / deferred / not-transferred); protocol step 0 now includes
     the abort + revert control verbs and session resume (both load-bearing
     for the view track, so they are protocol, not later additions).
   - ⚠️ **Live-threads flag (2026-09-13, do not derive — read): three
     threads are live: (a) user-driven UI polish (dirty tree), (b) the
     transparency track above, (c) the custom engine.** Rules: additive
     paths only until each track's schema step; one concern per commit
     (cross-thread edits in a single commit are the serialization signal —
     if they appear, stop paralleling and sequence); seam-ownership table
     in engine plan §7 binds both threads; opencode contract stays green
     every step.
- ✅ **Fast-track: user default out of models.yaml (2026-09-11)** —
  three writers shared one file (`set_default_model` persisted INTO
  models.yaml, `sync_registry` read/rewrote `old_default`, any stale
  read clobbered the selection — live exhibit: the stray `default:
  opencode/muse-spark-...`). New home: config.yaml `models.default`
  (surgical line edit via `_set_models_default_line`, comments
  preserved, atomic via `atomic_write_text_sync`); models.yaml is
  providers-only. Precedence config > customs > legacy (legacy adopted
  once on load iff selectable + no customs default; never adopted FROM
  customs — the live layer stays dynamic). `POST /api/models/
  regenerate` now calls `sync_registry` in-process (the old shell-out
  ran `generate_models.py` WITHOUT `--write`, so it never wrote the
  file). Live gate on :8100: set via API → regenerate (13+/3-,
  models.dev+serve) → default survives; `/api/route` resolves the new
  default; registry files restored byte-identical after. Commits
  `9e701a7` (steps 1-3) + `ccedbfd` (steps 4-5). 12 new pytest.
- ✅ **M2.0 estimation records (2026-09-11)** — Delegation schema v6→v7
  (`estimate: {tokens, seconds} | None`, `_migrate_v6_to_v7`; v1→v7
  chain pinned); `POST /api/v2/tasks` + MCP `defer` accept optional
  estimate (non-negative validated, unknown keys ignored, all-null →
  None; non-dict via defer → `rejected:` line); estimate-vs-actual
  folded into the detail projection (`estimate_vs_actual`: echo +
  trace `tokens_used` SUMMED across turns — differs from the `tokens`
  section's last-wins display — + created→completed seconds; nulls on
  missing trace/record, unknown id keeps the 200-degrade contract) +
  `sweave log` panel. Live: a real pre-M2.0 delegation projects
  `{estimate: null, seconds: 162.9}` (v6→v7 on real data). No
  enforcement/calibration/UI (M2.5 / later). Commit `2cd150e`.
  Gates: 707 pytest green, 13/13 run.py --check.
  Rulings (execution Q&A 2026-09-11): scope fast-track+M2.0;
  regenerate repointed (not preserved); fold-in (not new endpoint);
  stray default adopted via migration.
- ✅ **M2.1 wait-set + review-request (2026-09-12)** — schema v7→v8
  (`blocking: bool = False`, `review_request: ReviewRequest | None`,
  `_migrate_v7_to_v8`, v1→v8 chain pinned); `POST /api/v2/tasks` +
  MCP `defer` accept optional `blocking` (default false; non-bool
  via defer → `rejected:` line); success→`review` attaches the
  request (reviewer hint + diff pointer + manifest summary/
  confidence, `review_requested` trace event), failure attaches
  nothing, `promote` keeps it as history (no verdict payload —
  M2.2); both waits share one rule (`JOIN_SETTLED_STATUSES` +
  `in_join_set`/`is_join_settled` — the :898 fix: `review` settles
  both gates, only `blocking` children join, empty join set returns
  immediately, `wait_set_scoped` names the skipped set); synthesis
  surfaces pending requests (resolve explicitly via
  `defer(target=reviewer)`); `review_request` folded into the
  detail projection (unknown id keeps 200 + nulls). No UI, no
  `blocking` on chat turns, config/models hunks stay dirty per
  ruling 5. Commits `cd18fcc` (char tests) + `1d60ae9` (schema) +
  `7d83506` (submit) + `07331a5` (producer) + `c498d09` (waits) +
  `fd4aaa3` (resolution). Gates: 746 pytest green, 13/13 run.py
  --check, M2.1 subset green 3×, :8100 healthy (read-only probe;
   behavioral live check needs a restart — open). Note: a prior
   execution session (`Sweave-20260911-213619-096e65`) timed out at
   the 300s chat-transport stall but left its file writes in the
   working tree (transport timeout ≠ work rollback); this session
   resumed from those files.
- ✅ **Review deepening Phase 1 — bundle + header + trigger
  (2026-09-12)** per `docs/REVIEW_PLAN.md` (subsumes follow-up §B).
  Schema v9→v10 (`review_bundle` pointer + `_migrate_v9_to_v10`,
  v1→v10 chain pinned); entering `review` captures the diff
  artifact synchronously to `{project}/.sweave/reviews/{id}.diff`
  (worktree-vs-base + untracked files as marked sections;
  manifest-files / honest-unscoped in-tree fallbacks; degraded
  captures store a pointer without a file, `missing:<reason>`);
  all bodies pass the Phase-1 redaction boundary (known shapes →
  `[REDACTED:<kind>]`, 256KB cap, truncation recorded — full vault
  still R4.4). Detail payload gains the `record` header
  (status/agent/task+140-char snippet/output summary 2000
  chars/error/stamps/blocking/attention) + bundle pointer echo
  (unknown id keeps 200 + nulls); `sweave log` prints a pointer
  line only. Trigger: production store flagger shares the single
  `_review_owes_promotion` rule (audit found store-level
  answer/skip/timeout clears bypassing the router guards — fixed,
  pinned with the real factory wired). R4 consumers need no
  changes (all question branches already gate on pending
  escalation). No verdict payload (M2.2), no auto-assignment
  (Phase 2), no UI changes. Commits `da4a1c4` (doc fixes) +
  `5d4df56` (bundle+v10) + `2403dfc` (fold) + `66522d9`
  (trigger). Gates: 799 pytest 3× green (+30), 13/13 run.py
  --check, ephemeral-server live probe (real review record →
  header + null-bundle degrade). Live :8100 NOT restarted (would
  kill the running turn — owed, user's call).
- ✅ **Multi-message chat turns — no narration loss (2026-09-11)** —
  session `Sweave-20260911-030606-d1bbdb`: defer turn persisted ONLY
  the failed synthesis (`[chat error: ReadTimeout: ]`), erasing the
  good first-turn reply (by design, `loop.py` — only the final answer
  persisted). Now one assistant message per orchestrator round (round
  0 persists before the child wait, synthesis is round 1; failed
  synthesis keeps round 0 intact). Round-scoped streaming
  (`chat.delta` carries `round`, mid-turn coalescer flush for exact
  attribution), snapshot carries `round`, UI collapses intermediates
  (RoundBlock) with lanes on the final message only. Commits
  `076b5cc` (backend) + `746eef3` (UI). Gates: backend round tests +
  updated synthesis tests, 251/251 vitest (+13), build green. Also
  fixed en route: a self-inflicted `streaming.py` line-join (no-op
  edit guard: never edit without a content change) and the
  `SWEAVE_MOCK_OPENCODE=1` module fixture (GOTCHAS-known) missing
  from the new test file.
- ✅ **Turn timers hardened after the 2026-09-11 incident (3 slices)** —
  session `Sweave-20260911-124817-6d6851`: backend child hung 17 min
  silent (out-of-scope `external_directory` ask never ferried), died on
  the httpx 1000s timeout with a bare ReadTimeout (neither Sweave timer
  fired); the re-dispatch was loop-rejected while the child was stuck
  (rule correct, outcome wrong); the permission escalation was created
  30s AFTER death and answered to a dead delegation. Fixes: (1) 409s
  logged server-side + header/first-byte stall instrumentation
  (`04986ce`); (2) atomic escalation claim + stall/hold coherence +
  late-answer recovery (`3e29b88`); (3) soft total limit — one
  keep/stop question per turn, `turn_stopped_by_user` on stop
  (`e818234`). Timers now agree: recorded holds suspend both total
  and stall; unwitnessed caps ask once instead of killing. Rulings:
  300s stall < 1000s httpx < 1800s total ordering (GOTCHAS); single-slot
  escalation records need atomic claim (GOTCHAS); test answerers must be
  trace-gated (GOTCHAS).
- ✅ **Per-seed model overrides + seed materialization-leak fix
  (2026-09-11)** — seeds are granted a per-seed model choice:
  `PUT /api/specialists/{name}/model` now accepts seed-scoped records
  by persisting a minimal **seed override** (`scope="seed"`,
  model-only, JSON ModelRef via `set_model_ref`) in the global store;
  `SpecialistResolver._seed_view()` merges it into the derived seed
  view at resolve/list time (`set_seed_model()` is the write path).
  Resolution order unchanged (project → global → seed); explicit
  records still shadow seeds. The materialization leak
  (`resolver.update()` writing a seed view into a persistent store —
  how `backend-specialist` got demoted to "global" on 2026-09-03) is
  closed: `update()`/`create()` refuse `scope="seed"` records, and
  PUT/PUT-with-prompt on seeds is refused 400 while
  `GlobalSpecialistStore._load()` fold-migrates any leaked materialized
  seed copy back to a model-only override (idempotent, preserves the
  user's model). UI: seed cards' model picker unlocked; Edit/Delete
  stay hidden; orchestrator stays fully locked. Note: seeds are
  indexed by dir name in `_seed_defs` but `resolve()` now also matches
  `defn.name` (previously `resolve("backend-specialist")` missed the
  seed entirely because config.yaml `name:` differs from the dir key).
- ✅ **Tracking Phase A — read-only /plan board (2026-09-11)** — plan of
  record `docs/TRACKING_PLAN.md` (validated same day: new `/plan` tab,
  schedule = visual due-dates+reminders, Phase D; scheduled runs
  deferred). Reality findings that shaped it: 0 `todo` tool parts across
  6,396 traces (trace projection rejected on evidence), 198 delegation
  records in this repo (board has real data), no scheduler/store/skills.
  Shipped `eeb636d`: Kanban + table + bugs lane over existing endpoints
  (zero backend change), 238/238 vitest (+5), build green, 645/645
  pytest. Screenshot gate owed before Phase B. Rulings: specialists
  escalate, never file tickets (Phase B); skills read via files, zero
  new MCP slots; `customize-sweave` standalone post-MVP, activatable,
  island-isolated.
- ✅ **`_sweave_managed` body-leak fixed (2026-09-11)** — the "Console
  Go: invalid request body: json: unknown field `_sweave_managed`"
  errors (dogfood children 20:24+ AND the orchestrator chat lane):
  SINK-CAPTURED PROOF that unknown keys inside managed
  `opencode.json` entries land at the TOP LEVEL of the upstream LLM
  request body (`{"model":...,"max_tokens":32000,"_sweave_managed":true,...}`)
  — strict providers (z.ai console's Go decoder) reject them. Fix:
  ownership moved OUT of opencode.json into a sweave-owned sidecar
  (`{project}/.sweave/opencode-managed.json`, dotted-path owned-set);
  the rendered opencode.json is now MARKER-FREE; legacy in-file
  markers are adopted + stripped on the next ensure (migration);
  falsy legacy markers still mean user-owned. Live Sweave project
  config migrated (sidecar: mcp + both agents + permission). NOTE:
  the pre-restart server runs old marker-writing code — a project
  re-activation before the restart re-adds markers (regenerate by
  re-running ensure_mcp_config, or just restart). Probe caveat:
  plain-serve probes with the same config did NOT reproduce the
  rejection (real-path trigger not fully isolated), but the leak
  mechanism is captured fact and the fix removes it categorically.
  +1 migration test; marker asserts flipped across
  test_m1_6_step3/test_native_agents/m1_6_live_scene. 619/619 pytest.
  Process note (own the mistake): the leak bisect's cleanup killed
  ALL opencode.exe by image name — took down the user's live
  harness; never blanket-kill, always PID-scope.
- ✅ **Ask-card defect trio fixed (2026-09-10/11, user rulings locked:
  full budget re-armed; allow the orphans)** — diagnosis: reviewer
  child `020e3ebb8d1b` (session `Sweave-20260910-091904-b64c4d`) hit an
  out-of-scope `external_directory` ask; the in-band bridge worked
  (escalation `esc-47fdd816e8` created 15 ms after the ask), but (1)
  the child turn's 900s bound killed the asking turn while the question
  was pending — the M1.12 step-3 suspension covered ChatLoop only, not
  `JobRunner._bounded_turn`; (2) `needs_attention` was never flipped by
  the permission creators (only the ask_human router did), so every
  answer surface stayed dark; (3) `TurnDelegations` refetched only on
  `delegation.status_changed`, so a question arriving after the parent
  turn settled never rendered live (the "appears only after reload"
  report). Fixes: `_bounded_turn` now suspends the countdown while a
  pending escalation exists (unbounded holds, full-budget re-arm on
  resolution — trace reasons `escalation_pending` /
  `escalation_resolved_rearm`); `EscalationStore` takes an injected
  `delegation_flagger` wired in server.py so create/answer/skip/
  force_timeout flip the flag for ALL creators (fulfils the documented
  M1.9 contract); `TurnDelegations` subscribes to
  `specialist.escalated`/`specialist.escalation_resolved` and a pending
  child question renders an INLINE ask card (options + skip=deny,
  system-confirmed) instead of bouncing to the Children audit log.
  Both orphaned questions answered `allow once` per ruling
  (`020e3ebb8d1b`'s serve had already died — reply recorded, nothing to
  resume; `a85b0e97e4a7`'s serve long gone). Note: the effective turn
  window is clamped `max(budget, 1.0)`. Gates: 621 pytest (+8),
  205 vitest (+2), build green. NEXT (user-stated): project the child's
  own session text into the deferral cards — the child session is
  persistent and defers should continue from it; the parallel session's
  turn-recovery `TurnSnapshot` work is the foundation.
- ✅ **Opencode data-dir isolation (2026-09-10, user-locked ruling:
  "isolate it")** — Sweave-managed opencode sessions no longer populate
  the user's standalone opencode. Both spawn sites
  (`harness.opencode.spawn` + `ServeRunner.start`) now route env through
  `isolated_opencode_env()` (`sweave/harness/opencode.py`), which sets
  `XDG_DATA_HOME=~/.sweave/opencode-data` (probe: 1.18.29 honors it on
  Windows — db/wal/log land under `<dir>/opencode/`) and copies auth
  material (`auth.json`/`account.json`/`mcp-auth.json`) from the real
  dir, freshness-aware, best-effort. Opt-out:
  `SWEAVE_OPENCODE_SHARED_DATA=1`; test override:
  `SWEAVE_OPENCODE_DATA_HOME`. Cutover needs a server restart (loads
  new code + psutil orphan sweep reaps the 4 pre-isolation serves);
  first managed turn per stored session hits the 404-recreate path
  (stored ids point at the old 2.3 GB db — by design). GOTCHAS entry
  pending (file held by the parallel session's WIP). 6 new pytest
  (`test_opencode_data_isolation.py`). Motivation: the user noticed
  Sweave sessions in standalone opencode — same shared db (M1.3's
  durable-context design made the pollution load-bearing until this
  isolation).
- ✅ **Stuck-turn diagnosis (2026-09-10, session
  `Sweave-20260910-091904-b64c4d`)** — reviewer delegation
  `020e3ebb8d1b` showed `running` while the standalone opencode
  transcript looked finished. Truth: the turn wedged at 23:27:54
  INSIDE a `bash` tool call (trivial `Get-ChildItem`; no shell child
  was ever spawned under the serve) — opencode-internal hang, not a
  Sweave bug. Sweave's side was nominal in-flight (the runtime path
  logs `output_chunk` only at the end — an early-turn trace with only
  status/prompt/session events is NORMAL), and the 900s bound failed
  the delegation at exactly 23:36:55
  (`turn_timeout_exceeded_900s`). Self-healed by design; no code
  change needed. The delegation's model was
  `opencode-go/glm-5.3-flash+max` (the reviewer specialist's stale
  `current_model` override — the 85d6d7e fix only corrected the
  *default*; per-specialist overrides still carry `+max` and route
  into the broken `opencode-go` lane). Separate follow-up: scrub
  stale specialist `current_model` values.
- ✅ **M1.11 Blocking Q&A cutover** — done 2026-09-10 (see its plan's
  Execution summary; landed in the same commits as M1.12 steps 0–2).
- ✅ **M1.12 Permission-aware turns** — done 2026-09-10. Scoped
  `external_directory` render (catch-all `ask` + built-in roots
  `cwd`-subtrees via opencode itself, `<project>/.worktrees`, `~/.sweave`,
  + human-declared `Project.permission_roots` via
  `PUT /api/projects/{name}/permission_roots`); pending opencode
  permission asks (bus-only surface in 1.18.29, pinned live) become
  blocking human questions — kind `permission`, NO timeout, route to the
  human for BOTH roles (2026-09-10 ruling); skip/deny maps to an opencode
  `reject` and the turn fails loud; allow (`once`/`always`) POSTs the
  reply and recovers the resumed content via
  `GET /session/{sid}/message` after bus `session.idle` (the original
  stream never re-delivers terminal after a pause). Turn timer suspends
  while any human question is pending (shielded re-arm). Inline
  Question card renders permission detail + the exact 'always' grant
  patterns. Match-semantics corrections came from the installed binary
  (`findLast` last-match-wins; platform-separator `dir*` rules).
  Live gate green (`scripts/m1_12_live_gate.py`). Commits: `bb4868f`,
  `a7cc9a1`, `f03eb56` (bundled the M1.11 execution cutover per user
  ruling; includes the specialist_runtime recovery after the same-day
  truncation incident — see GOTCHAS), `ae21de1`, `6d9e8c2` + close-out.
- ⚠️ **M1.12 Amendment 1 (2026-09-10, user-locked): in-band permission
  bridge** — executed same day. The dogfood session
  `Sweave-20260910-071906-787887` died twice on a live
  `external_directory` ask (orchestrator investigating global-config
  pollution touched `~/.config/opencode/*`; out-of-cwd → ask → headless
  forever → both 900s turn deaths); the out-of-band stall-branch
  converter never created an escalation (no `stalled` trace, 404 on the
  escalation endpoint). Fix: bundled opencode plugin
  (`sweave/runtime/permission_bridge_plugin.ts`) ferries
  `permission.asked` in-process to `POST /api/permission/hijack`
  (token-guarded); `sweave/runtime/permission_bridge.py` scope-evaluates
  against the project record (auto-allow in scope `once`; blocking
  human escalation out of scope, no timeout) and POSTs the pinned reply
  itself. The plugin ships ONLY via a sweave-owned config island
  (`~/.sweave/opencode/plugins/`) injected as `OPENCODE_CONFIG_DIR` into
  ServeRunner spawns — a standalone opencode never loads it (user
  ruling: a plugin is code; project-dir placement rejected). The stall
  walk-dance is fallback only. MCP file tools stay deferred (no second
  read surface). Gates: 587 pass, `run.py --check` 13/13. Bridge-path
  LIVE gate still pending (extend `scripts/m1_12_live_gate.py` with a
  hijack-route scene). Commits `0113ec8` (amendment) + `9c0aa87` (exec).
- ✅ **M1.prep** — all 8 steps (9 commits)
- ✅ **M1.0 Live serve probe** — done: v2 HTTP API + per-message model +
  chunked JSON stream consumption. Its leftovers (session resume across
  serve restarts, completion semantics) were closed by the M1.3 step-0
  probes.
- ✅ **M1.1 Record split** — done: Delegation v2 schema + per-project
  persistence + SubAgentRun + API filters + UI v1 bridge.
- ✅ **M1.2 Specialist store + CRUD** — done: `Specialist` dataclass +
  per-scope stores (global `~/.sweave/agents.yaml` + per-project
  `{project}/.sweave/agents.json`) + `SpecialistResolver` (project→global→seed
  resolution, orchestrator auto-seed singleton) + `is_orchestrator` flag
  + model precedence chain at submit + `/api/specialists` CRUD +
  `PUT /api/specialists/{name}/model` (emits `model.changed` with new
  `{name, model, scope}` shape) + override log (gold labels for R6
  dispatch) + `SubAgentRun` endpoints (`POST/GET/finish`) + UI v1
  compat bridge writes a `ChildSession` carrying `delegation_id` on
  submit (R4 removes the bridge). Tier framing baked in: Orchestrator /
  Specialist / SubAgent three-tier model with Orchestrator as a singleton
  (flag on Specialist; not a separate type).
- ✅ **M1.3 Shared serve + durable context** — done: `ServeRunner` per
  (specialist, worktree) pair with lazy start, idle TTL, psutil orphan
  sweep. `SpecialistRuntime` orchestrates one delegation: session
  create / 404-recreate / reuse + worktree re-injection preamble +
  structured ModelRef in `body["model"]` (M1.3 K-revised; user's
  `opencode.json` has multi-provider: ollama, gmicloud, zai, opencode
  default). `JobRunner` integrates the runtime (legacy
  `delegate_tool.execute` path preserved). M1.3 step 4: per-turn
  timeout (default 15 min) on both paths; success routes to
  `review` (M1.4 promotes to `done`). M1.3 step 0 (probe) amended:
  opencode persists sessions in `~/.local/share/opencode/opencode.db`
  (SQLite), so the stored `session_id` survives opencode process
  restarts — the 404-recreate path covers the rare case where a
  session has been deleted (or the worktree path changed). Branch A's
  cwd isolation is still the architectural rationale for
  per-specialist runners; cross-restart session reuse is a bonus.
  ServeRunner's lifetime. 269/269 pytest across 25 files; 13/13
  run.py --check; 40/40 test_full; 8/8 test_browser; ALL GREEN
  test_agents_loader.
- ▶ **Next**: M1.3 shared serve + durable context (per DESIGN.md §6 R1)
- ✅ **M1.4+M1.5 Lifecycle promotion + model-at-request-time** — done
  2026-09-03 per `docs/M1_4_5_PLAN.md` (merged; M1.4 is folded into
  M1.5). Rulings locked 2026-08-30:
  - **Human promotes**: a delegation reaching `review` stays there
    until the user promotes it (`review → done`) via
    `POST /api/delegations/{id}/promote` (or the Children-tab "Mark
    done" button — same endpoint). R2's cross-review later automates
    the verdict; the API is the automation seam. Extends the
    human-merges rule to lifecycle promotion.
  - 5 steps:
    1. Flake fix + `_active_agents` audit. The M1.3 step 3 runtime
       tests let `ServeRunner.start()` spawn a real opencode serve
       subprocess even though the tests only assert on the wire shape
       — that was the leak source for the order-dependent
       `test_job_runner_runtime_path_legacy_model_string` flake.
       Fix: a module-scoped autouse fixture pins
       `SWEAVE_MOCK_OPENCODE=1` for the whole file. The runner no-ops
       into a sentinel (`port=0`, no subprocess, `base_url="http://mock-opencode"`)
       and `_build_process` returns a stub `OpenCodeProcess`. New
       regression test `test_runtime_runner_is_mocked_no_real_subprocess`
       pins the invariant: removing the fixture makes the test fail
       immediately at the env-var assertion. `_active_agents` audit:
       grep confirmed no external consumers; dead dict + `attach_agent`
       method removed from `sweave/tools/__init__.py`. M1.3's
       `ServeRunnerRegistry` owns process lifecycle.
    2. `ModelRef` + `model_ref_to_wire` moved to
       `sweave/harness/base.py` (the contract type, R3-ready). The
       `specialist_store` module re-exports for backward compatibility
       (no API break). `Message` gains `model: ModelRef | None = None`;
       `OpenCodeProcess.send` prefers `message.model` over `spec.model`
       (per-message beats spawn-time). `AgentProcess` protocol
       docstring: model-per-request is contract; R3 adapters implement
       per-invocation flags (claude `--model`, codex `-m`). Trace
       records `model_used` on every delegation completion
       (source: task_override / specialist.current_model / none).
    3. Switch semantics: `PUT /api/specialists/{name}/model` while a
       specialist is running is accepted + stored; because every
       delegation resolves its model at submit, the switch applies to
       the NEXT delegation, never mid-task. Test pins the queued
       application: submit A (model=m1) → mutate
       specialist.current_model (equivalent to PUT) → submit B
       (model=None) → B uses the NEW model. 4-level chain verified
       end-to-end incl. `orchestrator.default` final fallback (same
       pattern as `test_m1_2_step2`; the chain itself is already
       covered there — this test pins the post-M1.3 invariant). WS
       `model.changed` payload shape (`{name, model, scope}`) pinned
       by source inspection.
    4. **Human promotion (review → done)**:
       - `POST /api/delegations/{id}/promote` — valid only from
         `review` (409 from queued/running/done/failed; 404 unknown);
         sets status=done + completed_at; trace
         `status_changed` (source=human_promote); WS
         `delegation.status_changed`; bridged `ChildSession.status`
         synced to `done` so the UI Children tab re-renders.
       - UI v1: "Mark done" button on Children-tab delegation
         entries; visible only for `child.status === 'review' && child.delegation_id`;
         click handler posts to the promote endpoint and mirrors the
         new status locally. OffsetParent-verified by
         `test_promote_ui.js` (Playwright headless Edge).
       - **R2 note**: cross-review will call this same endpoint
         programmatically. The API is the automation seam; no
         R2-specific code lives here.
    5. Gates: 295/295 pytest (was 269; +26 across 2 new test files);
       13/13 `run.py --check`; 40/40 `test_full`; suite 3× consecutive
       green. **Live spot-check** (gmi, tiny): 3 delegations to
       `backend` all reached `review`; one promoted via API → status
       `done`; process count stable (1 python proc before, 1 after);
       no leaks; server still responsive. New files:
       `tests/test_m1_4_5_step1_model_ref_contract.py` (8),
       `tests/test_m1_4_5_step2_switch_semantics.py` (5),
       `tests/test_m1_4_5_step3_promote.py` (12; 10 promotion-matrix
       + 2 UI source pins; the 4-parametrize blocked-status cases
       count as one test function), `test_promote_ui.js` (Playwright
       smoke). 6 new commits on `master` (steps 0, 1, 2, 3, plan/CONTEXT
       scaffolding). M1.4+M1.5 done.
- ▶ **Next**: M1.6 DelegationManager + deferral (per DESIGN.md §6 R1)
- ✅ **M1.6 DelegationManager + deferral via MCP tool** — done
  2026-09-04 per `docs/M1_6_PLAN.md`. Rulings locked 2026-08-30:
  - **defer = real MCP tool** (not JSON parsing). Orchestrator calls
    `defer(target, task, reason?, caller_delegation_id)` natively; the
    JSON-convention stays only as an upgrade-path note.
  - **Depth cap 2**: orchestrator → specialist → defer → orchestrator
    → peer.
  - **Chain budget 200K coordination tokens** (tiktoken cl100k_base);
    coordination traffic only (orchestrator turns, defer payloads,
    result summaries). Specialist internal work is opaque by design.
  - 5 steps:
    0. **opencode MCP-in-serve probe** — passed. Per-project
       `opencode.json` with `type: "local"`, `command: [array]`,
       `environment: {KEY: VALUE}`, `timeout: 30000` is honored
       (`opencode mcp list` reports "✓ connected"). No global-
       config injection fallback needed. Full results in
       `docs/M1_6_STEP0_PROBE.md`.
    1. **Sweave MCP server** (`sweave/mcp/`, `python -m sweave.mcp`,
       stdio, official `mcp` SDK MIT, §8 adoption). Two tools:
       `defer` + `list_specialists`. Auth: shared token at
       `~/.sweave/mcp_token` (auto-generated, 32 URL-safe bytes,
       mode 0o600); localhost-only `X-Sweave-MCP-Token` header.
       Tool results are plain text so the orchestrator's text-mode
       path can act on `rejected: <reason>` lines.
    2. **DelegationManager + Delegation v3** (`runtime/delegation_manager.py`).
       Per-process gate. Three rules in order: depth, loop, budget.
       `ChainError` subclasses for clean 409 mapping. Delegation
       schema v2 → v3 (depth, chain_root_id, coordination_tokens).
       v3 records on disk; `from_dict` migrates v1 + v2 forward.
       Top-level delegations bypass chain rules.
    3. **Orchestrator wiring + parent gating**.
       - Orchestrator prompt updated with the `defer` tool contract
         (target, task, reason, caller_delegation_id; "queued" /
         "rejected:" / "error:" return shapes; "Never implement
         code yourself" headline).
       - Per-project `opencode.json` plumbing
         (`runtime/mcp_config.py`, `ensure_mcp_config`): idempotent,
         preserves user-edited blocks (the `_sweave_managed`
         marker), merges with existing top-level keys. Triggered on
         `POST /api/projects/{name}/active` so the orchestrator's
         serve cwd sees the sweave MCP server automatically.
       - Parent gating: `JobRunner._wait_for_children` blocks the
         parent's `review` transition until every child reaches
         `done` or `failed`; bounded by `turn_timeout`. Trace records
         `children_settled` or `children_settle_timeout`. **Synthesis
         generation (re-prompting with child results) is M1.7
         scope** — M1.6 delivers tree lifecycle + gating only.
    4. **Gates + live mini-scene + docs**.
       - 336/336 pytest (was 295; +41 across 3 new test files:
         `test_m1_6_step1_mcp_server.py` (11), `test_m1_6_step2_delegation_manager.py`
         (15), `test_m1_6_step3_orchestrator_wiring.py` (11), plus
         4 in `test_delegation_store.py`).
       - 13/13 `run.py --check`; 40/40 `test_full`; suite 3×
         consecutive green.
       - **Live mini-scene** (`scripts/m1_6_live_scene.py`,
         `SWEAVE_MOCK_OPENCODE=1`): parent + child end-to-end via
         the same HTTP path the MCP tool uses; loop probe (third
         defer to the same target → 409 "rejected: loop detected").
         1 python proc before, 1 after; no leaks.
       - Docs: DESIGN §4 (6 new rows: DelegationManager, MCP
         server, per-project opencode.json plumbing, orchestrator
         defer tool contract, parent gating, Delegation v3),
         R1 M1.6 bullet replaced with the post-execution summary
         + branch notes (vs plan: per-project config is the
         mechanism; no global injection fallback needed), §2.1
         (defer-tool wording + DelegationManager M1.6 update),
         §8 already had the `mcp` entry pre-M1.6.
- ✅ **M1.7 Orchestrator chat loop** — done 2026-09-04 per `docs/M1_7_PLAN.md`.
  5 steps:
  1. **Per-Session orchestrator binding** (the §2.1 wrinkle).
     `Session` gains `schema_version: int = 1` +
     `orchestrator_session_id: str | None`. `SpecialistRuntime.run` +
     `_ensure_session` gain `session_id_getter` / `session_id_setter`
     callbacks; default = the M1.3 Specialist-record behaviour (backwards
     compatible). Three Sweave sessions of the same project get three
     independent orchestrator contexts.
  2. **Chat turn pipeline**. `Delegation` gains `kind: str = "task"` (with
     `"chat"` for orchestrator conversation turns); `Delegation` schema
     bumps 3 → 4 with a `_migrate_v3_to_v4` helper (pre-M1.7 records
     default to `kind="task"`). New `sweave/chat/loop.py` ChatLoop class
     (per-session asyncio.Lock for serial semantics, orchestrator turn
     via SpecialistRuntime, Session-bound session-id callbacks, persisted
     assistant reply, error messages on timeout / unreachable). New route
     behaviour: `POST /api/sessions/{id}/messages` (role=user) drives the
     chat loop; non-user roles keep the persist-only contract. Rulings
     locked 2026-08-30: chat turns **auto-`done`** (the M1.7 ruling;
     implementation children still stop at `review`); concurrent user
     messages **queue** (serial per-session); orchestrator unavailable
     ⇒ explicit error message persisted (never a silent fallback to the
     rule-router for chat).
  3. **Synthesis loop** (M1.6's deferred scope for chat). `sweave/chat/
     synthesis.py` builds a server-composed prompt from child
     delegations (per-child {specialist, task, status, output, error},
     oldest-first truncation, tiktoken-capped at ~8K, default
     configurable). ChatLoop waits for children (bounded by
     `turn_timeout`) and runs a second orchestrator turn for the
     synthesis. Fast path: no children → first turn's reply is the final
     answer. Failed children: synthesis still runs with failure noted.
  4. **Runtime transcript system + memory curation + multi-source
     "what's new"** (the new piece that grew M1.7 by ~0.7 sessions).
     `sweave/chat/transcript.py` composer builds the per-turn composed
     prompt — curated memory (top-k=5, ~2K), multi-source "what's new"
     (memory entries with `ts > last_recall_ts` + git diff since
     `last_snapshot`, ~1K), synthesis (when children, ~8K), one-
     paragraph transcript reference (~100, **NOT** the full transcript),
     user message. The runtime owns the format, the caps, the audit
     story. The composed prompt size is O(memory + synthesis + user),
     NOT O(transcript_length). Session gains
     `last_memory_recall_ts: datetime | None` + `last_git_snapshot: str
     | None`; `MemoryEntry` gains `ts: datetime | None`. `GitSnapshotter`
     for the git section (graceful fallback: non-git projects → empty
     section). Trace records per-section sizes + dropped counts (the
     audit trail). Rulings locked 2026-08-30: external engines
     (opencode) see runtime's composed prompt + engine's own session
     memory on top (engine-specific, outside the runtime's control);
     server-internal engine (side-project, future) sees runtime's view
     only.
  5. **Gates + live mini-scene + docs**. 381/381 pytest (was 336; +45
     across 4 new test files: `test_m1_7_step1_per_session_orchestrator_binding.py`
     (6), `test_m1_7_step2_chat_turn_pipeline.py` (11),
     `test_m1_7_step3_synthesis_loop.py` (10),
     `test_m1_7_step4_transcript.py` (18)). 13/13 `run.py --check`;
     40/40 `test_full`; suite 3× consecutive green. **Live mini-scene**
     (`scripts/m1_7_live_scene.py`, `SWEAVE_MOCK_OPENCODE=1`):
     two sessions get independent orchestrator bindings (proven on
     disk), chat delegation auto-`done`, trace audit event recorded.
     1 python proc before, 1 after; no leaks. Docs: DESIGN §4 (chat
     endpoint ✅, transcript system ✅, runtime context builder ✅,
     synthesis loop ✅, per-Session binding ✅, parent-gating row
     updated), R1 M1.7 bullet flipped to ✅, §2.1 noted.
- ✅ **M1.8 Streaming** — done 2026-09-04 per `docs/M1_8_PLAN.md`.
- ✅ **M1.9 Dogfood pass** — done 2026-09-05 per `docs/M1_9_PLAN.md`.
  5 steps:
  1. **Trace completeness** — the harness's stream reader captures
     tool parts (pending → running → completed | error) keyed by
     callID, step boundaries (start/finish), and per-turn
     ``tokens_used``. Terminal detection: turn complete iff
     ``info.time.completed`` AND ``info.finish`` are set (replaces
     the pre-M1.9 per-chunk "parts + role==assistant" heuristic).
     The dead ``type:"error"`` part branch was removed; errors come
     from ``info.error``. Pre-M1.9 fixtures updated to emit the
     terminal flag (the real wire always does). Reasoning parts
     default OFF (``trace_reasoning=True`` flag enables them).
  2. **Hardening bundle** — per-project ``worktree_base`` on the
     Project record (overrides the global config; legacy files
     load with ``None``). ``WorktreeManager.align()`` primitive
     with the dirty-skip rule (never stash-dance a working agent).
     Specialist permission profile: orchestrator = ``task: deny`` +
     git bash deny (commit/merge/push/rebase/hard-reset/gh pr merge);
     specialist = ``task: deny`` only (specialists commit freely in
     their disposable branches per the 2026-09-04 commit-authority
     map). ``runtime/mcp_config.py`` injects the orchestrator's
     profile into the per-project ``opencode.json``.
  3. **Output funnel completion** — ``ask_human(question, options?)``
     MCP tool (sibling of ``defer``; same auth + wire surface). The
     asking delegation is flagged ``needs_attention`` (Delegation
     schema v5; ``SCHEMA_VERSION=5``, ``_migrate_v4_to_v5``). Endpoints:
     ``POST /api/delegations/{id}/escalate``, ``/answer``, ``GET
     /api/delegations/{id}/escalation``. WS events: ``specialist.
     escalated`` + ``specialist.escalation_resolved``. Timeout (15
     min default; configurable) records "no answer received" as the
     placeholder response so the LLM proceeds with best judgment. The
     MCP server reads ``SWEAVE_MCP_TOKEN`` env first (the opencode.json
     plumbing seam), falls back to the home file.
  4. **Visibility surfaces** — ``sweave/web/detail_view.py`` projects
     the trace JSONL into composed-prompt / tool-timeline / tokens /
     status-timeline sections. ``GET /api/delegations/{id}/detail``
     HTTP endpoint + ``sweave log <id>`` / ``sweave tail <id>`` /
     ``sweave watch`` CLI. The ``tail`` command is an async generator
     with file-rotation handling; ``watch`` polls the running server.
  5. **Self-hosting live gate** — ``scripts/m1_9_self_hosting_scene.py``
     drives one chat turn end-to-end through the HTTP API (mock
     opencode subprocess; real running server; ``SWEAVE_MOCK_OPENCODE=1``).
     Funnel-leak report (every forced exit to API/CLI/file) becomes
     R4's re-planning input. Per-project ``worktree_base`` plumbed
     through ``/api/projects`` POST.
  447/447 pytest (was 400 at M1.9 step 0; +47 from the five step
  files). 13/13 ``run.py --check``; 40/40 ``test_full.py``.
  4 steps:
  1. **Harness streaming callback** (the v1 scope ruling).
     `OpenCodeProcess.send(message, on_chunk=None)` and
     `SpecialistRuntime._send_message(process, body, trace, on_chunk=None)`
     accept an optional async-or-sync callback invoked with each
     text part as it leaves the opencode stream. Default None
     preserves the M1.0+ accumulate-only behavior; all
     pre-M1.8 callers and tests pass unchanged. Async callbacks
     are awaited (the harness detects coroutine return values);
     sync callbacks are invoked directly. A misbehaving
     callback that raises is logged + ignored — streaming is
     best-effort from the harness's view.
  2. **ChatLoop wire-up + throttle**. `sweave/chat/streaming.py`
     (new) `ChatDeltaCoalescer`. ChatLoop wraps the harness's
     on_chunk in a coalescer that publishes `chat.delta` events
     on the WSEventBus at most every `stream_coalesce_ms`
     (default 100) or when the buffer crosses
     `stream_char_threshold` (default 64). The persisted
     `message.added` event stays authoritative (full text); the
     chat.delta events are partial snapshots for incremental
     UI rendering. The coalescer is created once per turn and
     closed on every exit path via try/finally. The chat loop's
     `run_turn` was refactored to delegate to `_run_turn_body`
     so the same try/finally could wrap the body without
     repeating the close logic. `SpecialistRuntime.run` gained
     an `on_chunk` param (default None).
  3. **UI incremental rendering**. `sweave/web/static/js/app.js`
     handles `chat.delta` and `message.added` events directly
     with **no re-render storm**. The streaming lifecycle:
     create-once, patch in place (`textContent += text` on
     `.streaming-text`), replace on `message.added` via
     `replaceWith` (the parent's child list is preserved; the
     container's `innerHTML` is never reset during streaming).
     The persisted assistant message now carries
     `metadata={'delegation_id': chat_d.id}` so the UI can join
     the message to the streaming bubble. `sweave/web/static/
     style.css` adds a `.streaming` class (border accent +
     blinking cursor hint while the orchestrator is replying).
     The previous UI used `data.type` for WS dispatch which was
     always undefined (the wire format is `data.event`); the new
     handler dispatches correctly. `sendChat` now routes
     through the chat endpoint `/api/sessions/{id}/messages`,
     not the legacy `/tasks` path. The M1.7 step 2 chat
     endpoint is now the canonical chat surface; M1.8 makes it
     the streaming surface.
  4. **Gates + live gate + docs**. 400/400 pytest (was 381;
     +19 across 3 new test files:
     `test_m1_8_step1_harness_streaming_callback.py` (8),
     `test_m1_8_step2_chat_loop_streaming.py` (10),
     `test_m1_8_step3_streaming_ui.py` (1, runs a node + jsdom
     polyfill to exercise the streaming functions in
     isolation)). 13/13 `run.py --check`; 40/40 `test_full`;
     suite 3× consecutive green. **Live mini-scene**
     (`scripts/m1_8_stream_live_scene.py`, `SWEAVE_MOCK_OPENCODE=1`):
     1 `chat.delta` event with `session_id` + `delegation_id` +
     `text`; 2 `message.added` events (user + assistant) with
     `delegation_id` in metadata; status transitions
     `running → done`; two sessions of the same project get
     independent `orchestrator_session_id` bindings. 1 python
     proc before, 1 after; no leaks. Docs: DESIGN §4 R1 M1.8
     bullet flipped to done; PROJECT_STATE M1.8 done summary;
      docs/M1_8_PLAN.md status flipped from `planned` to `done`
      with an execution summary section.
- ▶ **M1 CLOSED** (all 10 milestones). M1.9 was the self-hosting
  dogfood pass; the funnel-leak list in docs/M1_9_PLAN.md is
  R4's re-planning input (all leaks closed by R4 step 4 below).
- ✅ **R4 sweave-web rebuild (wave 1)** — done 2026-09-05 per `docs/R4_PLAN.md`.
  4 steps:
  1. **Foundation** — design system (5 v1 presets: light/dark/
     dracula/nord/catppuccin) as RGB-tuple CSS variables + custom-
     color override; theme switcher with localStorage persistence;
     Tailwind tokens bridged to the design system (popover/ring/
     input added); shell (Sidebar + Topbar + Layout + Notification
     Container) with the wave-1 nav (Chat + Children); typed
     API client regenerated for the v2 surface (no `any`);
     WSProvider with reconnect + topic dispatch (StrictMode-
     safe); Vite dev proxy to :8100; ThemeApplier drives
     `:root[data-theme=...]` on mount. 21 vitest unit tests.
  2. **Chat (input funnel)** — pure-function reducer
     (`pages/chat/reducer.ts`) for the M1.8 streaming invariant
     (chat.delta appends in place; message.added replaces; turn
     boundary clears); MessageList patches the streaming bubble
     via a ref + textContent (no React re-render per delta);
     SessionPicker (closes the M1.9 funnel leak -- session
     lifecycle in-shell); Composer with auto-grow textarea +
     serial-turn lock per session. 31 vitest tests.
  3. **Output funnel** — tree builder
     (`pages/children/tree.ts`) with root + depth + orphan
     promotion; LiveTree (depth-indent rows, status pills,
     PromoteButton on every review record, AnswerInline on
     every needs_attention record, EscalationLane at the top);
     DetailView modal (composed prompt + tool timeline +
     tokens + status timeline from `GET /api/delegations/{id}/
     detail`). 40 vitest tests.
  4. **Flag-day cutover** — `sweave-web/dist` mounted by the
     backend (SPA catch-all + `/assets` + `/favicon.svg`;
     `SWEAVE_UI_VANILLA=1` forces the v1 fallback for debugging);
     v1 vanilla UI assets (sweave/web/static/) + v1 UI tests
     (test_full.py, test_sidebar_nav.js, test_promote_ui.js) +
     v1-era debug/verify/check scripts retired (git history
     preserves); Playwright e2e suite at `sweave-web/e2e/`
     (CI gate; the local pytest gate uses `playwright test
     --list` to pin suite registration). Docs: AGENTS.md ground
     rule amended (UI is sweave-web/, dist served not committed);
     DESIGN §4 + §6 R4 row + §3 stack + plan; PROJECT_STATE
     this entry.
447/447 pytest (was 447 at M1.9 step 5; +5 from the four step
   orchestrator files). 13/13 `run.py --check`. v1 vanilla UI
   retired.
- ✅ **R4.0 hotfix — chat session-id resolution** — done 2026-09-05
  per `docs/R4_PLAN.md`. The chat turn path was posting to
  `/session/chat-{delegation_id}/message` (an internal id the
  opencode serve doesn't recognise) and 500'ing. Root cause:
  `SpecialistRuntime._ensure_session` updated the external
  binding (`Session.orchestrator_session_id`) but never propagated
  the resolved id into `process._session_id`; the wire kept the
  placeholder `_build_process` seeded. Three commits (one step):
  `_build_process` seeds `session_id=""` (no fabrication);
  `_ensure_session` writes `process._session_id` in all three
  paths (create / 404-recreate / reuse); `_send_message` asserts
  the resolved id starts with `ses_` before posting; the dead
  `_persist_session_id` helper is removed. Wire-shape mock
  tightened to match the real serve (rejects non-`ses_` ids /
  unknown ids on the wire with 500 / 404; mock id format
  `ses_mock_{name}`). 5 new wire-shape tests in
  `tests/test_r4_0_wire_shape.py` (confirmed to fail 4/5 when
  the propagation was temporarily reverted — a real regression
  test). **452/452 pytest** (was 447; +5), 13/13 `run.py --check`,
  40 vitest. R4.1 is now unblocked.
- ✅ **R4.1 UX foundation** — done 2026-09-06 per `docs/R4_1_PLAN.md`.
  Four steps; one commit per step:
  1. **Step 1 — Custom-color UI**: 8-token picker (background /
     foreground / primary / primary-fg / border / muted /
     muted-fg / accent) + "Reset to preset" button, mounted in
     the ThemeSwitcher dropdown. `rgbTupleToHex` / `hexToRgbTuple`
     helpers for picker round-trip. 11 new vitest (51 total).
  2. **Step 1b — Backend WS events**: 5 events published from
     `sweave/web/routers/projects.py` (project.created /
     project.deleted / session.created / session.deleted /
     active_session.changed; unified names, no legacy aliases).
     6 new pytest (`test_r4_1_ws_events.py`; 458 total).
  3. **Step 1c — Stack upgrade**: React 18.3.1 → 19.2.8 (lucide-react
     bumped for React 19 peer); Tailwind 3.4 → 4.3.3 (CSS-first
     `@theme`; no `tailwind.config.js` / `postcss.config.js`;
     `@tailwindcss/vite` plugin). Tokens migrated to full `rgb()`
     values so v4 utilities resolve without arbitrary-value
     wrappers. All 51 vitest pass; build green.
  4. **Step 2 — Foundation nav**: `ProjectSwitcher` (dropdown of
     all projects) + `SessionTree` (always-visible per-project
     session list with active highlight + inline create-session
     form) wired into the Sidebar. AppProvider subscribes to the 5
     WS events and invalidates the smallest scope of React Query
     keys; the mapping is in `src/context/wsInvalidations.ts` (9
     vitest pin the contract). 9 new vitest (60 total).
  5. **Step 3 — Scaffolds**: `/delegations/:id` (R4.3), `/memory`,
     `/agents`, `/settings` (R4.4) — designed stubs with the
     "Pending R4.X" badge; honest scaffolds, not fake UI.
  6. **Step 4 — E2e + docs**: `sweave-web/e2e/foundation-nav.spec.ts`
     (6 tests; CI-time per the wave-1 pattern — chromium 1243
     dependency); DESIGN §4 component table + R4 hub status updated.

  **458/458 pytest** (was 452; +6 from step 1b), 13/13
  `run.py --check`, 60 vitest (+9 wsInvalidations + the 11 from
  step 1), `npm run build` green. R4.2/R4.3 are now unblocked
  (the assistant-ui + agent-elements-derived cards adoption
  requires React 19 + Tailwind v4, both landed in step 1c).
- ▶ **R4.2 step 2-pre (visual polish)** — shipped 2026-09-08 per
  `docs/R4_2_PLAN.md` ("Step 2-pre execution summary"). The user
  had rejected the step-1/2a `/chat` surface as "unpolished and
  frankly bad"; this round rebuilt it on the INSTALLED
  assistant-ui 0.15.18 primitive API (per-message dispatch,
  auto-scroll viewport + scroll-to-bottom, Parts slots, real copy
  action bar on the last message, native Enter/Shift+Enter
  composer, welcome prompts, history skeleton, streaming cursor,
  timestamps + delegation badges) and fixed four bugs found by
  driving the real app (message triplication, Invalid Dates,
  double chat-runtime instantiation, an unlayered CSS reset that
  disabled all Tailwind v4 spacing utilities). The markdown-only
  lab is replaced by the real-Thread lab (Seed/Empty/Stream);
  rulings honored: copy + timestamp action bar only, stop
  disabled-with-tooltip (R4.3), suggested prompts static for now.
   Hotfix commit `d11b54a` (models.yaml provider names +
   CREATE_NO_WINDOW), step commit `1c95323`.
   **459/459 pytest, 81/81 vitest, build green, screenshot gates
   green. NEXT: the user's visual sign-off of `/chat`, then
   step 2b (tool cards + Question card) → 2c → 3.**
- ▶ **Native agents cutover + MCP -32602 fix (unplanned hardening,
  2026-09-09, user rulings: full cutover; orchestrator keeps file
  write)** — the user's "list specialists" call surfaced `MCP error
  -32602`: handlers were registered against full request models, so
  every `tools/call` failed (fix: params models; stdio round-trip
  test now covers `tools/call`). Same round found: the M1.9
  permission block never took effect (nested in the MCP entry +
  invalid list shape); specialists saw `sweave_*` MCP tools via
  upward config resolution. Now: managed `agent` map
  (`sweave-orchestrator` with the YAML prompt, `sweave-specialist`
  with `sweave_*: deny`) rendered on activation, pinned per message
   (`body["agent"]`); MCP entry gained `cwd` = Sweave root (package
   runs from source). **486 pytest, 105 vitest, 13/13 run.py --check,
   `npm run build` green** (the 1 models-registry failure noted at the
   time was a brittle test coupling to the machine's generated default;
   fixed hermetically the same day — tmp registry without `default` —
   during the commit sweep `fb5f9fe`).
- ▶ **R4.4 re-cut from reality (2026-09-10)** — supersedes the wave-2
  strawman. Intervention recorded: wave-1 UI was judged a failure, so all
  later UI was manually derived by the user, not executor-built from plans;
  the dogfood gate is void (this re-cut IS the friction list). Live audit:
  Memory/Agents/Settings pages exist, but memory is doubly broken (JSON-body
  POSTs 422 in `routers/memory.py`; `hindsight_client` not installed so the
  default backend raises; zero pytest/vitest coverage; Memory page lacks
  reflect/health/WS). Rulings: local-first file backend default (hindsight
  opt-in); hosted-embeddings opt-in with OpenRouter as policy owner
  (`/endpoints/zdr` allowlist, `zdr:true + data_collection:deny`,
  `allow_fallbacks:false`, unknown=locked; gated on embedding-coverage
  probe); three retention badges; secret tag-and-vault; factory fails
  closed. Plan of record: `docs/R4_4_PLAN.md` (re-cut; strawman preserved
  for lineage). R2 skills interleave on demand (per R4 plan §5).
- ✅ **Inline delegation cards in Chat (2026-09-09)** — `TurnDelegations`
  under every assistant message with a delegation id (live turn +
  history): agent + status pill (LiveTree convention) + task snippet
  per child (`GET /api/delegations?parent_task_id=`), WS-pulsed via
  `delegation.status_changed`, expandable output summary, "Open full
  detail" mounts the shared M1.9 `DetailView` modal. Null when
  childless (childless turns byte-identical); fetch failures never
  break the thread. 6 new vitest. **486 pytest, 111 vitest, 13/13
  run.py --check, build green.** Still open: read-only specialist
   drawer, `fork_specialist` MCP tool + `fork_policy`
   (rulings in DESIGN.md §2.2 + §5 item 6).
- ✅ **Test project-list pollution fixed (2026-09-09)** — every
  `POST /api/projects` in pytest landed in the REAL
  `~/.sweave/projects` (130+ `p-*`/`proj-*` dirs, `active_project`
  hijacked): the HTTP stack runs on the import-time singleton
  (`sweave/projects.py:617`), early-bound by `sweave/api/projects.py`
  + `sweave/web/server.py`, which no `Path.home` patch can redirect.
  Fix: autouse `_isolate_project_manager_singleton` in
  `tests/conftest.py` (tmp-backed singleton, all three bindings) +
  `Path.home` added to the visibility file's env-only fixture + the
  registry fallback test plants its own opencode.json. Home cleaned
  (junk deleted, pointer back to `Sweave`). **486 pytest, zero real-home growth per run.**
  `run.py --check` already self-cleans (creates + deletes
  `test-agent-x`).
- ✅ **Specialist management follow-ups (2026-09-09)** — four items
  from the Agents-tab review: (a) **seed-shadow guard**: the session
  saver skipped persisting seed-scope views, so the first delegation
  to seed `backend-specialist` materialised a global shadow copy
  hiding the seed (user's copy kept — it carries their model pick +
  live session); (b) **`{{var}}` prompt templates**
  (`sweave/runtime/prompt_template.py`): task/worktree/project/
  delegation/model/today/branch/git_status/recent_commits rendered
  per delegation, static prompts unchanged (one-off send), `${VAR}`
  deliberately not expanded; (c) **Edit dialog** on project/global
  cards (description/prompt/role; `PUT` already existed); (d) richer
  seed descriptions (also the `list_specialists` routing signal).
  **496 pytest (+10), 115 vitest (+4), 13/13 run.py --check, build
  green.**
- ✅ **Edit + resend / retry (2026-09-09)** — `POST
  /api/sessions/{id}/rerun {from_message_id, content?}`: one endpoint
  for both (content set = edit, omitted = retry). Later messages are
  flagged `metadata.superseded` (record, not deletion — no schema
  change) and rendered collapsed/dimmed with expand; child
  delegations of superseded turns are never touched. Edit rotates
  the orchestrator session binding (fresh engine session, trace
  `rerun` audit); pure retry keeps it. UI: pencil on user messages
  (idle only), retry in the last-reply action bar with a confirm
  dialog when the turn spawned children (reruns may duplicate
  work). Full forks (alternate-reply branches) deferred — the
  superseded record is the data they would be built on.
  **501 pytest (+5), 119 vitest (+4), 13/13 run.py --check, build
  green.**
- **Planner pattern to kill**: the M1.7 and M1.9 plans both said "no schema bump" for a new Delegation field and both were wrong (gotcha #12 gate forced 3->4 then 4->5). Rule for future plans: ANY new Delegation field = SCHEMA_VERSION bump + migration helper, no exceptions.
- ✅ **M1.11 Blocking Q&A replaces native question (2026-09-10)** per `docs/M1_11_PLAN.md`. Rulings: native `question` denied both roles; `ask_human` = blocking orchestrator→human question with NO timeout (ChatLoop holds the turn open until answered|skipped, then synthesises); skip = opencode-Esc with system-issued `window.confirm` + `POST …/skip {confirmed:true}` (409 unconfirmed); `escalate` = specialist→orchestrator non-blocking notice (only sweave tool specialists may call; explicit denies replace the `sweave_*` wildcard); Children = global audit log (kind badges Q/ESC + question previews + DetailView escalation section). Thread shows an inline Question card (options buttons + answer + Skip-confirm, WS-driven). Escalation records gain `kind`/`audience`/`skipped` + nullable deadline (legacy timeout records readable). **11 new pytest (`test_m1_11_question_replace.py`), 4 new vitest (`TurnQuestions`), 13/13 run.py --check, `npm run build` green.** (The models-registry env failure noted here at the time is since fixed — models.yaml dropped the `+max` default suffix; verified 31/31 models tests pass 2026-09-10.)

### M1.prep — done 2026-08-29
- **Plan of record**: `docs/M1_PREP_PLAN.md`
- **Test results**: 62/62 pytest, 13/13 `run.py --check`, 40/40 `test_full.py`, 8/8 `test_browser.py`, 8/8 `test_projects.py`, ALL GREEN on `test_agents_loader.py`
- **New files**: `sweave/web/{state,deps,events}.py`, `sweave/web/routers/{projects,agents,tasks,worktrees,memory,config,fs,delegations}.py`, `sweave/runtime/{__init__,locking,trace_log,delegation_store,job_runner}.py`, `tests/{conftest,test_seed_agents,test_atomic_write,test_locking,test_ws_event_bus,test_trace_log,test_delegation_store,test_job_runner,test_projects_atomic,test_projects_lock,test_routers_smoke}.py`
- **Deleted**: `sweave/web/api.py` (stale duplicate, never mounted)
- **New endpoints**: `POST /api/v2/tasks` (async — returns `{delegation_id, status: queued}`), `GET /api/delegations`, `GET /api/delegations/{id}`, `POST /api/delegations/{id}/wait`
- **Sync `/api/tasks` kept** for backward compat; deprecated in OpenAPI, slated for removal in M1.4+
- **WS event bus**: `WSEventBus` (sweave/web/events.py) is the single pub/sub; legacy event names (`agent_created`, `model_changed`, `task_completed`, `worktrees_cleaned`, `worktree_removed`, `rule_added`) preserved on the wire
- **Trace log**: `~/.sweave/traces/{delegation_id}.jsonl` (one JSON object per line)
- **Git history**: 40 commits on `master` (M0 rebuild → design docs → M1.prep → M1.0 → M1.1 → M1.2)

---

## CRITICAL BUGS FIXED (Latest Session)

### Bug 1: Sidebar buttons don't work (Session 7)
**Root cause**: Multiple potential issues — DOM ready state, event listener timing, complex module architecture.

**Fix**: Complete rewrite of frontend using:
- All JS in one IIFE to avoid scope issues
- `if (document.readyState === 'loading')` check before setting up listeners
- Global error handlers for debugging
- Single `switchTab()` function as source of truth

### Bug 2: Everything hidden after loading (Session 8)
**Root cause**: The `app` div starts with `class="app hidden"` but `showProjectMode()` and `showWelcome()` never removed the `hidden` class. They only toggled inner sections.

**Fix**: Added critical line in `start()` function:
```js
setTimeout(() => {
  const loader = $('loader');
  if (loader) { /* hide loader */ }
  // CRITICAL: Remove hidden class from app so it's visible
  const app = $('app');
  if (app) app.classList.remove('hidden');
}, 500);
```

### Bug 3: Chat API 500 Internal Server Error (Session 2026-09-08)
**Root cause**: `models.yaml` used provider names (`tokengo`, `subconscious`, `nano-gpt`, etc.) that opencode doesn't recognize. The orchestrator's model resolution fell back to these unqualified names, causing the opencode serve to reject the request with 500.

**Fix**: Updated `models.yaml` to use the **opencode** provider with working models:
- `opencode/nemotron-3-ultra-free` (orchestrator)
- `opencode/glm-5.3` (backend)  
- `opencode/hy3` (frontend)
- `opencode/claude-sonnet-4` (reviewer)
- Added Nvidia provider fallbacks with working models.

### Bug 4: Empty CMD window flashes on Windows (Session 2026-09-08)
**Root cause**: When spawning the opencode serve subprocess on Windows, a brief console window appeared because `CREATE_NO_WINDOW` flag was not set.

**Fix**: Added `CREATE_NO_WINDOW` flag to `asyncio.create_subprocess_exec` in:
- `sweave/harness/opencode.py` (line ~892)
- `sweave/runtime/serve_runner.py` (line ~164)

### Bug 5: React Error "Objects are not valid as a React child" (Session 2026-09-08)
**Root cause**: The `UserMessage` component rendered `message.content` directly as a string, but `ThreadMessageLike` from assistant-ui expects `content` to be `Part[]` (array of parts) for ALL messages. The adapter's `projectEntry` correctly wrapped messages in `textContent()` (producing `[{type: "text", text: "..."}]`), but the UserMessage component didn't extract the text from parts.

**Fix**: Added `extractText()` helper in `UserMessage` component (`sweave-web/src/components/thread/Thread.tsx`) to handle both string and `Part[]` content formats. Updated rendering and copy button to use extracted text.
(Superseded by the R4.2 step 2-pre Thread rebuild — Parts slots render content now; see GOTCHAS.)

### Bug 6: User messages duplicated on disk (Session 2026-09-08, commit `8ff681e`)
**Root cause**: `POST /api/sessions/{id}/messages` persisted the user message AND then ran the chat loop, whose `_run_turn_body` persists it again — one POST produced TWO user rows + two `message.added` events. The UI's reconcile replaced the optimistic copy with the first event, then the second event (different id) appended another bubble. Refresh couldn't fix it because the duplication was in the system of record.
**Fix**: when the chat loop owns the turn, only the loop persists + emits; non-user roles keep the persist-only contract. Verified with `scripts/ui-chat-repro.mjs` (one POST → one persisted user message). Pre-fix sessions keep their duplicated history (stale data).
**Gotcha re-confirmed**: a stale server (PID file pointing at a dead process) kept serving pre-fix code while `start_server.py` reported success — always check `Get-NetTCPConnection -LocalPort 8100` → OwningProcess against the freshly started PID before trusting a fix.

### Bug 7: Chat thread read as frozen while queued (Session 2026-09-08, commit `8ff681e`)
**Root cause**: between submit and the first `chat.delta` there is no streaming bubble, so the thread showed nothing new while the orchestrator warmed up (tens of seconds on some models).
**Fix**: `PendingTurnIndicator` in the Thread — avatar + shimmer, rendered while the run is in flight and the last message is still the user's; the streaming cursor takes over at the first delta.

### Session-row hover overlap (Session 2026-09-08, commit `8ff681e`)
The active session's check icon sat under the hover-revealed delete button. The check now fades on row hover (LibreChat/VSCode pattern: the affordance swaps in place).

---

## Architecture: Session = Orchestrated Conversation

A **Session** is an orchestrated conversation that can spawn **child sessions** (specialist agent runs):

```
Session (parent - orchestrator)
├── Messages (user, assistant, tool calls)
├── Context (current state)
├── Memory Bank (session-scoped)
└── Child Sessions (specialist agent runs)
    ├── backend agent (own worktree, own context)
    ├── frontend agent (own worktree, own context)
    └── reviewer agent (own worktree, own context)
```

---

## Project Structure

```
C:\Users\user\sweave\
├── config.yaml              # Server, harness, memory, git, models, routing
├── models.yaml              # Model registry (4 roles)
├── rules.yaml               # 5 routing rules + LLM fallback
├── pyproject.toml           # Dependencies
├── .env.example             # API key template
├── .gitignore
├── README.md
├── PROJECT_STATE.md         # THIS FILE
│
├── start_server.py          # Start server detached
├── stop_server.py           # Stop server via PID file
├── run.py                   # Run server or test suite
├── test_server.py           # Server endpoint tests
├── test_projects.py         # Project/session tests
├── test_browser.py          # File browser API tests
├── test_v3.py               # Comprehensive UI verification
├── test_full.py             # Latest comprehensive test
├── verify_v2.py             # Older verification script
├── check_modules.py         # JS module verification
│
├── scripts/
│   ├── generate_models.py   # Fetches models.dev -> models.yaml
│   └── setup_hindsight.py   # Hindsight init
│
└── sweave/                  # Python package
    ├── __init__.py
    ├── projects.py          # Project + Session + Message + ChildSession data model
    ├── api/
    │   └── projects.py      # Project/Session API endpoints
    ├── agents/              # Agent YAML configs
    ├── cli/                 # Typer CLI
    ├── config/              # Pydantic schemas + ConfigManager
    ├── harness/             # Harness abstraction + OpenCode impl
    ├── memory/              # Hindsight backends
    ├── router/              # RuleRouter with template resolution
    ├── workspace/           # WorktreeManager
    ├── tools/               # Tools
    └── web/
        ├── __init__.py
        ├── server.py        # FastAPI app (40+ routes)
        └── static/
            ├── index.html    # Single-page app
            ├── style.css     # All styling
            └── js/
                └── app.js   # All JS in one IIFE
```

---

## Key Architectural Decisions (Final)

> **Historical (v1 vanilla UI, retired 2026-09-05).** Items 1-6 below describe
> `sweave/web/static/app.js`, which no longer exists; the UI is `sweave-web/`
> (React + Vite). Kept as history only. Item 7 (backend-driven file browser)
> still holds.

### 1. JS in IIFE
The entire app.js is wrapped in `(function() { 'use strict'; ... })()` to prevent any global scope pollution.

### 2. `switchTab()` is CORE
The navigation is the most critical function. Defined ONCE, called from event listeners. Both nav items and tab panels use the same `data-tab` attribute.

### 3. `setupEventListeners()` called after DOM is ready
```js
if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', start);
} else {
  start();
}
```

### 4. **CRITICAL**: App must be unhidden after loader
In `start()`, the setTimeout that hides the loader **MUST** also remove the `hidden` class from `#app`:
```js
setTimeout(() => {
  const loader = $('loader');
  if (loader) { /* hide loader */ }
  const app = $('app');
  if (app) app.classList.remove('hidden');  // <-- THIS WAS MISSING
}, 500);
```

### 5. Global error handlers
```js
window.addEventListener('error', (e) => {
  showError('JS Error: ' + (e.error?.message || e.message));
});
window.addEventListener('unhandledrejection', (e) => {
  showError('Promise Error: ' + (e.reason?.message || e.reason));
});
```
This shows errors in a visible error box at the top of the page.

### 6. All elements have stable IDs
JS queries via `$('id')`, not fragile class names.

### 7. Backend-driven file browser
Uses Python's `pathlib` for cross-platform support. Works on all browsers and OS.

---

## API Endpoints

| Method | Path | Description |
|--------|------|-------------|
| **Projects** | | |
| GET | /api/projects | List projects |
| POST | /api/projects | Create project (from folder) |
| GET | /api/projects/active | Get active project |
| POST | /api/projects/{name}/active | Switch to project |
| DELETE | /api/projects/{name} | Delete project |
| **Sessions** | | |
| GET | /api/sessions | List sessions |
| POST | /api/sessions | Create session |
| GET | /api/sessions/active | Get active session |
| GET | /api/sessions/{id} | Get session with messages + children |
| POST | /api/sessions/{id}/active | Switch to session |
| POST | /api/sessions/{id}/messages | Add message |
| DELETE | /api/sessions/{id} | Delete session |
| **File System** | | |
| GET | /api/fs/drives | List available drives/roots |
| GET | /api/fs/list?path=X | List directory contents |
| POST | /api/fs/validate | Validate project path |
| POST | /api/fs/create | Create new directory |
| **Memory** | | |
| GET | /api/memory/banks | Get hierarchical banks |
| POST | /api/memory/recall | Search memories |
| POST | /api/memory/retain | Store memory |
| POST | /api/memory/reflect | Synthesize memories |
| **Agents, Tasks, Config** | | |
| GET/POST/PUT/DELETE | /api/agents[/name] | Agent CRUD |
| POST | /api/tasks | Execute task |
| POST | /api/route | Preview routing |
| GET/POST | /api/models | Model config |
| GET/POST | /api/rules | Routing rules (GET also returns routing scalars: turn_retries, turn_timeout_s, chain_budget, max_depth) |
| PUT | /api/rules/retries | Set global provider-call retry budget (0 disables, max 10; persists to rules.yaml, hot-reloads JobRunner + ChatLoop; per-project overlay still wins per turn) |
| PUT | /api/harness/default | Set global harness default (sweave-engine \| opencode; persists to config.yaml, hot-reloads SpecialistRuntime; specialist record / project overlay / per-task override still win per turn) |
| GET | /api/config | Full config |
| WS | /ws | WebSocket for real-time updates |

---

## UI Layout

```
┌──────────────────────────────────────────────────────┐
│ ☰ Sweave  project-name / session-name  [●] [+Session]│ ← topbar (56px)
├──────┬───────────────────────────────────────────────┤
│ Chat │                                               │
│ Child│                                               │
│ Agent│   ┌─────────────────────────────────────┐    │
│ Memor│   │                                     │    │
│ ─────│   │           CONTENT AREA             │    │
│ Sett│   │       (chat / children / etc)      │    │
│      │   │                                     │    │
│ [●]  │   └─────────────────────────────────────┘    │
└──────┴───────────────────────────────────────────────┘
```

Layout uses CSS Grid with `height: 100vh; width: 100vw` on the app container. Top bar is fixed height (56px), sidebar is 200px (64px when collapsed).

---

## Key Files (Critical to Read)

1. **`sweave/web/static/index.html`** - Single-page app structure (must have all element IDs)
2. **`sweave/web/static/style.css`** - All styling
3. **`sweave/web/static/js/app.js`** - All JS in one IIFE (must unhidden #app after loader)
4. **`sweave/web/server.py`** - FastAPI routes
5. **`sweave/projects.py`** - Project/Session data model
6. **`sweave/api/projects.py`** - Project/Session API endpoints

---

## Configuration

### config.yaml
```yaml
server: { host: "127.0.0.1", port: 8080 }
harness:
  default: "opencode"
  opencode: { command: "opencode", serve_args: ["--port", "0"] }
memory:
  backend: "hindsight"
  hindsight:
    mode: "embedded_slim"
    bank_id: "project-memory"
git:
  provider: "github"
  worktree_base: ".worktrees"
  auto_pr: true
  pr_base_branch: "main"
models: { registry_path: "models.yaml", rules_path: "rules.yaml", hot_reload: true }
routing: { routes: [], fallback: "llm" }
```

### models.yaml
```yaml
models:
  orchestrator: { default: "deepseek-flash", aliases: [...], provider: "opencode" }
  backend: { default: "glm-5.2", aliases: [...], provider: "opencode" }
  frontend: { default: "hy3", aliases: [...], provider: "opencode" }
  reviewer: { default: "claude-3.5-sonnet", aliases: [...], provider: "opencode" }
```

### rules.yaml
```yaml
routes:
  - pattern: "backend|api|database|server|sql|auth|orm"
    agent: "backend"
    model: "{{models.backend.default}}"
fallback: "llm"
```

---

## Running Commands

```bash
# Start server (background, detached)
python start_server.py 8100 127.0.0.1

# Stop server
python stop_server.py

# Run server (foreground)
python run.py --host 127.0.0.1 --port 8100

# Run tests
python run.py --check              # 13 endpoint tests
python test_browser.py 8100        # 8 file browser tests
python test_full.py                # 40 comprehensive UI tests
python -m pytest tests/            # 62 unit/integration tests (source of truth)

# CLI commands
sweave run "Build a REST API"
sweave route "Create a React component"
sweave models --list
sweave doctor
```

---

## User Context

The user wants:
1. **Project-scoped agents** - Open a folder → project with own memory/agents
2. **Hierarchical memory** - Global + project + session
3. **Session = orchestrated conversation with children**
4. **Specialist agents** are persistent, not temporary
5. **Different models per agent** (dynamically selectable)
6. **Web UI** (Odysseus-inspired, full-screen)
7. **Configurable Hindsight memory** (embedded/docker/cloud)
8. **OpenCode as default harness** (extensible)
9. **CLI: `sweave`**
10. **GitHub workflow** (gh CLI optional)
11. **Windows-friendly** (separate scripts for background processes)

**Critical UI requirements** (all now met):
- ✅ **Full-screen** interface (not stopping mid-screen)
- ✅ **All buttons must work** (navigation, modals, etc.)
- ✅ **App must be VISIBLE** after loading (not hidden)
- ✅ **Welcome screen** is a proper design (not just an ugly button)
- ✅ **File access via backend** (not browser sandbox)
- ✅ **Folder picker works** on Windows (backend-driven, not browser API)

---

## History of Build Sessions

### Session 1: Initial setup
- CLI structure, config system, routing, harness abstraction, memory backends, basic SPA

### Session 2: UI enhancement
- Odysseus-inspired UI with Jinja2 templates, then React frontend

### Session 3: Web server + JS modules
- FastAPI server, static files, JS modules

### Session 4: Bug fixing
- Fixed fullscreen issue (position: fixed, 100vh/100vw)
- Fixed timing issues (lazy DOM element lookup)
- Fixed font 404s (removed @font-face)

### Session 5: Project/Session architecture
- Project + Session + ChildSession data model
- Hierarchical memory
- Welcome screen, sidebar project context

### Session 6: Clean rewrite
- Removed Jinja2 templates, React frontend, complex theme system
- Single clean index.html with all UI
- Single clean app.js (no module imports, no build step)
- Clean style.css with 6 preset themes

### Session 7: File browser fix
- Added backend `/api/fs/*` endpoints (drives, list, validate, create)
- Replaced broken File System Access API with backend-driven file browser
- Added proper 2-pane file browser UI in the project modal
- No more "Folder picker not supported" error

### Session 8: Sidebar navigation fix
- Completely rewrote the entire frontend from scratch
- **Sidebar navigation NOW WORKS** - tested with comprehensive verification
- All JS in one IIFE to avoid scope issues
- Global error handlers show errors on screen for debugging
- Strict DOM ready check before setting up listeners
- 5 themes (dark, light, dracula, nord, catppuccin) with data-theme attribute
- 42/42 verification tests pass

### Session 10 (latest): M1.1 — Record split (Delegation v2 + SubAgentRun + UI v1 bridge)
- 5-step refactor per `docs/M1_1_PLAN.md`:
  1. Delegation v2 fields + v1→v2 migration (`SCHEMA_VERSION=2`,
     `Manifest` TypedDict, `_migrate_v1_to_v2` helper)
  2. Per-project disk persistence via `PerProjectDelegationStores`
     (`{project}/.sweave/delegations.json`, atomic write-through via
     `runtime.locking.atomic_write_json_sync`, lazy per-project loading,
     corruption recovery)
  3. `SubAgentRun` ephemeral type (`runtime/subagent_store.py`,
     per-process, in-memory, FIFO-capped at 500, R2's `/investigate`
     will consume it)
  4. API filters on `/api/delegations` (`?project_name=&status=&parent_task_id=`),
     v2 task accepts `parent_task_id` + `manifest` passthrough,
     `SubAgentRun` endpoints (`POST/GET/finish`), UI v1 compat bridge
     writes a `ChildSession` carrying `delegation_id` on submit
  5. Gates + docs (this session)
- `ChildSession.delegation_id` field added; `from_dict` reads it with
  `.get()` so pre-M1.1 JSON files load with `delegation_id=None` (the
  UI v1 render path treats None as legacy entry)
- JobRunner now holds `PerProjectDelegationStores` + a
  `project_dir_resolver` callback (so it stays domain-agnostic; the
  AppState supplies the closure over `project_manager`)
- 122/122 pytest (was 80 after M1.0; +42 across M1.1: 10 schema + 9
  JobRunner + 16 SubAgentRun + 14 step 4)
- 13/13 run.py --check, 40/40 test_full, 8/8 test_browser, ALL GREEN
  test_agents_loader
- 14 new commits on `master` across M1.0 + M1.1 (4 + 5 + 5)

### Session 11 (latest): M1.2 — Specialist store + CRUD + UI v1 agents bridge
- 5-step refactor per `docs/M1_2_PLAN.md` (plan itself amended in
  chat — Orchestrator / Specialist / SubAgent tier framing baked in
  + 7 audit amendments: A seed→role_ref boundary, B model.changed
  shape, C new event names, D .sweave subdir creation, E anchored
  path, F override log no-active-project case, G role_ref as
  optional hint not hard binding):
  1. `Specialist` + `GlobalSpecialistStore` (`~/.sweave/agents.yaml`,
     home-anchored — kills the CWD-relative gotcha) + `ProjectSpecialistStore`
     (`{project}/.sweave/agents.json`, creates `.sweave` subdir) +
     `SpecialistResolver` (project→global→seed, orchestrator
     auto-seed, name validation, seed read-only view).
  2. Legacy import: anchored `agents.yaml` becomes the source of
     truth; `AppState.dynamic_agents` is now a derived view for the
     legacy router until R4. Model precedence chain in
     `DelegateTaskTool._resolve_model` (4 levels: task_override >
     specialist.current_model > role_ref hint > legacy).
  3. `/api/specialists` CRUD + `PUT /{name}/model` (emits the new
     `model.changed {name, model, scope}` shape) + `specialist.*`
     events. Override log at `{project}/.sweave/override_log.jsonl`
     (global fallback `~/.sweave/override_log.jsonl`) — appended
     when a v2 task carries an explicit `agent` that differs from
     the router decision (R6 dispatch gold labels).
  4. `/api/agents` bridge (test-first: tests fail with the dict shape
     first, then the fix). Array shape `{builtin, global, dynamic}`
     + description-overwrite bug fixed (PUT now patches `description`
     and `system_prompt` independently). Orchestrator name 409 on
     create/delete. New + legacy event names both emitted.
  5. Docs + this session.
- 207/207 pytest (was 122 after M1.1; +85: 33 specialist store + 13
  model precedence + 23 specialists router + 16 agents bridge).
- 13/13 run.py --check, 40/40 test_full, 8/8 test_browser, ALL GREEN
  test_agents_loader.
- 5 new commits on `master` for M1.2 + 1 plan-amendment commit +
  the two CONTEXT / plan commits = 8 across this session.
- **Stale server caught + killed**: a leftover PID 7028 from the
  M1.1 audit was still bound to port 8100; killed before the
  final sweep so the post-M1.2 server loads cleanly. Server
  boots the new code; the v1.18 OpenCode harness fix (M1.0) and
  the per-message model field are still active; nothing was
  rolled back.

### Session 12 (latest): M1.3 — Shared serve + durable context
- 6-step refactor per `docs/M1_3_PLAN.md` (plan itself amended in
  chat — 7 audit amendments A–G: K-revised model_ref shape, drop dead
  parser branch, new event names, .sweave subdir creation, anchored
  agents.yaml path, override log fallback, role_ref as optional hint).
  Step 0 ran first as an empirical probe to ground the plan in real
  v2-protocol behavior:
  1. `ServeRunner` per (specialist, worktree). Lazy start, psutil
     orphan sweep on boot, idle TTL (default 30 min, config knob).
     `find_orphan_serves` / `sweep_orphan_serves` helpers in
     `runtime/serve_runner.py`; no-op when psutil isn't installed.
   2. `SpecialistRuntime` + `ModelRef` + session lifecycle:
      `_model_body` always emits `{providerID, modelID}` when known
      (K-revised); `_ensure_session` covers create / 404-recreate /
      reuse paths; worktree preamble injected on every message.
      Probe-amended: opencode persists sessions in
      `~/.local/share/opencode/opencode.db` (SQLite), so the stored
      `session_id` DOES survive opencode process restarts (the
      `opencode serve` is just the in-memory request handler). The
      404-recreate path covers the rare case where a session has
      been deleted (or the worktree path changed).
  3. `JobRunner` integration: new optional ctor args
     `specialist_runtime` + `specialist_factory`; when wired, the
     runtime path runs; otherwise legacy `delegate_tool.execute`.
     Bare `current_model` strings parse as `ModelRef(provider=None,
     ...)`; structured `provider/model` strings parse to the typed
     pair; the v2 body emits the structured shape.
  4. Turn timeout (15 min default) + review transition: success ->
     `review` (M1.4 promotes to `done`); failure (timeout, agent
     error) -> straight to `failed`. Trace records the timeout event
     for observability.
  5. Live gate (manual): `tests/test_m1_3_step5_live_gate.py` --
     skipped in this env because the opencode startup races the
     sweave boot (separate Popen). The probe docs are the manual
     proof for now.
   6. Docs: DESIGN §4 (Agent lifecycle ✅, OpenCode spawn path ✅,
      SpecialistRuntime row), §2.1 amendment (per-specialist serve
      runner; **opencode.db session persistence** so the stored
      `session_id` survives opencode process restarts), R1 M1.3 ✅.
- 269/269 pytest (was 207 after M1.2; +62: 17 serve_runner + 21
  model_ref + 12 specialist_runtime + 6 step3 integration + 6
  step4 timeout/review + tests fixed along the way).
- 13/13 run.py --check, 40/40 test_full, 8/8 test_browser, ALL GREEN
  test_agents_loader.
- 6 new commits on `master` for M1.3 + 2 plan/context commits = 8
  across this session.
- **Stale server caught + killed** (same gotcha as M1.2): a leftover
  process was bound to a test port; killed before final sweep so the
  new code loads cleanly.

### Session 2026-09-17/18: review backstop + UI fixes + wave/review plans

- **Review backstop** (`12656bb`): `ChatLoop._backstop_uncovered_reviews`
  runs on normal turn completion — uncovered `review_request` children
  get a reviewer delegation parented to the review TARGET (chain-rule
  validated, traced, never fails the turn). Pinned by
  `tests/test_review_backstop.py` (8 tests). Incident behind it:
  `Sweave-20260916-215042-3dba3a` closed with verbalized-but-never-
  dispatched reviewer need.
- **UI fixes** (`3923f4b`, regression fix `8a4515e`): per-tab session
  view (`/chat/:sessionId`, no cross-tab follow), session-query
  invalidation on `message.added` (remounts never rebuild from
  pre-turn history), lanes mount live-on-spawn / settled-on-final
  (`shouldShowLanes`, shared pure helper).
- **Incidents → GOTCHAS**: held-open waits die on client idle
  timeouts (poll, don't hold); cancel reads the store mid-run
  (bind-time `engine_session_id` persist); optimistic UI must mirror
  the server record model.
- **Plans of record for the next session(s)** (all user-locked):
  `docs/REVIEW_FEATURE_PLAN.md` (order: step 0 backstop live-verify
  → step 1 verdict display → step 3 diff-before-done → step 2 human
  request flow), `docs/WAVE_LOOP_PLAN.md` (1 + 2 + sponsored-fix,
  proof-not-claim, ping-pong fuse, spawn-round attribution).
  Field fossil: `Sweave-20260918-002816-34a49c` (synthesis-round
  defer accepted-but-never-joined; reviewer chat-parented, no
  verdict) — ran pre-restart, so the backstop's first live test
  (restart + probe turn + parentage check) is still open.
- **Rulings**: SPA stays (DESIGN R4 note); R6 training-fuel note
  (verdicts-as-labels, verifier stack) in DESIGN R6.
- **Rulings round 2 (2026-09-18, Q1–Q8, user-locked)** — detail in
  the plans; orchestrator owns execution order from here (Q8):
  Q1 badge = additive list-row summary; Q2 bundle = capped read
  endpoint over the existing off-record .diff file; Q3 fix_assignee
  = reviewer's WHO-does-the-fix call, assignee-only PATCH; Q4
  request = backstop-shaped child spawn (fix endpoint = wrong
  tool); Q5 fuse trips to escalation; Q6 waves trigger on blocking
  synthesis defers, sponsorship from records; Q7 spawn_round v14
  attribution; review-first, waves as own milestone. Delegated
  2026-09-18: backend track 19c7253f321b + frontend track
  075008f7179c (locked endpoint shapes in REVIEW plan).

### Session 2026-09-18/19: review-feature execution — stalled, handoff state (verified 2026-09-19)

Execution status against `docs/REVIEW_FEATURE_PLAN.md` after the
first delegated round + four fix attempts. NOTHING has landed for
this plan beyond what the 09-17/18 session built. Do not trust
"backend done" claims from the 09-18 dispatches — verified against
branches/traces, not the board:

- **Executed and on master** (from the earlier session, not the
  delegation round): fix-round lineage commit `bb0bd26` + backstop
  `12656bb` + `tests/test_review_backstop.py` +
  `tests/test_fix_lineage.py`. Step 0's live-verify probe turn and
  Steps 1–3 remain open.
- **Backend track (19c7253f321b → re-dispatched b4bd827b7207,
  branch `sweave/be46b2af/backend-specialist`)**: the worktree
  holds substantial uncommitted work for the four locked
  endpoints (list-row verdict summary / review-bundle read /
  assignee-only PATCH / request-review spawn), but the BRANCH has
  zero unique commits. Reviewer verdict `request_changes`
  (a75a73cc9dbc): (1) endpoint tests missing —
  `tests/test_review_feature_endpoints.py` never written, four
  fix attempts died trying (below); (2) resolver bug —
  `_project_dir_for_delegation` in the worktree copy still reads
  nonexistent `state.project_manager`, and the fix-round-2
  scratch copy (`C:\tmp\review_feature_ep.py`) reads equally
  nonexistent `state.project_dir_resolver` — NEITHER copy carries
  the correct singleton body; the recovery is `_effective_review_fix`'s
  inner pattern (`from sweave.projects import project_manager` →
  `get_project(rec.project_name)` → `.path`), ~6 lines, before
  anything is committed. Handoff rescue path: fix the resolver in
  the worktree, commit the worktree content onto the branch, run
  one fix round for the tests, then re-verdict. (Full detail in
  REVIEW_FEATURE_PLAN "Execution status (handoff)".)
- **Engine-ask keying gotcha**: fix round 1 wedged invisibly —
  `resolve_engine_permission` keys escalations to the bare
  delegation id, so no UI surface could see the pending ask
  (GOTCHAS §"Opencode harness & wire protocol", items 1–5; a
  deny/skip via `POST /api/delegations/{id}/answer` is the
  interim recovery).
- **Provider-400 pattern**: fix rounds 3 (muse-spark + xhigh) and
  4 (deepseek-v4.1-flash + max) died pre-work on Console Go 400s —
  GOTCHAS item 6. Bare-model pins ran full sessions the same days;
  `+variant` pins are the recurring death shape. Re-dispatch on a
  bare-model specialist or have the human re-pin first.
- **Frontend track (075008f7179c, branch
  `sweave/ab1bcc4b/reviewer-frontend`)**: zero unique commits
  (branch == master), corroborating the reviewer-frontend verdict
  "delivers none of the claimed work". The actual frontend work —
  if it exists — is uncommitted in the main tree (180+ dirty
  sweave-web/ files). Handoff rescue path: verify the dirt
  contains the feature (badge / Review tab / affordance / diff
  embed), commit to the branch, re-verdict; else re-run the track.
- **Waves (`docs/WAVE_LOOP_PLAN.md`)**: untouched by design (Q8:
  review-first). Still "decided + ruled, not yet planned"; open
  points (fuse threshold, sponsorship matching, test matrix)
  unchanged from the 09-18 record.

The current implementation is clean, working, and reliable. All reported bugs
have been fixed and verified.

### Resolved 2026-09-27: the UTF-16-LE history artifact (was "pending, free today")
- The blob is real and located: `177b6aba` = `docs/M1_8_PLAN.md`, 9,800 B, UTF-16-LE
  BOM, ~50% NULs — the **only** true one in 6,298 objects (a full
  `rev-list --objects --all` + `cat-file` scan; the other 13 "hits" are 8 tiny
  text files and 3 PNGs tripping the NUL heuristic). Introduced 2026-09-04
  (`1c71975` / `9cf6da9`), replaced 2026-09-05 (`813c4d7`).
- **The old note was wrong on its premise.** It said "nothing is pushed yet, so
  this is free today". `origin` (github.com/TheSphynxoid/Sweave) has
  `refs/heads/master` = `f375c10` (479 commits; local master is 47 ahead) and
  `9cf6da9` is its ancestor, so the blob is **already pushed**. It is also in
  `backup/master` (local bare mirror at `C:/Users/user/sweave-backup.git`).
  Purging it now = rewriting 479 published commits + the backup remote, i.e. a
  force-push. The old commit id in the note (`64b013`) does not exist; the real
  ones are `64bd013` (backup-side) and `9cf6da9` (origin-side).
- **RULED 2026-09-27 (user, "mark it for a future fresh-history cut"): the
  artifact STAYS; it is purged at the fresh-history cut, not before.** So this
  is a *deferred obligation with a named trigger*, not a pending chore:
  - **Trigger**: the fresh-history cut (R5 packaging / the first public cut).
    That cut rewrites history anyway, so the purge is free there and expensive
    everywhere else. Until then: **no history rewriting, no force-push** —
    `origin` and `backup` are not to be touched.
  - **Carry-forward**: whoever performs the cut should not filter this one
    blob — a fresh history (or `git checkout --orphan` + a single root commit)
    drops every pre-cut blob by construction. Filtering just this path is the
    *expensive* way to reach the same end state.
  - The scan that located it is worth re-running at cut time only if the cut
    keeps history (a filter pass), not if it starts fresh.

### Known issues (2026-09-27: the whole "transient blockers" list is CLOSED)
- **Was: "6 failures in provider-stub tests returning 501 + theme/diff Vitest
  failures".** All six were real defects, none of them what the labels said, and
  all are fixed (gates: 1,526 pytest green, 504/504 Vitest exit 0, 14/14
  `run.py --check`, `npm run build` green, **ruff 0**):
  1. *Provider "501" (2 tests)* — a **test-stub** bug, not a provider bug. The
     sidecar-facing stubs read the request body only on the matched path; the
     unmatched-path 404 left the body in the socket, so the NEXT keep-alive
     request parsed as `{"model":...}POST` → `Unsupported method` 501. Fixed in
     `test_engine_{go_provider,zen_provider,messages,responses,tool_failure}.py`
     by draining unconditionally in `do_POST`. Found by reproducing it OUTSIDE
     pytest (a messages-flavor turn followed by a chat-flavor turn in one
     sidecar), then instrumenting every HTTP method — the method name only
     appears in the 500-char error slice, which cuts it off.
  2. *Theme inline pin* — **Windows-only**: `index.html` checks out CRLF
     (`core.autocrlf=true`, no `.gitattributes`) and the test regex hardcoded
     `};` + `\n`. Now `\r?\n`. (This one failure failed 3 Python gate tests,
     since each shells `npm test` and asserts exit 0.)
  3. *Vitest exit 1 with 504/504 green* — `@pierre/diffs` calls
     `CSSStyleSheet.replaceSync` + `shadowRoot.adoptedStyleSheets`, absent in
     jsdom 24; the unhandled error failed the run. Shimmed in
     `sweave-web/src/test/setup.ts` beside the ResizeObserver shim.
  4. *`test_chat_surface_files_present`* — pinned `pages/chat/SessionPicker.tsx`,
     deleted **by design** in `9e52fb9` ("tree owns sessions"). Pin now follows
     the owner (`components/ProjectSessionTree.tsx`).
- **Found by the ruff sweep, and real (not style):**
  - `sweave/web/routers/delegations.py` — the USAGE_LEDGER price fold read
    `record` ~10 lines BEFORE the record lookup, so `record` was unbound, the
    NameError was swallowed by the pricing-never-fails `except`, and
    `price.model` silently degraded to `""` on **every** delegation detail.
    Reordered + pinned by
    `test_detail_price_fold_reads_the_record_model` (verified it fails on the
    pre-fix file via `git stash`).
  - `sweave/config/manager.py` — **two** `resolve_model` definitions in
    `ConfigManager` (line 559 dead, line 882 live with `project_dir`); the
    second silently won. Dead one deleted.
  - `sweave/runtime/specialist_store.py` — `__all__` exported
    `resolve_orchestrator`, which is a *method*, not a module symbol, so
    `import *` from that module would raise. Removed.
  - Latent `NameError`s in annotations (harmless only because every file has
    `from __future__ import annotations`): `DelegationManager`, `Message`,
    `Path` ×3, `Any` ×4, `ConfigManager`. All now importable, plus one genuine
    **syntax error** in a string annotation
    (`on_tool: "Callable[[dict[str], Any]], Any] | None"` — mismatched brackets).
- **`mypy` is still not installed** and `[tool.mypy] strict = true` is therefore
  unenforced; that is the one tooling gap left.
- **Flaky test**: `tests/test_m1_3_step3_job_runner_integration.py::
  test_job_runner_runtime_path_legacy_model_string` fails ~1-in-N full-suite
  runs, passes in isolation (order-dependent, shared-state leakage suspected).
  Did NOT reproduce in the 2026-09-27 full runs. If you see exactly this test
  red in a full run: rerun isolated before diagnosing product code.

### Open work found during the cleanup (2026-09-27)
- **`.worktrees/be46b2af-backend-specialist` holds 323 unlanded lines** of
  REVIEW_FEATURE step 1 (the Q1 verdict-summary list-row projection
  `_fold_verdict_summary` + friends in `sweave/web/routers/delegations.py`).
  Master has **none** of it: `verdict_decision` appears nowhere on master, and
  `tests/test_review_feature_endpoints.py` was never written. The worktree's
  8 untracked frontend files are byte-identical to master (that work landed via
  another route), so the 25 dirty paths are a stale draft of shipped work except
  this backend slice. **User ruling: keep it, do not delete** — it is the only
  copy. It is the live start of `docs/REVIEW_FEATURE_PLAN.md` step 1, which is
  otherwise marked as not-done.
- **`sweave-web/src/pages/chat/reducer.ts` is a fossil pair**: its only importer
  is its own test (`src/pages/__tests__/chat.reducer.test.ts`); the live chat
  runtime is `src/lib/chat/runtime.ts`. Flagged, not touched.

### De-slopification pass (2026-10-09) — audit + classification; fixes deferred where blocked

Plan: `docs/DESLOP_PLAN.md` (self-deleting when done — ruling 2026-10-09: a plan
documenting a cleanup is itself slop once the cleanup lands). Scope B: dead code +
swallow triage. Sequencing ruling: **only committed files** — the uncommitted
security pass (2026-10-02) was never touched by this pass, and its commit is
still pending (user's/executor's call).

**Landed** (gates: 1,722 pytest, 504/504 Vitest, production build, ruff 0):
- 7 dead Python defs deleted (zero-ref verified incl. tests; no `__all__`
  fallback): `_first_str` + `_capped_ks` (`chat/tools.py`), `_explicit_env_key`
  (`credentials.py`), `_int` (`stats/ledger.py`), `ChildSessionCreate`
  (`api/projects.py`), `archive_group_entry` (`delegation_archive.py` —
  superseded by `archive_group_entry_from_records`), `_list_opencode_user_ids_raw`
  (`specialist_runtime.py` — a leftover "audit helper"). Two docstrings actively
  claimed consumers that don't exist ("used by tests + the activate-project
  endpoint", "used at activation time") — the aspirational-comment slop family.
- Dead UI deleted: `MessageList.tsx` (whole component, zero refs anywhere),
  `fmtCostShort`, `applyCustomColorChange` (+ its two imports the build gate
  caught orphaned), `TooltipPrimitive`, `WSEventName`, `ModelConfig`,
  `generateId` + `debounce` (misplaced in `utils/cn.ts`).

**Skipped — dead but blocked by sequencing:**
- `sweave-engine/src/retry.js` `isRetryableStatus` — `retry.js` carries
  uncommitted engine changes. Delete after the security pass commits.

**Fossil pairs found (same family as `reducer.ts` above; flagged, not touched):**
- `sweave-web/src/components/ProjectSwitcher.tsx` — superseded by the R4.4
  `ProjectSessionTree` consolidation (`Sidebar.tsx:156` mounts the tree; the
  switcher's `project-switcher-toggle` testid renders nowhere live). Kept alive
  only by `foundation-nav.spec.ts` e2e pins + its own tests. Deleting it needs
  e2e testid surgery and there is no chromium binary locally to verify.
- `sweave-web/src/components/SessionTree.tsx` — same consolidation: only
  `ProjectSessionTree` is mounted; `SessionTree` is referenced only by
  `SessionDeleteConfirm.test.tsx` + the e2e `session-tree*` pins.
- These two are a **UI-consistency question, not slop to delete silently**: the
  e2e spec (R4.1-era) asserts dropdown testids the consolidation replaced with
  project rows (`project-row-*`). Either the e2e spec is stale (update it to the
  tree's testids) or the switcher UI is genuinely gone from the shell. Needs a
  machine that can run e2e. **Amendment to the de-slop plan (step 2 narrowed,
  justified above).**

**Swallow triage — classification only** (77 sites: specialist_runtime 29,
job_runner 25, chat/loop 23). Fixes are a non-goal of this pass — they land in
files the uncommitted security pass touched:
- **Intentional (66):** (a) 54 trace/observability-append swallows — documented
  policy, observability never fails a turn. Structural note: the same
  best-effort `_trace` closure is defined 4× locally in `specialist_runtime.py`
  (~310/323/353/893) instead of one owner — consolidation opportunity, not a
  defect. (b) 4 cleanup/kill backstops (`raw_cm.__aexit__` ×2, coalescer flush,
  `kill_parent_turn`) — correctly best-effort. (c) 1 properly-narrowed swallow
  (`RuntimeError` for the turn-age suffix) — the only one that narrows its
  except type. (d) 7 binding/persistence swallows — documented best-effort
  family ("binding persistence never fails a turn"); two have real
  observability gaps: `specialist_runtime.py:1502` (a failed
  engine_session_id bind at the send path is invisible — no trace) and
  `job_runner.py:1911` (a failed `store.update` leaves the persisted record
  without `worktree_owned` silently).
- **Defect-adjacent (7):** config-read swallows (`job_runner.py:465/499/504/515`,
  `chat/loop.py:1563/1569/1574`) — a malformed config silently falls back to
  DEFAULTS for turn timeout/retries/harness; a typo in `config.yaml` invisibly
  changes turn behavior. Fix after the security pass commits: keep the
  fallback, log a warning.
- ✅ **Change-log Step 3b SHIPPED (2026-11-22)**: undo/redo over the log
  (`ChangeLogBackend`, phase-selected), raw capture (ruling 7 — a normalized
  capture rewrote LF/mixed files as CRLF on restore), the real index recorded
  (ruling 6), child worktrees in the log, per-worktree readiness. No project
  is in Phase B. Step 4 next. Close: `docs/SESSION_CHANGE_LOG_PLAN.md`
  "Step 3b close". Pytest 1874.
- ✅ **Change-log Step 4 (2026-11-22): SHIPPED, live gate ALL PASS** —
  backfill (`ChangeLog.import_snapshot`), the operator `sweave changes
  <project>` (dry run / `--flip` / `--unflip [--accept-loss]` / `--gc
  [--apply]`, `workspace/authority.py`), log GC. Fixed on the way: the
  sidecar's CRLF `alternates` (broken since Step 1, masked by env vars) and
  readiness refusing every chat-only session. Read-only dry run on the real
  projects: all ready, 0 snapshots to backfill. Live gate
  (`scripts/change_log_step4_live.py`, user-authorized free model): ALL PASS
  on `opencode-go/beam-free` -- real Direct turns, undo/redo across a flip
  (pre- and post-flip turns), byte-exact, flip-back names its loss. Three
  other free models were refused upstream first; one more defect was fixed
  on the way (a redo capture counted as a flip-back loss). No real project
  is flipped; `auto_flip` waits on Phase B through ordinary use. Pytest 1908.
  Close: plan "Step 4 close".
- ✅ **Fixed 2026-11-22: a server adopted another live server's engine sidecar**
  (found and fixed the same day). Now the tracking file holds one slot per
  callback URL (`api_url`, the owner of "who answers this sidecar"), and the
  sweep adopts only its own slot; a dead owner's sidecar is reaped, never
  adopted; a legacy flat entry is never adopted from a live owner
  (`tests/test_engine_sidecar_callback.py`). Before the fix:
  `sweep_stale_sidecar` (`sweave/harness/engine.py`) adopted any healthy sidecar in `~/.sweave/engine-sidecar.json`, "a concurrent live
  server's" included -- but the sidecar's callback URL is fixed at spawn from
  its parent's `SWEAVE_API_URL`. Two servers on one home dir: the second
  one's `defer` / `ask_human` / escalations / permission asks go to the
  first server (seen live: `defer` -> 404 "parent delegation not found").
  A running server picks the fix up on restart. Pytest 1916.
- 🔧 **Concurrent tool calls + blocking defer: Steps 1-3 shipped
  (2026-11-23)** (`docs/CONCURRENT_TOOLS_PLAN.md`). Live finding: an engine
  orchestrator polled `delegations.json` because `blocking` meant two things. Rulings:
  a joined `defer` returns the child's result in-turn; no defer-specific
  output cap; parallelism via concurrent execution of a step's calls (the
  batched-tool-calls feature); then remedy-carrying error strings and a
  shipped `sweave-harness` skill; question tool v2 (multi-select, option
  descriptions, card rebuilt on `QuestionPrompt`). Forks ruled 2026-11-22;
  writes ordered per worktree, not per tool. **Step 3 behavior change:** on
  the engine path a joined `defer` (`blocking` true resolved at submit)
  waits inside its call (bounded by the turn's own `turn_timeout`,
  sliding while the child holds a pending escalation) and returns
  `done:`/`failed:` with the child's result as the tool result;
  `timeout:` at the deadline; fire-and-forget and the opencode/MCP path
  keep `queued:` + the follow-up synthesis turn, which now names
  delivered-in-turn children (`delivered_in_turn_note`) instead of
  reading an empty Child Results section as a stall. Contract text is
  keyed on the result everywhere (skill, prompt, tool descriptions).
- ⏸ **Review feature: open, owed a re-plan** (`docs/REVIEW_FEATURE_PLAN.md`,
  stalled 2026-09-18/19). Built for real gaps: verdicts are recorded and
  rendered nowhere, there is no human request-review flow, and the diff is
  not shown before Mark done. The best backend copy (three routes, the
  endpoint tests, the corrected project-dir resolver) is
  `docs/salvage/c022378-review-routes.patch`; its `delegations.py` hunks need
  a 3-way merge against today's router. Re-plan against current code before
  applying anything.
- **Becomes a defect at Phase B (4):** change-log/snapshot capture swallows
  (`chat/loop.py:3252/2088/2179/2238`) — harmless now (Phase A records-only,
  nothing reads the log), but once the readiness query reads the change log a
  silently-failed capture corrupts readiness. **Phase-B precondition: make
  capture failures visible before anything reads the change log.**
  *(2026-11-22, 3b.4: under Phase B the before boundary is now the turn's
  guard — a failed capture refuses the turn — and a failed after boundary is
  an explicit incomplete row. The Phase A passenger swallows stand until
  Step 4.)*

### Where M1 stands next (post-M1.3, rulings locked 2026-08-30) — SUPERSEDED
- ~~**Next plan of record**: `docs/M1_4_5_PLAN.md`~~ — **stale as of 2026-09-27.**
  M1.4/1.5 are done and folded; every track since has been a named plan of
  record. The live pointer is the **Current State** list at the top of this
  file (line ~51), not this block. Kept for history only.

---

## Critical Lessons Learned

1. **ALWAYS check if your main container needs to be unhidden** - If it starts with `display: none` or `hidden` class, something must explicitly remove that.

2. **Test with actual user perspective** - Just because the server returns 200 doesn't mean the UI is visible.

3. **Use global error handlers** - They're invaluable for debugging.

4. **Strict DOM ready check** - `document.readyState === 'loading'` check before setting up listeners.

5. **Single source of truth for tab switching** - One function, called from multiple places.

6. **Backend-driven file browser** - Don't rely on browser File System Access API; use your own backend endpoints.

7. **Comprehensive test scripts** - Have a test that verifies every element is present and every API endpoint works.