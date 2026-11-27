"""The delegation detail payload carries tool-output previews (2026-11-27).

A long run's detail was 4-7 MB: every tool output rode once per
lifecycle state, again as the latest output, and again in the
transcript. The route now sends previews; the rest of one output is
``GET /api/delegations/{id}/tools/{call_id}``. The transcript is
narrowed to the turns this delegation's trace names.
"""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from sweave.web.detail_view import (
    TOOL_OUTPUT_PREVIEW_CHARS,
    find_tool_call,
    render_detail_view,
    slim_detail,
)
from tests.test_review_detail_fold import client  # noqa: F401 -- fixture

_SID = "eng_slim"
BIG = "x" * (TOOL_OUTPUT_PREVIEW_CHARS + 500)


def _tool_events(call_id: str, output: str) -> list[dict]:
    started = {"status": "running", "input": {"command": "ls"}}
    done = {"status": "completed", "input": {"command": "ls"}, "output": output}
    return [
        {"event": "tool.started", "callID": call_id, "tool": "bash", "state": started},
        {"event": "tool.updated", "callID": call_id, "tool": "bash", "state": done},
        {"event": "tool.completed", "callID": call_id, "tool": "bash", "state": done},
    ]


def _write_trace(trace_dir: Path, did: str, events: list[dict]) -> None:
    trace_dir.mkdir(parents=True, exist_ok=True)
    (trace_dir / f"{did}.jsonl").write_text(
        "".join(json.dumps(e) + "\n" for e in events), encoding="utf-8"
    )


def _journal(tmp_path: Path) -> Path:
    """Two turns of one engine session, each with one tool call."""
    def turn(n: int) -> list[dict]:
        return [
            {"id": f"u{n}", "role": "user", "content": f"turn {n}"},
            {
                "id": f"a{n}", "role": "assistant", "content": f"reply {n}",
                "toolCalls": [{"id": f"j{n}", "name": "bash", "args": {"command": "ls"}}],
            },
            {"id": f"t{n}", "role": "tool", "toolCallId": f"j{n}", "name": "bash", "content": BIG},
        ]

    path = tmp_path / "sessions.json"
    path.write_text(json.dumps({_SID: {"id": _SID, "messages": turn(1) + turn(2)}}), "utf-8")
    return path


def test_slim_detail_drops_states_and_clips_outputs(tmp_path: Path):
    _write_trace(tmp_path, "d1", _tool_events("c1", BIG) + _tool_events("c2", "short"))
    detail = slim_detail(render_detail_view("d1", trace_dir=tmp_path))
    rows = {r["callID"]: r for r in detail["tool_timeline"]}
    assert "states" not in rows["c1"]
    assert len(rows["c1"]["output"]) == TOOL_OUTPUT_PREVIEW_CHARS
    assert rows["c1"]["output_truncated"] is True
    assert rows["c1"]["output_chars"] == len(BIG)
    assert rows["c2"]["output"] == "short"
    assert "output_truncated" not in rows["c2"]
    assert rows["c2"]["output_chars"] == 5


def test_transcript_drops_calls_the_timeline_already_lists(tmp_path: Path):
    events = _tool_events("c1", "x") + [{"event": "engine_user_message", "id": "u1"}]
    _write_trace(tmp_path, "d1", events)
    detail = slim_detail(
        render_detail_view(
            "d1", trace_dir=tmp_path, engine_session_id=_SID, journal_path=_journal(tmp_path)
        )
    )
    block = detail["transcript"][0]
    assert block["tools"] == [] and block["tool_count"] == 1
    assert detail["tool_timeline"][0]["callID"] == "c1"


def test_bash_excerpt_is_left_for_the_opened_row(tmp_path: Path):
    _write_trace(tmp_path, "d1", _tool_events("c1", "short"))
    full = render_detail_view("d1", trace_dir=tmp_path)
    assert "output_excerpt" in full["tool_timeline"][0]["detail"]
    row = slim_detail(full)["tool_timeline"][0]
    assert "output_excerpt" not in row["detail"]
    assert row["detail"]["command"] == "ls"
    assert "output_truncated" not in row  # the excerpt repeated a short output


def test_transcript_rows_are_clipped_and_not_doubled(tmp_path: Path):
    """No timeline (opencode-less engine path): the transcript's calls stay, clipped."""
    events = [{"event": "engine_user_message", "id": "u1"}]
    _write_trace(tmp_path, "d1", events)
    detail = slim_detail(
        render_detail_view(
            "d1", trace_dir=tmp_path, engine_session_id=_SID, journal_path=_journal(tmp_path)
        )
    )
    tool = detail["transcript"][0]["tools"][0]
    assert tool["output_truncated"] is True
    assert len(tool["output"]) == TOOL_OUTPUT_PREVIEW_CHARS
    assert "result" not in tool and "args" not in tool
    assert tool["input"] == {"command": "ls"}


def test_transcript_is_scoped_to_the_turns_the_trace_names(tmp_path: Path):
    _write_trace(tmp_path, "d2", [{"event": "engine_user_message", "id": "u2"}])
    detail = render_detail_view(
        "d2", trace_dir=tmp_path, engine_session_id=_SID, journal_path=_journal(tmp_path)
    )
    assert [b["user_message_id"] for b in detail["transcript"]] == ["u2"]
    assert detail["transcript_scoped"] is True


def test_transcript_unscoped_when_the_trace_names_no_known_turn(tmp_path: Path):
    """A turn that failed before the engine answered names no turn: the
    whole session is shown and the payload says it is unscoped."""
    _write_trace(tmp_path, "d3", [])
    detail = render_detail_view(
        "d3", trace_dir=tmp_path, engine_session_id=_SID, journal_path=_journal(tmp_path)
    )
    assert len(detail["transcript"]) == 2
    assert detail["transcript_scoped"] is False


def test_find_tool_call_returns_the_whole_output(tmp_path: Path):
    _write_trace(tmp_path, "d1", _tool_events("c1", BIG) + [{"event": "engine_user_message", "id": "u1"}])
    full = render_detail_view(
        "d1", trace_dir=tmp_path, engine_session_id=_SID, journal_path=_journal(tmp_path)
    )
    timeline = find_tool_call(full, "c1")
    assert timeline is not None and timeline["output"] == BIG and "states" not in timeline
    journal = find_tool_call(full, "j1")  # only in the transcript
    assert journal is not None and journal["output"] == BIG and "result" not in journal
    assert find_tool_call(full, "nope") is None


def _traces_dir(client: TestClient) -> Path:  # noqa: F811
    return Path(client.app.state.app_state.traces_dir)


def test_routes_send_the_preview_and_the_rest_on_request(client: TestClient):  # noqa: F811
    _write_trace(_traces_dir(client), "slim-d1", _tool_events("c1", BIG))
    detail = client.get("/api/delegations/slim-d1/detail")
    assert detail.status_code == 200
    row = detail.json()["tool_timeline"][0]
    assert row["output_truncated"] is True and "states" not in row

    one = client.get("/api/delegations/slim-d1/tools/c1")
    assert one.status_code == 200
    assert one.json()["output"] == BIG

    assert client.get("/api/delegations/slim-d1/tools/missing").status_code == 404
    assert client.get("/api/delegations/slim-d1/tools/..%5Cetc").status_code in (400, 404)


def test_list_rows_carry_their_question_summary(client: TestClient, monkeypatch):  # noqa: F811
    """The list says which rows have a question, so the Children page
    needs no per-row escalation request (it made four per row)."""
    from tests.jobs import park_background_jobs

    park_background_jobs(monkeypatch)
    asked = client.post("/api/v2/tasks", json={"task": "a", "agent": "backend"}).json()
    quiet = client.post("/api/v2/tasks", json={"task": "b", "agent": "backend"}).json()
    store = client.app.state.app_state.escalation_store
    long_q = "Which database? " + "y" * 400

    async def ask():
        await store.create(
            delegation_id=asked["delegation_id"], question=long_q, kind="question"
        )

    client.portal.call(ask)
    rows = {r["delegation_id"]: r for r in client.get("/api/delegations").json()["delegations"]}
    esc = rows[asked["delegation_id"]]["escalation"]
    assert esc["status"] == "pending" and esc["kind"] == "question"
    assert esc["question"].startswith("Which database?")
    assert len(esc["question"]) <= 300
    assert rows[quiet["delegation_id"]]["escalation"] is None
    one = client.get(f"/api/delegations/{asked['delegation_id']}").json()
    assert one["escalation"] == esc  # the single read carries the same summary
