"""The slash-command registry (slash-commands plan Task 2).

One registry answers "which commands exist for this session and
whether each is available" — the owners table in
``docs/superpowers/specs/2026-11-23-slash-commands-compact-design.md``:
``sweave/chat/commands.py`` owns that question; the list route, the
message route and the UI menu are consumers.

Built-ins ship here (``BUILTIN_COMMANDS``); only ``/compact`` exists
today (native engine only), and the registry is built to take more
(``/help``, ``/model``, ``/clear`` are the obvious later candidates).
Skills are discovered from ``discover_skills`` — the SAME source every
turn's context already uses (project, global, built-in roots; never a
path from a request), so the menu can never offer a skill the context
would not have loaded.

A built-in name SHADOWS a skill of the same name: the shadowed skill
is still listed (so the user can see it), marked unavailable with the
reason, and ``resolve_command`` answers with the built-in.

Skill bodies are read with ``read_skill_body`` at SEND time (L2 fetch,
progressive disclosure) — the list route never reads a body, so
listing a hundred skills costs one index pass.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from sweave.chat.context import discover_skills
from sweave.engine.protocol import ENGINE_HARNESS_NAME

__all__ = [
    "BUILTIN_COMMANDS",
    "Command",
    "compose_skill_prompt",
    "list_commands",
    "resolve_command",
    "session_harness",
]

#: The built-in command surface. ``/compact`` compacts the session now;
#: the optional args are the focus text ("keep the API decisions").
#: Adding a built-in means adding it here AND teaching
#: :func:`_builtin_availability` (its engine/turn constraints) plus the
#: send route's dispatch — the registry is the single place that
#: answers "does this exist".
BUILTIN_COMMANDS: dict[str, str] = {
    "compact": (
        "Summarize the conversation so far to free context. "
        "Optional: what to focus on."
    )
}

#: Ruled reasons (design doc Global Constraints): the exact strings the
#: menu shows and the send route answers with.
REASON_NOT_NATIVE_ENGINE = "compaction needs the native engine"
REASON_TURN_ACTIVE = "a turn is running"


@dataclass(frozen=True)
class Command:
    """One command row as the menu and the send route see it."""

    name: str
    kind: Literal["builtin", "skill"]
    description: str
    available: bool
    reason: str | None


def _builtin_availability(
    name: str, harness: str | None, turn_active: bool
) -> tuple[bool, str | None]:
    """Whether a built-in may run right now, and why not.

    ``compact`` is native-engine only (the engine owns compaction; a
    compaction is a record on the engine session) and never while a
    turn is active. A future built-in that has no constraint simply
    stays available; extend this function when one gains a constraint.
    """
    if name == "compact":
        if harness != ENGINE_HARNESS_NAME:
            return False, REASON_NOT_NATIVE_ENGINE
        if turn_active:
            return False, REASON_TURN_ACTIVE
    return True, None


def list_commands(
    *,
    project_dir: Path | None,
    harness: str | None,
    turn_active: bool,
) -> list[Command]:
    """The command list for one session: built-ins first (sorted),
    then skills (sorted).

    * ``project_dir`` — the session's project root; skills are
      discovered from it exactly as a turn's context would
      (``discover_skills``: project -> global -> built-in package
      root). ``None`` keeps the global + built-in roots.
    * ``harness`` — the harness name the session's next orchestrator
      turn would use (:func:`session_harness`). ``compact`` is
      unavailable when it is not the native engine.
    * ``turn_active`` — whether a turn is running for the session.
    """
    skills, _skipped = discover_skills(project_dir)
    builtin_names = set(BUILTIN_COMMANDS)

    commands: list[Command] = []
    for name in sorted(BUILTIN_COMMANDS):
        available, reason = _builtin_availability(name, harness, turn_active)
        commands.append(
            Command(
                name=name,
                kind="builtin",
                description=BUILTIN_COMMANDS[name],
                available=available,
                reason=reason,
            )
        )
    for skill in sorted(skills, key=lambda s: s.name):
        if skill.name in builtin_names:
            # A built-in name shadows a same-named skill: the skill
            # can never be invoked by that name, so the row says so
            # whatever the built-in's own availability is.
            commands.append(
                Command(
                    name=skill.name,
                    kind="skill",
                    description=skill.description,
                    available=False,
                    reason=f"shadowed by the built-in /{skill.name}",
                )
            )
            continue
        commands.append(
            Command(
                name=skill.name,
                kind="skill",
                description=skill.description,
                available=True,
                reason=None,
            )
        )
    return commands


def resolve_command(name: str, commands: list[Command]) -> Command | None:
    """Find one command by name (a leading ``/`` tolerated).

    Built-ins win over same-named skills (shadowing), and an
    UNAVAILABLE row still resolves: the caller answers with the row's
    reason rather than inventing its own. Unknown names return None.
    """
    wanted = (name or "").strip().lstrip("/").lower()
    if not wanted:
        return None
    for cmd in commands:
        if cmd.kind == "builtin" and cmd.name.lower() == wanted:
            return cmd
    for cmd in commands:
        if cmd.kind == "skill" and cmd.name.lower() == wanted:
            return cmd
    return None


def compose_skill_prompt(name: str, body: str, args: str) -> str:
    """The prompt the model sees for ``/name args``.

    A short header naming the skill, the full SKILL.md body, then the
    args line (omitted when empty). The transcript keeps what the user
    typed — only this prompt carries the body.
    """
    header = f"[skill /{name}]"
    trimmed_body = (body or "").rstrip()
    trimmed_args = (args or "").strip()
    if trimmed_args:
        return f"{header}\n\n{trimmed_body}\n\n{trimmed_args}"
    return f"{header}\n\n{trimmed_body}"


def session_harness(chat_loop: Any, session: Any) -> str | None:
    """The harness name the session's next orchestrator turn would use.

    Mirrors ``SpecialistRuntime.run``'s selection tiers through the one
    resolver the runtime itself uses (``resolve_harness_name``): the
    orchestrator's specialist record, then the project overlay's
    ``harness.default``, then the operator config default. No per-task
    override exists on a chat turn. ``None`` = unresolved (the menu
    then treats ``/compact`` as unavailable — never silently engine).

    Never raises: every tier falls back independently, exactly like
    the runtime's own ``_turn_scope_for``.
    """
    project_name = getattr(session, "project_name", None)

    specialist_harness: str | None = None
    factory = getattr(chat_loop, "specialist_factory", None)
    if callable(factory):
        try:
            specialist = factory("orchestrator", project_name)
        except Exception:  # noqa: BLE001 — a bad factory is an unknown harness
            specialist = None
        if specialist is not None:
            specialist_harness = getattr(specialist, "harness", None)

    project_default: str | None = None
    resolver = getattr(chat_loop, "project_config_resolver", None)
    if callable(resolver):
        try:
            effective = resolver(project_name)
        except Exception:  # noqa: BLE001
            effective = None
        if effective is not None:
            try:
                project_default = (
                    (effective.harness.default or "").strip() or None
                )
            except Exception:  # noqa: BLE001
                project_default = None

    config_default: str | None = None
    runtime = getattr(chat_loop, "runtime", None)
    if runtime is not None:
        config_default = getattr(runtime, "harness_default", None)

    from sweave.harness.base import resolve_harness_name

    name, _source = resolve_harness_name(
        specialist_harness=specialist_harness,
        config_default=config_default,
        project_default=project_default,
    )
    return name
