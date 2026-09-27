# Session change log: one record of what a session changed, and what undoes it

Status: draft (2026-09-27). Proposed by the user during the Step 4 close;
supersedes ruling 22 of `docs/SESSION_LIFECYCLE_PLAN.md` (§Failure policy).
No code changes until Step 0's probe gate passes.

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

## Storage design (to be confirmed in Step 0)

- **Shadow index.** `GIT_INDEX_FILE=<tmp> git read-tree --empty && git add -A
  . && git write-tree` yields a tree of the worktree *including* untracked
  non-ignored files, without touching the real index. This is the technique
  `git stash -u` uses, and it is what makes scope and dedup both free.
- **Where the objects live.** Either the worktree's own object store (refs
  under a private namespace, so `git gc` reclaims them) or a sidecar object
  dir. Open question for the planning round; the trade-off is locality and
  tooling convenience versus not touching the user's repo at all.
- **The ledger's own footprint disappears.** With objects in the object store
  rather than files in the worktree, the "exclude the ledger's own root from
  status and inventory" trap (GOTCHAS, session-lifecycle #2) largely
  evaporates.
- **Compatibility.** A session with only `.sweave/snapshots` records stays
  readable; lazy migration, per the standing ruling (nothing rewrites old
  rows, no ledger is destroyed).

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

**Step 1 — Record (1 session).** `sweave/workspace/changes.py`: the
`SessionChange` record, capture at turn boundaries, the query API, object
placement. Reads only; nothing applies.

**Step 2 — Attribute + reconcile (1 session).** Tool-stream attribution into
`attributed_paths`; the reconciliation diff as the authority; the optional
watcher behind a flag, off by default.

**Step 3 — Apply (1.5 sessions).** Undo/redo over the log, child-worktree
lifecycle, branch rewind, created-in-range removal. The transaction half
moves here from `chat/loop.py`.

**Step 4 — Retire the copy store (1 session).** `WorktreeSnapshotStore`'s file
copying, the byte caps, `excluded_files`, and the byte-budget machinery go
away once the log is authoritative. Retention simplifies to "which trees are
still reachable". Nothing is deleted while a session can still undo.

**Step 5 — Consumers and UI (1+ sessions).** The other tracking the user asked
for, once the log exists: a faithful "what changed" projection for chat tool
rows, "what did this turn touch" against "what was it allowed to touch", and
a degraded-rollback notice in the composer. Each is a separate ruling.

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
  dangerous window. It ends only when Step 4 retires the copy store; nothing
  in Steps 1-3 may treat the log as authoritative for a session that still
  has copy-store records.
- **Attribution is best-effort for `bash`**, which writes wherever it likes —
  the same known limit as the 2026-09-26 tool-ledger idea. Reconciliation
  covers the gap; it cannot attribute, only detect.
- **Objects in the user's repo** may surprise operators who run `git gc`
  expecting our data to be untouched. The placement question in §Storage is
  unresolved for exactly this reason.

## Open questions for the planning round

Each needs a user ruling; none is decided here.

1. **Object placement** — the worktree's own object store (free GC, visible
   in the user's repo) or a sidecar dir (invisible, needs its own GC).
2. **Granularity** — one tree per turn boundary, or per significant event
   within a turn (finer undo points, more objects, more bookkeeping)?
3. **Scope of the first consumer set** — undo/redo only, or also the chat
   tool-row projection and the permission-attribution question in Step 5.
4. **Watcher default** — off until a real foreign-write case demands it, or
   on for Direct worktrees?
5. **When the copy store retires** — per project on first use of the log, or
   only once every session on disk has a log record?

## Relationship to the session lifecycle plan

Steps 0-4 of that plan are closed. This plan takes over the recovery
*substrate* those steps stand on, and its §Failure policy replaces ruling 22.
The lifecycle plan's Step 5 (wider event vocabulary, stream-hold matrix) and
Step 6 (migration, live scenario) are not blocked by this and not sequenced by
it — their order is a planning-round call.
