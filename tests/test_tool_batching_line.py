"""The tool-batching line on engine turns (cost pass, 2026-11-29).

Question pinned here: does every engine turn that can call tools tell
the model that independent calls may share one step? Evidence for it:
in the six largest dogfood specialist traces, 97% of steps carried
exactly one tool call (430/436, 291/300, 308/321, ...), while the
engine already runs a step's non-conflicting calls side by side
(``callsConflict`` in ``sweave-engine/src/loop.js``). Every step
re-reads the whole history, so a merged step saves one full re-read.

Owner: ``SpecialistRuntime._run_engine_attempt`` composes the final
prompt (the same place as the scratch-folder line). A compact-only run
calls no tools and gets no line.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from sweave.engine.protocol import ENGINE_HARNESS_NAME
from sweave.harness.base import harness_registry
from sweave.runtime.specialist_runtime import TOOL_BATCHING_LINE
from tests.test_permissions_b2 import (
    _delegation,
    _FakeEngineHarness,
    _runtime,
    _specialist,
    _Trace,
)


@pytest.fixture
def fake_engine(monkeypatch):
    def _install():
        seen: list = []
        monkeypatch.setitem(
            harness_registry._harnesses, ENGINE_HARNESS_NAME, _FakeEngineHarness(seen)
        )
        return seen

    return _install


async def _prompt(seen, tmp_path: Path, **kw) -> str:
    runtime = _runtime()
    out, fallback = await runtime._run_engine_attempt(
        delegation=_delegation(),
        worktree_path=tmp_path,
        message="do the thing",
        trace=_Trace(),  # type: ignore[arg-type]
        project_dir=tmp_path,
        permission_roots=[],
        **kw,
    )
    assert fallback is None
    return seen[0].content


@pytest.mark.asyncio
async def test_specialist_turn_gets_the_batching_line(fake_engine, tmp_path: Path):
    seen = fake_engine()
    text = await _prompt(seen, tmp_path, specialist=_specialist())
    assert TOOL_BATCHING_LINE in text
    assert text.startswith("do the thing")


@pytest.mark.asyncio
async def test_orchestrator_turn_gets_the_batching_line(fake_engine, tmp_path: Path):
    seen = fake_engine()
    text = await _prompt(
        seen, tmp_path, specialist=_specialist(name="orchestrator", is_orchestrator=True)
    )
    assert TOOL_BATCHING_LINE in text


@pytest.mark.asyncio
async def test_compact_run_gets_no_batching_line(fake_engine, tmp_path: Path):
    seen = fake_engine()
    text = await _prompt(seen, tmp_path, specialist=_specialist(), compact={})
    assert TOOL_BATCHING_LINE not in text


def test_the_line_says_independent_and_same_step():
    # Dependent calls must stay sequential: the line may only invite
    # batching of calls that don't need each other's results.
    low = TOOL_BATCHING_LINE.lower()
    assert "independent" in low
    assert "same step" in low
