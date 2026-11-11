"""Session handoff v1: HTTP routes (human + internal MCP-token routes).

Drives the real FastAPI app against a real HandoffService; only the
first-turn runner is faked.
"""

from __future__ import annotations

import asyncio

from fastapi.testclient import TestClient


def _boot(client: TestClient, tmp_home):
    from sweave.web.server import app

    state = app.state.app_state
    turns: list[tuple[str, str]] = []

    async def start_turn(sid: str, text: str):
        turns.append((sid, text))

    state.handoff_service._start_turn = start_turn
    workdir = tmp_home / "work"
    workdir.mkdir()
    r = client.post("/api/projects", json={"name": "HoP", "path": str(workdir)})
    assert r.status_code == 200, r.text
    r = client.post("/api/sessions", json={"name": "origin", "project_name": "HoP"})
    assert r.status_code == 200, r.text
    return state, workdir, r.json()["session"]["id"], turns


def _drain(state):
    async def go():
        await asyncio.gather(*list(state.handoff_service._tasks), return_exceptions=True)

    asyncio.run(go())


def _add_turn(state, workdir, session_id, *, agent="orchestrator", kind="chat"):
    """A chat-turn delegation the internal routes resolve the caller from."""
    from sweave.runtime.delegation_store import Delegation

    rec = Delegation(
        agent=agent, kind=kind, status="running", parent_session_id=session_id,
        project_name="HoP",
    )

    async def go():
        store = await state.delegation_stores.for_project(workdir)
        await store.add(rec)

    asyncio.run(go())
    return rec.delegation_id


def _token():
    from sweave.mcp import get_or_create_token

    return {"X-Sweave-MCP-Token": get_or_create_token()}


def _human_handoff(client, origin_id):
    r = client.post(
        f"/api/sessions/{origin_id}/handoffs", json={"brief": "do the thing", "title": "T1"}
    )
    assert r.status_code == 200, r.text
    return r.json()


REPORT = {"status": "completed", "summary": "did the thing", "outcomes": ["ok"]}


def test_human_handoff_endpoint(monkeypatch, tmp_home):
    from sweave.web.server import app

    with TestClient(app) as client:
        state, _, origin_id, turns = _boot(client, tmp_home)
        body = _human_handoff(client, origin_id)
        _drain(state)
        assert body["status"] == "queued"
        assert body["delegation_id"] and body["target_session_id"]
        assert [t[0] for t in turns] == [body["target_session_id"]]
        r = client.post(f"/api/sessions/{origin_id}/handoffs", json={"brief": "   "})
        assert r.status_code == 400
        assert "empty brief" in r.json()["detail"]
        r = client.post("/api/sessions/nope/handoffs", json={"brief": "x"})
        assert r.status_code == 404


def test_human_report_endpoint_409_on_second(monkeypatch, tmp_home):
    from sweave.web.server import app

    with TestClient(app) as client:
        state, _, origin_id, _ = _boot(client, tmp_home)
        body = _human_handoff(client, origin_id)
        _drain(state)
        r = client.post(f"/api/handoffs/{body['delegation_id']}/report", json=REPORT)
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "reported"
        r = client.post(f"/api/handoffs/{body['delegation_id']}/report", json=REPORT)
        assert r.status_code == 409
        assert "already reported" in r.json()["detail"]


def test_cancel_endpoint(monkeypatch, tmp_home):
    from sweave.web.server import app

    with TestClient(app) as client:
        state, workdir, origin_id, _ = _boot(client, tmp_home)
        body = _human_handoff(client, origin_id)
        _drain(state)
        r = client.post(f"/api/handoffs/{body['delegation_id']}/cancel")
        assert r.status_code == 200, r.text

        async def go():
            store = await state.delegation_stores.for_project(workdir)
            return store.get(body["delegation_id"])

        rec = asyncio.run(go())
        assert rec.status == "failed"
        assert rec.report.status == "abandoned"
        assert "cancelled by user" in rec.report.summary


def test_internal_requires_mcp_token(monkeypatch, tmp_home):
    from sweave.web.server import app

    with TestClient(app) as client:
        _boot(client, tmp_home)
        r = client.post(
            "/api/mcp/handoffs",
            json={"brief": "x", "reason": "y", "caller_delegation_id": "abc123"},
        )
        assert r.status_code == 401
        r = client.post(
            "/api/mcp/handoffs/report",
            json={"caller_delegation_id": "abc123", **REPORT},
            headers={"X-Sweave-MCP-Token": "wrong"},
        )
        assert r.status_code == 401


def test_internal_rejects_specialist_caller(monkeypatch, tmp_home):
    from sweave.web.server import app

    with TestClient(app) as client:
        state, workdir, origin_id, turns = _boot(client, tmp_home)
        specialist = _add_turn(state, workdir, origin_id, agent="backend", kind="task")
        r = client.post(
            "/api/mcp/handoffs",
            json={"brief": "x", "reason": "y", "caller_delegation_id": specialist},
            headers=_token(),
        )
        assert r.status_code == 200, r.text
        assert r.json()["text"] == "rejected: only the orchestrator can hand off"
        r = client.post(
            "/api/mcp/handoffs/report",
            json={"caller_delegation_id": specialist, **REPORT},
            headers=_token(),
        )
        assert r.json()["text"] == "rejected: only the orchestrator can report"
        r = client.post(
            "/api/mcp/handoffs",
            json={"brief": "x", "reason": "y", "caller_delegation_id": "../evil"},
            headers=_token(),
        )
        assert r.json()["text"].startswith("rejected:")
        # The orchestrator's own turn is accepted (default policy: confirm).
        turn = _add_turn(state, workdir, origin_id)
        r = client.post(
            "/api/mcp/handoffs",
            json={"brief": "x", "reason": "y", "caller_delegation_id": turn},
            headers=_token(),
        )
        assert r.json()["text"].startswith("escalated:")
        assert turns == []


def test_internal_report_from_non_handoff_session_rejected(monkeypatch, tmp_home):
    from sweave.web.server import app

    with TestClient(app) as client:
        state, workdir, origin_id, _ = _boot(client, tmp_home)
        turn = _add_turn(state, workdir, origin_id)
        r = client.post(
            "/api/mcp/handoffs/report",
            json={"caller_delegation_id": turn, **REPORT},
            headers=_token(),
        )
        assert r.status_code == 200, r.text
        assert r.json()["text"] == "rejected: not a handed-off session"
        # A handed-off session's orchestrator can report.
        body = _human_handoff(client, origin_id)
        _drain(state)
        t_turn = _add_turn(state, workdir, body["target_session_id"])
        r = client.post(
            "/api/mcp/handoffs/report",
            json={"caller_delegation_id": t_turn, **REPORT},
            headers=_token(),
        )
        assert r.json()["text"].startswith(f"reported: {body['delegation_id']} ")
        assert "do not call report_back again" in r.json()["text"]


def test_session_handoffs_view_and_origin_link(monkeypatch, tmp_home):
    from sweave.web.server import app

    with TestClient(app) as client:
        state, _, origin_id, _ = _boot(client, tmp_home)
        body = _human_handoff(client, origin_id)
        _drain(state)
        tid = body["target_session_id"]
        r = client.get(f"/api/sessions/{origin_id}/handoffs")
        assert r.status_code == 200, r.text
        view = r.json()
        assert view["incoming"] is None
        assert [h["delegation_id"] for h in view["outgoing"]] == [body["delegation_id"]]
        assert view["outgoing"][0]["target_session_id"] == tid
        r = client.get(f"/api/sessions/{tid}/handoffs")
        incoming = r.json()["incoming"]
        assert incoming["delegation_id"] == body["delegation_id"]
        assert incoming["task"] == "do the thing"
        assert incoming["origin_session_id"] == origin_id
        assert incoming["origin_exists"] is True
        sessions = client.get("/api/sessions").json()
        rows = sessions["sessions"] if isinstance(sessions, dict) else sessions
        t_row = next(s for s in rows if s["id"] == tid)
        assert t_row["handoff_of"] == body["delegation_id"]
        assert t_row["handoff_origin"] == origin_id
        r = client.post(f"/api/handoffs/{body['delegation_id']}/report", json=REPORT)
        out = client.get(f"/api/sessions/{origin_id}/handoffs").json()["outgoing"][0]
        assert out["status"] == "review" and out["report"]["summary"] == "did the thing"


def _set_policy_like(state, origin_id):
    """A pending orchestrator handoff awaiting human confirmation."""

    async def go():
        return await state.handoff_service.create(
            origin_session_id=origin_id, brief="do the thing", title="T1", mode=None,
            initiator="orchestrator", reason="because",
        )

    return asyncio.run(go())
