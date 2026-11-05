"""Session handoff v1: ``handoff_id`` rides from the Session to the engine.

An orchestrator chat turn in a session started by a handoff carries the
session's ``handoff_of`` as the additive ``handoff_id`` run field, which
is what makes the engine offer ``report_back``.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from sweave.harness.base import AgentResult
from tests.test_engine_selection import (
    _delegation,
    _register_fake,
    _runtime,
    _specialist,
    _Trace,
)


def _valid_run_body(**extra):
    body = {
        "session_id": "eng_1",
        "composed_prompt": "hi",
        "tools": [],
        "permission_map": {},
        "model": {"providerID": "p", "modelID": "m"},
        "turn_timeout": 60,
        "cwd": "C:/work",
    }
    body.update(extra)
    return body


def test_validate_run_request_accepts_handoff_id():
    from sweave.engine.protocol import RUN_REQUEST_OPTIONAL, validate_run_request

    assert "handoff_id" in RUN_REQUEST_OPTIONAL
    assert validate_run_request(_valid_run_body(handoff_id="h1"))["handoff_id"] == "h1"
    with pytest.raises(ValueError, match="bad:handoff_id"):
        validate_run_request(_valid_run_body(handoff_id=7))


@pytest.mark.asyncio
async def test_handoff_id_reaches_run_body(tmp_path: Path):
    from sweave.engine.protocol import PROTOCOL_VERSION
    from sweave.harness.base import AgentSpec, Message
    from sweave.harness.engine import SweaveEngineProcess

    seen: list[dict] = []

    class _FakeResp:
        status_code = 200
        headers = {"X-Sweave-Engine-Protocol": PROTOCOL_VERSION}

        def raise_for_status(self) -> None:
            pass

        async def aread(self) -> bytes:
            return b""

        async def aiter_lines(self):
            yield 'data: {"event": "done", "output": "ok"}'

    class _FakeCM:
        async def __aenter__(self):
            return _FakeResp()

        async def __aexit__(self, *a: object) -> bool:
            return False

    class _FakeClient:
        def stream(self, method: str, url: str, json=None, **kw):
            seen.append(json)
            return _FakeCM()

    spec = AgentSpec(
        name="o", role="o", model="", system_prompt="", worktree_path=tmp_path,
        memory_bank="", tools=[], env={}, harness="sweave-engine",
    )
    proc = SweaveEngineProcess(spec, "http://127.0.0.1:9", "eng_wire_h")
    proc._client = _FakeClient()  # type: ignore[assignment]
    await proc.send(Message(type="user", content="hi", metadata={"handoff_id": "h1"}))
    await proc.send(Message(type="user", content="hi", metadata={}))
    assert seen[0]["handoff_id"] == "h1"
    assert "handoff_id" not in seen[1]


async def _attempt(monkeypatch, tmp_path, *, handoff_of, is_orchestrator=True, kind="chat"):
    import sweave.projects as projects

    monkeypatch.setattr(
        projects.project_manager, "get_session_meta",
        lambda sid: SimpleNamespace(id=sid, handoff_of=handoff_of) if sid == "S1" else None,
    )
    seen: list = []

    async def script(message, trace):
        return AgentResult(success=True, output="ok")

    _register_fake(monkeypatch, script, seen)
    await _runtime()._run_engine_attempt(
        specialist=_specialist(
            name="orchestrator" if is_orchestrator else "worker",
            is_orchestrator=is_orchestrator, system_prompt="CHARTER",
        ),
        delegation=_delegation(
            agent="orchestrator" if is_orchestrator else "worker",
            kind=kind, parent_session_id="S1",
        ),
        worktree_path=tmp_path, message="hello", trace=_Trace(),
        project_dir=tmp_path, permission_roots=[],
    )
    return seen[0].metadata


@pytest.mark.asyncio
async def test_orchestrator_turn_in_handed_off_session_carries_handoff_id(
    monkeypatch, tmp_path: Path
):
    meta = await _attempt(monkeypatch, tmp_path, handoff_of="h1")
    assert meta["handoff_id"] == "h1"


@pytest.mark.asyncio
async def test_no_handoff_id_for_ordinary_sessions_or_specialists(monkeypatch, tmp_path: Path):
    assert "handoff_id" not in await _attempt(monkeypatch, tmp_path, handoff_of=None)
    assert "handoff_id" not in await _attempt(
        monkeypatch, tmp_path, handoff_of="h1", is_orchestrator=False, kind="task"
    )
