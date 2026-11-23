"""``GET /api/stats/watch`` (HARNESS_HARDENING_PLAN Step W).

Real app, real delegation store, a trace file in the app's traces dir:
a running child shows live steps before any ``tokens_used`` exists.
"""

from __future__ import annotations

import asyncio
import json

from fastapi.testclient import TestClient


def _setup(client, tmp_home):
    from sweave.runtime.delegation_store import Delegation
    from sweave.web.server import app

    state = app.state.app_state
    workdir = tmp_home / "work"
    workdir.mkdir()
    assert client.post("/api/projects", json={"name": "W", "path": str(workdir)}).status_code == 200
    r = client.post("/api/sessions", json={"name": "s", "project_name": "W"})
    sid = r.json()["session"]["id"]
    chat = Delegation(agent="orchestrator", kind="chat", status="running", task="t",
                      parent_session_id=sid, project_name="W")
    child = Delegation(agent="eng", kind="task", status="running", task="t",
                       parent_task_id=chat.delegation_id, project_name="W")

    async def go():
        store = await state.delegation_stores.for_project(workdir)
        await store.add(chat)
        await store.add(child)

    asyncio.run(go())
    traces = state.traces_dir
    traces.mkdir(parents=True, exist_ok=True)
    rows = [
        {"ts": "2026-11-23T04:00:00", "event": "status_changed", "status": "running"},
        {"ts": "2026-11-23T04:00:01", "event": "step.boundary", "reason": "tool",
         "tokens": {"input": 100, "output": 1, "cache": {"read": 80, "write": 0}}},
    ]
    (traces / f"{child.delegation_id}.jsonl").write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8"
    )
    return sid, chat, child


def test_session_watch_shows_a_running_child_live(tmp_home):
    from sweave.web.server import app

    with TestClient(app) as client:
        sid, chat, child = _setup(client, tmp_home)
        r = client.get("/api/stats/watch", params={"session_id": sid})
        assert r.status_code == 200, r.text
        rows = {d["delegation_id"]: d for d in r.json()["delegations"]}
        assert set(rows) == {chat.delegation_id, child.delegation_id}
        assert rows[child.delegation_id]["steps"] == 1
        assert rows[child.delegation_id]["cache_share"] == 0.8

        one = client.get("/api/stats/watch", params={"delegation_id": child.delegation_id})
        assert one.status_code == 200
        assert [d["delegation_id"] for d in one.json()["delegations"]] == [child.delegation_id]


def test_watch_refuses_bad_input(tmp_home):
    from sweave.web.server import app

    with TestClient(app) as client:
        assert client.get("/api/stats/watch").status_code == 400
        assert client.get("/api/stats/watch", params={"session_id": "nope"}).status_code == 404
        bad = client.get("/api/stats/watch", params={"delegation_id": "../x"})
        assert bad.status_code == 400
