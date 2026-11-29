"""History summary point as a setting (cost pass, 2026-11-29).

Question pinned here: at how many tokens of history does an engine turn
summarise, and who decides? User ruling 2026-11-29: keep today's point
(40% of the model's context: 400k on a 1M model) as the default and make
it a setting you can override in Settings (and per project, like
``max_steps``).

Owners:
- the knob: ``LimitsConfig.compact_at_tokens`` (global ``limits:`` and
  the project overlay; ``None`` = the model-derived default);
- the conversion to the engine's existing ``history_fraction`` run
  field: ``history_fraction_for`` in ``sweave/runtime/specialist_runtime.py``
  (it mirrors two engine constants, pinned equal below);
- the engine's compaction trigger itself: ``compactionPlan`` in
  ``sweave-engine/src/sessions.js`` (unchanged).
"""

from __future__ import annotations

import re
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

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def fake_engine(monkeypatch):
    def _install():
        seen: list = []
        monkeypatch.setitem(
            harness_registry._harnesses, ENGINE_HARNESS_NAME, _FakeEngineHarness(seen)
        )
        return seen

    return _install


# -- the knob -----------------------------------------------------------------


def test_default_is_unset():
    from sweave.config.schemas import LimitsConfig, SweaveConfig

    assert LimitsConfig().compact_at_tokens is None
    assert SweaveConfig().limits.compact_at_tokens is None


@pytest.mark.parametrize("bad", [0, -5, 999, True, 1.5, "400000"])
def test_rejects_a_bad_value(bad):
    from pydantic import ValidationError

    from sweave.config.schemas import LimitsConfig

    with pytest.raises(ValidationError):
        LimitsConfig(compact_at_tokens=bad)


def test_accepts_a_token_count():
    from sweave.config.schemas import LimitsConfig

    assert LimitsConfig(compact_at_tokens=150_000).compact_at_tokens == 150_000


# -- the conversion -----------------------------------------------------------


def test_engine_constants_match_the_python_mirror():
    """Drift guard: the conversion mirrors the engine's trigger maths."""
    from sweave.runtime import specialist_runtime as sr

    js = (REPO / "sweave-engine" / "src" / "sessions.js").read_text(encoding="utf-8")
    at = re.search(r"export const COMPACT_AT_FRACTION = ([0-9.]+);", js)
    frac = re.search(r"export const HISTORY_CONTEXT_FRACTION = ([0-9.]+);", js)
    assert at and frac
    assert float(at.group(1)) == sr.ENGINE_COMPACT_AT_FRACTION
    assert float(frac.group(1)) == sr.ENGINE_HISTORY_CONTEXT_FRACTION


def test_default_point_is_400k_on_a_1m_model():
    from sweave.runtime.specialist_runtime import default_compact_at_tokens

    assert default_compact_at_tokens(1_000_000) == 400_000
    assert default_compact_at_tokens(200_000) == 80_000
    assert default_compact_at_tokens(None) is None


def test_fraction_for_a_set_point():
    from sweave.runtime.specialist_runtime import history_fraction_for

    # 0.8 * fraction * 1M = 150k  ->  fraction = 0.1875
    assert history_fraction_for(150_000, 1_000_000) == pytest.approx(0.1875)
    # Above the largest point the engine allows (0.8 of the window): clamped.
    assert history_fraction_for(2_000_000, 1_000_000) == 1.0
    # Unset or unknown window: nothing to send (the engine default stands).
    assert history_fraction_for(None, 1_000_000) is None
    assert history_fraction_for(150_000, None) is None


# -- the wire -----------------------------------------------------------------


async def _metadata(seen, tmp_path: Path, runtime) -> dict:
    out, fallback = await runtime._run_engine_attempt(
        specialist=_specialist(),
        delegation=_delegation(),
        worktree_path=tmp_path,
        message="do the thing",
        trace=_Trace(),  # type: ignore[arg-type]
        project_dir=tmp_path,
        permission_roots=[],
        model_ref={"provider": "p", "model_id": "m"},
    )
    assert fallback is None
    return seen[0].metadata


@pytest.mark.asyncio
async def test_set_point_reaches_the_message(fake_engine, tmp_path: Path):
    from sweave.config.schemas import LimitsConfig

    seen = fake_engine()
    runtime = _runtime()
    runtime.model_meta = lambda _id: {"limit": {"context": 1_000_000}}
    runtime.limits_config = lambda _p: LimitsConfig(compact_at_tokens=150_000)
    meta = await _metadata(seen, tmp_path, runtime)
    assert meta["context_limit"] == 1_000_000
    assert meta["history_fraction"] == pytest.approx(0.1875)


@pytest.mark.asyncio
async def test_unset_point_sends_no_fraction(fake_engine, tmp_path: Path):
    from sweave.config.schemas import LimitsConfig

    seen = fake_engine()
    runtime = _runtime()
    runtime.model_meta = lambda _id: {"limit": {"context": 1_000_000}}
    runtime.limits_config = lambda _p: LimitsConfig()
    meta = await _metadata(seen, tmp_path, runtime)
    assert "history_fraction" not in meta


@pytest.mark.asyncio
async def test_failing_reader_sends_no_fraction(fake_engine, tmp_path: Path):
    seen = fake_engine()
    runtime = _runtime()
    runtime.model_meta = lambda _id: {"limit": {"context": 1_000_000}}

    def boom(_p):
        raise RuntimeError("bad overlay")

    runtime.limits_config = boom
    meta = await _metadata(seen, tmp_path, runtime)
    assert "history_fraction" not in meta


# -- writing it ---------------------------------------------------------------


def _manager(tmp_path: Path, monkeypatch):
    from sweave.config.manager import ConfigManager

    monkeypatch.chdir(tmp_path)
    path = tmp_path / "config.yaml"
    path.write_text("limits:\n  max_steps: 300\ngit:\n  token: ''\n", encoding="utf-8")
    return ConfigManager(config_path=path), path


def test_set_limits_writes_and_keeps_other_fields(tmp_path: Path, monkeypatch):
    cm, path = _manager(tmp_path, monkeypatch)
    cm.set_limits(compact_at_tokens=150_000)
    assert cm.get().limits.compact_at_tokens == 150_000
    assert cm.get().limits.max_steps == 300
    text = path.read_text(encoding="utf-8")
    assert "git:" in text and text.count("limits:") == 1
    cm.set_limits(compact_at_tokens=None)
    assert cm.get().limits.compact_at_tokens is None
    assert cm.get().limits.max_steps == 300


def test_set_limits_refuses_a_bad_value(tmp_path: Path, monkeypatch):
    cm, path = _manager(tmp_path, monkeypatch)
    before = path.read_text(encoding="utf-8")
    with pytest.raises(ValueError):
        cm.set_limits(compact_at_tokens=10)
    assert path.read_text(encoding="utf-8") == before


# -- the route ----------------------------------------------------------------


@pytest.fixture
def client(tmp_path, monkeypatch):
    from pathlib import Path as PathCls

    from fastapi.testclient import TestClient

    # The server's ConfigManager reads a cwd-relative config.yaml: run in
    # tmp so the writes never reach the repo's real config (GOTCHAS).
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(PathCls, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("SWEAVE_MOCK_OPENCODE", "1")
    from sweave.web.server import app

    with TestClient(app) as c:
        cm = app.state.app_state.config_manager
        assert Path(cm.config_path).resolve().parent == tmp_path.resolve()
        yield c


def test_history_route_round_trips(client):
    r = client.get("/api/config/history")
    assert r.status_code == 200, r.text
    assert r.json() == {"compact_at_tokens": None, "default_share_of_context": 0.4}
    r = client.put("/api/config/history", json={"compact_at_tokens": 150000})
    assert r.status_code == 200, r.text
    assert r.json()["compact_at_tokens"] == 150000
    assert client.get("/api/config/history").json()["compact_at_tokens"] == 150000
    r = client.put("/api/config/history", json={"compact_at_tokens": None})
    assert r.json()["compact_at_tokens"] is None


@pytest.mark.parametrize("bad", [10, -1, "150000", True, 1.5])
def test_history_route_refuses_bad_values(client, bad):
    r = client.put("/api/config/history", json={"compact_at_tokens": bad})
    assert r.status_code == 400, r.text
    assert client.get("/api/config/history").json()["compact_at_tokens"] is None


def test_history_route_ignores_absent_field(client):
    client.put("/api/config/history", json={"compact_at_tokens": 200000})
    r = client.put("/api/config/history", json={})
    assert r.status_code == 200
    assert r.json()["compact_at_tokens"] == 200000
