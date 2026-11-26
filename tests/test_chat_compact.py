"""Compact wiring tests (slash-commands plan Task 3).

The Python side of ``/compact``: a compact-only engine run on the
session's existing engine binding, the phased ``chat.compaction`` WS
stream, the persisted ``system`` transcript entry (one writer shared by
the manual path and the automatic trigger inside a normal turn), and
the built-in dispatch on the messages route.

Unit-tier by construction: the harness is a fake registered in
``harness_registry`` (the ``test_engine_selection`` pattern), so
``SpecialistRuntime`` runs for real and the SSE stream is scripted at
the ``send`` boundary — no node, no sidecar, no provider. The ChatLoop
is the real one (the ``test_chat_loop`` ``_build_chat_loop`` shape)
with the orchestrator specialist pinned to the fake engine harness.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from sweave.engine.protocol import ENGINE_HARNESS_NAME
from sweave.harness.base import AgentResult, Message, harness_registry
from sweave.projects import ProjectManager
from sweave.runtime.delegation_store import PerProjectDelegationStores
from sweave.runtime.serve_runner import ServeRunnerRegistry
from sweave.runtime.specialist_runtime import SpecialistRuntime
from sweave.runtime.specialist_store import Specialist

COMP_ID = "cmp_test_compact_1"
COMPACT_SUMMARY = "Decisions kept: B2 defaults; F5 stays."
COMPACT_FOCUS = "keep decisions"


# ---------------------------------------------------------------------------
# Fake engine harness: the send boundary replays scripted SSE phases
# ---------------------------------------------------------------------------


def _compaction_phases(*, trigger: str = "manual", focus: str | None = None,
                      skipped: str | None = None) -> list[dict[str, Any]]:
    """The phased ``compaction`` SSE events a run emits (Task 1's wire).

    Exactly the engine's shapes: ``skipped`` carries NO ``id``
    (sweave-engine/src/loop.js emits ``{event, phase, reason}`` — nothing
    began, so nothing was numbered). The run-2 reviewer caught an
    earlier fake that invented one, which hid a skip persisting nothing.
    """
    if skipped is not None:
        return [{"event": "compaction", "phase": "skipped", "reason": skipped}]
    phases: list[dict[str, Any]] = [
        {"event": "compaction", "phase": "started", "id": COMP_ID, "trigger": trigger},
    ]
    if focus:
        phases[0]["focus"] = focus
    phases += [
        {"event": "compaction", "phase": "reasoning", "id": COMP_ID,
         "text": "thinking about the thread"},
        {"event": "compaction", "phase": "text", "id": COMP_ID, "text": COMPACT_SUMMARY},
        {
            "event": "compaction",
            "phase": "done",
            "id": COMP_ID,
            "coveredMessages": 6,
            "filesRead": 3,
            "filesChanged": 1,
            "fallback": False,
            "summary": COMPACT_SUMMARY,
        },
    ]
    return phases


async def _fire(event: dict[str, Any], on_chunk: Any, on_reasoning: Any,
                on_tool: Any, on_compaction: Any) -> None:
    """Forward one scripted SSE event through the REAL dispatch seam.

    ``dispatch_engine_event`` is the callback half of
    ``SweaveEngineProcess.send``'s parse loop; routing the fake's
    phases through it exercises exactly the contract the real
    harness implements (the compaction kind fires the compaction
    callback with the event dict verbatim).
    """
    from sweave.harness.engine import dispatch_engine_event

    await dispatch_engine_event(
        event,
        on_chunk=on_chunk,
        on_reasoning=on_reasoning,
        on_tool=on_tool,
        on_compaction=on_compaction,
    )


class _FakeEngineProcess:
    """Records the message, drives the scripted callbacks."""

    def __init__(self, spec: Any, script: Any, seen: list) -> None:
        self.spec = spec
        self._script = script
        self._seen = seen
        self._session_id = "eng_fake_compact"
        self.pid = -1

    async def send(
        self,
        message: Message,
        on_chunk: Any = None,
        trace: Any = None,
        trace_reasoning: bool = False,
        on_reasoning: Any = None,
        on_tool: Any = None,
        on_compaction: Any = None,
        **kwargs: Any,
    ) -> AgentResult:
        self._seen.append(message)
        return await self._script(
            message, on_chunk, on_reasoning, on_tool, trace, on_compaction
        )

    async def terminate(self) -> None:
        pass

    async def wait(self) -> AgentResult:
        return AgentResult(success=True, output="")


class _FakeEngineHarness:
    name = ENGINE_HARNESS_NAME

    def __init__(self, script: Any, seen: list) -> None:
        self._script = script
        self._seen = seen

    async def spawn(self, spec: Any) -> _FakeEngineProcess:
        return _FakeEngineProcess(spec, self._script, self._seen)

    async def attach(self, session_id: str, spec: Any) -> _FakeEngineProcess:
        proc = await self.spawn(spec)
        proc._session_id = session_id
        return proc

    def get_default_tools(self) -> list[str]:
        return ["read", "edit", "write", "bash", "glob", "grep", "todo"]

    async def health_check(self) -> bool:
        return True


def _install_fake_engine(monkeypatch: pytest.MonkeyPatch, script: Any,
                         seen: list) -> None:
    monkeypatch.setitem(
        harness_registry._harnesses,
        ENGINE_HARNESS_NAME,
        _FakeEngineHarness(script, seen),
    )


# ---------------------------------------------------------------------------
# ChatLoop builder: the real loop on the fake engine harness
# ---------------------------------------------------------------------------


def _orchestrator_specialist() -> Specialist:
    return Specialist(
        name="orchestrator",
        scope="project",
        is_orchestrator=True,
        system_prompt="seed",
        harness=ENGINE_HARNESS_NAME,
        current_model=None,
    )


class _Bus:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    async def publish(self, event: str, data: dict[str, Any]) -> None:
        self.events.append((event, dict(data)))


@pytest.fixture
def compact_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """The real ChatLoop + SpecialistRuntime against the fake engine.

    Returns ``(env, seen, bus)``; ``env["run_compact"]`` drives the
    manual path with the default focus, ``env["run_turn"]`` a normal
    turn. ``seen`` collects every EngineMessage the fake process got.
    """
    # The engine-backed suites pin the mock flag: SWEAVE_MOCK_OPENCODE=1
    # pins harness resolution to opencode and these tests could not pass.
    monkeypatch.delenv("SWEAVE_MOCK_OPENCODE", raising=False)
    seen: list[Message] = []
    state: dict[str, Any] = {"phases": _compaction_phases(focus=COMPACT_FOCUS),
                             "with_text": False}

    def set_phases(phases: list[dict[str, Any]]) -> None:
        state["phases"] = phases

    async def script(message: Message, on_chunk: Any, on_reasoning: Any,
                     on_tool: Any, trace: Any, on_compaction: Any) -> AgentResult:
        for event in state["phases"]:
            # The real send fires on_compaction for compaction SSE; the
            # fake replays the same contract through the dispatch seam.
            await _fire(
                event, on_chunk, on_reasoning, on_tool, on_compaction
            )
        if isinstance(message.metadata.get("compact"), dict):
            return AgentResult(success=True, output="")
        if on_chunk is not None:
            on_chunk("all done")
        return AgentResult(success=True, output="all done")

    _install_fake_engine(monkeypatch, script, seen)

    pm = ProjectManager(base_path=tmp_path / "projects")
    pm.create_project("demo", path=tmp_path)
    session = pm.create_session("demo", session_name="s1")

    from sweave.chat.loop import ChatLoop

    runtime = SpecialistRuntime(runners=ServeRunnerRegistry())
    bus = _Bus()
    chat = ChatLoop(
        project_manager=pm,
        specialist_runtime=runtime,
        specialist_factory=lambda agent_name, project_name=None: (
            _orchestrator_specialist()
        ),
        project_dir_resolver=lambda name: tmp_path,
        delegation_stores=PerProjectDelegationStores(),
        event_bus=bus,
        turn_timeout=10.0,
        model_resolver=lambda agent, project=None: None,
    )

    async def run_compact(focus: str | None = COMPACT_FOCUS) -> dict[str, Any]:
        return await chat.run_compact(session_id=session.id, focus=focus)

    async def run_turn(content: str = "hello") -> dict[str, Any]:
        return await chat.run_turn(session_id=session.id, user_content=content)

    return {
        "chat": chat,
        "pm": pm,
        "session": session,
        "seen": seen,
        "bus": bus,
        "run_compact": run_compact,
        "run_turn": run_turn,
        "set_phases": set_phases,
        "tmp_path": tmp_path,
    }


# ---------------------------------------------------------------------------
# The six tests (plan Task 3 step 1; names are load-bearing)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_compact_command_persists_one_compaction_entry_and_no_user_message(
    compact_env,
) -> None:
    """The manual compaction: exactly ONE new system entry of kind
    compaction (focus + trigger on its metadata), NO user message, and
    the harness received ``metadata["compact"]`` with the focus."""
    env = compact_env
    pm, session = env["pm"], env["session"]
    before = len(pm.get_session(session.id).messages)

    await env["run_compact"]()

    loaded = pm.get_session(session.id)
    assert len(loaded.messages) == before + 1, "only the compaction entry lands"
    entry = loaded.messages[-1]
    assert entry.role == "system"
    assert entry.metadata["kind"] == "compaction"
    comp = entry.metadata["compaction"]
    assert comp["focus"] == "keep decisions"
    assert comp["trigger"] == "manual"
    assert comp["summary"] == COMPACT_SUMMARY
    assert comp["thinking"] == "thinking about the thread"
    assert comp["covered"] == 6
    assert comp["files_read"] == 3
    assert comp["files_changed"] == 1
    assert comp["fallback"] is False
    assert "skipped_reason" not in comp
    # No user message: roles are unchanged except the one system entry.
    assert [m.role for m in loaded.messages[:before]] == [
        m.role for m in pm.get_session(session.id).messages[:before]
    ]
    # The wire: the compact dict rode into the run body's compact field
    # (the metadata the harness forwards).
    compact_meta = [m for m in env["seen"] if m.metadata.get("compact")]
    assert len(compact_meta) == 1
    assert compact_meta[0].metadata["compact"] == {"focus": "keep decisions"}


@pytest.mark.asyncio
async def test_compaction_events_stream_over_ws(compact_env) -> None:
    """The phased stream: started → reasoning → text → done over the
    bus, each carrying session_id + compaction_id, the summary on done."""
    env = compact_env
    await env["run_compact"]()
    compaction_events = [
        (e, d) for e, d in env["bus"].events if e == "chat.compaction"
    ]
    phases = [d["phase"] for _e, d in compaction_events]
    assert phases == ["started", "reasoning", "text", "done"]
    for _e, data in compaction_events:
        assert data["session_id"] == env["session"].id
        assert data["compaction_id"] == COMP_ID
    started = compaction_events[0][1]
    assert started["trigger"] == "manual"
    assert started["focus"] == "keep decisions"
    reasoning = next(d for _e, d in compaction_events if d["phase"] == "reasoning")
    assert reasoning["text"] == "thinking about the thread"
    text = next(d for _e, d in compaction_events if d["phase"] == "text")
    assert text["text"] == COMPACT_SUMMARY
    done = compaction_events[-1][1]
    assert done["covered"] == 6
    assert done["files_read"] == 3
    assert done["files_changed"] == 1
    assert done["fallback"] is False
    assert done["summary"] == COMPACT_SUMMARY
    assert done["text"] == COMPACT_SUMMARY


@pytest.mark.asyncio
async def test_compact_on_a_fresh_session_is_skipped(compact_env) -> None:
    """Review Focus 3: nothing to cover answers ``skipped`` — the entry
    records the reason, run_compact returns normally (a no-op
    compaction is not a failure)."""
    env = compact_env
    env["set_phases"](
        _compaction_phases(skipped="nothing to compact")
    )
    entry = await env["run_compact"](focus=None)
    assert entry["metadata"]["kind"] == "compaction"
    assert entry["metadata"]["compaction"]["skipped_reason"] == "nothing to compact"
    assert entry["content"] == "compaction skipped: nothing to compact"
    # The engine sent no id; the entry and the WS event share a minted one.
    comp_id = entry["metadata"]["compaction"]["id"]
    assert comp_id.startswith("skip-")
    skipped = [d for e, d in env["bus"].events if e == "chat.compaction"]
    assert [(d["phase"], d["compaction_id"]) for d in skipped] == [("skipped", comp_id)]
    loaded = env["pm"].get_session(env["session"].id)
    assert loaded.messages[-1].metadata["kind"] == "compaction"


async def _settled_compact_record(env: dict[str, Any]) -> Any:
    store = await env["chat"].delegation_stores.for_project(env["tmp_path"])
    records = [d for d in store.list() if d.delegation_id.startswith("compact-")]
    assert len(records) == 1
    return records[0]


@pytest.mark.asyncio
async def test_compact_with_no_compaction_event_fails(compact_env) -> None:
    """A run that streams no done/skipped is not a compaction anyone can
    see: it raises and the record fails, instead of answering success
    with an empty entry (run-2 review, non-blocking 2)."""
    env = compact_env
    env["set_phases"]([])
    before = len(env["pm"].get_session(env["session"].id).messages)
    with pytest.raises(RuntimeError, match="no compaction event"):
        await env["run_compact"]()
    assert len(env["pm"].get_session(env["session"].id).messages) == before
    record = await _settled_compact_record(env)
    assert record.status == "failed"


@pytest.mark.asyncio
async def test_compact_engine_failure_fails_the_record(compact_env, monkeypatch) -> None:
    """The runtime reports an engine failure as a ``[chat error: ...]``
    string, not an exception: the record must fail and the call raise
    (run-2 review, non-blocking 1 — it used to settle done with {})."""
    env = compact_env

    async def failing_run(**kwargs: Any) -> str:
        return "[chat error: engine bad_request: bad:compact]"

    monkeypatch.setattr(env["chat"].runtime, "run", failing_run)
    with pytest.raises(RuntimeError, match="bad_request"):
        await env["run_compact"]()
    record = await _settled_compact_record(env)
    assert record.status == "failed"
    assert "bad_request" in (record.error or "")


@pytest.mark.asyncio
async def test_compact_during_a_turn_is_409(compact_env) -> None:
    """A manual compaction never runs while a turn is active
    (TurnActiveError → the route's 409): the same double-send guard
    run_turn uses."""
    env = compact_env
    from sweave.chat.loop import TurnActiveError

    chat, session = env["chat"], env["session"]
    # Hold the session the way an active turn does (the registry
    # entries run_turn's guard reads).
    chat._turn_inflight.add(session.id)
    chat._register_active_turn(session.id, "chat-fake-turn")
    try:
        with pytest.raises(TurnActiveError):
            await env["run_compact"]()
    finally:
        chat._unregister_active_turn(session.id)


@pytest.mark.asyncio
async def test_auto_compaction_inside_a_turn_is_recorded_before_the_reply(
    compact_env,
) -> None:
    """An automatic compaction inside a NORMAL turn streams the same
    events (trigger auto) and its transcript entry lands BEFORE the
    turn's assistant message."""
    env = compact_env
    auto_phases = [
        {"event": "compaction", "phase": "started", "id": COMP_ID,
         "trigger": "auto"},
        {"event": "compaction", "phase": "done", "id": COMP_ID,
         "coveredMessages": 4, "filesRead": 0, "filesChanged": 0,
         "fallback": False, "summary": COMPACT_SUMMARY},
    ]
    state: dict[str, Any] = {"phases": auto_phases}

    async def turn_script(message: Message, on_chunk: Any, on_reasoning: Any,
                          on_tool: Any, trace: Any,
                          on_compaction: Any) -> AgentResult:
        for event in state["phases"]:
            await _fire(
                event, on_chunk, on_reasoning, on_tool, on_compaction
            )
        if on_chunk is not None:
            on_chunk("the reply")
        return AgentResult(success=True, output="the reply")

    # Re-wire the fake's script for this turn (the env's fake holds the
    # env script; install ours for the duration).
    import sweave.harness.base as hb

    harness = hb.harness_registry.get(ENGINE_HARNESS_NAME)
    harness._script = turn_script  # type: ignore[attr-defined]

    chat, session, pm = env["chat"], env["session"], env["pm"]
    await chat.run_turn(session_id=session.id, user_content="compact me first")

    loaded = pm.get_session(session.id)
    roles = [m.role for m in loaded.messages]
    assert roles == ["user", "system", "assistant"], roles
    comp_entry = loaded.messages[1]
    assert comp_entry.metadata["kind"] == "compaction"
    assert comp_entry.metadata["compaction"]["trigger"] == "auto"
    assert "focus" not in comp_entry.metadata["compaction"]
    # The stream rode over the same WS events as the manual path.
    compaction_events = [
        d for e, d in env["bus"].events if e == "chat.compaction"
    ]
    assert [d["phase"] for d in compaction_events] == ["started", "done"]
    assert compaction_events[0]["trigger"] == "auto"


@pytest.mark.asyncio
async def test_compaction_entry_is_not_in_the_composed_transcript(compact_env) -> None:
    """Review Focus 2: after a compaction entry exists, the NEXT turn's
    composed prompt never carries the summary text (the composer quotes
    only the last USER message — this pins that the system entry can
    never leak in)."""
    env = compact_env
    chat, session = env["chat"], env["session"]
    await env["run_compact"]()

    seen_prompts: list[str] = []
    harness = harness_registry.get(ENGINE_HARNESS_NAME)
    inner = harness._script  # type: ignore[attr-defined]

    async def recording_script(message: Message, on_chunk: Any,
                               on_reasoning: Any, on_tool: Any, trace: Any,
                               on_compaction: Any) -> AgentResult:
        seen_prompts.append(message.content)
        return await inner(message, on_chunk, on_reasoning, on_tool, trace,
                           on_compaction)

    harness._script = recording_script  # type: ignore[attr-defined]

    await chat.run_turn(session_id=session.id, user_content="next question")
    assert seen_prompts, "the next turn must reach the harness"
    assert COMPACT_SUMMARY not in seen_prompts[0]
    assert "thinking about the thread" not in seen_prompts[0]
