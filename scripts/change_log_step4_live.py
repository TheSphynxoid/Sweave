"""Change-log Step 4.4 live gate (FREE-TIER ONLY, never paid).

Real Direct turns on the running server, across a phase flip:

  T1 in Phase A (copy store answers; the log records raw rows beside it)
  flip -> Phase B (the operator path: sweave.workspace.authority.flip)
  T2 in Phase B (the log answers; no copy-store snapshot is written)
  undo T2, redo; undo T1 (a PRE-flip turn, answered by the log), redo
  flip back with the loss accepted, and show what that loss is

The scratch project runs the free model through its own ``.sweave/config.yaml``
overlay (``models.default``), so no user
config file is touched. Provider auth comes from the opencode auth store via
the sidecar, as in the other live gates; no key material here.

Needs the server on :8100 (``python start_server.py 8100 127.0.0.1``).
Run by hand, never in pytest:  python scripts/change_log_step4_live.py
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx

API = os.environ.get("SWEAVE_API_URL", "http://127.0.0.1:8100")
MODEL = os.environ.get("STEP4_GATE_MODEL", "openrouter/google/gemma-4-26b-a4b-it:free")
TIMEOUT = 600.0

FAILS: list[str] = []


def _client() -> httpx.Client:
    # The local trust boundary (sweave/web/auth.py): the shared MCP token,
    # read from the user's token file by the same helper the sidecar uses.
    from sweave.mcp import get_or_create_token

    return httpx.Client(headers={"X-Sweave-MCP-Token": get_or_create_token()})


C = _client()


def check(ok: bool, what: str) -> None:
    print(("  PASS " if ok else "  FAIL ") + what)
    if not ok:
        FAILS.append(what)


def git(path: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=path, check=True,
                          capture_output=True, text=True).stdout


def wait_healthy() -> None:
    for _ in range(60):
        try:
            if C.get(f"{API}/api/projects", timeout=3.0).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(1.0)
    raise SystemExit("server :8100 not healthy")


def session(sid: str) -> dict:
    r = C.get(f"{API}/api/sessions/{sid}", timeout=30.0)
    r.raise_for_status()
    return r.json().get("session", r.json())


def user_message_id(sid: str, needle: str) -> str:
    for m in session(sid).get("messages") or []:
        if m.get("role") == "user" and needle in (m.get("content") or ""):
            return m["id"]
    raise SystemExit(f"no user message containing {needle!r}")


def turn(sid: str, name: str, content: str) -> None:
    prompt = (
        f"Use the write tool to create the file {name} in the current "
        f"directory containing exactly the text: {content}\n"
        "Do nothing else. When it is written, reply with exactly DONE."
    )
    r = C.post(f"{API}/api/sessions/{sid}/messages", timeout=TIMEOUT, json={
        "role": "user", "content": prompt, "mode": "direct",
        "operation_id": f"send-{uuid.uuid4().hex[:8]}",
    })
    print(f"  turn {name}: HTTP {r.status_code}: "
          f"{str((r.json().get('assistant') or {}).get('content'))[:120]!r}")
    r.raise_for_status()


def undo(sid: str, message_id: str) -> httpx.Response:
    return C.post(f"{API}/api/sessions/{sid}/undo", timeout=TIMEOUT, json={
        "message_id": message_id, "operation_id": f"undo-{uuid.uuid4().hex[:8]}",
        "expected_revision": session(sid).get("revision"),
    })


def redo(sid: str) -> httpx.Response:
    return C.post(f"{API}/api/sessions/{sid}/redo", timeout=TIMEOUT, json={
        "operation_id": f"redo-{uuid.uuid4().hex[:8]}",
        "expected_revision": session(sid).get("revision"),
    })


def copy_store_count(project: Path) -> int:
    root = project / ".sweave" / "snapshots"
    return len(list(root.glob("*/manifest.json"))) if root.exists() else 0


def main() -> int:
    wait_healthy()
    tag = time.strftime("%Y%m%d-%H%M%S")
    base = Path(tempfile.gettempdir()) / f"sweave-step4-live-{tag}"
    project = base / "proj"
    project.mkdir(parents=True)
    git(project, "init", "-q", "-b", "main")
    git(project, "config", "user.email", "step4@example.invalid")
    git(project, "config", "user.name", "Step4 Live")
    (project / ".gitignore").write_text(".sweave/\n", encoding="utf-8")
    (project / "base.txt").write_bytes(b"base line\r\n")
    git(project, "add", ".")
    git(project, "commit", "-q", "-m", "base")
    name = f"step4-live-{tag}"
    print(f"project {name} at {project}; model {MODEL} (free tier)")

    # The scratch project runs the free model through its OWN overlay
    # (<project>/.sweave/config.yaml, models.default) -- the per-project
    # layer the turn's model resolution reads; no user config is touched.
    (project / ".sweave").mkdir(exist_ok=True)
    (project / ".sweave" / "config.yaml").write_text(
        f"models:\n  default: {MODEL}\n", encoding="utf-8")

    r = C.post(f"{API}/api/projects", timeout=30.0,
                   json={"name": name, "path": str(project)})
    r.raise_for_status()
    r = C.post(f"{API}/api/sessions", timeout=30.0,
                   json={"name": "step4", "project_name": name})
    r.raise_for_status()
    sid = (r.json().get("session") or r.json())["id"]
    r = C.patch(f"{API}/api/sessions/{sid}/mode", timeout=60.0,
                    json={"mode": "direct"})
    r.raise_for_status()
    print(f"session {sid}")

    from sweave.projects import ProjectManager
    from sweave.workspace.authority import flip, plan_flip, unflip
    from sweave.workspace.changes import ChangeLog

    def pm() -> ProjectManager:
        m = ProjectManager()
        m.load()
        return m

    def log() -> ChangeLog:
        m = pm()
        return ChangeLog(name, project, metadata_dir=m.change_log_dir(name))

    print("\n[T1] Phase A")
    turn(sid, "note1.txt", "one")
    # The Direct worktree is created by the first Direct turn, not by the
    # mode switch, so its path is known only now.
    tree = Path(session(sid)["direct_worktree_path"])
    print(f"  direct worktree {tree}")
    check((tree / "note1.txt").exists(), "T1 wrote note1.txt")
    check(copy_store_count(project) >= 2, "Phase A wrote copy-store snapshots")
    rows = log().changes(sid)
    check(any(r.is_restorable for r in rows), "Phase A wrote raw log rows beside them")
    snaps_after_t1 = copy_store_count(project)
    mixed = b"a\r\nb\nc\r\n"
    (tree / "mixed.txt").write_bytes(mixed)  # untracked, mixed endings, pre-T2

    print("\n[flip]")
    print(plan_flip(pm(), name).summary())
    flip(pm(), name, note="step 4.4 live gate")
    check(log().is_authoritative(), "project is Phase B")

    print("\n[T2] Phase B")
    turn(sid, "note2.txt", "two")
    check((tree / "note2.txt").exists(), "T2 wrote note2.txt")
    check(copy_store_count(project) == snaps_after_t1,
          "Phase B wrote no copy-store snapshot")

    print("\n[undo/redo T2 -- a post-flip turn]")
    t2 = user_message_id(sid, "note2.txt")
    r = undo(sid, t2)
    check(r.status_code == 200, f"undo T2 accepted ({r.status_code} {r.text[:120]})")
    check(not (tree / "note2.txt").exists(), "undo T2 removed note2.txt")
    check((tree / "note1.txt").exists(), "undo T2 kept note1.txt")
    check((tree / "mixed.txt").read_bytes() == mixed, "mixed endings byte-exact")
    r = redo(sid)
    check(r.status_code == 200, f"redo accepted ({r.status_code} {r.text[:120]})")
    check((tree / "note2.txt").exists(), "redo brought note2.txt back")

    print("\n[undo/redo T1 -- a PRE-flip turn, answered by the log]")
    t1 = user_message_id(sid, "note1.txt")
    r = undo(sid, t1)
    check(r.status_code == 200, f"undo T1 accepted ({r.status_code} {r.text[:120]})")
    check(not (tree / "note1.txt").exists() and not (tree / "note2.txt").exists(),
          "undo T1 removed both notes")
    check(not (tree / "mixed.txt").exists(),
          "undo T1 removed mixed.txt (it appeared after T1 began)")
    r = redo(sid)
    check(r.status_code == 200, f"redo accepted ({r.status_code} {r.text[:120]})")
    check((tree / "note1.txt").exists() and (tree / "note2.txt").exists(),
          "redo brought both notes back")
    check((tree / "mixed.txt").read_bytes() == mixed, "redo: mixed endings byte-exact")
    check(copy_store_count(project) == snaps_after_t1,
          "still no copy-store snapshot after undo/redo in Phase B")

    print("\n[flip back]")
    try:
        unflip(pm(), name, accept_loss=False)
        check(False, "flip-back without --accept-loss refused")
    except Exception as exc:  # noqa: BLE001
        check("turn" in str(exc), f"flip-back without --accept-loss refused: {exc}")
    lost = unflip(pm(), name, accept_loss=True)
    print(f"  undo given up: {lost}")
    check(not log().is_authoritative(), "project is Phase A again")
    r = undo(sid, t1)
    print(f"  undo T1 on the copy store after flip-back: {r.status_code} {r.text[:200]}")

    print(f"\n{'ALL PASS' if not FAILS else f'{len(FAILS)} FAIL(S)'}")
    for f in FAILS:
        print(f"  - {f}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    raise SystemExit(main())
