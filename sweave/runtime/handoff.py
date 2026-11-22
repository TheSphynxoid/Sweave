"""Session handoff behaviour.

This module owns handoff behaviour: the policy resolver, and
HandoffService, the single writer of the handoff link (``target_session_id``
/ ``Session.handoff_of``), the report and its seen state. Entry points
(HTTP, MCP, engine tools, composer) only call the service.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from sweave.runtime.delegation_store import Delegation
from sweave.runtime.handoff_types import (
    DEFAULT_HANDOFF_POLICY,
    HANDOFF_DEPTH_CAP,
    HANDOFF_KIND,
    HANDOFF_POLICIES,
    REPORTED_BY,
    SUMMARY_MAX_CHARS,
    HandoffArtifact,
    HandoffReport,
)

if TYPE_CHECKING:
    from sweave.config.manager import ConfigManager
    from sweave.projects import ProjectManager, Session
    from sweave.runtime.delegation_store import PerProjectDelegationStores
    from sweave.runtime.escalation import EscalationStore

logger = logging.getLogger(__name__)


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


@dataclass
class HandoffOutcome:
    status: Literal["queued", "escalated", "reported", "rejected", "detached"]
    delegation_id: str | None = None
    target_session_id: str | None = None
    reason: str | None = None


def _rejected(reason: str, delegation_id: str | None = None) -> HandoffOutcome:
    return HandoffOutcome("rejected", delegation_id, None, f"rejected: {reason}")


class HandoffService:
    """Create, approve, report, abandon and deliver session handoffs.

    Records live in the origin session's project delegation store; the
    target session T is created in the same project. The first turn of T
    runs as a background task (never awaited here: the caller may hold the
    origin's turn lock) and its outcome never touches the handoff record.
    """

    def __init__(
        self,
        *,
        project_manager: ProjectManager,
        delegation_stores: PerProjectDelegationStores,
        escalation_store: EscalationStore,
        config_manager: ConfigManager,
        start_turn: Callable[[str, str], Awaitable[Any]],
        publish: Callable[[str, dict], Awaitable[None]],
        traces_dir: Path | None = None,
    ) -> None:
        self._pm = project_manager
        self._stores = delegation_stores
        self._escalations = escalation_store
        self._config = config_manager
        self._start_turn = start_turn
        self._publish = publish
        self._traces_dir = traces_dir
        # Strong refs so a fire-and-forget first turn is not garbage-collected.
        self._tasks: set[asyncio.Task] = set()

    # ---- lookup ---------------------------------------------------------

    async def _find(self, delegation_id: str) -> tuple[Any, Delegation] | None:
        for project in self._pm.list_projects():
            store = await self._stores.for_project(Path(project.path))
            rec = store.get(delegation_id)
            if rec is not None and rec.kind == HANDOFF_KIND:
                return store, rec
        return None

    async def _depth(self, session: Session) -> int:
        depth = 0
        seen: set[str] = set()
        while session.handoff_of and session.id not in seen:
            seen.add(session.id)
            depth += 1
            found = await self._find(session.handoff_of)
            parent = (
                self._pm.get_session_meta(found[1].parent_session_id or "") if found else None
            )
            if parent is None:
                break
            session = parent
        return depth

    # ---- create / approve -----------------------------------------------

    async def create(
        self,
        *,
        origin_session_id: str,
        brief: str,
        title: str | None,
        mode: str | None,
        initiator: Literal["human", "orchestrator"],
        reason: str | None = None,
        caller_delegation_id: str | None = None,
    ) -> HandoffOutcome:
        from sweave.projects import SESSION_MODES

        origin = self._pm.get_session_meta(origin_session_id)
        if origin is None:
            return _rejected("origin session no longer exists")
        if not brief or not brief.strip():
            return _rejected("empty brief")
        if mode is not None and mode not in SESSION_MODES:
            return _rejected(f"unknown mode {mode!r}")
        if await self._depth(origin) >= HANDOFF_DEPTH_CAP:
            return _rejected("handoff depth limit")
        project = self._pm.get_project(origin.project_name)
        project_dir = Path(project.path) if project is not None else None
        policy = "auto"
        if initiator == "orchestrator":
            policy = resolve_handoff_policy(origin, self._config, project_dir)
            if policy == "disabled":
                return _rejected("handoff disabled by policy")
        if project_dir is None:
            return _rejected("origin project no longer exists")
        store = await self._stores.for_project(project_dir)
        rec = Delegation(
            agent="orchestrator",
            task=brief,
            status="queued",
            kind=HANDOFF_KIND,
            parent_session_id=origin.id,
            parent_task_id=caller_delegation_id,
            project_name=origin.project_name,
        )
        if policy == "confirm":
            await store.add(rec)
            await self._escalations.create(
                delegation_id=rec.delegation_id,
                question=(
                    f"Orchestrator wants to hand off: {brief[:200]}"
                    f" — reason: {reason or 'none given'}"
                ),
                options=["approve", "decline"],
                kind="question",
                audience="human",
                metadata={
                    "handoff": True,
                    **({"title": title} if title else {}),
                    **({"mode": mode} if mode else {}),
                },
            )
            return HandoffOutcome("escalated", rec.delegation_id, None, None)
        return await self._launch(store, rec, origin, title=title, mode=mode, add=True)

    async def approve(self, delegation_id: str) -> HandoffOutcome:
        found = await self._find(delegation_id)
        if found is None:
            return _rejected("unknown handoff")
        store, rec = found
        if rec.status != "queued" or rec.target_session_id:
            return _rejected("not awaiting approval", delegation_id)
        origin = self._pm.get_session_meta(rec.parent_session_id or "")
        if origin is None:
            return _rejected("origin session no longer exists", delegation_id)
        # The title/mode the orchestrator asked for ride on the escalation.
        esc = await self._escalations.get(delegation_id=delegation_id)
        meta = (esc or {}).get("metadata") or {}
        return await self._launch(
            store, rec, origin, title=meta.get("title"), mode=meta.get("mode"), add=False
        )

    async def _launch(
        self, store: Any, rec: Delegation, origin: Session, *,
        title: str | None, mode: str | None, add: bool,
    ) -> HandoffOutcome:
        name = (title or "").strip() or f"Handoff: {rec.task.strip()[:40]}"
        target = self._pm.create_session(origin.project_name, name)
        target.handoff_of = rec.delegation_id
        target.handoff_origin = origin.id
        if mode is not None:
            target.mode = mode
        self._pm.save_session(target)
        await self._publish(
            "session.created", {"project_name": origin.project_name, "id": target.id}
        )
        started = datetime.now()
        if add:
            rec.target_session_id = target.id
            rec.status = "running"
            rec.started_at = started
            await store.add(rec)
        else:
            won = await store.update_if(
                rec.delegation_id,
                lambda r: r.status == "queued" and not r.target_session_id,
                target_session_id=target.id, status="running", started_at=started,
            )
            if won is None:  # a racing approve already launched it
                self._pm.delete_session(target.id)
                return _rejected("not awaiting approval", rec.delegation_id)
        task = asyncio.create_task(self._run_first_turn(target.id, rec.task))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return HandoffOutcome("queued", rec.delegation_id, target.id, None)

    async def _run_first_turn(self, session_id: str, brief: str) -> None:
        # The handoff record stays "running" whatever happens here: T is a
        # normal session the human can retry in.
        try:
            await self._start_turn(session_id, brief)
        except Exception:  # noqa: BLE001
            logger.exception("handoff: first turn of target session %s failed", session_id)

    # ---- report / abandon -----------------------------------------------

    async def report(
        self, *, delegation_id: str, fields: dict, reported_by: Literal["orchestrator", "human"]
    ) -> HandoffOutcome:
        found = await self._find(delegation_id)
        if found is None:
            return _rejected("unknown handoff")
        store, rec = found
        tid = rec.target_session_id
        if rec.detached_at is not None:
            return _rejected("this session was detached", delegation_id)
        if rec.report is not None:
            return _rejected("already reported", delegation_id)
        if rec.status != "running":
            return _rejected("not running", delegation_id)
        if reported_by not in REPORTED_BY:
            return _rejected(f"reported_by {reported_by!r} is not one of {', '.join(REPORTED_BY)}")
        problem = HandoffReport.validate(fields)
        if problem:
            return _rejected(problem, delegation_id)
        origin = self._pm.get_session_meta(rec.parent_session_id or "")
        if origin is None:
            return _rejected("origin session no longer exists", delegation_id)
        report = HandoffReport(
            status=fields["status"],
            summary=fields["summary"],
            outcomes=list(fields.get("outcomes") or []),
            artifacts=[
                a if isinstance(a, HandoffArtifact) else HandoffArtifact.from_dict(a)
                for a in fields.get("artifacts") or []
            ],
            open_questions=list(fields.get("open_questions") or []),
            cost=self._rollup_cost(store, tid),
            reported_by=reported_by,
        )
        if not await self._deliver(store, rec, origin.id, report, status="review"):
            return _rejected("already reported", delegation_id)
        return HandoffOutcome("reported", delegation_id, tid, None)

    async def refresh_report_cost(self, session_id: str) -> None:
        """Recount a handed-off session's filed report once a turn has ended.

        ``report_back`` runs inside a turn whose tokens are recorded only as
        it ends, so the count taken at report time misses that turn. A count
        that doesn't grow changes nothing (a failed rollup reads as zero).
        """
        session = self._pm.get_session_meta(session_id)
        if session is None or not session.handoff_of:
            return
        found = await self._find(session.handoff_of)
        if found is None:
            return
        store, rec = found
        if rec.report is None:
            return
        cost = self._rollup_cost(store, rec.target_session_id)
        if cost["tokens"] <= rec.report.cost.get("tokens", 0):
            return
        won = await store.update_if(
            rec.delegation_id,
            lambda r: r.report is not None,
            report=dataclasses.replace(rec.report, cost=cost),
        )
        if won is not None and rec.parent_session_id:
            await self._publish(
                "handoff.reported",
                {"session_id": rec.parent_session_id, "delegation_id": rec.delegation_id},
            )

    async def report_for_session(
        self, *, target_session_id: str, fields: dict, reported_by: str
    ) -> HandoffOutcome:
        target = self._pm.get_session_meta(target_session_id)
        if target is None or not target.handoff_of:
            return _rejected("not a handed-off session")
        return await self.report(
            delegation_id=target.handoff_of,
            fields=fields,
            reported_by=reported_by,  # type: ignore[arg-type]
        )

    async def orchestrator_session(self, caller_delegation_id: object, verb: str) -> str:
        """Resolve an MCP/engine tool caller to its session, or a rejection.

        The caller must be an orchestrator chat turn; returns the turn's
        session id, or a ``rejected: …`` line (``verb`` names the action:
        "hand off" / "report").
        """
        from sweave.security import UnsafeIdentifier, require_strict_identifier

        try:
            caller_id = require_strict_identifier(
                caller_delegation_id, field="caller_delegation_id"
            )
        except UnsafeIdentifier as e:
            return f"rejected: {e}"
        for project in self._pm.list_projects():
            store = await self._stores.for_project(Path(project.path))
            rec = store.get(caller_id)
            if rec is None:
                continue
            if rec.kind != "chat" or rec.agent != "orchestrator" or not rec.parent_session_id:
                break
            return rec.parent_session_id
        return f"rejected: only the orchestrator can {verb}"

    async def detach(self, delegation_id: str) -> HandoffOutcome:
        """Cut a launched handoff's link to its origin, quietly.

        The user's explicit decision, so nothing is sent to the origin: no
        system message, no ``handoff.reported``, no what's-new block. The link
        fields stay (so "why is this session top-level" stays answerable);
        ``detached_at`` on the record and the session is the one later write a
        link allows, and every reader treats a detached link as absent. A
        running handoff closes as ``done`` with no report; a reported one keeps
        its status. Idempotent.
        """
        found = await self._find(delegation_id)
        if found is None:
            return _rejected("unknown handoff")
        store, rec = found
        if rec.detached_at is not None:
            return HandoffOutcome("detached", delegation_id, rec.target_session_id, None)
        if not rec.target_session_id:
            return _rejected("not launched", delegation_id)
        if rec.status == "failed":
            return _rejected("already closed", delegation_id)
        now = datetime.now()
        fields: dict[str, Any] = {"detached_at": now}
        if rec.status == "running":
            fields.update(status="done", completed_at=now)
        won = await store.update_if(
            delegation_id,
            lambda r: r.detached_at is None
            and bool(r.target_session_id)
            and r.status != "failed",
            **fields,
        )
        if won is None:  # a racing detach (or a close) got there first
            again = store.get(delegation_id)
            if again is not None and again.detached_at is not None:
                return HandoffOutcome("detached", delegation_id, again.target_session_id, None)
            return _rejected("already closed", delegation_id)
        target = self._pm.get_session_meta(rec.target_session_id)
        if target is not None:
            target.handoff_detached_at = now
            self._pm.save_session(target)
        await self._publish(
            "session.detached",
            {
                "project_name": target.project_name if target is not None else None,
                "id": rec.target_session_id,
                "origin_id": rec.parent_session_id,
            },
        )
        return HandoffOutcome("detached", delegation_id, rec.target_session_id, None)

    async def abandon(self, delegation_id: str, reason: str) -> None:
        found = await self._find(delegation_id)
        if found is None:
            return
        store, rec = found
        report = HandoffReport(
            status="abandoned", summary=reason, reported_by="human",
            cost=self._rollup_cost(store, rec.target_session_id),
        )
        if not await self._deliver(store, rec, rec.parent_session_id, report, status="failed"):
            return
        # A closed handoff can't be approved: don't leave the question open.
        # The report is already delivered, so a failure here must not undo it.
        try:
            await self._escalations.skip(delegation_id=delegation_id, reason=reason)
        except Exception:  # noqa: BLE001
            logger.exception("handoff: closing the question for %s failed", delegation_id)

    async def on_confirm_answer(self, delegation_id: str, response: str) -> None:
        """Act on the human's answer to a handoff-confirm escalation.

        Only the exact option "approve" launches; "decline" and any
        free-text answer abandon (a free-text answer is not an approval).
        """
        if (response or "").strip().lower() == "approve":
            await self.approve(delegation_id)
        else:
            await self.abandon(delegation_id, "declined by human")

    async def on_session_deleted(self, session_id: str) -> None:
        """Session-delete cascade (call BEFORE the session row is removed).

        Handoffs whose target T is the deleted session are abandoned (the
        origin gets the report); handoffs the deleted session originated are
        archived in place. T keeps running when its origin is deleted.
        """
        for project in self._pm.list_projects():
            store = await self._stores.for_project(Path(project.path))
            records = [r for r in store.list() if r.kind == HANDOFF_KIND]
            for rec in records:
                if rec.target_session_id == session_id:
                    await self.abandon(rec.delegation_id, "target session deleted")
            await store.archive_many(
                [r.delegation_id for r in records if r.parent_session_id == session_id]
            )

    async def _deliver(
        self, store: Any, rec: Delegation, origin_id: str | None,
        report: HandoffReport, *, status: str,
    ) -> bool:
        """Write the report atomically; False when another writer got there first."""
        try:
            fields: dict[str, Any] = {"report": report, "status": status}
            if status == "failed":
                fields["completed_at"] = datetime.now()
            # One report per handoff: claim it under the store lock.
            won = await store.update_if(
                rec.delegation_id,
                lambda r: r.report is None
                and r.status == ("running" if status == "review" else r.status)
                and r.status in ("queued", "running"),
                **fields,
            )
            if won is None:
                return False
            origin = self._pm.get_session_meta(origin_id) if origin_id else None
            if origin is not None:
                self._pm.append_message(
                    origin.id, "system", report.summary,
                    metadata={"handoff_report": rec.delegation_id},
                )
                await self._publish(
                    "handoff.reported",
                    {"session_id": origin.id, "delegation_id": rec.delegation_id},
                )
            return True
        except Exception:
            logger.exception("handoff: delivering report for %s failed", rec.delegation_id)
            raise

    def _rollup_cost(self, store: Any, target_session_id: str | None) -> dict[str, Any]:
        """Tokens and price of T's chat turns via the session-usage fold."""
        from sweave.stats.ledger import default_tokens_reader
        from sweave.stats.session_usage import build_session_usage

        if not target_session_id:
            return {"tokens": 0, "price": None}
        # The whole store, minus handoff links: the fold walks T's turns
        # down to their specialists itself.
        records = [d for d in store.list() if d.kind != HANDOFF_KIND]
        try:
            usage = build_session_usage(
                target_session_id, records,
                tokens_reader=lambda did: default_tokens_reader(did, trace_dir=self._traces_dir),
                meta_reader=lambda _m: self._config.get_model_meta() or {},
                trace_dir=self._traces_dir,
            )
        except Exception:  # noqa: BLE001
            logger.warning("handoff: cost rollup for %s failed", target_session_id, exc_info=True)
            return {"tokens": 0, "price": None}
        tokens = usage["tokens"]
        price = usage["price"]
        return {
            "tokens": int(tokens["input"] + tokens["output"]),
            "price": None if price["unpriced"] else float(price["estimated_cost"]),
        }

    # ---- delivery to the origin's next turn -----------------------------

    def unseen_reports(self, session_id: str) -> list[Delegation]:
        out: list[Delegation] = []
        for project in self._pm.list_projects():
            store = self._stores.for_project_now(Path(project.path))
            out.extend(
                d for d in store.list()
                if d.kind == HANDOFF_KIND
                and d.parent_session_id == session_id
                and d.report is not None
                and d.report_seen_at is None
            )
        return out

    async def owed_report_origin(self, session_id: str) -> Session | None:
        """The origin this session still owes a report, else None.

        Mirrors what ``report`` accepts, so the prompt never asks for a
        report that would be rejected.
        """
        session = self._pm.get_session_meta(session_id)
        if session is None or not session.handoff_of:
            return None
        found = await self._find(session.handoff_of)
        if found is None:
            return None
        _, rec = found
        if rec.detached_at is not None or rec.report is not None or rec.status != "running":
            return None
        return self._pm.get_session_meta(rec.parent_session_id or "")

    def _last_assistant_text(self, session_id: str) -> str:
        session = self._pm.get_session(session_id)
        for message in reversed(session.messages if session is not None else []):
            if message.role == "assistant" and message.content:
                return message.content[:SUMMARY_MAX_CHARS]
        return ""

    async def session_view(self, session_id: str) -> dict[str, Any]:
        """The UI's view of one session's handoffs.

        ``incoming``: the handoff that created this session (with its
        origin's id/name and whether the origin still exists), else None.
        ``outgoing``: handoffs this session started, oldest first.
        """
        incoming: dict[str, Any] | None = None
        outgoing: list[dict[str, Any]] = []
        for project in self._pm.list_projects():
            store = await self._stores.for_project(Path(project.path))
            for rec in store.list():
                if rec.kind != HANDOFF_KIND:
                    continue
                if rec.target_session_id == session_id:
                    origin = self._pm.get_session_meta(rec.parent_session_id or "")
                    incoming = {
                        **rec.to_dict(),
                        "origin_session_id": rec.parent_session_id,
                        "origin_name": origin.name if origin is not None else None,
                        "origin_exists": origin is not None,
                        "suggested_summary": self._last_assistant_text(session_id),
                    }
                elif (
                    rec.parent_session_id == session_id
                    and not rec.archived
                    and rec.detached_at is None
                ):
                    target = rec.target_session_id
                    outgoing.append(
                        {
                            **rec.to_dict(),
                            "target_exists": bool(target)
                            and self._pm.get_session_meta(target) is not None,
                        }
                    )
        outgoing.sort(key=lambda d: str(d.get("created_at") or ""))
        return {"incoming": incoming, "outgoing": outgoing}

    async def mark_seen(self, delegation_ids: list[str]) -> None:
        now = datetime.now()
        for did in delegation_ids:
            found = await self._find(did)
            if found is None or found[1].report_seen_at is not None:
                continue
            await found[0].update(did, report_seen_at=now)
