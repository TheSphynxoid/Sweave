"""Session conversation routes. Thin: ``sweave/web/conversations.py`` answers.

Conversations are keyed by engine session id, never by a specialist's name
(session-tree spec §3.2). The route resolves the session's project store and
hands the records to the reader; a conversation id that is not one of the
session's is a 404, so no arbitrary engine session is ever rendered.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException

from sweave.security import UnsafeIdentifier, require_safe_identifier
from sweave.web.conversations import list_conversations, render_conversation
from sweave.web.deps import get_state
from sweave.web.state import AppState

router = APIRouter()


async def _session_records(state: AppState, session_id: str) -> list[Any]:
    from sweave.projects import project_manager

    try:
        require_safe_identifier(session_id, field="session_id")
    except UnsafeIdentifier as e:
        raise HTTPException(400, str(e)) from e
    session = project_manager.get_session_meta(session_id)
    if session is None:
        raise HTTPException(404, f"unknown session: {session_id}")
    project = project_manager.get_project(session.project_name)
    if project is None or state.delegation_stores is None:
        return []
    store = await state.delegation_stores.for_project(Path(project.path))
    return list(store.list())


@router.get("/api/sessions/{session_id}/conversations")
async def session_conversations(session_id: str, state: AppState = Depends(get_state)):
    return list_conversations(await _session_records(state, session_id), session_id)


@router.get("/api/sessions/{session_id}/conversations/{conversation_id}")
async def session_conversation(
    session_id: str, conversation_id: str, state: AppState = Depends(get_state)
):
    try:
        require_safe_identifier(conversation_id, field="conversation_id")
    except UnsafeIdentifier as e:
        raise HTTPException(400, str(e)) from e
    records = await _session_records(state, session_id)
    view = render_conversation(
        records, session_id, conversation_id, trace_dir=Path(state.traces_dir)
    )
    if view is None:
        raise HTTPException(404, f"unknown conversation: {conversation_id}")
    return view
