"""Engine step 4 tests: per-specialist selection (fallback removed).

Hermetic: fake Harness objects stand in for both engines in the
registry (no node, no sidecar, no LLM).

Covers the step-4 done-gate shape: resolver tier order
(override > mock > specialist > project > config, then unresolved —
no silent fallback tier), the
step-4 default flip, engine dispatch with identical Message
metadata, the 2026-09-14 fallback REMOVAL (engine death fails loud,
the opencode path is never entered — fail loud across harnesses),
the after-work loud-failure guard, and the JobRunner transient
override channel.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from sweave.engine.protocol import ENGINE_HARNESS_NAME
from sweave.harness.base import AgentResult, harness_registry, resolve_harness_name
from sweave.runtime.specialist_store import Specialist
from tests.conftest import fake_worktree_manager_factory


def _wt_factory():
    """Fake worktree lifecycle (real dirs, no git) for JobRunner sites."""
    return fake_worktree_manager_factory()[0]


@pytest.fixture(autouse=True, scope="module")
def _mock_opencode_env():
    old = os.environ.get("SWEAVE_MOCK_OPENCODE")
    os.environ["SWEAVE_MOCK_OPENCODE"] = "1"
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("SWEAVE_MOCK_OPENCODE", None)
        else:
            os.environ["SWEAVE_MOCK_OPENCODE"] = old


# ---------------------------------------------------------------------------
# Resolver matrix (pure — no I/O)
# ---------------------------------------------------------------------------


def test_override_wins_even_under_mock():
    name, source = resolve_harness_name("sweave-engine", "opencode", "opencode")
    assert (name, source) == ("sweave-engine", "override")


def test_mock_pins_opencode():
    name, source = resolve_harness_name(None, "sweave-engine", "sweave-engine")
    assert (name, source) == ("opencode", "mock")


def test_specialist_tier(monkeypatch):
    monkeypatch.delenv("SWEAVE_MOCK_OPENCODE", raising=False)
    monkeypatch.setitem(
        harness_registry._harnesses, "mine", object()
    )
    name, source = resolve_harness_name(None, "mine", "opencode")
    assert (name, source) == ("mine", "specialist")


def test_config_tier(monkeypatch):
    monkeypatch.delenv("SWEAVE_MOCK_OPENCODE", raising=False)
    name, source = resolve_harness_name(None, "nope", "opencode")
    assert (name, source) == ("opencode", "config")


def test_unresolved_on_unknowns(monkeypatch):
    """No silent fallback tier: when no tier names a registered
    harness the resolver returns (None, "unresolved") and the
    dispatcher fails the turn loud (user ruling)."""
    monkeypatch.delenv("SWEAVE_MOCK_OPENCODE", raising=False)
    assert resolve_harness_name(None, "nope", "alsono") == (None, "unresolved")
    assert resolve_harness_name(None, None, None) == (None, "unresolved")
    assert resolve_harness_name("", "", "") == (None, "unresolved")


def test_new_records_default_to_engine():
    assert Specialist(name="fresh").harness == ENGINE_HARNESS_NAME


# ---------------------------------------------------------------------------
# Fake-harness helpers
# ---------------------------------------------------------------------------


class _FakeEngineProcess:
    def __init__(self, spec, script, seen):
        self.spec = spec
        self._seen = seen
        self._script = script
        self._session_id = "eng_fake_1"
        self.pid = -1

    async def send(
        self, message, on_chunk=None, trace=None, on_reasoning=None,
        on_tool=None, on_compaction=None, **kwargs,
    ):
        self._seen.append(message)
        self._seen_reasoning_cb = on_reasoning
        self._seen_tool_cb = on_tool
        self._seen_compaction_cb = on_compaction
        return await self._script(message, trace)

    async def terminate(self):
        pass

    async def wait(self):
        return AgentResult(success=True, output="")


class _FakeEngineHarness:
    name = ENGINE_HARNESS_NAME

    def __init__(self, script, seen, fail_spawn=None, specs=None):
        self._script = script
        self._seen = seen
        self._fail_spawn = fail_spawn
        self._specs = specs

    async def spawn(self, spec):
        if self._fail_spawn is not None:
            raise self._fail_spawn
        if self._specs is not None:
            self._specs.append(spec)
        return _FakeEngineProcess(spec, self._script, self._seen)

    async def attach(self, session_id, spec):
        proc = await self.spawn(spec)
        proc._session_id = session_id
        return proc

    def get_default_tools(self):
        return ["read", "edit", "write", "bash", "glob", "grep", "todo"]

    async def health_check(self):
        return True


def _register_fake(monkeypatch, script, seen, fail_spawn=None, specs=None):
    monkeypatch.setitem(
        harness_registry._harnesses,
        ENGINE_HARNESS_NAME,
        _FakeEngineHarness(script, seen, fail_spawn, specs),
    )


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
        harness="sweave-engine",
    )
    base.update(kw)
    return Specialist(**base)


def _delegation(**kw):
    from sweave.runtime.delegation_store import Delegation

    base = dict(
        delegation_id="d-eng-1",
        agent="worker",
        task="do the thing",
        model="",
        project_name="proj",
    )
    base.update(kw)
    return Delegation(**base)


def _runtime():
    from sweave.runtime.serve_runner import ServeRunnerRegistry
    from sweave.runtime.specialist_runtime import SpecialistRuntime

    return SpecialistRuntime(runners=ServeRunnerRegistry())


# ---------------------------------------------------------------------------
# _run_engine_attempt: dispatch shape + after-work loud-failure guard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_engine_attempt_success_shape(monkeypatch, tmp_path: Path):
    from sweave.harness.base import Message  # noqa: F401 (contract shape)

    seen: list = []

    async def script(message, trace):
        if trace is not None:
            trace.append("tool.started", {"tool": "read"})
            trace.append("tool.completed", {"tool": "read"})
        return AgentResult(success=True, output="engine did it")

    _register_fake(monkeypatch, script, seen)
    runtime = _runtime()
    trace = _Trace()
    delegation = _delegation()
    out, fallback = await runtime._run_engine_attempt(
        specialist=_specialist(),
        delegation=delegation,
        worktree_path=tmp_path,
        message="do the thing",
        trace=trace,  # type: ignore[arg-type]
        project_dir=tmp_path,
        permission_roots=[],
    )
    assert fallback is None
    assert out == "engine did it"
    # Message contract the adapter enforces.
    assert len(seen) == 1
    msg = seen[0]
    assert msg.metadata["delegation_id"] == "d-eng-1"
    assert msg.metadata["role"] == "specialist"
    assert msg.metadata["permission_map"]["external_directory"]["*"] == "ask"
    # Specialists get the execution-tool baseline; the model + session
    # bindings land like the opencode path records them.
    assert delegation.engine_session_id == "eng_fake_1"
    assert trace.kinds("model_used"), "model_used parity event missing"


@pytest.mark.asyncio
async def test_engine_attempt_orchestrator_tools_charter_and_md_map(monkeypatch, tmp_path: Path):
    seen: list = []
    specs: list = []

    async def script(message, trace):
        return AgentResult(success=True, output="ok")

    _register_fake(monkeypatch, script, seen, specs=specs)
    runtime = _runtime()
    trace = _Trace()
    out, fallback = await runtime._run_engine_attempt(
        specialist=_specialist(
            name="orchestrator",
            is_orchestrator=True,
            system_prompt="ORCHESTRATOR CHARTER",
        ),
        delegation=_delegation(agent="orchestrator"),
        worktree_path=tmp_path,
        message="hello",
        trace=trace,  # type: ignore[arg-type]
        project_dir=tmp_path,
    )
    assert (out, fallback) == ("ok", None)
    assert seen[0].metadata["role"] == "orchestrator"
    # New session: the charter rides along (no per-message agent pin
    # on this protocol); reused sessions remember it.
    assert "ORCHESTRATOR CHARTER" in seen[0].content
    # 2026-09-14 ruling: the orchestrator gets read exec tools
    # (factual Q&A without a delegation). 2026-09-15 widening:
    # `.md`-only edit/write (map-gated) + todo (plan tracking);
    # still never bash.
    from sweave.runtime.specialist_runtime import ORCHESTRATOR_TOOLS

    assert specs and list(specs[0].tools) == list(ORCHESTRATOR_TOOLS)
    assert "bash" not in specs[0].tools
    assert "edit" in specs[0].tools and "write" in specs[0].tools
    assert "todo" in specs[0].tools
    # `.md`-only gate rides the turn (last-match-wins: deny, then
    # `*.md` allow); specialists carry no edit/write keys at all.
    md_map = seen[0].metadata["permission_map"]
    assert md_map["edit"] == {"*": "deny", "*.md": "allow"}
    assert md_map["write"] == {"*": "deny", "*.md": "allow"}


@pytest.mark.asyncio
async def test_engine_attempt_direct_mode_allows_workspace_writes(monkeypatch, tmp_path: Path):
    seen: list = []

    async def script(message, trace):
        return AgentResult(success=True, output="ok")

    _register_fake(monkeypatch, script, seen)
    runtime = _runtime()
    out, fallback = await runtime._run_engine_attempt(
        specialist=_specialist(
            name="orchestrator",
            is_orchestrator=True,
            system_prompt="ORCHESTRATOR CHARTER",
        ),
        delegation=_delegation(agent="orchestrator"),
        worktree_path=tmp_path,
        message="hello",
        trace=_Trace(),  # type: ignore[arg-type]
        project_dir=tmp_path,
        permission_roots=[],
        orchestrator_mode="direct",
    )
    assert (out, fallback) == ("ok", None)
    direct_map = seen[0].metadata["permission_map"]
    assert direct_map["edit"] == {"*": "allow"}
    assert direct_map["write"] == {"*": "allow"}
    assert "session mode=direct" in seen[0].content


@pytest.mark.asyncio
async def test_engine_attempt_direct_mode_scopes_permissions_to_project_root(
    monkeypatch, tmp_path: Path
):
    project = tmp_path / "project"
    worktree = project / ".worktrees" / "direct-session"
    worktree.mkdir(parents=True)
    seen: list = []

    async def script(message, trace):
        return AgentResult(success=True, output="ok")

    _register_fake(monkeypatch, script, seen)
    runtime = _runtime()
    out, fallback = await runtime._run_engine_attempt(
        specialist=_specialist(
            name="orchestrator",
            is_orchestrator=True,
            system_prompt="ORCHESTRATOR CHARTER",
        ),
        delegation=_delegation(agent="orchestrator"),
        worktree_path=worktree,
        project_dir=project,
        message="hello",
        trace=_Trace(),
        permission_roots=[],
        orchestrator_mode="direct",
    )

    assert (out, fallback) == ("ok", None)
    message = seen[0]
    assert message.metadata["project_dir"] == str(project)
    assert message.metadata["write_scope"] == str(worktree)
    external = message.metadata["permission_map"]["external_directory"]
    base = str(project / ".worktrees")
    assert external[base] == "allow"
    assert external[base + os.sep + "**"] == "allow"
    assert "Resolve relative tool paths from this directory" in message.content


@pytest.mark.asyncio
async def test_engine_attempt_spawn_failure_falls_back(monkeypatch, tmp_path: Path):
    _register_fake(
        monkeypatch, None, [], fail_spawn=RuntimeError("node gone")
    )
    runtime = _runtime()
    out, reason = await runtime._run_engine_attempt(
        specialist=_specialist(),
        delegation=_delegation(),
        worktree_path=tmp_path,
        message="x",
        trace=_Trace(),  # type: ignore[arg-type]
    )
    assert out is None
    assert reason is not None and "RuntimeError" in reason


@pytest.mark.asyncio
async def test_engine_attempt_kill_before_work_falls_back(monkeypatch, tmp_path: Path):
    import httpx

    async def script(message, trace):
        raise httpx.ConnectError("sidecar killed")

    _register_fake(monkeypatch, script, [])
    runtime = _runtime()
    out, reason = await runtime._run_engine_attempt(
        specialist=_specialist(),
        delegation=_delegation(),
        worktree_path=tmp_path,
        message="x",
        trace=_Trace(),  # type: ignore[arg-type]
    )
    assert out is None
    assert reason is not None and "ConnectError" in reason


@pytest.mark.asyncio
async def test_engine_attempt_kill_after_work_never_falls_back(
    monkeypatch, tmp_path: Path
):
    async def script(message, trace):
        trace.append("tool.started", {"tool": "edit"})
        raise RuntimeError("killed mid-turn")

    _register_fake(monkeypatch, script, [])
    runtime = _runtime()
    out, fallback = await runtime._run_engine_attempt(
        specialist=_specialist(),
        delegation=_delegation(),
        worktree_path=tmp_path,
        message="x",
        trace=_Trace(),  # type: ignore[arg-type]
    )
    assert fallback is None
    assert out is not None and out.startswith(
        "[chat error: engine_failed_after_work:"
    )


@pytest.mark.asyncio
async def test_engine_attempt_error_without_work_falls_back(
    monkeypatch, tmp_path: Path
):
    async def script(message, trace):
        return AgentResult(
            success=False, output="", error="[chat error: auth_missing: no key]"
        )

    _register_fake(monkeypatch, script, [])
    runtime = _runtime()
    out, reason = await runtime._run_engine_attempt(
        specialist=_specialist(),
        delegation=_delegation(),
        worktree_path=tmp_path,
        message="x",
        trace=_Trace(),  # type: ignore[arg-type]
    )
    assert out is None
    assert reason is not None and "auth_missing" in reason


@pytest.mark.asyncio
async def test_engine_attempt_error_with_work_returned_as_is(
    monkeypatch, tmp_path: Path
):
    async def script(message, trace):
        trace.append("tool.started", {"tool": "bash"})
        trace.append("tool.completed", {"tool": "bash"})
        return AgentResult(
            success=False,
            output="",
            error="[chat error: provider_error: 429 slow down]",
        )

    _register_fake(monkeypatch, script, [])
    runtime = _runtime()
    out, fallback = await runtime._run_engine_attempt(
        specialist=_specialist(),
        delegation=_delegation(),
        worktree_path=tmp_path,
        message="x",
        trace=_Trace(),  # type: ignore[arg-type]
    )
    assert fallback is None
    assert out == "[chat error: provider_error: 429 slow down]"


# ---------------------------------------------------------------------------
# run(): selection event + fallback wiring through the real dispatcher
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_selects_engine_via_override_and_skips_fallback(
    monkeypatch, tmp_path: Path
):
    seen: list = []

    async def script(message, trace):
        return AgentResult(success=True, output="native reply")

    _register_fake(monkeypatch, script, seen)
    runtime = _runtime()
    trace = _Trace()
    out = await runtime.run(
        specialist=_specialist(harness="opencode"),
        delegation=_delegation(),
        worktree_path=tmp_path,
        message="hi",
        trace=trace,  # type: ignore[arg-type]
        harness="sweave-engine",
        project_dir=tmp_path,
    )
    assert out == "native reply"
    selected = trace.kinds("harness_selected")
    assert len(selected) == 1
    assert selected[0]["selected"] == "sweave-engine"
    assert selected[0]["source"] == "override"
    assert trace.kinds("fallback_used") == []


@pytest.mark.asyncio
async def test_run_fails_loud_on_engine_death_without_fallback(
    monkeypatch, tmp_path: Path
):
    """No automatic cross-harness fallback (user ruling 2026-09-14,
    removal executed same day): an engine-selected turn whose engine
    dies before any work fails LOUD with the engine error. The
    opencode path is never entered (no ``fallback_used`` trace, no
    second session, no double bill)."""
    _register_fake(
        monkeypatch, None, [], fail_spawn=RuntimeError("node gone")
    )
    runtime = _runtime()

    opencode_entered = False

    async def fake_send(
        self, body=None, trace=None, on_chunk=None, on_reasoning=None, **kwargs
    ):
        nonlocal opencode_entered
        opencode_entered = True
        return "opencode-fallback-output"

    runtime._send_message = fake_send  # type: ignore[assignment]
    trace = _Trace()
    out = await runtime.run(
        specialist=_specialist(harness="opencode"),
        delegation=_delegation(),
        worktree_path=tmp_path,
        message="hi",
        trace=trace,  # type: ignore[arg-type]
        harness="sweave-engine",
        project_dir=tmp_path,
    )
    assert "node gone" in out
    assert out.startswith("[chat error:")
    assert opencode_entered is False
    assert trace.kinds("fallback_used") == []


@pytest.mark.asyncio
async def test_run_mock_stays_opencode_without_override(tmp_path: Path):
    runtime = _runtime()

    async def fake_send(
        self, body=None, trace=None, on_chunk=None, on_reasoning=None, **kwargs
    ):
        return "mock-opencode-output"

    runtime._send_message = fake_send  # type: ignore[assignment]
    trace = _Trace()
    out = await runtime.run(
        specialist=_specialist(),  # record says sweave-engine…
        delegation=_delegation(),
        worktree_path=tmp_path,
        message="hi",
        trace=trace,  # type: ignore[arg-type]
        project_dir=tmp_path,
    )
    # …but the mock seam pins opencode so the suite never spawns node.
    assert out == "mock-opencode-output"
    assert trace.kinds("harness_selected")[0]["source"] == "mock"


@pytest.mark.asyncio
async def test_run_fails_loud_when_no_tier_matches(monkeypatch, tmp_path: Path):
    """Stripped fallback: no tier naming a registered harness (and no
    mock seam) fails the turn loud — nothing silently runs opencode."""
    monkeypatch.delenv("SWEAVE_MOCK_OPENCODE", raising=False)
    runtime = _runtime()
    trace = _Trace()
    out = await runtime.run(
        specialist=_specialist(harness="no-such-harness"),
        delegation=_delegation(),
        worktree_path=tmp_path,
        message="hi",
        trace=trace,  # type: ignore[arg-type]
        project_dir=tmp_path,
        harness=None,
        project_harness_default="also-unknown",
    )
    assert out.startswith("[chat error: harness_unresolved:")
    assert "no-such-harness" in out
    selected = trace.kinds("harness_selected")
    assert len(selected) == 1
    assert selected[0]["selected"] is None
    assert selected[0]["source"] == "unresolved"


@pytest.mark.asyncio
async def test_run_engine_attempt_forwards_on_reasoning(
    monkeypatch, tmp_path: Path
):
    """The runtime wires the chat loop's on_reasoning through to the
    engine send (protocol v2 thinking text reaches chat.thinking)."""
    captured: dict = {}

    class _Proc:
        _session_id = "eng_probe"

        async def send(
            self, message, on_chunk=None, trace=None, on_reasoning=None, **kw
        ):
            captured["cb"] = on_reasoning
            if on_reasoning is not None:
                # Same sync-or-async contract as the real send.
                res = on_reasoning("hmm")
                if hasattr(res, "__await__"):
                    await res
            return AgentResult(success=True, output="ok")

    class _Harness:
        name = ENGINE_HARNESS_NAME

        async def spawn(self, spec):
            return _Proc()

        async def attach(self, sid, spec):
            return _Proc()

        def get_default_tools(self):
            return []

        async def health_check(self):
            return True

    monkeypatch.setitem(
        harness_registry._harnesses, ENGINE_HARNESS_NAME, _Harness()
    )
    runtime = _runtime()
    trace = _Trace()
    got: list = []
    out, reason = await runtime._run_engine_attempt(
        specialist=_specialist(),
        delegation=_delegation(),
        worktree_path=tmp_path,
        message="hi",
        trace=trace,  # type: ignore[arg-type]
        project_dir=tmp_path,
        on_reasoning=got.append,
    )
    assert (out, reason) == ("ok", None)
    assert captured.get("cb") is not None
    assert got == ["hmm"]


# ---------------------------------------------------------------------------
# Journal-loss signal: fresh-done on an expected resume traces loud
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_engine_attempt_fresh_done_on_resume_traces_recreated(
    monkeypatch, tmp_path: Path
):
    """Attach expected a resume but the sidecar created fresh (lost
    journal): the turn's charter-less empty-history run must trace
    ``session_recreated_after_journal_loss``, never masquerade as a
    resume. Hygiene B5."""
    from sweave.harness.base import AgentResult

    seen: list = []

    async def script(message, trace):
        result = AgentResult(success=True, output="did it charter-less")
        result.metadata["session_fresh"] = True
        return result

    _register_fake(monkeypatch, script, seen)
    runtime = _runtime()
    trace = _Trace()
    delegation = _delegation()
    out, fallback = await runtime._run_engine_attempt(
        specialist=_specialist(),
        delegation=delegation,
        worktree_path=tmp_path,
        message="do the thing",
        trace=trace,  # type: ignore[arg-type]
        project_dir=tmp_path,
        permission_roots=[],
        session_id_getter=lambda: "eng_old_and_gone",
    )
    assert fallback is None
    assert out == "did it charter-less"
    kinds = [e for e, _ in trace.events]
    # The bind-time session_resumed stands (the binding was real);
    # the post-turn correction is the loud signal that it was amnesia.
    assert "session_recreated_after_journal_loss" in kinds


@pytest.mark.asyncio
async def test_engine_attempt_plain_resume_traces_resumed(
    monkeypatch, tmp_path: Path
):
    """Control: no freshness flag → the classic session_resumed trace."""
    from sweave.harness.base import AgentResult

    seen: list = []

    async def script(message, trace):
        return AgentResult(success=True, output="did it")

    _register_fake(monkeypatch, script, seen)
    runtime = _runtime()
    trace = _Trace()
    delegation = _delegation()
    out, fallback = await runtime._run_engine_attempt(
        specialist=_specialist(),
        delegation=delegation,
        worktree_path=tmp_path,
        message="do the thing",
        trace=trace,  # type: ignore[arg-type]
        project_dir=tmp_path,
        permission_roots=[],
        session_id_getter=lambda: "eng_old_and_fine",
    )
    assert fallback is None
    assert out == "did it"
    kinds = [e for e, _ in trace.events]
    assert "session_resumed" in kinds
    assert "session_recreated_after_journal_loss" not in kinds


# ---------------------------------------------------------------------------
# Two-bucket variant taxonomy: stripped effort classifies out-of-sync
# ---------------------------------------------------------------------------


def _script_with_stripped(stripped: dict):
    from sweave.harness.base import AgentResult

    async def script(message, trace):
        result = AgentResult(success=True, output="did it stripped")
        result.metadata["variant_stripped"] = stripped
        return result

    return script


def _advertise(monkeypatch, provider: str, model_id: str, values: list[str]) -> None:
    """The registry advertises ``values`` for this model, whatever the
    machine has. The real lookup reads the gitignored, generated
    models.yaml / models.meta.json at the repo root, so "advertised"
    held only on a dev machine that had synced them."""
    import sweave.models_variants as mv

    real = mv.effort_variants_for

    def fake(p, m, **kw):
        if (p, m) == (provider, model_id):
            return list(values)
        return real(p, m, **kw)

    monkeypatch.setattr(mv, "effort_variants_for", fake)


@pytest.mark.asyncio
async def test_variant_refused_verified_means_drift(monkeypatch, tmp_path: Path):
    """A registry-advertised value refused by the provider traces
    variant_refused {verified True, bucket out-of-sync} with a
    re-sync remedy — provider-side drift, not a mystery."""
    seen: list = []
    _advertise(monkeypatch, "opencode-go", "glm-5.3-flash", ["low", "high", "max"])
    _register_fake(monkeypatch, _script_with_stripped({"variant": "max", "fields": ["reasoning_effort"]}), seen)
    runtime = _runtime()
    trace = _Trace()
    delegation = _delegation()
    out, fallback = await runtime._run_engine_attempt(
        specialist=_specialist(),
        delegation=delegation,
        worktree_path=tmp_path,
        message="do the thing",
        trace=trace,  # type: ignore[arg-type]
        model_ref={"provider": "opencode-go", "model_id": "glm-5.3-flash",
                   "variant": "max"},
        project_dir=tmp_path,
        permission_roots=[],
        session_id_getter=lambda: "eng_old_1",
    )
    assert fallback is None
    assert out == "did it stripped"
    refused = [p for e, p in trace.events if e == "variant_refused"]
    assert len(refused) == 1
    assert refused[0]["value"] == "max"
    assert refused[0]["verified"] is True
    assert refused[0]["bucket"] == "out-of-sync"
    assert "sync" in refused[0]["remedy"]


@pytest.mark.asyncio
async def test_variant_refused_unverified_names_remedy(monkeypatch, tmp_path: Path):
    """An unadvertised value refused traces verified False with the
    advertised list (or custom-confirm) as remedy — knowledge gap,
    same out-of-sync bucket."""
    seen: list = []
    _register_fake(monkeypatch, _script_with_stripped({"variant": "bogus", "fields": ["reasoning_effort"]}), seen)
    runtime = _runtime()
    trace = _Trace()
    delegation = _delegation()
    out, fallback = await runtime._run_engine_attempt(
        specialist=_specialist(),
        delegation=delegation,
        worktree_path=tmp_path,
        message="do the thing",
        trace=trace,  # type: ignore[arg-type]
        model_ref={"provider": "opencode-go", "model_id": "glm-5.3-flash",
                   "variant": "bogus"},
        project_dir=tmp_path,
        permission_roots=[],
        session_id_getter=lambda: "eng_old_2",
    )
    assert fallback is None
    refused = [p for e, p in trace.events if e == "variant_refused"]
    assert len(refused) == 1
    assert refused[0]["verified"] is False
    assert refused[0]["bucket"] == "out-of-sync"


@pytest.mark.asyncio
async def test_no_strip_no_variant_event(monkeypatch, tmp_path: Path):
    """Control: no stripped signal, no variant_refused event."""
    from sweave.harness.base import AgentResult

    seen: list = []

    async def script(message, trace):
        return AgentResult(success=True, output="clean")

    _register_fake(monkeypatch, script, seen)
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
        session_id_getter=lambda: "eng_old_3",
    )
    assert (out, fallback) == ("clean", None)
    assert "variant_refused" not in [e for e, _ in trace.events]


@pytest.mark.asyncio
async def test_variant_refused_verified_claude(monkeypatch, tmp_path: Path):
    """Messages-flavor strip classifies identically: a refused
    registry-advertised Claude effort traces verified True."""
    seen: list = []
    _advertise(monkeypatch, "opencode", "claude-sonnet-4-6", ["low", "medium", "high"])
    _register_fake(monkeypatch, _script_with_stripped({"variant": "high", "fields": ["reasoning_effort"]}), seen)
    runtime = _runtime()
    trace = _Trace()
    out, fallback = await runtime._run_engine_attempt(
        specialist=_specialist(),
        delegation=_delegation(),
        worktree_path=tmp_path,
        message="do the thing",
        trace=trace,  # type: ignore[arg-type]
        model_ref={"provider": "opencode", "model_id": "claude-sonnet-4-6",
                   "variant": "high"},
        project_dir=tmp_path,
        permission_roots=[],
        session_id_getter=lambda: "eng_old_4",
    )
    assert fallback is None
    refused = [p for e, p in trace.events if e == "variant_refused"]
    assert len(refused) == 1
    assert refused[0]["verified"] is True
    assert refused[0]["bucket"] == "out-of-sync"


# ---------------------------------------------------------------------------
# v2/tasks override: validation helper + JobRunner transient channel
# ---------------------------------------------------------------------------


def test_harness_override_validation():
    from fastapi import HTTPException

    from sweave.web.routers.delegations import _validate_harness_override

    assert _validate_harness_override(None) is None
    assert _validate_harness_override("") is None
    assert _validate_harness_override("opencode") == "opencode"
    assert _validate_harness_override("sweave-engine") == "sweave-engine"
    try:
        _validate_harness_override("bogus-harness")
    except HTTPException as e:
        assert e.status_code == 400
    else:  # pragma: no cover
        raise AssertionError("expected HTTP 400 for unknown harness")


@pytest.mark.asyncio
async def test_submit_threads_harness_override_to_run(tmp_path: Path):
    """submit(harness=...) reaches SpecialistRuntime.run transiently."""
    from sweave.runtime.delegation_store import PerProjectDelegationStores
    from sweave.runtime.job_runner import JobRunner
    from sweave.tools import DelegateTaskTool

    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    stores = PerProjectDelegationStores()

    seen: list[dict] = []

    class _StubRuntime:
        async def run(self, **kwargs):
            seen.append(kwargs)
            return "stub-output"

    def _factory(name: str, project_name: str | None = None):
        return _specialist(name=name)

    runner = JobRunner(
        delegate_tool=DelegateTaskTool.__new__(DelegateTaskTool),
        delegation_stores=stores,
        traces_dir=tmp_path,
        project_dir_resolver=lambda _name: project_dir,
        specialist_runtime=_StubRuntime(),  # type: ignore[arg-type]
        specialist_factory=_factory,
        worktree_manager_factory=_wt_factory(),
    )
    d = await runner.submit(
        agent="worker", task="t", project_name="p", harness="sweave-engine"
    )
    terminal = await runner.wait(d.delegation_id, timeout=30)
    assert terminal is not None and terminal.status in ("review", "done")
    assert seen and seen[0].get("harness") == "sweave-engine"
    # The override is consumed, never persisted on the record.
    assert "harness" not in d.to_dict()
