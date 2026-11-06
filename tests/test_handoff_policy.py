"""Session handoff v1: ``handoff_policy`` config field + resolver.

Resolution order: session field (if valid) -> project overlay ->
global config -> DEFAULT_HANDOFF_POLICY. Built on a real
ConfigManager over tmp files (no mocks).
"""

from __future__ import annotations

from pathlib import Path

import yaml

from sweave.config.manager import ConfigManager
from sweave.projects import Session
from sweave.runtime.handoff import resolve_handoff_policy


def _manager(tmp_path: Path, rules: dict | None = None) -> ConfigManager:
    """ConfigManager whose registry/rules paths point into tmp_path."""
    rules_path = tmp_path / "rules.yaml"
    if rules is not None:
        rules_path.write_text(yaml.safe_dump(rules), encoding="utf-8")
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "models": {
                    "registry_path": (tmp_path / "models.yaml").as_posix(),
                    "rules_path": rules_path.as_posix(),
                }
            }
        ),
        encoding="utf-8",
    )
    cm = ConfigManager(config_path=config_path)
    cm.load()
    return cm


def _project(tmp_path: Path, overlay: dict | None) -> Path:
    project_dir = tmp_path / "proj"
    (project_dir / ".sweave").mkdir(parents=True)
    if overlay is not None:
        (project_dir / ".sweave" / "config.yaml").write_text(
            yaml.safe_dump(overlay), encoding="utf-8"
        )
    return project_dir


def _session(**extra) -> Session:
    return Session(id="s1", project_name="p", name="n", **extra)


def test_default_is_confirm(tmp_path):
    cm = _manager(tmp_path)
    assert resolve_handoff_policy(_session(), cm, None) == "confirm"


def test_global_config_overrides_default(tmp_path):
    cm = _manager(tmp_path, rules={"handoff_policy": "auto"})
    assert resolve_handoff_policy(_session(), cm, None) == "auto"


def test_project_overlay_overrides_global(tmp_path):
    cm = _manager(tmp_path, rules={"handoff_policy": "auto"})
    project = _project(tmp_path, {"routing": {"handoff_policy": "disabled"}})
    assert resolve_handoff_policy(_session(), cm, project) == "disabled"


def test_project_without_overlay_field_falls_through_to_global(tmp_path):
    cm = _manager(tmp_path, rules={"handoff_policy": "auto"})
    project = _project(tmp_path, {"routing": {"turn_retries": 5}})
    assert resolve_handoff_policy(_session(), cm, project) == "auto"


def test_session_field_overrides_project(tmp_path):
    cm = _manager(tmp_path)
    project = _project(tmp_path, {"routing": {"handoff_policy": "disabled"}})
    assert resolve_handoff_policy(_session(handoff_policy="auto"), cm, project) == "auto"


def test_invalid_session_value_is_ignored(tmp_path):
    cm = _manager(tmp_path)
    project = _project(tmp_path, {"routing": {"handoff_policy": "disabled"}})
    assert resolve_handoff_policy(_session(handoff_policy="yes"), cm, project) == "disabled"
