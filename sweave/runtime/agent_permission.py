"""Opencode-native permission profiles for Sweave's two roles.

Two roles, three managed agents (rendered into the per-project opencode.json
``agent`` map by ``runtime/mcp_config.py``; pinned per message by
``SpecialistRuntime``):

* **sweave-orchestrator** -- the user-facing conversational
  supervisor. Denies native subagent spawning (``task``), the native
  ``question`` tool (M1.11: Sweave owns the Q&A surface via the
  ``ask_human`` MCP tool; the native tool would stall the headless
  serve with no Sweave interception), and git-mutation bash on the
  user's checkout. Keeps the sweave MCP tools (defer /
  list_specialists / ask_human / escalate): the orchestrator is
     their primary consumer.
* **sweave-orchestrator-direct** -- the user-selected Direct mode
  variant. It keeps the orchestrator delegation surface but denies
  bash, allowing implementation edits only inside the session worktree.
* **sweave-specialist** -- implementation workers in disposable
  worktrees. Denies ``task`` (no native sub-subagents outside the
  DelegationManager), ``question`` (same M1.11 replacement), and
  ``sweave_defer`` / ``sweave_list_specialists`` /
  ``sweave_ask_human`` (no orchestration tools: specialists do the
  work themselves). Explicit per-tool denies (NOT the ``sweave_*``
  wildcard) so ``sweave_escalate`` stays allowed: a blocked
  specialist escalates to the orchestrator instead of failing
  silently. No git deny: specialists commit freely in their
  branches per the commit-authority map (2026-09-04).

Shape note: this is the opencode per-agent ``permission`` block
(``{tool: action | {pattern: action}}``). An earlier revision
emitted ``{"bash": {"*": [...]}}`` (a list value) nested inside the
``mcp.sweave`` server entry -- doubly dead: the schema only allows
action/object values, and unknown keys inside an MCP server entry
are stripped (``additionalProperties: false``), so the M1.9 profile
never took effect anywhere (confirmed against the live
``GET /config`` 2026-09-09). Profiles now render here and are
consumed as ``agent.<name>.permission``.
"""

from __future__ import annotations

from typing import Any

# The orchestrator's git-mutation deny list. Globs are matched by
# opencode's permission system against the parsed command; the list
# below covers every git mutation the orchestrator must NOT perform
# on the user's checkout.
ORCHESTRATOR_BASH_DENY: tuple[str, ...] = (
    "git commit*",
    "git merge*",
    "git push*",
    "gh pr merge*",
    "git rebase*",
    "git reset --hard*",
)

# MCP tool-name prefix for the sweave server. Opencode exposes MCP
# tools as ``{server}_{tool}`` (verified: ``sweave_list_specialists``
# in a live session's parts). M1.11: specialists deny the
# orchestration tools explicitly (not via wildcard) so
# ``sweave_escalate`` stays allowed. Kept for backward-compat
# imports; new code should use the explicit deny sets below.
SWEAVE_MCP_TOOL_PATTERN = "sweave_*"

# Native opencode tools Sweave replaces. ``question`` is denied on
# both roles (M1.11): the headless serve has no UI to answer it and
# Sweave never intercepts it, so it would stall/drop the turn. The
# Sweave-owned replacements are ``ask_human`` (blocking human
# question) and ``escalate`` (specialist -> orchestrator notice).
NATIVE_QUESTION_TOOL = "question"
DIRECT_ORCHESTRATOR_AGENT_NAME = "sweave-orchestrator-direct"


def orchestrator_mode_notice(
    mode: str,
    *,
    worktree_path: str | None = None,
    branch: str | None = None,
) -> str:
    location = ""
    if worktree_path:
        location = (
            f" Dedicated session workspace (tool working directory): {worktree_path}."
            " Resolve relative tool paths from this directory; use paths such as "
            "`sweave-web/src/...` or the exact absolute workspace path. "
            "Do not prefix tool paths with `.worktrees` or the project root."
        )
        if branch:
            location += f" Branch: {branch}."
    if mode == "direct":
        return (
            "[sweave: session mode=direct. The user explicitly enabled "
            "direct implementation for this session. Implement the "
            "requested code changes yourself with edit/write in the "
            "dedicated session workspace; do not defer implementation "
            "to a specialist. Bash remains denied. Do not merge or "
            f"push.{location}]"
        )
    return (
        "[sweave: session mode=orchestrate. Do not edit or write "
        "implementation files and do not run commands yourself; "
        "delegate implementation work to a specialist. Read-only "
        "inspection remains available.]"
    )


# Specialist-explicit denies (M1.11). Replaces the old ``sweave_*``
# wildcard: defer / list / ask_human / hand_off / report_back stay
# denied (orchestration only), escalate stays allowed (blocked specialists must reach
# the orchestrator).
SPECIALIST_SWEAVE_DENIES: tuple[str, ...] = (
    "sweave_defer",
    "sweave_list_specialists",
    "sweave_ask_human",
    "sweave_hand_off",
    "sweave_report_back",
)


def render_agent_permission_profile(
    *, is_orchestrator: bool, direct: bool = False
) -> dict[str, Any]:
    """Render the opencode per-agent ``permission`` block.

    Orchestrator:
        ``{"task": "deny", "question": "deny", "bash": {"git commit*": "deny", ...}}`` --
        no native subagents, no native question tool (M1.11 Sweave
        replacement), no git mutation on the user's checkout.
        File reads/writes stay at the default (allow): the
        orchestrator keeps file access by user ruling 2026-09-09.

    Specialist:
        ``{"task": "deny", "question": "deny", "sweave_defer": "deny",
        "sweave_list_specialists": "deny", "sweave_ask_human": "deny"}`` --
        no native subagents, no native question, no orchestration
        tools. ``sweave_escalate`` stays allowed (specialist ->
        orchestrator notice). Git (incl. commit) stays allowed:
        specialists commit in their disposable branches.
    """
    profile: dict[str, Any] = {
        # Native opencode subagent spawning is denied on every
        # sweave-managed session. The defer path (MCP) is the only
        # way to spawn work; the DelegationManager enforces depth /
        # loop / budget on it.
        "task": "deny",
        # M1.11: native question tool replaced by Sweave Q&A
        # (ask_human blocking question + escalate notice). The
        # headless serve cannot answer it and Sweave never
        # intercepts it.
        NATIVE_QUESTION_TOOL: "deny",
    }
    if is_orchestrator:
        profile["bash"] = (
            "deny" if direct else {pat: "deny" for pat in ORCHESTRATOR_BASH_DENY}
        )
        if direct:
            profile["edit"] = {"*": "allow"}
    else:
        for tool_name in SPECIALIST_SWEAVE_DENIES:
            profile[tool_name] = "deny"
    return profile
