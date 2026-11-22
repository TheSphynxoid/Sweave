"""Memory routes take JSON bodies, the shape the UI sends.

The routes used to declare scalar parameters, which FastAPI reads from the
query string, while ``sweave-web/src/api/client.ts`` posts JSON bodies: every
recall/retain from the Memory page was a 422 (open since 2026-09-10, gap audit
1.2). Owner of the contract: ``sweave/web/routers/memory.py``; the UI client is
its consumer. These tests stub the memory tool, so they pin the HTTP contract
only, not any backend.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient


class _RecordingMemoryTool:
    memory = None  # lifespan reads .memory for the chat composer's recall

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def execute(self, action: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append((action, kwargs))
        return {"action": action}


@pytest.fixture
def client_and_tool(monkeypatch, tmp_path):
    from pathlib import Path as PathCls

    from sweave.web import state as state_mod

    monkeypatch.setattr(PathCls, "home", classmethod(lambda cls: tmp_path))
    tool = _RecordingMemoryTool()
    original_build = state_mod.AppState.build

    @classmethod
    def build_with_stub_memory(cls, config_manager):  # type: ignore[no-untyped-def]
        state = original_build.__func__(cls, config_manager)  # type: ignore[attr-defined]
        state.dynamic_agents_path = tmp_path / "agents.yaml"
        state.memory_tool = tool
        return state

    monkeypatch.setattr(state_mod.AppState, "build", build_with_stub_memory)
    from sweave.web.server import app

    with TestClient(app) as c:
        yield c, tool


def test_recall_accepts_the_ui_json_body(client_and_tool):
    client, tool = client_and_tool
    r = client.post("/api/memory/recall", json={"query": "auth", "bank_id": "b1", "limit": 3})
    assert r.status_code == 200, r.text
    assert tool.calls == [("recall", {"query": "auth", "bank_id": "b1", "limit": 3})]


def test_recall_defaults_bank_and_limit(client_and_tool):
    client, tool = client_and_tool
    r = client.post("/api/memory/recall", json={"query": "auth"})
    assert r.status_code == 200, r.text
    assert tool.calls == [("recall", {"query": "auth", "bank_id": None, "limit": 10})]


def test_retain_accepts_the_ui_json_body(client_and_tool):
    client, tool = client_and_tool
    r = client.post(
        "/api/memory/retain", json={"content": "uses JWT", "bank_id": "b1", "tags": ["auth"]}
    )
    assert r.status_code == 200, r.text
    assert tool.calls == [("retain", {"content": "uses JWT", "bank_id": "b1", "tags": ["auth"]})]


def test_reflect_accepts_a_json_body(client_and_tool):
    client, tool = client_and_tool
    r = client.post("/api/memory/reflect", json={"query": "what changed"})
    assert r.status_code == 200, r.text
    assert tool.calls == [("reflect", {"query": "what changed", "bank_id": None})]


def test_missing_required_field_is_a_422(client_and_tool):
    client, tool = client_and_tool
    r = client.post("/api/memory/recall", json={"bank_id": "b1"})
    assert r.status_code == 422
    assert tool.calls == []
