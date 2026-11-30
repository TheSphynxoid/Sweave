"""M2.1 step 3: submit-path plumbing for ``blocking``.

``POST /api/v2/tasks`` accepts optional ``blocking`` (default false);
MCP ``defer`` accepts optional ``blocking`` and passes it through
(non-bool → ``rejected:`` line, same discipline as the estimate
non-dict guard); ``JobRunner.submit`` stores it. Rejected-chain
(loop/depth/budget) rules unchanged.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient


def _build_state(monkeypatch, tmp_path: Path):
    from pathlib import Path as PathCls

    from sweave.web import state as state_mod

    monkeypatch.setattr(PathCls, "home", classmethod(lambda cls: tmp_path))

    original_build = state_mod.AppState.build

    @classmethod
    def build_with_stub_agents(cls, config_manager):
        state = original_build.__func__(cls, config_manager)
        state.dynamic_agents_path = tmp_path / "agents.yaml"

        from sweave.tools import DelegationResult

        class _StubDelegateTool:
            async def execute(self, agent, task, model=None, task_id=None):
                return DelegationResult(
                    success=True, agent=agent, task_id=task_id or "stub",
                    output="stub output", error=None,
                )

        state.delegate_tool = _StubDelegateTool()
        return state

    monkeypatch.setattr(state_mod.AppState, "build", build_with_stub_agents)

    from sweave.web.server import app

    return app


@pytest.fixture
def client(monkeypatch, tmp_path: Path) -> TestClient:
    app = _build_state(monkeypatch, tmp_path)
    with TestClient(app) as c:
        yield c


def test_api_default_false(client: TestClient):
    """No blocking supplied → record carries False (ruling 1)."""
    r = client.post("/api/v2/tasks", json={"task": "x", "agent": "backend"})
    assert r.status_code == 200, r.text
    did = r.json()["delegation_id"]
    rec = client.get(f"/api/delegations/{did}")
    assert rec.status_code == 200
    assert rec.json()["blocking"] is False


def test_api_true_plumbed(client: TestClient):
    r = client.post(
        "/api/v2/tasks",
        json={"task": "x", "agent": "backend", "blocking": True},
    )
    assert r.status_code == 200, r.text
    did = r.json()["delegation_id"]
    rec = client.get(f"/api/delegations/{did}")
    assert rec.status_code == 200
    assert rec.json()["blocking"] is True


@pytest.mark.asyncio
async def test_defer_passes_blocking_true(monkeypatch):
    captured: list[tuple[str, dict]] = []

    async def fake_post(path: str, body: dict, token: str) -> dict:
        captured.append((path, body))
        return {"delegation_id": "del-x", "status": "queued"}

    monkeypatch.setattr("sweave.mcp._http_post", fake_post)

    from mcp.types import CallToolRequestParams

    from sweave.mcp import _defer

    req = CallToolRequestParams(
        name="defer",
        arguments={
            "target": "backend",
            "task": "do it",
            "caller_delegation_id": "del-parent",
            "blocking": True,
        },
    )
    result = await _defer(ctx=None, params=req)
    assert result.is_error is False
    assert captured[0][1]["blocking"] is True


@pytest.mark.asyncio
async def test_defer_rejects_nonbool_blocking():
    from mcp.types import CallToolRequestParams

    from sweave.mcp import _defer

    req = CallToolRequestParams(
        name="defer",
        arguments={
            "target": "backend",
            "task": "do it",
            "caller_delegation_id": "del-parent",
            "blocking": "yes please",
        },
    )
    result = await _defer(ctx=None, params=req)
    assert result.is_error is True
    assert "rejected:" in result.content[0].text
    assert "blocking" in result.content[0].text


def test_defer_schema_advertises_blocking(monkeypatch):
    """The tool schema carries the optional blocking property so
    orchestrators know the slot exists."""
    import asyncio

    # Managed session: the provisioned env token (unprovisioned
    # servers list nothing — context-overhead gate).
    monkeypatch.setenv("SWEAVE_MCP_TOKEN", "test-token")
    from sweave.mcp import _list_tools_handler

    result = asyncio.run(_list_tools_handler(ctx=None, params=None))
    defer = next(t for t in result.tools if t.name == "defer")
    assert "blocking" in defer.input_schema["properties"]
    assert defer.input_schema["required"] == ["target", "task", "caller_delegation_id"]
    # Review choice (v20): both slots advertised.
    assert "review" in defer.input_schema["properties"]
    assert "review_reason" in defer.input_schema["properties"]


@pytest.mark.asyncio
async def test_defer_passes_review_false_with_reason(monkeypatch):
    """review: false + a reason posts both onto the submit body; the
    tool result is still the plain `queued:` line (the settle path is
    unchanged by the choice)."""
    captured: list[tuple[str, dict]] = []

    async def fake_post(path: str, body: dict, token: str) -> dict:
        captured.append((path, body))
        return {"delegation_id": "del-r1", "status": "queued"}

    monkeypatch.setattr("sweave.mcp._http_post", fake_post)

    from mcp.types import CallToolRequestParams

    from sweave.mcp import _defer

    req = CallToolRequestParams(
        name="defer",
        arguments={
            "target": "backend",
            "task": "do it",
            "caller_delegation_id": "del-parent",
            "review": False,
            "review_reason": "cosmetic; the human reviews it inline",
        },
    )
    result = await _defer(ctx=None, params=req)
    assert result.is_error is False
    assert "queued: del-r1" in result.content[0].text
    assert captured[0][1]["review"] is False
    assert captured[0][1]["review_reason"] == "cosmetic; the human reviews it inline"


@pytest.mark.asyncio
async def test_defer_review_true_without_reason_is_fine(monkeypatch):
    """An explicit ask posts review: true and no reason slot."""
    captured: list[tuple[str, dict]] = []

    async def fake_post(path: str, body: dict, token: str) -> dict:
        captured.append((path, body))
        return {"delegation_id": "del-r2", "status": "queued"}

    monkeypatch.setattr("sweave.mcp._http_post", fake_post)

    from mcp.types import CallToolRequestParams

    from sweave.mcp import _defer

    req = CallToolRequestParams(
        name="defer",
        arguments={
            "target": "backend",
            "task": "do it",
            "caller_delegation_id": "del-parent",
            "review": True,
        },
    )
    result = await _defer(ctx=None, params=req)
    assert result.is_error is False
    assert captured[0][1]["review"] is True
    assert "review_reason" not in captured[0][1]


@pytest.mark.asyncio
async def test_defer_rejects_skip_without_reason():
    """A skip without a why is refused at the boundary with the locked
    string (malformed-call remedy: fix the call and retry)."""
    from mcp.types import CallToolRequestParams

    from sweave.mcp import _defer

    req = CallToolRequestParams(
        name="defer",
        arguments={
            "target": "backend",
            "task": "do it",
            "caller_delegation_id": "del-parent",
            "review": False,
        },
    )
    result = await _defer(ctx=None, params=req)
    assert result.is_error is True
    text = result.content[0].text
    assert text == "rejected: 'review_reason' is required when review is false"


@pytest.mark.asyncio
async def test_defer_rejects_review_reason_without_review():
    """The reason only accompanies an explicit choice (one referent per
    word — the delegator's rationale already has ``reason``)."""
    from mcp.types import CallToolRequestParams

    from sweave.mcp import _defer

    req = CallToolRequestParams(
        name="defer",
        arguments={
            "target": "backend",
            "task": "do it",
            "caller_delegation_id": "del-parent",
            "review_reason": "why",
        },
    )
    result = await _defer(ctx=None, params=req)
    assert result.is_error is True
    text = result.content[0].text
    assert "rejected:" in text
    assert "only valid when 'review' is stated" in text


@pytest.mark.asyncio
async def test_defer_rejects_nonbool_review_and_bad_reason_type():
    """Non-bool review and non-string reason are malformed calls."""
    from mcp.types import CallToolRequestParams

    from sweave.mcp import _defer

    req = CallToolRequestParams(
        name="defer",
        arguments={
            "target": "backend",
            "task": "do it",
            "caller_delegation_id": "del-parent",
            "review": "yes please",
        },
    )
    result = await _defer(ctx=None, params=req)
    assert result.is_error is True
    text = result.content[0].text
    assert text.startswith("rejected: 'review' must be a boolean")

    req2 = CallToolRequestParams(
        name="defer",
        arguments={
            "target": "backend",
            "task": "do it",
            "caller_delegation_id": "del-parent",
            "review": True,
            "review_reason": 42,
        },
    )
    result2 = await _defer(ctx=None, params=req2)
    assert result2.is_error is True
    assert (
        result2.content[0].text
        == "rejected: 'review_reason' must be a string when present"
    )


@pytest.mark.asyncio
async def test_defer_caps_review_reason_at_2000_chars(monkeypatch):
    """Same bound as report_back's summary: the reason is an
    LLM-supplied string persisted on the record."""
    from mcp.types import CallToolRequestParams

    from sweave.mcp import _defer

    req = CallToolRequestParams(
        name="defer",
        arguments={
            "target": "backend",
            "task": "do it",
            "caller_delegation_id": "del-parent",
            "review": False,
            "review_reason": "x" * 2001,
        },
    )
    result = await _defer(ctx=None, params=req)
    assert result.is_error is True
    assert (
        result.content[0].text
        == "rejected: 'review_reason' must be at most 2000 characters "
        "when present"
    )

    captured: list[tuple[str, dict]] = []

    async def fake_post(path: str, body: dict, token: str) -> dict:
        captured.append((path, body))
        return {"delegation_id": "del-r3", "status": "queued"}

    monkeypatch.setattr("sweave.mcp._http_post", fake_post)
    req2 = CallToolRequestParams(
        name="defer",
        arguments={
            "target": "backend",
            "task": "do it",
            "caller_delegation_id": "del-parent",
            "review": False,
            "review_reason": "x" * 2000,
        },
    )
    result2 = await _defer(ctx=None, params=req2)
    assert result2.is_error is False
    assert captured[0][1]["review_reason"] == "x" * 2000


@pytest.mark.asyncio
async def test_submit_stores_blocking(tmp_path: Path):
    """JobRunner.submit persists the flag on the record."""
    from sweave.runtime.delegation_store import PerProjectDelegationStores
    from sweave.runtime.job_runner import JobRunner
    from sweave.tools import DelegateTaskTool

    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    stores = PerProjectDelegationStores()
    runner = JobRunner(
        delegate_tool=DelegateTaskTool.__new__(DelegateTaskTool),
        delegation_stores=stores,
    )
    d = await runner.submit(
        agent="backend", task="t", project_name="p", blocking=True,
    )
    assert d.blocking is True
    # Default path still False.
    d2 = await runner.submit(agent="backend", task="t2", project_name="p")
    assert d2.blocking is False


# ---------------------------------------------------------------------------
# Review choice (v20, 2026-12-01 ruling): the orchestrator's submit-time
# decision on the automatic reviewer.
# ---------------------------------------------------------------------------


def test_review_choice_pair_validation():
    """The pair validator: omitted = unchanged behavior; False REQUIRES
    a non-empty reason (the plan's locked string); the reason alone is
    refused (one referent per word — the delegator's rationale already
    has ``reason``); a too-long reason is refused; True accepts (and
    keeps) an optional reason."""
    from fastapi import HTTPException

    from sweave.web.routers.delegations import _validate_review_choice

    # Omitted pair = the default (reviewed as today).
    assert _validate_review_choice(None, None) == (None, None)
    # Explicit True, no reason — fine, reason stays None.
    assert _validate_review_choice(True, None) == (True, None)
    # Explicit True with a reason — kept (the reason rides the choice).
    assert _validate_review_choice(True, "because") == (True, "because")
    # Explicit False requires a non-empty reason (whitespace counts as
    # empty).
    assert _validate_review_choice(False, "trivial; human reviews it") == (
        False,
        "trivial; human reviews it",
    )
    for missing in (None, "", "   "):
        try:
            _validate_review_choice(False, missing)
        except HTTPException as e:
            assert e.status_code == 400
            assert "'review_reason' is required when review is false" in str(
                e.detail
            )
        else:  # pragma: no cover
            raise AssertionError("expected HTTP 400 for a reason-less skip")
    # The reason only accompanies an explicit choice.
    try:
        _validate_review_choice(None, "orphan reason")
    except HTTPException as e:
        assert e.status_code == 400
        assert "only valid when 'review' is stated" in str(e.detail)
    else:  # pragma: no cover
        raise AssertionError("expected HTTP 400 for an orphan review_reason")
    # Cap: same bound as report_back's summary (LLM-supplied string
    # persisted on a record). The message is pinned EXACTLY: the MCP
    # and engine mirrors spell it the same way ("when present"), so
    # the 400 the orchestrator reads cannot depend on which surface
    # sent it (N2, patch 2026-12-01).
    try:
        _validate_review_choice(False, "x" * 2001)
    except HTTPException as e:
        assert e.status_code == 400
        assert str(e.detail) == (
            "'review_reason' must be at most 2000 characters when present"
        )
    else:  # pragma: no cover
        raise AssertionError("expected HTTP 400 for an over-cap reason")
    assert _validate_review_choice(False, "x" * 2000) == (False, "x" * 2000)


def test_api_review_choice_route(client: TestClient):
    """POST /api/v2/tasks validates the pair and persists it on the
    record. Fail fast at submit: a malformed pair is a 400, never a
    mystery default three layers down (harness-override discipline)."""
    # A skip with a reason lands on the record (still status queued —
    # the settle path is untouched by the choice).
    r = client.post(
        "/api/v2/tasks",
        json={
            "task": "x",
            "agent": "backend",
            "review": False,
            "review_reason": "cosmetic; the human reviews it inline",
        },
    )
    assert r.status_code == 200, r.text
    did = r.json()["delegation_id"]
    rec = client.get(f"/api/delegations/{did}").json()
    assert rec["review_choice"] is False
    assert rec["review_choice_reason"] == "cosmetic; the human reviews it inline"

    # A skip without a reason: 400 with the locked string.
    r = client.post(
        "/api/v2/tasks",
        json={"task": "x", "agent": "backend", "review": False},
    )
    assert r.status_code == 400
    assert "'review_reason' is required when review is false" in r.text

    # The reason without a choice: 400 (one referent per word).
    r = client.post(
        "/api/v2/tasks",
        json={"task": "x", "agent": "backend", "review_reason": "why"},
    )
    assert r.status_code == 400
    assert "only valid when 'review' is stated" in r.text

    # Over-cap reason: 400.
    r = client.post(
        "/api/v2/tasks",
        json={
            "task": "x",
            "agent": "backend",
            "review": False,
            "review_reason": "x" * 2001,
        },
    )
    assert r.status_code == 400
    assert (
        "'review_reason' must be at most 2000 characters when present"
        in r.text
    )

    # Omitted choice: the record carries None (reviewed as today).
    r = client.post("/api/v2/tasks", json={"task": "x", "agent": "backend"})
    assert r.status_code == 200, r.text
    rec = client.get(f"/api/delegations/{r.json()['delegation_id']}").json()
    assert rec["review_choice"] is None
    assert rec["review_choice_reason"] is None


@pytest.mark.asyncio
async def test_submit_stores_review_choice(tmp_path: Path):
    """JobRunner.submit persists the pair on the record; the default is
    the unchanged behavior (None/None)."""
    from sweave.runtime.delegation_store import PerProjectDelegationStores
    from sweave.runtime.job_runner import JobRunner
    from sweave.tools import DelegateTaskTool

    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    stores = PerProjectDelegationStores()
    runner = JobRunner(
        delegate_tool=DelegateTaskTool.__new__(DelegateTaskTool),
        delegation_stores=stores,
    )
    d = await runner.submit(
        agent="backend",
        task="t",
        project_name="p",
        review_choice=False,
        review_choice_reason="cosmetic",
    )
    assert d.review_choice is False
    assert d.review_choice_reason == "cosmetic"
    # Default path: not stated.
    d2 = await runner.submit(agent="backend", task="t2", project_name="p")
    assert d2.review_choice is None
    assert d2.review_choice_reason is None
