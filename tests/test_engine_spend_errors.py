"""Spend limits Task 5: engine protocol v5 and the spend error codes.

Question: what does the engine<->orchestrator contract say about the
pre-call spend gate? Owner: ``sweave/engine/protocol.py`` (version,
run fields, error codes, trace vocabulary; ``serve.js`` mirrors the
version); the shipped ``sweave-harness`` skill tells agents what a
spend failure means (same commit, AGENTS.md delegation-contract rule).
"""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

SPEND_CODES = ("spend_halted", "spend_stopped", "spend_unpriced", "spend_gate_unreachable")


def _run_body(**extra):
    body = {
        "session_id": "eng_s", "composed_prompt": "p", "tools": ["read"],
        "permission_map": {}, "model": {"provider": "p", "model_id": "m"},
        "turn_timeout": 60.0, "cwd": ".",
    }
    body.update(extra)
    return body


def test_protocol_is_v5_and_names_the_spend_codes():
    from sweave.engine.protocol import PROTOCOL_VERSION, SPEND_ERRORS

    assert PROTOCOL_VERSION == "6"
    assert SPEND_ERRORS == SPEND_CODES


def test_serve_js_mirrors_the_version():
    js = (Path(__file__).resolve().parents[1] / "sweave-engine" / "src" / "serve.js").read_text(
        encoding="utf-8"
    )
    assert 'const PROTOCOL_VERSION = "6";' in js


def test_v4_engine_is_refused():
    from sweave.engine.protocol import ProtocolMismatch, check_protocol_version

    with pytest.raises(ProtocolMismatch):
        check_protocol_version("4")


def test_spend_gate_run_field_must_be_bool():
    from sweave.engine.protocol import RUN_REQUEST_OPTIONAL, validate_run_request

    assert "spend_gate" in RUN_REQUEST_OPTIONAL
    validate_run_request(_run_body(spend_gate=True))
    with pytest.raises(ValueError, match="spend_gate"):
        validate_run_request(_run_body(spend_gate="yes"))


def test_spend_events_are_trace_vocabulary():
    from sweave.engine.protocol import TRACE_EVENT_NAMES

    assert "spend.waiting" in TRACE_EVENT_NAMES
    assert "spend.resumed" in TRACE_EVENT_NAMES


@pytest.mark.parametrize("code", SPEND_CODES)
def test_spend_errors_are_not_ceiling_trips(code):
    from sweave.runtime.delegation_store import is_ceiling_trip_error

    assert not is_ceiling_trip_error(f"[chat error: {code}: Global spending limit reached]")


def test_skill_names_every_spend_code():
    from sweave.chat.context import read_skill_body

    body = read_skill_body("sweave-harness", Path(tempfile.gettempdir()))
    assert body is not None
    for code in SPEND_CODES:
        assert code in body, f"skill does not explain {code}"
