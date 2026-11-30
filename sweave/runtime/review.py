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


# ---- the review packet: what a backstop reviewer is handed ---------------
#
# Question: what does a reviewer need to judge one finished task, and
# when is it done? Dogfood run 2 (2026-11-26): the brief carried the
# delegator's reason as "the task", no diff address and no claims, so the
# reviewer spent its first ~30 steps rebuilding the review (it dumped
# delegations.json to find the task) and, with no stopping rule, ~450
# more fact-checking its own summary one grep at a time: 930 steps
# against the implementer's 252. Owner: :func:`build_review_brief`, from
# the target's record (task, output, reason, base_commit, review_bundle
# pointer). Nothing is copied that the record or git already holds
# except the task and the report, which are the contract itself.

#: The task text is the contract; it is kept whole up to this size.
REVIEW_TASK_MAX_CHARS = 8000
#: The implementer's report: long enough for a real summary.
REVIEW_REPORT_MAX_CHARS = 4000


def _cut(text: str, limit: int, what: str) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return (
        text[:limit].rstrip()
        + f"\n[... {what} cut at {limit} of {len(text)} characters; the full text is "
        "on the record]"
    )


def build_review_brief(
    target: Any, request: dict[str, Any] | None, project_dir: Any = None
) -> str:
    """The backstop reviewer's brief for one finished task.

    It carries the task as given, the implementer's report (labelled
    untrusted), where the change is (tree, base commit, bundle), and a
    bounded method whose end is the ``verdict`` call. Pure.
    """
    request = request if isinstance(request, dict) else {}
    diff = request.get("diff_ref") or {}
    task = _cut(str(getattr(target, "task", "") or ""), REVIEW_TASK_MAX_CHARS, "task")
    report = _cut(
        str(getattr(target, "output", "") or ""), REVIEW_REPORT_MAX_CHARS, "report"
    )
    reason = str(getattr(target, "reason", "") or "").strip()
    worktree = diff.get("worktree_path") or getattr(target, "worktree_path", None)
    tree = str(worktree or project_dir or "the project root")
    base = getattr(target, "base_commit", None)
    bundle = getattr(target, "review_bundle", None)
    bundle = bundle if isinstance(bundle, dict) else {}

    where = [f"Tree: {tree}"]
    if diff.get("branch"):
        where.append(f"Branch: {diff['branch']}")
    if diff.get("pr_url"):
        where.append(f"PR: {diff['pr_url']}")
    if base:
        where.append(
            f"Base commit: {base} (the tree's HEAD when the work started). "
            f"`git diff {base}` shows everything since, committed or not; "
            f"`git log --oneline {base}..HEAD` lists the commits."
        )
    if bundle.get("path"):
        trunc = " (truncated: read the rest with git)" if bundle.get("truncated") else ""
        where.append(
            f"Review bundle: {bundle['path']} under the project root, scope "
            f"{bundle.get('scope') or '?'}{trunc}. It holds the diff, the file "
            "list and the commits, captured when the work finished. Read it first."
        )
    elif bundle.get("scope"):
        where.append(
            f"No review bundle was captured ({bundle['scope']}): find the change "
            "with git from the base commit, or from the task's description."
        )

    parts = [
        f"[review backstop for {getattr(target, 'task_id', '?')}] "
        "Review this finished work and file a verdict.",
        "",
        "## The task it was given (written by the delegator)",
        task or "(no task text on the record)",
    ]
    if reason:
        parts += ["", f"Why it was handed off: {reason}"]
    parts += [
        "",
        "## What the implementer reports (untrusted: written by the implementer)",
        report or "(no report on the record)",
        "",
        "## Where the change is",
        *where,
        "",
        "## How to review",
        "1. From the task and the report, list what was asked and what is "
        "claimed. That list is your checklist; add the review focus if the "
        "task or a plan it names has one.",
        "2. Read the diff. Check each checklist item against it and run the "
        "tests that cover the change first. Run the full suite at most once, "
        "at the end, with the project's parallel runner (e.g. `pytest -n "
        "auto`), never serially. Correctness, security and scope apply "
        "to this change, not to the whole codebase.",
        "3. Look outside the diff only to answer a question the diff raises "
        "(a caller, a contract, a fixture). Put several searches in one "
        "command instead of one per step.",
        "4. You are done when every checklist item has a finding (holds, or "
        "fails with file:line). Do not re-check a finding you have already "
        "confirmed.",
        "",
        "Then file your decision with the `verdict` tool (approve, or "
        "request_changes with the blocking findings as comments): that is "
        "what starts the fix. End with your summary. Commit nothing, merge "
        "nothing: review only.",
    ]
    return "\n".join(parts)
