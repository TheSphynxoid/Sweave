# AGENTS.md — Guide for AI agents working in this repo

Read this first. Then read `DESIGN.md` (architecture + roadmap) and `PROJECT_STATE.md`
(runtime state + build-session history). If facts conflict, code wins — then update docs.

## What this project is
Sweave: standalone Polly-style multi-agent orchestrator (see DESIGN.md §1). Python 3.11+,
FastAPI backend, React SPA (`sweave-web/`), OpenCode as first harness. Windows-first.

## Ground rules
- **Never merge PRs, never `git merge`/`gh pr merge`** — that's the product's own rule;
  honor it when working on Sweave too.
- The repo had **zero commits** until 2026-08-29. Commit early, small, descriptive.
  Never amend a pushed commit.
- The UI is `sweave-web/` (Vite + React 18 + TS + Tailwind + Zustand + React Query); the
  v1 vanilla UI (`sweave/web/static/`) is retired (2026-09-05). Run
  `cd sweave-web && npm run build` after UI changes; `dist/` is served by the backend's
  SPA catch-all and is NOT committed (gitignored).
- Python style: ruff line-length 100, pydantic v2, `from __future__ import annotations`.
- New dependency? Check DESIGN.md §8 policy first: small, maintained, permissive license;
   no framework that owns the agent loop. Record every adoption in §8.

## Anti-confusion — binds every session (planning and execution)

The most expensive defect in this repo is not a bug; it is a **question framed
wrong and discovered three steps later**. Both recent tracks started that way,
so this is a gate, not advice. Three families, because they fail differently
and a reader in "just fix this test" mode must still see the one that applies
to them.

### A. Framing errors

**A1. Misframing — name the question before the mechanism.** Before adding
anything, write the question it answers and check the room first: git already
answers "what is this tree's state", the engine journal already answers "what
history did the provider see", the delegation record already answers "what work
ran". A hand-rolled copy of a primitive that is already sitting there is the
costliest mistake available here — the snapshot ledger's copy store, its byte
caps and its retention policy were all downstream of asking "how do we copy a
tree" instead of "how do we address one".

**A2. Referent drift — one word, one referent, carried in the record.** If a
noun carries two meanings in the same conversation, the *record or type* must
carry the distinction and the doc must define it once. Bounded on purpose: the
distinction lives in the artifact (a field, a type, a phase), not in every
mention of the word — applied literally to the whole vocabulary it would
rename half the codebase. All three of these were real defects here: `turn`
means the **finished** unit whatever ended it (not the running thing);
`accepted` means *a receipt exists, outcome unknown* (not "running"); `undo`
means the **conversation** rollback, which is not file restoration.

**A3. Unowned invariant — name the owner, or name the agreement.** Two places
able to answer one question is a coupling bug. Prefer one owner and make the
other a consumer. Where co-ownership is genuine (the orchestrator binding lives
on `Session` and is written through runtime callbacks; `delegation_id` appears
in a record, a trace filename and WS events), the rule is **one writer plus
named projections, with the agreement asserted in one place** — not a rule that
generates false violations, because a rule you violate on purpose is a rule you
stop reading. A fix that needs a "but only if X" branch is the smell. "X is
broken" is not a diagnosis: say which layer owns the invariant before touching
code.

**Required artifact (A).** A plan's *Starting point* names the **owner of each
invariant it touches**, not just the files. The planning audit (step 2) treats a
plan that does not as *stale-fix-now*; the execution audit (step 2) checks it
before running anything. **Fallback when there is no plan** — most confusion
happens in small unplanned edits, so the clause cannot live only in the plan: the
**commit message** states the question being answered and the owner of the
invariant it touches. This repo already reviews per commit, so the enforcement
point already exists.

### B. Mechanism judgements

**B1. Policy or mechanism?** A new cap, threshold, or budget means someone is
tuning something that may not deserve to exist. Ask that first. The test: a cap
whose *only* job is keeping a cost under a limit the substrate would never have
hit is evidence that the mechanism is wrong, not that the cap is too loose.

**B2. Defaults, not constraints -- for policy only.** (User-locked 2026-11-22.)
A *policy* (who triggers something, when, how long data is kept, what is on
by default) ships as an **evidenced default** that stays overridable: state
the evidence that picked it and the evidence that would change it, and leave
the knob. "Educated, not preference": a default with no stated evidence is a
preference wearing a default's clothes. An *invariant* (no undo without a
restorable record, refuse rather than repair, one writer per slot) is a
**constraint** and gets no knob -- an invariant made optional at one consumer
is how the engine permission cross-talk shipped (`1ce8671`). Classify with B1
first: mechanisms carry invariants; policies carry defaults.

### C. Evidence

**C1. Read the evidence before naming a culprit.** A slow, bimodal test is a
real call, not the machine — one was carried as a "pre-existing flake" until
`--durations` plus the test's own trace timestamps showed an unfaked HTTP
request; the same session then nearly shipped a second one under the same
excuse. Cheap falsifying test first, theory second: the environment is the
comfortable explanation, so earn it rather than reaching for it.

### Appendix — how these were attacked

An adversarial pass on this section (2026-09-27) found four holes. They are
listed so a later session re-attacks cheaply instead of re-deriving, and so the
clause's known limits stay visible rather than being rediscovered expensively.

| Attack | Verdict | What it changed |
|---|---|---|
| The required artifact lives in a *plan*, but most confusion happens in small unplanned edits with no plan. | broke it | commit-message fallback (A) |
| "Name the owner" is unsatisfiable — some invariants are genuinely co-owned. | broke it | asserted co-ownership: one writer, named projections (A3) |
| "One word, one referent" applied literally would rename the whole vocabulary. | broke it | bounded to the record, not the prose (A2) |
| The section bundled framing, mechanism and evidence under one heading, so a reader in "just fix this test" mode would skip the family that applied to them. | broke it, and predicted a recurrence | three labelled families (A/B/C) |

What held: A1's check-the-room list. It is concrete, the three systems it names
are real, and it is the rule that would have caught the copy-store mistake on
day one.

## Dogfooding — the standing method (user-locked 2026-11-23)

Plan steps are built by Sweave itself until it can reliably fix,
operate and extend itself (DESIGN.md §1). Per step:
- An isolated server (its own working copy and home folder, so the
  user's server, `~/.sweave` and `config.yaml`/`models.yaml` are never
  touched), a fresh branch and Sweave project for the step, and the
  orchestrator given a brief written as a user would write it.
- The operator watches without steering, then verifies the result
  (re-runs the gates, reads the diff, weighs the reviewer's verdict)
  and brings it to master by cherry-pick (never `git merge`).
- Every run is measured against the previous ones (steps, tokens,
  cache share, time, `bash` share, human stops) and its findings land
  in the active plan's follow-up section before the next run. Watch and
  measure with `scripts/watch_run.py --session <id> --base <url> --home
  <server home>` (it reads `GET /api/stats/watch`, prints only changes
  worth acting on, and ends with the plan's Measurement rows), not with
  hand-parsed traces.

## How we plan — planning session method

The planning session's job is to **produce and keep current the plan of record**
(`docs/M{X}_PLAN.md`) for the *next* execution session — while execution happens
in parallel elsewhere. Planning sessions do not implement.

**Steps** (the loop; one round per user check-in):
1. **Re-read reality first.** `git log`/`git status` (execution may have advanced
   under you), run the gates (`pytest`, smoke, UI), and spot-check what the
   executor's docs claim. Trust is earned per claim: test counts, probe results,
   and "done" markers are verified, not assumed.
2. **Consistency audit.** Reconcile plans, `DESIGN.md`, `PROJECT_STATE.md`, and
   `AGENTS.md` against the code. Classify findings: *accurate* / *stale-fix-now* /
   *amend-plan* / *ask-user*. Fix stale cross-refs immediately (small commit);
   never let the context docs contradict the code for a full round. A plan whose
   *Starting point* does not name the owner of each invariant it touches is
   *stale-fix-now* (see the anti-confusion clause above).
3. **Report the state** to the user compactly: what landed, what drifted, what
   you verified, what contradicts what.
4. **Discuss forks with the user, get rulings.** Present options as tables with
   trade-offs and a recommendation. Rulings are user-locked, dated, and written
   into the plan + `DESIGN.md` (not just chat). Questions of principle (merge
   policy, promotion policy, LLM-context ownership) always go to the user.
5. **Detail the next step** into `docs/M{X}_PLAN.md`: *Starting point* (what
   exists now — re-verify against code, not against older plan bullets, and name
   the **owner of each invariant the step touches**), *goal state*, numbered steps
   with estimates and done-gates, *explicit non-goals*, *risks*. A plan re-scopes
   against what previous milestones actually built; stale assumptions are the
   planner's failure, not the executor's.
6. **Absorb executor amendments.** Execution sessions may amend plans with
   justification (their right, per the execution method). The planning session
   audits each amendment for consistency, reconciles the context docs if the
   amendment changed architecture, and treats a well-argued deviation as design
   progress — the converged plan is better than the original plan.
7. **Update shared context before stopping**: rulings, known issues (e.g. flaky
   tests), and the next plan's location surfaced in `PROJECT_STATE.md`; new
   adoptions in `DESIGN.md` §8; new gotchas in `docs/GOTCHAS.md`. Everything
   committed — the next session must be able to pick up losslessly from the
   repo alone.

**The loop per round**: state → consistency → discuss → confirm → detail →
commit. If a round finds nothing to plan, say so — don't invent work.

**The planning audit targets execution, not its own design.** When the planner
audits, it asks: did the executor stick to the plan? Were deviations justified
and recorded as plan amendments? Do the gate counts / test counts / "done"
markers match what the executor claimed? Did the design hold? The planner
does *not* re-derive the plan's design decisions — that's already locked in
the plan + rulings. The planner audits *execution against the plan*.

## How we work — execution session method

The execution session's job is to **execute** a milestone plan that was agreed
in a separate planning session. The plan lives at `docs/M1_N_PLAN.md` (or
equivalent); the execution session reads it, refines it through discussion when
details are ambiguous, and ships the step commits.

**The execution session does NOT write the plan.** If the plan is missing,
incomplete, or wrong, surface that to the user; don't try to be the planner.
The planning session's method is the section above.

**Steps**:
1. **Read the prior state** (plan + `DESIGN.md` + `PROJECT_STATE.md` +
   `docs/GOTCHAS.md` + the prior plan's commit log + the relevant code). The plan's
   "Starting point" section tells you what to read.
2. **Check the plan for coherence and consistency against current state.**
   Run a consistency audit before executing: verify the "starting point"
   still holds — including that it names the **owner of each invariant the
   step touches**, and that you can name it too (anti-confusion clause
   above); the rulings still hold; the file paths and module names
   still match; the test counts in the gate still match; the explicit
   non-goals still hold. Classify every finding as *accurate* /
   *amend-plan* / *ask-user* and report with file:line evidence. If
   anything is inconsistent, surface the discrepancy to the user before
   executing. Don't silently execute against a stale plan.
3. **Confirm the plan's design with the user; ask for clarification on details.**
   The plan is a living document — refine it through discussion when details
   are ambiguous and the planning session didn't cover something. The execution
   session refines; it doesn't redesign the milestone's architecture.
   If execution justifies a deviation from the plan, **amend the plan**
   (user-locked: "if you deviated from the plan, and you can justify it,
   then amend the plan") — document the deviation in the plan's own
   amendment/deviation section, and keep it to one per milestone where
   possible.
4. **Execute the steps in order, with the agreed refinements.** Each step has
   its own commit, named for the step (e.g. "M1.7 step 1: ..."). Tests first
   when the plan calls for it. Run the step's gate (tests + run.py + test_full
   + live check when applicable) before moving to the next step. If a step's
   gate fails, fix it before moving on. If a step requires a user decision,
   ask; don't assume.
5. **Update the docs at the end.** `DESIGN.md` (§4 component status, R1 bullet,
   §2.1 notes if the plan changed the architecture). `PROJECT_STATE.md`
   (M-number progress + rulings + post-execution summary). `docs/GOTCHAS.md`
   (new gotchas, grouped by branch, for things that bit during execution).
   The plan file itself: bump the "Status" header from "planned" to "done"
   with the date and a one-line summary; add a final "Execution summary"
   section if the plan grew significantly during execution.
   **Bump the part versions** the work touched (backend / engine / web)
   with `scripts/bump_versions.py` — minor for a finished milestone, new
   endpoint/tool or behaviour change, patch for fixes — then tag the bump
   commit `<part>-vX.Y.Z` (the script's `--tag` tags HEAD, so tag after
   committing). The parts sat at their 2026-09-20 numbers for two months
   because this step lived only in DESIGN.md.
6. **Stop and report.** Final state: which steps landed, which (if any) were
   deferred, what the test count is, what the live gate showed, what gotchas
   landed. Wait for the user's next instruction.

**The execution audit targets the plan, not the plan's design.** When the
executor audits in step 2, it asks: does the *starting point* still hold
against the code? Do the rulings still bind? Do the file paths and module
names still match? Do the test counts in the gate still match? Do the
explicit non-goals still hold? The executor does *not* re-derive the plan's
design decisions (e.g. "should chat turns auto-done?" — the planner already
ruled) and does *not* re-audit the executor's previous execution (that's the
planner's job in the next round). If the audit finds design-level issues
the planner didn't consider, surface them as *ask-user*, not as executor
amendments.

## Key files
| Path | What |
|---|---|
| `sweave/web/server.py` | FastAPI app, 40+ routes, SPA serving |
| `sweave-web/src/` | React UI (wave-1, R4): pages, components, contexts; build output `dist/` served by the backend |
| `sweave/tools/__init__.py` | DelegateTaskTool (task→worktree→spawn), RouteTaskTool, MemoryTool |
| `sweave/harness/{base,opencode,engine,detect}.py` | AgentSpec/AgentProcess protocol; OpenCode impl; native-engine adapter (opt-in, never default until step 4) |
| `sweave/engine/protocol.py` | Versioned engine↔orchestrator contract (v6; bumps are user-locked — read before extending; `serve.js` mirrors the version) |
| `sweave-engine/src/variants.js` | The engine's variant resolver: which names a model offers per transport and the request fields each sends; a name it cannot expand is refused before any provider call (`POST /variants` serves the offered list) |
| `sweave/models_ref.py` | The one reader of legacy `provider/model+variant` strings (`parse_model_string`, `ref_from_api`, `qualified`); a variant is stored as its own field, never a `+` |
| `sweave-engine/src/` | Zero-dep Node sidecar: serve/loop/tools/sweave/sessions/providers |
| `sweave/chat/context.py` | build_context(): AGENTS.md chain + skill index + section budget + context.built audit |
| `sweave/workspace/manager.py` | git worktrees `.worktrees/{task_id}/{agent}` + PR |
| `sweave/workspace/snapshots.py` | Lossless Git/worktree snapshot ledger, restore/remove, fingerprint guards (session lifecycle plan) |
| `sweave/workspace/changes.py` | Per-session change log: `SessionChange`, per-project sidecar store with alternates, persisted shadow index, readiness query + phase switch (change-log Step 1; **Phase A = records only, nothing reads it yet**) |
| `sweave/workspace/transaction.py` | `RollbackTransaction` — the undo transaction half (intent, cursor, resume) + the `WorktreeBackend` seam Phase A/B selects between; relocated out of `chat/loop.py` in Step 3a |
| `sweave/projects.py` + `sweave/api/projects.py` | Project/Session/ChildSession model + endpoints |
| `sweave/config/` | pydantic schemas, ConfigManager (hot reload) |
| `sweave/memory/backends.py` | hindsight embedded/docker/cloud |
| `sweave/runtime/` | delegation store (schema-versioned), JobRunner, SpecialistRuntime (sessions, per-turn prompts), ServeRunner (per-specialist serve), specialist store, escalation store, trace logs |
| `sweave/runtime/handoff.py` | HandoffService: session handoff + report (one owner; routes in `web/routers/handoffs.py`, tools in `mcp/` and `sweave-engine/src/sweave.js`) |
| `sweave/chat/loop.py` | ChatLoop: chat-turn delegations, transcript composition (M1.7), synthesis, streaming coalescer |
| `sweave/chat/envelope.py` | Per-turn execution envelope + context-epoch fingerprint (`context_epoch`, `build_turn_envelope`, `envelope_facts`) — read before touching turn resolution |
| `sweave/chat/attribution.py` | `TurnAttributor`: tool-stream → `attributed_paths` (a *belief*; `bash` is the measured blind spot, reconciliation is the authority) |
| `sweave/mcp/` | MCP server exposing `defer` + `list_specialists` + `ask_human` (blocking Q) + `escalate` (specialist notice); native `question` denied on both managed agents |
| `sweave/agents/*/config.yaml` | Omnigent-spec seed agents — LIVE via `sweave/agents/loader.py` (M0); FALLBACK_PROMPTS in tools/ for gaps |

## Gotchas — read before touching an area
Full text lives in **`docs/GOTCHAS.md`**, grouped by branch. When a trigger fires,
read that whole group first.

| If you're about to... | Read group |
|---|---|
| start/stop/restart the server, or config edits aren't applying | Server ops |
| touch `sweave/harness/` or mock the opencode v2 wire | Opencode harness & wire protocol |
| add a test that drives `SpecialistRuntime.run` end-to-end | Vitest: a green suite that exits 1 (holds the runtime-test items; there is no "Writing runtime tests" heading) |
| touch the snapshot ledger, worktree undo/redo, or the change log | Session lifecycle and worktree snapshots |
| touch the MCP surface (`sweave/mcp/`, `/api/mcp/specialists`, per-project opencode.json) | MCP surface |
| touch session handoff (`runtime/handoff.py`, `hand_off` / `report_back`, the what's-new report block) | Session handoff |
| add a field to a Delegation or Session record | Delegation & Session schema |
| wire a new orchestrator surface or add a new engine | Lifecycle & engine contracts |
| change rerun / edit-and-resend, or what a superseded turn means | Rerun / edit-and-resend: record vs context |
| construct a path for `agents.yaml` / home-anchored config | Paths & config |
| touch the chat Thread / assistant-ui primitives / ThreadMessageLike projection | assistant-ui 0.15 primitives |
| bulk-edit UTF-8 source files (string replaces, encodings) | sweave-web UI (last item) |
| add a global-side-effect provider in sweave-web (WS, EventSource, long-poll) | sweave-web UI |
| run on Linux / the remote box, or add a test that spawns a subprocess | Linux and the remote box |
| touch the engine's provider mapping (reasoning replay, Sweave tool names, provider headers, variants) | Engine provider wire |
| touch the spend meter/gate, pricing bases, or add a test that writes config through a server route | Spend limits |

## Doc-editing discipline (binds every session)
- **Re-read shared docs from disk immediately before every edit** — never edit from a
  buffer read earlier in the session (two live incidents 2026-09-04: a stale-buffer save
  clobbered both method sections, and the M1.8 plan got re-saved with mojibake). After
  editing, `git status` the file: an unexpected ` M` on a file you didn't touch =
  someone else's write landed. Recovery is always `git show <commit>:<path>` —
  committed blobs are immutable truth; the working tree is negotiable.
- **Never pipe file content through PowerShell redirection** (`>` / `Out-File`) — it
  writes UTF-16 LE with BOM and cp1252 round-trips destroy multi-byte chars (→ U+FFFD).
  Write bytes with `python -c` (binary mode) or let git do it. If a read tool calls a
  text file "binary", probe bytes first (BOM `ff fe` / NUL count / U+FFFD) and check
  whether HEAD's blob differs from the working tree before diagnosing content.

## Running & testing
```bash
python start_server.py 8100 127.0.0.1   # from repo root; logs web.log / web_err.log
python stop_server.py                   # ditto
python run.py --check                   # 16 endpoint tests, throwaway home + free port (SPA mounted from sweave-web/dist)
cd sweave-web && npm test                # vitest unit suite (569 tests / 66 files, 2026-11-28)
cd sweave-web && npm run test:e2e        # Playwright e2e (CI gate; needs chromium binary)
python -m pytest tests -n auto -q        # default: unit + integration, parallel (~2170 tests; ~40s on the box)
python -m pytest tests -n auto -m unit   # fast tier only (~1213 tests, ~35s)
python -m pytest tests -n auto -m web    # the 13 npm-shelling tests the default skips
cd sweave-engine && npm test             # engine node:test suite
ruff check .                             # 0 errors as of 2026-09-27 — keep it that way
```
`ruff` is not on the active interpreter's path: the binary lives at
`C:\Users\user\AppData\Local\Programs\Python\Python312\Scripts\ruff.exe` (the repo
runs Python 3.14). `mypy` is NOT installed, so `[tool.mypy] strict = true` is
unenforced — do not claim type-clean.

Test tiers (`tests/tiers.py`, stamped by `tests/conftest.py`): `unit` is the
default for any file; a file that spawns git, node, npm, a subprocess or the
sidecar goes in `INTEGRATION_FILES`; npm-shelling files go in `WEB_FILES`, which
the default run skips (`addopts` in `pyproject.toml`). The suite runs in parallel
under `pytest-xdist`, so a new test must not assert a wall-clock margin (use a
barrier or an injected clock) and must not race a real background job (see
`tests/jobs.py`). Single-file debugging: drop `-n auto`.

Two traps that make a green-looking gate lie, both written up in
`docs/GOTCHAS.md`: (1) an **unhandled** error fails `npm test` with exit 1 even
when every test passes, which fails the three Python tests that shell it; (2) a
provider stub that doesn't drain the request body corrupts the NEXT test on the
keep-alive connection (a phantom 501).
UI regression pattern: headless Edge via `playwright-core` (`channel: 'msedge'`), assert
`offsetParent` visibility (not just classList), capture console + pageerror. Write the
test before the fix; watch it fail; then fix.

## When you add a surface — the security register
`docs/SECURITY_PLAN.md` is the living list of security properties
Sweave must hold. Any new tool, route, provider, export or harness adds
or updates its rows **in the same change**, before it ships; a row is
✅ only with a pinned test.

## When you change the delegation contract
The shipped skill `sweave/skills/sweave-harness/SKILL.md` is what agents
read to use Sweave's tools. Any change to what `defer`, `ask_human`,
`escalate`, `hand_off`, `report_back` or `list_specialists` return or
mean (result prefixes, error strings and remedies, statuses, blocking
semantics) updates the skill **in the same commit**. The drift guard in
`tests/test_engine_context.py` checks the prefixes; extend it with any
new one.

## When you change the design
Update DESIGN.md roadmap/status table in the same change. Update PROJECT_STATE.md's
"Current State" when behavior (not just code) changes. Keep the component status table
honest: ✅ wired / ⚠️ stub / ❌ dead / 📐 planned.
