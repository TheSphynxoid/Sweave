"""Per-session change log: one immutable git tree per turn boundary.

The substrate for ``docs/SESSION_CHANGE_LOG_PLAN.md``. Phase A (Step 1):
this module RECORDS and nothing reads it for a decision -- the copy store in
``sweave/workspace/snapshots.py`` still answers every undo. The per-project
phase switch in :meth:`ChangeLog.set_phase_b` is the seam that ends the
overlap, and it ships here (defaulting to Phase A) because a handoff whose
gate is a Step 4 surprise is a handoff with no gate.

What this buys, measured by ``scripts/probe_change_log_step0.py``: capturing an
unchanged, fully-committed worktree writes **0 bytes** into the sidecar,
because the sidecar's ``objects/info/alternates`` lets it read blobs the user's
repo already has. At 20,000 tracked files the copy store costs 175,306 ms and
3.63 MB where this costs 252 ms and 0 bytes.

Three things this module gets right that are easy to get wrong, each of which
cost a probe run (GOTCHAS, session-lifecycle group):

- **Paths come out of git as BYTES** and are decoded UTF-8, never
  locale-decoded text. This process prefers cp1252 while git emits UTF-8, so a
  text read makes ``src/ümläut-中文.txt`` compare unequal to itself and a
  correctly recorded file looks missing. Mirrors ``_git_files`` in
  ``snapshots.py``.
- **The shadow index is PERSISTED per worktree** (ruling 3a), because an
  index built with ``read-tree --empty`` carries no stat cache and re-hashes
  every in-scope file on every capture: 2,752 ms vs 252 ms at 20k files for an
  identical tree.
- **Every turn end writes a boundary, including an explicitly incomplete
  one.** A failed capture is a state the system can state
  (:meth:`ChangeLog.record_incomplete`) rather than a hole that surfaces later
  as a confusing conflict at undo time.

Declared limits (ruling 3d, both correct git behaviour, not defects): an
exec-bit change is invisible under ``core.fileMode=false``, so a
permission-only edit is not undoable through the log on Windows; and renaming
a file to a gitignored name leaves the ledger, so undo will not restore it.
The second is the same family as lifecycle ruling 18's accepted gap.

Rows are captured **raw** (ruling 7, 2026-11-22): line-ending conversion and
attribute filters are switched off, so the recorded blob is the worktree's
bytes. A normalized capture gives a CRLF file and an LF file with the same text
the same blob, and then no restore can put the right bytes back. A repo with a
``$GIT_COMMON_DIR/info/attributes`` file records an incomplete boundary,
because those flags cannot switch that file off.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from sweave.platform import run_no_window

# The change record is its own type, so it starts at 1. Widening it later is
# additive (``from_dict`` reads every field with a default), so a version bump
# is only needed if a field's MEANING changes.
SCHEMA_VERSION = 1

# Phase A: the copy store answers every read; this log only records.
# Phase B: the log is authoritative for the project and the copy store is
# read-only legacy. Set per project by an operator, never per session --
# a per-session switch is a per-session conditional, and a rule that is
# sometimes false is a rule that stops being read.
PHASE_A = "A"
PHASE_B = "B"

#: Ruling 7. A row captured with conversion off, whose blobs are the
#: worktree's bytes. Rows written before 3b carry no mode: they were captured
#: normalized, cannot be restored byte-exactly, and are not undo points.
CAPTURE_MODE_RAW = "raw"

# git's empty tree. ``--attr-source`` reads .gitattributes from it instead of
# from the worktree, i.e. from nowhere. (A sha256 repo would need its own empty
# tree; there the capture fails and records an incomplete row -- fail closed.)
_EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"

# Where a row came from (Step 4.1). A backfilled row is the same state as a
# capture of it would have been, but the record says which it is (AGENTS.md
# A2): "the log captured this" and "the log imported this from the copy
# store" are different claims about provenance.
SOURCE_CAPTURE = "capture"
SOURCE_COPY_STORE = "copy_store"


def _raw_args() -> list[str]:
    """Flags that make ``add`` record, and ``checkout-index`` write, raw bytes.

    Measured byte-exact for CRLF, LF, mixed and binary files under every
    ``core.autocrlf`` value and a repo ``.gitattributes`` (GOTCHAS #23).
    """
    return [
        "-c", "core.autocrlf=false",
        "-c", "core.eol=lf",
        "-c", "core.safecrlf=false",
        "-c", f"core.attributesFile={os.devnull}",
        f"--attr-source={_EMPTY_TREE}",
    ]


class ChangeLogError(RuntimeError):
    pass


class ChangeStoreUnavailable(ChangeLogError):
    """The sidecar store could not be prepared. Never silently degraded."""


@dataclass
class SessionChange:
    """One recorded state of one worktree at one turn boundary.

    Granularity-agnostic by construction: a row is ``(turn_id, tree_sha, ...)``
    and *when* one is taken is a capture policy, not a schema question. Finer
    points stay additive without a migration.
    """

    session_id: str
    turn_id: str
    worktree_path: str
    # "before" | "after" -- which side of the turn boundary this is.
    phase: str
    # The immutable whole-tree state. Empty when ``complete`` is False.
    tree_sha: str = ""
    # Branch position this state applies to.
    base_commit: str | None = None
    branch: str | None = None
    # This turn CREATED the worktree. Apply needs it to choose "remove" over
    # "restore" for a worktree touched in the range: an undo must delete a
    # tree the turn brought into existence and rewind its branch, not restore
    # files into a checkout that did not exist before the turn.
    #
    # Added in Step 3 rather than Step 1, and additive: a row written without
    # it loads as False, which is the safe direction (restore rather than
    # remove -- never delete a worktree because a field is missing).
    created: bool = False
    # Ruling 6: the worktree's REAL index as a tree (``git write-tree`` over a
    # copy of it), so an undo can put staged-vs-unstaged back. Empty when it
    # could not be written (an index with conflicts) or for a row written
    # before 3b; a restore then sets the index to the branch head.
    index_tree: str = ""
    # Ruling 7: ``"raw"`` for a byte-exact capture, empty for a row written
    # before 3b (normalized, not an undo point).
    capture_mode: str = ""
    captured_at: datetime = field(default_factory=datetime.now)
    # Step 2 writes these; the fields exist here so Step 1's records are the
    # same shape Step 2 fills in, and no migration is needed to add them.
    # Unresolvable tool paths are COUNTED, not kept (ruling 3e), so this stays
    # a set of paths that exist.
    attributed_paths: list[str] = field(default_factory=list)
    attributed_unresolved: int = 0
    # A boundary that exists but is not a usable rollback point. The log can
    # then say "we failed to record this" instead of leaving a hole.
    complete: bool = True
    incomplete_reason: str | None = None
    # Step 4.1, additive: a row written before it loads as a capture.
    source: str = SOURCE_CAPTURE
    schema_version: int = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "turn_id": self.turn_id,
            "worktree_path": self.worktree_path,
            "phase": self.phase,
            "tree_sha": self.tree_sha,
            "base_commit": self.base_commit,
            "branch": self.branch,
            "created": self.created,
            "index_tree": self.index_tree,
            "capture_mode": self.capture_mode,
            "captured_at": self.captured_at.isoformat(),
            "attributed_paths": list(self.attributed_paths),
            "attributed_unresolved": self.attributed_unresolved,
            "complete": self.complete,
            "incomplete_reason": self.incomplete_reason,
            "source": self.source,
            "schema_version": self.schema_version,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SessionChange:
        return cls(
            session_id=data["session_id"],
            turn_id=data["turn_id"],
            worktree_path=data["worktree_path"],
            phase=data["phase"],
            tree_sha=data.get("tree_sha", ""),
            base_commit=data.get("base_commit"),
            branch=data.get("branch"),
            created=bool(data.get("created", False)),
            index_tree=str(data.get("index_tree") or ""),
            capture_mode=str(data.get("capture_mode") or ""),
            captured_at=datetime.fromisoformat(data["captured_at"]),
            attributed_paths=list(data.get("attributed_paths", [])),
            attributed_unresolved=int(data.get("attributed_unresolved", 0)),
            complete=bool(data.get("complete", True)),
            incomplete_reason=data.get("incomplete_reason"),
            source=str(data.get("source") or SOURCE_CAPTURE),
            schema_version=int(data.get("schema_version", SCHEMA_VERSION)),
        )

    @property
    def is_rollback_point(self) -> bool:
        """Whether this row can answer "what did the tree look like here"."""
        return self.complete and bool(self.tree_sha)

    @property
    def is_restorable(self) -> bool:
        """A rollback point the log can restore BYTE-EXACTLY (ruling 7)."""
        return self.is_rollback_point and self.capture_mode == CAPTURE_MODE_RAW


def _path_key(path: str | Path) -> str:
    """One spelling per worktree, for comparing recorded paths.

    Rows store ``Path.resolve()``; a caller may hand in an unresolved or
    differently-cased path (Windows), and two spellings of one worktree must
    not read as two worktrees -- or as a missing one.
    """
    return os.path.normcase(str(Path(path).resolve()))


@dataclass
class Reconciliation:
    """One turn's authoritative change set, against what it claimed.

    The diff is the authority. ``attributed_paths`` is the belief being
    checked, never the answer -- Step 0 measured the tool stream naming 2 of 4
    changed paths, and this class is the reason that is survivable rather
    than alarming.
    """

    turn_id: str
    worktree_path: str
    #: False when a boundary is missing or incomplete, in which case the path
    #: sets below are empty and ``incomplete_reason`` says why. Never a
    #: half-answer.
    complete: bool
    changed_paths: list[str] = field(default_factory=list)
    #: path -> git status letter (M/A/D/R100/...).
    changed_status: dict[str, str] = field(default_factory=dict)
    attributed_paths: list[str] = field(default_factory=list)
    #: Changed but never claimed by the tool stream. Bash, a build script, a
    #: human in a terminal.
    unattributed: list[str] = field(default_factory=list)
    #: Claimed but not changed. A failed write, or a no-op edit.
    phantom: list[str] = field(default_factory=list)
    incomplete_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "turn_id": self.turn_id,
            "worktree_path": self.worktree_path,
            "complete": self.complete,
            "changed_paths": list(self.changed_paths),
            "changed_status": dict(self.changed_status),
            "attributed_paths": list(self.attributed_paths),
            "unattributed": list(self.unattributed),
            "phantom": list(self.phantom),
            "incomplete_reason": self.incomplete_reason,
        }

    @property
    def added(self) -> list[str]:
        return sorted(p for p, s in self.changed_status.items() if s.startswith("A"))

    @property
    def deleted(self) -> list[str]:
        return sorted(p for p, s in self.changed_status.items() if s.startswith("D"))

    @property
    def modified(self) -> list[str]:
        return sorted(p for p, s in self.changed_status.items() if s.startswith("M"))


@dataclass
class Readiness:
    """The Step 1 deliverable that makes ruling 5's gate decidable.

    Fails closed, for the same reason ``RetentionUndecidable`` exists: an
    un-enumerable protected set must never read as "nothing to protect".
    """

    ready: bool
    project: str
    live_sessions: int
    sessions_missing_records: list[str] = field(default_factory=list)
    boundaries_missing_from_log: list[str] = field(default_factory=list)
    undecidable_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ready": self.ready,
            "project": self.project,
            "live_sessions": self.live_sessions,
            "sessions_missing_records": self.sessions_missing_records,
            "boundaries_missing_from_log": self.boundaries_missing_from_log,
            "undecidable_reason": self.undecidable_reason,
        }

    def summary(self) -> str:
        if self.undecidable_reason:
            return f"UNDECIDABLE: {self.undecidable_reason}"
        if self.ready:
            return f"ready ({self.live_sessions} live session(s) covered)"
        return (
            f"not ready: {len(self.sessions_missing_records)} session(s) and "
            f"{len(self.boundaries_missing_from_log)} boundary(ies) uncovered"
        )


def _merged_env(env: dict[str, str] | None) -> dict[str, str]:
    """os.environ with our GIT_* overrides applied and any inherited one gone.

    Stripping first matters: a stray ``GIT_INDEX_FILE`` in the server's
    environment would silently aim a capture at the wrong index, which is the
    same class of quiet corruption as reading a path with the wrong codec.
    """
    full = dict(os.environ)
    for key in (
        "GIT_INDEX_FILE", "GIT_DIR", "GIT_WORK_TREE", "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    ):
        full.pop(key, None)
    full.update(env or {})
    return full


def _run(args: list[str], *, cwd: Path | None, env: dict[str, str] | None,
         check: bool = True) -> subprocess.CompletedProcess:
    """Run git with no console window (Windows gotcha: otherwise it flashes)."""
    return run_no_window(["git", *args], cwd=cwd, env=_merged_env(env),
                         capture_output=True, text=True, check=check)


def _git_text(args: list[str], *, cwd: Path, env: dict[str, str] | None = None,
              check: bool = True) -> str:
    return _run(args, cwd=cwd, env=env, check=check).stdout


def _git_nul_paths(args: list[str], *, cwd: Path,
                   env: dict[str, str] | None = None) -> list[str]:
    """NUL-separated path output, decoded as UTF-8.

    Never ``text=True`` for path-bearing output: git emits UTF-8 and this
    process prefers cp1252, so a text read mangles a non-ASCII filename into
    something that compares unequal to the path we meant (GOTCHAS #20).
    """
    proc = run_no_window(["git", *args], cwd=cwd, env=_merged_env(env),
                         capture_output=True, check=True)
    return [os.fsdecode(part) for part in proc.stdout.split(b"\0") if part]


class ChangeLog:
    """The per-project change log: sidecar store + records + phase switch.

    Constructed with the project's metadata dir (``~/.sweave/projects/<name>``)
    and the user's repo path. The sidecar lives under the metadata dir rather
    than in the repo or in the worktree, for the reasons in the plan's
    §Storage: a linked worktree shares the PRIMARY repo's object store, so
    there is no per-worktree location that outlives the worktree, and home is
    the only anchor that does not depend on the tree still existing.
    """

    def __init__(
        self,
        project_name: str,
        project_dir: Path,
        *,
        metadata_dir: Path | None = None,
    ) -> None:
        self.project_name = project_name
        self.project_dir = Path(project_dir).resolve()
        self.root = (
            Path(metadata_dir).resolve()
            if metadata_dir is not None
            else (Path.home() / ".sweave" / "projects" / project_name) / "changes"
        )
        self.root.mkdir(parents=True, exist_ok=True)
        self._store_ready = False

    # -- paths ---------------------------------------------------------

    @property
    def store_path(self) -> Path:
        """The bare sidecar object store."""
        return self.root / "objects.git"

    @property
    def log_dir(self) -> Path:
        return self.root / "log"

    @property
    def shadow_dir(self) -> Path:
        """Persisted shadow indexes, one per worktree (ruling 3a)."""
        return self.root / "shadow"

    @property
    def phase_path(self) -> Path:
        return self.root / "phase.json"

    # -- sidecar -------------------------------------------------------

    def _project_objects_dir(self) -> Path:
        """The user's repo object store, via the COMMON dir.

        ``--git-common-dir`` and not ``--git-dir``: a linked worktree has its
        own git dir but shares the primary's objects, and the alternates must
        point at the objects, not at the worktree's private dir.
        """
        out = _git_text(
            ["rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=self.project_dir,
        ).strip()
        return Path(out) / "objects"

    def ensure_store(self) -> Path:
        """Create the sidecar and point its alternates at the user's objects.

        Idempotent. The alternates file is written into the SIDECAR: written
        into the user's repo instead, that repo would point at its own object
        dir and quietly break every byte measurement taken afterwards.
        """
        if self._store_ready and (self.store_path / "objects").is_dir():
            return self.store_path
        if not (self.project_dir / ".git").exists():
            raise ChangeStoreUnavailable(
                f"project {self.project_name} is not a git checkout: "
                f"{self.project_dir}"
            )
        if not self.store_path.exists():
            _run(["init", "-q", "--bare", str(self.store_path)],
                 cwd=self.root, env=None)
        alternates = self.store_path / "objects" / "info" / "alternates"
        target = self._project_objects_dir()
        if not target.is_dir():
            raise ChangeStoreUnavailable(
                f"project object store not found: {target}"
            )
        alternates.parent.mkdir(parents=True, exist_ok=True)
        # BYTES, LF-terminated (Step 4.3 finding): written in text mode the
        # line ended CRLF on Windows and git read the path as ``objects\r``.
        # Captures never noticed -- they pass the path in the environment --
        # but every plain git command on the sidecar (prune, cat-file) lost
        # the user's objects. Compared as bytes so a CRLF file an older build
        # left behind is rewritten, not stripped into a false match.
        desired = (str(target) + "\n").encode("utf-8")
        current = alternates.read_bytes() if alternates.exists() else None
        if current != desired:
            alternates.write_bytes(desired)
        (self.store_path / "objects").mkdir(parents=True, exist_ok=True)
        self._store_ready = True
        return self.store_path

    def _capture_env(self, worktree: Path, index_file: Path) -> dict[str, str]:
        """Env for a capture that reads the user's repo and writes only ours."""
        git_dir = _git_text(
            ["rev-parse", "--absolute-git-dir"], cwd=worktree).strip()
        common = _git_text(
            ["rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=worktree).strip()
        return {
            "GIT_DIR": git_dir,
            "GIT_WORK_TREE": str(worktree),
            "GIT_INDEX_FILE": str(index_file),
            "GIT_OBJECT_DIRECTORY": str(self.store_path / "objects"),
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(Path(common) / "objects"),
        }

    def _shadow_index_path(self, worktree: Path) -> Path:
        """Keyed by the worktree's real path plus its git dir (ruling 3a).

        A path that no longer exists means the worktree is gone, so the index
        goes with it. A ``--force`` checkout deliberately does NOT invalidate
        the index: that is ordinary worktree state, and ``add -A .`` re-reads
        whatever changed, which is the entire reason the stat cache is worth
        keeping.
        """
        git_dir = _git_text(
            ["rev-parse", "--absolute-git-dir"], cwd=worktree).strip()
        key = self._shadow_key(worktree, git_dir, mode=CAPTURE_MODE_RAW)
        self.shadow_dir.mkdir(parents=True, exist_ok=True)
        return self.shadow_dir / f"{key}.index"

    @staticmethod
    def _shadow_key(worktree: Path, git_dir: str, *, mode: str) -> str:
        """The capture mode is part of the key (ruling 7): a normalized
        index's stat cache would keep serving the normalized blob of every
        unchanged file to a raw capture."""
        suffix = f"|{mode}" if mode else ""
        return hashlib.sha256(
            f"{worktree.resolve()}|{git_dir}{suffix}".encode()
        ).hexdigest()[:32]

    def _refuse_info_attributes(self, worktree: Path) -> None:
        """Fail closed where a raw capture cannot be byte-exact.

        ``$GIT_COMMON_DIR/info/attributes`` outranks every flag in
        :func:`_raw_args`, so a row captured under one may record converted
        bytes. Refusing makes the boundary explicitly incomplete instead of
        silently lossy.
        """
        common = _git_text(
            ["rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=worktree).strip()
        attrs = Path(common) / "info" / "attributes"
        try:
            text = attrs.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
        if any(line.strip() and not line.lstrip().startswith("#")
               for line in text.splitlines()):
            raise ChangeLogError(
                f"{attrs} sets git attributes; a raw capture cannot be "
                "byte-exact under info/attributes"
            )

    def sweep_shadow_indexes(self) -> int:
        """Drop persisted indexes whose worktree no longer exists."""
        if not self.shadow_dir.is_dir():
            return 0
        removed = 0
        for index in self.shadow_dir.glob("*.index"):
            try:
                recorded = index.with_suffix(".worktree")
                target = Path(recorded.read_text(encoding="utf-8").strip())
            except (OSError, ValueError):
                index.unlink(missing_ok=True)
                removed += 1
                continue
            if not target.is_dir():
                index.unlink(missing_ok=True)
                recorded.unlink(missing_ok=True)
                removed += 1
        return removed

    # -- capture -------------------------------------------------------

    def capture_tree(self, worktree: Path) -> str:
        """Build (or refresh) the shadow index and return the whole-tree sha.

        The persistent index is what makes this cheap. On first use it is
        created empty; every later capture reuses it, so unchanged files are
        skipped on their stat data instead of being re-read and re-hashed.
        """
        worktree = Path(worktree).resolve()
        self.ensure_store()
        self._refuse_info_attributes(worktree)
        index = self._shadow_index_path(worktree)
        index.with_suffix(".worktree").write_text(
            str(worktree) + "\n", encoding="utf-8")
        env = self._capture_env(worktree, index)
        raw = _raw_args()
        if not index.exists():
            _run([*raw, "read-tree", "--empty"], cwd=worktree, env=env)
        _run([*raw, "add", "-A", "."], cwd=worktree, env=env)
        return _git_text([*raw, "write-tree"], cwd=worktree, env=env).strip()

    def index_tree(self, worktree: Path) -> str:
        """The worktree's real index as a tree, written into the sidecar.

        Runs over a COPY of the index: ``write-tree`` stores a cache-tree
        extension back into the index it read, and a capture must never write
        into the user's ``.git``. Returns ``""`` when the index cannot be
        written as a tree (unmerged entries); a restore then falls back to the
        branch head, which is ruling 6's (b) behaviour for that one row.
        """
        worktree = Path(worktree).resolve()
        git_dir = Path(_git_text(
            ["rev-parse", "--absolute-git-dir"], cwd=worktree).strip())
        real = git_dir / "index"
        self.shadow_dir.mkdir(parents=True, exist_ok=True)
        copy = self.shadow_dir / (
            self._shadow_key(worktree, str(git_dir), mode="real") + ".tmp"
        )
        try:
            if real.exists():
                copy.write_bytes(real.read_bytes())
            else:
                copy.unlink(missing_ok=True)
            env = self._capture_env(worktree, copy)
            if not real.exists():
                _run(["read-tree", "--empty"], cwd=worktree, env=env)
            return _git_text(["write-tree"], cwd=worktree, env=env).strip()
        except Exception:  # noqa: BLE001 - an unmerged index has no tree
            return ""
        finally:
            copy.unlink(missing_ok=True)

    def _head(self, worktree: Path) -> str | None:
        try:
            return _git_text(["rev-parse", "HEAD"], cwd=worktree).strip() or None
        except Exception:  # noqa: BLE001 - a repo with no commit has no HEAD
            return None

    def _branch(self, worktree: Path) -> str | None:
        try:
            out = _git_text(
                ["symbolic-ref", "--short", "-q", "HEAD"], cwd=worktree).strip()
            return out or None
        except Exception:  # noqa: BLE001 - detached HEAD is a normal state
            return None

    def _session_log(self, session_id: str) -> Path:
        # 2026-10-02 security pass: session ids embed the user-chosen
        # project name (``{project}-{ts}-{hex}``) and become a
        # filename — validated before construction. Server-generated
        # everywhere, so an unsafe id here is corruption and may
        # raise rather than silently write outside log_dir.
        from sweave.security import require_safe_identifier

        safe_id = require_safe_identifier(session_id, field="session_id")
        self.log_dir.mkdir(parents=True, exist_ok=True)
        return self.log_dir / f"{safe_id}.jsonl"

    def _append(self, change: SessionChange) -> None:
        path = self._session_log(change.session_id)
        line = json.dumps(change.to_dict(), ensure_ascii=False) + "\n"
        # One write of one line in append mode. A torn tail is tolerated on
        # read rather than fatal: a log that cannot be read because its last
        # line was interrupted is a log that cannot state its own gaps.
        with open(path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(line)

    def capture(
        self,
        *,
        session_id: str,
        turn_id: str,
        worktree_path: Path | str,
        phase: str,
        branch: str | None = None,
        attribution: Any = None,
        created: bool = False,
    ) -> SessionChange:
        """Record one turn boundary. Raises on a real failure.

        ``attribution`` is the turn's belief about what it changed (an
        :class:`~sweave.chat.attribution.Attribution`, or anything with
        ``as_record_fields()``). It rides on the ``after`` boundary, which is
        the turn's outcome; the ``before`` boundary describes the state the
        turn started from and has nothing to attribute.

        Callers that must not fail a turn use :meth:`capture_or_incomplete`.
        """
        worktree = Path(worktree_path).resolve()
        tree = self.capture_tree(worktree)
        change = SessionChange(
            session_id=session_id,
            turn_id=turn_id,
            worktree_path=str(worktree),
            phase=phase,
            tree_sha=tree,
            base_commit=self._head(worktree),
            branch=branch if branch is not None else self._branch(worktree),
            created=created,
            index_tree=self.index_tree(worktree),
            capture_mode=CAPTURE_MODE_RAW,
        )
        if attribution is not None and phase == "after":
            fields = (
                attribution.as_record_fields()
                if hasattr(attribution, "as_record_fields")
                else dict(attribution)
            )
            change.attributed_paths = sorted(
                str(p) for p in (fields.get("attributed_paths") or [])
            )
            change.attributed_unresolved = int(
                fields.get("attributed_unresolved") or 0
            )
        self._append(change)
        return change

    def record_incomplete(
        self,
        *,
        session_id: str,
        turn_id: str,
        worktree_path: Path | str,
        phase: str,
        reason: str,
        created: bool = False,
    ) -> SessionChange:
        """Record a boundary we FAILED to capture, as a first-class state.

        The requirement from the plan's §Granularity: every turn end writes a
        boundary, including an explicitly incomplete one, so "we failed to
        record this" is something the system can say rather than a hole that
        surfaces later as a confusing conflict when the user tries to undo.
        """
        change = SessionChange(
            session_id=session_id,
            turn_id=turn_id,
            worktree_path=str(Path(worktree_path).resolve()),
            phase=phase,
            tree_sha="",
            created=created,
            complete=False,
            incomplete_reason=reason,
        )
        self._append(change)
        return change

    def capture_or_incomplete(
        self,
        *,
        session_id: str,
        turn_id: str,
        worktree_path: Path | str,
        phase: str,
        branch: str | None = None,
        attribution: Any = None,
        created: bool = False,
    ) -> SessionChange:
        """Capture, degrading to an explicit incomplete record on failure.

        Never raises. Phase A reads nothing from this log, so a capture failure
        must not be able to fail a turn -- but it must also not disappear.
        """
        try:
            return self.capture(
                session_id=session_id, turn_id=turn_id,
                worktree_path=worktree_path, phase=phase, branch=branch,
                attribution=attribution, created=created,
            )
        except Exception as exc:  # noqa: BLE001 - a turn must not die here
            try:
                return self.record_incomplete(
                    session_id=session_id, turn_id=turn_id,
                    worktree_path=worktree_path, phase=phase,
                    reason=f"{type(exc).__name__}: {exc}",
                    created=created,
                )
            except Exception:  # noqa: BLE001
                raise

    # -- backfill (Step 4.1) -------------------------------------------

    def import_snapshot(self, manifest: dict[str, Any],
                        snapshot_dir: Path | str) -> SessionChange:
        """Record a copy-store snapshot as a raw log row. Idempotent.

        Why it exists: readiness needs a raw row for every boundary the copy
        store knows, for every session that can still be undone, and undo may
        target any message -- so a project with history never becomes ready
        by waiting. Importing is sound because the copy store kept the bytes
        raw (``shutil.copy2``), the real index (``index.bin``) and HEAD: the
        imported row IS that state, which the tests pin by tree-sha equality
        with a raw capture of the same worktree.

        The tree is exactly what the copy store's restore would put back: the
        files present under ``files/`` plus ``links``. A listed file absent
        from ``files/`` was a deleted tracked file, so it is absent from the
        tree too -- not a gap.

        A snapshot that left files out (``excluded_files``, over its byte
        caps) imports as an INCOMPLETE row: the log's restore deletes paths
        its target lacks, so a tree missing a capped file would destroy that
        file on undo. Fail closed; the project stays in Phase A until that
        session can no longer be undone to.
        """
        snapshot_dir = Path(snapshot_dir)
        session_id = str(manifest["session_id"])
        turn_id = str(manifest["turn_id"])
        phase = str(manifest["phase"])
        worktree = str(manifest["worktree_path"])
        captured_at = datetime.fromisoformat(str(manifest["created_at"]))
        key = _path_key(worktree)
        for row in self.changes(session_id):
            if (
                row.source == SOURCE_COPY_STORE
                and row.turn_id == turn_id
                and row.phase == phase
                and row.captured_at == captured_at
                and _path_key(row.worktree_path) == key
            ):
                return row
        change = SessionChange(
            session_id=session_id,
            turn_id=turn_id,
            worktree_path=worktree,
            phase=phase,
            base_commit=manifest.get("head") or None,
            branch=manifest.get("branch") or None,
            created=bool(manifest.get("created", False)),
            captured_at=captured_at,
            source=SOURCE_COPY_STORE,
        )
        excluded = manifest.get("excluded_files") or []
        if excluded:
            change.complete = False
            change.incomplete_reason = (
                f"copy-store snapshot {manifest.get('snapshot_id')} excluded "
                f"{len(excluded)} file(s) over its byte caps; restoring it "
                "would delete them"
            )
        else:
            try:
                change.tree_sha = self._import_tree(manifest, snapshot_dir)
                change.index_tree = self._import_index(snapshot_dir)
                change.capture_mode = CAPTURE_MODE_RAW
            except Exception as exc:  # noqa: BLE001 - recorded, not raised
                change.tree_sha = ""
                change.complete = False
                change.incomplete_reason = (
                    f"import failed: {type(exc).__name__}: {exc}"
                )
        self._append(change)
        return change

    def _import_env(self, work_tree: Path, index_file: Path) -> dict[str, str]:
        """Read nothing of the user's repo but its objects; write only ours."""
        return {
            "GIT_DIR": str(self.store_path),
            "GIT_WORK_TREE": str(work_tree),
            "GIT_INDEX_FILE": str(index_file),
            "GIT_OBJECT_DIRECTORY": str(self.store_path / "objects"),
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(self._project_objects_dir()),
        }

    def _project_bool(self, key: str, default: bool) -> bool:
        out = _git_text(["config", "--bool", key], cwd=self.project_dir,
                        check=False).strip()
        return default if out not in ("true", "false") else out == "true"

    def _import_tree(self, manifest: dict[str, Any], snapshot_dir: Path) -> str:
        self.ensure_store()
        files_dir = snapshot_dir / "files"
        files_dir.mkdir(parents=True, exist_ok=True)
        self.shadow_dir.mkdir(parents=True, exist_ok=True)
        index = self.shadow_dir / f"import-{manifest.get('snapshot_id')}.idx"
        index.unlink(missing_ok=True)
        env = self._import_env(files_dir, index)
        # The same flags a live capture runs with, plus the project's own
        # fileMode, so the mode bits match what ``add -A`` in the worktree
        # records. ``-f``: every file here was in scope when captured, and a
        # tracked file that matches an ignore rule is still tracked.
        raw = [
            *_raw_args(),
            "-c", f"core.fileMode={str(self._project_bool('core.fileMode', True)).lower()}",
        ]
        try:
            _run([*raw, "read-tree", "--empty"], cwd=files_dir, env=env)
            _run([*raw, "add", "-A", "-f", "."], cwd=files_dir, env=env)
            for relative, target in sorted((manifest.get("links") or {}).items()):
                proc = run_no_window(
                    ["git", "hash-object", "-w", "--stdin"], cwd=files_dir,
                    env=_merged_env(env), input=os.fsencode(str(target)),
                    capture_output=True, check=True,
                )
                sha = proc.stdout.decode("ascii").strip()
                _run([*raw, "update-index", "--add", "--cacheinfo",
                      f"120000,{sha},{relative}"], cwd=files_dir, env=env)
            return _git_text([*raw, "write-tree"], cwd=files_dir, env=env).strip()
        finally:
            index.unlink(missing_ok=True)

    def _import_index(self, snapshot_dir: Path) -> str:
        """``index.bin`` as a tree; ``""`` when it cannot be one (ruling 6's
        fallback, exactly as :meth:`index_tree` returns for a live capture)."""
        saved = snapshot_dir / "index.bin"
        self.shadow_dir.mkdir(parents=True, exist_ok=True)
        copy = self.shadow_dir / f"import-{snapshot_dir.name}.real.tmp"
        try:
            data = saved.read_bytes() if saved.exists() else b""
            env = self._import_env(snapshot_dir, copy)
            if data:
                copy.write_bytes(data)
            else:
                copy.unlink(missing_ok=True)
                _run(["read-tree", "--empty"], cwd=snapshot_dir, env=env)
            return _git_text(["write-tree"], cwd=snapshot_dir, env=env).strip()
        except Exception:  # noqa: BLE001 - unmerged entries / pruned blobs
            return ""
        finally:
            copy.unlink(missing_ok=True)

    # -- retention (Step 4.3) -------------------------------------------

    # A prune between a capture's object writes and its row append would take
    # objects nothing references YET. One hour is far longer than any capture
    # and short enough that a dropped session's bytes go the same day. Policy,
    # so a parameter (AGENTS.md B2); the window it protects is the invariant.
    GC_GRACE = "1.hour.ago"
    _KEEP_PREFIX = "refs/sweave-keep/"

    def plan_gc(self, existing_session_ids: Iterable[str]) -> dict[str, Any]:
        """Which session logs a GC would drop. Writes nothing.

        ``existing_session_ids`` must be the project's complete session list;
        the caller raises rather than pass a partial one (an empty list from
        an unloaded manager would read as "every session was deleted").
        """
        existing = set(existing_session_ids)
        drop = [sid for sid in self.sessions() if sid not in existing]
        keep = [sid for sid in self.sessions() if sid in existing]
        return {"drop_sessions": drop, "keep_sessions": keep}

    def run_gc(self, existing_session_ids: Iterable[str], *,
               expire: str = GC_GRACE) -> dict[str, Any]:
        """Drop deleted sessions' rows, then prune what no row reaches.

        Rows hold bare shas, which git cannot see, so every tree a remaining
        row names is pinned by a keep-ref before ``git prune`` runs in the
        SIDECAR (prune only ever touches its own object dir; the user's
        objects, reached through alternates, are never candidates).
        """
        plan = self.plan_gc(existing_session_ids)
        for sid in plan["drop_sessions"]:
            self._session_log(sid).unlink(missing_ok=True)
        if not self.store_path.exists():
            return {"dropped_sessions": plan["drop_sessions"], "kept_trees": 0}
        keep: set[str] = set()
        for sid in plan["keep_sessions"]:
            for row in self.changes(sid):
                keep.update(s for s in (row.tree_sha, row.index_tree) if s)
        store = self.store_path
        current = _git_text(
            ["--git-dir", str(store), "for-each-ref", "--format=%(refname)",
             self._KEEP_PREFIX], cwd=store,
        ).split()
        lines = [f"delete {ref}" for ref in current]
        lines += [f"create {self._KEEP_PREFIX}{sha} {sha}" for sha in sorted(keep)]
        if lines:
            run_no_window(
                ["git", "--git-dir", str(store), "update-ref", "--stdin"],
                cwd=store, env=_merged_env(None),
                input=("\n".join(lines) + "\n").encode("utf-8"),
                capture_output=True, check=True,
            )
        _run(["--git-dir", str(store), "prune", f"--expire={expire}"],
             cwd=store, env=None)
        return {"dropped_sessions": plan["drop_sessions"], "kept_trees": len(keep)}

    # -- query ---------------------------------------------------------

    def changes(self, session_id: str) -> list[SessionChange]:
        """Every record for a session, in append order.

        A malformed line is skipped rather than fatal (see ``_append``).
        """
        path = self._session_log(session_id)
        if not path.exists():
            return []
        out: list[SessionChange] = []
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                out.append(SessionChange.from_dict(json.loads(line)))
            except (json.JSONDecodeError, KeyError, ValueError):
                continue
        return out

    def boundary(self, session_id: str, turn_id: str, phase: str, *,
                 worktree_path: str | Path | None = None) -> SessionChange | None:
        """The record for one (turn, phase, worktree), or None.

        A delegated turn has rows for the session's worktree AND its
        children's, so ``(turn, phase)`` alone can name several. Without a
        ``worktree_path`` this refuses to guess between them rather than
        return whichever was written first (the 3b audit's finding 2).
        """
        rows = [
            c for c in self.changes(session_id)
            if c.turn_id == turn_id and c.phase == phase
        ]
        if worktree_path is not None:
            want = _path_key(worktree_path)
            rows = [c for c in rows if _path_key(c.worktree_path) == want]
        elif len({_path_key(c.worktree_path) for c in rows}) > 1:
            raise ChangeLogError(
                f"turn {turn_id} has {phase} rows for more than one worktree; "
                "name the worktree"
            )
        return rows[0] if rows else None

    def state_before(self, session_id: str, turn_id: str, *,
                     worktree_path: str | Path | None = None) -> SessionChange | None:
        return self.boundary(session_id, turn_id, "before",
                             worktree_path=worktree_path)

    def state_after(self, session_id: str, turn_id: str, *,
                    worktree_path: str | Path | None = None) -> SessionChange | None:
        return self.boundary(session_id, turn_id, "after",
                             worktree_path=worktree_path)

    def sessions(self) -> list[str]:
        if not self.log_dir.is_dir():
            return []
        return sorted(p.stem for p in self.log_dir.glob("*.jsonl"))

    def trees_exist(self, shas: Iterable[str]) -> list[str]:
        """Which of these tree objects are missing from the sidecar.

        The Phase B precondition that is cheapest to state and easiest to get
        wrong: a record naming a tree we cannot read is not a rollback point.
        """
        missing: list[str] = []
        for sha in shas:
            if not sha:
                continue
            try:
                _run(["cat-file", "-e", f"{sha}^{{tree}}"], cwd=self.store_path,
                     env={"GIT_DIR": str(self.store_path),
                          "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(
                              self._project_objects_dir())},
                     check=True)
            except Exception:  # noqa: BLE001
                missing.append(sha)
        return missing

    def diff_paths(self, older: SessionChange, newer: SessionChange) -> list[str]:
        """Paths that differ between two recorded trees.

        Tree-to-tree, so added/untracked paths ARE visible -- which is exactly
        what ``git diff <base>`` misses, and the reason a review built on the
        latter reads as "nothing to review" for precisely the delegations that
        created new files.
        """
        if not (older.is_rollback_point and newer.is_rollback_point):
            raise ChangeLogError("cannot diff: one side is not a rollback point")
        return sorted(self._diff_name_status(older, newer).keys())

    def _diff_name_status(
        self, older: SessionChange, newer: SessionChange
    ) -> dict[str, str]:
        """``{path: status}`` between two recorded trees.

        ``-z`` output, NUL-separated, decoded as UTF-8 (GOTCHAS #20). Rename
        and copy entries carry TWO paths; the status is attached to the NEW
        path and the old one is recorded under the same status with a
        ``->``-free convention, so a caller asking "what changed" gets every
        affected path exactly once.
        """
        env = {
            "GIT_DIR": str(self.store_path),
            "GIT_OBJECT_DIRECTORY": str(self.store_path / "objects"),
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(self._project_objects_dir()),
        }
        proc = run_no_window(
            ["git", "diff", "--name-status", "-z", older.tree_sha, newer.tree_sha],
            cwd=self.store_path, env=_merged_env(env), capture_output=True,
            check=True,
        )
        tokens = proc.stdout.split(b"\0")
        out: dict[str, str] = {}
        i = 0
        while i < len(tokens) and tokens[i]:
            status = os.fsdecode(tokens[i])
            code = status[:1]
            if code in ("R", "C"):
                # R100\0old\0new\0 -- two paths follow the status.
                if i + 2 >= len(tokens):
                    break
                old_path = os.fsdecode(tokens[i + 1])
                new_path = os.fsdecode(tokens[i + 2])
                out[old_path] = f"{code}old"
                out[new_path] = status
                i += 3
                continue
            if i + 1 >= len(tokens):
                break
            out[os.fsdecode(tokens[i + 1])] = status
            i += 2
        return out

    def reconcile(
        self,
        before: SessionChange,
        after: SessionChange,
        *,
        attributed_paths: Iterable[str] | None = None,
    ) -> Reconciliation:
        """The authority: what ACTUALLY changed, against what we claimed.

        ``before`` and ``after`` are one turn's two boundaries for the same
        worktree. The diff between their trees is the answer, and it needs no
        trust in the tool event stream at all -- which is the point, because
        the stream is measurably incomplete (it misses every ``bash`` write).

        The three comparisons are all worth having, and they say different
        things:

        * ``unattributed`` -- changed, but the tool stream never claimed it.
          The normal case is bash; a non-empty list is the visible form of the
          blind spot, and a reader can judge it per turn instead of trusting a
          blanket claim that attribution is good enough.
        * ``phantom`` -- claimed, but not changed. Usually a failed write or a
          no-op edit, and worth knowing because it means the record's
          attribution is not a description of the world.
        * ``complete`` -- the boolean an undo may act on. A turn is complete
          only when both boundaries are real rollback points; the diff is
          meaningless against a boundary that failed to record.
        """
        if not (before.is_rollback_point and after.is_rollback_point):
            return Reconciliation(
                turn_id=after.turn_id,
                worktree_path=after.worktree_path,
                complete=False,
                incomplete_reason=(
                    before.incomplete_reason if not before.is_rollback_point
                    else after.incomplete_reason
                ) or "boundary is not a rollback point",
            )
        if before.capture_mode != after.capture_mode:
            return Reconciliation(
                turn_id=after.turn_id,
                worktree_path=after.worktree_path,
                complete=False,
                incomplete_reason=(
                    "before and after were captured in different modes; "
                    "their trees are not comparable"
                ),
            )
        status = self._diff_name_status(before, after)
        changed = set(status)
        claimed = {str(p) for p in (attributed_paths or ())}
        return Reconciliation(
            turn_id=after.turn_id,
            worktree_path=after.worktree_path,
            complete=True,
            changed_paths=sorted(changed),
            changed_status=status,
            attributed_paths=sorted(claimed),
            unattributed=sorted(changed - claimed),
            phantom=sorted(claimed - changed),
        )

    def reconcile_turn(
        self, session_id: str, turn_id: str, *,
        worktree_path: str | Path | None = None,
    ) -> Reconciliation:
        """Reconcile one recorded turn, using the attribution it stored.

        The shape Step 5's projection and any future permission comparison
        will read: one call, one answer, no caller assembling it by hand from
        two rows and a diff.
        """
        try:
            before = self.state_before(session_id, turn_id,
                                       worktree_path=worktree_path)
            after = self.state_after(session_id, turn_id,
                                     worktree_path=worktree_path)
        except ChangeLogError as exc:
            return Reconciliation(
                turn_id=turn_id, worktree_path="", complete=False,
                incomplete_reason=str(exc),
            )
        if before is None or after is None:
            missing = "before" if before is None else "after"
            return Reconciliation(
                turn_id=turn_id,
                worktree_path="",
                complete=False,
                incomplete_reason=f"no {missing} boundary recorded",
            )
        if before.worktree_path != after.worktree_path:
            return Reconciliation(
                turn_id=turn_id,
                worktree_path=after.worktree_path,
                complete=False,
                incomplete_reason=(
                    "before and after describe different worktrees; a turn "
                    "that moves worktrees has no single diff"
                ),
            )
        return self.reconcile(
            before, after, attributed_paths=after.attributed_paths
        )

    # -- phase switch (ruling 5's seam) --------------------------------

    def phase(self) -> str:
        """The project's phase. Defaults to A: nothing here is authoritative."""
        if not self.phase_path.exists():
            return PHASE_A
        try:
            data = json.loads(self.phase_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            # An unreadable switch is not consent to switch.
            return PHASE_A
        phase = data.get("phase")
        return phase if phase in (PHASE_A, PHASE_B) else PHASE_A

    def set_phase(
        self,
        phase: str,
        *,
        live_session_ids: Iterable[str] | None = None,
        known_boundaries: dict[str, set[tuple[str, str, str]]] | None = None,
        note: str | None = None,
    ) -> Readiness:
        """Set the project's phase. Returns the readiness report it acted on.

        Phase B is REFUSED unless the caller supplies both enumerated inputs
        and readiness comes back clean. They are parameters rather than
        something this module discovers, because discovering them means
        guessing -- and a gate that guesses is a gate that passes. An operator
        (Step 4) supplies them from the store being replaced.
        """
        if phase not in (PHASE_A, PHASE_B):
            raise ChangeLogError(f"unknown phase {phase!r}")
        if phase == PHASE_B:
            report = self.readiness(
                live_session_ids=live_session_ids,
                known_boundaries=known_boundaries,
            )
            if not report.ready:
                raise ChangeLogError(
                    f"refusing Phase B for {self.project_name}: {report.summary()}"
                )
        else:
            report = self.readiness(
                live_session_ids=live_session_ids or [],
                known_boundaries=known_boundaries or {},
            )
        self.phase_path.write_text(
            json.dumps(
                {
                    "phase": phase,
                    "project": self.project_name,
                    "set_at": datetime.now().isoformat(),
                    "note": note,
                },
                indent=2,
            ) + "\n",
            encoding="utf-8",
        )
        return report

    def is_authoritative(self) -> bool:
        """Whether the log answers reads for this project.

        Exactly one reader decision in the codebase, and it is this. There is
        deliberately no dual-read and no prefer-the-log-fallback merge: a merged
        read is two answers wearing one API, and the disagreement is invisible
        exactly when it matters.
        """
        return self.phase() == PHASE_B

    # -- readiness (ruling 5's gate) -----------------------------------

    def readiness(
        self,
        *,
        live_session_ids: Iterable[str] | None = None,
        known_boundaries: dict[str, set[tuple[str, str, str]]] | None = None,
    ) -> Readiness:
        """Is the log authoritative-safe for this project yet?

        The definition, stated once: **the log's boundary set must cover every
        boundary the copy store knows about, for every live session.** That is
        the condition under which flipping the switch cannot lose an undo
        point, which is why the gate is a correctness condition and not a
        convenience.

        Fails closed. Both inputs are the caller's to supply precisely BECAUSE
        this module must not guess: an un-enumerable live set or boundary set
        yields ``undecidable_reason``, never ``ready``.

        Args:
            live_session_ids: sessions that can still be undone to. Ruling 5
                lets undo target any user message, so this is every session
                with messages -- the caller enumerates it, and must raise
                rather than pass a partial list.
            known_boundaries: ``{session_id: {(turn_id, phase, worktree)}}``
                from the store being replaced. Same contract: raise if
                un-enumerable. Keyed per WORKTREE (3b.1): a delegated turn
                has rows for its children too, and a ``(turn, phase)`` key
                was satisfied by the session's own rows alone.

        Only raw rows count (ruling 7): a row written before 3b cannot be
        restored byte-exactly, so it is not coverage.
        """
        if live_session_ids is None or known_boundaries is None:
            return Readiness(
                ready=False,
                project=self.project_name,
                live_sessions=0,
                undecidable_reason=(
                    "readiness requires an enumerated live-session set and an "
                    "enumerated boundary set; refusing to guess"
                ),
            )
        live = sorted(set(live_session_ids))
        missing_sessions: list[str] = []
        missing_boundaries: list[str] = []
        raw_rows: dict[str, list[SessionChange]] = {}
        for session_id in live:
            rows = [
                r for r in self.changes(session_id)
                if r.capture_mode == CAPTURE_MODE_RAW
            ]
            raw_rows[session_id] = rows
            if not rows:
                # A session with known boundaries and no rows is uncovered. A
                # session with NO known boundary (it never touched a worktree)
                # has nothing to cover: undo moves no tree under either store
                # (Step 4.4 finding -- every chat-only session blocked before).
                if known_boundaries.get(session_id):
                    missing_sessions.append(session_id)
                continue
            have = {(r.turn_id, r.phase, _path_key(r.worktree_path)) for r in rows}
            for turn_id, phase, worktree in sorted(
                known_boundaries.get(session_id, set())
            ):
                if (turn_id, phase, _path_key(worktree)) not in have:
                    missing_boundaries.append(
                        f"{session_id}:{turn_id}:{phase}:{worktree}"
                    )
        unrecorded = self.trees_exist(
            sha
            for rows in raw_rows.values()
            for r in rows
            for sha in (r.tree_sha, r.index_tree)
        )
        if unrecorded:
            missing_boundaries.extend(f"tree:{sha}" for sha in unrecorded)
        return Readiness(
            ready=not (missing_sessions or missing_boundaries),
            project=self.project_name,
            live_sessions=len(live),
            sessions_missing_records=missing_sessions,
            boundaries_missing_from_log=missing_boundaries,
        )


#: A log-backed state id: ``cl1:<session_id>:<hash>``. The session id is in
#: the id so a lookup reads ONE session log; the hash is over the row's own
#: identifying fields, so it is deterministic and old rows need no migration.
_STATE_PREFIX = "cl1"


def state_id_for(change: SessionChange) -> str:
    """The deterministic id of one recorded row.

    Hashes ``(session, turn, phase, worktree, captured_at)``. ``captured_at``
    is in it because one key can repeat: an undo after a redo captures the
    same worktree under the same ``<turn>:undo-current`` id again, and the
    two captures are different states. Never a bare tree sha either -- two
    worktrees can share one.
    """
    digest = hashlib.sha256(
        "|".join(
            (
                change.session_id,
                change.turn_id,
                change.phase,
                _path_key(change.worktree_path),
                change.captured_at.isoformat(),
            )
        ).encode()
    ).hexdigest()[:20]
    return f"{_STATE_PREFIX}:{change.session_id}:{digest}"


class ChangeLogBackend:
    """The Phase B worktree backend: undo/redo applied over the change log.

    Implements :class:`sweave.workspace.transaction.WorktreeBackend` for a
    project whose phase switch is set. The transaction half drives it exactly
    as it drives the copy store; only the vocabulary under ``state_id``
    differs (a row here, a manifest there).

    Ownership: the main-checkout protect is the TRANSACTION's
    (``RollbackTransaction._apply_pair``); the check here is defence in depth.
    Ignored files are out of scope in both directions (lifecycle ruling 18),
    because the capture never records them and the restore only writes paths
    that differ between two recorded trees.
    """

    def __init__(self, log: ChangeLog) -> None:
        self.log = log

    # -- lookup ----------------------------------------------------------

    def _row(self, state_id: str) -> SessionChange:
        from sweave.workspace.transaction import UndoNotAvailable

        parts = str(state_id).split(":", 2)
        if len(parts) != 3 or parts[0] != _STATE_PREFIX:
            raise UndoNotAvailable(f"Unknown change-log state: {state_id}")
        for change in self.log.changes(parts[1]):
            if state_id_for(change) == state_id:
                return change
        raise UndoNotAvailable(f"Unknown change-log state: {state_id}")

    def list_for_turn(self, turn_id: str) -> list[dict[str, Any]]:
        """Every restorable before/after row for a turn, across sessions.

        Turn ids are globally unique delegation ids, so a scan over the
        project's session logs finds a turn's rows whichever session wrote
        them. O(sessions) per undo: acceptable at today's scale, recorded as
        a known cost rather than indexed in advance. A row that is not
        restorable (incomplete, or written before raw capture) is left out,
        so the plan reports the worktree as incomplete instead of restoring
        something it cannot restore exactly.
        """
        out: list[dict[str, Any]] = []
        for session_id in self.log.sessions():
            for change in self.log.changes(session_id):
                if change.turn_id != turn_id or change.phase not in ("before", "after"):
                    continue
                if not change.is_restorable:
                    continue
                out.append(
                    {
                        "state_id": state_id_for(change),
                        "worktree_path": change.worktree_path,
                        "phase": change.phase,
                        "branch": change.branch,
                        "created": change.created,
                    }
                )
        return out

    # -- state checks ------------------------------------------------------

    def _branch_head(self, branch: str) -> str | None:
        try:
            out = _git_text(
                ["rev-parse", "-q", "--verify", f"refs/heads/{branch}"],
                cwd=self.log.project_dir,
            ).strip()
        except Exception:  # noqa: BLE001 - a missing branch is a state
            return None
        return out or None

    def matches(self, state_id: str) -> bool:
        """Is the worktree exactly at this recorded state?

        The tree, the branch position and the staged state, because the copy
        store's fingerprint covers all three (HEAD, status, both diffs); a
        tree-only check would call a worktree whose branch moved "matched".
        """
        change = self._row(state_id)
        target = Path(change.worktree_path)
        if not target.exists():
            return False
        if self.log.capture_tree(target) != change.tree_sha:
            return False
        if self.log._head(target) != change.base_commit:
            return False
        if change.index_tree and self.log.index_tree(target) != change.index_tree:
            return False
        return True

    def at_target(self, state_id: str, *, removed: bool = False) -> bool:
        """A removal's target is BOTH halves: checkout gone and branch back
        at the row's ``base_commit`` (the copy store's rule)."""
        change = self._row(state_id)
        if not removed:
            return self.matches(state_id)
        if Path(change.worktree_path).exists():
            return False
        if not change.branch:
            return True
        head = self._branch_head(change.branch)
        return head is not None and head == change.base_commit

    # -- mutations ---------------------------------------------------------

    def _refuse_main(self, target: Path) -> None:
        from sweave.workspace.transaction import MAIN_CHECKOUT_PROTECTED, UndoConflict

        if _path_key(target) == _path_key(self.log.project_dir):
            raise UndoConflict(MAIN_CHECKOUT_PROTECTED)

    def _git(self, cwd: Path, *args: str) -> None:
        _run(list(args), cwd=cwd, env=None)

    def _recreate(self, change: SessionChange, target: Path) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        # A registration whose checkout is gone blocks `worktree add`.
        self._git(self.log.project_dir, "worktree", "prune")
        if change.branch:
            self._git(self.log.project_dir, "worktree", "add", "-B",
                      change.branch, str(target), str(change.base_commit))
        else:
            self._git(self.log.project_dir, "worktree", "add", "--detach",
                      str(target), str(change.base_commit))

    def _write_tree(self, change: SessionChange, target: Path) -> None:
        """Make the worktree's in-scope files exactly the recorded tree.

        Diff the tree on disk against the target, delete what the target
        lacks, and write what it adds or changes with ``checkout-index``
        under the raw flags (ruling 7) -- O(changed paths), not O(tree). The
        write goes through a TEMPORARY index holding the target, so the
        persisted shadow index keeps its stat cache; the final capture then
        re-reads only the files this wrote.
        """
        current = self.log.capture_tree(target)
        if current == change.tree_sha:
            return
        status = self.log._diff_name_status(
            SessionChange(session_id="", turn_id="", worktree_path="",
                          phase="", tree_sha=current),
            SessionChange(session_id="", turn_id="", worktree_path="",
                          phase="", tree_sha=change.tree_sha),
        )
        delete = sorted(p for p, s in status.items() if s.startswith("D") or s == "Rold")
        write = sorted(p for p, s in status.items() if p not in delete)
        pruned: set[Path] = set()
        for relative in delete:
            path = target / relative
            if path.is_symlink() or path.is_file():
                path.unlink()
                pruned.add(path.parent)
            elif path.is_dir():
                shutil.rmtree(path)
                pruned.add(path.parent)
        for directory in sorted(pruned, key=lambda d: len(str(d)), reverse=True):
            current_dir = directory
            while current_dir != target and target in current_dir.parents:
                try:
                    current_dir.rmdir()
                except OSError:
                    break
                current_dir = current_dir.parent
        if write:
            temp = self.log.shadow_dir / (
                self.log._shadow_key(target, str(target), mode="restore") + ".tmp"
            )
            try:
                env = self.log._capture_env(target, temp)
                raw = _raw_args()
                _run([*raw, "read-tree", change.tree_sha], cwd=target, env=env)
                # A file where the target needs a directory (or the reverse)
                # was deleted above; a type change of one path is a write.
                for relative in write:
                    path = target / relative
                    if path.is_dir() and not path.is_symlink():
                        shutil.rmtree(path)
                run_no_window(
                    ["git", *raw, "checkout-index", "-f", "-z", "--stdin"],
                    cwd=target, env=_merged_env(env), capture_output=True,
                    check=True,
                    input=b"".join(os.fsencode(p) + b"\0" for p in write),
                )
            finally:
                temp.unlink(missing_ok=True)
        landed = self.log.capture_tree(target)
        if landed != change.tree_sha:
            raise ChangeLogError(
                f"restore of {target} landed on tree {landed}, "
                f"not the recorded {change.tree_sha}"
            )

    def _restore_index(self, change: SessionChange, target: Path) -> None:
        """Put the real index back (ruling 6), or HEAD for a row without one.

        ``read-tree`` reads the recorded trees from the sidecar (an alternate
        here); the blobs they name were staged by the user, so they are in
        the user's repo already. The refresh uses the repo's OWN settings:
        the real index is the user's, compared the user's way.
        """
        git_dir = _git_text(["rev-parse", "--absolute-git-dir"], cwd=target).strip()
        env = {
            "GIT_DIR": git_dir,
            "GIT_WORK_TREE": str(target),
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(self.log.store_path / "objects"),
        }
        source = change.index_tree or (change.base_commit or "")
        if source:
            _run(["read-tree", source], cwd=target, env=env)
        _run(["update-index", "-q", "--refresh"], cwd=target, env=env, check=False)

    def _restore_sync(
        self, state_id: str, expected_state_id: str | None, allow_missing: bool,
    ) -> Path:
        from sweave.workspace.transaction import UndoConflict

        change = self._row(state_id)
        target = Path(change.worktree_path)
        self._refuse_main(target)
        if not change.is_restorable:
            raise UndoConflict(f"Recorded state is not restorable: {target}")
        if not target.exists():
            if expected_state_id is not None and not allow_missing:
                raise UndoConflict(
                    "Worktree is missing but an expected snapshot exists"
                )
            self._recreate(change, target)
        elif expected_state_id is None or not self.matches(expected_state_id):
            raise UndoConflict("Worktree changed since the expected snapshot")
        if change.base_commit:
            self._git(target, "reset", "-q", "--hard", change.base_commit)
            if change.branch:
                self._git(target, "checkout", "-q", "-B", change.branch,
                          change.base_commit)
            else:
                self._git(target, "checkout", "-q", "--detach", change.base_commit)
        self._write_tree(change, target)
        self._restore_index(change, target)
        return target

    def _remove_sync(self, state_id: str, expected_state_id: str | None) -> None:
        from sweave.workspace.transaction import UndoConflict

        change = self._row(state_id)
        target = Path(change.worktree_path)
        self._refuse_main(target)
        if target.exists():
            if expected_state_id is None or not self.matches(expected_state_id):
                raise UndoConflict("Worktree changed since the expected snapshot")
            self._git(self.log.project_dir, "worktree", "remove", "--force",
                      str(target))
        if change.branch and change.base_commit:
            self._git(self.log.project_dir, "branch", "-f", change.branch,
                      change.base_commit)
        self._git(self.log.project_dir, "worktree", "prune")
        self.log.sweep_shadow_indexes()

    async def restore(
        self, state_id: str, *, expected_state_id: str | None,
        allow_missing: bool = False,
    ) -> Path:
        return await asyncio.to_thread(
            self._restore_sync, state_id, expected_state_id, allow_missing
        )

    async def remove(self, state_id: str, *, expected_state_id: str | None) -> None:
        await asyncio.to_thread(self._remove_sync, state_id, expected_state_id)

    async def capture_current(
        self, *, session_id: str, turn_id: str, worktree_path: Path,
        branch: str | None,
    ) -> str:
        """The redo target. Raises on failure, as the copy store's does: an
        undo with no way back is refused, not run."""
        change = await asyncio.to_thread(
            self.log.capture,
            session_id=session_id,
            turn_id=turn_id,
            worktree_path=worktree_path,
            phase="undo_current",
            branch=branch,
        )
        return state_id_for(change)


def change_log_for(
    project_name: str,
    project_dir: Path,
    *,
    metadata_dir: Path | None = None,
) -> ChangeLog:
    """Convenience constructor mirroring ``WorktreeSnapshotStore(project_dir)``."""
    return ChangeLog(project_name, project_dir, metadata_dir=metadata_dir)
