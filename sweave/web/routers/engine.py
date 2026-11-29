"""Native-engine endpoints (step 2).

Called by the ``sweave-engine`` sidecar over localhost with the same
``X-Sweave-MCP-Token`` guard as the MCP surface (the sidecar inherits
the server env, same as opencode-spawned MCP children). Not for the
web UI or general API consumers.

* ``POST /api/engine/permission`` — resolve one engine
  ``permission.asked``. The engine enforces the
  orchestrator-rendered map blindly; ``ask`` means ask (no scope
  re-evaluation here — the map already encodes scope, and a second
  evaluation could only drift from it). Creates a blocking human
  escalation (kind=permission, no timeout per the M1.11 ruling),
  waits for answered/skipped/timeout, and returns
  ``{"status", "response": "once"|"always"|"reject"}``. Skip/timeout
  map to ``reject`` (fail closed — same mapping as the opencode
  bridge in ``runtime/permission_bridge.py``). With
  ``{"wait": false}`` the endpoint returns the live escalation
  IMMEDIATELY (``{"status": "pending", "response": null,
  "escalation_id", ...}``) and the caller polls
  ``GET /api/delegations/{id}/escalation`` for the answer instead
  of holding the POST open: a held-open wait dies on the client's
  own idle timeout (Node ~300s, incident 2026-09-16) and takes the
  whole turn down with it. Additive — old callers that omit
  ``wait`` keep the blocking behaviour.
* ``POST /api/engine/spend-gate`` — the pre-call spend check (engine
  protocol v5). Body ``{"delegation_id", "at_start"}``; returns the
  :class:`sweave.spend.gate.Verdict` (go / wait / halt). Never blocks:
  the engine re-calls on ``wait``. No gate wired while a limit is set =
  ``halt`` / ``spend_gate_unreachable`` (fail closed).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, Body, Depends

from sweave.web.deps import get_state
from sweave.web.routers.mcp import _check_mcp_token
from sweave.web.state import AppState

logger = logging.getLogger(__name__)

router = APIRouter()


def map_engine_answer(status: str, response: Any) -> str:
    """Map an escalation outcome to once|always|reject (fail closed).

    Only an answered escalation can grant; skipped/timeout (or
    anything unparseable) reject. Same mapping as the opencode
    bridge: an "always" answer grants the session approval,
    deny/reject/no reject.
    """
    if str(status or "") != "answered":
        return "reject"
    low = str(response or "").strip().lower()
    if "always" in low:
        return "always"
    if "deny" in low or "reject" in low or low in ("no", "skip"):
        return "reject"
    return "once"


def _occupant_blocks_slot(occupant: Any, request_id: str) -> bool:
    """True when a pending occupant owns the slot and is not this ask.

    The one-record-per-delegation slot is owned by
    :class:`~sweave.runtime.escalation.EscalationStore`; this is the
    engine endpoint's named projection of that discipline, mirroring
    ``permission_bridge.resolve_hijack_request``. A pending occupant
    blocks the claim when it is

    * not a permission ask (a human question / notice owns its slot
      unconditionally - no-timeout questions can pend for days), or
    * a permission ask carrying a DIFFERENT ``requestID`` (a stranger's
      live ask).

    An ID-less permission occupant is a pre-ID-era corpse no live
    waiter can own, so this ask may reclaim it; a same-``requestID``
    occupant IS this same ask (``create_or_reuse`` returns it
    untouched). Pure function, so every caller shares one rule.

    Failing closed is the point: the engine cannot ask a second human
    question inside one slot, so an occupied slot must REJECT this ask
    (loop.js turns that into a loud ``permission rejected`` tool
    failure), never overwrite the stranger's record and never inherit
    its answer.
    """
    if not isinstance(occupant, dict):
        return False
    if occupant.get("status") != "pending":
        return False
    if occupant.get("kind") != "permission":
        return True
    occupant_id = (occupant.get("metadata") or {}).get("requestID")
    return occupant_id is not None and str(occupant_id) != str(request_id)


async def resolve_engine_permission(
    payload: dict[str, Any],
    *,
    escalation_store: Any,
) -> dict[str, Any]:
    """Create the blocking human escalation for one engine ask and wait.

    Returns ``{"status", "response", "delegation_id"}``. Never raises
    for payload problems (returns ``rejected``); store failures return
    ``{"status": "error", ...}`` so the engine fails its tool call
    loudly instead of hanging the turn.
    """
    delegation_id = str(payload.get("delegation_id") or "").strip()
    question = str(payload.get("question") or "").strip()
    if not delegation_id or not question:
        return {"status": "rejected", "reason": "missing delegation_id/question"}
    options = payload.get("options") or ["allow once", "always allow", "deny"]
    metadata = payload.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
    request_id = str(metadata.get("requestId") or metadata.get("requestID") or "")
    if not request_id:
        import uuid as _uuid

        request_id = f"eng_{_uuid.uuid4().hex[:10]}"
    # One spelling on the record, always: the store's reuse key reads
    # ``metadata.requestID`` (escalation.py) and the bridge's slot guard
    # reads the same key. loop.js sends ``requestId``; carrying both
    # forward under the canonical name means the ask this endpoint
    # creates is actually the ask ``create_or_reuse`` can recognise -
    # without it the engine's own re-ask never reuses, and the slot
    # guard below can never tell "mine" from "a stranger's".
    metadata = {**metadata, "requestID": request_id}
    try:
        occupying = await escalation_store.get(delegation_id=delegation_id)
    except Exception as e:  # noqa: BLE001
        logger.warning("engine_permission: slot read failed: %s", e)
        return {
            "status": "error",
            "reason": "escalation store unreadable",
            "response": "reject",
            "delegation_id": delegation_id,
        }
    if _occupant_blocks_slot(occupying, request_id):
        logger.warning(
            "engine_permission: slot occupied by %s (requestID %s); "
            "refusing to overwrite for %s",
            (occupying or {}).get("kind"),
            ((occupying or {}).get("metadata") or {}).get("requestID"),
            request_id,
        )
        return {
            "status": "error",
            "reason": "slot_occupied",
            "response": "reject",
            "delegation_id": delegation_id,
        }
    try:
        rec, _created = await escalation_store.create_or_reuse(
            delegation_id=delegation_id,
            question=question,
            options=list(options),
            kind="permission",
            audience="human",
            timeout_seconds=None,
            metadata=metadata,
            reuse_request_id=request_id,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("engine_permission: escalation create failed: %s", e)
        return {"status": "error", "reason": str(e)}
    if payload.get("wait") is False:
        # Poll mode: hand the live escalation back immediately so no
        # socket is held open for minutes (see module docstring).
        # ``response`` stays null until a human settles it — the
        # caller polls GET .../escalation and maps the settled
        # record with map_engine_answer itself.
        return {
            "status": str(rec.get("status", "pending")),
            "response": None,
            "escalation_id": rec.get("escalation_id"),
            "delegation_id": delegation_id,
        }
    # Blocking mode waits on THIS ask, never on whoever holds the slot:
    # a bare delegation_id read would resolve on a stranger's answer and
    # hand this tool call a grant the human never gave (the cross-talk
    # the slot guard above exists to prevent). The record's own
    # escalation_id is the identity; a record that changes hands (or
    # vanishes) breaks the wait and maps fail-closed to reject.
    esc: dict[str, Any] = {}
    while True:
        await asyncio.sleep(0.5)
        try:
            candidate = await escalation_store.get(delegation_id=delegation_id)
        except Exception:  # noqa: BLE001
            candidate = None
        if not isinstance(candidate, dict):
            break  # record gone: fail closed rather than wait on a ghost
        if candidate.get("escalation_id") != rec.get("escalation_id"):
            break  # changed hands: this ask was replaced, never assume
        esc = candidate
        if esc.get("status") != "pending":
            break
    status = str(esc.get("status", "")) if esc else "gone"
    response_value = map_engine_answer(status, esc.get("response"))
    return {
        "status": status,
        "response": response_value,
        "delegation_id": delegation_id,
    }


@router.post("/api/engine/permission")
async def engine_permission(
    payload: dict[str, Any] = Body(default={}),
    state: AppState = Depends(get_state),
    _token: None = Depends(_check_mcp_token),
) -> dict[str, Any]:
    """Resolve one engine permission ask (blocking; fail-closed)."""
    if state.escalation_store is None:
        return {"status": "error", "reason": "escalation store not wired"}
    try:
        return await resolve_engine_permission(
            payload if isinstance(payload, dict) else {},
            escalation_store=state.escalation_store,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("engine_permission: resolution failed: %s", e)
        return {"status": "error", "reason": str(e)}


@router.post("/api/engine/spend-gate")
async def engine_spend_gate(
    payload: dict[str, Any] = Body(default={}),
    state: AppState = Depends(get_state),
    _token: None = Depends(_check_mcp_token),
) -> dict[str, Any]:
    """The engine's pre-call spend check (one owner: SpendGate)."""
    from sweave.spend.gate import Verdict

    body = payload if isinstance(payload, dict) else {}
    delegation_id = str(body.get("delegation_id") or "")
    gate = getattr(state, "spend_gate", None)
    if gate is None:
        spend = state.config_manager.get().spend
        if spend.global_.limit_usd is not None or spend.per_run.limit_usd is not None:
            return Verdict(
                "halt", "spend_gate_unreachable",
                "A spending limit is set but the spend gate is not running.",
            ).to_dict()
        return Verdict("go").to_dict()
    verdict = await gate.verdict(delegation_id, at_start=bool(body.get("at_start")))
    return verdict.to_dict()
