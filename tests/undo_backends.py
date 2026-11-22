"""Run the undo transaction suites over BOTH worktree backends (change-log 3b.3).

The gate for ``ChangeLogBackend`` is the existing apply-cursor and session-undo
tests passing on the log exactly as they pass on the copy store. Two seams
make one test body serve both:

* :class:`DualCapture` -- a test that records a worktree boundary by hand
  writes it to BOTH stores, the way a delegation does during the overlap
  (``JobRunner._capture_task_snapshot`` writes both since 3b.1). Each
  backend then reads only its own store, so neither can pass on the other's
  data.
* :func:`select_backend` -- the project's phase switch decides which store
  answers (``ChatLoop._worktree_backend_for``). ``"log"`` sets the switch
  directly, the pinned-log arrangement §Authority handoff describes, rather
  than going through the readiness gate a production flip needs.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

BACKENDS = ("snapshot", "log")


class DualCapture:
    """``WorktreeSnapshotStore.capture`` that also writes the change log."""

    def __init__(self, project: Path, pm: Any, project_name: str) -> None:
        from sweave.workspace.changes import ChangeLog
        from sweave.workspace.snapshots import WorktreeSnapshotStore

        self.store = WorktreeSnapshotStore(project)
        self.log = ChangeLog(
            project_name, project, metadata_dir=pm.change_log_dir(project_name)
        )

    def capture(self, **kwargs: Any) -> dict[str, Any]:
        self.log.capture(
            session_id=kwargs["session_id"],
            turn_id=kwargs["turn_id"],
            worktree_path=kwargs["worktree_path"],
            phase=kwargs["phase"],
            branch=kwargs.get("branch"),
            created=bool(kwargs.get("created", False)),
        )
        return self.store.capture(**kwargs)


def forbid_copy_store(monkeypatch: Any) -> None:
    """Under ``"log"`` the copy store must never be SELECTED.

    Without this a log-variant test passes on the copy store: DualCapture
    filled both, so a dispatch that ignored the phase switch would still go
    green. Capturing into the copy store stays allowed (a delegation writes
    both during the overlap); answering from it does not.
    """
    from sweave.workspace.transaction import SnapshotStoreBackend

    def refuse(project_dir: Path) -> Any:
        raise AssertionError(
            f"copy store selected for {project_dir} under Phase B"
        )

    monkeypatch.setattr(SnapshotStoreBackend, "for_project", staticmethod(refuse))


def select_backend(kind: str, pm: Any, project_name: str) -> None:
    """Point a project at one backend through its phase switch."""
    if kind == "snapshot":
        return
    changes = pm.change_log_dir(project_name)
    changes.mkdir(parents=True, exist_ok=True)
    (changes / "phase.json").write_text(
        json.dumps({"phase": "B", "project": project_name, "note": "test"}),
        encoding="utf-8",
    )
