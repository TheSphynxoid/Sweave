"""Command route tests (slash-commands plan Task 2).

Two surfaces of ``sweave/chat/commands.py`` ride the HTTP app:

* ``GET /api/sessions/{id}/commands`` — the menu's list, scoped to the
  session (its project's skills, its harness, its turn activity).
* ``POST /api/sessions/{id}/messages`` with ``command: {name, args}`` —
  a skill command runs the turn with the composed skill prompt while
  the transcript keeps what the user typed; an unknown or unavailable
  command answers 400 with the registry's reason and persists NOTHING.

The app is the real one (lifespan booted, same fixtures as the other
route suites); the ``ChatLoop`` turn runner is a stub — a fake chat
loop recording ``run_turn`` calls — so no provider, sidecar or
specialist serve is touched. The session's harness comes from the stub
(the same specialist-record tier the real loop resolves).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from sweave.chat.commands import compose_skill_prompt
from sweave.engine.protocol import ENGINE_HARNESS_NAME
from tests.test_commands import _skill

REVIEW_DIFF_BODY = (
    "Review the staged diff.\n\n"
    "1. Read the diff.\n"
    "2. Report blocking findings."
)


class _SpecialistLike:
    def __init__(self, harness: str | None) -> None:
        self.name = "orchestrator"
        self.harness = harness


class _StubChatLoop:
    """The chat loop the route tests stand in for.

    Records every ``run_turn`` call and returns a canned assistant
    bubble, so a skill command's effect is readable without a
    provider. Harness availability is controllable per test through
    ``harness`` (the specialist-record tier the real loop resolves).

    ``run_turn`` mirrors the real loop's persist step: the user
    message lands in the transcript BEFORE the assistant bubble, so
    the "persists nothing / persists the typed text" assertions read
    the same store the real loop writes.
    """

    def __init__(
        self,
        *,
        harness: str | None = ENGINE_HARNESS_NAME,
        assistant: dict[str, Any] | None = None,
    ) -> None:
        self.harness = harness
        self.calls: list[dict[str, Any]] = []
        self.compact_calls: list[dict[str, Any]] = []
        self.assistant = assistant or {
            "id": "a1",
            "role": "assistant",
            "content": "ok",
            "metadata": {"turn_final": True},
        }
        # The tiers session_harness reads; a stub keeps them tiny.
        self.runtime = None
        self.project_config_resolver = None
        self.specialist_factory = (
            lambda name, project_name=None: _SpecialistLike(self.harness)
        )

    async def run_turn(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        from sweave.projects import project_manager

        project_manager.append_message(
            kwargs["session_id"],
            role="user",
            content=kwargs["user_content"],
            metadata={"mode": "orchestrate"},
        )
        return dict(self.assistant)

    # Task 3: the built-in /compact dispatches here, never through
    # run_turn. Recorded the same way; a canned compaction entry.
    async def run_compact(self, **kwargs: Any) -> dict[str, Any]:
        self.compact_calls.append(kwargs)
        return {
            "id": "canned-compaction",
            "role": "system",
            "content": "compacted",
            "metadata": {
                "kind": "compaction",
                "compaction": {
                    "id": "cmp_canned",
                    "trigger": "manual",
                    "focus": kwargs.get("focus"),
                    "summary": "compacted",
                },
            },
        }

    def is_busy(self, session_id: str) -> bool:
        return False


@pytest.fixture
def booted(tmp_path: Path):
    """The real app + a seeded project/session, with a stub chat loop.

    Yields ``(client, stub, project_dir, session_id)``. The project
    carries the ``review-diff`` skill the command tests invoke.

    Route-style isolation: the suite's autouse fixtures point
    ``Path.home()`` at a temp dir and swap the ``project_manager``
    singleton, so the lifespan's ChatLoop wiring never touches real
    state; the stub replaces ``state.chat_loop`` after startup so no
    turn reaches a real runtime.
    """
    from sweave.web.server import app

    project_dir = tmp_path / "proj"
    project_dir.mkdir(parents=True, exist_ok=True)
    _skill(
        project_dir,
        "review-diff",
        "Review the diff. Use after staging.",
        REVIEW_DIFF_BODY,
    )

    with TestClient(app) as client:
        r = client.post(
            "/api/projects",
            json={"name": "Cmds", "path": str(project_dir)},
        )
        assert r.status_code == 200, r.text
        r = client.post(
            "/api/sessions", json={"name": "s1", "project_name": "Cmds"}
        )
        assert r.status_code == 200, r.text
        session_id = r.json()["session"]["id"]

        stub = _StubChatLoop()
        app.state.app_state.chat_loop = stub

        yield client, stub, project_dir, session_id


def _messages(client: TestClient, session_id: str) -> list[dict[str, Any]]:
    r = client.get(f"/api/sessions/{session_id}")
    assert r.status_code == 200, r.text
    return r.json()["messages"]


# ---------------------------------------------------------------------------
# GET /api/sessions/{id}/commands
# ---------------------------------------------------------------------------


def test_commands_route_lists_for_the_session(booted) -> None:
    """The menu list for a session: built-ins first, its project's
    skills after, each row with name/kind/description/available/reason.
    """
    client, _stub, _project_dir, session_id = booted
    r = client.get(f"/api/sessions/{session_id}/commands")
    assert r.status_code == 200, r.text
    commands = r.json()["commands"]
    assert commands, "a session with skills must list commands"
    assert commands[0]["name"] == "compact"
    assert commands[0]["kind"] == "builtin"
    for row in commands:
        assert set(row) == {
            "name",
            "kind",
            "description",
            "available",
            "reason",
        }
    names = [c["name"] for c in commands]
    assert names.count("review-diff") == 1
    skill_row = next(c for c in commands if c["name"] == "review-diff")
    assert skill_row["kind"] == "skill"
    assert skill_row["available"] is True
    assert skill_row["reason"] is None


def test_commands_route_lists_skills_from_the_session_project(
    booted, tmp_path: Path
) -> None:
    """Skill discovery is scoped to the session's project: a skill
    planted in another project's root never appears in this session's
    menu."""
    client, _stub, _project_dir, session_id = booted
    other = tmp_path / "other-proj"
    other.mkdir()
    _skill(other, "only-in-other", "Belongs to another project.")
    r = client.get(f"/api/sessions/{session_id}/commands")
    assert r.status_code == 200, r.text
    names = [c["name"] for c in r.json()["commands"]]
    assert "only-in-other" not in names


def test_commands_route_unknown_session_is_404(booted) -> None:
    client, _stub, _project_dir, _session_id = booted
    r = client.get("/api/sessions/does-not-exist/commands")
    assert r.status_code == 404


def test_commands_route_marks_compact_unavailable_off_engine(booted) -> None:
    """The menu greys ``compact`` with its reason on a non-engine
    session (the same rows the UI renders)."""
    client, stub, _project_dir, session_id = booted
    stub.harness = "opencode"
    r = client.get(f"/api/sessions/{session_id}/commands")
    assert r.status_code == 200, r.text
    compact = next(
        c for c in r.json()["commands"] if c["name"] == "compact"
    )
    assert compact["available"] is False
    assert compact["reason"] == "compaction needs the native engine"


# ---------------------------------------------------------------------------
# POST /api/sessions/{id}/messages with command
# ---------------------------------------------------------------------------


def test_skill_command_persists_typed_text_and_sends_the_body(booted) -> None:
    """``/review-diff src/`` as a command: the transcript keeps exactly
    what the user typed; the prompt the runner receives starts with the
    skill header and carries the SKILL.md body; the command record
    rides to the loop (finding 5: it lands on the user message's
    metadata so a rerun re-expands the body)."""
    client, stub, _project_dir, session_id = booted
    r = client.post(
        f"/api/sessions/{session_id}/messages",
        json={
            "role": "user",
            "content": "/review-diff src/",
            "command": {"name": "review-diff", "args": "src/"},
        },
    )
    assert r.status_code == 200, r.text

    messages = _messages(client, session_id)
    user_rows = [m for m in messages if m["role"] == "user"]
    assert len(user_rows) == 1, "the skill command persists ONE user row"
    assert user_rows[0]["content"] == "/review-diff src/"

    assert len(stub.calls) == 1
    kwargs = stub.calls[0]
    assert kwargs["user_content"] == "/review-diff src/"
    skill_prompt = kwargs["skill_prompt"]
    assert skill_prompt.startswith("[skill /review-diff]")
    assert REVIEW_DIFF_BODY in skill_prompt
    assert skill_prompt.endswith("\n\nsrc/")
    assert kwargs["command"] == {"name": "review-diff", "args": "src/"}


def test_skill_command_without_args_omits_the_args_line(booted) -> None:
    client, stub, _project_dir, session_id = booted
    r = client.post(
        f"/api/sessions/{session_id}/messages",
        json={
            "role": "user",
            "content": "/review-diff",
            "command": {"name": "review-diff", "args": ""},
        },
    )
    assert r.status_code == 200, r.text
    kwargs = stub.calls[0]
    expected = compose_skill_prompt(
        "review-diff",
        REVIEW_DIFF_BODY,
        "",
    )
    assert kwargs["skill_prompt"] == expected


def test_unknown_command_is_400_and_persists_nothing(booted) -> None:
    """An explicit ``command`` naming an unknown command answers 400
    and the transcript is untouched (Review Focus 1 covers the plain
    text case: a ``/``-prefixed line WITHOUT the command field always
    sends as a normal message)."""
    client, stub, _project_dir, session_id = booted
    before = _messages(client, session_id)
    r = client.post(
        f"/api/sessions/{session_id}/messages",
        json={
            "role": "user",
            "content": "/nope",
            "command": {"name": "nope", "args": ""},
        },
    )
    assert r.status_code == 400, r.text
    assert stub.calls == [], "an unknown command never reaches the runner"
    assert _messages(client, session_id) == before


def test_unknown_command_detail_names_the_command(booted) -> None:
    client, stub, _project_dir, session_id = booted
    r = client.post(
        f"/api/sessions/{session_id}/messages",
        json={
            "role": "user",
            "content": "/nope",
            "command": {"name": "nope", "args": ""},
        },
    )
    assert "nope" in str(r.json()["detail"])


def test_unavailable_command_is_400_with_reason(booted) -> None:
    """``compact`` on a non-engine session answers 400 with the ruled
    reason — the registry row, not a hand-written message."""
    client, stub, _project_dir, session_id = booted
    stub.harness = "opencode"
    before = _messages(client, session_id)
    r = client.post(
        f"/api/sessions/{session_id}/messages",
        json={
            "role": "user",
            "content": "/compact",
            "command": {"name": "compact", "args": "keep decisions"},
        },
    )
    assert r.status_code == 400, r.text
    assert "compaction needs the native engine" in str(r.json()["detail"])
    assert stub.calls == []
    assert _messages(client, session_id) == before


def test_shadowed_skill_listed_but_the_builtin_wins_the_send(booted) -> None:
    """A skill named like a built-in: the menu lists it UNAVAILABLE
    with the shadow reason, and a send of that name resolves to the
    built-in (Review Focus 5 — the skill must not shadow it)."""
    client, stub, project_dir, session_id = booted
    _skill(project_dir, "compact", "A skill that shadows the built-in name.")

    # The menu: two ``compact`` rows, built-in first, the skill shadowed.
    r = client.get(f"/api/sessions/{session_id}/commands")
    assert r.status_code == 200, r.text
    compact_rows = [
        c for c in r.json()["commands"] if c["name"] == "compact"
    ]
    assert [(c["kind"], c["available"], c["reason"]) for c in compact_rows] == [
        ("builtin", True, None),
        ("skill", False, "shadowed by the built-in /compact"),
    ]

    # The send: the built-in wins, so it dispatches as /compact (the
    # run_compact call — Task 3's marker), never the skill.
    r = client.post(
        f"/api/sessions/{session_id}/messages",
        json={
            "role": "user",
            "content": "/compact",
            "command": {"name": "compact", "args": ""},
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["compaction"]["metadata"]["kind"] == "compaction"
    assert stub.calls == [], "compact never runs a normal turn"
    assert stub.compact_calls == [{"session_id": session_id, "focus": None}]


def test_compact_on_engine_session_dispatches_to_run_compact(booted) -> None:
    """On an engine session ``compact`` resolves available; the send
    dispatches to ``ChatLoop.run_compact`` (Task 3): no user message
    persisted, no normal turn run, the canned entry returned."""
    client, stub, _project_dir, session_id = booted
    before = _messages(client, session_id)
    r = client.post(
        f"/api/sessions/{session_id}/messages",
        json={
            "role": "user",
            "content": "/compact",
            "command": {"name": "compact", "args": "keep decisions"},
        },
    )
    assert r.status_code == 200, r.text
    entry = r.json()["compaction"]
    assert entry["metadata"]["kind"] == "compaction"
    assert stub.calls == [], "compact never runs a normal turn"
    assert stub.compact_calls == [
        {"session_id": session_id, "focus": "keep decisions"}
    ]
    # Nothing persisted by the route: the transcript is untouched (the
    # stub's run_compact — like the real loop — would append its own
    # entry, but the stub records without persisting, so "unchanged"
    # pins that the ROUTE added no message of its own).
    assert _messages(client, session_id) == before


def test_compact_focus_over_the_cap_is_400_before_any_run(booted) -> None:
    """The focus cap (protocol.COMPACT_FOCUS_MAX) is a 400 at the route,
    not a run that fails at the engine after the route answered 200
    (run-2 review, non-blocking 1)."""
    from sweave.engine.protocol import COMPACT_FOCUS_MAX

    client, stub, _project_dir, session_id = booted
    before = _messages(client, session_id)
    r = client.post(
        f"/api/sessions/{session_id}/messages",
        json={
            "role": "user",
            "content": "/compact",
            "command": {"name": "compact", "args": "x" * (COMPACT_FOCUS_MAX + 1)},
        },
    )
    assert r.status_code == 400, r.text
    assert str(COMPACT_FOCUS_MAX) in r.text
    assert stub.compact_calls == [] and stub.calls == []
    assert _messages(client, session_id) == before


def test_command_without_command_field_sends_as_plain_text(booted) -> None:
    """A ``/``-prefixed message with NO command field is a normal
    message (Review Focus 1): the route must not second-guess the
    client by parsing the text itself."""
    client, stub, _project_dir, session_id = booted
    r = client.post(
        f"/api/sessions/{session_id}/messages",
        json={"role": "user", "content": "/usr/bin/env python fails"},
    )
    assert r.status_code == 200, r.text
    assert len(stub.calls) == 1
    kwargs = stub.calls[0]
    assert kwargs["user_content"] == "/usr/bin/env python fails"
    assert "skill_prompt" not in kwargs
    assert "command" not in kwargs, "a plain message carries no command record"
    messages = _messages(client, session_id)
    user_rows = [m for m in messages if m["role"] == "user"]
    assert user_rows[0]["content"] == "/usr/bin/env python fails"


def test_bad_command_shape_is_422(booted) -> None:
    """A command that is not ``{name, args}`` is a request error, never
    a 500."""
    client, stub, _project_dir, session_id = booted
    for bad in ("x", ["a"], 3):
        r = client.post(
            f"/api/sessions/{session_id}/messages",
            json={"role": "user", "content": "/x", "command": bad},
        )
        assert r.status_code == 422, (bad, r.text)
    assert stub.calls == []
