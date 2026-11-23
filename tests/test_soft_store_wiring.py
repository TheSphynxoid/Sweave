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


def test_lifespan_wires_the_permissions_reader_into_the_runtime(tmp_home):
    """B2: the runtime reads the per-project permission knobs through
    the one effective-config reader
    (``ConfigManager.get_for_project(dir).permissions``), the same
    injected-reader pattern as ``model_meta`` above. Unwired, every
    turn would silently take the global defaults and a project
    overlay's ``permissions.folder_scope: false`` would never reach
    the engine (the A3 lesson again)."""
    from sweave.web.server import app

    with TestClient(app):
        state = app.state.app_state
        rt = state.job_runner.specialist_runtime
        assert callable(rt.permissions_config)
        # The reader resolves through the same config manager the app
        # serves: calling it returns the effective PermissionsConfig
        # for a directory (defaults when the dir has no overlay).
        resolved = rt.permissions_config(None)
        assert resolved.folder_scope is True
        # The breadth limit defaults to 64 (the guard itself is an
        # invariant — no knob; the limit is the per-project knob).
        assert resolved.max_subfolders_for_folder_grant == 64
        # It is the live reader, not a copy: a project overlay written
        # after wiring is visible on the next call (fresh overlay read
        # per resolution, two-file ruling).
        from pathlib import Path

        import yaml

        proj = Path(tmp_home) / "wired-proj"
        (proj / ".sweave").mkdir(parents=True)
        (proj / ".sweave" / "config.yaml").write_text(
            yaml.safe_dump(
                {
                    "permissions": {
                        "folder_scope": False,
                        "max_subfolders_for_folder_grant": 4,
                    }
                }
            ),
            encoding="utf-8",
        )
        wired = rt.permissions_config(proj)
        assert wired.folder_scope is False
        assert wired.max_subfolders_for_folder_grant == 4
        assert rt.permissions_config(None).folder_scope is True
