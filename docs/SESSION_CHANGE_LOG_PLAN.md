# Session change log: one record of what a session changed, and what undoes it

Status: **Steps 0-2 closed, Step 3a closed; Step 3b (apply over the log) is
next — detailed 2026-11-22 (four sub-steps, ~1.5 sessions; ruling 6 ruled (a)).**
Proposed by the user during the Step 4 close; supersedes ruling 22 of
`docs/SESSION_LIFECYCLE_PLAN.md` (§Failure policy). The probe ran and the
design survives it — see §Step 0 close for the measured table. The three
corrections it forced were put to the user and **ruled** (3a persist the index,
3c watcher off, 3d accept and declare the limits, 3e drop-and-count
unresolvable paths), so nothing from the probe is left open. Step 1 shipped
`changes.py` and the turn-end wiring; Step 2 shipped attribution and
reconciliation. All of it is Phase A — records are written and computed, and
**nothing reads them for a decision**, so no undo behaviour has changed and no
invariant owner has moved. Still open by choice: **ruling 5**, the copy-store
retirement *policy*, which Step 1 made possible rather than decided.

## Starting point (verified against the code 2026-09-27)

Re-verify these before Step 0; they are the surface the log replaces, not a
description of it.

### Invariant owners (required by the AGENTS.md anti-confusion clause)

Naming the files is not enough — these are the questions this track moves, and
each has exactly one owner. Where two places could answer today, the transfer
is part of the plan.

| Invariant | Owner after this plan | Today | Moves in |
|---|---|---|---|
| The authoritative state of a worktree at a turn boundary | the change log (`sweave/workspace/changes.py`) | `WorktreeSnapshotStore` copy store | Step 1 opens the handoff, Step 4 completes it per project (ruling 5) |
| Which paths a turn actually changed | the log's `attributed_paths`, reconciled against the tree diff | `metadata.tools` rows via `compact_tool_record` — a second, lossy projection of the same question | Step 2 (write), Step 5 (projection supersedes the capped rows) |
| What the provider was told (history projection) | the engine journal + `historyForRun` (`sweave-engine/src/sessions.js`) — **not ours** | same | never; the commit path only *asks* it to cut a pointer. This is the boundary whose violation shipped as the 2026-09-25 P0 |
| The permission policy map | the runtime's `ORCHESTRATOR_WRITE_POLICIES` (`sweave/runtime/specialist_runtime.py:162`) | same — the envelope records only the *name* | never; lifecycle ruling 17 is what fixed the envelope to carry the name only, so the map's owner is unchanged by this plan |
| The phase of a multi-target mutation (intent + cursor + resume) | the transaction half, relocating out of `chat/loop.py` into `changes.py` | `ChatLoop` (undo/redo/commit all in one method) | Step 3 |
| Which recorded states are safe to delete | the log's reachability walk | `sweave/workspace/retention.py`, over the copy store | Step 4 |
| Who may be written to at all (main-checkout protect) | the apply step in `changes.py` | `WorktreeSnapshotStore.protect_main` | Step 3 |

Two couplings this table exposes that the plan previously left implicit: the
tool rows and the change log are two answers to ONE question (so Step 5 is an
owner *transfer*, not a new feature sitting beside the old one), and
`chat/loop.py` currently owns git semantics (so the Step 3 relocation is a
deliberate unmixing, not a refactor for tidiness).

**The copy-based store that gets replaced** — `sweave/workspace/snapshots.py`:
`WorktreeSnapshotStore` (41), `capture` copying files (58), `matches` (436),
`at_target` (443, added by the Step 4 cursor), `restore` (500), `remove_worktree`
(607), `plan_gc` (317), `usage` (304), the 16 GiB default budget (32). Its
measured cost is recorded in the lifecycle plan's snapshot-policy section:
**98.4MB and 10.4s for a 1,501-file capture**, twice per Direct turn.

**Every place the store is written or read** (this is the blast radius):

| Site | What it does |
|---|---|
| `sweave/chat/loop.py:1299` (`_capture_chat_snapshot`, 1276) | the before/after capture for a chat turn — the boundary the log replaces |
| `sweave/chat/loop.py:974` | the `undo_current` capture that makes redo possible |
| `sweave/chat/loop.py:522 / 600 / 720` | the undo planner, the validator, the cursor's apply |
| `sweave/runtime/job_runner.py:480` (`_capture_task_snapshot`, capturing at 497) | the child-worktree capture before settle retires the tree |
| `sweave/workspace/retention.py:162 / 195` | plan + run GC |

**The capture-path gaps** named in §Granularity: the non-Stop cancel branch at
`sweave/chat/loop.py:2372-2382` (no `after` capture) and the blanket
`except Exception: pass` at 2320-2321 (a failed capture is invisible).

**The attribution source the log will use** — the tool stream:
`sweave/chat/tools.py` `tool_event` (386) → `build_tool_detail` (261) →
`compact_tool_record` (420, the capped persisted row that Step 5's faithful
projection supersedes), fed by the engine's `tool.started`/`tool.completed`
events through the harness `on_tool` chain. **The authority the log will be
checked against** is the reconciliation diff, which is the same
`WorktreeSnapshotStore._fingerprint` machinery (`matches`, 436) in its
expensive form — a full re-read of every in-scope file.

**The transaction half that survives** — **MOVED 2026-09-27 in Step 3a** to
`sweave/workspace/transaction.py`, as `RollbackTransaction`: the phases and
`cursor` / `apply` / `stage_tail` / `clear_tail` / `pending` / `trace` /
`resume_session` / `resume_all`. It was not redesigned; see §Step 3 split for
the gate (15 apply-cursor tests unmodified, `undo_turn`/`redo_turn` zero
changed lines). What deliberately did **not** move, and why, is recorded
there too: `begin_session_operation` (`sweave/projects.py`) and
`Session.undo_state` are separately-owned — the first is the shared operation
receipt that send/rerun/cancel use, the second is a session meta field where
old rows live.

**State you can rely on**: the lifecycle plan's Steps 0-4 are closed and
committed (`16541ae`, `99d08ed`, `4ca0afe`), and this plan's first three
rulings are recorded above. Open: the watcher default (Step 0's numbers) and
the copy-store retirement gate (conservative default, awaiting confirmation).

## Why this exists

The user, reviewing the apply cursor that closed Step 4:

> What we made is reaching towards atomicity and WAL, no? I think it can be
> done as a clean feature, but it's badly designed currently because we made
> it a minor point in the undo/redo system instead of giving it its own space,
> second we also tied it to git which doesn't provide much of the data we need
> (you maybe i'm wrong here). This could be done as a system on its own, with a
> watcher and Delta per-session (or a cleaner design for storage maybe), that
> allows undo/redo and other tracking (along the lines of Opencode standalone
> undo/redo but fuller and more complete).

Three claims, and they hold up differently:

1. **"A minor point in the undo/redo system instead of its own space."** True,
   and the shape of the code shows it: the transaction machinery (phase,
   cursor, resume) is generic, has exactly one consumer, and reads as an
   appendage bolted onto `undo_turn`. Given more consumers it deserves its
   own module — this plan is that module.
2. **"Tied to git, which doesn't provide much of the data we need."** Half
   right, and the half worth arguing about is which. See below: git is an
   excellent *store* and a poor *detector*, and the current code is bad at
   both.
3. **"A watcher and Delta per-session, plus other tracking."** Right in shape,
   with one correction to the detection story (§Attribution).

The reference is OpenCode Standalone's undo/redo as a *behavioural* model —
the same standing the lifecycle plan gives it: a reference, not a Sweave
assumption. Its exact storage is unverified; Step 0 probes ours, not its.

## What git gives us, and what it does not

The load-bearing analysis, because it decides the storage design.

**Git is an excellent store.** For free, in the worktree we are already in:

- content-addressed blobs and trees — dedup, integrity, and "the same content
  is the same object" as an identity, not a comparison;
- `git write-tree` — an **immutable whole-tree snapshot in milliseconds, with
  no file copying**, which is exactly the primitive a rollback needs;
  **corrected 2026-09-27 by Step 0:** `write-tree` really is milliseconds, but
  it is milliseconds over an index you must first *build*, and building an
  index from empty means re-reading and re-hashing every in-scope file. The
  honest claim is **bytes, not milliseconds** — see §Step 0 close;
- `git diff <tree> <tree>` — a computed delta, by git, in C;
- the index as a list of (mode, blob-sha) per path — the index state is a
  hash list, not a copy;
- reachability and `git gc` semantics for free: an unreferenced tree is
  garbage, so retention needs no bespoke collector;
- `git reflog` — "where was this branch ten minutes ago", already answered.

**Git is a poor detector.** It cannot tell us:

- *who* wrote a file, or with which tool;
- an agent write from a human write from a build script;
- anything about untracked or ignored history without help (a shadow index —
  see §Storage);
- anything temporal: a tree has no wall clock, so "what changed between t0 and
  t1" is a diff of two trees (fine) while the *cursor* over turns is ours to
  maintain regardless.

**The actual indictment of the shipped code is that we built a second,
worse store.** `WorktreeSnapshotStore.capture` copies every in-scope file into
`.sweave/snapshots/snap_*/files/` on every Direct turn, twice. A tree object
would reference the *identical* blobs — anything already committed costs zero
new bytes. That is the whole story behind the measured **98.4MB / 10.4s per
capture** (1,501 files), and it is why Step 3 then needed byte caps,
`excluded_files` bookkeeping, a branch-rewind dance, and a retention policy
with budgets and a loud refusal. Nearly all of that complexity is downstream
of not using the object store that was already there.

So: **git as the substrate, not as the observer.** Keep its content-addressing,
its snapshots, its deltas, its GC. Stop asking it to know what changed.

## Design

Three responsibilities, in this order, each usable without the next.

### 1. Record — "what does this worktree look like at turn N?"

One immutable tree per turn boundary, plus the metadata that makes it
addressable:

```
SessionChange(
    session_id, turn_id, worktree_path, branch,
    tree_sha,            # immutable whole-tree state
    base_commit,         # branch position it applies to
    attributed_paths,    # what we believe WE touched (see §Attribution)
    captured_at,
)
```

Query it for "the state before turn A", "the state after turn B", "the diff
between them" — all answered by git.

### 2. Attribute — "who touched what, and did we miss anything?"

Three sources, in descending trust:

- **The tool stream (primary).** The engine reports every
  `tool.started`/`tool.completed`; chat turns already persist compact
  `metadata.tools` rows. This is *more* precise than any watcher — it names
  the tool and the path — and it cannot miss a write, because it is the thing
  doing the writing. For agent writes, a watcher is redundant.
- **A watcher (optional, off by default).** Only useful for *foreign* writes:
  a human in a terminal, a build script, a background process. Honest
  limitations, from the shipped work: `ReadDirectoryChangesW` overflows on
  bursty writes, and editors do temp-file+rename, so a watcher is a **lossy**
  detector. A silent hole in an undo ledger is the worst failure mode there
  is — the guard then refuses a legitimate undo, or worse, misses work.
- **Reconciliation (the guarantee).** At each turn boundary, compare the
  worktree's actual tree against the recorded one. That diff is the
  authoritative answer to "did we miss anything", and it needs no trust in the
  event stream at all. This replaces today's fingerprint guard with something
  both cheaper and exact.

The lesson from the `.gitignore` scope ruling (lifecycle ruling 18) carries
over unchanged: the ledger's scope is tracked content plus untracked,
non-ignored extras, and a shadow index gives that for free because `git add`
already honours `.gitignore`.

### 3. Apply — undo/redo as a pure function over the log

Undo a range becomes: restore each touched worktree's pre-turn tree, rewind
its branch to `base_commit`, remove the worktrees created in the range. No
file copying, no ownership bookkeeping over copied extras, no byte caps.

The transaction machinery that closed Step 4 (phase + cursor + idempotent
steps + resume) **survives as the transaction half** and moves here. It is
correct, it is ~200 tested lines, and it is what makes a partially-applied
rollback recoverable. It is not the thing being redesigned.

## Authority handoff: one switch, per project

Added 2026-09-27 to close a contradiction in this plan's own text (the owner
table said the log takes authority at Step 1; §Risks said nothing may read it
as authoritative until Step 4). The Risks version is correct and is the one the
rest of the plan implements, so the handoff is stated once, here, and both
places defer to it.

The invariant — "the authoritative state of a worktree at a turn boundary" —
has one owner at every moment; what changes is *which* implementation holds
it, and the transfer is an explicit state rather than an emergent property of
two subsystems both being able to answer.

**Phase A (Step 1 opens, Step 4 not yet complete).** The copy store is
authoritative and answers every read. The log *records* and nothing reads it
for a decision. A log row is not a rollback point yet; it is a record that
becomes one at handoff. Steps 2 and 3 build and test apply against a *pinned*
log — reads and writes confined to a project whose switch is set — so the
log's code path is exercised without ever being the answer to a live question.

**Phase B (Step 4 completes, per project).** One boolean per project flips.
From that moment the log is authoritative for the project and the copy store
is read-only legacy. *(Amended 2026-11-22, Step 4 audit: it was "consulted
only for rows written before the switch". No read consults it -- readiness
guarantees the log covers every live boundary at flip time, history reaches
the log by backfill, and 3b shipped no fallback. The legacy rows are kept
for flip-back, not for reads.)*

**The gate.** The switch may be set only when a named query reports that every
live session in the project has log records covering its undoable range.
That query is a Step 1 deliverable, not a Step 4 surprise: if it cannot be
written, the handoff has no gate and the phase does not end. Its output is
also what the operator is shown — "3 of 3 sessions ready" — because a switch
whose readiness is invisible is a switch nobody dares flip.

**Why per project and not per session.** A per-session switch is a per-session
conditional, and every consumer of the invariant then needs the
"unless" branch, which is the shape AGENTS.md's anti-confusion clause calls
out as a coupling bug. Per project gives a boundary a human can reason about
("this project's undo is tree-backed") and keeps exactly one reader decision
in the codebase: which store answers.

**What is deliberately NOT here:** no dual-read, no "prefer the log, fall back
to the copy store" merge path. A merged read is two answers wearing one API,
and the disagreement is invisible exactly when it matters. Phase A reads the
copy store; Phase B reads the log; no code path does both.

## Failure policy (replaces lifecycle ruling 22)

> **Reverse what you can attribute, record what you can't, never wedge.**

One rule, because the substrate makes reversal cheap and re-runnable instead
of precious. Concretely:

| Failure | Nature | Answer |
|---|---|---|
| live descendant writing a tree in the range | **concurrency** — undefined now, defined again when the writer finishes | refuse the whole undo; it self-heals on retry |
| main-checkout protection | precondition — must never write there | refuse; never degrades |
| worktree drifted since the snapshot | **history** — that state is gone | skip the worktree, **record the divergence**, keep the pin, finish the conversation rollback |

The guard still runs and still detects. Only the consequence moved: from
refusing the command to recording what diverged. Two things must survive a
degradation, or the rule trades one lie for a worse one:

- **The pin.** Reachability is built from active user rows plus the session's
  change log. Hide a tail without a record and its snapshots become
  collectable — the ledger would GC the undo point for work still sitting in
  the tree. A degraded state is therefore still a record.
- **The notice.** The next turn's prompt reference drops the hidden tail, so
  the model will `git status` and find work it has no memory of. Not
  corruption, but confusing; it has to be visible, not silent.

The dead end this removes: the shipped `abandon`-endpoint follow-up is
**subsumed**. A degraded rollback is not a state the user has to escape.

## Storage design (placement ruled 2026-09-27; mechanics probed in Step 0)

- **Shadow index.** `GIT_INDEX_FILE=<index> git add -A . && git write-tree`
  yields a tree of the worktree *including* untracked non-ignored files,
  without touching the real index. This is the technique `git stash -u` uses,
  and it is what makes scope and dedup both free. **The `<index>` is PERSISTED
  per worktree, not rebuilt per capture** (ruling 3a; the measured difference
  is 252 ms vs 2,752 ms at 20k files for an identical tree). It lives in the
  sidecar, named for the worktree's real path plus a fingerprint of its git
  dir, and is deleted with the worktree. Build it once with
  `read-tree --empty`; every capture after that reuses it, which is what keeps
  the stat cache and skips unchanged files without re-hashing.
- **Every path out of git is read as BYTES** and decoded UTF-8, never as
  locale-decoded text (GOTCHAS, session-lifecycle #20). This process's
  preferred encoding is cp1252 while git emits UTF-8, so a text read makes a
  correctly recorded `src/ümläut-中文.txt` compare unequal to itself. The
  shipped store already does this (`_git_bytes` + `os.fsdecode`); new code
  here must too.
- **Where the objects live: a SIDECAR store, not the user's repo** (user
  ruling 2026-09-27 — "we need to think about users, not just me"). The
  reason is sharper than taste, and it is worth writing down so nobody
  relitigates it on convenience:
  - **Our refs would be publishable.** A tree under the user's `refs/` is
    carried by `git push --mirror` (and by mirror/backup tooling built on
    it). Those trees can contain untracked-but-not-ignored source the user
    never chose to publish. That is a privacy surprise caused by our
    bookkeeping.
  - **Our durability would be coupled to their maintenance.** Any tool that
    rewrites or strips refs — `filter-branch`-style rewrites, repo-rotation
    tools, a hand-cleaned `refs/` — silently invalidates every undo point we
    hold. Losing an undo point should require losing *our* state, not theirs.
  - **It shows up in their repo.** `git count-objects` grows for reasons the
    user did not create, and a linked worktree shares the *primary* repo's
    object store, so it is never "just the throwaway worktree".
  - The cost we accept: we own reachability GC for our store. We already have
    the reachability walk (`sweave/workspace/retention.py`), and the new
    version is the simpler question "which recorded trees does no live
    session reference".
- **Alternates keep the dedup without the write.** The sidecar is its own
  object store with `objects/info/alternates` pointing at the user's repo
  object dir, so reads see their existing blobs and `git add` skips writing
  anything it can already see. Walking the cases, the store ends up
  self-sufficient for everything a restore needs:
  - tracked file, unchanged → our tree references a blob reachable from
    their history, zero new bytes anywhere;
  - tracked file, changed by the turn → a new blob, which is not in the
    alternate, so it lands in **our** store;
  - untracked non-ignored file → also ours.
  So dedup is preserved for the bulk (committed content) while every byte we
  genuinely depend on is ours. **Step 0 verified this rather than trusting the
  reasoning:** a cold capture of an unchanged, fully-committed tree wrote
  **0 bytes** into a verified-empty sidecar, at both 548 and 20,000 tracked
  files, with `git status` unchanged afterwards.
- **The ledger's own footprint disappears.** With objects in a store rather
  than files in the worktree, the "exclude the ledger's own root from status
  and inventory" trap (GOTCHAS, session-lifecycle #2) largely evaporates.
  Confirmed: a capture leaves the worktree's status untouched, and capturing
  this repo's real worktree with 57,767 ignored files present left `.git`
  byte-identical.
- **Compatibility.** A session with only `.sweave/snapshots` records stays
  readable; lazy migration, per the standing ruling (nothing rewrites old
  rows, no ledger is destroyed).

**What the substrate does not cover, declared (ruling 3d).** Two limits, both
correct git behaviour rather than defects, stated here so the ledger's contract
is honest: an exec-bit change is invisible under `core.fileMode=false`, so a
permission-only edit is not undoable through the log on Windows; and renaming a
file to a gitignored name leaves the ledger, so undo will not bring it back.
The second is the same family as ruling 18's accepted gap.

## Granularity: agnostic record, turn-end boundaries (user ruling 2026-09-27)

> I think it should be agnostic, also, mid-turn is not really a state, if a
> turn is interrupted, it is in its own right completed (done but
> interrupted, if that makes sense), undo while a turn is running is not
> clean.

Agreed, and it is the right model rather than a compromise:

- **The record is granularity-agnostic.** A log entry is
  `(turn_id, tree_sha, …)`; *when* to take one is a capture policy, not a
  schema question. Finer points stay additive without a migration.
- **The boundary is the end of a turn, whatever ended it.** A turn that was
  stopped, crashed, or timed out produced work and therefore has a state. A
  "done but interrupted" turn is a first-class boundary, not a leftover.
- **Undo during a live turn stays refused** — but for the reason that
  actually matters (a writer is live under the tree; the state is undefined
  *now* and defined again when it finishes), not because mid-turn is
  unrepresentable. Do not conflate the two reasons later.

**What checking the code found** (`sweave/chat/loop.py`), because this
semantic is *almost* already true and the gap is exactly the kind of thing
the log should make structural:

- Normal completion captures the `after` state (line 2339), a user Stop does
  (2352), and a crash/timeout does (2384). Good.
- **A turn cancelled by anything other than the user's Stop — server
  shutdown, an external `task.cancel()` — does NOT** (the branch at 2372-2382
  calls `_crash_finalise` and re-raises without capturing). So the one
  interruption the user cannot initiate is the one interruption with no
  boundary.
- **`_capture_after` swallows every exception** (2320-2321), so a failed
  capture leaves a `before` with no `after` and the user discovers it later
  as "Turn snapshots are incomplete for worktree …" when they try to undo.

Both are silent gaps in what is supposed to be a total record. The log's
design requirement, then: **every turn end writes a boundary, including an
explicitly incomplete one**, so "we failed to record this" is a state the
system can state rather than a hole that surfaces later as a confusing
conflict. That is a small addition to the capture call sites and it is worth
more than the three lines it costs.

## Steps and gates

Rough sizes assume the probe confirms the design; re-estimate after Step 0.

**Step 0 — Probe (0.5 session). No code that ships.**
- Shadow-index tree on a scratch repo: does it dedup against existing blobs
  (measure new bytes for an unchanged tracked file), what does it cost on a
  57k-file tree, and does `.gitignore` scope hold exactly?
- Untracked + ignored behaviour, and the worktree/`--force`-checkout edges.
- `git diff` between two recorded trees as the delta source: cost and shape.
- Watcher reality check on Windows for the foreign-write case: what does a
  burst (`npm install`) actually deliver, and what does the reconciliation
  diff catch that the watcher missed?
- Tool-stream completeness for a real Direct turn: does the attributed set
  match the tree diff, or does it miss paths?
- **Gate:** a measured table (bytes + ms per capture, old vs new) and a
  yes/no on the shadow index. If dedup does not hold, this plan is wrong and
  says so.

#### Step 0 amendment (execution session, 2026-09-27)

Two corrections to the probe above, both from checking its premises instead of
running it. Neither changes the design; one of them changes what the gate
measures, so it is recorded here rather than left to the reader.

**1. The "57k-file tree" is the wrong target, and measuring it as written
would have measured the set this design excludes.** The 57,665 figure quoted
in §What git gives us comes from the repo's *ignored* set
(`git ls-files --others --ignored --exclude-standard` → 57,767 today), and
lifecycle ruling 18 puts ignored paths permanently out of scope. A shadow
index never stages them. The in-scope tree is **548 tracked files** (and 0
untracked non-ignored). So Step 0 measures, per ruling:

| Arm | What | Why |
|---|---|---|
| 1 | this repo's real 548 tracked files, via a scratch worktree | the true in-scope per-capture cost |
| 2 | a synthesized ~50k **tracked** tree | the scaling curve, which arm 1 cannot give |
| 3 | the real 57,767 ignored paths | **not** a cost measurement — a scope check that the index skips them, and how fast |

Arm 3 is the cheap falsifier of ruling 18's scope: if skipping the ignored set
were slow, the scope ruling would be paying a hidden price and we would want
to know before shipping, not after.

**2. Two seeding arms, because the plan's version may be the slow one.** The
plan specifies `read-tree --empty` then `add -A .`. An *empty* index carries
no stat cache, so git cannot know which files are unchanged and must re-read
and re-hash every in-scope file — the same IO the fingerprint guard already
pays. The bytes still dedup, but the "milliseconds" in §What git gives us
attach to `write-tree`, not to building the index. So the probe runs both arms
and reports which the design should use:

- **Arm 1 — `read-tree --empty`** (as specified): no stat cache, full re-hash.
- **Arm 2 — seed from the real index or `HEAD`, then `add -A .`**: stat cache
  present, unchanged files skipped without re-hashing.

If arm 2 is materially faster and still honours the scope ruling, the design
takes arm 2 and the plan's storage section is amended. The plan asserts
"write-tree — an immutable whole-tree snapshot in milliseconds"; Step 0 exists
to find out whether that sentence survives contact with an index build, and
the honest form of the claim may end up being **bytes, not milliseconds**.

**3. Watcher scope, per ruling.** A, B, C and E run in full. For D, the
reconciliation-vs-truth comparison runs — it needs no watcher at all and it is
the half that decides ruling 4's default — and the `ReadDirectoryChangesW`
delivery measurement under a live `npm install` burst runs only if the session
has room. Ruling 4 (watcher default) is not blocked on it.

**Blast radius.** A temp scratch repo under the OS temp dir, never this repo.
This repo has 6 live worktrees, one of which holds unlanded work under an
explicit keep ruling, so the probe must not prune, remove, or rewrite a ref
here. Every git subprocess goes through `sweave.platform.run_no_window`
(no-window gotcha), and the git verbs are orchestrator-internal
(`WorktreeManager._run_git` is unallowlisted, so `read-tree`/`write-tree` need
no change to the model-facing `GIT_VERBS` list).

### Step 0 close — GATE PASSED (2026-09-27)

Probe: `scripts/probe_change_log_step0.py` (committed; artifact
`%TEMP%\opencode\changelog_probe\results.json`). Git 2.55.0.windows.5. All
scratch repos in the OS temp dir; the one pass over the real repo asserted
`git_dir_unchanged: true` afterwards (548 tracked / 57,767 ignored / 6
worktrees, byte-identical `.git`).

**The gate question — does dedup hold? YES.** Measured cold, on a verified-empty
sidecar, capturing an unchanged fully-committed tree:

| Tree | Method | ms (median) | bytes written |
|---|---|---|---|
| 548 tracked | **copy store (today)** | 5,871 | 99,921 |
| 548 tracked | shadow, `read-tree --empty` *(plan as written)* | 358 | **0** |
| 548 tracked | shadow, seed from real index | 265 | **0** |
| 548 tracked | shadow, reuse persisted index | 203 | **0** |
| 20,000 tracked | **copy store (today)** | 175,306 | 3,633,905 |
| 20,000 tracked | shadow, `read-tree --empty` | 2,752 | **0** |
| 20,000 tracked | shadow, seed from real index | 300 | **0** |
| 20,000 tracked | shadow, reuse persisted index | 252 | **0** |

At 20k files that is **~696× faster and 3.63 MB → 0 bytes**; at 548, ~29×
faster and 99.9 KB → 0. The marginal cost of recording one edited file is
**1,413 B at 548 files, 16,114 B at 20k** — the new blob plus the tree objects
along its path, i.e. O(path depth), not O(tree size). All three arms produce
**identical tree shas**, and the worktree's `git status` is unchanged by a
capture, so the ledger's-own-root trap (GOTCHAS #2) does not arise: nothing is
written into the worktree at all.

**Corrections this gate forces on the plan (design-level, see §Open):**

1. **The specified arm is the slow one.** `read-tree --empty` costs 2,752 ms at
   20k files; a *persisted* shadow index, reused across captures, costs 252 ms —
   **10.9× faster** — and yields the identical tree. An empty index carries no
   stat cache, so every capture re-hashes every in-scope file. Step 1 must keep
   one shadow index per worktree across turns, not rebuild it. This is the
   amendment the Step 0 sub-section predicted, now measured.
2. **"milliseconds" was attached to the wrong call** (§What git gives us,
   corrected above). `write-tree` is milliseconds; the index build is the cost,
   and it is the thing worth engineering.
3. **Two new stated limits**, both consequences of behaviour that is correct:
   - **`core.fileMode=false` means permission-only changes are invisible.** An
     exec-bit change produced no mode change in the recorded tree
     (`chmod_seen_as_mode_change: false`, index bits stayed `100644`). A
     permission-only edit is therefore not undoable through the log on Windows.
     Linux/macOS with `fileMode=true` would record it.
   - **A rename into a gitignored name leaves the ledger.** `keep.log` →
     `renamed.log` under a `*.log` ignore rule: the file exists on disk and the
     tree correctly omits it, so undo will not bring it back. This is the same
     family as ruling 18's accepted gap (an ignored file the turn deleted is not
     restored), and it belongs beside it rather than being discovered later.

**Everything else the gate checked, passed:**

| Check | Result |
|---|---|
| Linked worktree (our real topology) | capture from inside `git worktree add` tree, sidecar alternating on the primary's objects: works, sees new files |
| `.gitignore` scope (ruling 18) | ignored excluded wholesale; negation `!keep.log` honoured; untracked non-ignored included |
| **`autocrlf` round-trip fidelity** (`core.autocrlf=true` here) | capture → restore reproduces worktree bytes **exactly**, CRLF and LF both. The one risk that would have meant silent Windows corruption is cleared |
| Deletion / rename | reflected; renames detected as `R100` |
| Unicode + long paths | recorded; longest path 170 chars |
| Delta source: `git diff <tree> <tree>` | ~40 ms, reports A/M/D/R100, **and shows added/untracked paths** — the gap that made `git diff <base>` read as "nothing to review" (GOTCHAS, Lifecycle #6) does not apply to tree-to-tree |
| **Reconciliation is a real guarantee** | independent Python manifest vs the recorded tree: 41/41 paths, zero sha mismatches, stable across captures, ignored excluded |
| **Tool-stream attribution is NOT sufficient** | of 4 changed paths, the stream named 2. Everything `bash` touched (created *and* deleted) was missed. Confirms the plan's stated risk, with a number |
| Unresolvable tool inputs | a `write` event with a relative `filePath` that does not resolve gets kept verbatim — attribution needs an explicit resolution policy |
| Ignored-set skip (arm 3) | capturing the real worktree with 57,767 ignored files present: **188 ms**, `.git` byte-identical afterwards |
| Watcher (ruling 4) | the reconciliation half ran and is complete. The `ReadDirectoryChangesW` burst did not; ruling 4 stays open |

**What the numbers say about ruling 4 (watcher default).** Reconciliation
already *detects* everything (41/41, no trust in the event stream), and the
event stream demonstrably misses all `bash` writes. So a watcher's only
remaining value is *attributing* foreign writes — detecting them is already
solved. That is a much smaller thing to want, and it argues for **off**.

**Not done, and why.** The `npm install` burst under a real
`ReadDirectoryChangesW` watcher, per the Step 0 amendment's ruling. Ruling 4
does not block on it. Attribution's *model-behaviour* half is also untested:
section E exercises our path extraction through the real `tool_event` shape,
not a real model's choices.

**Step 1 — Record (1 session).** `sweave/workspace/changes.py`: the
granularity-agnostic `SessionChange` record, capture at every turn end
(including the interrupted ones, and including an explicitly incomplete
capture), the query API, the sidecar store with alternates. Phase A
(§Authority handoff): records are written, nothing reads them for a decision.
Two deliverables beyond the record itself, both of which the handoff depends
on and neither of which may be deferred to Step 4: the **readiness query**
("does every live session in this project have log records covering its
undoable range?") and the **phase switch** itself. A Step 1 that ships
without them has built a second source of truth with no way to retire it.
Carried in from the Step 0 gate, all three now ruled: build and **keep** the
shadow index per worktree in the sidecar, keyed by path and deleted with the
worktree (ruling 3a); read every path out of git as **bytes** decoded UTF-8,
never as locale-decoded text, or a non-ASCII filename compares unequal to
itself (GOTCHAS #20); and declare the two substrate limits in the ledger's own
contract rather than engineering around them (ruling 3d).

### Step 1 close — DONE (2026-09-27)

`034a66a` (module + tests), `4c33481` (turn-end wiring). **Status: done.**

| Deliverable | Where | Gate |
|---|---|---|
| `SessionChange`, granularity-agnostic | `sweave/workspace/changes.py` | round-trips; a pre-attribution row loads without migration |
| Capture, incl. explicitly incomplete | `ChangeLog.capture` / `record_incomplete` / `capture_or_incomplete` | a failed capture is a recorded row naming the exception, and `capture_or_incomplete` never raises |
| Sidecar + alternates, persisted index | `ensure_store`, `capture_tree`, `_shadow_index_path` | fresh sidecar weighs 0 objects; an unchanged committed capture adds **0 bytes**; one index per worktree, swept with the worktree |
| Query API | `changes`, `boundary`, `state_before/after`, `diff_paths`, `trees_exist` | tree-to-tree diff sees added *and* deleted paths; a torn JSONL line is skipped, not fatal |
| Readiness query (ruling 5's gate) | `ChangeLog.readiness` | definition: the log's boundary set must **cover every boundary the copy store knows about, for every live session**. Fails closed — no enumerated inputs ⇒ undecidable, never ready |
| Phase switch | `set_phase`, `is_authoritative` | defaults to Phase A; an unreadable `phase.json` reads as Phase A; Phase B is refused unless both inputs are supplied and clean |

**Turn-end wiring, and the two gaps.** The after-boundary is recorded in the
turn's **`finally`**, not at a fourth call site beside the copy store's three.
The copy store's after-capture is reached from success, a user Stop, and a
crash, but not from a cancel the user did not initiate — which is exactly why
the one interruption nobody chose was the one with no boundary. A `finally`
covers every exit path by construction, so the gap cannot reopen when a fifth
is added. The before-boundary sits beside the copy store's, after the budget
refusal and the "snapshot unavailable" bail-out, since a turn that never
reaches the provider has no work worth a boundary.

Both call sites are guarded, not only the helper: a raise inside a `finally`
replaces whatever was propagating, so a log hiccup must not be able to convert
a provider error into an unrelated one. Phase A reads nothing from the log, so
it is a passenger; a passenger cannot break the flight. Pinned by tests, not by
a comment — including one that replaces the whole helper with a raising stub.

**A deviation from the plan's letter, and why.** The plan said "capture at
every turn end (including the interrupted ones)" as an addition to the capture
call sites. Doing it in the `finally` is a better version of the same intent:
it satisfies the requirement and makes the gap non-reintroducible, where a
fourth call site would satisfy today's requirement and invite the same omission
at the next exit path. The copy store's own asymmetry is untouched — closing it
is Step 4's business, not a quiet extra inside Step 1.

**Cost of Phase A, stated because it is the whole reason the overlap is
affordable:** the log adds ~430 ms to a turn that already spends ~5.9 s in the
copy store at 548 files (measured), so recording during the overlap is a low
single-digit percentage, not a doubling.

**Gates:** pytest **1559 passed** (1526 before, +33 new), ruff 0 errors,
`run.py --check` 14/14. The gap test was verified to FAIL with the `finally`
call removed (3 of 5 fail) before being accepted.

**Not done, and not Step 1's:** attribution and reconciliation (Step 2 — the
`attributed_paths` field exists and is empty); apply (Step 3); retiring the
copy store (Step 4); the faithful projection (Step 5). Ruling 5's *policy* is
still open — this step shipped the seam it needs, defaulted to Phase A, which
is all it needed to ship.

**Step 2 — Attribute + reconcile (1 session).** Tool-stream attribution into
`attributed_paths`; the reconciliation diff as the authority; the optional
watcher behind a flag, off by default.

### Step 2 close — DONE (2026-09-27)

`5221201`. **Status: done.** The watcher clause is **not** built, by ruling 3c
(off) — "behind a flag" was the plan's phrasing and the ruling superseded it,
so there is no flag and no dead code to maintain.

| Deliverable | Where | Gate |
|---|---|---|
| `TurnAttributor`, fed from the real `on_tool` chain | `sweave/chat/attribution.py` | one reader of the harness wire; both wire shapes (opencode nests under `state`, the engine flattens) |
| `attributed_paths` / `attributed_unresolved` on the record | `ChangeLog.capture(attribution=…)` | rides the **after** boundary only — the `before` describes where the turn started and has nothing to attribute |
| `Reconciliation` — the authority | `ChangeLog.reconcile` / `reconcile_turn` | `changed_paths` + `unattributed` + `phantom`; renames name both paths; a missing/incomplete boundary or a cross-worktree turn returns `complete: False`, never a half-answer |

**The distinction this step exists to keep.** Attribution is a *belief*; the
tree diff is the *authority*. Step 0 measured the gap — of 4 changed paths the
tool stream named 2, missing everything `bash` touched — and the answer is not
to close the gap but to make it a **visible quantity per turn**
(`unattributed`, `pathless_writes`) instead of a property anyone has to
remember. An attribution claiming full coverage would be the more dangerous
artifact.

**The diff is NOT stored on the record.** Both tree shas are, so the diff is
derivable, and persisting it would be a second copy of something the log can
already answer. Reconciliation is a *query* over two recorded rows, which is
also why it runs after the write rather than during it: the `after` tree does
not exist until the capture has written it.

**One design error, corrected, and worth the record.** `bash` was first placed
in the non-attributing set, so it returned *before* the pathless-write counter
— which would have read **zero on every ordinary turn** while the turn quietly
changed files. A visibility counter that ignores the main cause of the blind
spot does not make it visible. The vocabulary is now three sets, because "can
change the filesystem" and "names what it wrote" are different facts:
`WRITE_TOOLS` (includes `bash`), `PATH_BEARING_WRITE_TOOLS` (the subset that
names a path), `NON_ATTRIBUTING_TOOLS` (reads only). Its own test caught it.

**Gates:** pytest **1582 passed** (1559 before, +23 new), ruff 0 errors. One
end-to-end test drives a real turn whose runtime writes files and fires the
real `tool_event` shape, and asserts all three halves: `write`/`edit` land on
the record, a `read` does **not** attribute, and the bash-written file appears
in `unattributed`.

**Still Phase A.** Attribution and reconciliation are computed and stored, and
still nothing *reads* them for a decision — that is Step 5's projection and
Step 3's apply. Ruling 3's permission comparison ("allowed to touch" vs "did
touch") now has both inputs and stays its own ruling.

**Step 3 — Apply (1.5 sessions).** Undo/redo over the log, child-worktree
lifecycle, branch rewind, created-in-range removal. The transaction half
moves here from `chat/loop.py`. Built and tested against a project whose
Phase B switch is set (a scratch project), never against a live one.

#### Step 3 split (execution session, 2026-09-27) — amendment

The plan bundled new apply logic with a relocation of live, tested transaction
code in one 1.5-session step. The executor put the ordering to the user because
the difference is whether there is ever a moment with **two copies of the
cursor/resume logic** — the same shape as the copy-store/tree-log overlap the
plan calls its top risk. **Ruling: relocate first, then build apply.** Step 3 is
therefore two commits, and only the first has landed.

**Step 3a — Relocate (DONE, `b00c542`).** `sweave/workspace/transaction.py` owns
"intent, cursor, resume". Nothing redesigned. The gate is the move itself:

- the 15 apply-cursor tests pass with **zero edits to the test files**;
- `undo_turn` and `redo_turn` have **zero changed lines** — the diff does not
  touch the command surface at all, because the moved methods became one-line
  delegations;
- `server.py` untouched — it calls `resume_undo_transactions()`, still exported.

Three things did **not** move, and the amendment records why, because the plan
listed them as part of the half and they are not:

- `undo_turn` / `redo_turn` — the command surface (validation, the revision and
  receipt state machine, the conversation effects), not transaction state;
- `begin_session_operation` — the operation-receipt mechanism, which send,
  rerun and cancel share;
- `Session.undo_state` — a session meta field, where old rows live.

Moving any of them would have been scope, not tidiness.

Two things the move forced, both caught rather than shipped:

- `UndoNotAvailable(ValueError)` and `UndoConflict(RuntimeError)` were *defined*
  in `loop.py`, and the router maps on those bases. Re-declaring them in the new
  module as plain `Exception`s would have changed the HTTP status of every undo
  refusal. They moved **with** the half, bases intact — a "pure move" that drops
  an exception's base class is not a pure move.
- Every refusal string is byte-identical. An earlier draft generalised "no
  worktree snapshot ledger" into "no worktree state", which would have broken a
  test that asserts on the message and, more importantly, changed what the user
  is told. Error text is part of the contract.

`SessionChange` gains `created: bool` (additive, default `False`). The
relocation surfaced that apply needs it and the Step 1 record could not express
it: an undo must **delete** a worktree the turn created and rewind its branch,
not restore files into a checkout that did not exist before the turn. `False`
is the safe default — restore rather than remove, never delete a worktree
because a field is missing.

`SnapshotStoreBackend` is the Phase A implementation of a narrow
`WorktreeBackend` protocol, translating `snapshot_id` into the generic
`state_id`. The translation is load-bearing: the transaction half must not be
able to tell which store it is driving, or the day the log backs it every
`pair[...]` lookup becomes a place that only works for one of them.
`_worktree_backend_for` is the single reader decision.

**Step 3b — Apply over the log (DONE 2026-11-22, `787dd9c`..`0183fca`; close below).** The
paragraph that stood here listed what was owed; the planning round below turns
it into steps. Est. **~1.5 sessions, four commits.**

##### Starting point (re-verified against the code 2026-11-22, at `f23f774`)

What exists, and holds as Step 3a left it:

- `sweave/workspace/transaction.py` — `WorktreeBackend` protocol (75:
  `list_for_turn`, `matches`, `at_target`, `restore`, `remove`),
  `SnapshotStoreBackend` (103, the only implementation), `RollbackTransaction`
  (173: `plan` 208, `validate` 268, `_settled` 326, `_apply_pair` 346, `apply`
  373, `resume_session` 490, `resume_all` 572).
- `ChatLoop._worktree_backend_for` (`sweave/chat/loop.py:577`) — the one reader
  decision; returns `SnapshotStoreBackend` unconditionally.
- `sweave/workspace/changes.py` — `SessionChange` (77, with `created` at 103),
  `ChangeLog.capture` (495) / `capture_or_incomplete` (569), `boundary` (620),
  `phase` / `set_phase` / `is_authoritative` (801-867), `readiness` (871).
- Change-log writers: **chat turns only** — `ChatLoop._capture_change_log`
  (`loop.py:2283`), before at `loop.py:3287`, after in the turn's `finally` via
  `_capture_change_log_after` (2235). Direct mode only.
- Copy-store writers: chat turns (`_capture_chat_snapshot`, `loop.py:1038`),
  **child delegations** (`JobRunner._capture_task_snapshot`,
  `sweave/runtime/job_runner.py:553`; before at 1920 with `created`, after at
  2832 just before settle removes the tree), and the undo-time
  `undo_current` capture (`loop.py:735-750`).

**Three findings the audit made, none of them in the plan before today:**

1. **Child worktrees never reach the log.** `_capture_task_snapshot` writes the
   copy store only. A Direct turn that delegates therefore has log rows for
   the session's worktree and nothing for its children, so a log-backed undo
   could not roll the children back at all.
2. **Readiness is blind to that, so it would pass anyway.** `readiness`
   compares `(turn_id, phase)` per session, not `(turn_id, phase, worktree)`.
   The chat worktree's rows satisfy the pair for every turn, so a session whose
   children are missing from the log reads as ready. `boundary` (620) has the
   same blind spot: it returns the first row for a `(turn, phase)` and cannot
   tell two worktrees apart. A gate that passes when it should not is the
   failure §Authority handoff exists to prevent.
3. **`undo_turn` bypasses the backend seam.** The `undo_current` capture at
   `loop.py:735` constructs `WorktreeSnapshotStore` directly. Under Phase B the
   redo target would still be written to, and read from, the copy store: a
   second reader decision, which §Authority handoff forbids. Step 3a's "zero
   changed lines in `undo_turn`" gate was right for a relocation; 3b has to
   change those lines.

##### Invariant owners this step touches

| Invariant | Owner after 3b | Today |
|---|---|---|
| Which store answers for a project | `ChatLoop._worktree_backend_for`, reading `ChangeLog.is_authoritative()` | same method, hard-wired to the copy store |
| A child worktree's state at a turn boundary (recorded) | the change log, written by `JobRunner._capture_task_snapshot` beside the copy store | copy store only |
| Readiness to flip a project | `ChangeLog.readiness`, keyed per `(turn, phase, worktree)` | same, keyed per `(turn, phase)` |
| The redo target of an undo | the selected backend (`WorktreeBackend.capture_current`) | `undo_turn` writing the copy store directly |
| Who may be written to at all (main-checkout protect) | `RollbackTransaction._apply_pair` — once, for every backend | `WorktreeSnapshotStore.restore` / `remove_worktree` (510, 612); those two checks are deleted with the store in Step 4, not before |
| Branch position a restore/removal returns to | the backend, from the recorded row (`base_commit` + `branch`) | copy-store manifest `head` + `branch` |
| Intent, cursor, resume | `RollbackTransaction` — unchanged | same |

##### Steps

**3b.1 — Record children; make readiness and boundary per worktree (0.3).**
- `JobRunner._capture_task_snapshot` also writes a `ChangeLog` row through
  `capture_or_incomplete`, with the same `session_id`
  (`parent_session_id`), the same `turn_id` expression the copy store uses
  (`chain_root_id or parent_task_id or delegation_id`, which equals the chat
  turn's `turn_id` — the user message carries the turn's delegation id,
  `loop.py:3144/3159`), and `created` passed through. `SessionChange.capture`
  gains the `created` parameter it was missing.
- Phase A rule holds: the log write never fails the delegation; a failure is
  an incomplete row, as for chat turns.
- `readiness` and `boundary` take the worktree into account: readiness keys on
  `(turn_id, phase, worktree_path)`, and `known_boundaries` widens to match.
  `boundary` gains an optional `worktree_path` and refuses to guess when two
  worktrees share a `(turn, phase)` without one.
- **Gate:** a delegated Direct turn writes before+after rows for the child
  worktree, with `created=True` on the before row; a readiness report for a
  session missing only a child's rows is **not ready** (write it first and
  watch it pass on today's code); existing change-log tests pass unedited
  except where the `known_boundaries` shape widens.

**3b.2 — Widen the seam, Phase A only, no behaviour change (0.3).**
- `WorktreeBackend` gains `capture_current(session_id, turn_id, worktree_path,
  branch) -> state_id`. `SnapshotStoreBackend` implements it with exactly the
  `acapture(..., phase="undo_current")` call `undo_turn` makes today, and
  `undo_turn` calls the backend instead of building the store.
- The main-checkout protect moves into `RollbackTransaction._apply_pair`: a
  pair whose `worktree_path` resolves to the project dir is refused with the
  existing message ("The main project checkout is protected") before any
  backend call. The copy store keeps its own check until Step 4 deletes it;
  the transaction's is the owner.
- **Gate:** the 15 apply-cursor tests pass with zero edits; a new test drives a
  pair aimed at the main checkout through a **fake** backend and asserts the
  refusal happens without the backend being called.

**3b.3 — `ChangeLogBackend` (0.6).** Lives in `changes.py` (the apply step is
the log's, per the owner table at the top of this plan); `transaction.py`
imports it lazily, as it does the copy store.
- `state_id` is a deterministic id for one row: a short hash of
  `(session_id, turn_id, phase, worktree_path)`. Deterministic so old rows need
  no migration; it never names a bare tree sha, because two worktrees can share
  one.
- `list_for_turn` scans the project's session logs for the turn (turn ids are
  globally unique delegation ids). O(sessions) per undo; acceptable at today's
  scale, recorded as a known cost rather than indexed in advance.
- `matches(state_id)`: capture the worktree's current tree and compare shas.
  `at_target(removed=True)`: checkout gone **and** branch at the row's
  `base_commit` — the same two-halves rule as the copy store.
- `restore(state_id, expected_state_id, allow_missing)`: refuse on the main
  checkout (defence in depth; the transaction already refused); recreate a
  missing worktree with `git worktree add -B <branch> <path> <base_commit>`
  when allowed; otherwise require `matches(expected)`. Then move the branch to
  `base_commit` (`checkout -B` / `--detach`, as today), and write the recorded
  tree: diff the current tree against the target, delete paths the target
  lacks, and `checkout-index` the added/modified paths from the target through
  the shadow index. Cost is O(changed paths), not O(tree). Refresh the shadow
  index to the target afterwards, so the next `matches` is cheap and correct.
- `remove(state_id, expected_state_id)`: refuse on the main checkout; require
  `matches(expected)` if the checkout exists; `git worktree remove --force`;
  `git branch -f <branch> <base_commit>`; `worktree prune`; sweep the shadow
  index for that path.
- `capture_current`: a `capture` with `phase="undo_current"`.
- Ignored files stay out of scope in both directions (lifecycle ruling 18);
  exec bits and renames into ignored names are the declared limits (3d).
- **Gate:** the 15 apply-cursor tests are **parametrised over both backends**
  and pass on both. The log side runs against a scratch project whose phase
  file is set to B directly (the pinned-log arrangement §Authority handoff
  describes). Plus new tests: an `autocrlf=true` round trip is byte-exact
  through restore; a created child worktree is removed and its branch rewound;
  a resume after a crash between restore and cursor write is recognised by
  `_settled` on the log backend; drift is refused, not repaired.

**3b.4 — Dispatch and docs (0.3).**
- `_worktree_backend_for` returns `ChangeLogBackend` when the project's
  `ChangeLog.is_authoritative()` and `SnapshotStoreBackend` otherwise. No dual
  read and no fallback, per §Authority handoff.
- **Gate:** default suite green with no project in Phase B (nothing in
  production changes); one end-to-end test flips a scratch project to Phase B
  and runs send → undo → redo through `ChatLoop` with no copy-store files
  written for that project; ruff clean; `run.py --check`.
- Docs: this section's close, DESIGN §4 row, PROJECT_STATE, GOTCHAS if anything
  bites.

##### Explicit non-goals (3b)

- **No project is flipped to Phase B in production.** That is Step 4, behind
  the readiness query and the operator.
- The copy store is not changed, beyond losing its role as the only caller of
  the redo capture. Retention and GC are untouched.
- No change to which turns are undoable, to the conversation half, or to the
  UI.
- No redesign of the transaction half: `apply`, `_settled`, the cursor and
  resume keep their logic; 3b only adds the protect check and the
  `capture_current` call.
- Redo of a child worktree that settle had already removed recreates it, which
  is what the copy store does today. Parity, not a fix.

##### Risks (3b)

- **Restore through `checkout-index` is a new write path.** The capture side's
  byte-exactness was proven in Step 0; the write side was not. The
  `autocrlf=true` gate test is there for that, and must use a file with mixed
  line endings.
- **The shadow index after a restore.** A stale entry that still matches
  stat data could make `matches` report a tree that is not on disk. The
  refresh after restore is part of the step, not an optimisation.
- **Real-index fidelity** — see ruling 6 below.

##### Ruling 6 — RULED (a), user, 2026-11-22

6. **Real git index on restore.** The copy store backs up and restores the
   worktree's real index (`index.bin`), so staged-vs-unstaged survives an
   undo. The log records one tree that merges tracked, staged, unstaged and
   untracked work, so it cannot do this by itself. Options:
   (a) **record the real index as a second tree** — an additive
   `index_tree` field, written by `git write-tree` on the real index at
   capture, usually 0 new bytes, restored with `read-tree`; or
   (b) **declare it a limit** beside 3d: after undo, the index equals HEAD
   and everything shows as unstaged. Proposed: **(a)**, because it costs
   milliseconds and no bytes, and (b) is a fidelity regression against what
   users have today.

   **Ruling: (a).** `SessionChange` gains `index_tree` (additive, default
   empty). 3b.1 writes it at capture for chat and child rows alike; 3b.3
   restores it with `read-tree` after the worktree tree lands. A row
   without it (written before 3b.1) restores the index to HEAD, which is
   (b)'s behaviour, so old rows need no migration. Gate added to 3b.3: a
   file that is staged and then further edited comes back staged-and-
   modified after undo, on both backends.

##### Ruling 7 — RULED (A, raw capture), user, 2026-11-22

7. **Byte-exact capture.** Found by the 3b execution audit before any code:
   the capture `git add -A`s into the shadow index with the repo's own
   line-ending rules, so under `core.autocrlf=true` (this machine) the
   recorded blob is LF-normalized. A CRLF file and an LF file with the same
   text get the same blob, and the 3b.3 restore (`checkout-index`) writes
   both back as CRLF: measured, an LF-only file and a mixed CRLF/LF file both
   come back all-CRLF. Information lost at capture cannot be recovered by any
   restore. GOTCHAS #23, which said the round trip was cleared, is corrected.
   Options: (A) **raw capture** — capture and restore with conversion off,
   measured byte-exact for CRLF, LF, mixed and binary under every `autocrlf`
   value and a repo `.gitattributes`; (B) declare it a limit (undo rewrites
   line endings). **Ruling: (A).** Consequences, all in 3b.1:
   - `SessionChange` gains `capture_mode` (additive; `"raw"` for new rows,
     empty for rows written before 3b). Only raw rows are undo points for
     the log backend, and only raw rows count toward readiness: an old row
     cannot be restored byte-exactly, and nothing read it (Phase A), so
     nothing is lost.
   - The shadow index is keyed by capture mode too, so a raw capture never
     reuses a normalized index whose stat cache would keep serving the
     normalized blobs.
   - `$GIT_COMMON_DIR/info/attributes` is still honoured under the flags, so
     a repo that has one records an **incomplete** boundary (fail closed)
     rather than a row that restores wrong bytes.
   - Cost, measured on this repo (612 files): the first raw capture writes
     1.57 MB into the sidecar in 1.8 s (CRLF text no longer dedupes against
     the user's LF-normalized blobs); later captures take 46 ms and add
     nothing for unchanged files. A one-time cost per project, not per turn.
   - `reconcile` across a raw and a non-raw row is incomplete (the trees are
     not comparable), which only happens at the upgrade boundary.

##### Step 3b close — DONE (2026-11-22)

Four step commits plus the ruling-7 docs commit (`6a94806`), in plan order:
3b.1 `787dd9c` (raw capture, `index_tree`, child rows, per-worktree
readiness/boundary), 3b.2 `cf5a272` (`capture_current` on the seam, the
main-checkout protect in `_apply_pair`), 3b.3 `5470bd8` (`ChangeLogBackend` +
dispatch), 3b.4 `0183fca` (Phase B writers + the end-to-end gate). Gates:
pytest **1874**, ruff 0, `run.py --check` 14/14. No project is in Phase B
in production (non-goal held): nothing sets a phase switch except tests.

What the gates showed, beyond the plan's own list:

- The 15 apply-cursor/session-undo tests run over **both** backends
  (`tests/undo_backends.py`). The first parametrised run passed on the log
  variant **before the dispatch existed** — the copy store was answering,
  because the shared fixture fills both stores. A `log` variant now fails if
  the copy store is ever *selected* (`forbid_copy_store`), which turned 9 of
  them red until the dispatch landed. GOTCHAS records the pattern.
- The byte-exact restore test and the staged-and-modified test were each
  falsified by breaking the code (raw flags off; index restore skipped) and
  watched fail before being accepted.

Executor deviations, each justified (one amendment block, per the method):

1. **Ruling 7 (user, above)** — found by this step's audit before any code;
   it changed 3b.1's capture, not just 3b.3's restore.
2. **The dispatch moved from 3b.4 into 3b.3**, so the parametrised suites
   drive the real phase switch instead of a monkeypatched selector. One
   method; nothing in production is in Phase B, so landing it a step early
   changed no behaviour.
3. **`state_id` hashes `captured_at` too** — `(session, turn, phase,
   worktree)` repeats for the redo capture (`<turn>:undo-current`) on an undo
   after a redo, and two different states must not share an id. Still a
   function of the row alone, so no migration. The session id is a readable
   prefix (`cl1:<session>:<hash>`) so a lookup reads one log.
4. **`matches` compares tree + HEAD + `index_tree`**, not the tree alone: the
   copy store's fingerprint covers HEAD and the staged diff, and a tree-only
   match would call a worktree whose branch moved "unchanged".
5. **Phase B writers (3b.4).** §Authority handoff makes the copy store
   read-only legacy under Phase B, and the gate requires no copy-store files,
   so the writers consult the same switch: a Direct turn's guarding
   before-capture is the log's (`_capture_authoritative_change`; a row that
   is not restorable refuses the turn, the role the copy store's capture had),
   the after row stays in the turn's `finally`, and a child's capture is the
   log's and fails the step on an unrestorable row. This also answers the
   PROJECT_STATE note "make capture failures visible before anything reads
   the change log" for the before boundary; an after boundary that fails is
   an explicit incomplete row, which undo reports as incomplete.
6. **`known_boundaries` is 3-tuples only** (`(turn, phase, worktree)`), and
   only raw rows count — no 2-tuple compatibility form, because a coarse key
   is exactly the blind spot finding 2 named. Three readiness tests were
   edited for the wider key (allowed by 3b.1's gate).
7. **The project is found by its directory** for the switch
   (`ChatLoop._authoritative_change_log`); a directory that is no project's,
   or more than one project's, stays on Phase A. Step 4's operator should
   refuse to flip a project whose path another project shares.

Known costs and limits carried forward: `list_for_turn` is O(sessions) per
undo (recorded, not indexed); the first raw capture per project stores CRLF
text once (1.57 MB / 1.8 s on this repo); a repo with
`$GIT_COMMON_DIR/info/attributes` records incomplete rows and so cannot reach
readiness; a sha256 repo fails the raw capture (empty-tree id) and records
incomplete rows — fail closed in both cases.

**Step 4 — Hand off per project (DONE 2026-11-22, `2aa90c4`..`9f9a030`; live
gate ALL PASS on `opencode-go/beam-free`; close below. Was
"Retire the copy store").** Renamed because the audit below showed the
retirement cannot happen in this step: the copy store's code serves every
project still in Phase A, so this step makes the handoff *possible and
reversible*, and deletes nothing.

##### Step 4 — starting point (verified against the code 2026-11-22, after `37f639c`)

| Invariant | Owner (one writer) | Named projections / consumers |
|---|---|---|
| Which store answers for a project | `ChangeLog.is_authoritative()` over `phase.json` (`changes.py` ~1030) | `ChatLoop._authoritative_change_log` (reader, finds the project by directory); `JobRunner._capture_task_change_log` (writer side) |
| When Phase B may be set | `ChangeLog.set_phase` -> `ChangeLog.readiness` (fails closed without both enumerated inputs) | the Step 4 operator (new; supplies the inputs) |
| Which sessions can still be undone to | `retention._sessions_with_bodies` + `reachable_turn_ids` (raise `RetentionUndecidable` rather than return a partial set) | readiness's `live_session_ids` (new consumer) |
| Which boundaries the copy store knows | `WorktreeSnapshotStore.inventory()` (manifests: `session_id`, `turn_id`, `phase`, `worktree_path`, `head`, `files`, `links`, `excluded_files`; bytes copied raw by `shutil.copy2`; `index.bin` kept) | readiness's `known_boundaries` (new consumer); the backfill (new) |
| Undo/redo application | `RollbackTransaction` + the `WorktreeBackend` the phase selects | unchanged by this step |

Exists: the switch, the gate, both backends, both capture paths (3b). Does
not exist: any caller of `set_phase` outside tests, any way to enumerate the
gate's inputs, any path that turns history into log rows.

##### Step 4 — two audit findings that reshape it

1. **A project with history can never pass readiness by waiting.** Readiness
   requires a raw log row for every boundary the copy store knows, for every
   session with messages, and undo may target any message, so a pre-3b
   session stays live and unready forever. Without a bridge, Phase B is
   reachable only by projects with no history, which is no handoff at all.
   **Bridge: backfill** -- import copy-store snapshots as raw log rows. It is
   sound because the copy store saved the bytes raw (`copy2`), the index
   (`index.bin`) and HEAD, so the imported row is the same state, not an
   approximation. A snapshot with `excluded_files` imports as an
   **incomplete** row: the log's restore deletes paths the target lacks, so a
   tree missing a capped file would destroy that file on undo. Fail closed;
   such a project stays in Phase A until that session retires.
2. **§Authority handoff contradicted the code.** It said the copy store stays
   "consulted only for rows written before the switch"; 3b shipped no
   fallback (and §Authority handoff itself forbids dual reads). The code is
   right: readiness guarantees the log covers every live boundary at flip
   time, so no read under Phase B ever needs the copy store. The sentence is
   amended in place. What the copy store's legacy rows still buy is
   **reversibility** (finding 2 of the defaults table below).

##### Step 4 — ruling 5 as evidenced defaults (AGENTS.md B2, user 2026-11-22)

The user ruled the principle, not the values: policy ships as evidenced,
overridable defaults; invariants are constraints. Each row names its
evidence and what would change it.

| Question | Kind | Default | Evidence | Changes when |
|---|---|---|---|---|
| Who flips a project | policy | the operator command, dry run by default | Phase B has never run on a real project, only in tests; an automatic flip makes its first real run unattended | one real project runs Phase B through ordinary use with no incident; then an `auto_flip` setting is built (not before -- no flag without a behaviour, as ruling 3c did for the watcher) |
| What Phase B requires | **invariant** | readiness clean, inputs enumerated | it is the "cannot lose an undo point" condition | never |
| Project whose path another project shares | **invariant** | refuse | the switch is found by directory; two owners make "which switch" unanswerable | only if the switch stops being keyed by directory |
| History in the copy store | policy | backfill on flip (finding 1); capped snapshots import incomplete | the copy store saved raw bytes + index + HEAD | -- |
| Copy-store data after the flip | policy | kept read-only; its existing reachability GC still runs | nothing reads it under B; keeping it is what makes flip-back non-destructive for pre-flip turns | disk pressure evidence, then an operator purge |
| Flip back to A | policy | allowed, refused without `--accept-loss`, which lists the post-flip turns whose undo becomes unavailable (the copy store never saw them) | an exit that exists is what makes the first flip safe to try | -- |
| New projects | policy | start in Phase A | same evidence as row 1 | same trigger as row 1; flipping this default is the real retirement path |
| Copy-store code | policy | untouched in this step | Phase A projects depend on all of it | no project in Phase A and new projects default to B -- a later step |

##### Step 4 — steps

**4.1 Backfill (~0.5 session).** `ChangeLog.import_snapshot(manifest: dict,
snapshot_dir: Path, *, session_id: str) -> SessionChange`: hash the saved
files raw into a temporary index (symlinks from `links` as mode `120000`),
`write-tree`; `index_tree` from `index.bin` via `GIT_INDEX_FILE` + `write-tree`;
`base_commit` = manifest `head`; same `(session, turn, phase, worktree)` key
and `created` flag; `capture_mode="raw"`; a new additive field
`source="copy_store"` (default `"capture"`) so a backfilled row is
distinguishable in the record (AGENTS.md A2). Incomplete when
`excluded_files` is non-empty or a listed file is missing from
`snapshot_dir`. Idempotent: an existing row for the key is not duplicated.
Done-gate: (a) for a real worktree, restoring the copy-store snapshot and
restoring the backfilled row give byte-identical trees and index, including
CRLF/mixed files and a symlink; (b) a capped snapshot imports incomplete and
readiness names it; (c) re-import writes nothing.

**4.2 Readiness inputs + the operator (~0.5 session).** One function owns
the enumeration -- `sweave/workspace/handoff.py`
`readiness_inputs(project_manager, project_name) -> (live_ids, known)` from
`_sessions_with_bodies` and `inventory()`; it raises (never returns partial)
on an unloaded manager or an unreadable manifest. CLI `sweave changes
<project>` (status, dry run: readiness summary "3 of 3 sessions ready", the
backfill it would do), `--flip` (refuses a shared path; backfills, then
`set_phase(B)`), `--unflip [--accept-loss]`. Done-gate: refusal tests for
shared path / unloaded manager / capped snapshot; a flip on a scratch project
with pre-3b history succeeds only via backfill; unflip without the flag
refuses and names the turns.

**4.3 Log retention (~0.5 session).** Under Phase B the log is the record,
so it needs the reachability GC the copy store had: rows of sessions that no
longer exist are dropped, then sidecar objects no remaining row reaches are
pruned (`git prune` in the sidecar after rewriting its keep-refs, or the
equivalent). Reuses `reachable_turn_ids`; fails closed on
`RetentionUndecidable` exactly as the copy store's GC does. Dry run by
default via the 4.2 CLI. Done-gate: a deleted session's trees become
unreachable and are pruned; a live session's trees survive a GC run; an
unloaded manager refuses.

**4.4 Live gate (~0.25 session).** On the running server: a scratch project
with pre-3b history, `sweave changes --flip`, real Direct turns + one
delegated turn, undo/redo across a pre-flip and a post-flip turn, then
`--unflip --accept-loss` and an undo to a pre-flip turn on the copy store.
Byte-compare files. This is the first real Phase B run row 1 of the defaults
table waits on.

Gates for the step: pytest + ruff 0 + `run.py --check` + 4.4 recorded in the
step close.

**Explicit non-goals (Step 4).** No copy-store code deleted. No `auto_flip`
setting. No dual read or fallback. No repair of capped snapshots (they stay
incomplete). No change to Phase A behaviour. New projects keep starting in A.

**Risks (Step 4).** A backfilled tree that differs from what the copy store
would restore (4.1's byte-compare gate is the guard). A readiness input that
is silently partial (one enumerator, raising, tested with an unloaded
manager). Flip-back loss surprising an operator (the flag lists the turns
before it acts). Log GC deleting a live tree (reachability reuse plus the
fail-closed test).

##### Step 4 close — 4.1-4.3 DONE, 4.4 partial (2026-11-22)

Commits: 4.1 `2aa90c4` (backfill), 4.2 `2f35e9b` (operator + enumerator),
4.3 `049f66f` (log GC + the alternates fix), 4.4 `fb71200` (readiness fix
found by the real-project dry run). Gates: pytest **1908**, ruff 0,
`run.py --check` 14/14. Every new test was falsified (code broken on
purpose, test watched fail) before being accepted.

**4.4, what ran and what did not.** The read-only dry run ran against all
of the user's real projects. It found a real defect (below, 4) and after the
fix reports Sweave 27/27, Sublima 1/1, live-gate 3/3 sessions ready, with
**0 copy-store boundaries to backfill on any project**: the one snapshot on
disk belongs to a child run with no parent session, for a worktree that no
longer exists.

The real-turn run was then authorized by the user on a free-tier model
(2026-11-22, `scripts/change_log_step4_live.py`, commit `9f9a030`): real Direct
turns on the running server, the scratch project's model set through its own
`.sweave/config.yaml` overlay. Three free models were tried and **all were
refused upstream** (429 rate-limited twice, 400 "model unavailable"), so no
turn wrote a file. Everything that does not need the model ran live and
passed: the flip backfilled 2 copy-store boundaries, Phase B wrote no
copy-store snapshot, undo/redo across the flip were accepted (including a
pre-flip turn answered by the log) with a mixed-endings file byte-exact, and
flip-back was refused until the loss was accepted. It also found deviation 9
below.

**Fourth run, ALL PASS (2026-11-22, `opencode-go/beam-free`).** The three
refusals were the models picked, not Sweave: the user's own sessions run on
`opencode-go/beam-free`, which worked first time. Real Direct turns wrote
`note1.txt` (Phase A) and `note2.txt` (Phase B); undo/redo of the post-flip
turn and of the pre-flip turn (answered by the log) restored exactly, a
mixed-endings file stayed byte-exact, Phase B wrote no copy-store snapshot,
and flip-back named the one post-flip turn and needed `accept_loss`. After
flip-back the copy store refuses the undo through that turn ("no worktree
snapshot ledger") -- the declared loss, as designed. This is the first real
Phase B run that row 1 of the defaults table asked for; `auto_flip` stays
unbuilt until Phase B has also run through ordinary use. Every live project
was flipped back; no real project has been flipped.

**Side finding (not change-log, not fixed here):** while this ran, the
user's second server (`run.py --port 8088`) adopted the engine sidecar this
session's server (:8100) had spawned. The sidecar's callback URL is fixed at
spawn from its parent's `SWEAVE_API_URL`, so every `defer` from the 8088
session went to 8100 and 404'd ("parent delegation not found"). The cause is
`sweep_stale_sidecar` in `sweave/harness/engine.py`, which adopts "a concurrent
live server's sidecar" by design. Fixed the same day outside this plan
(sidecar slots keyed by callback URL; see PROJECT_STATE).

Executor deviations (one block, per the method):

1. **Module named `authority.py`, not `handoff.py`** -- "handoff" already
   names the session handoff (`runtime/handoff.py`); AGENTS.md A2.
2. **A listed file missing from `files/` is not a gap** -- the plan said such
   a snapshot imports incomplete; the copy store's own restore treats it as
   a deleted tracked file, and the import mirrors the restore.
3. **`import_snapshot` takes no `session_id`** -- the manifest carries it.
4. **Readiness: a live session with no known boundary is covered.** It
   marked every session with zero raw rows uncovered, so all 27 of Sweave's
   chat-only sessions would have refused the flip. The stated definition
   ("cover every boundary the copy store knows") never required that, and
   undo for such a session moves no tree under either store. The dry run
   also hid it (it never computed readiness); it now previews readiness as
   `--flip` would find it after the backfill, and a not-ready preview blocks.
5. **Undo in flight blocks a flip in either direction** -- not in the plan.
   A staged undo pins the current store's ids (`snap_...` / `cl1:...`), which
   the other store cannot resolve. Invariant, so a refusal, no flag.
6. **A flip-back that loses nothing needs no `--accept-loss`.** The plan said
   the flag is required; it is required exactly when the list it prints is
   non-empty. Same safety, no ritual.
7. **Log GC drops deleted sessions only**, not unreachable turns inside live
   sessions. That is the plan's own wording; per-turn trimming would need the
   staged-undo reasoning the copy store's GC carries, for bytes the dedup
   already makes small.
8. **The sidecar's `alternates` file was CRLF on Windows** (since Step 1):
   `write_text` in text mode, so git read the path as `objects\r`. Captures
   never noticed (they pass the object dirs in the environment); the first
   plain git command on the sidecar (4.3's keep-refs) failed. Now written and
   compared as bytes; an existing CRLF file is repaired on the next
   `ensure_store`.
9. **A redo capture is not a flip-back loss** (live finding). A Phase B undo
   of a pre-flip turn writes a `<turn>:undo-current` row, and
   `flip_back_loss` listed that turn as lost -- an operator would have been
   asked to accept a loss that is not one. With no undo in flight (already a
   blocker), nothing can still need it; `undo_current` rows are skipped.
   Re-run live: 2 listed turns became the 1 genuine post-flip turn.

Known limits carried forward: the dry-run preview is optimistic about an
import that then fails (it records an incomplete row and `set_phase`
refuses for real); a turn in flight during a flip is not detected (the CLI
cannot see the server's memory; its rows still land through the turn's
`finally`).

**Step 5 — The faithful "what changed" projection (1 session).** In the first
consumer set by ruling (2026-09-27). The log knows exactly what changed, so
the projection can render real per-path diffs instead of today's capped,
sampled `metadata.tools` rows, and the session-usage tool breakdown stops
being an estimate. Two honest limits to state in the plan's own gate: the log
is faithful about **files**, while "which tool" stays exactly as precise as
the persisted tool stream is (raising those row caps is a separate decision,
and those rows are display data, not prompt data); and pre-log turns keep
their compacted rows, so the projection merges both sources — the same lazy
shape as the shipped legacy-history handling.

## Explicit non-goals

- Not a VCS. The log is a per-session rollback record, not history.
- No watcher-dependent guarantee. Watcher off by default; reconciliation is
  the guarantee.
- No capture of gitignored paths (lifecycle ruling 18 stands).
- No age-based expiry of undo points (lifecycle ruling 19 stands).
- No redesign of the transaction machinery beyond relocating it.
- No change to the merge policy, and none of this may merge anything.

## Risks

- **The shadow index could be slower or leakier than expected** on huge
  trees or with hardlinked/sparse checkouts. Step 0 measures it; the current
  copy-based store stays until the log is authoritative, so a bad probe costs
  a plan, not a regression.
- **Two sources of truth during the overlap** (copy store + tree log) is the
  dangerous window. It ends only when Step 4 completes the handoff. The
  overlap is governed by ONE switch, not a per-session exception (see
  §Authority handoff below): while it is unset, the copy store serves undo
  everywhere and the log is write-only; the switch is set per project, and
  only when a named query says every live session in that project has log
  records. There is deliberately no "the log is authoritative *unless* this
  session still has copy records" rule — that is a per-session conditional,
  and a rule that is sometimes false is a rule that stops being read.
- **Attribution is best-effort for `bash`**, which writes wherever it likes —
  the same known limit as the 2026-09-26 tool-ledger idea. Reconciliation
  covers the gap; it cannot attribute, only detect.
- **A sidecar store means we own its GC.** The ruling removes our data from
  the user's repo, and with it git's free reachability sweeping. A store that
  only ever grows is the failure mode, so reachability GC over the log is a
  requirement of Step 4, not a nice-to-have — and until it lands, the store
  grows monotonically.

## Rulings and open questions

Answered 2026-09-27 (recorded above, each with its reasoning):

1. **Object placement — SIDECAR, with alternates.** Reasoning in §Storage: our
   refs would be publishable by `git push --mirror`, our durability would be
   coupled to the user's ref maintenance, and their `git count-objects` would
   grow for no reason of theirs. Cost accepted: we own reachability GC.
2. **Granularity — agnostic record, turn-end boundaries.** Reasoning in
   §Granularity, including the two code gaps it surfaced in the capture path.
3. **First consumer set — undo/redo PLUS the faithful "what changed"
   projection** (Step 5). The permission-attribution comparison ("allowed to
   touch" vs "did touch") stays a separate ruling when it is cheap to ask,
   because it is the more interesting one and wants its own yes.

Answered by the Step 0 probe and **ruled by the user (2026-09-27)**;
measurement in §Step 0 close:

3a. **Shadow-index seeding — PERSIST one index per worktree, keyed by its
    path, deleted with the worktree.** The plan specified `read-tree --empty`;
    measured, that is the slow arm (2,752 ms at 20k files vs 252 ms reusing a
    persisted index, identical tree). **Ruling:** the index lives in the
    sidecar, named for the worktree's real path plus a fingerprint of its git
    dir; a path that no longer exists means the worktree is gone, so the index
    goes with it. A `--force` checkout deliberately does NOT invalidate it —
    that is ordinary worktree state, and `add -A .` re-reads whatever changed,
    which is the whole reason the stat cache is worth keeping. The rejected
    alternative was invalidating on any HEAD move: it would be safer against a
    stale index and would pay the full re-hash immediately after an undo,
    which is the moment we least want to be slow. Staleness is bounded because
    a wrong index entry still has to match the file's current stat to survive
    `add -A .`.
3b. **The mechanism's win is BYTES, not milliseconds.** "write-tree in
    milliseconds" was true and beside the point: the cost is building the
    index. Recorded so no future session re-derives the wrong claim.
3c. **Watcher default — OFF.** Reconciliation detects everything (41/41 paths,
    zero sha mismatches, no trust in the event stream) while the tool stream
    missed *every* `bash` write. Detection is therefore already solved, and a
    watcher's only remaining value is **attributing** foreign writes. The
    `ReadDirectoryChangesW` burst was not measured and this ruling does not
    need it; if a real foreign-write case ever appears, that is the probe to
    run before turning it on.
3d. **The two new limits are ACCEPTED and DECLARED, not engineered around.**
    An exec-bit change is invisible under `core.fileMode=false`, and a rename
    into a gitignored name leaves the ledger. Both belong in the ledger's own
    contract, beside ruling 18's already-accepted "an ignored file the turn
    deleted is not restored". Recording mode bits ourselves would reopen the
    byte/ownership complexity this plan exists to delete.
3e. **Unresolvable attribution paths are DROPPED and COUNTED.** A tool event
    whose `filePath` does not resolve against the worktree contributes to an
    `attributed_unresolved` tally rather than to `attributed_paths`. The
    consequence is the point: `attributed_paths` is a set of real paths, and
    the gap stays visible instead of being a string that names nothing.
    (Expanding relative paths against the turn cwd was the alternative; the
    envelope records a cwd, so it remains available if this proves too lossy.)

Still open, and deliberately not pre-decided:

5. **RESOLVED 2026-11-22 as evidenced defaults** (AGENTS.md B2, user-locked
   principle): see "Step 4 — ruling 5 as evidenced defaults". The original
   proposal, kept for the record: **When the copy store retires** — per
   project, gated on the log being authoritative for every live session in
   that project, with the copy store left on disk and read-only as the
   fallback for anything not yet migrated, never destroyed. The gate is a
   correctness condition, not a convenience: the two-sources-of-truth window
   is the plan's top risk. Sharpened by §Authority handoff: the gate is a
   readiness query that is a **Step 1 deliverable**, not a Step 4 surprise.

Closed by this round: 3c (watcher off), 3d (limits accepted), 3e (drop and
count). Questions 6-8 from the probe are these three rulings; nothing else
from the probe's findings is outstanding, so **Step 1 is unblocked**.

## Relationship to the session lifecycle plan

Steps 0-4 of that plan are closed. This plan takes over the recovery
*substrate* those steps stand on, and its §Failure policy replaces ruling 22.
The lifecycle plan's Step 5 (wider event vocabulary, stream-hold matrix) and
Step 6 (migration, live scenario) are not blocked by this and not sequenced by
it — their order is a planning-round call.
