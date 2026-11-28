"""Records for session handoff v1.

A session hands work to a new session (a ``kind="handoff"`` Delegation)
and gets one structured :class:`HandoffReport` back. These are plain
records: HandoffService owns the invariants, DelegationStore persists
them (``Delegation.report``), ProjectManager persists the session
back-link (``Session.handoff_of`` / ``handoff_policy``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sweave.timestamps import parse_stamp, stamp

HANDOFF_KIND = "handoff"
REPORT_STATUSES = ("completed", "partial", "abandoned")
ARTIFACT_KINDS = ("branch", "pr", "file", "delegation")
REPORTED_BY = ("orchestrator", "human")
SUMMARY_MAX_CHARS = 2000
HANDOFF_POLICIES = ("auto", "confirm", "disabled")
DEFAULT_HANDOFF_POLICY = "confirm"
HANDOFF_DEPTH_CAP = 2


@dataclass
class HandoffArtifact:
    """One thing the handed-off session produced (branch, PR, file, delegation)."""

    kind: str
    ref: str

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "ref": self.ref}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> HandoffArtifact:
        return cls(kind=str(data.get("kind", "")), ref=str(data.get("ref", "")))


@dataclass
class HandoffReport:
    """The single structured report a handoff session sends back."""

    status: str
    summary: str
    outcomes: list[str] = field(default_factory=list)
    artifacts: list[HandoffArtifact] = field(default_factory=list)
    open_questions: list[str] = field(default_factory=list)
    cost: dict[str, Any] = field(default_factory=dict)
    reported_by: str = "orchestrator"
    reported_at: datetime = field(default_factory=datetime.now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "summary": self.summary,
            "outcomes": list(self.outcomes),
            "artifacts": [a.to_dict() for a in self.artifacts],
            "open_questions": list(self.open_questions),
            "cost": dict(self.cost),
            "reported_by": self.reported_by,
            "reported_at": stamp(self.reported_at),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> HandoffReport:
        raw_at = data.get("reported_at")
        if isinstance(raw_at, str):
            reported_at = parse_stamp(raw_at)
        elif isinstance(raw_at, datetime):
            reported_at = raw_at
        else:
            reported_at = datetime.now()
        return cls(
            status=data.get("status", ""),
            summary=data.get("summary", ""),
            outcomes=list(data.get("outcomes") or []),
            artifacts=[HandoffArtifact.from_dict(a) for a in data.get("artifacts") or []],
            open_questions=list(data.get("open_questions") or []),
            cost=dict(data.get("cost") or {}),
            reported_by=data.get("reported_by", "orchestrator"),
            reported_at=reported_at,
        )

    @staticmethod
    def validate(fields: dict[str, Any]) -> str | None:
        """Check the caller-supplied fields; return a rejection reason or None.

        Covers status, summary, outcomes, artifacts, open_questions only;
        ``cost`` / ``reported_by`` / ``reported_at`` are filled by the service.
        """
        status = fields.get("status")
        if status not in REPORT_STATUSES:
            return f"status {status!r} is not one of {', '.join(REPORT_STATUSES)}"
        summary = fields.get("summary")
        if not isinstance(summary, str) or not summary.strip():
            return "summary is required"
        if len(summary) > SUMMARY_MAX_CHARS:
            return f"summary is {len(summary)} chars; the limit is {SUMMARY_MAX_CHARS}"
        for key in ("outcomes", "open_questions"):
            value = fields.get(key) or []
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                return f"{key} must be a list of strings"
        artifacts = fields.get("artifacts") or []
        if not isinstance(artifacts, list):
            return "artifacts must be a list"
        for a in artifacts:
            if isinstance(a, HandoffArtifact):
                kind, ref = a.kind, a.ref
            elif isinstance(a, dict):
                kind, ref = a.get("kind"), a.get("ref")
            else:
                return "each artifact must be an object with kind and ref"
            if kind not in ARTIFACT_KINDS:
                return f"artifact kind {kind!r} is not one of {', '.join(ARTIFACT_KINDS)}"
            if not isinstance(ref, str) or not ref.strip():
                return f"artifact of kind {kind} needs a non-empty ref"
        return None
