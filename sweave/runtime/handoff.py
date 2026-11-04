"""Session handoff behaviour.

This module owns handoff behaviour: the policy resolver here, and
HandoffService (Task 4) which will drive hand-offs and reports.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from sweave.runtime.handoff_types import DEFAULT_HANDOFF_POLICY, HANDOFF_POLICIES

if TYPE_CHECKING:
    from sweave.config.manager import ConfigManager
    from sweave.projects import Session


def resolve_handoff_policy(
    session: Session,
    config_manager: ConfigManager,
    project_dir: Path | None,
) -> str:
    """Effective handoff policy: session -> project -> global -> default.

    An invalid session value is ignored (falls through). The project
    overlay already merges over global inside ``get_for_project``.
    """
    if session.handoff_policy in HANDOFF_POLICIES:
        return session.handoff_policy
    if project_dir is not None:
        return config_manager.get_for_project(project_dir).routing.handoff_policy
    policy = config_manager.get().routing.handoff_policy
    return policy or DEFAULT_HANDOFF_POLICY
