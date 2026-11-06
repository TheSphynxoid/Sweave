"""Session handoff v1: confirm-answer route + session-delete lifecycle hooks.

Drives the real FastAPI routes (answer, session delete) against a real
HandoffService; only the first-turn runner is faked.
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


def _create(state, origin_id, *, initiator):
    async def go():
        out = await state.handoff_service.create(
            origin_session_id=origin_id, brief="do the thing", title="T1", mode=None,
            initiator=initiator, reason="because",
        )
        await asyncio.gather(*list(state.handoff_service._tasks), return_exceptions=True)
        return out

    return asyncio.run(go())


def _rec(state, workdir, delegation_id):
    async def go():
        store = await state.delegation_stores.for_project(workdir)
        return store.get(delegation_id)

    return asyncio.run(go())


def _confirm(state, origin_id):
    state.handoff_service  # noqa: B018 - must exist
    origin = _set_policy(origin_id, "confirm")
    return _create(state, origin.id, initiator="orchestrator")


def _set_policy(session_id, policy):
    from sweave.projects import project_manager

    s = project_manager.get_session(session_id)
    s.handoff_policy = policy
    project_manager.save_session(s)
    return s


def test_approve_answer_launches_target(monkeypatch, tmp_home):
    from sweave.web.server import app

    with TestClient(app) as client:
        state, workdir, origin_id, turns = _boot(client, tmp_home)
        out = _confirm(state, origin_id)
        assert out.status == "escalated"
        assert _rec(state, workdir, out.delegation_id).target_session_id is None
        r = client.post(
            f"/api/delegations/{out.delegation_id}/answer", json={"response": "approve"}
        )
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "answered"
        rec = _rec(state, workdir, out.delegation_id)
        assert rec.status == "running" and rec.target_session_id
        assert [t[0] for t in turns] == [rec.target_session_id]


def test_decline_answer_abandons(monkeypatch, tmp_home):
    from sweave.web.server import app

    with TestClient(app) as client:
        state, workdir, origin_id, turns = _boot(client, tmp_home)
        out = _confirm(state, origin_id)
        r = client.post(
            f"/api/delegations/{out.delegation_id}/answer", json={"response": "decline"}
        )
        assert r.status_code == 200, r.text
        rec = _rec(state, workdir, out.delegation_id)
        assert rec.status == "failed" and rec.target_session_id is None
        assert turns == []
        assert "declined by human" in rec.report.summary


def test_free_text_answer_is_not_approval(monkeypatch, tmp_home):
    from sweave.web.server import app

    with TestClient(app) as client:
        state, workdir, origin_id, turns = _boot(client, tmp_home)
        out = _confirm(state, origin_id)
        client.post(
            f"/api/delegations/{out.delegation_id}/answer", json={"response": "sure why not"}
        )
        rec = _rec(state, workdir, out.delegation_id)
        assert rec.status == "failed" and turns == []


def test_cancelling_a_queued_request_closes_its_question(monkeypatch, tmp_home):
    from sweave.web.server import app

    with TestClient(app) as client:
        state, workdir, origin_id, turns = _boot(client, tmp_home)
        out = _confirm(state, origin_id)
        assert _rec(state, workdir, out.delegation_id).needs_attention is True
        r = client.post(f"/api/handoffs/{out.delegation_id}/cancel")
        assert r.status_code == 200, r.text

        esc = client.get(f"/api/delegations/{out.delegation_id}/escalation").json()
        assert esc["status"] == "skipped"
        assert esc["response"] == "cancelled by user"
        rec = _rec(state, workdir, out.delegation_id)
        assert rec.status == "failed" and rec.needs_attention is False

        # A late approve from a page still showing the buttons does nothing.
        r = client.post(
            f"/api/delegations/{out.delegation_id}/answer", json={"response": "approve"}
        )
        assert r.status_code == 200, r.text
        assert r.json()["resolved"] is False
        rec = _rec(state, workdir, out.delegation_id)
        assert rec.target_session_id is None and turns == []


def test_answering_keeps_its_own_response_when_the_handoff_closes(monkeypatch, tmp_home):
    from sweave.web.server import app

    with TestClient(app) as client:
        state, _workdir, origin_id, _turns = _boot(client, tmp_home)
        out = _confirm(state, origin_id)
        client.post(f"/api/delegations/{out.delegation_id}/answer", json={"response": "decline"})
        esc = client.get(f"/api/delegations/{out.delegation_id}/escalation").json()
        assert esc["status"] == "answered" and esc["response"] == "decline"


def test_delete_target_session_abandons_handoff(monkeypatch, tmp_home):
    from sweave.web.server import app

    with TestClient(app) as client:
        state, workdir, origin_id, _turns = _boot(client, tmp_home)
        out = _create(state, origin_id, initiator="human")
        target_id = out.target_session_id
        assert _rec(state, workdir, out.delegation_id).status == "running"
        r = client.delete(f"/api/sessions/{target_id}")
        assert r.status_code == 200, r.text
        rec = _rec(state, workdir, out.delegation_id)
        assert rec.status == "failed"
        assert "target session deleted" in rec.report.summary
        assert rec.report.status == "abandoned"
        # origin survives and is untouched
        assert client.get(f"/api/sessions/{origin_id}").status_code == 200


def test_delete_origin_session_archives_handoff_and_target_survives(monkeypatch, tmp_home):
    from sweave.projects import project_manager
    from sweave.web.server import app

    with TestClient(app) as client:
        state, workdir, origin_id, _turns = _boot(client, tmp_home)
        out = _create(state, origin_id, initiator="human")
        target_id = out.target_session_id
        r = client.delete(f"/api/sessions/{origin_id}")
        assert r.status_code == 200, r.text
        rec = _rec(state, workdir, out.delegation_id)
        assert rec.archived is True
        assert project_manager.get_session_meta(target_id) is not None
