"""Session handoff routes. Thin: HandoffService owns every behaviour.

Human routes start, report and cancel a handoff. The ``/api/mcp/…``
routes serve the orchestrator's ``hand_off`` / ``report_back`` tools
(MCP server and engine sidecar) and answer with a single contract line
(``queued:`` / ``rejected:`` / ``escalated:``), like ``defer``.
"""

from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from sweave.runtime.handoff import HandoffOutcome
from sweave.web.deps import get_state
from sweave.web.routers.mcp import _check_mcp_token
from sweave.web.state import AppState

router = APIRouter()


class HandoffCreate(BaseModel):
    brief: str
    title: Optional[str] = None
    mode: Optional[str] = None


class ReportFields(BaseModel):
    status: str
    summary: str
    outcomes: list[str] = Field(default_factory=list)
    artifacts: list[dict[str, Any]] = Field(default_factory=list)
    open_questions: list[str] = Field(default_factory=list)


class McpHandoff(BaseModel):
    brief: str
    title: Optional[str] = None
    reason: str = ""
    caller_delegation_id: Optional[str] = None


class McpReport(ReportFields):
    caller_delegation_id: Optional[str] = None


def _service(state: AppState):
    if state.handoff_service is None:
        raise HTTPException(503, "handoff service unavailable")
    return state.handoff_service


def _line(out: HandoffOutcome) -> str:
    if out.status == "rejected":
        return out.reason or "rejected: unknown error"
    if out.status == "escalated":
        return (
            f"escalated: awaiting human confirmation (handoff {out.delegation_id}); "
            "nothing else to call, say so in your reply and end your turn"
        )
    if out.status == "reported":
        return (
            f"reported: {out.delegation_id} (delivered to the session that handed off; "
            "do not call report_back again)"
        )
    return f"queued: {out.delegation_id} session {out.target_session_id}"


@router.post("/api/sessions/{session_id}/handoffs")
async def create_handoff(
    session_id: str, body: HandoffCreate, state: AppState = Depends(get_state)
):
    service = _service(state)
    from sweave.projects import project_manager

    if project_manager.get_session_meta(session_id) is None:
        raise HTTPException(404, f"unknown session: {session_id}")
    out = await service.create(
        origin_session_id=session_id, brief=body.brief, title=body.title,
        mode=body.mode, initiator="human",
    )
    if out.status == "rejected":
        raise HTTPException(400, out.reason)
    return {
        "delegation_id": out.delegation_id,
        "target_session_id": out.target_session_id,
        "status": out.status,
    }


@router.get("/api/sessions/{session_id}/handoffs")
async def session_handoffs(session_id: str, state: AppState = Depends(get_state)):
    return await _service(state).session_view(session_id)


@router.post("/api/handoffs/{delegation_id}/report")
async def report_handoff(
    delegation_id: str, body: ReportFields, state: AppState = Depends(get_state)
):
    out = await _service(state).report(
        delegation_id=delegation_id, fields=body.model_dump(), reported_by="human"
    )
    if out.status == "rejected":
        raise HTTPException(409, out.reason)
    return {"delegation_id": delegation_id, "status": out.status}


@router.post("/api/handoffs/{delegation_id}/detach")
async def detach_handoff(delegation_id: str, state: AppState = Depends(get_state)):
    """Cut the target session's link to its origin (user only, one-way, quiet)."""
    out = await _service(state).detach(delegation_id)
    if out.status == "rejected":
        raise HTTPException(409, out.reason)
    return {
        "outcome": out.status,
        "delegation_id": delegation_id,
        "target_session_id": out.target_session_id,
    }


@router.post("/api/handoffs/{delegation_id}/cancel")
async def cancel_handoff(delegation_id: str, state: AppState = Depends(get_state)):
    await _service(state).abandon(delegation_id, "cancelled by user")
    return {"delegation_id": delegation_id, "status": "cancelled"}


@router.post("/api/mcp/handoffs", dependencies=[Depends(_check_mcp_token)])
async def mcp_hand_off(body: McpHandoff, state: AppState = Depends(get_state)):
    service = _service(state)
    session_id = await service.orchestrator_session(body.caller_delegation_id, "hand off")
    if session_id.startswith("rejected:"):
        return {"text": session_id}
    out = await service.create(
        origin_session_id=session_id, brief=body.brief, title=body.title, mode=None,
        initiator="orchestrator", reason=body.reason,
        caller_delegation_id=body.caller_delegation_id,
    )
    return {"text": _line(out)}


@router.post("/api/mcp/handoffs/report", dependencies=[Depends(_check_mcp_token)])
async def mcp_report_back(body: McpReport, state: AppState = Depends(get_state)):
    service = _service(state)
    session_id = await service.orchestrator_session(body.caller_delegation_id, "report")
    if session_id.startswith("rejected:"):
        return {"text": session_id}
    fields = body.model_dump(exclude={"caller_delegation_id"})
    out = await service.report_for_session(
        target_session_id=session_id, fields=fields, reported_by="orchestrator"
    )
    return {"text": _line(out)}
