"""Detach: cut a sub-session's link to its origin, quietly (session-tree spec §6).

HandoffService stays the sole writer of hand-off links; ``detached_at`` is the
one later write a link allows. Readers treat a detached link as absent.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from sweave.projects import SESSION_SCHEMA_VERSION, Session
from sweave.runtime.delegation_store import SCHEMA_VERSION, Delegation
from tests.test_handoff_service import REPORT, Env, _running


async def test_detach_running_handoff_marks_done_and_session(tmp_path):
    env = Env(tmp_path)
    _, out = await _running(env)
    res = await env.svc.detach(out.delegation_id)
    assert res.status == "detached"
    d = await env.record(out.delegation_id)
    assert d.detached_at is not None
    assert d.status == "done" and d.completed_at is not None
    t = env.pm.get_session_meta(out.target_session_id)
    assert t.handoff_detached_at is not None


async def test_detach_is_quiet(tmp_path):
    env = Env(tmp_path)
    origin, out = await _running(env)
    before = env.pm.get_session(origin.id).message_count
    env.events.clear()
    await env.svc.detach(out.delegation_id)
    assert env.pm.get_session(origin.id).message_count == before
    names = [e for e, _ in env.events]
    assert "handoff.reported" not in names
    assert names.count("session.detached") == 1
    payload = dict(env.events)["session.detached"]
    assert payload["id"] == out.target_session_id
    assert payload["origin_id"] == origin.id
    assert payload["project_name"] == "p"


async def test_detach_is_idempotent(tmp_path):
    env = Env(tmp_path)
    _, out = await _running(env)
    await env.svc.detach(out.delegation_id)
    first = (await env.record(out.delegation_id)).detached_at
    env.events.clear()
    again = await env.svc.detach(out.delegation_id)
    assert again.status == "detached"
    assert (await env.record(out.delegation_id)).detached_at == first
    assert env.events == []


async def test_detach_refuses_unlaunched_and_failed(tmp_path):
    env = Env(tmp_path)
    origin = env.origin(policy="confirm")
    queued = await env.svc.create(
        origin_session_id=origin.id, brief="x", title=None, mode=None,
        initiator="orchestrator",
    )
    res = await env.svc.detach(queued.delegation_id)
    assert (res.status, res.reason) == ("rejected", "rejected: not launched")
    assert (await env.record(queued.delegation_id)).detached_at is None

    _, out = await _running(env)
    await env.svc.abandon(out.delegation_id, "cancelled by user")
    res = await env.svc.detach(out.delegation_id)
    assert (res.status, res.reason) == ("rejected", "rejected: already closed")
    assert (await env.record(out.delegation_id)).detached_at is None
    assert (await env.svc.detach("nope")).reason == "rejected: unknown handoff"


async def test_detach_after_report_keeps_review_status(tmp_path):
    env = Env(tmp_path)
    _, out = await _running(env)
    await env.svc.report(delegation_id=out.delegation_id, fields=REPORT, reported_by="human")
    res = await env.svc.detach(out.delegation_id)
    assert res.status == "detached"
    d = await env.record(out.delegation_id)
    assert d.status == "review" and d.report is not None and d.detached_at is not None


async def test_report_back_refused_after_detach(tmp_path):
    env = Env(tmp_path)
    _, out = await _running(env)
    await env.svc.detach(out.delegation_id)
    res = await env.svc.report(
        delegation_id=out.delegation_id, fields=REPORT, reported_by="orchestrator"
    )
    assert res.status == "rejected"
    assert res.reason == "rejected: this session was detached"


async def test_owed_report_origin_none_after_detach(tmp_path):
    env = Env(tmp_path)
    _, out = await _running(env)
    assert await env.svc.owed_report_origin(out.target_session_id) is not None
    await env.svc.detach(out.delegation_id)
    assert await env.svc.owed_report_origin(out.target_session_id) is None


async def test_session_view_outgoing_excludes_detached(tmp_path):
    env = Env(tmp_path)
    origin, out = await _running(env)
    await env.svc.detach(out.delegation_id)
    assert (await env.svc.session_view(origin.id))["outgoing"] == []
    incoming = (await env.svc.session_view(out.target_session_id))["incoming"]
    assert incoming["detached_at"] is not None


def test_records_round_trip_new_fields():
    assert SCHEMA_VERSION >= 15  # detached_at landed in v15
    assert SESSION_SCHEMA_VERSION == 5
    old = Delegation.from_dict(
        {"delegation_id": "d", "agent": "a", "schema_version": 14,
         "created_at": "2026-11-01T10:00:00", "updated_at": "2026-11-01T10:00:00"}
    )
    assert old.detached_at is None
    s = Session.from_dict(
        {"id": "s", "project_name": "p", "name": "n", "schema_version": 3,
         "created_at": "2026-11-01T10:00:00", "updated_at": "2026-11-01T10:00:00"}
    )
    assert s.handoff_detached_at is None
    d = Delegation(agent="a")
    from datetime import datetime

    d.detached_at = datetime(2026, 11, 22, 9, 0)
    assert Delegation.from_dict(d.to_dict()).detached_at == d.detached_at
    s.handoff_detached_at = datetime(2026, 11, 22, 9, 0)
    assert Session.from_dict(s.to_dict()).handoff_detached_at == s.handoff_detached_at


def test_detach_route_409_on_refusal(tmp_home):
    from sweave.web.server import app
    from tests.test_handoff_api import _boot, _drain, _human_handoff

    with TestClient(app) as client:
        state, _, origin_id, _ = _boot(client, tmp_home)
        body = _human_handoff(client, origin_id)
        _drain(state)
        r = client.post(f"/api/handoffs/{body['delegation_id']}/detach")
        assert r.status_code == 200, r.text
        assert r.json()["outcome"] == "detached"
        assert r.json()["target_session_id"] == body["target_session_id"]
        r = client.post("/api/handoffs/nope/detach")
        assert r.status_code == 409
        assert "unknown handoff" in r.json()["detail"]
