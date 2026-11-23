"""Command registry unit tests (slash-commands plan Task 2).

``sweave/chat/commands.py`` owns WHICH commands exist and whether one
is available (the owners table in the design doc). These tests pin:

* ordering (built-ins first sorted, then skills sorted),
* the native-engine-only availability of the built-in ``/compact``
  (off-engine reason + the active-turn reason),
* a built-in name shadowing a same-named skill (Review Focus 5),
* the skill-prompt composition (the exact wire shape the model sees).

The registry reads skills through ``discover_skills`` (the design's
owner table), so the tmp project seeds real ``skills/<name>/SKILL.md``
files — no mock of discovery.

Hermetic note: skills also ship with the package itself
(``sweave/skills/``), and ``discover_skills`` always includes that
root. The tests patch ``PACKAGE_SKILLS_DIR`` to an empty tmp dir so the
expected command list is exactly the fixture's, not "the fixture plus
whatever Sweave ships today".
"""

from __future__ import annotations

from pathlib import Path

import pytest

from sweave.chat import context as context_mod
from sweave.chat.commands import (
    BUILTIN_COMMANDS,
    Command,
    compose_skill_prompt,
    list_commands,
    resolve_command,
    session_harness,
)
from sweave.engine.protocol import ENGINE_HARNESS_NAME


def _skill(root: Path, name: str, description: str, body: str | None = None) -> Path:
    """Seed ``root/skills/<name>/SKILL.md`` (a real, discoverable skill)."""
    directory = root / "skills" / name
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "SKILL.md"
    text = body or f"# {name}\n\n{description}\n"
    path.write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n\n{text}",
        encoding="utf-8",
    )
    return path


@pytest.fixture
def no_shipped_skills(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point the package's own skill root at an empty tmp dir.

    ``discover_skills`` folds the package root in last (built-in
    source), so without this the command list carries every skill
    Sweave ships. The fixture keeps the assertions exact.
    """
    monkeypatch.setattr(context_mod, "PACKAGE_SKILLS_DIR", tmp_path / "package")


# ---------------------------------------------------------------------------
# list_commands: ordering + availability
# ---------------------------------------------------------------------------


def test_lists_builtins_then_skills(tmp_path: Path, no_shipped_skills: None) -> None:
    """Built-ins first (sorted), then skills (sorted) — by kind.

    The tmp project carries a ``compact`` skill AND the built-in
    ``compact``, so the names are ``["compact", "compact",
    "review-diff"]`` in that order: the built-in row, then the
    shadowed skill row, then the remaining skill.
    """
    _skill(tmp_path, "review-diff", "Review the diff. Use after staging.")
    _skill(tmp_path, "compact", "A skill that shadows the built-in name.")

    commands = list_commands(
        project_dir=tmp_path, harness=ENGINE_HARNESS_NAME, turn_active=False
    )

    assert [(c.name, c.kind) for c in commands] == [
        ("compact", "builtin"),
        ("compact", "skill"),
        ("review-diff", "skill"),
    ]
    first = commands[0]
    assert first.description == BUILTIN_COMMANDS["compact"]
    assert first.available is True
    assert first.reason is None


def test_builtins_sorted_and_skills_sorted(
    tmp_path: Path, no_shipped_skills: None
) -> None:
    """Both halves are name-sorted, never discovery order."""
    _skill(tmp_path, "zzz-last", "Last alphabetically.")
    _skill(tmp_path, "aaa-first", "First alphabetically.")

    commands = list_commands(
        project_dir=tmp_path, harness=ENGINE_HARNESS_NAME, turn_active=False
    )

    builtins = [c.name for c in commands if c.kind == "builtin"]
    skills = [c.name for c in commands if c.kind == "skill"]
    assert builtins == sorted(builtins)
    assert skills == sorted(skills)
    # Built-ins occupy the head; every skill row follows them.
    kinds = [c.kind for c in commands]
    assert kinds == sorted(kinds, key=lambda k: {"builtin": 0, "skill": 1}[k])


def test_compact_unavailable_off_engine(
    tmp_path: Path, no_shipped_skills: None
) -> None:
    """``/compact`` is native-engine only: on any other harness it is
    listed with ``available: false`` and the ruled reason."""
    commands = list_commands(
        project_dir=tmp_path, harness="opencode", turn_active=False
    )
    compact = next(c for c in commands if c.name == "compact" and c.kind == "builtin")
    assert compact.available is False
    assert compact.reason == "compaction needs the native engine"


def test_compact_unavailable_when_harness_unknown(
    tmp_path: Path, no_shipped_skills: None
) -> None:
    """An unresolvable harness is not the native engine either."""
    commands = list_commands(project_dir=tmp_path, harness=None, turn_active=False)
    compact = next(c for c in commands if c.name == "compact" and c.kind == "builtin")
    assert compact.available is False
    assert compact.reason == "compaction needs the native engine"


def test_compact_unavailable_during_a_turn(
    tmp_path: Path, no_shipped_skills: None
) -> None:
    """A manual compaction never runs while a turn is active: the row
    says so (the send route answers 409 through the ChatLoop guard;
    the menu just greys the row)."""
    commands = list_commands(
        project_dir=tmp_path, harness=ENGINE_HARNESS_NAME, turn_active=True
    )
    compact = next(c for c in commands if c.name == "compact" and c.kind == "builtin")
    assert compact.available is False
    assert compact.reason == "a turn is running"


def test_skills_are_available_on_any_engine(
    tmp_path: Path, no_shipped_skills: None
) -> None:
    """Only ``/compact`` is engine-gated: a skill rides every harness."""
    _skill(tmp_path, "review-diff", "Review the diff. Use after staging.")
    for harness in (ENGINE_HARNESS_NAME, "opencode", None):
        commands = list_commands(
            project_dir=tmp_path, harness=harness, turn_active=False
        )
        skill = next(c for c in commands if c.name == "review-diff")
        assert skill.available is True
        assert skill.reason is None


# ---------------------------------------------------------------------------
# Shadowing (Review Focus 5) + resolve_command
# ---------------------------------------------------------------------------


def test_builtin_shadows_a_same_named_skill(
    tmp_path: Path, no_shipped_skills: None
) -> None:
    """A skill named ``compact`` must not shadow the built-in: the
    skill row is listed unavailable with the shadow reason, and
    ``resolve_command`` answers with the BUILT-IN row."""
    _skill(tmp_path, "compact", "A skill that shadows the built-in name.")

    commands = list_commands(
        project_dir=tmp_path, harness=ENGINE_HARNESS_NAME, turn_active=False
    )
    skill_row = next(c for c in commands if c.name == "compact" and c.kind == "skill")
    assert skill_row.available is False
    assert skill_row.reason == "shadowed by the built-in /compact"

    resolved = resolve_command("compact", commands)
    assert resolved is not None
    assert resolved.kind == "builtin"


def test_resolve_command_finds_a_skill(tmp_path: Path, no_shipped_skills: None) -> None:
    _skill(tmp_path, "review-diff", "Review the diff. Use after staging.")
    commands = list_commands(
        project_dir=tmp_path, harness=ENGINE_HARNESS_NAME, turn_active=False
    )
    resolved = resolve_command("review-diff", commands)
    assert resolved is not None
    assert resolved.kind == "skill"
    assert resolved.available is True
    # A leading slash (the menu's selected row) resolves the same.
    assert resolve_command("/review-diff", commands) is resolved


def test_resolve_command_unknown_is_none(tmp_path: Path, no_shipped_skills: None) -> None:
    commands = list_commands(
        project_dir=tmp_path, harness=ENGINE_HARNESS_NAME, turn_active=False
    )
    assert resolve_command("nope", commands) is None
    assert resolve_command("", commands) is None
    # Prefixes are not commands ("/co" never resolves "compact").
    assert resolve_command("compact-extra", commands) is None


def test_resolve_command_returns_unavailable_rows_for_the_reason(
    tmp_path: Path, no_shipped_skills: None
) -> None:
    """An unavailable row still resolves — the caller answers with its
    reason (the route's 400), it never silently rewrites the ask."""
    commands = list_commands(
        project_dir=tmp_path, harness="opencode", turn_active=False
    )
    resolved = resolve_command("compact", commands)
    assert resolved is not None
    assert resolved.available is False
    assert resolved.reason == "compaction needs the native engine"


# ---------------------------------------------------------------------------
# Command shape (frozen dataclass, wire fields)
# ---------------------------------------------------------------------------


def test_command_is_a_frozen_dataclass() -> None:
    cmd = Command(
        name="compact",
        kind="builtin",
        description="d",
        available=True,
        reason=None,
    )
    with pytest.raises(Exception):
        cmd.name = "x"  # type: ignore[misc]
    assert cmd.kind == "builtin"


# ---------------------------------------------------------------------------
# compose_skill_prompt
# ---------------------------------------------------------------------------


def test_compose_skill_prompt() -> None:
    """``[skill /name]`` header, the body, then the args line — the
    args line omitted when empty."""
    body = "Review the staged diff and report blocking findings."
    with_args = compose_skill_prompt("review-diff", body, "src/")
    assert with_args == (
        "[skill /review-diff]\n\n"
        "Review the staged diff and report blocking findings.\n\n"
        "src/"
    )
    without_args = compose_skill_prompt("review-diff", body, "")
    assert without_args == (
        "[skill /review-diff]\n\n"
        "Review the staged diff and report blocking findings."
    )


def test_compose_skill_prompt_tolerates_body_and_args_edges() -> None:
    """A file-backed body (trailing newline) and whitespace-padded args
    compose cleanly — those are the two normal shapes."""
    body = "# review-diff\n\nDo the review.\n"
    with_args = compose_skill_prompt("review-diff", body, "  src/  ")
    assert with_args == "[skill /review-diff]\n\n# review-diff\n\nDo the review.\n\nsrc/"
    assert compose_skill_prompt("review-diff", body, "   ").endswith("Do the review.")


def test_builtin_commands_constant_is_the_compact_surface() -> None:
    """The shipped built-in set: ``compact`` with its description."""
    assert set(BUILTIN_COMMANDS) == {"compact"}
    assert BUILTIN_COMMANDS["compact"] == (
        "Summarize the conversation so far to free context. "
        "Optional: what to focus on."
    )


# ---------------------------------------------------------------------------
# session_harness (the seam the list/send routes read through)
# ---------------------------------------------------------------------------


def test_session_harness_reads_the_specialist_record(tmp_path: Path) -> None:
    """The registry resolves the harness through the SAME tier
    resolver the runtime uses, fed from the loop's specialist factory —
    the stub the route tests stand in for must keep reading the real
    attribute names."""
    from types import SimpleNamespace

    class _Loop:
        runtime = SimpleNamespace(harness_default=None)
        project_config_resolver = None

        def __init__(self, harness: str | None) -> None:
            self.specialist_factory = (
                lambda name, project_name=None: SimpleNamespace(harness=harness)
            )

    assert session_harness(_Loop(ENGINE_HARNESS_NAME), object()) == (
        ENGINE_HARNESS_NAME
    )
    assert session_harness(_Loop("opencode"), object()) == "opencode"


def test_session_harness_never_raises(tmp_path: Path) -> None:
    """A broken factory/resolver degrades to unknown (compact greys),
    never an exception from the menu."""
    from types import SimpleNamespace

    def _bad_factory(name, project_name=None):
        raise RuntimeError("boom")

    loop = SimpleNamespace(
        specialist_factory=_bad_factory,
        project_config_resolver=lambda name: (_ for _ in ()).throw(
            RuntimeError("boom")
        ),
        runtime=SimpleNamespace(harness_default="sweave-engine"),
    )
    assert session_harness(loop, SimpleNamespace(project_name="p")) == (
        ENGINE_HARNESS_NAME
    )
