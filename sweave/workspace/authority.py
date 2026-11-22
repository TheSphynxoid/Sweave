"""Which store answers for a project: the operator side of the phase switch.

Change-log Step 4.2 (``docs/SESSION_CHANGE_LOG_PLAN.md``). Named "authority"
and not "handoff" on purpose: "handoff" already means the session handoff in
``sweave/runtime/handoff.py`` (AGENTS.md A2).

Owners, unchanged by this module:

* the switch and its gate -- ``ChangeLog.set_phase`` / ``readiness`` (the one
  writer of ``phase.json``);
* which sessions can still be undone to -- ``retention._sessions_with_bodies``
  (raises rather than return a partial set);
* which boundaries the copy store knows -- the copy store's manifests.

This module is the ONE enumerator of the gate's inputs, and it refuses rather
than enumerate less: a gate fed a partial list is a gate that passes.

Policy defaults (AGENTS.md B2, plan "ruling 5 as evidenced defaults"): an
operator flips, never something automatic; a flip backfills history; a
flip-back that would lose undo points needs ``accept_loss``. Invariants: a
clean readiness, no project sharing the directory, no undo in flight.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sweave.workspace.changes import (
    PHASE_A,
    PHASE_B,
    SOURCE_COPY_STORE,
    ChangeLog,
    ChangeLogError,
    Readiness,
    _path_key,
)
from sweave.workspace.retention import _sessions_with_bodies


class FlipRefused(ChangeLogError):
    """The phase cannot change; the message says why and what would fix it."""


@dataclass
class FlipPlan:
    project: str
    phase: str
    live_sessions: int
    # Copy-store boundaries of live sessions, and how they stand in the log.
    known_boundaries: int
    to_import: list[dict[str, Any]] = field(default_factory=list)
    # Snapshots that would import incomplete (byte caps): each blocks.
    unimportable: list[str] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)
    # Readiness as --flip would find it AFTER the backfill (Step 4.4 finding:
    # a dry run that skipped it hid every chat-only session's block).
    ready: bool = False
    readiness: str = ""

    def summary(self) -> str:
        lines = [
            f"{self.project}: phase {self.phase}; {self.live_sessions} live "
            f"session(s), {self.known_boundaries} copy-store boundary(ies); "
            f"{len(self.to_import)} to backfill",
            f"  after backfill: {self.readiness}",
        ]
        lines += [f"  blocked: {b}" for b in self.blockers]
        return "\n".join(lines)


def _project(project_manager: Any, project_name: str) -> Any:
    project = project_manager.get_project(project_name)
    if project is None or not getattr(project, "path", None):
        raise FlipRefused(f"no project {project_name!r} with a path")
    return project


def _log(project_manager: Any, project_name: str) -> ChangeLog:
    project = _project(project_manager, project_name)
    return ChangeLog(
        project_name,
        Path(project.path),
        metadata_dir=project_manager.change_log_dir(project_name),
    )


def _manifests(project_dir: Path) -> list[tuple[dict[str, Any], Path]]:
    """Every copy-store manifest, strictly.

    ``WorktreeSnapshotStore.inventory`` skips a malformed manifest, which is
    right for GC (it only ever keeps more) and wrong here: a skipped manifest
    is a boundary the gate never hears about.
    """
    root = Path(project_dir) / ".sweave" / "snapshots"
    found: list[tuple[dict[str, Any], Path]] = []
    if not root.is_dir():
        return found
    for path in sorted(root.glob("*/manifest.json")):
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise FlipRefused(
                f"unreadable copy-store manifest {path}: {exc}; the flip "
                "refuses to enumerate fewer boundaries than exist"
            ) from exc
        if not isinstance(manifest, dict) or not manifest.get("snapshot_id"):
            raise FlipRefused(f"malformed copy-store manifest {path}")
        found.append((manifest, path.parent))
    return found


def _live_sessions(project_manager: Any, project_name: str) -> list[Any]:
    # Undo may target any user message, so every session with messages is
    # live. _sessions_with_bodies raises on an unloaded manager or an
    # unreadable transcript -- never "nothing to protect".
    return [
        s for s in _sessions_with_bodies(project_manager, project_name)
        if getattr(s, "messages", None)
    ]


def readiness_inputs(
    project_manager: Any, project_name: str
) -> tuple[list[str], dict[str, set[tuple[str, str, str]]]]:
    """The two enumerated inputs ``ChangeLog.readiness`` requires."""
    project = _project(project_manager, project_name)
    live = sorted(s.id for s in _live_sessions(project_manager, project_name))
    wanted = set(live)
    known: dict[str, set[tuple[str, str, str]]] = {sid: set() for sid in live}
    for manifest, _ in _manifests(Path(project.path)):
        sid = str(manifest.get("session_id") or "")
        if sid in wanted:
            known[sid].add((
                str(manifest["turn_id"]),
                str(manifest["phase"]),
                str(manifest["worktree_path"]),
            ))
    return live, known


def _blockers(project_manager: Any, project_name: str) -> list[str]:
    """The invariants a flip in either direction needs."""
    project = _project(project_manager, project_name)
    blockers: list[str] = []
    key = _path_key(project.path)
    twins = sorted(
        p.name for p in project_manager.list_projects()
        if p.name != project_name and getattr(p, "path", None)
        and _path_key(p.path) == key
    )
    if twins:
        blockers.append(
            f"directory shared with project(s) {', '.join(twins)}: the switch "
            "is found by directory, so it would be ambiguous"
        )
    for session in _sessions_with_bodies(project_manager, project_name):
        if getattr(session, "undo_state", None):
            blockers.append(
                f"session {session.id} has an undo in flight; its pinned "
                "states belong to the current store -- finish or cancel it first"
            )
    return blockers


def _imported_keys(log: ChangeLog, live: list[str]) -> set[tuple[str, str, str, str]]:
    return {
        (r.session_id, r.turn_id, r.phase, _path_key(r.worktree_path))
        for sid in live for r in log.changes(sid)
        if r.source == SOURCE_COPY_STORE
    }


def plan_flip(project_manager: Any, project_name: str) -> FlipPlan:
    """Dry run of :func:`flip`. Writes nothing."""
    project = _project(project_manager, project_name)
    log = _log(project_manager, project_name)
    live, known = readiness_inputs(project_manager, project_name)
    done = _imported_keys(log, live)
    plan = FlipPlan(
        project=project_name,
        phase=log.phase(),
        live_sessions=len(live),
        known_boundaries=sum(len(v) for v in known.values()),
        blockers=_blockers(project_manager, project_name),
    )
    wanted = set(live)
    for manifest, _ in _manifests(Path(project.path)):
        sid = str(manifest.get("session_id") or "")
        if sid not in wanted:
            continue
        key = (sid, str(manifest["turn_id"]), str(manifest["phase"]),
               _path_key(str(manifest["worktree_path"])))
        if manifest.get("excluded_files"):
            plan.unimportable.append(str(manifest["snapshot_id"]))
        elif key not in done:
            plan.to_import.append(manifest)
    if plan.unimportable:
        plan.blockers.append(
            f"{len(plan.unimportable)} snapshot(s) left files out over the byte "
            "caps and cannot be restored byte-exactly from the log: "
            + ", ".join(plan.unimportable)
        )
    # Preview: the boundaries this flip would import count as covered; every
    # other known boundary must already have a raw row. (An import that then
    # fails records an incomplete row, and set_phase refuses for real.)
    importing = {
        (str(m["session_id"]), str(m["turn_id"]), str(m["phase"]),
         _path_key(str(m["worktree_path"])))
        for m in plan.to_import
    }
    remaining = {
        sid: {b for b in bounds if (sid, b[0], b[1], _path_key(b[2])) not in importing}
        for sid, bounds in known.items()
    }
    report = log.readiness(live_session_ids=live, known_boundaries=remaining)
    plan.ready = report.ready
    plan.readiness = report.summary()
    if not report.ready and not plan.unimportable:
        plan.blockers.append(report.summary())
    return plan


def flip(project_manager: Any, project_name: str, *, note: str | None = None) -> Readiness:
    """Phase A -> B: backfill, then set the switch through its own gate."""
    plan = plan_flip(project_manager, project_name)
    if plan.blockers:
        raise FlipRefused("refusing Phase B: " + "; ".join(plan.blockers))
    project = _project(project_manager, project_name)
    log = _log(project_manager, project_name)
    by_id = {m["snapshot_id"]: d for m, d in _manifests(Path(project.path))}
    for manifest in plan.to_import:
        log.import_snapshot(manifest, by_id[manifest["snapshot_id"]])
    live, known = readiness_inputs(project_manager, project_name)
    try:
        return log.set_phase(PHASE_B, live_session_ids=live,
                             known_boundaries=known, note=note or "operator flip")
    except ChangeLogError as exc:
        raise FlipRefused(str(exc)) from exc


def _all_session_ids(project_manager: Any, project_name: str) -> list[str]:
    # Every session, with or without messages: a GC drops only what no longer
    # exists. _sessions_with_bodies raises on an unloaded manager, which
    # would otherwise read as "every session was deleted".
    return [s.id for s in _sessions_with_bodies(project_manager, project_name)]


def plan_log_gc(project_manager: Any, project_name: str) -> dict[str, Any]:
    """Dry run of :func:`run_log_gc`. Writes nothing."""
    log = _log(project_manager, project_name)
    return log.plan_gc(_all_session_ids(project_manager, project_name))


def run_log_gc(project_manager: Any, project_name: str, *,
               expire: str = ChangeLog.GC_GRACE) -> dict[str, Any]:
    """The log's retention (Step 4.3): drop deleted sessions, prune the rest."""
    log = _log(project_manager, project_name)
    return log.run_gc(_all_session_ids(project_manager, project_name),
                      expire=expire)


def flip_back_loss(project_manager: Any, project_name: str) -> list[str]:
    """``session:turn`` ids whose undo the copy store cannot answer.

    Every live boundary the log has and the copy store does not: a turn that
    ran in Phase B. Sorted, de-duplicated per turn.
    """
    project = _project(project_manager, project_name)
    log = _log(project_manager, project_name)
    live, _ = readiness_inputs(project_manager, project_name)
    have = {
        (str(m.get("session_id")), str(m["turn_id"]), str(m["phase"]),
         _path_key(str(m["worktree_path"])))
        for m, _ in _manifests(Path(project.path))
    }
    reachable: dict[str, set[str]] = {}
    for session in _live_sessions(project_manager, project_name):
        reachable[session.id] = {
            str((m.metadata or {}).get("turn_id"))
            for m in session.messages
            if m.role == "user" and (m.metadata or {}).get("turn_id")
        }
    lost: set[str] = set()
    for sid in live:
        for row in log.changes(sid):
            if row.phase == "undo_current":
                # A redo capture, not an undo point. Flip-back refuses while
                # an undo is in flight, so nothing can still need it (4.4
                # live finding: it was reported as a loss).
                continue
            base_turn = row.turn_id.split(":", 1)[0]
            if base_turn not in reachable.get(sid, set()):
                continue
            key = (row.session_id, row.turn_id, row.phase, _path_key(row.worktree_path))
            if row.is_restorable and key not in have:
                lost.add(f"{sid}:{base_turn}")
    return sorted(lost)


def unflip(project_manager: Any, project_name: str, *, accept_loss: bool) -> list[str]:
    """Phase B -> A. Returns the turns whose undo was given up.

    Allowed (an exit that exists is what makes the first flip safe to try),
    but a flip-back that would lose undo points must say so and be accepted.
    """
    blockers = _blockers(project_manager, project_name)
    if blockers:
        raise FlipRefused("refusing Phase A: " + "; ".join(blockers))
    lost = flip_back_loss(project_manager, project_name)
    if lost and not accept_loss:
        raise FlipRefused(
            "flipping back would make undo unavailable for "
            f"{len(lost)} turn(s) the copy store never saw: {', '.join(lost)}; "
            "pass accept_loss to proceed"
        )
    _log(project_manager, project_name).set_phase(
        PHASE_A, note="operator flip-back" + (" (accepted loss)" if lost else ""),
    )
    return lost
