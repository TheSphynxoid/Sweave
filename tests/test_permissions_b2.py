"""B2 permissions: the per-delegation scratch folder + the per-project
overlay knob (HARNESS_HARDENING_PLAN Phase B, B2).

Questions pinned here:
- Does every engine turn get ``%TEMP%/sweave/<delegation_id>/``
  pre-granted (read+write) and NAMED in the prompt, so scratch files
  never ask (D5)? Owner: ``sweave/runtime/specialist_runtime.py``
  (``ensure_scratch_folder`` renders the map rules + prompt line; the
  engine consumes them, see the engine tests in
  ``sweave-engine/test/permission-folder-scope.test.mjs``).
- Does the per-project ``permissions`` overlay reach the run body
  (``folder_scope`` False arrives as False; absent = True = engine
  default)? Owners: ``PermissionsConfig`` +
  ``OVERRIDABLE_SECTIONS`` (``sweave/config/{schemas,manager}.py``),
  ``SpecialistRuntime.permissions_config`` (lifespan-injected reader),
  ``sweave/harness/engine.py`` (metadata -> run body).

Unit tier: no git, no node, no sidecar — the engine turn is faked with
a registered fake harness (same shape as tests/test_engine_selection).
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any

import pytest

from sweave.engine.protocol import (
    ENGINE_HARNESS_NAME,
    RUN_REQUEST_OPTIONAL,
    validate_run_request,
)
from sweave.harness.base import AgentResult, harness_registry
from sweave.runtime.serve_runner import ServeRunnerRegistry
from sweave.runtime.specialist_runtime import (
    SCRATCH_DIR_MARKER,
    SCRATCH_PROMPT_LINE,
    SpecialistRuntime,
    ensure_scratch_folder,
    scratch_folder_for,
    scratch_permission_rules,
)
from sweave.runtime.specialist_store import Specialist

# ---------------------------------------------------------------------------
# Pure helpers: derivation, mkdir, rule shape
# ---------------------------------------------------------------------------


def test_scratch_folder_derived_per_delegation():
    a = scratch_folder_for("d-abc")
    b = scratch_folder_for("d-def")
    temp = Path(tempfile.gettempdir()).resolve()
    assert a is not None and b is not None
    assert a.parent == temp / SCRATCH_DIR_MARKER
    assert a.name == "d-abc" and b.name == "d-def"
    assert a != b


def test_scratch_folder_rejects_unusable_ids():
    # A delegation id carrying path separators must never become a
    # folder name (the marker under %TEMP% is one level; traversal
    # would escape it).
    assert scratch_folder_for("") is None
    assert scratch_folder_for(None) is None
    assert scratch_folder_for("a/b") is None
    assert scratch_folder_for("a\\b") is None
    assert scratch_folder_for("  ") is None


def test_ensure_scratch_folder_creates_it():
    path = ensure_scratch_folder("d-mkdir-1")
    try:
        assert path is not None
        assert path.is_dir()
        # Idempotent: a second ensure of the same delegation is fine.
        assert ensure_scratch_folder("d-mkdir-1") == path
    finally:
        # Tidy: remove the sweave marker dir only when empty.
        try:
            path.parent.rmdir()
        except OSError:
            pass
        try:
            path.rmdir()
        except OSError:
            pass


def test_scratch_permission_rules_mirror_render_external_directory():
    from sweave.runtime.mcp_config import render_external_directory

    scratch = ensure_scratch_folder("d-rules-1")
    try:
        rules = scratch_permission_rules(scratch)
        # Same per-root shape the scoped renderer emits for each root.
        scoped = render_external_directory(Path(tempfile.gettempdir()), [scratch])
        for key in rules:
            assert key in scoped, f"{key} missing from the scoped shape"
            assert scoped[key] == rules[key]
        # The bare base and the two globs are all present.
        assert set(rules) == {str(scratch), str(scratch) + os.sep + "*", str(scratch) + os.sep + "**"}
    finally:
        try:
            scratch.rmdir()
            scratch.parent.rmdir()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Engine attempt: the map carries the scratch allows; the prompt names it
# ---------------------------------------------------------------------------


class _FakeEngineProcess:
    def __init__(self, spec, seen):
        self.spec = spec
        self._seen = seen
        self._session_id = "eng_scratch_1"
        self.pid = -1

    async def send(self, message, on_chunk=None, trace=None, on_reasoning=None, on_tool=None, on_compaction=None, **kwargs):
        self._seen.append(message)
        return AgentResult(success=True, output="ok")

    async def terminate(self):
        pass

    async def wait(self):
        return AgentResult(success=True, output="")


class _FakeEngineHarness:
    name = ENGINE_HARNESS_NAME

    def __init__(self, seen):
        self._seen = seen

    async def spawn(self, spec):
        return _FakeEngineProcess(spec, self._seen)

    async def attach(self, session_id, spec):
        proc = await self.spawn(spec)
        proc._session_id = session_id
        return proc

    def get_default_tools(self):
        return ["read", "edit", "write"]

    async def health_check(self):
        return True


class _Trace:
    def __init__(self):
        self.events: list[tuple[str, Any]] = []

    def append(self, event, payload=None):
        self.events.append((event, payload or {}))

    def kinds(self, name):
        return [p for e, p in self.events if e == name]


def _specialist(**kw):
    base = dict(
        name="worker",
        scope="project",
        is_orchestrator=False,
        system_prompt="",
        harness=ENGINE_HARNESS_NAME,
    )
    base.update(kw)
    return Specialist(**base)


def _delegation(**kw):
    from sweave.runtime.delegation_store import Delegation

    base = dict(
        delegation_id="d-scratch-1",
        agent="worker",
        task="do the thing",
        model="",
        project_name="proj",
    )
    base.update(kw)
    return Delegation(**base)


def _runtime() -> SpecialistRuntime:
    return SpecialistRuntime(runners=ServeRunnerRegistry())


@pytest.fixture
def fake_engine(monkeypatch):
    seen: list = []

    def _install():
        monkeypatch.setitem(
            harness_registry._harnesses, ENGINE_HARNESS_NAME, _FakeEngineHarness(seen)
        )
        return seen

    return _install


@pytest.mark.asyncio
async def test_engine_attempt_pregrants_and_names_the_scratch_folder(
    fake_engine, tmp_path: Path
):
    seen = fake_engine()
    runtime = _runtime()
    trace = _Trace()
    out, fallback = await runtime._run_engine_attempt(
        specialist=_specialist(),
        delegation=_delegation(),
        worktree_path=tmp_path,
        message="do the thing",
        trace=trace,  # type: ignore[arg-type]
        project_dir=tmp_path,
        permission_roots=[],
    )
    assert fallback is None and out == "ok"
    msg = seen[0]
    # The map carries the scratch allows (appended AFTER the roots —
    # last-match-wins makes them win).
    external = msg.metadata["permission_map"]["external_directory"]
    scratch = scratch_folder_for("d-scratch-1")
    assert scratch is not None
    scratch_str = str(scratch)
    assert external.get(scratch_str) == "allow"
    assert external.get(scratch_str + os.sep + "*") == "allow"
    assert external.get(scratch_str + os.sep + "**") == "allow"
    # The scratch rules come AFTER the rendered roots (insertion order
    # is what last-match-wins reads).
    keys = list(external)
    assert keys.index(scratch_str) > keys.index("*"), "scratch rules must follow the catch-all ask"
    # The prompt names the folder (agent-visible: the skill note rides
    # on this).
    assert SCRATCH_PROMPT_LINE.format(path=scratch) in msg.content
    # The trace records the derived path (record vs enforcement drift
    # guard for the prompt line).
    traced = trace.kinds("scratch_folder")
    assert traced and traced[0]["path"] == scratch_str
    # The folder now exists.
    assert scratch.is_dir()


@pytest.mark.asyncio
async def test_engine_attempt_orchestrator_turn_gets_the_scratch_line_too(
    fake_engine, tmp_path: Path
):
    """The EngineMessage metadata carries delegation_id on BOTH paths,
    so the orchestrator's chat turn gets the same pre-grant + prompt
    line (the orchestrator writes commit-message files to %TEMP%)."""
    seen = fake_engine()
    runtime = _runtime()
    out, fallback = await runtime._run_engine_attempt(
        specialist=_specialist(name="orchestrator", is_orchestrator=True),
        delegation=_delegation(agent="orchestrator"),
        worktree_path=tmp_path,
        message="hello",
        trace=_Trace(),  # type: ignore[arg-type]
        project_dir=tmp_path,
        permission_roots=[],
    )
    assert fallback is None and out == "ok"
    msg = seen[0]
    external = msg.metadata["permission_map"]["external_directory"]
    scratch = scratch_folder_for("d-scratch-1")
    assert external.get(str(scratch)) == "allow"
    assert SCRATCH_PROMPT_LINE.format(path=scratch) in msg.content
    # The orchestrator's .md write policy still stands alongside it.
    assert msg.metadata["permission_map"]["write"] == {"*": "deny", "*.md": "allow"}


@pytest.mark.asyncio
async def test_failed_scratch_mkdir_degrades_gracefully(
    fake_engine, tmp_path: Path, monkeypatch
):
    """A failed mkdir degrades: no pre-grant, no prompt line, the turn
    proceeds (a degraded turn is better than a dead one)."""
    seen = fake_engine()
    runtime = _runtime()

    def _boom(delegation_id):
        raise OSError("disk full")

    monkeypatch.setattr(
        "sweave.runtime.specialist_runtime.scratch_folder_for", _boom
    )
    trace = _Trace()
    out, fallback = await runtime._run_engine_attempt(
        specialist=_specialist(),
        delegation=_delegation(),
        worktree_path=tmp_path,
        message="do the thing",
        trace=trace,  # type: ignore[arg-type]
        project_dir=tmp_path,
        permission_roots=[],
    )
    assert fallback is None and out == "ok"
    msg = seen[0]
    external = msg.metadata["permission_map"]["external_directory"]
    scratch = scratch_folder_for("d-scratch-1")
    assert scratch is not None and str(scratch) not in external, (
        f"no scratch rules expected: {list(external)}"
    )
    assert SCRATCH_PROMPT_LINE.split(":")[0] not in msg.content
    assert trace.kinds("scratch_folder") == []


@pytest.mark.asyncio
async def test_scratch_mkdir_os_error_degrades_gracefully(
    fake_engine, tmp_path: Path, monkeypatch
):
    """The OSError path of ``ensure_scratch_folder`` itself: returns
    None, the turn runs, no pre-grant."""
    seen = fake_engine()
    runtime = _runtime()

    class _BadPath:
        def __str__(self):
            return str(scratch_folder_for("d-bad-1"))

        def mkdir(self, *a, **k):
            raise OSError("read-only temp")

        def is_dir(self):
            return False

    monkeypatch.setattr(
        "sweave.runtime.specialist_runtime.scratch_folder_for",
        lambda _id: _BadPath(),
    )
    trace = _Trace()
    out, fallback = await runtime._run_engine_attempt(
        specialist=_specialist(),
        delegation=_delegation(),
        worktree_path=tmp_path,
        message="do the thing",
        trace=trace,  # type: ignore[arg-type]
        project_dir=tmp_path,
        permission_roots=[],
    )
    assert fallback is None and out == "ok"
    assert trace.kinds("scratch_folder") == []
    assert "Scratch folder" not in seen[0].content


# ---------------------------------------------------------------------------
# Per-project overlay: the knob reaches the message metadata
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_overlay_folder_scope_false_reaches_the_message(fake_engine, tmp_path):
    seen = fake_engine()
    runtime = _runtime()

    from sweave.config.schemas import PermissionsConfig

    runtime.permissions_config = lambda _project_dir: PermissionsConfig(folder_scope=False)
    out, fallback = await runtime._run_engine_attempt(
        specialist=_specialist(),
        delegation=_delegation(),
        worktree_path=tmp_path,
        message="do the thing",
        trace=_Trace(),  # type: ignore[arg-type]
        project_dir=tmp_path,
        permission_roots=[],
    )
    assert fallback is None and out == "ok"
    assert seen[0].metadata["folder_scope"] is False


@pytest.mark.asyncio
async def test_overlay_breadth_limit_reaches_the_message(fake_engine, tmp_path):
    """The round-2 knob: a project's max_subfolders_for_folder_grant
    rides the message (only when non-default — the engine then guards
    with it)."""
    seen = fake_engine()
    runtime = _runtime()

    from sweave.config.schemas import PermissionsConfig

    runtime.permissions_config = lambda _p: PermissionsConfig(
        max_subfolders_for_folder_grant=2
    )
    out, fallback = await runtime._run_engine_attempt(
        specialist=_specialist(),
        delegation=_delegation(),
        worktree_path=tmp_path,
        message="do the thing",
        trace=_Trace(),  # type: ignore[arg-type]
        project_dir=tmp_path,
        permission_roots=[],
    )
    assert fallback is None and out == "ok"
    assert seen[0].metadata["max_subfolders"] == 2
    # folder_scope untouched (still the default -> absent).
    assert "folder_scope" not in seen[0].metadata


@pytest.mark.asyncio
async def test_default_permissions_send_nothing_on_the_wire(
    fake_engine, tmp_path
):
    """Absent/defaults = the engine's own defaults: the runtime sends
    NOTHING (only a non-default decision rides the wire)."""
    seen = fake_engine()
    runtime = _runtime()
    runtime.permissions_config = lambda _p: None  # reader wired, no section
    out, fallback = await runtime._run_engine_attempt(
        specialist=_specialist(),
        delegation=_delegation(),
        worktree_path=tmp_path,
        message="do the thing",
        trace=_Trace(),  # type: ignore[arg-type]
        project_dir=tmp_path,
        permission_roots=[],
    )
    assert fallback is None and out == "ok"
    assert "folder_scope" not in seen[0].metadata
    assert "max_subfolders" not in seen[0].metadata


@pytest.mark.asyncio
async def test_broken_permissions_reader_degrades_to_defaults(
    fake_engine, tmp_path
):
    seen = fake_engine()
    runtime = _runtime()

    def _boom(_p):
        raise RuntimeError("config unreadable")

    runtime.permissions_config = _boom
    out, fallback = await runtime._run_engine_attempt(
        specialist=_specialist(),
        delegation=_delegation(),
        worktree_path=tmp_path,
        message="do the thing",
        trace=_Trace(),  # type: ignore[arg-type]
        project_dir=tmp_path,
        permission_roots=[],
    )
    assert fallback is None and out == "ok"
    # Defaults = the engine defaults -> nothing rides the wire.
    assert "folder_scope" not in seen[0].metadata
    assert "max_subfolders" not in seen[0].metadata


@pytest.mark.asyncio
async def test_zero_breadth_limit_rides_the_wire(fake_engine, tmp_path):
    """max_subfolders 0 = never folder-grant — a non-default decision,
    so it rides (the engine refuses every folder grant)."""
    seen = fake_engine()
    runtime = _runtime()

    from sweave.config.schemas import PermissionsConfig

    runtime.permissions_config = lambda _p: PermissionsConfig(
        max_subfolders_for_folder_grant=0
    )
    out, fallback = await runtime._run_engine_attempt(
        specialist=_specialist(),
        delegation=_delegation(),
        worktree_path=tmp_path,
        message="do the thing",
        trace=_Trace(),  # type: ignore[arg-type]
        project_dir=tmp_path,
        permission_roots=[],
    )
    assert fallback is None and out == "ok"
    assert seen[0].metadata["max_subfolders"] == 0


# ---------------------------------------------------------------------------
# The wire: additive run field, validated, no protocol bump
# ---------------------------------------------------------------------------


def test_permission_fields_are_additive_run_fields():
    assert "folder_scope" in RUN_REQUEST_OPTIONAL
    assert "max_subfolders" in RUN_REQUEST_OPTIONAL
    # No protocol bump: required fields unchanged, version still 4.
    from sweave.engine.protocol import PROTOCOL_VERSION, RUN_REQUEST_REQUIRED

    assert PROTOCOL_VERSION == "5"
    assert "permission_map" in RUN_REQUEST_REQUIRED


def test_validate_run_request_checks_folder_scope_is_bool():
    body = {
        "session_id": "eng_x",
        "composed_prompt": "p",
        "tools": ["read"],
        "permission_map": {},
        "model": {"provider": "prov", "model_id": "mid"},
        "turn_timeout": 10,
        "cwd": "C:/p",
        "folder_scope": False,
    }
    assert validate_run_request(body)["folder_scope"] is False
    for bad in ("false", 1, None, [], {}):
        bad_body = dict(body, folder_scope=bad)
        with pytest.raises(ValueError, match="folder_scope"):
            validate_run_request(bad_body)


def test_validate_run_request_checks_max_subfolders():
    """The breadth limit: an integer >= 0 when present (0 = never
    folder-grant); anything else is refused at the gate."""
    body = {
        "session_id": "eng_x",
        "composed_prompt": "p",
        "tools": ["read"],
        "permission_map": {},
        "model": {"provider": "prov", "model_id": "mid"},
        "turn_timeout": 10,
        "cwd": "C:/p",
    }
    ok = validate_run_request({**body, "max_subfolders": 0})
    assert ok["max_subfolders"] == 0
    assert validate_run_request({**body, "max_subfolders": 500})["max_subfolders"] == 500
    for bad in ("many", True, -1, 1.5, None, [], {}):
        bad_body = dict(body, max_subfolders=bad)
        with pytest.raises(ValueError, match="max_subfolders"):
            validate_run_request(bad_body)


def test_validate_run_request_tolerates_absent_folder_scope():
    body = {
        "session_id": "eng_x",
        "composed_prompt": "p",
        "tools": ["read"],
        "permission_map": {},
        "model": {"provider": "prov", "model_id": "mid"},
        "turn_timeout": 10,
        "cwd": "C:/p",
    }
    assert "folder_scope" not in validate_run_request(body)
    assert "max_subfolders" not in validate_run_request(body)


# ---------------------------------------------------------------------------
# Engine/Python marker drift guard (A3: the co-ownership agreement,
# made testable). The protected-store list is stated twice — the
# engine's SECRET_STORE_MARKERS literal (JS) and the bridge's
# _SECRET_STORE_MARKERS (Python). One rule, two runtimes: if they
# drift, a folder guarded on one harness is grantable on the other.
# File read only — no subprocess (unit-safe).
# ---------------------------------------------------------------------------


def _js_secret_store_markers() -> list[str]:
    import re
    from pathlib import Path

    src = (
        Path(__file__).resolve().parents[1]
        / "sweave-engine"
        / "src"
        / "loop.js"
    )
    text = src.read_text(encoding="utf-8")
    match = re.search(r"const SECRET_STORE_MARKERS = \[([^\]]*)\];", text)
    assert match, "SECRET_STORE_MARKERS literal not found in loop.js"
    return re.findall(r'"([^"]+)"', match.group(1))


def test_python_bridge_markers_match_the_engine_literal():
    from sweave.runtime.permission_bridge import _SECRET_STORE_MARKERS

    assert list(_SECRET_STORE_MARKERS) == _js_secret_store_markers()


def test_python_bridge_default_limit_matches_the_engine_literal():
    """The breadth defaults agree too (both 64): a folder refused on
    one harness must be refused on the other at the same setting."""
    import re
    from pathlib import Path

    from sweave.runtime.permission_bridge import _DEFAULT_MAX_SUBFOLDERS

    src = (
        Path(__file__).resolve().parents[1]
        / "sweave-engine"
        / "src"
        / "loop.js"
    )
    text = src.read_text(encoding="utf-8")
    match = re.search(r"const DEFAULT_MAX_SUBFOLDERS = (\d+);", text)
    assert match, "DEFAULT_MAX_SUBFOLDERS literal not found in loop.js"
    assert _DEFAULT_MAX_SUBFOLDERS == int(match.group(1))
