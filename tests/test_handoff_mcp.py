"""Session handoff v1: the MCP ``hand_off`` / ``report_back`` tools.

The HTTP layer is stubbed (``sweave.mcp._http_post``); the routes behind
it are covered by tests/test_handoff_api.py.
"""

from __future__ import annotations

import pytest
from mcp.types import CallToolRequestParams, PaginatedRequestParams


@pytest.mark.asyncio
async def test_tools_listed_for_orchestrator(monkeypatch):
    monkeypatch.setenv("SWEAVE_MCP_TOKEN", "test-token")
    from sweave.mcp import _list_tools_handler

    result = await _list_tools_handler(ctx=None, params=PaginatedRequestParams())
    tools = {t.name: t for t in result.tools}
    assert {"hand_off", "report_back"} <= set(tools)
    assert set(tools["hand_off"].input_schema["required"]) == {
        "brief", "reason", "caller_delegation_id",
    }
    report = tools["report_back"].input_schema
    assert set(report["required"]) == {"status", "summary", "caller_delegation_id"}
    assert report["properties"]["status"]["enum"] == ["completed", "partial", "abandoned"]


def test_specialists_are_denied_both_tools():
    from sweave.runtime.agent_permission import render_agent_permission_profile

    specialist = render_agent_permission_profile(is_orchestrator=False)
    assert specialist.get("sweave_hand_off") == "deny"
    assert specialist.get("sweave_report_back") == "deny"
    orchestrator = render_agent_permission_profile(is_orchestrator=True)
    assert orchestrator.get("sweave_hand_off") != "deny"
    assert orchestrator.get("sweave_report_back") != "deny"


@pytest.mark.asyncio
async def test_hand_off_posts_and_returns_text(monkeypatch):
    monkeypatch.setenv("SWEAVE_MCP_TOKEN", "test-token")
    captured: list[tuple[str, dict]] = []

    async def fake_post(path: str, body: dict, token: str) -> dict:
        captured.append((path, body))
        return {"text": "escalated: awaiting human confirmation (handoff h1)"}

    monkeypatch.setattr("sweave.mcp._http_post", fake_post)
    from sweave.mcp import _call_tool_dispatcher

    result = await _call_tool_dispatcher(None, CallToolRequestParams(
        name="hand_off",
        arguments={
            "brief": "Write the docs", "title": "Docs", "reason": "separate stream",
            "caller_delegation_id": "turn123",
        },
    ))
    assert captured == [("/api/mcp/handoffs", {
        "brief": "Write the docs", "title": "Docs", "reason": "separate stream",
        "caller_delegation_id": "turn123",
    })]
    assert result.content[0].text == "escalated: awaiting human confirmation (handoff h1)"
    assert result.is_error is False


@pytest.mark.asyncio
async def test_report_back_posts_and_returns_text(monkeypatch):
    monkeypatch.setenv("SWEAVE_MCP_TOKEN", "test-token")
    captured: list[tuple[str, dict]] = []

    async def fake_post(path: str, body: dict, token: str) -> dict:
        captured.append((path, body))
        return {"text": "rejected: not a handed-off session"}

    monkeypatch.setattr("sweave.mcp._http_post", fake_post)
    from sweave.mcp import _call_tool_dispatcher

    result = await _call_tool_dispatcher(None, CallToolRequestParams(
        name="report_back",
        arguments={
            "status": "completed", "summary": "done", "outcomes": ["a"],
            "artifacts": [{"kind": "branch", "ref": "feat/x"}],
            "caller_delegation_id": "turn9",
        },
    ))
    path, body = captured[0]
    assert path == "/api/mcp/handoffs/report"
    assert body["summary"] == "done" and body["caller_delegation_id"] == "turn9"
    assert body["artifacts"] == [{"kind": "branch", "ref": "feat/x"}]
    assert result.content[0].text == "rejected: not a handed-off session"
    assert result.is_error is True


@pytest.mark.asyncio
async def test_bad_caller_id_rejected(monkeypatch):
    monkeypatch.setenv("SWEAVE_MCP_TOKEN", "test-token")

    async def fake_post(path: str, body: dict, token: str) -> dict:
        raise AssertionError("must not reach the API")

    monkeypatch.setattr("sweave.mcp._http_post", fake_post)
    from sweave.mcp import _call_tool_dispatcher

    for name, args in (
        ("hand_off", {"brief": "x", "reason": "y", "caller_delegation_id": "../up"}),
        ("report_back", {"status": "completed", "summary": "s"}),
    ):
        result = await _call_tool_dispatcher(
            None, CallToolRequestParams(name=name, arguments=args)
        )
        assert result.is_error is True
        assert result.content[0].text.startswith("rejected:")
