from __future__ import annotations

from pathlib import Path

import pytest

from sweave.projects import ProjectManager, SessionRevisionConflict


def test_session_operations_are_idempotent_and_revisioned(tmp_path: Path):
    pm = ProjectManager(base_path=tmp_path / "projects")
    project_path = tmp_path / "project"
    project_path.mkdir()
    pm.create_project("demo", path=project_path)
    session = pm.create_session("demo", session_name="s1")

    first = pm.begin_session_operation(session.id, "op-1", expected_revision=0)
    assert first.revision == 1
    assert first.duplicate is False

    duplicate = pm.begin_session_operation(session.id, "op-1", expected_revision=0)
    assert duplicate.duplicate is True
    assert duplicate.revision == 1

    with pytest.raises(SessionRevisionConflict):
        pm.begin_session_operation(session.id, "op-2", expected_revision=0)

    pm.complete_session_operation(session.id, "op-1", result_id="a1")
    assert pm.get_session_meta(session.id).operation_receipts["op-1"]["status"] == (
        "completed"
    )

    pm._projects.clear()
    pm._sessions.clear()
    pm.load()
    loaded = pm.get_session_meta(session.id)
    assert loaded.revision == 1
    assert loaded.operation_receipts["op-1"]["result_id"] == "a1"
