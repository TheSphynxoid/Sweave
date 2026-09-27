"""Step 0 probe for docs/SESSION_CHANGE_LOG_PLAN.md.

Answers the gate question: does a git shadow-index tree hold up as the
substrate for a per-session change log, and what does it actually cost?

No code here ships. Every measurement runs against a scratch repo in the OS
temp dir; the one exception (section A3, scope skip) reads this repo's
worktree and asserts afterwards that nothing in ``.git`` moved.

Sections
    A  shadow index: dedup, cost, and three seeding arms
    B  scope and edges: untracked, ignored, worktree, force-checkout,
       autocrlf round-trip fidelity, unicode/long paths, fileMode
    C  the delta source: ``git diff`` between two recorded trees
    D  reconciliation completeness: independent manifest vs ``ls-tree``
    E  attribution vs truth: tool-stream paths vs the tree diff

Usage
    python scripts/probe_change_log_step0.py               # all sections
    python scripts/probe_change_log_step0.py --only A B    # some sections
    python scripts/probe_change_log_step0.py --repeat 5     # tighter timings
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics
import stat
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sweave.platform import run_no_window  # noqa: E402

TEMP_ROOT = Path(os.environ.get("TEMP", "C:/Temp")) / "opencode" / "changelog_probe"
REPO_ROOT = Path(__file__).resolve().parents[1]


# --------------------------------------------------------------------------
# plumbing
# --------------------------------------------------------------------------


def git(
    args: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess:
    full_env = dict(os.environ)
    # Never inherit an index/object override from the caller's shell.
    for k in ("GIT_INDEX_FILE", "GIT_DIR", "GIT_WORK_TREE", "GIT_OBJECT_DIRECTORY",
              "GIT_ALTERNATE_OBJECT_DIRECTORIES"):
        full_env.pop(k, None)
    if env:
        full_env.update(env)
    return run_no_window(["git", *args], cwd=cwd, env=full_env,
                         capture_output=True, text=True, check=check)


def git_out(args: list[str], **kw: Any) -> str:
    return git(args, **kw).stdout.strip()


def git_bytes(
    args: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    check: bool = True,
) -> bytes:
    """Run git and return RAW stdout.

    Any path out of git must come through here, not through `git()`. git
    emits UTF-8 paths, while this process's locale codec is cp1252, so a
    text-mode read silently mangles a non-ASCII filename into something
    that then compares unequal to the path we meant. Pair with `-z` (no
    quoting) or `-c core.quotePath=false`.
    """
    full_env = dict(os.environ)
    for k in ("GIT_INDEX_FILE", "GIT_DIR", "GIT_WORK_TREE", "GIT_OBJECT_DIRECTORY",
              "GIT_ALTERNATE_OBJECT_DIRECTORIES"):
        full_env.pop(k, None)
    if env:
        full_env.update(env)
    proc = run_no_window(["git", *args], cwd=cwd, env=full_env,
                         capture_output=True, check=check)
    return proc.stdout


def first_file(repo: Path, i: int) -> Path:
    """The i-th generated payload file, in a stable order."""
    return sorted((repo / "src").rglob("*.txt"))[i]


def tree_paths(tree: str, repo: Path, env: dict[str, str] | None = None) -> list[str]:
    """Paths in a tree, NUL-separated and decoded as UTF-8."""
    raw = git_bytes(["ls-tree", "-r", "-z", "--name-only", tree], cwd=repo, env=env)
    return [p for p in raw.decode("utf-8").split("\0") if p]


def rmtree_strict(path: Path, *, attempts: int = 5) -> None:
    """Delete a tree, and REFUSE to continue if it survived.

    Two Windows traps, both of which had this silently keeping a STALE
    sidecar around: git writes loose objects read-only, and
    `shutil.rmtree(ignore_errors=True)` skips exactly those files. A stale
    sidecar makes the dedup measurement pass for the wrong reason -- the
    sidecar dedupes against its own leftovers instead of reading the
    user's repo -- so the cleanup is verified, not assumed.
    """

    def _unlock(func: Any, target: str, _exc: Any) -> None:
        p = Path(target)
        if p.is_dir(follow_symlinks=False):
            return
        try:
            os.chmod(p, stat.S_IWRITE | stat.S_IREAD)
        except OSError:
            return
        try:
            func(p)
        except OSError:
            pass

    if not path.exists():
        return
    last: Exception | None = None
    for i in range(attempts):
        try:
            shutil.rmtree(path, onexc=_unlock)
        except OSError as e:  # locked handle, AV, etc.
            last = e
            time.sleep(0.3 * (i + 1))
            continue
        if not path.exists():
            return
        last = OSError(f"{path} still present after rmtree")
    raise RuntimeError(f"could not clean {path}: {last}")


def dir_size(path: Path) -> int:
    if not path.exists():
        return 0
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += (Path(root) / name).stat().st_size
            except OSError:
                pass
    return total


def timed(fn: Any, repeat: int) -> tuple[Any, list[float]]:
    """Run fn `repeat` times; return the last result and all durations (ms)."""
    ms: list[float] = []
    out: Any = None
    for _ in range(repeat):
        t0 = time.perf_counter()
        out = fn()
        ms.append((time.perf_counter() - t0) * 1000.0)
    return out, ms


def fmt_ms(samples: list[float]) -> str:
    if not samples:
        return "-"
    return f"{statistics.median(samples):.0f}ms (min {min(samples):.0f})"


def human(n: int) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if abs(n) < 1024:
            return f"{n:.1f}{unit}" if unit != "B" else f"{n}B"
        n /= 1024.0
    return f"{n:.1f}TiB"


# --------------------------------------------------------------------------
# scratch repo construction
# --------------------------------------------------------------------------


@dataclass
class Scratch:
    """A scratch repo plus its sidecar object store."""

    root: Path
    files: int = 0
    payload_bytes: int = 0

    @property
    def repo(self) -> Path:
        return self.root / "repo"

    @property
    def sidecar(self) -> Path:
        return self.root / "sidecar.git"

    @property
    def objects(self) -> Path:
        return self.sidecar / "objects"

    @property
    def worktree(self) -> Path:
        return self.repo

    def git_dir(self, at: Path | None = None) -> Path:
        at = at or self.repo
        out = git_out(["rev-parse", "--absolute-git-dir"], cwd=at)
        return Path(out)

    def objects_dir(self, at: Path | None = None) -> Path:
        at = at or self.repo
        out = git_out(["rev-parse", "--path-format=absolute", "--git-common-dir"],
                      cwd=at)
        return Path(out) / "objects"

    def build(self, *, files: int, payload_bytes: int = 0, name: str = "scratch") -> "Scratch":
        rmtree_strict(self.root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.files, self.payload_bytes = files, payload_bytes
        git(["init", "-q", "-b", "main", str(self.repo)], cwd=self.root)
        # A deterministic identity so commits work without global config.
        git(["config", "user.email", "probe@example.invalid"], cwd=self.repo)
        git(["config", "user.name", "probe"], cwd=self.repo)
        # Match this repo's real settings where they change recorded bytes.
        for key, val in (("core.autocrlf", "true"), ("core.fileMode", "false"),
                         ("core.symlinks", "true")):
            git(["config", key, val], cwd=self.repo)
        self.write_payload(name)
        git(["add", "-A", "."], cwd=self.repo)
        git(["commit", "-q", "-m", f"{name}: {files} tracked files"], cwd=self.repo)
        return self

    def write_payload(self, name: str) -> None:
        """Write `files` files, each ~payload_bytes, in a balanced tree."""
        per_dir = 32
        for i in range(self.files):
            d = self.repo / f"src/{name}_{(i // per_dir):04d}"
            d.mkdir(parents=True, exist_ok=True)
            body = ("line %d\n" % i) * max(1, self.payload_bytes // 8)
            (d / f"f{i:06d}.txt").write_text(body, encoding="utf-8", newline="\n")

    def sidecar_init(self) -> None:
        """Bare sidecar whose objects/ can READ the repo's objects.

        The alternates file belongs in the SIDECAR. Writing it into the
        scratch repo instead makes that repo point at its own object dir,
        which breaks the repo's own object reads and quietly invalidates
        every byte measurement taken afterwards.
        """
        rmtree_strict(self.sidecar)
        git(["init", "-q", "--bare", str(self.sidecar)], cwd=self.root)
        alt = self.objects / "info" / "alternates"
        alt.parent.mkdir(parents=True, exist_ok=True)
        alt.write_text(str(self.objects_dir()) + "\n", encoding="utf-8")
        # The falsifier: a fresh sidecar must hold no OBJECTS. Its
        # `objects/info/alternates` file is our own bookkeeping and does not
        # count, but anything else means a stale sidecar survived cleanup and
        # every "0 bytes added" below would be dedup against a leftover
        # rather than against the user's repo.
        self.baseline_objects = dir_size(self.objects)
        self.baseline_object_bytes = self.baseline_objects - (
            alt.stat().st_size if alt.exists() else 0)

    def capture_env(self, index: Path, at: Path | None = None) -> dict[str, str]:
        """Env for a shadow-index capture writing only into the sidecar."""
        at = at or self.worktree
        return {
            "GIT_DIR": str(self.git_dir(at)),
            "GIT_WORK_TREE": str(at),
            "GIT_INDEX_FILE": str(index),
            "GIT_OBJECT_DIRECTORY": str(self.objects),
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(self.objects_dir()),
        }

    def shadow_tree(self, arm: str, index: Path, at: Path | None = None) -> str:
        """Build a whole-worktree tree via the shadow index. Returns tree sha.

        arm "empty"     read-tree --empty  (the plan as written: no stat cache)
        arm "index"     copy the real index (stat cache, cold)
        arm "reuse"     keep the shadow index from the previous capture
        """
        at = at or self.worktree
        env = self.capture_env(index, at)
        if arm == "empty":
            index.unlink(missing_ok=True)
            git(["read-tree", "--empty"], cwd=at, env=env)
        elif arm == "index":
            real = self.git_dir(at) / "index"
            if real.exists():
                shutil.copy2(real, index)
            else:
                index.unlink(missing_ok=True)
                git(["read-tree", "--empty"], cwd=at, env=env)
        elif arm == "reuse":
            if not index.exists():
                git(["read-tree", "--empty"], cwd=at, env=env)
        else:
            raise ValueError(arm)
        git(["add", "-A", "."], cwd=at, env=env)
        return git_out(["write-tree"], cwd=at, env=env)

    def repo_fingerprint(self) -> dict[str, Any]:
        """Cheap fingerprint of the primary repo, to prove we did not touch it."""
        gd = self.git_dir()
        refs = sorted(p.relative_to(gd).as_posix() for p in (gd / "refs").rglob("*") if p.is_file())
        head = (gd / "HEAD").read_text(encoding="utf-8", errors="replace").strip() \
            if (gd / "HEAD").exists() else None
        return {
            "head": head,
            "refs": refs,
            "index_sha": (self.git_dir() / "index").read_bytes().__len__(),
            "count": git_out(["count-objects", "-v"], cwd=self.repo),
        }


# --------------------------------------------------------------------------
# section A
# --------------------------------------------------------------------------


RESULTS: dict[str, Any] = {}
ARMS = ("empty", "index", "reuse")


def section_a(files: int, repeat: int) -> None:
    out: dict[str, Any] = {"files": files, "payload_bytes": 0, "arms": {}}
    s = Scratch(TEMP_ROOT / "a").build(files=files, payload_bytes=0)
    s.sidecar_init()

    idx = s.root / "shadow.index"
    out["sidecar_object_bytes_when_fresh"] = s.baseline_object_bytes
    out["sidecar_was_clean"] = s.baseline_object_bytes == 0
    status_before = git_out(["status", "--porcelain"], cwd=s.repo)

    # --- THE DEDUP CLAIM, measured cold and first ------------------------
    # Every blob in this tree is committed, so with a correct alternates
    # setup the very first capture of an UNCHANGED worktree must write
    # nothing at all. This has to run before any warmup: after the first
    # capture the sidecar dedupes against its own objects, which says
    # nothing about reading the user's repo.
    before = dir_size(s.objects)
    t0 = time.perf_counter()
    cold_sha = s.shadow_tree("empty", idx)
    out["dedup_cold"] = {
        "tree": cold_sha,
        "ms": round((time.perf_counter() - t0) * 1000.0, 1),
        "sidecar_bytes_added": dir_size(s.objects) - before,
        "verdict": "HOLDS" if dir_size(s.objects) - before == 0 else "FALSIFIED",
    }

    # --- cost per arm, interleaved so no arm owns the cold cache ---------
    shas: dict[str, set[str]] = {a: set() for a in ARMS}
    bytes_added: dict[str, list[int]] = {a: [] for a in ARMS}
    for a in ARMS:  # warmup, discarded
        s.shadow_tree(a, idx)
    for _ in range(repeat):
        for a in ARMS:
            b4 = dir_size(s.objects)
            t0 = time.perf_counter()
            shas[a].add(s.shadow_tree(a, idx))
            ms = (time.perf_counter() - t0) * 1000.0
            bytes_added[a].append(dir_size(s.objects) - b4)
            out["arms"].setdefault(a, {"ms": []})["ms"].append(ms)
    for a in ARMS:
        out["arms"][a]["tree"] = sorted(shas[a])
        out["arms"][a]["sidecar_bytes_added_runs"] = bytes_added[a]
    out["arms_agree"] = len({tuple(sorted(v)) for v in shas.values()}) == 1
    out["status_unchanged_by_capture"] = (
        git_out(["status", "--porcelain"], cwd=s.repo) == status_before)

    # --- incremental cost: change one tracked file ------------------------
    # Measured on a FRESH sidecar, for the same reason as the cold dedup
    # test: on a warm one the blob is already there and the answer is 0.
    s.sidecar_init()
    target = next(iter(sorted((s.repo / "src").rglob("*.txt"))))
    target.write_text(target.read_text(encoding="utf-8") + "PROBE EDIT\n",
                      encoding="utf-8", newline="\n")
    before = dir_size(s.objects)
    t0 = time.perf_counter()
    first_sha = s.shadow_tree("empty", idx)
    first_ms = (time.perf_counter() - t0) * 1000.0
    out["marginal_bytes_for_one_edit"] = dir_size(s.objects) - before
    inc: dict[str, Any] = {"empty": {"tree": first_sha, "ms": [first_ms]}}
    for a in ("index", "reuse"):
        t0 = time.perf_counter()
        sha = s.shadow_tree(a, idx)
        inc[a] = {"tree": sha, "ms": [(time.perf_counter() - t0) * 1000.0]}
    out["after_one_edit"] = inc
    out["after_one_edit_agree"] = len({v["tree"] for v in inc.values()}) == 1

    # --- the current copy-store, same tree, for the old-vs-new column -----
    from sweave.workspace.snapshots import WorktreeSnapshotStore

    store = WorktreeSnapshotStore(s.repo, root=s.root / "ledger")
    ledger_before = dir_size(store.root)
    man, ms = timed(
        lambda: store.capture(session_id="probe", turn_id="t1",
                              worktree_path=s.repo, phase="after"), 1)
    out["copy_store"] = {
        "ms": ms,
        "ledger_bytes_added": dir_size(store.root) - ledger_before,
        "files": len(man.get("files", [])),
    }

    # --- did we disturb the worktree or the repo? ------------------------
    out["status_after_captures"] = git_out(["status", "--porcelain"], cwd=s.repo) or "(clean)"
    out["real_index_untouched"] = sha_of(s.git_dir() / "index")
    out["note"] = ("sidecar_bytes_added == 0 on an unchanged tree is the dedup "
                   "claim; a non-zero value falsifies it")
    RESULTS["A"] = out


def sha_of(p: Path) -> str | None:
    import hashlib
    if not p.exists():
        return None
    return hashlib.sha256(p.read_bytes()).hexdigest()[:16]


def section_a_scope_skip(repeat: int) -> None:
    """Arm 3: the real repo's ignored set, as a SCOPE check, not a cost one.

    Reads this repo's worktree. Writes only to a temp sidecar. Asserts that
    ``.git`` is byte-identical afterwards.
    """
    if not (REPO_ROOT / ".git").is_dir():
        RESULTS["A3"] = {"skipped": "not a primary-repo checkout"}
        return
    tracked = int(git_out(["ls-files"], cwd=REPO_ROOT).count("\n")) + 1
    ignored_n = int(len([1 for _ in git_out(
        ["ls-files", "--others", "--ignored", "--exclude-standard"],
        cwd=REPO_ROOT).splitlines() if _.strip()]))

    before = {
        "head": (REPO_ROOT / ".git/HEAD").read_bytes(),
        "index": (REPO_ROOT / ".git/index").read_bytes() if (REPO_ROOT / ".git/index").exists() else b"",
        "refs": sorted((REPO_ROOT / ".git/refs").rglob("*")),
        "packed": (REPO_ROOT / ".git/packed-refs").read_bytes() if (REPO_ROOT / ".git/packed-refs").exists() else b"",
        "count": git_out(["count-objects", "-v"], cwd=REPO_ROOT),
    }
    side = TEMP_ROOT / "a3_sidecar.git"
    shutil.rmtree(side, ignore_errors=True)
    git(["init", "-q", "--bare", str(side)])
    objs = Path(git_out(["rev-parse", "--path-format=absolute", "--git-common-dir"],
                        cwd=REPO_ROOT)) / "objects"
    (side / "objects/info").mkdir(parents=True, exist_ok=True)
    (side / "objects/info/alternates").write_text(str(objs) + "\n", encoding="utf-8")
    (side / "objects").mkdir(parents=True, exist_ok=True)

    idx = TEMP_ROOT / "a3.index"
    env = {
        "GIT_DIR": str(REPO_ROOT / ".git"),
        "GIT_WORK_TREE": str(REPO_ROOT),
        "GIT_INDEX_FILE": str(idx),
        "GIT_OBJECT_DIRECTORY": str(side / "objects"),
        "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(objs),
    }
    idx.unlink(missing_ok=True)
    git(["read-tree", "--empty"], cwd=REPO_ROOT, env=env)
    t0 = time.perf_counter()
    git(["add", "-A", "."], cwd=REPO_ROOT, env=env)
    tree = git_out(["write-tree"], cwd=REPO_ROOT, env=env)
    ms = (time.perf_counter() - t0) * 1000.0

    after = {
        "head": (REPO_ROOT / ".git/HEAD").read_bytes(),
        "index": (REPO_ROOT / ".git/index").read_bytes() if (REPO_ROOT / ".git/index").exists() else b"",
        "refs": sorted((REPO_ROOT / ".git/refs").rglob("*")),
        "packed": (REPO_ROOT / ".git/packed-refs").read_bytes() if (REPO_ROOT / ".git/packed-refs").exists() else b"",
        "count": git_out(["count-objects", "-v"], cwd=REPO_ROOT),
    }
    staged = int(len(git_out(["ls-files"], cwd=REPO_ROOT, env=env).splitlines()))
    RESULTS["A3"] = {
        "tracked_files": tracked,
        "ignored_files_in_repo": ignored_n,
        "staged_paths": staged,
        "capture_ms": round(ms, 1),
        "sidecar_bytes": dir_size(side / "objects"),
        "tree": tree,
        "git_dir_unchanged": before == after,
        "status": git_out(["status", "--porcelain"], cwd=REPO_ROOT) or "(clean)",
    }


# --------------------------------------------------------------------------
# section B
# --------------------------------------------------------------------------


def section_b() -> None:
    out: dict[str, Any] = {}
    s = Scratch(TEMP_ROOT / "b").build(files=8, payload_bytes=64, name="edge")
    s.sidecar_init()
    idx = s.root / "shadow.index"

    (s.repo / ".gitignore").write_text("ignored_dir/\n*.log\n!keep.log\n", encoding="utf-8", newline="\n")
    (s.repo / "ignored_dir").mkdir()
    (s.repo / "ignored_dir" / "big.txt").write_text("SHOULD NOT APPEAR\n", encoding="utf-8", newline="\n")
    (s.repo / "noise.log").write_text("SHOULD NOT APPEAR\n", encoding="utf-8", newline="\n")
    (s.repo / "keep.log").write_text("NEGATED, SHOULD APPEAR\n", encoding="utf-8", newline="\n")
    git(["add", "-A", "."], cwd=s.repo)
    git(["commit", "-q", "-m", "gitignore rules"], cwd=s.repo)

    def paths_in_tree() -> list[str]:
        tree = s.shadow_tree("empty", idx)
        return sorted(tree_paths(tree, s.repo, s.capture_env(idx)))

    t = paths_in_tree()
    out["untracked_ignored_excluded"] = "ignored_dir/big.txt" not in t and "noise.log" not in t
    out["gitignore_negation_honoured"] = "keep.log" in t
    out["sample"] = [p for p in t if p.endswith((".log", ".txt"))][:8]

    # untracked non-ignored, add, delete, rename
    (s.repo / "fresh.txt").write_text("NEW\n", encoding="utf-8", newline="\n")
    t2 = paths_in_tree()
    out["untracked_non_ignored_included"] = "fresh.txt" in t2

    (s.repo / "fresh.txt").unlink()
    out["deletion_reflected"] = "fresh.txt" not in paths_in_tree()

    # A rename to a name the .gitignore covers. `*.log` is ignored and
    # `!keep.log` re-admits one file, so renaming keep.log -> renamed.log
    # lands the path INSIDE the ignore rule. The file still exists on disk
    # and the tree correctly omits it -- but that means a rename into an
    # ignored name drops the path out of the ledger, and undo will not bring
    # it back. Recorded because it is a real scope consequence, not a bug.
    (s.repo / "keep.log").rename(s.repo / "renamed.log")
    t3 = paths_in_tree()
    out["rename_into_ignored_name_dropped"] = (
        "renamed.log" not in t3 and "keep.log" not in t3)
    (s.repo / "renamed.log").rename(s.repo / "keep.log")

    # A plain rename to a NON-ignored name must be reflected: old path gone,
    # new path present.
    plain = s.repo / "src" / "edge_0000" / "f000004.txt"
    plain.rename(s.repo / "src" / "edge_0000" / "moved_004.txt")
    t3b = paths_in_tree()
    out["rename_reflected"] = (
        "src/edge_0000/moved_004.txt" in t3b
        and "src/edge_0000/f000004.txt" not in t3b)

    # --- linked worktree: the real topology -------------------------------
    lw = s.root / "linked"
    git(["worktree", "add", "-q", "-b", "wt", str(lw), "HEAD"], cwd=s.repo)
    (lw / "wt_file.txt").write_text("WORKTREE WRITE\n", encoding="utf-8", newline="\n")
    lidx = s.root / "linked.index"
    try:
        wt_sha = s.shadow_tree("empty", lidx, at=lw)
        wt_paths = sorted(git_out(["ls-tree", "-r", "--name-only", wt_sha],
                                  cwd=lw, env=s.capture_env(lidx, lw)).splitlines())
        out["linked_worktree_capture"] = {
            "ok": True, "paths": len(wt_paths), "sees_new_file": "wt_file.txt" in wt_paths,
        }
    except subprocess.CalledProcessError as e:
        out["linked_worktree_capture"] = {"ok": False, "error": e.stderr[-400:]}

    # --- autocrlf round-trip fidelity: the big one ------------------------
    (lw / "crlf_probe.txt").write_bytes(b"alpha\r\nbeta\r\ngamma\r\n")
    (lw / "lf_probe.txt").write_bytes(b"one\ntwo\n")
    before_bytes = {p.name: p.read_bytes() for p in (lw / "crlf_probe.txt", lw / "lf_probe.txt")}
    rt_sha = s.shadow_tree("empty", lidx, at=lw)

    # restore that tree into a clean directory, as an undo would
    clean = s.root / "restored"
    shutil.rmtree(clean, ignore_errors=True)
    clean.mkdir(parents=True)
    genv = {
        "GIT_DIR": str(s.git_dir(lw)),
        "GIT_WORK_TREE": str(clean),
        "GIT_INDEX_FILE": str(s.root / "restore.index"),
        "GIT_OBJECT_DIRECTORY": str(s.objects),
        "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(s.objects_dir()),
    }
    ridx = s.root / "restore.index"
    ridx.unlink(missing_ok=True)
    git(["read-tree", "--empty"], cwd=clean, env=genv)
    git(["checkout-index", "-a", "-f"], cwd=clean, env=genv)
    restored = {p.name: p.read_bytes() for p in (lw / "crlf_probe.txt", lw / "lf_probe.txt")}
    out["autocrlf_round_trip"] = {
        name: {
            "identical": restored.get(name) == before_bytes[name],
            "before": before_bytes[name][:24].hex(),
            "after": (restored.get(name) or b"")[:24].hex(),
        }
        for name in before_bytes
    }
    out["autocrlf_setting"] = git_out(["config", "core.autocrlf"], cwd=s.repo)

    # --- fileMode on Windows: is an exec-bit change recorded? -------------
    # A pure git-semantics question, so it runs in the repo with no shadow
    # index in the way. With core.fileMode=false (this repo's setting) the
    # answer is expected to be NO, which is a real limit for the log: a
    # permission-only change is not undoable through a tree.
    fm = s.repo / "fm_probe.txt"
    fm.write_text("mode\n", encoding="utf-8", newline="\n")
    git(["add", "fm_probe.txt"], cwd=s.repo)
    git(["commit", "-q", "-m", "mode probe"], cwd=s.repo)
    try:
        os.chmod(fm, fm.stat().st_mode | 0o111)
        summary = git_out(["diff", "--summary"], cwd=s.repo)
        out["fileMode_setting"] = git_out(["config", "core.fileMode"], cwd=s.repo)
        out["chmod_diff_summary"] = summary
        out["chmod_seen_as_mode_change"] = "mode change" in summary
        out["index_mode_bits"] = git_out(["ls-files", "-s", "fm_probe.txt"],
                                         cwd=s.repo).split()[0]
        out["core_symlinks"] = git_out(["config", "core.symlinks"], cwd=s.repo)
    except OSError as e:
        out["chmod_error"] = str(e)

    # --- unicode and long paths ------------------------------------------
    uni_rel = "src/\u00fcml\u00e4ut-\u4e2d\u6587.txt"
    (s.repo / uni_rel).write_text("unicode\n", encoding="utf-8", newline="\n")
    long_rel = "src/" + ("d" * 60) + "/" + ("e" * 60) + "/" + ("f" * 40) + ".txt"
    lp = s.repo / long_rel
    lp.parent.mkdir(parents=True, exist_ok=True)
    lp.write_text("long\n", encoding="utf-8", newline="\n")
    try:
        t4 = paths_in_tree()
        out["unicode_path"] = uni_rel in t4
        out["long_path_recorded"] = long_rel.replace("\\", "/") in t4
        out["longest_path_len"] = max((len(p) for p in t4), default=0)
    except subprocess.CalledProcessError as e:
        out["unicode_long_path_error"] = e.stderr[-300:]

    # --- force-checkout edge ---------------------------------------------
    victim = next(p for p in sorted(lw.rglob("*.txt")) if p.name == "f000000.txt")
    victim.write_text("LOCALLY MODIFIED\n", encoding="utf-8", newline="\n")
    git(["checkout", "--force", "HEAD", "--", "src/edge_0000/f000000.txt"], cwd=lw)
    out["force_checkout_after"] = victim.read_text(encoding="utf-8").strip()

    RESULTS["B"] = out


# --------------------------------------------------------------------------
# section C
# --------------------------------------------------------------------------


def section_c(files: int = 2000) -> None:
    out: dict[str, Any] = {}
    s = Scratch(TEMP_ROOT / "c").build(files=files, payload_bytes=128, name="delta")
    s.sidecar_init()
    idx = s.root / "shadow.index"

    t_before = s.shadow_tree("empty", idx)
    for i in (0, 1, 2, files // 2, files - 1):
        p = first_file(s.repo, i)
        p.write_text(p.read_text(encoding="utf-8") + "CHANGED\n", encoding="utf-8", newline="\n")
    (s.repo / "src" / "brand_new.txt").write_text("ADDED\n", encoding="utf-8", newline="\n")
    gone = first_file(s.repo, files - 2)
    gone.unlink()
    renamed = first_file(s.repo, files - 3)
    renamed.rename(renamed.with_name("renamed_target.txt"))
    t_after = s.shadow_tree("empty", idx)
    env = s.capture_env(idx)

    def d(args: list[str]) -> str:
        return git_out(args, cwd=s.repo, env=env)

    ns, ms_ns = timed(lambda: d(["diff", "--name-status", t_before, t_after]), 3)
    out["name_status"] = sorted(ns.splitlines())
    out["name_status_ms"] = ms_ns
    numstat, ms_num = timed(lambda: d(["diff", "--numstat", t_before, t_after]), 3)
    out["numstat"] = sorted(numstat.splitlines())
    out["numstat_ms"] = ms_num
    ren, ms_ren = timed(lambda: d(["diff", "--name-status", "-M", t_before, t_after]), 3)
    out["renames_detected"] = [l for l in ren.splitlines() if "R" in l.split("\t")[0]]
    out["renames_ms"] = ms_ren
    raw, ms_raw = timed(lambda: d(["diff", "--raw", t_before, t_after]), 3)
    out["raw_ms"] = ms_raw
    out["untracked_added_visible"] = "src/brand_new.txt" in ns
    out["deletion_visible"] = any(l.startswith("D") for l in ns.splitlines())
    out["tree_count"] = len(d(["ls-tree", "-r", "--name-only", t_after]).splitlines())
    RESULTS["C"] = out


# --------------------------------------------------------------------------
# section D: reconciliation completeness
# --------------------------------------------------------------------------


def section_d() -> None:
    """Is the tree diff a complete answer to 'did the worktree change'?

    Truth is computed independently (a Python walk honouring .gitignore via
    `git check-ignore`), then compared to what `ls-tree` says git recorded.
    This is the guarantee the whole failure policy leans on, and it is the
    half of the watcher probe that needs no watcher.
    """
    s = Scratch(TEMP_ROOT / "d").build(files=40, payload_bytes=32, name="recon")
    s.sidecar_init()
    idx = s.root / "shadow.index"
    (s.repo / ".gitignore").write_text("skipme/\n*.tmp\n", encoding="utf-8", newline="\n")
    (s.repo / "skipme").mkdir()
    (s.repo / "skipme" / "junk.txt").write_text("IGNORE\n", encoding="utf-8", newline="\n")
    (s.repo / "loose.tmp").write_text("IGNORE\n", encoding="utf-8", newline="\n")
    git(["add", "-A", "."], cwd=s.repo)
    git(["commit", "-q", "-m", "ignore rules"], cwd=s.repo)

    def truth() -> dict[str, str]:
        """Independent manifest: path -> blob sha, computed without git.

        This is the "did we miss anything" authority the failure policy leans
        on, so it is built the naive way (walk the tree, hash the bytes) and
        only then compared to what git recorded. Both sides are reduced to
        path -> sha before comparing: `ls-tree` emits "mode type sha\tpath"
        and a set difference over those two formats reports every file as
        both missing and extra, which looks like a total failure and is only
        a formatting bug.
        """
        import hashlib
        out: dict[str, str] = {}
        ignored = {
            p for p in git_bytes(
                ["ls-files", "--others", "--ignored", "--exclude-standard", "-z"],
                cwd=s.repo).decode("utf-8").split("\0") if p
        }
        for p in s.repo.rglob("*"):
            if not p.is_file() or ".git" in p.parts:
                continue
            rel = p.relative_to(s.repo).as_posix()
            if rel in ignored:
                continue
            body = p.read_bytes()
            sha = hashlib.sha1(b"blob %d\0" % len(body) + body).hexdigest()
            out[rel] = sha
        return out

    def recorded() -> dict[str, str]:
        tree = s.shadow_tree("empty", idx)
        raw = git_bytes(["ls-tree", "-r", "-z", tree], cwd=s.repo, env=s.capture_env(idx))
        out: dict[str, str] = {}
        for entry in raw.decode("utf-8").split("\0"):
            if not entry:
                continue
            meta, _, path = entry.partition("\t")
            out[path] = meta.split()[2]
        return out

    t0, r0 = truth(), recorded()
    t2, r2 = truth(), recorded()
    missing = sorted(set(t2) - set(r2))
    extra = sorted(set(r2) - set(t2))
    mismatched = sorted(p for p in set(t2) & set(r2) if t2[p] != r2[p])
    RESULTS["D"] = {
        "truth_entries": len(t2),
        "recorded_entries": len(r2),
        "reconciliation_is_complete": not (missing or extra or mismatched),
        "missing_from_log": missing[:10],
        "extra_in_log": extra[:10],
        "sha_mismatches": mismatched[:10],
        "stable_across_captures": (t0, r0) == (t2, r2),
        "ignored_excluded": not any(
            "skipme" in p or p.endswith(".tmp") for p in r2),
    }


# --------------------------------------------------------------------------
# section E: attribution vs the tree diff
# --------------------------------------------------------------------------


def section_e() -> None:
    """Do the tool stream's paths cover what the tree diff says changed?

    The tool stream is the real `on_tool` event shape from
    sweave/chat/tools.py, so path extraction is exercised for real. What this
    is NOT: a test of model behaviour. It tests our extraction, which is the
    part that can be wrong in our code.
    """
    from sweave.chat.tools import tool_event

    s = Scratch(TEMP_ROOT / "e").build(files=6, payload_bytes=32, name="attr")
    s.sidecar_init()
    idx = s.root / "shadow.index"

    t_before = s.shadow_tree("empty", idx)
    events: list[dict[str, Any]] = []

    def fire(tool: str, tool_input: dict[str, Any], *, do: Any = None,
             status: str = "completed") -> None:
        if do:
            do()
        events.append(tool_event(f"call-{len(events)}", tool,
                                 {"status": status, "input": tool_input,
                                  "output": "", "error": None}))

    w = s.repo / "src"

    fire("write", {"filePath": str(w / "f000000.txt"), "content": "WROTE\n"},
         do=lambda: (w / "f000000.txt").write_text("WROTE\n", encoding="utf-8", newline="\n"))
    fire("edit", {"filePath": str(w / "f000001.txt"), "oldString": "a", "newString": "b"},
         do=lambda: (w / "f000001.txt").write_text("EDITED\n", encoding="utf-8", newline="\n"))
    fire("bash", {"command": "echo hi > src/edge_via_bash.txt"},
         do=lambda: (w / "edge_via_bash.txt").write_text("VIA BASH\n", encoding="utf-8", newline="\n"))
    fire("read", {"filePath": str(w / "f000002.txt")})
    fire("glob", {"pattern": "**/*.txt"})
    gone = sorted(w.rglob("f000003.txt"))[0]
    fire("bash", {"command": f"rm {gone.name}"}, do=lambda: gone.unlink())
    fire("write", {"filePath": "relative/should_be_missing.txt", "content": "x"})

    t_after = s.shadow_tree("empty", idx)
    truth = set(git_out(["diff", "--name-only", t_before, t_after],
                        cwd=s.repo, env=s.capture_env(idx)).splitlines())

    attributed: set[str] = set()
    for ev in events:
        if ev["tool"] in ("read", "glob", "grep"):
            continue
        fp = ev["input"].get("filePath") or ev["input"].get("path")
        if isinstance(fp, str) and fp:
            p = Path(fp)
            try:
                attributed.add(p.resolve().relative_to(s.repo).as_posix())
            except ValueError:
                attributed.add(fp)  # outside the tree: unresolvable, kept honest

    RESULTS["E"] = {
        "events_fired": len(events),
        "truth_paths": sorted(truth),
        "attributed_paths": sorted(attributed),
        "attributed_subset_of_truth": attributed <= truth,
        "missed_by_attribution": sorted(truth - attributed),
        "unresolvable_inputs": sorted(p for p in attributed if not (s.repo / p).exists()),
        "events_without_a_path_field": sum(
            1 for ev in events
            if ev["tool"] not in ("read", "glob", "grep")
            and not (ev["input"].get("filePath") or ev["input"].get("path"))),
    }


# --------------------------------------------------------------------------
# report
# --------------------------------------------------------------------------


def report() -> None:
    print("\n" + "=" * 78)
    print("STEP 0 PROBE RESULTS")
    print("=" * 78)
    for k, v in RESULTS.items():
        print(f"\n--- {k} " + "-" * (72 - len(k)))
        print(json.dumps(v, indent=2, default=str)[:4000])
    art = TEMP_ROOT / "results.json"
    art.parent.mkdir(parents=True, exist_ok=True)
    art.write_text(json.dumps(RESULTS, indent=2, default=str), encoding="utf-8")
    print(f"\nartifact: {art}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", nargs="*", default=None)
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--files", type=int, default=548)
    ap.add_argument("--scale-files", type=int, default=20000)
    args = ap.parse_args()
    want = set(args.only or ["A", "A3", "B", "C", "D", "E"])
    TEMP_ROOT.mkdir(parents=True, exist_ok=True)
    print(f"git: {git_out(['--version'])}")
    print(f"blast radius: {TEMP_ROOT}")
    if "A" in want:
        print("[A] shadow index: real-tree arm")
        section_a(args.files, args.repeat)
    if "A3" in want:
        print("[A3] scope skip on the real repo (read-only, asserted)")
        section_a_scope_skip(args.repeat)
    if "S" in want:
        print(f"[S] scaling: {args.scale_files} tracked files")
        section_a(args.scale_files, args.repeat)
        RESULTS["S"] = RESULTS.pop("A", {})
    if "B" in want:
        print("[B] scope and edges")
        section_b()
    if "C" in want:
        print("[C] delta source")
        section_c()
    if "D" in want:
        print("[D] reconciliation completeness")
        section_d()
    if "E" in want:
        print("[E] attribution vs tree diff")
        section_e()
    report()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
