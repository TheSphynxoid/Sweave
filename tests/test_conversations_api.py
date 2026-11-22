"""Session conversation routes (session-tree spec §3.3, §4.1).

Real app, real delegation store; the engine journal is a temp file named by
``SWEAVE_ENGINE_DATA_DIR``.
"""

from __future__ import annotations

import asyncio
import json

from fastapi.testclient import TestClient


def _boot(client: TestClient, tmp_home):
    from sweave.web.server import app

    state = app.state.app_state
    workdir = tmp_home / "work"
    workdir.mkdir()
    r = client.post("/api/projects", json={"name": "CvP", "path": str(workdir)})
    assert r.status_code == 200, r.text
    ids = []
    for name in ("one", "two"):
        r = client.post("/api/sessions", json={"name": name, "project_name": "CvP"})
        assert r.status_code == 200, r.text
        ids.append(r.json()["session"]["id"])
    return state, workdir, ids[0], ids[1]


def _add_task(state, workdir, session_id, agent, engine_sid):
    from sweave.runtime.delegation_store import Delegation

    rec = Delegation(
        agent=agent, kind="task", status="done", task="Fix it\nbody",
        parent_session_id=session_id, project_name="CvP", engine_session_id=engine_sid,
    )

    async def go():
        store = await state.delegation_stores.for_project(workdir)
        await store.add(rec)

    asyncio.run(go())
    return rec.delegation_id


def test_list_conversations_returns_rows(tmp_home):
    from sweave.web.server import app

    with TestClient(app) as client:
        state, workdir, s1, _ = _boot(client, tmp_home)
        _add_task(state, workdir, s1, "backend", "eng_a")
        _add_task(state, workdir, s1, "reviewer", "eng_b")
        r = client.get(f"/api/sessions/{s1}/conversations")
        assert r.status_code == 200, r.text
        assert {row["conversation_id"] for row in r.json()} == {"eng_a", "eng_b"}


def test_get_conversation_returns_blocks_and_tasks(tmp_home, monkeypatch):
    from sweave.web.server import app

    journal = tmp_home / "journal.json"
    journal.write_text(
        json.dumps(
            {
                "eng_a": {
                    "id": "eng_a",
                    "messages": [
                        {"id": "m1", "role": "user", "content": "Fix it", "at": 1},
                        {"id": "a1", "role": "assistant", "content": "Fixed.", "at": 2},
                    ],
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("SWEAVE_ENGINE_DATA_DIR", str(journal))
    with TestClient(app) as client:
        state, workdir, s1, _ = _boot(client, tmp_home)
        did = _add_task(state, workdir, s1, "backend", "eng_a")
        r = client.get(f"/api/sessions/{s1}/conversations/eng_a")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["transcript_available"] is True
        assert len(body["blocks"]) == 1
        assert [t["delegation_id"] for t in body["tasks"]] == [did]


def test_foreign_conversation_id_is_404(tmp_home):
    from sweave.web.server import app

    with TestClient(app) as client:
        state, workdir, s1, s2 = _boot(client, tmp_home)
        _add_task(state, workdir, s2, "backend", "eng_theirs")
        r = client.get(f"/api/sessions/{s1}/conversations/eng_theirs")
        assert r.status_code == 404


def test_unknown_session_is_404(tmp_home):
    from sweave.web.server import app

    with TestClient(app) as client:
        _boot(client, tmp_home)
        assert client.get("/api/sessions/nope/conversations").status_code == 404
        assert client.get("/api/sessions/nope/conversations/eng_a").status_code == 404


def test_unsafe_conversation_id_is_400(tmp_home):
    from sweave.web.server import app

    with TestClient(app) as client:
        _, _, s1, _ = _boot(client, tmp_home)
        r = client.get(f"/api/sessions/{s1}/conversations/..%5Cx")
        assert r.status_code == 400
