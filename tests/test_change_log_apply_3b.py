"""Change-log Step 3b.3: undo/redo applied over the log (SESSION_CHANGE_LOG_PLAN.md).

The transaction suites run over both backends (``tests/undo_backends.py``);
this file pins what is specific to the log's write path, which Step 0 never
measured:

* a restore is BYTE-exact under ``core.autocrlf=true``, mixed line endings
  included (ruling 7 -- the case the plan's risk list named);
* after a restore the worktree reads as AT the target, so a resume after a
  crash between the restore and the cursor write is recognised by
  ``_settled`` instead of restoring twice;
* staged-vs-unstaged survives an undo, on both backends (ruling 6);
* drift is refused, never repaired.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from sweave.chat.loop import ChatLoop
from sweave.projects import ProjectManager
from sweave.runtime.delegation_store import PerProjectDelegationStores
from sweave.runtime.specialist_store import Specialist
from sweave.workspace.changes import ChangeLog, ChangeLogBackend, state_id_for
from sweave.workspace.transaction import UndoConflict
from tests.undo_backends import BACKENDS, forbid_copy_store, select_backend

FILES = {
    "crlf.txt": b"one\r\ntwo\r\n",
    "lf.txt": b"one\ntwo\n",
    "mixed.txt": b"one\r\ntwo\nthree\r\n",
    "bin.dat": b"\x00\r\n\x01\n\xff",
    "nested/deep.txt": b"deep\r\n",
}


def _git(path: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=path, check=True, capture_output=True, text=True,
    ).stdout


def _repo(root: Path) -> tuple[Path, Path]:
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "apply@example.invalid")
    _git(repo, "config", "user.name", "Apply Probe")
    _git(repo, "config", "core.autocrlf", "true")
    (repo / "seed.txt").write_bytes(b"seed\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    wt = root / "wt"
    _git(repo, "worktree", "add", "-q", "-b", "task", str(wt), "HEAD")
    return repo, wt


def _backend(repo: Path, root: Path) -> tuple[ChangeLog, ChangeLogBackend]:
    log = ChangeLog("proj", repo, metadata_dir=root / "meta" / "changes")
    return log, ChangeLogBackend(log)


@pytest.mark.asyncio
async def test_restore_is_byte_exact_under_autocrlf_with_mixed_endings(tmp_path):
    repo, wt = _repo(tmp_path)
    for rel, data in FILES.items():
        (wt / rel).parent.mkdir(parents=True, exist_ok=True)
        (wt / rel).write_bytes(data)
    log, backend = _backend(repo, tmp_path)
    before = log.capture(session_id="s1", turn_id="t1", worktree_path=wt,
                         phase="before")

    # The turn rewrites, deletes and adds -- and commits, so the branch moves.
    (wt / "mixed.txt").write_bytes(b"rewritten\n")
    (wt / "lf.txt").unlink()
    (wt / "nested" / "deep.txt").unlink()
    (wt / "added.txt").write_bytes(b"new\r\n")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", "turn")
    after = log.capture(session_id="s1", turn_id="t1", worktree_path=wt,
                        phase="after")

    await backend.restore(state_id_for(before),
                          expected_state_id=state_id_for(after))

    for rel, data in FILES.items():
        assert (wt / rel).read_bytes() == data, rel
    assert not (wt / "added.txt").exists()
    assert _git(wt, "rev-parse", "HEAD").strip() == before.base_commit
    assert _git(wt, "symbolic-ref", "--short", "HEAD").strip() == "task"
    # Settled: what _settled asks after a crash between restore and cursor.
    assert backend.matches(state_id_for(before))
    assert backend.at_target(state_id_for(before))


@pytest.mark.asyncio
async def test_drift_is_refused_and_the_edit_survives(tmp_path):
    repo, wt = _repo(tmp_path)
    log, backend = _backend(repo, tmp_path)
    before = log.capture(session_id="s1", turn_id="t1", worktree_path=wt,
                         phase="before")
    (wt / "turn.txt").write_bytes(b"turn\n")
    after = log.capture(session_id="s1", turn_id="t1", worktree_path=wt,
                        phase="after")
    (wt / "human.txt").write_bytes(b"mine\n")
    with pytest.raises(UndoConflict, match="changed"):
        await backend.restore(state_id_for(before),
                              expected_state_id=state_id_for(after))
    assert (wt / "human.txt").read_bytes() == b"mine\n"
    assert (wt / "turn.txt").exists()


@pytest.mark.asyncio
async def test_a_created_worktree_is_removed_and_its_branch_rewound(tmp_path):
    repo, wt = _repo(tmp_path)
    log, backend = _backend(repo, tmp_path)
    base = _git(repo, "rev-parse", "HEAD").strip()
    before = log.capture(session_id="s1", turn_id="t1", worktree_path=wt,
                         phase="before", created=True)
    (wt / "work.txt").write_bytes(b"work\n")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", "work")
    after = log.capture(session_id="s1", turn_id="t1", worktree_path=wt,
                        phase="after")

    await backend.remove(state_id_for(before),
                         expected_state_id=state_id_for(after))
    assert not wt.exists()
    assert _git(repo, "rev-parse", "refs/heads/task").strip() == base
    assert backend.at_target(state_id_for(before), removed=True)
    # Redo recreates it at the turn's result.
    await backend.restore(state_id_for(after), expected_state_id=None)
    assert (wt / "work.txt").read_bytes() == b"work\n"


def test_the_main_checkout_is_refused_by_the_backend_too(tmp_path):
    """Defence in depth: the transaction owns this check (3b.2)."""
    repo, _wt = _repo(tmp_path)
    log, backend = _backend(repo, tmp_path)
    row = log.capture(session_id="s1", turn_id="t1", worktree_path=repo,
                      phase="before")
    with pytest.raises(UndoConflict, match="protected"):
        backend._restore_sync(state_id_for(row), state_id_for(row), False)


# -- ruling 6 over both backends ---------------------------------------------


class _Runtime:
    async def run(self, **kwargs: Any) -> str:
        Path(kwargs["worktree_path"], "turn.txt").write_text("turn\n", encoding="utf-8")
        return "ok"

    async def rewrite_history_before(self, **kwargs: Any) -> str:
        return "reverted"


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", BACKENDS)
async def test_staged_then_edited_comes_back_staged_and_modified(
    tmp_path, backend, monkeypatch
):
    project = tmp_path / "project"
    project.mkdir()
    _git(project, "init", "-q", "-b", "main")
    _git(project, "config", "user.email", "idx@example.invalid")
    _git(project, "config", "user.name", "Index Probe")
    (project / ".gitignore").write_text(".sweave/\n", encoding="utf-8")
    (project / "state.txt").write_text("base\n", encoding="utf-8")
    _git(project, "add", ".")
    _git(project, "commit", "-q", "-m", "base")
    direct = tmp_path / "direct"
    _git(project, "worktree", "add", "-q", "-b", "sweave/direct/s", str(direct))
    (direct / "state.txt").write_text("staged\n", encoding="utf-8")
    _git(direct, "add", "state.txt")
    (direct / "state.txt").write_text("staged then edited\n", encoding="utf-8")
    assert _git(direct, "status", "--porcelain", "state.txt").startswith("MM")

    pm = ProjectManager(base_path=tmp_path / "state")
    pm.create_project("demo", path=project)
    select_backend(backend, pm, "demo")
    if backend == "log":
        forbid_copy_store(monkeypatch)
    session = pm.create_session("demo", session_name="s1")
    session.direct_worktree_path = str(direct)
    session.direct_branch = "sweave/direct/s"
    pm.save_session(session)
    chat = ChatLoop(
        project_manager=pm,
        specialist_runtime=_Runtime(),
        specialist_factory=lambda name, project_name=None: Specialist(
            name="orchestrator", scope="project", is_orchestrator=True,
            system_prompt="seed",
        ),
        project_dir_resolver=lambda name: project,
        delegation_stores=PerProjectDelegationStores(),
        turn_timeout=5,
    )
    await chat.run_turn(session_id=session.id, user_content="go", mode="direct",
                        operation_id="send-1", expected_revision=0)
    assert (direct / "turn.txt").exists()

    await chat.undo_turn(
        session_id=session.id,
        message_id=pm.get_session(session.id).messages[0].id,
        operation_id="undo-1",
        expected_revision=pm.get_session(session.id).revision,
    )
    assert not (direct / "turn.txt").exists()
    assert _git(direct, "status", "--porcelain", "state.txt").startswith("MM")
    assert _git(direct, "show", ":state.txt").replace("\r\n", "\n") == "staged\n"
    assert (direct / "state.txt").read_text(encoding="utf-8") == "staged then edited\n"
