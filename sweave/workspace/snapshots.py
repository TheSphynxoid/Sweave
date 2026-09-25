from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from sweave.platform import run_no_window


class SnapshotRestoreConflict(RuntimeError):
    pass


class WorktreeSnapshotStore:
    def __init__(
        self,
        project_dir: Path,
        *,
        root: Path | None = None,
        protect_main: bool = True,
    ) -> None:
        self.project_dir = Path(project_dir).resolve()
        self.root = Path(root).resolve() if root else self.project_dir / ".sweave" / "snapshots"
        self.protect_main = protect_main
        self.root.mkdir(parents=True, exist_ok=True)

    def capture(
        self,
        *,
        session_id: str,
        turn_id: str,
        worktree_path: Path,
        phase: str,
        branch: str | None = None,
        created: bool = False,
    ) -> dict[str, Any]:
        path = Path(worktree_path).resolve()
        if not path.is_dir():
            raise FileNotFoundError(str(path))
        head = self._git_text(path, "rev-parse", "HEAD").strip()
        if branch is None:
            branch = self._optional_git_text(path, "symbolic-ref", "--short", "-q", "HEAD")
        status = self._status(path)
        diff = self._git_bytes(path, "diff", "--binary")
        cached_diff = self._git_bytes(path, "diff", "--cached", "--binary")
        tracked = [
            relative
            for relative in self._git_files(path, "ls-files", "-z")
            if not self._is_snapshot_file(path, relative)
        ]
        untracked = [
            relative
            for relative in self._git_files(
                path, "ls-files", "--others", "--exclude-standard", "-z"
            )
            if not self._is_snapshot_file(path, relative)
        ]
        ignored = [
            relative
            for relative in self._git_files(
                path, "ls-files", "--others", "--ignored", "--exclude-standard", "-z"
            )
            if not self._is_snapshot_file(path, relative)
        ]
        files = sorted(set(tracked) | set(untracked) | set(ignored))
        index_path = self._index_path(path)
        index_bytes = index_path.read_bytes() if index_path.exists() else b""

        snapshot_id = f"snap_{uuid.uuid4().hex[:16]}"
        snapshot_dir = self.root / snapshot_id
        files_dir = snapshot_dir / "files"
        files_dir.mkdir(parents=True, exist_ok=False)
        links: dict[str, str] = {}
        for relative in files:
            source = path / relative
            if not source.exists() and not source.is_symlink():
                continue
            destination = files_dir / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            if source.is_symlink():
                links[relative] = os.readlink(source)
            else:
                shutil.copy2(source, destination)

        (snapshot_dir / "worktree.diff").write_bytes(diff)
        (snapshot_dir / "index.diff").write_bytes(cached_diff)
        (snapshot_dir / "index.bin").write_bytes(index_bytes)
        manifest: dict[str, Any] = {
            "snapshot_id": snapshot_id,
            "session_id": session_id,
            "turn_id": turn_id,
            "phase": phase,
            "created": bool(created),
            "worktree_path": str(path),
            "branch": branch,
            "head": head,
            "base_commit": head,
            "created_at": datetime.now().isoformat(),
            "tracked_files": tracked,
            "untracked_files": untracked,
            "ignored_files": ignored,
            "files": files,
            "links": links,
            "fingerprint": self._fingerprint(
                head=head,
                status=status,
                diff=diff,
                cached_diff=cached_diff,
                path=path,
                files=files,
            ),
        }
        from sweave.runtime.locking import atomic_write_json_sync

        atomic_write_json_sync(snapshot_dir / "manifest.json", manifest)
        return manifest

    def get(self, snapshot_id: str) -> dict[str, Any]:
        if not snapshot_id.startswith("snap_") or "/" in snapshot_id or "\\" in snapshot_id:
            raise ValueError("Invalid snapshot id")
        manifest_path = self.root / snapshot_id / "manifest.json"
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Invalid snapshot manifest")
        return data

    def list_for_turn(self, turn_id: str) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        for manifest_path in self.root.glob("*/manifest.json"):
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(manifest, dict) and manifest.get("turn_id") == turn_id:
                records.append(manifest)
        records.sort(key=lambda item: item.get("created_at", ""))
        return records

    def matches(self, snapshot_id: str) -> bool:
        manifest = self.get(snapshot_id)
        target = Path(manifest["worktree_path"]).resolve()
        if not target.exists():
            return False
        return self._fingerprint_path(target) == manifest["fingerprint"]

    async def acapture(self, **kwargs: Any) -> dict[str, Any]:
        return await asyncio.to_thread(self.capture, **kwargs)

    async def arestore(
        self,
        snapshot_id: str,
        *,
        expected_snapshot_id: str | None,
        allow_missing: bool = False,
    ) -> Path:
        return await asyncio.to_thread(
            self.restore,
            snapshot_id,
            expected_snapshot_id=expected_snapshot_id,
            allow_missing=allow_missing,
        )

    async def aremove(
        self, snapshot_id: str, *, expected_snapshot_id: str | None
    ) -> Path:
        return await asyncio.to_thread(
            self.remove_worktree,
            snapshot_id,
            expected_snapshot_id=expected_snapshot_id,
        )

    def restore(
        self,
        snapshot_id: str,
        *,
        expected_snapshot_id: str | None,
        allow_missing: bool = False,
    ) -> Path:
        manifest = self.get(snapshot_id)
        expected = self.get(expected_snapshot_id) if expected_snapshot_id else None
        target = Path(manifest["worktree_path"]).resolve()
        if self.protect_main and target == self.project_dir:
            raise SnapshotRestoreConflict("The main project checkout is protected")
        was_missing = not target.exists()
        if was_missing:
            if expected is not None and not allow_missing:
                raise SnapshotRestoreConflict("Worktree is missing but an expected snapshot exists")
            self._recreate_worktree(target, manifest)
        elif expected is None or self._fingerprint_path(target) != expected["fingerprint"]:
            raise SnapshotRestoreConflict("Worktree changed since the expected snapshot")
        self._git(target, "reset", "--hard", str(manifest["head"]))
        self._git(target, "clean", "-fdx")
        if manifest.get("branch"):
            self._git(target, "checkout", "-B", str(manifest["branch"]), str(manifest["head"]))
        else:
            self._git(target, "checkout", "--detach", str(manifest["head"]))
        snapshot_dir = self.root / snapshot_id
        desired = {
            relative
            for relative in manifest.get("files", [])
            if (snapshot_dir / "files" / relative).exists()
            or relative in manifest.get("links", {})
        }
        for relative in self._git_files(target, "ls-files", "-z"):
            if relative not in desired:
                candidate = target / relative
                if candidate.is_file() or candidate.is_symlink():
                    candidate.unlink()
        for relative in manifest.get("files", []):
            source = snapshot_dir / "files" / relative
            if relative in manifest.get("links", {}):
                destination = target / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                if destination.exists() or destination.is_symlink():
                    if destination.is_dir() and not destination.is_symlink():
                        shutil.rmtree(destination)
                    else:
                        destination.unlink()
                os.symlink(manifest["links"][relative], destination, target_is_directory=False)
                continue
            if not source.exists():
                continue
            destination = target / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
        index_path = self._index_path(target)
        index_backup = snapshot_dir / "index.bin"
        if index_backup.exists():
            index_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(index_backup, index_path)
        return target

    def remove_worktree(
        self, snapshot_id: str, *, expected_snapshot_id: str | None
    ) -> Path:
        manifest = self.get(snapshot_id)
        target = Path(manifest["worktree_path"]).resolve()
        if self.protect_main and target == self.project_dir:
            raise SnapshotRestoreConflict("The main project checkout is protected")
        expected = self.get(expected_snapshot_id) if expected_snapshot_id else None
        if target.exists():
            if expected is None or self._fingerprint_path(target) != expected["fingerprint"]:
                raise SnapshotRestoreConflict("Worktree changed since the expected snapshot")
            self._git(self.project_dir, "worktree", "remove", "--force", str(target))
        if manifest.get("branch"):
            self._git(
                self.project_dir,
                "branch",
                "-f",
                str(manifest["branch"]),
                str(manifest["head"]),
            )
        self._git(self.project_dir, "worktree", "prune")
        return target

    def _recreate_worktree(self, target: Path, manifest: dict[str, Any]) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        if manifest.get("branch"):
            self._git(
                self.project_dir,
                "worktree",
                "add",
                "-B",
                str(manifest["branch"]),
                str(target),
                str(manifest["head"]),
            )
        else:
            self._git(
                self.project_dir,
                "worktree",
                "add",
                "--detach",
                str(target),
                str(manifest["head"]),
            )

    def _fingerprint_path(self, path: Path) -> str:
        head = self._git_text(path, "rev-parse", "HEAD").strip()
        status = self._status(path)
        diff = self._git_bytes(path, "diff", "--binary")
        cached_diff = self._git_bytes(path, "diff", "--cached", "--binary")
        files = sorted(
            {
                relative
                for relative in (
                    self._git_files(path, "ls-files", "-z")
                    + self._git_files(path, "ls-files", "--others", "--exclude-standard", "-z")
                    + self._git_files(path, "ls-files", "--others", "--ignored", "--exclude-standard", "-z")
                )
                if not self._is_snapshot_file(path, relative)
            }
        )
        return self._fingerprint(
            head=head,
            status=status,
            diff=diff,
            cached_diff=cached_diff,
            path=path,
            files=files,
        )

    def _status(self, path: Path) -> bytes:
        raw = self._git_bytes(
            path,
            "status",
            "--porcelain=v2",
            "--branch",
            "--untracked-files=all",
            "--ignored",
        )
        try:
            relative = self.root.relative_to(path.resolve()).as_posix()
        except ValueError:
            return raw
        needle = relative.encode("utf-8")
        return b"".join(
            line for line in raw.splitlines(keepends=True) if needle not in line
        )

    def _fingerprint(
        self,
        *,
        head: str,
        status: bytes,
        diff: bytes,
        cached_diff: bytes,
        path: Path,
        files: list[str],
    ) -> str:
        digest = hashlib.sha256()
        for value in (head.encode(), status, diff, cached_diff):
            digest.update(value)
        for relative in sorted(set(files)):
            candidate = path / relative
            digest.update(relative.encode("utf-8", errors="surrogateescape"))
            if candidate.is_symlink():
                digest.update(b"L")
                digest.update(os.readlink(candidate).encode("utf-8", errors="surrogateescape"))
            elif candidate.is_file():
                digest.update(b"F")
                digest.update(candidate.read_bytes())
            else:
                digest.update(b"M")
        return digest.hexdigest()

    def _is_snapshot_file(self, path: Path, relative: str) -> bool:
        try:
            candidate = (path / relative).resolve(strict=False)
            return candidate == self.root or self.root in candidate.parents
        except (OSError, RuntimeError):
            return False

    def _index_path(self, path: Path) -> Path:
        raw = self._git_text(path, "rev-parse", "--git-path", "index").strip()
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = path / candidate
        return candidate

    @staticmethod
    def _git(path: Path, *args: str) -> None:
        run_no_window(
            ["git", *args],
            cwd=path,
            capture_output=True,
            text=True,
            check=True,
        )

    @staticmethod
    def _git_text(path: Path, *args: str) -> str:
        result = run_no_window(
            ["git", *args],
            cwd=path,
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout

    @classmethod
    def _optional_git_text(cls, path: Path, *args: str) -> str | None:
        try:
            return cls._git_text(path, *args).strip() or None
        except Exception:
            return None

    @staticmethod
    def _git_bytes(path: Path, *args: str) -> bytes:
        result = run_no_window(
            ["git", *args],
            cwd=path,
            capture_output=True,
            check=True,
        )
        return result.stdout

    @classmethod
    def _git_files(cls, path: Path, *args: str) -> list[str]:
        raw = cls._git_bytes(path, *args)
        return [os.fsdecode(item) for item in raw.split(b"\0") if item]
