"""Per-part versioning (ruling 2026-09-20: per-part + contracts).

Parts identify (backend/engine/web semver in their own files);
contracts gate (protocol + Delegation schema). Bumps go through
``scripts/bump_versions.py`` — these tests pin the reader, the
matrix shape, and the script mechanics (dry-run + real bump on tmp
copies + tag format in a tmp git repo). The build stamp (v19: which
Sweave build produced a run) is pinned here too — tmp-git-repo
commit/dirty reads, non-repo degrade, and the endpoint/CLI surfaces.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from sweave.version import (
    get_build_stamp,
    get_part_versions,
    get_version_matrix,
    parse_semver,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_part_files_are_valid_semver():
    parts = get_part_versions()
    assert set(parts) == {"backend", "engine", "web"}
    for part, version in parts.items():
        assert version is not None, f"{part} version unreadable"
        assert parse_semver(version) == version, f"{part} not semver: {version!r}"


def test_parse_semver_rejects_garbage():
    for bad in (None, "", "1.2", "v1.2.3", "1.2.3.4", "1.02.3", "latest", 123):
        assert parse_semver(bad) is None, bad
    assert parse_semver("0.1.0") == "0.1.0"
    assert parse_semver("1.0.0-rc.1") == "1.0.0-rc.1"


def test_matrix_carries_contracts():
    from sweave.engine.protocol import PROTOCOL_VERSION
    from sweave.runtime.delegation_store import SCHEMA_VERSION

    matrix = get_version_matrix()
    assert matrix["engine_protocol"] == str(PROTOCOL_VERSION)
    assert matrix["delegation_schema"] == int(SCHEMA_VERSION)


def test_version_endpoint_shape():
    import asyncio

    from sweave.web.routers.version import version_matrix

    body = asyncio.run(version_matrix())
    # EXACT set, not a superset: the A6 "nothing sensitive at the top
    # level" half of the security register row is pinned here — a new
    # top-level key must be a deliberate, reviewed addition.
    assert set(body) == {
        "backend", "engine", "web", "engine_protocol", "delegation_schema", "build",
    }


def test_cli_version_command_registered():
    from typer.testing import CliRunner

    from sweave.cli.main import app

    result = CliRunner().invoke(app, ["version"])
    assert result.exit_code == 0, result.output
    assert "backend" in result.output and "engine" in result.output


def _seed_tmp_root(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / "sweave-engine").mkdir(parents=True)
    (root / "sweave-web").mkdir(parents=True)
    (root / "pyproject.toml").write_text('[project]\nname = "sweave"\nversion = "0.1.0"\n', encoding="utf-8")
    (root / "sweave-engine" / "package.json").write_text(
        json.dumps({"name": "sweave-engine", "version": "0.1.0"}, indent=2) + "\n",
        encoding="utf-8",
    )
    (root / "sweave-web" / "package.json").write_text(
        json.dumps({"name": "sweave-web", "version": "0.1.0"}, indent=2) + "\n",
        encoding="utf-8",
    )
    return root


def _bump(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["python", str(REPO_ROOT / "scripts" / "bump_versions.py"), *args],
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_bump_dry_run_writes_nothing(tmp_path: Path):
    root = _seed_tmp_root(tmp_path)
    proc = _bump("--part", "engine", "--level", "minor", "--dry-run", "--root", str(root))
    assert proc.returncode == 0, proc.stderr
    assert "engine 0.1.0 -> 0.2.0" in proc.stdout
    assert json.loads((root / "sweave-engine" / "package.json").read_text())["version"] == "0.1.0"


def test_bump_levels_and_pyproject(tmp_path: Path):
    root = _seed_tmp_root(tmp_path)
    assert _bump("--part", "backend", "--level", "patch", "--root", str(root)).returncode == 0
    text = (root / "pyproject.toml").read_text(encoding="utf-8")
    assert 'version = "0.1.1"' in text and text.count("version") == 1
    assert _bump("--part", "web", "--level", "major", "--root", str(root)).returncode == 0
    assert json.loads((root / "sweave-web" / "package.json").read_text())["version"] == "1.0.0"


def test_bump_keeps_the_npm_lockfile_in_step(tmp_path: Path):
    """The lock carries the version twice (root + packages[""]); a bump
    that skips it leaves a stale second copy. CRLF endings survive."""
    root = _seed_tmp_root(tmp_path)
    lock = root / "sweave-web" / "package-lock.json"
    body = (
        '{\r\n  "name": "sweave-web",\r\n  "version": "0.1.0",\r\n  "lockfileVersion": 3,\r\n'
        '  "packages": {\r\n    "": {\r\n      "name": "sweave-web",\r\n'
        '      "version": "0.1.0",\r\n      "dependencies": {}\r\n    },\r\n'
        '    "node_modules/x": {\r\n      "version": "0.1.0"\r\n    }\r\n  }\r\n}\r\n'
    )
    lock.write_bytes(body.encode("utf-8"))
    assert _bump("--part", "web", "--level", "minor", "--root", str(root)).returncode == 0
    raw = lock.read_bytes().decode("utf-8")
    data = json.loads(raw)
    assert data["version"] == "0.2.0"
    assert data["packages"][""]["version"] == "0.2.0"
    assert data["packages"]["node_modules/x"]["version"] == "0.1.0"
    assert raw.count("\r\n") == body.count("\r\n")


def test_bump_tag_format_in_tmp_repo(tmp_path: Path):
    root = _seed_tmp_root(tmp_path)
    subprocess.run(["git", "init"], cwd=str(root), capture_output=True, timeout=60)
    subprocess.run(["git", "add", "-A"], cwd=str(root), capture_output=True, timeout=60)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-m", "seed"],
        cwd=str(root), capture_output=True, timeout=60,
    )
    proc = _bump("--part", "engine", "--level", "minor", "--root", str(root), "--tag")
    assert proc.returncode == 0, proc.stderr
    assert "[engine-v0.2.0]" in proc.stdout
    tags = subprocess.run(
        ["git", "tag"], cwd=str(root), capture_output=True, text=True, timeout=60
    ).stdout.split()
    assert "engine-v0.2.0" in tags


# --- v19 build stamp --------------------------------------------------------


def _seed_tmp_git_repo(tmp_path: Path) -> Path:
    """A tmp checkout the way the bump tests seed one: real part files +
    one commit, so ``get_build_stamp(root=...)`` has a tree to read."""
    root = _seed_tmp_root(tmp_path)
    subprocess.run(["git", "init"], cwd=str(root), capture_output=True, timeout=60)
    subprocess.run(["git", "add", "-A"], cwd=str(root), capture_output=True, timeout=60)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-m", "seed"],
        cwd=str(root), capture_output=True, timeout=60,
    )
    return root


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=str(root), capture_output=True, text=True, timeout=60
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def test_build_stamp_commit_matches_head_in_tmp_repo(tmp_path: Path):
    root = _seed_tmp_git_repo(tmp_path)
    stamp = get_build_stamp(root=root)
    assert set(stamp) == {"backend", "commit", "dirty"}
    assert stamp["commit"] == _git(root, "rev-parse", "--short", "HEAD")
    # A fresh clean tmp repo is not dirty.
    assert stamp["dirty"] is False
    # The stamp reads the version from the SAME root it runs git in.
    assert stamp["backend"] == "0.1.0"


def test_build_stamp_dirty_true_after_tracked_edit(tmp_path: Path):
    root = _seed_tmp_git_repo(tmp_path)
    (root / "pyproject.toml").write_text(
        '[project]\nname = "sweave"\nversion = "0.9.9"\n', encoding="utf-8"
    )
    stamp = get_build_stamp(root=root)
    assert stamp["dirty"] is True
    # The commit is still HEAD — dirty qualifies it, it never replaces it.
    assert stamp["commit"] == _git(root, "rev-parse", "--short", "HEAD")
    assert stamp["backend"] == "0.9.9"


def test_build_stamp_ignores_untracked_files(tmp_path: Path):
    """Tracked changes only: untracked files (web.log, .worktrees,
    scratch) would make "dirty" meaningless for "does this checkout
    match the stamped commit" (evidenced default, B2)."""
    root = _seed_tmp_git_repo(tmp_path)
    (root / "web.log").write_text("noise\n", encoding="utf-8")
    (root / "scratch").mkdir()
    (root / "scratch" / "junk.txt").write_text("junk\n", encoding="utf-8")
    assert get_build_stamp(root=root)["dirty"] is False


def test_build_stamp_degrades_outside_a_repo(tmp_path: Path):
    """A non-repo root (installed / site-packages run) commits None and
    dirty False — never a raise."""
    root = tmp_path / "not-a-repo"
    root.mkdir()
    (root / "pyproject.toml").write_text(
        '[project]\nname = "sweave"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    stamp = get_build_stamp(root=root)
    assert stamp["commit"] is None
    assert stamp["dirty"] is False
    assert stamp["backend"] == "0.1.0"  # version read is independent of git


def test_build_stamp_reader_reads_the_tree_each_call(tmp_path: Path):
    """``get_build_stamp`` is the READER: it answers "what does this
    checkout look like now". The stamp a process puts on its records is
    :func:`process_build_stamp` (read once, below)."""
    root = _seed_tmp_git_repo(tmp_path)
    first = get_build_stamp(root=root)
    (root / "pyproject.toml").write_text(
        '[project]\nname = "sweave"\nversion = "0.2.0"\n', encoding="utf-8"
    )
    second = get_build_stamp(root=root)
    assert first["dirty"] is False and second["dirty"] is True
    assert first != second


def test_process_stamp_is_read_once(tmp_path: Path, monkeypatch):
    """The build that produced a run is the code the process LOADED: a
    checkout edited (or moved) after the first read must not change the
    stamp the process hands out (operator review of run4, 2026-11-30)."""
    import sweave.version as v

    root = _seed_tmp_git_repo(tmp_path)
    monkeypatch.setattr(v, "_repo_root", lambda: root)
    monkeypatch.setattr(v, "_PROCESS_STAMP", None)
    seed = _git(root, "rev-parse", "--short", "HEAD")
    first = v.process_build_stamp()
    assert first["commit"] == seed and first["dirty"] is False
    (root / "pyproject.toml").write_text(
        '[project]\nname = "sweave"\nversion = "0.2.0"\n', encoding="utf-8"
    )
    assert v.process_build_stamp() == first  # edited: still the loaded build
    _git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qam", "moved")
    assert _git(root, "rev-parse", "--short", "HEAD") != seed
    assert v.process_build_stamp() == first  # moved: still the loaded build


def test_records_traces_and_endpoint_carry_the_process_stamp(tmp_path: Path, monkeypatch):
    """Every surface that says which build produced a run reads the ONE
    process stamp — no surface re-reads the tree (and none runs git)."""
    import asyncio

    import sweave.version as v
    from sweave.runtime.delegation_store import Delegation
    from sweave.runtime.trace_log import TraceLog, read_trace
    from sweave.web.routers.version import version_matrix

    pinned = {"backend": "9.9.9", "commit": "pinned1", "dirty": False}
    monkeypatch.setattr(v, "_PROCESS_STAMP", pinned)

    rec = Delegation(agent="backend", task="x")
    assert rec.build_stamp == pinned
    rec.build_stamp["commit"] = "mutated"  # a record's copy is its own
    assert v.process_build_stamp() == pinned

    assert asyncio.run(version_matrix())["build"] == pinned

    log = TraceLog("d-pinned", base_dir=tmp_path)
    log.append("status_changed", {"status": "queued"})
    log.close()
    stamp = read_trace("d-pinned", base_dir=tmp_path)[0]
    assert (stamp["backend"], stamp["commit"], stamp["dirty"]) == ("9.9.9", "pinned1", False)


def test_version_endpoint_body_gains_a_build_key():
    import asyncio

    from sweave.web.routers.version import version_matrix

    body = asyncio.run(version_matrix())
    assert set(body["build"]) == {"backend", "commit", "dirty"}
    assert isinstance(body["build"]["dirty"], bool)
    # The running repo IS a repo: the endpoint names its own commit.
    assert body["build"]["commit"] == _git(REPO_ROOT, "rev-parse", "--short", "HEAD")


def test_cli_version_output_contains_the_commit():
    from typer.testing import CliRunner

    from sweave.cli.main import app

    result = CliRunner().invoke(app, ["version"])
    assert result.exit_code == 0, result.output
    assert _git(REPO_ROOT, "rev-parse", "--short", "HEAD") in result.output
    assert "build" in result.output
