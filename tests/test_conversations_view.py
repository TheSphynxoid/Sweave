"""Session conversations: list + render (session-tree spec §3-§4).

A conversation is one specialist's engine session inside one Sweave session,
keyed by its engine session id (never the specialist's name). The list comes
from delegation records; the content is the engine journal.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

from sweave.runtime.delegation_store import Delegation
from sweave.web.conversations import (
    harness_of,
    list_conversations,
    render_conversation,
)

_T0 = datetime(2026, 11, 22, 10, 0, 0)


def _task(
    did: str,
    agent: str,
    sid: str | None,
    *,
    session: str = "S1",
    minutes: int = 0,
    status: str = "done",
    kind: str = "task",
    task: str = "Do the thing\nmore detail",
) -> Delegation:
    return Delegation(
        delegation_id=did,
        agent=agent,
        task=task,
        status=status,
        kind=kind,
        parent_session_id=session,
        engine_session_id=sid,
        created_at=_T0 + timedelta(minutes=minutes),
        updated_at=_T0 + timedelta(minutes=minutes),
    )


def _journal(tmp_path: Path, sessions: dict) -> Path:
    path = tmp_path / "sessions.json"
    path.write_text(json.dumps(sessions), encoding="utf-8")
    return path


def _turns(sid: str, ids: list[str]) -> dict:
    messages = []
    for i, uid in enumerate(ids):
        messages.append({"id": uid, "role": "user", "content": f"task {i}", "at": 1 + i})
        messages.append(
            {"id": f"a{i}", "role": "assistant", "content": f"reply {i}", "at": 2 + i}
        )
    return {"id": sid, "messages": messages}


def _trace(trace_dir: Path, did: str, umid: str) -> None:
    trace_dir.mkdir(parents=True, exist_ok=True)
    (trace_dir / f"{did}.jsonl").write_text(
        json.dumps({"event": "engine_user_message", "id": umid}) + "\n",
        encoding="utf-8",
    )


def test_harness_of_reads_the_id_prefix():
    assert harness_of("eng_x") == "engine"
    assert harness_of("ses_x") == "opencode"
    assert harness_of("zzz") == "unknown"


def test_lists_one_row_per_engine_session():
    records = [
        _task("d1", "backend", "eng_a", minutes=1),
        _task("d2", "backend", "eng_a", minutes=2),
        _task("d3", "reviewer", "eng_b", minutes=3),
        _task("c1", "orchestrator", "eng_o", kind="chat"),
        _task("x1", "backend", "eng_q", session="OTHER"),
    ]
    rows = list_conversations(records, "S1")
    by_id = {r["conversation_id"]: r for r in rows}
    assert set(by_id) == {"eng_a", "eng_b"}
    assert by_id["eng_a"]["agent"] == "backend"
    assert by_id["eng_a"]["task_count"] == 2
    assert by_id["eng_a"]["harness"] == "engine"
    # newest activity first
    assert [r["conversation_id"] for r in rows] == ["eng_b", "eng_a"]


def test_rebind_gives_two_rows_older_marked_earlier():
    records = [
        _task("d1", "backend", "eng_a", minutes=1),
        _task("d2", "backend", "eng_c", minutes=5, status="running"),
    ]
    by_id = {r["conversation_id"]: r for r in list_conversations(records, "S1")}
    assert by_id["eng_a"]["earlier"] is True
    assert by_id["eng_c"]["earlier"] is False
    assert by_id["eng_c"]["latest_status"] == "running"


def test_records_without_engine_session_are_skipped():
    records = [_task("d1", "backend", None), _task("d2", "backend", "")]
    assert list_conversations(records, "S1") == []


def test_render_places_tasks_by_traced_user_message_id(tmp_path: Path):
    jp = _journal(tmp_path, {"eng_a": _turns("eng_a", ["m1", "m2"])})
    traces = tmp_path / "traces"
    _trace(traces, "d2", "m2")
    records = [
        _task("d1", "backend", "eng_a", minutes=1),
        _task("d2", "backend", "eng_a", minutes=2),
    ]
    view = render_conversation(records, "S1", "eng_a", trace_dir=traces, journal_path=jp)
    assert view is not None
    assert view["transcript_available"] is True
    assert len(view["blocks"]) == 2
    tasks = {t["delegation_id"]: t for t in view["tasks"]}
    assert tasks["d2"]["block_index"] == 1
    assert tasks["d2"]["placement"] == "exact"
    assert tasks["d1"]["block_index"] == 0
    assert tasks["d1"]["title"] == "Do the thing"


def test_render_places_untraced_tasks_by_order_as_approximate(tmp_path: Path):
    jp = _journal(tmp_path, {"eng_a": _turns("eng_a", ["m1", "m2"])})
    records = [
        _task("d1", "backend", "eng_a", minutes=1),
        _task("d2", "backend", "eng_a", minutes=2),
        _task("d3", "backend", "eng_a", minutes=3),
    ]
    view = render_conversation(
        records, "S1", "eng_a", trace_dir=tmp_path / "none", journal_path=jp
    )
    tasks = [(t["delegation_id"], t["block_index"], t["placement"]) for t in view["tasks"]]
    assert tasks == [
        ("d1", 0, "approximate"),
        ("d2", 1, "approximate"),
        ("d3", None, "unplaced"),
    ]


def test_render_returns_none_for_foreign_conversation(tmp_path: Path):
    records = [
        _task("d1", "backend", "eng_a"),
        _task("x1", "backend", "eng_other", session="OTHER"),
    ]
    assert render_conversation(records, "S1", "eng_other", trace_dir=tmp_path) is None
    assert render_conversation(records, "S1", "eng_nope", trace_dir=tmp_path) is None


def test_opencode_conversation_is_not_transcript_available(tmp_path: Path):
    records = [_task("d1", "backend", "ses_x")]
    view = render_conversation(
        records, "S1", "ses_x", trace_dir=tmp_path, journal_path=tmp_path / "missing.json"
    )
    assert view["harness"] == "opencode"
    assert view["transcript_available"] is False
    assert [t["delegation_id"] for t in view["tasks"]] == ["d1"]


def test_missing_journal_lists_tasks_and_flags_unavailable(tmp_path: Path):
    jp = _journal(tmp_path, {"eng_other": _turns("eng_other", ["m1"])})
    records = [_task("d1", "backend", "eng_z"), _task("d2", "backend", "eng_z", minutes=1)]
    view = render_conversation(records, "S1", "eng_z", trace_dir=tmp_path, journal_path=jp)
    assert view["blocks"] == []
    assert view["transcript_available"] is False
    assert [t["delegation_id"] for t in view["tasks"]] == ["d1", "d2"]
    assert all(t["placement"] == "unplaced" for t in view["tasks"])
