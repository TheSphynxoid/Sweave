"""Worktree routes (list, clean, remove)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from sweave.security import UnsafeIdentifier
from sweave.timestamps import stamp
from sweave.web.deps import get_state
from sweave.web.state import AppState

router = APIRouter()


@router.get("/api/worktrees")
async def list_worktrees(state: AppState = Depends(get_state)):
    worktrees = state.worktree_manager.list_worktrees()
    return {
        "worktrees": [
            {
                "path": str(wt.path),
                "branch": wt.branch,
                "task_id": wt.task_id,
                "agent": wt.agent_name,
                "created_at": stamp(wt.created_at),
                "pr_url": wt.pr_url,
            }
            for wt in worktrees
        ]
    }


@router.post("/api/worktrees/clean")
async def clean_worktrees(state: AppState = Depends(get_state)):
    worktrees = state.worktree_manager.list_worktrees()
    for wt in worktrees:
        state.worktree_manager.remove_worktree(wt.task_id, wt.agent_name, force=True)
    pruned = state.worktree_manager.prune()
    await state.publish("worktrees_cleaned", {"count": len(worktrees), "pruned": pruned})
    return {"success": True, "cleaned": len(worktrees), "pruned": pruned}


@router.delete("/api/worktrees/{task_id}/{agent_name}")
async def remove_worktree_endpoint(
    task_id: str, agent_name: str, state: AppState = Depends(get_state)
):
    # 2026-10-02 security pass: both path params become filesystem
    # paths inside remove_worktree — validate at the route so a
    # traversal-shaped pair is a 400, never a git --force target.
    try:
        from sweave.security import require_safe_identifier

        require_safe_identifier(task_id, field="task_id")
        require_safe_identifier(agent_name, field="agent_name")
    except UnsafeIdentifier as e:
        raise HTTPException(400, str(e)) from e
    success = state.worktree_manager.remove_worktree(task_id, agent_name, force=True)
    if success:
        await state.publish(
            "worktree_removed", {"task_id": task_id, "agent": agent_name}
        )
    return {"success": success}
