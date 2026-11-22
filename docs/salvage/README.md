# Salvaged worktree diffs

Uncommitted work recovered from stale delegation worktrees before they were removed
(2026-11-22). Both were cut from `4688f03` and touch only `sweave/web/routers/delegations.py`.
Everything else dirty in those worktrees was already on master (line endings aside).

| Patch | Source worktree | What it holds |
|---|---|---|
| `be46b2af-review-routes.patch` | `.worktrees/be46b2af-backend-specialist` | REVIEW_FEATURE_PLAN step 1: `GET /api/delegations/{id}/review-bundle`, `PATCH .../verdict`, `POST .../request-review`, `_fold_verdict_summary`. The only copy; that plan stalled 2026-09-18/19. |
| `8e9c62de-review-routes.patch` | `.worktrees/8e9c62de-backend-specialist` | A smaller earlier variant (~35 lines) of the same area. |

These are reference material, not a plan of record. Before reviving the review feature,
re-plan against current code (`docs/REVIEW_FEATURE_PLAN.md`), then:

```bash
git apply --3way docs/salvage/be46b2af-review-routes.patch
```

As of `2bbb551` the be46b2af patch still applies cleanly.
