"""A3b — no default step ceiling; the per-project cost knob sets one.

HARNESS_HARDENING_PLAN ruling 4 (user-locked 2026-11-23): no default
step ceiling. A per-project knob (``limits.max_steps`` in the global
config or the project overlay ``{project}/.sweave/config.yaml``) may
set one; a set ceiling asks keep/stop and never kills.

Owner split: the overlay owns the knob (``LimitsConfig``); the runtime
resolves it per turn through the lifespan-injected reader
(``SpecialistRuntime.limits_config``) and sends ``max_steps`` on the
message only when set; the engine enforces it (``loop.js``), and the
trip itself is the existing ceiling flow (``_ceiling_hold``).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from sweave.harness.base import harness_registry
from tests.test_permissions_b2 import (
    ENGINE_HARNESS_NAME,
    _delegation,
    _FakeEngineHarness,
    _runtime,
    _specialist,
    _Trace,
)


@pytest.fixture
def fake_engine(monkeypatch):
    seen: list = []

    def _install():
        monkeypatch.setitem(
            harness_registry._harnesses, ENGINE_HARNESS_NAME, _FakeEngineHarness(seen)
        )
        return seen

    return _install


def test_limits_default_is_no_ceiling():
    from sweave.config.schemas import LimitsConfig, SweaveConfig

    assert LimitsConfig().max_steps is None
    assert SweaveConfig().limits.max_steps is None


@pytest.mark.parametrize("bad", [0, -3, True, 1.5, "200"])
def test_limits_rejects_a_bad_ceiling(bad):
    from pydantic import ValidationError

    from sweave.config.schemas import LimitsConfig

    with pytest.raises(ValidationError):
        LimitsConfig(max_steps=bad)


def test_limits_accepts_a_positive_ceiling():
    from sweave.config.schemas import LimitsConfig

    assert LimitsConfig(max_steps=400).max_steps == 400


@pytest.mark.asyncio
async def test_set_ceiling_reaches_the_message(fake_engine, tmp_path: Path):
    seen = fake_engine()
    runtime = _runtime()

    from sweave.config.schemas import LimitsConfig

    runtime.limits_config = lambda _p: LimitsConfig(max_steps=250)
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
    assert seen[0].metadata["max_steps"] == 250


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", ["unwired", "none", "default", "boom"])
async def test_no_ceiling_sends_nothing(fake_engine, tmp_path: Path, reader):
    """Unset (or an unwired / failing reader) = no ceiling: nothing on
    the wire, so the engine runs without one."""
    seen = fake_engine()
    runtime = _runtime()

    from sweave.config.schemas import LimitsConfig

    def _boom(_p):
        raise RuntimeError("bad overlay")

    if reader == "none":
        runtime.limits_config = lambda _p: None
    elif reader == "default":
        runtime.limits_config = lambda _p: LimitsConfig()
    elif reader == "boom":
        runtime.limits_config = _boom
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
    assert "max_steps" not in seen[0].metadata


def test_lifespan_wires_the_limits_reader(tmp_home):
    """The reader is the live per-project one (the A3 lesson: a knob
    unwired in the lifespan silently never reaches the engine)."""
    import yaml
    from fastapi.testclient import TestClient

    from sweave.web.server import app

    with TestClient(app):
        rt = app.state.app_state.job_runner.specialist_runtime
        assert callable(rt.limits_config)
        assert rt.limits_config(None).max_steps is None
        proj = Path(tmp_home) / "limited-proj"
        (proj / ".sweave").mkdir(parents=True)
        (proj / ".sweave" / "config.yaml").write_text(
            yaml.safe_dump({"limits": {"max_steps": 120}}), encoding="utf-8"
        )
        assert rt.limits_config(proj).max_steps == 120
