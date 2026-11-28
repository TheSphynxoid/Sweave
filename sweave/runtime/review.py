"""Who may judge what: the reviewer → review-target link.

The question this answers: which record does a reviewer's verdict
judge? Slash-commands run 2 (2026-11-26): the backstop reviewer
finished, found a blocking bug, and had no way to file its verdict.
The verdict route existed (M2.2, with fix rounds), but no agent tool
reached it, so the reviewer used ``escalate`` to an orchestrator
whose turn had long ended, and nobody read it.

Owner: :func:`review_target_of`. The target is derived from the
*caller's own record* (its parent), never named by the caller, so a
reviewer cannot judge a record it was not started on, and an
implementer cannot judge itself. The verdict tool route
(``POST /api/mcp/verdict``) is the one consumer that decides. The
specialist runtime's ``review_target`` run field only decides whether
the engine *offers* the tool (a projection; the route still decides).
"""

from __future__ import annotations

from typing import Any


def is_reviewer_agent(agent_name: Any) -> bool:
    """True for the reviewer role: seed ``reviewer`` or a
    ``reviewer-*`` / ``reviewer_*`` custom agent."""
    name = str(agent_name or "").strip().lower()
    return name == "reviewer" or name.startswith(("reviewer-", "reviewer_"))


def offers_verdict(delegation: Any) -> str | None:
    """The parent id a reviewer delegation may judge, for offering the
    tool; ``None`` when the tool should not be offered.

    Only the shape of the caller's own record: a reviewer with a parent
    that is not a chat turn. Whether that parent is still waiting in
    ``review`` is the route's call (:func:`review_target_of`).
    """
    if not is_reviewer_agent(getattr(delegation, "agent", None)):
        return None
    parent = getattr(delegation, "parent_task_id", None)
    if not isinstance(parent, str) or not parent or parent.startswith("chat-"):
        return None
    return parent


def review_target_of(caller: Any, store: Any) -> tuple[Any | None, str | None]:
    """``(target, None)`` when *caller* may file a verdict now, else
    ``(None, rejection)`` with a ``rejected:`` contract line.
    """
    if not is_reviewer_agent(getattr(caller, "agent", None)):
        return None, (
            "rejected: only a reviewer can file a verdict "
            "(state your findings in your final summary, or use escalate)"
        )
    parent_id = getattr(caller, "parent_task_id", None)
    target = store.get(parent_id) if parent_id else None
    if target is None or getattr(target, "kind", "task") == "chat":
        return None, (
            "rejected: this review has no finished task to judge "
            "(give your verdict in your final summary)"
        )
    if getattr(target, "status", None) != "review":
        return None, (
            f"rejected: {target.delegation_id} is no longer waiting for review "
            f"(status {target.status}); give your verdict in your final summary"
        )
    if getattr(target, "verdict", None) is not None:
        return None, (
            f"rejected: a verdict is already on record for {target.delegation_id} "
            "(do not call verdict again)"
        )
    return target, None
