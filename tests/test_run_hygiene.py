"""Small run-hygiene fixes found in slash-commands run 2 (2026-11-26).

* The text of separate model steps is separated in the recorded output
  (it ran together: "…sections:Now the tests…").
* A task submitted without a model records the model it ran on (the
  backstop reviewer's cost read as unknown).
* A compact-only run creates no scratch folder (196 empty ones on the
  box), and a second concurrent ``/compact`` is refused, not queued.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from sweave.runtime.specialist_store import model_ref_string, parse_model_ref


async def _engine_output(tmp_path: Path, lines: list[str]) -> str:
    from sweave.engine.protocol import PROTOCOL_VERSION
    from sweave.harness.base import AgentSpec, Message
    from sweave.harness.engine import SweaveEngineProcess

    class _Resp:
        status_code = 200
        headers = {"X-Sweave-Engine-Protocol": PROTOCOL_VERSION}

        def raise_for_status(self) -> None:
            pass

        async def aread(self) -> bytes:
            return b""

        async def aiter_lines(self):
            for line in lines:
                yield line

    class _CM:
        async def __aenter__(self):
            return _Resp()

        async def __aexit__(self, *a: object) -> bool:
            return False

    class _Client:
        def stream(self, method: str, url: str, json=None, **kw):
            return _CM()

    spec = AgentSpec(
        name="o", role="o", model="", system_prompt="", worktree_path=tmp_path,
        memory_bank="", tools=[], env={}, harness="sweave-engine",
    )
    proc = SweaveEngineProcess(spec, "http://127.0.0.1:9", "eng_gap")
    proc._client = _Client()  # type: ignore[assignment]
    result = await proc.send(Message(type="user", content="hi", metadata={}))
    return result.output


def _tok(text: str) -> str:
    import json

    return "data: " + json.dumps({"event": "token", "text": text})


TOOL = 'data: {"event": "tool.completed", "callID": "c1", "tool": "read", "state": {"status": "completed"}}'
DONE = 'data: {"event": "done", "output": ""}'


async def test_text_from_separate_steps_is_separated(tmp_path: Path):
    out = await _engine_output(
        tmp_path, [_tok("Here are the "), _tok("sections:"), TOOL, _tok("Now the tests"), DONE]
    )
    assert out == "Here are the sections:\n\nNow the tests"


async def test_one_step_streamed_in_pieces_is_not_split(tmp_path: Path):
    out = await _engine_output(tmp_path, [_tok("All "), _tok("done."), DONE])
    assert out == "All done."


async def test_a_step_that_already_ends_a_line_gets_one_more_newline(tmp_path: Path):
    out = await _engine_output(
        tmp_path,
        [_tok("Plan:\n"), TOOL, _tok("Step two"), 'data: {"event": "step.boundary"}', _tok("Done"), DONE],
    )
    assert out == "Plan:\n\nStep two\n\nDone"


def test_model_ref_string_is_the_record_spelling_without_a_variant():
    # Model variants (2026-11-30): the variant is its own field, so the
    # record spelling never carries a ``+`` suffix.
    for text in ("opencode-go/glm-5.3-flash", "bare-model"):
        assert model_ref_string(parse_model_ref(text)) == text
    assert model_ref_string(parse_model_ref("openrouter/x/y:free+low")) == "openrouter/x/y:free"
    assert model_ref_string(None) == ""


async def test_a_compact_run_makes_no_scratch_folder(monkeypatch, tmp_path: Path):
    import sweave.runtime.specialist_runtime as rt
    from sweave.harness.base import AgentResult
    from tests.test_engine_selection import (
        _delegation,
        _register_fake,
        _runtime,
        _specialist,
        _Trace,
    )

    made: list[str] = []
    monkeypatch.setattr(rt, "ensure_scratch_folder", lambda did: made.append(did) or None)

    async def script(message, trace):
        return AgentResult(success=True, output="ok")

    seen: list = []
    _register_fake(monkeypatch, script, seen)
    common = dict(
        specialist=_specialist(), worktree_path=tmp_path, trace=_Trace(),
        project_dir=tmp_path, permission_roots=[],
    )
    await _runtime()._run_engine_attempt(
        delegation=_delegation(delegation_id="d-compact"), message="", compact={}, **common
    )
    await _runtime()._run_engine_attempt(
        delegation=_delegation(delegation_id="d-turn"), message="hello", **common
    )
    assert made == ["d-turn"]


async def test_a_second_compact_is_refused_while_one_runs():
    from sweave.chat.loop import ChatLoop, TurnActiveError

    loop = object.__new__(ChatLoop)
    lock = asyncio.Lock()
    loop._ensure_idle = lambda sid: None  # type: ignore[method-assign]
    loop.project_manager = SimpleNamespace(
        get_session=lambda sid: SimpleNamespace(id=sid, project_name=None)
    )
    loop.project_dir_resolver = lambda name: None
    loop._workspace_for_session = lambda s, d: Path(".")  # type: ignore[method-assign]

    async def _spec(*a, **k):
        return SimpleNamespace()

    async def _model(*a, **k):
        return ""

    async def _lock_for(sid):
        return lock

    loop._resolve_orchestrator_specialist = _spec  # type: ignore[method-assign]
    loop._resolve_model = _model  # type: ignore[method-assign]
    loop._turn_scope_for = lambda name: {}  # type: ignore[method-assign]
    loop._lock_for = _lock_for  # type: ignore[method-assign]
    async with lock:
        with pytest.raises(TurnActiveError, match="already compacting"):
            await loop.run_compact(session_id="S1")


async def test_a_task_without_a_model_records_the_one_it_ran_on(tmp_path: Path):
    from sweave.runtime.specialist_store import Specialist
    from tests.test_children_wire_death import _make_runner

    class _Runtime:
        async def run(self, *, specialist, delegation, worktree_path, message, trace, **kw):
            return "reviewed"

    runner, _stores = _make_runner(tmp_path, runtime=_Runtime())
    runner.specialist_factory = lambda name, project=None: Specialist(
        name=name, current_model="opencode-go/glm-5.3-flash"
    )
    d = await runner.submit("reviewer", "review it", project_name="p1")
    final = await runner.wait(d.delegation_id, timeout=5)
    assert final is not None
    assert final.model == "opencode-go/glm-5.3-flash"
