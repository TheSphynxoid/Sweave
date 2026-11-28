"""Test tiers: the pyramid, assigned per file at collection time.

Three tiers, applied as markers by ``pytest_collection_modifyitems`` in
``tests/conftest.py``:

- ``unit``: in-process. No git, node, npm, subprocess or sidecar. This is the
  default: a file listed nowhere below is a unit file.
- ``integration``: runs a real git repo, the Node sidecar, a subprocess or
  another real process boundary.
- ``web``: shells the sweave-web npm toolchain (vitest, build, tsc,
  Playwright). These repeat the web gate (`cd sweave-web && npm test`), so
  the default run skips them (``addopts`` in pyproject). Run them with
  ``-m web``.

Adding a test file that spawns git/node/npm or a subprocess? List it here.
A single test can override its file with ``@pytest.mark.integration`` (or
``unit`` / ``web``); an explicit tier marker always wins.

The list was generated on 2026-11-22 from the files that use subprocess,
git, node or the sidecar helpers, then kept by hand.
"""

from __future__ import annotations

TIERS = ("unit", "integration", "web")

WEB_FILES = frozenset({
    "test_m1_9_step1_design_system",
    "test_m1_9_step2_chat",
    "test_m1_9_step3_children",
    "test_m1_9_step4_e2e",
})

INTEGRATION_FILES = frozenset({
    "test_ask_human_batch",
    "test_attribution",
    "test_change_attribution",
    "test_change_log_wiring",
    "test_chat_envelope",
    "test_engine_chat",
    "test_engine_failure_cap",
    "test_engine_go_provider",
    "test_engine_history_hygiene",
    "test_engine_messages",
    "test_engine_protocol",
    "test_engine_providers",
    "test_engine_responses",
    "test_engine_retry",
    "test_engine_sidecar_spawn",
    "test_engine_todo_durability",
    "test_engine_tool_failure",
    "test_engine_tools",
    "test_engine_zen_provider",
    "test_fix_lineage",
    "test_job_runner",
    "test_m1_12_permission_bridge",
    "test_m1_3_step3_job_runner_integration",
    "test_m1_3_step5_live_gate",
    "test_m1_4_5_step1_model_ref_contract",
    "test_m1_6_step1_mcp_server",
    "test_m1_7_step1_per_session_orchestrator_binding",
    "test_m1_7_step4_transcript",
    "test_m1_8_step1_harness_streaming_callback",
    "test_m1_9_step1_parts_model_trace",
    "test_m1_9_step2_hardening_bundle",
    "test_m1_9_step3_ask_human",
    "test_m1_9_step5_live_scene_smoke",
    "test_orchestrator_writes",
    "test_platform_no_window",
    "test_project_config",
    "test_r4_0_wire_shape",
    "test_review_bundle",
    "test_review_packet",
    "test_security_secrets",
    "test_serve_runner",
    "test_session_change_log",
    "test_session_legacy",
    "test_session_mode",
    "test_session_undo",
    "test_snapshot_retention",
    "test_specialist_runtime",
    "test_stop_session_bind",
    "test_task_worktrees",
    "test_thinking_capture",
    "test_tool_cards",
    "test_tool_cards_2b",
    "test_tool_lifecycle_2c",
    "test_undo_apply_cursor",
    "test_versioning",
    "test_worktree_snapshots",
})


def tier_for(module: str) -> str:
    """Tier of a test module by its bare name (``test_foo``)."""
    if module in WEB_FILES:
        return "web"
    if module in INTEGRATION_FILES:
        return "integration"
    return "unit"
