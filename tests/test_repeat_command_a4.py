"""A4: the repeated-command detector's Python half
(HARNESS_HARDENING_PLAN A4 — the loop detector's first slice, nudge-only).

Questions pinned here:
- Does the run body carry ``repeat_command_threshold`` as an additive
  optional field (validated, no protocol bump — the max_subfolders
  precedent)? Owner: ``sweave.engine.protocol`` (validator mirror of
  serve.js) + ``sweave/harness/engine.py`` (metadata -> run body).
- Does the fold count the detector's trace events
  (``loop_repeat_asked`` / ``loop_repeat_answered``) into the two new
  watch fields, and does the watcher print a new ask once? Owners:
  ``sweave.stats.run_watch.fold_run`` (the fold), the ``Watcher.step``
  change detection (a consumer).

Unit tier: no node, no sidecar — the engine turn is faked with a
registered fake harness (the test_permissions_b2 pattern).
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from sweave.engine.protocol import (
    PROTOCOL_VERSION,
    RUN_REQUEST_OPTIONAL,
    RUN_REQUEST_REQUIRED,
    validate_run_request,
)

# ---------------------------------------------------------------------------
# The wire: additive run field, validated, no protocol bump
# ---------------------------------------------------------------------------

_BODY = {
    "session_id": "eng_x",
    "composed_prompt": "p",
    "tools": ["bash"],
    "permission_map": {},
    "model": {"provider": "prov", "model_id": "mid"},
    "turn_timeout": 10,
    "cwd": "C:/p",
}


def test_repeat_threshold_is_an_additive_run_field():
    assert "repeat_command_threshold" in RUN_REQUEST_OPTIONAL
    # No protocol bump: required fields unchanged, version still 4.
    assert PROTOCOL_VERSION == "4"
    assert "permission_map" in RUN_REQUEST_REQUIRED


def test_validate_run_request_checks_repeat_threshold():
    """int >= 2 when present (1 would ask on the first failing call);
    anything else is refused at the gate."""
    ok = validate_run_request({**_BODY, "repeat_command_threshold": 2})
    assert ok["repeat_command_threshold"] == 2
    assert validate_run_request({**_BODY, "repeat_command_threshold": 500})[
        "repeat_command_threshold"
    ] == 500
    for bad in ("many", True, 1, 0, -5, 1.5, None, [], {}):
        bad_body = dict(_BODY, repeat_command_threshold=bad)
        with pytest.raises(ValueError, match="repeat_command_threshold"):
            validate_run_request(bad_body)


def test_validate_run_request_tolerates_absent_repeat_threshold():
    """Absent = the engine's evidenced default of 5 — nothing rides."""
    assert "repeat_command_threshold" not in validate_run_request(dict(_BODY))


@pytest.mark.asyncio
async def test_harness_forwards_repeat_threshold_when_set(tmp_path: Path):
    """The runtime's threshold override lands on the /run body; absent
    or invalid metadata is omitted (older engines tolerate it either
    way, but the honest wire only carries a plain int >= 2)."""
    from sweave.engine.protocol import PROTOCOL_VERSION as _V
    from sweave.harness.base import AgentSpec, Message
    from sweave.harness.engine import SweaveEngineProcess

    seen: list[dict] = []

    class _FakeResp:
        status_code = 200
        headers = {"X-Sweave-Engine-Protocol": _V}

        def raise_for_status(self) -> None:
            pass

        async def aread(self) -> bytes:
            return b""

        async def aiter_lines(self):
            yield 'data: {"event": "done", "output": "ok"}'

    class _FakeCM:
        async def __aenter__(self):
            return _FakeResp()

        async def __aexit__(self, *a: object) -> bool:
            return False

    class _FakeClient:
        def stream(self, method: str, url: str, json=None, **kw):
            seen.append(json)
            return _FakeCM()

    spec = AgentSpec(
        name="o", role="o", model="", system_prompt="",
        worktree_path=tmp_path, memory_bank="", tools=[],
        env={}, harness="sweave-engine",
    )
    proc = SweaveEngineProcess(spec, "http://127.0.0.1:9", "eng_wire_a4")
    proc._client = _FakeClient()  # type: ignore[assignment]
    await proc.send(Message(type="user", content="hi",
                            metadata={"repeat_command_threshold": 2}))
    assert seen[0]["repeat_command_threshold"] == 2
    # Absent / junk metadata stays off the wire (the engine defaults).
    await proc.send(Message(type="user", content="hi", metadata={}))
    await proc.send(Message(type="user", content="hi",
                            metadata={"repeat_command_threshold": "many"}))
    await proc.send(Message(type="user", content="hi",
                            metadata={"repeat_command_threshold": 1}))
    assert "repeat_command_threshold" not in seen[1]
    assert "repeat_command_threshold" not in seen[2]
    assert "repeat_command_threshold" not in seen[3]


# ---------------------------------------------------------------------------
# The fold: the two new watch fields (present -> counted; absent -> zeros)
# ---------------------------------------------------------------------------

from sweave.stats.run_watch import fold_run  # noqa: E402


def _repeat_events():
    return [
        {"event": "loop_repeat_asked", "command": "timeout 35 node --test test/x.mjs",
         "count": 5, "outcome": "timed_out", "threshold": 5},
        {"event": "loop_repeat_answered", "answer": "keep"},
        {"event": "loop_repeat_asked", "command": "timeout 35 node --test test/y.mjs",
         "count": 2, "outcome": "exit 1", "threshold": 2},
        {"event": "loop_repeat_answered", "answer": "stop"},
    ]


def test_fold_counts_repeat_asked_and_answered():
    out = fold_run(_repeat_events())
    assert out["repeat_command_asked"] == 2
    assert out["repeat_command_answered"] == 2
    # last_repeat names the CURRENT loop (the newest ask).
    assert out["last_repeat"]["command"] == "timeout 35 node --test test/y.mjs"
    assert out["last_repeat"]["count"] == 2
    assert out["last_repeat"]["outcome"] == "exit 1"


def test_fold_repeat_fields_are_zero_when_absent():
    out = fold_run([])
    assert out["repeat_command_asked"] == 0
    assert out["repeat_command_answered"] == 0
    assert out["last_repeat"] is None


def test_fold_survives_malformed_repeat_rows():
    """A bad row never breaks the fold (the fold's standing rule)."""
    out = fold_run([
        {"event": "loop_repeat_asked"},  # no fields
        "not a dict",
        {"event": "loop_repeat_answered"},
    ])
    assert out["repeat_command_asked"] == 1
    assert out["repeat_command_answered"] == 1
    # The ask carried nothing nameable.
    assert out["last_repeat"] == {"command": None, "count": None, "outcome": None}


# ---------------------------------------------------------------------------
# The watcher: a new ask prints once (and nothing on an unchanged poll)
# ---------------------------------------------------------------------------

_WATCH = Path(__file__).resolve().parents[1] / "scripts" / "watch_run.py"
_spec = importlib.util.spec_from_file_location("watch_run_a4", _WATCH)
watch_run = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(watch_run)


def _row(**kw):
    base = {
        "delegation_id": "abcdef123456", "agent": "eng", "status": "running",
        "steps": 10, "input_tokens": 1_000_000, "cache_share": 0.8,
        "recent_cache_share": 0.8, "tool_calls": 10, "bash_calls": 5,
        "asks": 0, "pending": None, "top_command": None, "idle_seconds": 5,
        "wall_seconds": 600, "ceiling_asked": 0, "masked_failures": 0,
        "repeat_command_asked": 0, "repeat_command_answered": 0,
        "last_repeat": None, "ended": None,
    }
    base.update(kw)
    return base


def test_watcher_prints_a_new_repeat_ask_once():
    w = watch_run.Watcher()
    w.step({"delegations": [_row()]})
    asked_row = _row(
        repeat_command_asked=1, last_repeat={
            "command": "timeout 35 node --test test/x.mjs", "count": 5,
            "outcome": "timed_out",
        },
    )
    lines = w.step({"delegations": [asked_row]})
    assert lines == [
        "loop: 123456 eng same command 5x (timed_out) — asked keep/stop: "
        "timeout 35 node --test test/x.mjs"
    ]
    # Same counts on the next poll: nothing.
    assert w.step({"delegations": [asked_row]}) == []
    # A further ask prints again.
    nxt = _row(
        repeat_command_asked=2, last_repeat={
            "command": "npm test", "count": 3, "outcome": "exit 1",
        },
    )
    assert w.step({"delegations": [nxt]}) != []


def test_watcher_prints_the_repeat_answer_once():
    w = watch_run.Watcher()
    w.step({"delegations": [_row()]})
    lines = w.step({"delegations": [_row(repeat_command_asked=1, repeat_command_answered=1)]})
    assert "loop: 123456 eng repeat answer recorded" in lines
    assert w.step({"delegations": [_row(repeat_command_asked=1, repeat_command_answered=1)]}) == []
