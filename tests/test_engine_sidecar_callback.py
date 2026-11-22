"""A sidecar is adopted only by the server it calls back to (2026-11-22).

Live incident: a second server (``run.py --port 8088``) adopted the sidecar
the :8100 server had spawned. The sidecar's callback URL is fixed at spawn
(``SWEAVE_API_URL`` in its env, read by ``sweave.js``), so every ``defer``
from the 8088 session went to 8100 and 404'd.

Owner of "which server answers this sidecar's callbacks": the env the
sidecar was spawned with. The tracking file records it (``api_url``) and
the sweep consults it; it never infers it from the port.

Hermetic: no node, no sockets; the sweep's probes are injected seams.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

import sweave.harness.engine as eng
from sweave.engine.protocol import PROTOCOL_VERSION

OURS = "http://127.0.0.1:8088"
THEIRS = "http://127.0.0.1:8100"


@pytest.fixture
def tracking(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "engine-sidecar.json"
    monkeypatch.setattr(eng, "_sidecar_tracking_path", lambda: path)
    monkeypatch.setattr(eng, "_sidecar", None)
    monkeypatch.setenv("SWEAVE_API_URL", OURS)
    return path


def _entry(pid: int, port: int, owner: int, api_url: str | None) -> dict:
    e = {"pid": pid, "port": port, "owner_pid": owner}
    if api_url is not None:
        e["api_url"] = api_url
    return e


def _write_entries(path: Path, *entries: dict) -> None:
    path.write_text(json.dumps({
        "version": 2,
        "sidecars": {e.get("api_url", ""): e for e in entries},
    }), encoding="utf-8")


def _healthy(port):
    return True, PROTOCOL_VERSION


def test_callback_url_mirrors_sweave_js(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SWEAVE_API_URL", "http://127.0.0.1:8088/")
    assert eng._callback_url() == "http://127.0.0.1:8088"
    monkeypatch.delenv("SWEAVE_API_URL")
    monkeypatch.delenv("SWEAVE_HOST", raising=False)
    monkeypatch.delenv("SWEAVE_PORT", raising=False)
    assert eng._callback_url() == "http://127.0.0.1:8100"
    monkeypatch.setenv("SWEAVE_HOST", "0.0.0.0")
    monkeypatch.setenv("SWEAVE_PORT", "9000")
    assert eng._callback_url() == "http://0.0.0.0:9000"


def test_live_server_sidecar_with_other_callback_is_not_adopted(tracking: Path):
    """The incident: healthy, right protocol, owner alive -- but it calls
    back to another server. Not ours: no adopt, no kill, entry kept."""
    _write_entries(tracking, _entry(41492, 63279, 36408, THEIRS))
    kills: list[int] = []
    out = eng.sweep_stale_sidecar(
        _is_alive=lambda pid: True, _health=_healthy,
        _cmdline=lambda pid: "node serve.js --port 0", _kill=kills.append,
    )
    assert out is None
    assert eng._sidecar is None
    assert kills == []
    assert THEIRS in eng._read_sidecar_entries()


def test_legacy_entry_without_api_url_is_not_adopted_from_a_live_owner(
    tracking: Path,
):
    """Pre-fix files carry no api_url: who it calls back to is unknown,
    so it is never adopted while its owner lives."""
    tracking.write_text(json.dumps(
        {"pid": 41492, "port": 63279, "owner_pid": 36408}), encoding="utf-8")
    kills: list[int] = []
    out = eng.sweep_stale_sidecar(
        _is_alive=lambda pid: True, _health=_healthy,
        _cmdline=lambda pid: "node serve.js --port 0", _kill=kills.append,
    )
    assert out is None
    assert eng._sidecar is None
    assert kills == []
    assert tracking.exists()


def test_orphan_with_other_callback_is_reaped(tracking: Path):
    """Owner dead: the sidecar calls back to nobody we know. Adopting it
    would misroute every callback, so reap it and spawn fresh."""
    _write_entries(tracking, _entry(1111, 57259, 9999, THEIRS))
    kills: list[int] = []
    out = eng.sweep_stale_sidecar(
        _is_alive=lambda pid: pid == 1111, _health=_healthy,
        _cmdline=lambda pid: "node C:\\x\\sweave-engine\\src\\serve.js",
        _kill=kills.append,
    )
    assert out is None
    assert kills == [1111]
    assert not tracking.exists()


def test_own_callback_survivor_is_adopted_and_reowned(tracking: Path):
    """Crash survivor of a previous run on OUR address: adopt, and take
    ownership so a third server never reaps it as an orphan."""
    _write_entries(tracking, _entry(1111, 57259, 9999, OURS))
    out = eng.sweep_stale_sidecar(
        _is_alive=lambda pid: pid == 1111, _health=_healthy,
        _kill=lambda pid: pytest.fail("must not kill"),
    )
    assert out == "http://127.0.0.1:57259"
    assert eng._sidecar is not None and eng._sidecar.process is None
    assert eng._read_sidecar_entries()[OURS]["owner_pid"] == os.getpid()


def test_two_servers_keep_two_slots(tracking: Path):
    """A spawn writes its own slot and keeps the other server's; a
    shutdown prunes only its own pid."""
    _write_entries(tracking, _entry(41492, 63279, 36408, THEIRS))
    eng._write_sidecar_tracking(5555, "http://127.0.0.1:61000")
    entries = eng._read_sidecar_entries()
    assert entries[THEIRS]["pid"] == 41492
    assert entries[OURS] == {
        "pid": 5555, "port": 61000, "owner_pid": os.getpid(), "api_url": OURS,
    }
    eng._prune_sidecar_tracking(expected_pid=5555)
    assert set(eng._read_sidecar_entries()) == {THEIRS}


def test_sweep_keeps_other_slots_while_reaping_ours(tracking: Path):
    """Reaping one dead-owner slot leaves a live server's slot intact."""
    _write_entries(
        tracking,
        _entry(41492, 63279, 36408, THEIRS),
        _entry(1111, 57259, 9999, OURS),
    )
    kills: list[int] = []
    out = eng.sweep_stale_sidecar(
        _is_alive=lambda pid: pid in (36408, 41492, 1111),
        _health=lambda port: (False, None),
        _cmdline=lambda pid: "node serve.js --port 0",
        _kill=kills.append,
    )
    assert out is None
    assert kills == [1111]
    assert set(eng._read_sidecar_entries()) == {THEIRS}
