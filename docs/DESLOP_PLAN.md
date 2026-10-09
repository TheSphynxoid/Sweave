# De-slopification — plan of record

Status: executing 2026-10-09. When every step and gate is green, **this file is deleted** (ruling 3) — its completion record lives in `PROJECT_STATE.md`.

## Question

"What cruft exists that the substrate is better without, and what does the substrate already own?" (anti-confusion A1). This plan removes only verified-unreferenced code and *classifies* (does not fix) silent exception swallows. Audit method: AST dead-def scan + token census + grep verification; scan source was a pruned walk (`.sweave`, `.worktrees`, caches excluded).

## User-locked rulings (2026-10-09)

1. **Run the full pass through** — scope B: dead code + swallow triage.
2. **Sequencing: only committed files.** The uncommitted security pass (2026-10-02) is untouched; defs in files it modified are skipped and recorded. Its commit is the executor's/user's call, not this plan's.
3. **Self-deletion:** when the plan is fully completed, `docs/DESLOP_PLAN.md` is deleted — a plan documenting a cleanup is itself slop once the cleanup lands. The completion record lives in `PROJECT_STATE.md`.

## Starting point

Verified 2026-10-09. "Zero-ref" = the name appears exactly once repo-wide (its own definition), tests included.

Dead Python defs (host file clean in `git status` → deletable):
- `sweave/chat/tools.py:183` `_first_str`, `:372` `_capped_ks`
- `sweave/credentials.py:103` `_explicit_env_key`
- `sweave/stats/ledger.py:61` `_int`
- `sweave/api/projects.py:40` `ChildSessionCreate` (pydantic model, never a request body)
- `sweave/runtime/delegation_archive.py:48` `archive_group_entry` (superseded by `archive_group_entry_from_records`, used at :253/:377)
- `sweave/runtime/specialist_runtime.py:2683` `_list_opencode_user_ids_raw` (host file clean — `specialist_store.py` is the modified sibling)

Verify-then-fix (zero-ref but public-named; owner checked *before* delete):
- `sweave/runtime/mcp_config.py:575` `has_managed_sweave_block` (introduced M1.6 step 3, `95df0f3`)
- `sweave/runtime/worktree_base.py:69` `ensure_worktree_base` (introduced M1.9 step 2, `01cfef7`)

Dead UI exports/components (`sweave-web/src` clean in `git status`):
- `sweave-web/src/pages/stats/primitives.tsx:68` `fmtCostShort`
- `sweave-web/src/components/CustomColorEditor.tsx:193` `applyCustomColorChange`
- `sweave-web/src/pages/chat/MessageList.tsx` `MessageList` (+`MessageListProps`) — whole file if nothing else in it is used
- `sweave-web/src/components/ProjectSwitcher.tsx` `ProjectSwitcher` — whole file
- `sweave-web/src/utils/cn.ts` `generateId`, `debounce` (misplaced utilities; `cn` itself stays)
- Type-only candidates to verify before touching: `TooltipPrimitive` (ui/tooltip.tsx), `WSEventName` (context/wsInvalidations.ts), `ModelConfig` (types/index.ts)

Protected (dead by design — NOT slop):
- `sweave/workspace/changes.py:933` `change_log_for` — the change-log plan's Phase B seam ("records only, nothing reads it yet" is the plan). **Do not delete.**

Skipped (host file carries uncommitted security-pass/engine changes):
- `sweave-engine/src/retry.js` `isRetryableStatus` — `retry.js` is `M`.

### Invariants and owners

- Dead-code removal touches no live invariant — every target is re-verified zero-ref (incl. `getattr`/string access) at edit time (C1: evidence before the delete).
- `change_log_for`'s owner is the session-lifecycle/change-log plan (Phase B seam) — protected.
- `has_managed_sweave_block` / `ensure_worktree_base`'s owner is determined in step 1 before any delete; if a replacement exists, the old one goes.
- The uncommitted security working tree is owned by its executor session — this plan never writes those files (§ sequencing ruling 2).

## Steps

### Step 1 — Python dead defs (est. small)
Re-verify zero refs per target at edit time; check the two verify-then-fix owners; delete.
Done-gate: `python -m pytest tests/ -q` green; `ruff check .` 0 errors. Commit message states the question + invariant owner.

### Step 2 — Dead UI exports/components (est. small)
Re-verify per target (incl. lazy-import and type-only candidates), delete.
Done-gate: `cd sweave-web && npm test` all green + `npm run build` green. Commit.

### Step 3 — Swallow triage, classification only (est. medium)
Extract the ~77 `except: pass` sites (±context) from `specialist_runtime.py` (29), `job_runner.py` (25), `chat/loop.py` (23); classify **intentional best-effort** (cleanup, dead-socket sends, optional feature) vs **defect** (swallows a logic error, not an environment error). Deliver the defect list to `PROJECT_STATE.md` known-issues.
Done-gate: classification table in `PROJECT_STATE.md`. Commit.

### Step 4 — Close out and self-delete
Update `PROJECT_STATE.md` (de-slop line, skipped items, deferred swallow fixes) and `docs/GOTCHAS.md` (the `.sweave` snapshot store contains full repo copies and trips repo-wide scans — prune it in any scan). No `DESIGN.md` change (no behavior/wiring change). Then delete this file and commit.

## Explicit non-goals

- No swallow *fixes* — they land in files the uncommitted security pass touched (`job_runner.py`, `chat/loop.py`); deferred, recorded in `PROJECT_STATE.md`.
- No dependency adoption (no vulture install; the AST scan suffices — §8 untouched).
- No `change_log_for` deletion; no write to any uncommitted security-pass file; no commit of that pass.
- No doc-reference audit beyond the gotcha note (planning-session territory).
- No test deletion beyond what becomes orphaned by a removed component file.

## Risks

- A "zero-ref" target may be reached dynamically (`getattr`, `__all__`, string keys). Mitigation: per-target grep at edit time including those patterns; the test suite is the net.
- Deleting a component file can orphan a test or route reference. Mitigation: vitest + build gate after step 2.
- Swallow classification can misjudge intent. Mitigation: classification only; fixes deferred with evidence recorded.
