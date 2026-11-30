"""Session handoff v1 records: Delegation v14, HandoffReport, Session v3."""

from __future__ import annotations

from datetime import datetime

from sweave.projects import SESSION_SCHEMA_VERSION, Session
from sweave.runtime.delegation_store import (
    SCHEMA_VERSION,
    Delegation,
    DelegationStore,
)
from sweave.runtime.handoff_types import (
    DEFAULT_HANDOFF_POLICY,
    HANDOFF_DEPTH_CAP,
    HANDOFF_KIND,
    HANDOFF_POLICIES,
    SUMMARY_MAX_CHARS,
    HandoffArtifact,
    HandoffReport,
)
from sweave.timestamps import stamp


def test_constants():
    assert HANDOFF_KIND == "handoff"
    assert SUMMARY_MAX_CHARS == 2000
    assert HANDOFF_POLICIES == ("auto", "confirm", "disabled")
    assert DEFAULT_HANDOFF_POLICY == "confirm"
    assert HANDOFF_DEPTH_CAP == 2


def test_v13_record_loads_as_v14_with_null_handoff_fields():
    d = Delegation.from_dict(
        {
            "schema_version": 13,
            "delegation_id": "abc",
            "agent": "a",
            "task": "t",
            "created_at": "2026-11-01T10:00:00",
            "updated_at": "2026-11-01T10:00:00",
        }
    )
    assert SCHEMA_VERSION >= 14  # handoff fields landed in v14
    assert d.schema_version == SCHEMA_VERSION
    assert d.target_session_id is None
    assert d.report is None
    assert d.report_seen_at is None


def _report() -> HandoffReport:
    return HandoffReport(
        status="partial",
        summary="did most of it",
        outcomes=["a", "b"],
        artifacts=[HandoffArtifact(kind="branch", ref="feat/x")],
        open_questions=["why?"],
        cost={"tokens": 12},
        reported_by="human",
        reported_at=datetime(2026, 11, 4, 12, 0, 0),
    )


def test_handoff_record_round_trips_report():
    d = Delegation(
        agent="orchestrator",
        task="hand off",
        kind="handoff",
        target_session_id="s2",
        report=_report(),
        report_seen_at=datetime(2026, 11, 4, 13, 0, 0),
    )
    data = d.to_dict()
    assert data["report"]["artifacts"] == [{"kind": "branch", "ref": "feat/x"}]
    assert data["report"]["reported_at"] == stamp(datetime(2026, 11, 4, 12, 0, 0))
    assert data["report_seen_at"] == stamp(datetime(2026, 11, 4, 13, 0, 0))
    back = Delegation.from_dict(data)
    assert back.report == d.report
    assert back.report_seen_at == d.report_seen_at
    assert back.target_session_id == "s2"
    assert back.kind == "handoff"


def test_report_validate_accepts_valid_fields():
    assert (
        HandoffReport.validate(
            {
                "status": "completed",
                "summary": "x" * 2000,
                "outcomes": ["o"],
                "artifacts": [{"kind": "pr", "ref": "https://x/pr/1"}],
                "open_questions": [],
            }
        )
        is None
    )


def test_report_validate_rejects_long_summary():
    assert "2000" in HandoffReport.validate({"status": "completed", "summary": "x" * 2001})


def test_report_validate_rejects_unknown_status_and_artifact_kind():
    msg = HandoffReport.validate({"status": "done", "summary": "s"})
    assert msg and "done" in msg
    msg = HandoffReport.validate(
        {"status": "completed", "summary": "s", "artifacts": [{"kind": "gist", "ref": "r"}]}
    )
    assert msg and "gist" in msg


def test_report_validate_rejects_missing_summary_and_empty_ref():
    assert HandoffReport.validate({"status": "completed", "summary": "  "})
    assert HandoffReport.validate(
        {"status": "completed", "summary": "s", "artifacts": [{"kind": "file", "ref": ""}]}
    )


def _session_dict(**extra) -> dict:
    return {
        "id": "s1",
        "project_name": "p",
        "name": "n",
        "created_at": "2026-11-01T10:00:00",
        "updated_at": "2026-11-01T10:00:00",
        **extra,
    }


def test_v2_session_loads_with_handoff_of_none():
    s = Session.from_dict(_session_dict(schema_version=2))
    assert SESSION_SCHEMA_VERSION == 5
    assert s.handoff_of is None
    assert s.handoff_policy is None


def test_session_round_trips_handoff_of_and_policy():
    s = Session.from_dict(_session_dict(handoff_of="src", handoff_policy="auto"))
    for data in (s.to_dict(), s.meta_dict()):
        assert data["handoff_of"] == "src"
        assert data["handoff_policy"] == "auto"
    back = Session.from_dict(s.meta_dict())
    assert (back.handoff_of, back.handoff_policy) == ("src", "auto")


async def test_recover_interrupted_leaves_handoff_records_alone(tmp_path):
    store = DelegationStore(tmp_path)
    task = Delegation(agent="a", task="t", status="running")
    running_h = Delegation(agent="a", task="h1", kind="handoff", status="running")
    queued_h = Delegation(agent="a", task="h2", kind="handoff", status="queued")
    for d in (task, running_h, queued_h):
        await store.add(d)
    assert await store.recover_interrupted() == 1
    assert store.get(task.delegation_id).status == "failed"
    assert store.get(running_h.delegation_id).status == "running"
    assert store.get(queued_h.delegation_id).status == "queued"
