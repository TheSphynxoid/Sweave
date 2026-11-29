"""Project + session + memory-banks routes."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Literal, Optional

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel

from sweave.api.projects import (
    MessageCreate,
    ProjectCreate,
    SessionCreate,
    add_message,
    create_project,
    create_session,
    delete_project,
    delete_session,
    get_active_project,
    get_active_session,
    get_memory_banks,
    get_project,
    get_session,
    list_projects,
    list_sessions,
    rename_session,
    set_active_project,
    set_active_session,
    set_session_mode,
    update_permission_roots,
)
from sweave.chat.loop import (
    StaleOperationError,
    TurnActiveError,
    UndoConflict,
    UndoNotAvailable,
)
from sweave.projects import SessionRevisionConflict
from sweave.web.deps import get_state
from sweave.web.state import AppState

logger = logging.getLogger(__name__)

router = APIRouter()


# ---------------------------------------------------------------------------
# R4.1 step 1b: WS event vocabulary for the foundation nav.
#
# The live project/session tree in the sidebar needs WS events to
# refresh without polling. The router is the publish boundary
# (it's the only layer with ``state`` in scope; the service layer
# stays pure). Five events, unified names, no legacy aliases (the
# v1 vanilla UI is retired).
#
#   project.created       {name, path}
#   project.deleted       {name}
#   session.created       {id, name, project_name}
#   session.deleted       {id, project_name}
#   session.mode_changed  {id, project_name, mode, direct_worktree_path, direct_branch}
#   active_session.changed {id, project_name}
#
# The data payloads are minimal -- the consumer refetches the
# list/detail. The events just say "something changed, invalidate".
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Pydantic request models (Pydantic validates; services take dataclasses).
# ---------------------------------------------------------------------------


class ProjectCreateRequest(BaseModel):
    name: str
    path: str
    description: str = ""
    # M1.9 step 2: per-project worktree_base override. Default is the
    # global config (set on the project record by the ProjectManager
    # when ``worktree_base`` is omitted; legacy behaviour preserved).
    worktree_base: Optional[str] = None
    # M1.12: user-declared permission roots (human-declared only,
    # ruling 2026-09-10). Omitted = empty (default roots only).
    permission_roots: Optional[list[str]] = None


class SessionCreateRequest(BaseModel):
    name: str
    project_name: Optional[str] = None


class SessionRenameRequest(BaseModel):
    name: str


class SessionModeRequest(BaseModel):
    mode: Literal["orchestrate", "direct"]


# ---------------------------------------------------------------------------
# Projects
# ---------------------------------------------------------------------------


@router.post("/api/projects")
async def api_create_project(
    request: ProjectCreateRequest,
    state: AppState = Depends(get_state),
):
    try:
            project = await create_project(
                ProjectCreate(
                    name=request.name,
                    path=request.path,
                    description=request.description,
                    worktree_base=request.worktree_base,
                    permission_roots=request.permission_roots,
                )
            )
    except Exception as e:
        raise HTTPException(400, str(e))
    # R4.1: notify subscribers (the foundation nav refetches
    # the project list on this event; no payload refetch
    # needed -- ``name`` + ``path`` are enough to render the
    # new entry if the consumer chose to).
    await state.publish(
        "project.created",
        {"name": project["name"], "path": project["path"]},
    )
    return {"success": True, "project": project}


@router.get("/api/projects")
async def api_list_projects():
    return {"projects": await list_projects()}


@router.get("/api/projects/active")
async def api_get_active_project():
    return await get_active_project()


@router.get("/api/projects/{name}")
async def api_get_project(name: str):
    project = await get_project(name)
    if not project:
        raise HTTPException(404, f"Project '{name}' not found")
    return project


@router.post("/api/projects/{name}/active")
async def api_set_active_project(name: str):
    try:
        return await set_active_project(name)
    except ValueError as e:
        raise HTTPException(404, str(e))


class PermissionRootsRequest(BaseModel):
    roots: list[str]


@router.put("/api/projects/{name}/permission_roots")
async def api_update_permission_roots(
    name: str,
    request: PermissionRootsRequest,
    state: AppState = Depends(get_state),
):
    """Replace the project's user-declared permission roots (M1.12).
    Human-declared only (ruling 2026-09-10); specialists never
    nominate roots."""
    try:
        result = await update_permission_roots(name, request.roots)
    except ValueError as e:
        raise HTTPException(404, str(e))
    await state.publish(
        "project.updated", {"name": name}
    )
    return result


@router.delete("/api/projects/{name}")
async def api_delete_project(
    name: str,
    state: AppState = Depends(get_state),
):
    # M1.13 cleanup cascade (ruling 2026-09-11, ARCHIVE-not-delete):
    # before the registry entry is removed, archive the project's
    # delegations in place (status + stats preserved) and persist its
    # aggregate into the archive index. Best-effort: a cascade failure
    # is logged and never blocks the delete itself.
    #
    # 2026-10-02 security pass: the name is identifier-validated up
    # front (400) — it reaches archive paths and the rmtree inside
    # ``delete_project``; a traversal-shaped name must die here.
    from sweave.security import UnsafeIdentifier, require_safe_identifier

    try:
        require_safe_identifier(name, field="project name")
    except UnsafeIdentifier as e:
        raise HTTPException(400, str(e)) from e
    if state.delegation_stores is not None:
        try:
            from sweave.runtime.delegation_archive import (
                archive_project_scope,
            )

            archived = await archive_project_scope(
                state.delegation_stores, name,
                index=getattr(state, "archive_index", None),
            )
            if archived:
                logger.info(
                    "Project delete cascade: archived %d delegation(s) "
                    "of project '%s'",
                    archived, name,
                )
        except Exception as cascade_err:  # noqa: BLE001
            logger.warning(
                "Project delete cascade failed for '%s': %s",
                name, cascade_err,
            )
    result = await delete_project(name)
    # R4.1: the session list for the deleted project also
    # becomes invalid. The consumer's React Query tree handles
    # the cascade (it refetches on session.created/deleted too),
    # so a single event is enough.
    await state.publish("project.deleted", {"name": name})
    return result


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------


@router.post("/api/sessions")
async def api_create_session(
    request: SessionCreateRequest,
    state: AppState = Depends(get_state),
):
    try:
        session = await create_session(
            SessionCreate(name=request.name, project_name=request.project_name)
        )
    except Exception as e:
        raise HTTPException(400, str(e))
    # R4.1: the session tree refreshes on this event. The
    # payload carries the project_name so consumers can
    # decide whether to invalidate their own list (the
    # sidebar only shows the active project's tree).
    await state.publish(
        "session.created",
        {
            "id": session["id"],
            "name": session["name"],
            "project_name": session["project_name"],
        },
    )
    return {"success": True, "session": session}


@router.get("/api/sessions")
async def api_list_sessions(project_name: Optional[str] = None):
    return {"sessions": await list_sessions(project_name)}


@router.get("/api/sessions/active")
async def api_get_active_session():
    session = await get_active_session()
    return session if session else None


@router.get("/api/sessions/{session_id}")
async def api_get_session(session_id: str):
    session = await get_session(session_id)
    if not session:
        raise HTTPException(404, f"Session '{session_id}' not found")
    return session


@router.get("/api/sessions/{session_id}/commands")
async def api_get_session_commands(
    session_id: str,
    state: AppState = Depends(get_state),
):
    """The slash-command menu for one session (slash-commands plan
    Task 2).

    ``sweave/chat/commands.py`` owns WHICH commands exist and whether
    one is available; this route is a consumer. Scope is the session:
    the skills of its project (``discover_skills``), the harness its
    next orchestrator turn would use (``/compact`` is native-engine
    only) and whether a turn is running right now. 404 for unknown
    sessions; an idle/new session answers its built-ins + skills, never
    an error.
    """
    _project_dir, commands = _session_commands(session_id, state)
    return {
        "commands": [
            {
                "name": c.name,
                "kind": c.kind,
                "description": c.description,
                "available": c.available,
                "reason": c.reason,
            }
            for c in commands
        ]
    }


@router.get("/api/sessions/{session_id}/turn")
async def api_get_session_turn(
    session_id: str,
    state: AppState = Depends(get_state),
):
    # Client-refresh recovery: the freshly loaded page (or a WS
    # reconnect) calls this immediately after mounting the thread to
    # learn whether the server still has a turn running for this
    # session. ``turn`` is None when idle; when active it carries the
    # delegation join key, the phase (waiting | streaming | question)
    # and the already-streamed text, so the UI can restore the
    # waiting/streaming indicator + the partial bubble in one call.
    # No error on idle: the UI can call this unconditionally without
    # 404 handling.
    chat_loop = state.chat_loop
    snapshot = (
        chat_loop.active_turn_snapshot(session_id)
        if chat_loop is not None
        else None
    )
    return {"active": snapshot is not None, "turn": snapshot}


@router.get("/api/sessions/{session_id}/usage")
async def api_get_session_usage(
    session_id: str,
    state: AppState = Depends(get_state),
):
    """Session usage for the chat detail header (context + price).

    Scoped fold over the session's delegations (direct
    ``parent_session_id`` + transitive ``parent_task_id`` children —
    MCP defer children carry no session id) + trace ``tokens_used``
    anchors. Compute-on-read; counts and shapes only, never
    prompt/response text. 404 for unknown sessions; an idle/new
    session returns zeros + unpriced (never a 500).
    """
    from sweave.projects import project_manager as _pm

    if _pm.get_session_meta(session_id) is None:
        raise HTTPException(404, f"Session '{session_id}' not found")
    from sweave.stats.session_usage import build_session_usage

    records: list = []
    try:
        stores = (
            state.delegation_stores.known_projects_stores()
            if state.delegation_stores is not None
            else []
        )
    except Exception:  # noqa: BLE001 — degrade to empty, never 500
        stores = []
    for store in stores:
        try:
            records.extend(store.list())
        except Exception:  # noqa: BLE001
            continue

    traces_dir = getattr(state, "traces_dir", None)

    def _tokens(delegation_id: str) -> list:
        from sweave.stats.ledger import default_tokens_reader

        try:
            return default_tokens_reader(delegation_id, trace_dir=traces_dir)
        except Exception:  # noqa: BLE001
            return []

    from sweave.web.routers.stats import model_meta_reader

    return build_session_usage(
        session_id, records, tokens_reader=_tokens,
        meta_reader=model_meta_reader(state),
        trace_dir=traces_dir,
    )


class CancelTurnRequest(BaseModel):
    # Both fields are optional so legacy clients can keep POSTing an
    # empty body. The revision is optional by ruling (a Stop is
    # reactive, see ChatLoop.cancel_turn); the operation id is what
    # makes a double tap idempotent.
    operation_id: Optional[str] = None
    expected_revision: Optional[int] = None


@router.post("/api/sessions/{session_id}/turn/cancel")
async def api_cancel_session_turn(
    session_id: str,
    request: Optional[CancelTurnRequest] = None,
    state: AppState = Depends(get_state),
):
    """Stop the live turn for a session (Stop button).

    Cancels the whole subtree (live children first, then the parent
    turn) and persists the already-streamed partial text as a
    ``cancelled`` assistant bubble — the thread shows the stop
    instead of losing the turn. 404 when no turn is running; 409 with
    ``{"error": "revision_conflict", "expected", "current"}`` when the
    caller's revision is stale (the UI refetches and retries without
    one — a Stop destroys no conversation state).
    """
    if state.chat_loop is None:
        raise HTTPException(500, "chat loop unavailable")
    cancel_kwargs: dict = {"session_id": session_id}
    if request is not None:
        if request.operation_id is not None:
            cancel_kwargs["operation_id"] = request.operation_id
        if request.expected_revision is not None:
            cancel_kwargs["expected_revision"] = request.expected_revision
    try:
        assistant_msg = await state.chat_loop.cancel_turn(**cancel_kwargs)
        return {"success": True, "assistant": assistant_msg}
    except SessionRevisionConflict as e:
        # A ValueError subclass — must be caught before the 404 arm.
        raise HTTPException(
            409,
            detail={
                "error": "revision_conflict",
                "message": str(e),
                "expected": e.expected,
                "current": e.actual,
            },
        ) from e
    except StaleOperationError as e:
        raise _stale_operation_409_err(e) from e
    except TurnActiveError as e:
        raise _turn_active_409_err(e) from e
    except ValueError as e:
        raise HTTPException(404, str(e)) from e
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, f"chat cancel error: {e}") from e


def _turn_active_409_err(e: Exception) -> HTTPException:
    """Map ChatLoop.TurnActiveError to HTTP 409 with the active turn's
    snapshot. The double-send is REJECTED (never silently queued): a
    queued POST would hang the client's HTTP request for up to
    ``turn_timeout`` and a refreshed client could never see it.
    """
    snapshot = dict(getattr(e, "snapshot", {}))
    return HTTPException(
        409,
        detail={
            "error": "turn_active",
            "message": str(e),
            "turn": snapshot,
        },
    )


def _stale_operation_409_err(e: Exception) -> HTTPException:
    """Map ChatLoop.StaleOperationError to HTTP 409.

    The receipt is in flight but no turn is running: the process that
    accepted the command ended before completing it. There is nothing to
    reconnect to, so the answer names the remedy (a fresh operation id)
    instead of a turn snapshot that does not exist.
    """
    return HTTPException(
        409,
        detail={"error": "operation_stale", "message": str(e)},
    )


@router.post("/api/sessions/{session_id}/active")
async def api_set_active_session(
    session_id: str,
    state: AppState = Depends(get_state),
):
    try:
        result = await set_active_session(session_id)
    except ValueError as e:
        raise HTTPException(404, str(e))
    # R4.1: the active session pill + the topbar statusline
    # need to refresh without a page reload. The full
    # session id is enough (the consumer's session query
    # already caches the details).
    active = await get_active_session()
    await state.publish(
        "active_session.changed",
        {
            "id": session_id,
            "project_name": active["project_name"] if active else None,
        },
    )
    return result


@router.delete("/api/sessions/{session_id}")
async def api_delete_session(
    session_id: str,
    state: AppState = Depends(get_state),
):
    # R4.1: resolve the project_name BEFORE the delete -- the
    # post-delete get_session would 404, and the foundation nav
    # uses the project_name to decide whether the session was
    # in the active project (and therefore the user's tree
    # needs an invalidation).
    session = await get_session(session_id)
    project_name = session["project_name"] if session else None
    # M1.13 cleanup cascade (ruling 2026-09-11, ARCHIVE-not-delete):
    # before the session row is removed, archive its delegations in
    # place (status + stats preserved). Best-effort; a cascade
    # failure never blocks the delete itself.
    if state.delegation_stores is not None:
        try:
            from sweave.runtime.delegation_archive import (
                archive_session_scope,
            )

            archived = await archive_session_scope(
                state.delegation_stores,
                session_id,
                project_name=project_name,
            )
            if archived:
                logger.info(
                    "Session delete cascade: archived %d delegation(s) "
                    "of session '%s'",
                    archived, session_id,
                )
        except Exception as cascade_err:  # noqa: BLE001
            logger.warning(
                "Session delete cascade failed for '%s': %s",
                session_id, cascade_err,
            )
    service = getattr(state, "handoff_service", None)
    if service is not None:
        try:
            await service.on_session_deleted(session_id)
        except Exception as handoff_err:  # noqa: BLE001
            logger.warning(
                "Handoff delete cascade failed for '%s': %s", session_id, handoff_err
            )
    result = await delete_session(session_id)
    await state.publish(
        "session.deleted",
        {"id": session_id, "project_name": project_name},
    )
    return result


@router.patch("/api/sessions/{session_id}")
async def api_rename_session(
    session_id: str,
    request: SessionRenameRequest,
    state: AppState = Depends(get_state),
):
    """Rename a session (manual rename + auto-titling share it).

    404 for unknown ids, 400 for blank names. Publishes
    ``session.renamed`` so open UIs refresh the name without reload.
    """
    try:
        session = await rename_session(session_id, request.name)
    except LookupError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))
    await state.publish(
        "session.renamed",
        {
            "id": session["id"],
            "name": session["name"],
            "project_name": session["project_name"],
        },
    )
    return {"success": True, "session": session}


@router.patch("/api/sessions/{session_id}/spend")
async def api_set_session_spend(
    session_id: str,
    payload: dict[str, Any] = Body(default={}),
    state: AppState = Depends(get_state),
):
    """Per-session spend controls: meter visibility, arm/disarm the
    per-run limit, the per-run amount override. Fields absent from the
    body are untouched; null clears. The global limit is not settable
    here (user ruling 2026-11-29). Publishes ``session.spend_changed``.
    """
    from sweave.projects import project_manager

    allowed = {"spend_meter_visible", "run_limit_armed", "run_limit_override_usd"}
    changes = {k: v for k, v in (payload or {}).items() if k in allowed}
    try:
        session = project_manager.set_session_spend(session_id, changes)
    except LookupError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))
    body = session.to_dict()
    await state.publish(
        "session.spend_changed",
        {
            "id": body["id"],
            "project_name": body["project_name"],
            "spend_meter_visible": body["spend_meter_visible"],
            "run_limit_armed": body["run_limit_armed"],
            "run_limit_override_usd": body["run_limit_override_usd"],
        },
    )
    return {"success": True, "session": body}


@router.patch("/api/sessions/{session_id}/mode")
async def api_set_session_mode(
    session_id: str,
    request: SessionModeRequest,
    state: AppState = Depends(get_state),
):
    chat_loop = state.chat_loop
    if chat_loop is not None:
        busy = getattr(chat_loop, "is_busy", None)
        if callable(busy) and busy(session_id):
            raise HTTPException(409, "Cannot change session mode while a turn is running")
    try:
        session = await set_session_mode(session_id, request.mode)
    except LookupError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))
    await state.publish(
        "session.mode_changed",
        {
            "id": session["id"],
            "project_name": session["project_name"],
            "mode": session["mode"],
            "direct_worktree_path": session["direct_worktree_path"],
            "direct_branch": session["direct_branch"],
        },
    )
    return {"success": True, "session": session}


def _session_commands(session_id: str, state: AppState) -> tuple[Path | None, list[Any]]:
    """The session's project root and its command list — the one
    scope both the list route and the send route read the registry
    through (skills of the session's project, the harness its next
    orchestrator turn would use, whether a turn is running). 404 for an
    unknown session; a registry failure is a 500 with the reason.
    """
    from sweave.chat.commands import list_commands, session_harness
    from sweave.projects import project_manager

    session = project_manager.get_session_meta(session_id)
    if session is None:
        raise HTTPException(404, f"Session '{session_id}' not found")
    chat_loop = state.chat_loop
    if chat_loop is None:
        raise HTTPException(500, "chat loop unavailable")

    busy = getattr(chat_loop, "is_busy", None)
    turn_active = bool(busy(session_id)) if callable(busy) else False
    project = project_manager.get_project(session.project_name)
    project_dir = project.path if project is not None else None
    try:
        commands = list_commands(
            project_dir=project_dir,
            harness=session_harness(chat_loop, session),
            turn_active=turn_active,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("Commands list failed for session %s: %s", session_id, e)
        raise HTTPException(500, f"command list error: {e}") from e
    return project_dir, commands


def _resolve_command_kwargs(
    session_id: str,
    message: MessageCreate,
    state: AppState,
) -> dict[str, Any]:
    """Validate a posted ``command`` and build its ``run_turn`` kwargs.

    The registry (:mod:`sweave.chat.commands`) owns existence +
    availability; this helper is the consumer's dispatch. Returns the
    kwargs to merge into ``run_turn``:
    * a skill → ``{"skill_prompt", "command"}`` (the typed text is the
      user_content; the prompt carries the SKILL.md body; the command
      dict rides the user message's metadata so a later rerun can
      re-expand the body — finding 5).
    * the built-in → ``{"_compact_dispatch": True, "focus": args}``:
      a marker, not turn kwargs — ``api_add_message`` dispatches it to
      ``ChatLoop.run_compact`` (a compact-only engine run; NO user
      message is persisted).

    Unknown / unavailable names raise ``HTTPException(400)`` with the
    registry's reason BEFORE anything is persisted — nothing survives
    a rejected command (the route's contract).
    """
    from sweave.chat.commands import compose_skill_prompt, resolve_command
    from sweave.chat.context import read_skill_body

    command = message.command
    name = str(command.get("name") or "").strip()
    args = command.get("args")
    if not name:
        raise HTTPException(400, "command.name is required")
    if args is not None and not isinstance(args, str):
        raise HTTPException(400, "command.args must be a string")
    args = (args or "").strip()

    project_dir, commands = _session_commands(session_id, state)
    resolved = resolve_command(name, commands)
    if resolved is None:
        raise HTTPException(400, f"Unknown command /{name}")
    if not resolved.available:
        # The registry's reason is the user's answer ("compaction needs
        # the native engine", "a turn is running", the shadowing note).
        raise HTTPException(400, resolved.reason or f"/{name} is unavailable")
    if resolved.kind == "builtin":
        # Built-ins dispatch outside the turn pipeline. Only /compact
        # ships today: the compact-only engine run, no user message
        # persisted (Task 3). The focus cap is checked here, not only
        # at the engine boundary, so an oversized focus is a 400 and not
        # a run that fails after the route already answered.
        from sweave.engine.protocol import COMPACT_FOCUS_MAX

        if len(args) > COMPACT_FOCUS_MAX:
            raise HTTPException(
                400, f"/compact focus is limited to {COMPACT_FOCUS_MAX} characters"
            )
        return {"_compact_dispatch": True, "focus": args}
    # A skill: the transcript keeps what the user typed; only the
    # prompt the model sees carries the SKILL.md body, read through
    # ``read_skill_body`` (a discover_skills root — never a request
    # path). The command record rides the user message's metadata so a
    # rerun/edit-and-resend re-expands the same body (finding 5).
    body = read_skill_body(resolved.name, project_dir)
    if body is None:
        raise HTTPException(400, f"Unknown skill /{resolved.name}")
    return {
        "skill_prompt": compose_skill_prompt(resolved.name, body, args),
        "command": {"name": resolved.name, "args": args},
    }


@router.post("/api/sessions/{session_id}/messages")
async def api_add_message(
    session_id: str,
    message: MessageCreate,
    state: AppState = Depends(get_state),
):
    # M1.7 step 2: a user message drives the orchestrator chat loop.
    # M1.8 fix (2026-09-08): when the chat loop owns the turn, the LOOP
    # persists the user message + emits the single ``message.added``
    # (its ``_run_turn_body`` step 1). The route used to persist first,
    # so every user turn recorded TWO user messages (one POST -> two
    # user rows on disk + two WS events; the UI then showed duplicated
    # user bubbles). Non-user roles (system, tool, assistant) keep the
    # legacy persist-only contract.
    #
    # Slash commands (Task 2): ``message.command`` names a registry
    # command. Validated HERE, before the turn (a rejected command
    # persists nothing); a skill adds ``skill_prompt`` (+ the command
    # record, finding 5) to the turn kwargs; the built-in compact
    # dispatches to ``ChatLoop.run_compact`` — a compact-only engine
    # run, NO user message persisted (Task 3).
    if message.role == "user" and state.chat_loop is not None:
        if message.mode is not None and message.mode not in {"orchestrate", "direct"}:
            raise HTTPException(400, f"Unknown turn mode: {message.mode!r}")
        command_kwargs: dict[str, Any] = {}
        if message.command is not None:
            command_kwargs = _resolve_command_kwargs(session_id, message, state)
        if command_kwargs.get("_compact_dispatch"):
            # Built-in /compact: not a turn — a compact-only engine run
            # on the session's binding. Only the mapped errors vary
            # (409 active turn / 404 unknown session); anything else is
            # the loop's own failure (500).
            try:
                entry = await state.chat_loop.run_compact(
                    session_id=session_id,
                    focus=command_kwargs.get("focus") or None,
                )
            except SessionRevisionConflict as e:
                raise HTTPException(409, str(e)) from e
            except ValueError as e:
                raise HTTPException(404, str(e)) from e
            except TurnActiveError as e:
                raise _turn_active_409_err(e) from e
            return {"success": True, "compaction": entry}
        try:
            turn_kwargs = {
                "session_id": session_id,
                "user_content": message.content,
            }
            if message.mode is not None:
                turn_kwargs["mode"] = message.mode
            if message.operation_id is not None:
                turn_kwargs["operation_id"] = message.operation_id
            if message.expected_revision is not None:
                turn_kwargs["expected_revision"] = message.expected_revision
            turn_kwargs.update(command_kwargs)
            assistant_msg = await state.chat_loop.run_turn(**turn_kwargs)
            return {
                "success": True,
                "assistant": assistant_msg,
            }
        except SessionRevisionConflict as e:
            raise HTTPException(409, str(e)) from e
        except ValueError as e:
            raise HTTPException(404, str(e)) from e
        except StaleOperationError as e:
            raise _stale_operation_409_err(e) from e
        except TurnActiveError as e:
            # Double-send guard: a turn is already running for this
            # session; the 409 payload carries the active turn's
            # snapshot so the UI can attach to it (no phantom
            # double-send).
            raise _turn_active_409_err(e) from e
        except Exception as e:  # noqa: BLE001
            # The loop is best-effort from the router's perspective:
            # if the orchestrator is unreachable, the loop itself
            # persists an explicit assistant error message before this
            # fires. Surface catastrophic failures (e.g. session not
            # found) as a 500.
            raise HTTPException(500, f"chat loop error: {e}") from e

    try:
        msg = await add_message(session_id, message)
    except ValueError as e:
        raise HTTPException(404, str(e))
    except TypeError as e:
        raise HTTPException(400, str(e))

    return {"success": True, "message": msg}


class RerunRequest(BaseModel):
    from_message_id: str
    # New user content (edit). Omitted/null = pure retry of the same text.
    content: Optional[str] = None
    mode: Optional[Literal["orchestrate", "direct"]] = None
    operation_id: Optional[str] = None
    expected_revision: Optional[int] = None


@router.post("/api/sessions/{session_id}/rerun")
async def api_rerun_turn(
    session_id: str,
    request: RerunRequest,
    state: AppState = Depends(get_state),
):
    """Re-run the turn starting at a past user message (edit + resend /
    retry). Later messages are flagged superseded (record, not
    deletion); an edit appends a revision user message with fork
    linkage (the original prompt survives) while a pure retry reuses
    the target row; the session binding is always kept. Returns the
    new assistant message."""
    if state.chat_loop is None:
        raise HTTPException(500, "chat loop unavailable")
    try:
        rerun_kwargs = {
            "session_id": session_id,
            "from_message_id": request.from_message_id,
            "content": request.content,
        }
        if request.mode is not None:
            rerun_kwargs["mode"] = request.mode
        if request.operation_id is not None:
            rerun_kwargs["operation_id"] = request.operation_id
        if request.expected_revision is not None:
            rerun_kwargs["expected_revision"] = request.expected_revision
        assistant_msg = await state.chat_loop.rerun_turn(**rerun_kwargs)
        return {"success": True, "assistant": assistant_msg}
    except SessionRevisionConflict as e:
        raise HTTPException(409, str(e)) from e
    except ValueError as e:
        raise HTTPException(404, str(e)) from e
    except TypeError as e:
        raise HTTPException(400, str(e)) from e
    except StaleOperationError as e:
        raise _stale_operation_409_err(e) from e
    except TurnActiveError as e:
        raise _turn_active_409_err(e) from e
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, f"chat loop error: {e}") from e


class UndoRequest(BaseModel):
    message_id: str
    operation_id: Optional[str] = None
    expected_revision: Optional[int] = None


class RedoRequest(BaseModel):
    operation_id: Optional[str] = None
    expected_revision: Optional[int] = None


@router.post("/api/sessions/{session_id}/undo")
async def api_undo_turn(
    session_id: str,
    request: UndoRequest,
    state: AppState = Depends(get_state),
):
    if state.chat_loop is None:
        raise HTTPException(500, "chat loop unavailable")
    try:
        result = await state.chat_loop.undo_turn(
            session_id=session_id,
            message_id=request.message_id,
            operation_id=request.operation_id,
            expected_revision=request.expected_revision,
        )
    except SessionRevisionConflict as e:
        raise HTTPException(409, str(e)) from e
    except UndoConflict as e:
        raise HTTPException(409, str(e)) from e
    except StaleOperationError as e:
        raise _stale_operation_409_err(e) from e
    except TurnActiveError as e:
        raise _turn_active_409_err(e) from e
    except UndoNotAvailable as e:
        raise HTTPException(400, str(e)) from e
    except ValueError as e:
        raise HTTPException(404, str(e)) from e
    await state.publish(
        "session.undo_changed",
        {"id": session_id, "status": "staged"},
    )
    return {"success": True, **result}


@router.post("/api/sessions/{session_id}/redo")
async def api_redo_turn(
    session_id: str,
    request: RedoRequest,
    state: AppState = Depends(get_state),
):
    if state.chat_loop is None:
        raise HTTPException(500, "chat loop unavailable")
    try:
        result = await state.chat_loop.redo_turn(
            session_id=session_id,
            operation_id=request.operation_id,
            expected_revision=request.expected_revision,
        )
    except SessionRevisionConflict as e:
        raise HTTPException(409, str(e)) from e
    except UndoConflict as e:
        raise HTTPException(409, str(e)) from e
    except StaleOperationError as e:
        raise _stale_operation_409_err(e) from e
    except TurnActiveError as e:
        raise _turn_active_409_err(e) from e
    except UndoNotAvailable as e:
        raise HTTPException(400, str(e)) from e
    except ValueError as e:
        raise HTTPException(404, str(e)) from e
    await state.publish(
        "session.undo_changed",
        {"id": session_id, "status": "cleared"},
    )
    return {"success": True, **result}


# ---------------------------------------------------------------------------
# Memory bank listing (other memory endpoints live in routers/memory.py)
# ---------------------------------------------------------------------------


@router.get("/api/memory/banks")
async def api_get_memory_banks():
    return {"banks": await get_memory_banks()}
