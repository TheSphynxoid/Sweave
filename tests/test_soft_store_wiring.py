"""The runner's soft holds see the production escalation store
(HARNESS_HARDENING_PLAN A3: the ceiling bypass).

Question: when a specialist trips the iteration ceiling in a real
server, does the runner file the keep/stop question?
Owner: ``state.escalation_store`` (built in ``server.lifespan``) is the
one store; ``ChatLoop.escalation_store`` and
``SpecialistRuntime.escalation_store`` are its projections, and
``JobRunner._soft_store()`` reads the runtime's. Evidence: in the
Step 3 dogfood run (2026-11-23) a specialist died at 300 steps with no
``turn_ceiling_asked`` and no escalation record, 8 ms after the trip:
the lifespan handed the store to the chat loop only, so every
runner-side hold (ceiling, pulsed re-run, soft limit, the M1.12
stall/permission bridge) took its "no store" bypass in production
while unit tests injected the store directly.
"""

from __future__ import annotations

from fastapi.testclient import TestClient


def test_lifespan_wires_one_escalation_store_into_every_consumer(tmp_home):
    from sweave.web.server import app

    with TestClient(app):
        state = app.state.app_state
        store = state.escalation_store
        assert store is not None
        assert state.chat_loop.escalation_store is store
        assert state.job_runner.specialist_runtime.escalation_store is store
        assert state.job_runner._soft_store() is store


def test_lifespan_wires_the_model_registry_into_the_runtime(tmp_home):
    """Step R: the runtime reads ``limit.context`` through the one
    registry reader (``ConfigManager.get_model_meta``); unwired, every
    turn would silently fall back to the engine constants (the A3
    lesson: pin production wiring with a real lifespan)."""
    from sweave.web.server import app

    with TestClient(app):
        state = app.state.app_state
        rt = state.job_runner.specialist_runtime
        assert rt.model_meta == state.config_manager.get_model_meta
