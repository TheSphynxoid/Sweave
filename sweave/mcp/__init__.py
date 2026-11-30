"""Sweave MCP server (M1.6 step 1; M1.11 roles).

A stdio MCP server that exposes tools to the opencode sessions:

* ``defer(target, task, reason?, estimate?, blocking?, review?,
  review_reason?)`` -- hand work to a named specialist via
  ``POST /api/v2/tasks`` (parent_task_id = caller's delegation;
  agent = target). The submit path runs DelegationManager.validate
  (depth / loop / budget) and the per-specialist ServeRunner; the
  MCP server is a thin client of the existing JobRunner pipeline.
  ``estimate`` is the M2.0 record-only ``{tokens, seconds}`` object.
  ``review``/``review_reason`` is the orchestrator's submit-time
  choice on the automatic reviewer (false = none; still lands in
  review for the human).

* ``list_specialists()`` -- return the resolved specialist names with
  a one-line description (no secrets). Helps the orchestrator pick
  the right target without guessing.

* ``ask_human(question, options?, caller_delegation_id)`` --
  orchestrator -> human BLOCKING question (M1.11: replaces the
  native ``question`` tool, denied on both managed agents). No
  deadline; the ChatLoop holds the turn open until answered or
  skipped (skip guarded by a system confirm).

* ``escalate(message, caller_delegation_id)`` -- specialist ->
  orchestrator non-blocking notice (M1.11: the only sweave tool
  specialists may call). The specialist turn continues; the
  record waits in the global audit log.

**Auth**: localhost-only HTTP to the running Sweave server, plus a
shared token in the ``X-Sweave-MCP-Token`` header. The token is
auto-generated at first run and stored at ``~/.sweave/mcp_token``;
the per-project opencode.json (M1.6 step 3) injects it into the
spawned process via the ``environment`` block.

**Tool results** are plain-text success/error strings. Errors are
*instructions* the orchestrator can act on (e.g. "specialist busy:
sql-expert already has an unsettled delegation on this chain") -- not
stack traces. The MCP
protocol's structured ``isError`` flag is set so a code-mode
client can branch, but the orchestrator's text-mode path gets a
human-readable line either way.

**Stateless**: the server holds no per-call state. Opencode's
stdio transport restarts the server on every serve restart (free);
each request is its own HTTP call to the Sweave server.

Usage (when M1.6 step 3's plumbing is in place):

    opencode mcp list  # shows "sweave: connected"

Or directly:

    python -m sweave.mcp
"""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import sys
from pathlib import Path
from typing import Any

import httpx

import mcp.types as types
from mcp.server import Server
from mcp.server.stdio import stdio_server

logger = logging.getLogger("sweave.mcp")


# ---------------------------------------------------------------------------
# Token management
# ---------------------------------------------------------------------------


def _token_path() -> Path:
    """Path of the shared MCP token. Home-anchored (matches the
    anchored ``agents.yaml`` pattern from M1.2; never CWD-relative).
    """
    return Path.home() / ".sweave" / "mcp_token"


def get_or_create_token() -> str:
    """Return the persistent MCP token, creating one if needed.

    The token is 32 URL-safe random bytes (43 chars). Persisted at
    ``~/.sweave/mcp_token`` with mode 0o600 (best-effort on Windows;
    ignored silently if the platform doesn't support it).
    """
    path = _token_path()
    if path.exists():
        token = path.read_text(encoding="utf-8").strip()
        if token:
            return token
    path.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    path.write_text(token, encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        # Windows ACLs; not a hard failure
        pass
    return token


# ---------------------------------------------------------------------------
# Sweave server client
# ---------------------------------------------------------------------------


def _sweave_base_url() -> str:
    """Where the running Sweave server listens. The MCP server is
    a localhost-only client; it MUST point at a local server (the
    token + the loopback are the only auth surface).
    """
    host = os.environ.get("SWEAVE_HOST", "127.0.0.1")
    port = int(os.environ.get("SWEAVE_PORT", "8100"))
    return f"http://{host}:{port}"


def _auth_header(token: str) -> dict[str, str]:
    return {"X-Sweave-MCP-Token": token}


# ---------------------------------------------------------------------------
# Tool handlers
# ---------------------------------------------------------------------------


# Module-level so tests can monkeypatch the network layer.
async def _http_post(path: str, body: dict[str, Any], token: str) -> dict[str, Any]:
    async with httpx.AsyncClient(base_url=_sweave_base_url(), timeout=30.0) as client:
        r = await client.post(
            path,
            json=body,
            headers=_auth_header(token),
        )
        # 4xx/5xx -> raise with the API's error detail so the tool
        # result string carries the actionable error.
        if r.status_code >= 400:
            detail: Any
            try:
                detail = r.json().get("detail", r.text)
            except Exception:
                detail = r.text
            raise RuntimeError(f"{path} -> {r.status_code}: {detail}")
        return r.json()


async def _http_get(path: str, token: str) -> dict[str, Any]:
    """GET sibling of :func:`_http_post` (same error mapping)."""
    async with httpx.AsyncClient(base_url=_sweave_base_url(), timeout=30.0) as client:
        r = await client.get(path, headers=_auth_header(token))
        if r.status_code >= 400:
            detail: Any
            try:
                detail = r.json().get("detail", r.text)
            except Exception:
                detail = r.text
            raise RuntimeError(f"{path} -> {r.status_code}: {detail}")
        return r.json()


def _result_text(text: str, *, is_error: bool = False) -> types.CallToolResult:
    """Build a CallToolResult from a plain-text payload. Errors stay
    plain text so the orchestrator's text-mode path can act on them
    directly; the ``isError`` flag is set for code-mode clients.
    """
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=text)],
        isError=is_error,
    )


def _caller_id_rejection(caller_delegation_id: object) -> str | None:
    """2026-10-02 security pass: the caller id is LLM-supplied and
    both becomes a filesystem key (escalation file, parent trace) and
    is interpolated into request URLs. Return the ``rejected:`` line
    when it fails the path-safety rules, else ``None``.

    The engine sidecar URL-encodes before interpolating
    (``encodeURIComponent`` in sweave.js); this validates at the
    source so both layers agree.
    """
    from sweave.security import UnsafeIdentifier, require_safe_identifier

    try:
        require_safe_identifier(
            caller_delegation_id, field="caller_delegation_id"
        )
    except UnsafeIdentifier as e:
        return f"rejected: 'caller_delegation_id' {e.reason}"
    return None


def _url_id(value: str) -> str:
    """Quote an already-validated id for URL-path interpolation.

    Validation blocks the structurally dangerous characters
    (separators, ``..``); this encodes the remainder (``#`` would
    otherwise lop the path at the fragment). Mirrors the engine's
    ``encodeURIComponent`` discipline.
    """
    from urllib.parse import quote

    return quote(value, safe="")


def _token_from_env_or_file() -> str:
    """Return the MCP token, preferring the env var when set.

    The ``SWEAVE_MCP_TOKEN`` env var is the seam the opencode-spawned
    subprocess uses (M1.6 step 3): the per-project opencode.json's
    ``environment.SWEAVE_MCP_TOKEN`` block reads the token from the
    app's lifespan export, so the subprocess doesn't need to read the
    home file directly. The home-file path stays the fallback for
    when the env var isn't set.
    """
    env_token = os.environ.get("SWEAVE_MCP_TOKEN")
    if env_token:
        return env_token
    return get_or_create_token()


# Tool: list_specialists
# Returns the resolved specialist pool as plain text: one per line
# "<name> -- <description>". No secrets, no system prompts, no model
# details -- the orchestrator only needs to pick a target.


async def _list_specialists(
    ctx: Any, params: types.CallToolRequestParams
) -> types.CallToolResult:
    """List resolved specialists (one per line: "<name> -- <desc>").

    Takes no arguments; ``params.arguments`` is ignored.
    """
    from sweave.web.state import AppState  # noqa: F401  (import-time cycle guard)

    token = _token_from_env_or_file()
    try:
        data = await _http_get("/api/mcp/specialists", token)
    except Exception as e:
        logger.exception("list_specialists failed")
        return _result_text(f"error: {type(e).__name__}: {e}", is_error=True)
    specialists = data.get("specialists", [])
    if not specialists:
        return _result_text("(no specialists available)", is_error=False)
    lines = [f"{s['name']} -- {s.get('description', '').strip() or '(no description)'}"
             for s in specialists]
    return _result_text("\n".join(lines), is_error=False)


# Tool: defer
# Submits a child delegation. ``caller_delegation_id`` is supplied via
# the MCP context (opencode includes the session/turn id; we get the
# caller delegation id from the request via the orchestrator's prompt
# contract -- the caller passes it explicitly in the args).
#
# Why explicit: the opencode MCP context doesn't carry an opaque
# sweave-delegation id; the orchestrator's tool-call includes it as
# ``caller_delegation_id`` in the arguments (per the orchestrator
# prompt contract in M1.6 step 3).


async def _defer(ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
    """Hand ``task`` to specialist ``target`` and return a confirmation line.

    Arguments (per the orchestrator's tool contract):
    * ``target`` (str, required): the specialist name.
    * ``task`` (str, required): the work for the specialist.
    * ``reason`` (str, optional): the orchestrator's rationale; recorded
      on the trace for the R6 dispatch training signal.
    * ``caller_delegation_id`` (str, required): the orchestrator's own
      delegation id; the new delegation's ``parent_task_id`` is set to
      this so the chain links and parent-gating (M1.6 step 3) work.
    * ``estimate`` (object, optional, M2.0): caller-supplied
      ``{tokens, seconds}`` estimate (record only — no enforcement).
      Must be an object when present (else a ``rejected:`` line);
      numeric validation happens at the submit endpoint (a 422 there
      surfaces as an ``error:`` line the orchestrator can retry
      without).
    * ``blocking`` (bool, optional, M2.1): wait-set opt-in. True =
      this child joins the synthesis join set (the turn waits on
      it); False = fire-and-forget into the Children lane. Omitted
      on a chat-turn defer defaults to True (2026-09-14 ruling);
      omitted elsewhere defaults to False.
      Must be a bool when present (else a ``rejected:`` line, same
      discipline as the estimate non-dict guard).
    * ``review`` (bool, optional, v20 2026-11-30): the orchestrator's
      explicit choice on the AUTOMATIC reviewer. Omitted = reviewed
      exactly as today. True = explicit ask (a reviewer may start as
      today). False = no automatic reviewer for this child: it still
      lands in ``review`` (needs_attention + the promote card stay —
      the human sees the diff material and promotes); only the
      backstop's reviewer auto-start is suppressed. Must be a bool
      when present (else a ``rejected:`` line).
    * ``review_reason`` (str, optional): required and non-empty when
      ``review`` is False (a skip without a reason is rejected:
      ``'review_reason' is required when review is false`` — fix the
      call and retry); refused without an explicit ``review`` (the
      delegator's rationale already has ``reason``). Capped at 2000
      chars (the report_back summary bound — an LLM-supplied string
      persisted on the record).

    Returns plain text:
    * success: "queued: <delegation_id> (target=<target>, depth=<n>)"
    * rejection: "rejected: <reason>" with ``isError=True`` so the
      orchestrator can adjust (pick a different target, wait for a
      child to complete, etc.).
    """
    args = params.arguments or {}
    target = args.get("target")
    task = args.get("task")
    reason = args.get("reason") or ""
    caller_delegation_id = args.get("caller_delegation_id")
    estimate = args.get("estimate")
    blocking = args.get("blocking")
    review = args.get("review")
    review_reason = args.get("review_reason")

    if not isinstance(target, str) or not target.strip():
        return _result_text("rejected: 'target' is required and must be a non-empty string", is_error=True)
    if not isinstance(task, str) or not task.strip():
        return _result_text("rejected: 'task' is required and must be a non-empty string", is_error=True)
    if not isinstance(caller_delegation_id, str) or not caller_delegation_id.strip():
        return _result_text(
            "rejected: 'caller_delegation_id' is required "
            "(the orchestrator's own delegation id; set it in the tool call)",
            is_error=True,
        )
    _caller_rejection = _caller_id_rejection(caller_delegation_id)
    if _caller_rejection:
        return _result_text(_caller_rejection, is_error=True)
    if estimate is not None and not isinstance(estimate, dict):
        return _result_text(
            "rejected: 'estimate' must be an object like "
            "{tokens: 1000, seconds: 60} when present",
            is_error=True,
        )
    if blocking is not None and not isinstance(blocking, bool):
        return _result_text(
            "rejected: 'blocking' must be a boolean when present "
            "(true = join the synthesis wait-set, false = "
            "fire-and-forget; omitted on a chat-turn defer joins "
            "by default)",
            is_error=True,
        )
    if review is not None and not isinstance(review, bool):
        return _result_text(
            "rejected: 'review' must be a boolean when present "
            "(true = reviewer starts as today, false = no automatic "
            "reviewer; omitted = reviewed as today)",
            is_error=True,
        )
    if review_reason is not None and not isinstance(review_reason, str):
        return _result_text(
            "rejected: 'review_reason' must be a string when present",
            is_error=True,
        )
    if review_reason is not None and review is None:
        return _result_text(
            "rejected: 'review_reason' is only valid when 'review' is "
            "stated (pass review: true or review: false)",
            is_error=True,
        )
    if review is False and not (review_reason and review_reason.strip()):
        # A skip without a why is refused at the boundary — the
        # orchestrator fixes the call and retries (malformed-call
        # remedy class).
        return _result_text(
            "rejected: 'review_reason' is required when review is false",
            is_error=True,
        )
    if review_reason is not None and len(review_reason) > 2000:
        # Same bound as report_back's summary (the v2 route pins it as
        # REVIEW_REASON_MAX_CHARS): the reason is an LLM-supplied
        # string persisted on the record, so both entry points cap it.
        return _result_text(
            "rejected: 'review_reason' must be at most 2000 characters "
            "when present",
            is_error=True,
        )

    body: dict[str, Any] = {
        "task": task,
        "agent": target,
        "parent_task_id": caller_delegation_id,
    }
    if reason:
        body["reason"] = reason
    if estimate is not None:
        body["estimate"] = estimate
    if blocking is not None:
        body["blocking"] = blocking
    if review is not None:
        body["review"] = review
        if review_reason is not None:
            body["review_reason"] = review_reason

    token = _token_from_env_or_file()
    try:
        data = await _http_post("/api/v2/tasks", body, token)
    except Exception as e:
        # Convert the HTTP error into an "instruction" the orchestrator
        # can act on. DelegationManager rejections (loop / depth /
        # budget) come back as 4xx with a "detail" string; surface
        # them as plain text so the orchestrator's text path can read.
        msg = str(e)
        # Chain-rule rejections (specialist busy / depth / budget) come
        # back as 4xx with a "detail" string; surface them as plain text
        # so the orchestrator's text path can read. Matched on the
        # message because that is the contract; "specialist busy" is the
        # renamed "loop detected" (2026-09-30 — the rule was always a
        # concurrency limit, and the old wording taught the orchestrator
        # to avoid specialists that were merely busy).
        low = msg.lower()
        if (
            "specialist busy" in low
            or "loop detected" in low
            or "depth" in low
            or "budget" in low
        ):
            return _result_text(f"rejected: {msg}", is_error=True)
        return _result_text(f"error: {msg}", is_error=True)
    delegation_id = data.get("delegation_id", "?")
    return _result_text(f"queued: {delegation_id} (target={target})", is_error=False)


# Tool: ask_human (M1.9 step 3; M1.11 blocking question)
#
# Orchestrator -> human blocking question. Replaces the native
# opencode ``question`` tool (denied on both managed agents via
# ``runtime/agent_permission.py`` — the headless serve cannot
# answer it and Sweave never intercepts it).
#
# Semantics: the MCP call itself returns immediately with
# ``escalated: <id> (no deadline — waits for answer)``; the
# ChatLoop holds the chat turn open (no assistant message
# persisted) until the escalation resolves to ``answered`` or
# ``skipped``, then runs synthesis with the outcome injected. No
# timeout by user ruling 2026-09-10. Skip is the opencode-Esc
# equivalent, guarded by a system-issued confirm in the UI.
#
# Why explicit caller_delegation_id: the opencode MCP context
# doesn't carry an opaque sweave-delegation id (same reason as
# ``defer``). The orchestrator's tool-call provides it.


async def _ask_human(ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
    """Ask the human a blocking question. The turn waits for an answer.

    Arguments (per the orchestrator's tool contract):
    * ``question`` (str): the question for the human (legacy single
      ask). Required unless ``questions`` is provided.
    * ``questions`` (list[{question, options?}], optional): batch
      form, max 5 (TOOL_CARDS step 3); wins over ``question``.
    * ``options`` (list[str], optional): choices for the legacy
      single question; when present, the UI shows multiple-choice
      buttons; when absent, a free-form text input.
    * ``caller_delegation_id`` (str, required): the asking
      delegation's id; the escalation is keyed to it.

    Returns plain text:
    * success: ``"escalated: <escalation_id> (no deadline — waits for answer)"``
      The ChatLoop holds the turn open; the synthesis turn carries
      the human's answer (or the skip note).
    * rejection: ``"rejected: <reason>"`` with ``isError=True`` for
      missing fields / network failures.
    """
    args = params.arguments or {}
    question = args.get("question")
    options = args.get("options")
    questions = args.get("questions")
    caller_delegation_id = args.get("caller_delegation_id")

    # Batch (TOOL_CARDS step 3, additive): questions[] (max 5) wins
    # over the legacy question/options pair; >5 -> rejected (never
    # a crash). Rejected strings are IDENTICAL to the engine's
    # callAskHuman (contract parity).
    if questions is not None:
        if not isinstance(questions, list) or not questions:
            return _result_text(
                "rejected: 'questions' must be a non-empty list of "
                "{question, options?} objects when provided",
                is_error=True,
            )
        if len(questions) > 5:
            return _result_text(
                "rejected: at most 5 questions per ask_human call "
                "(batch cap; split into multiple asks)",
                is_error=True,
            )
        for item in questions:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("question"), str)
                or not item.get("question").strip()
            ):
                return _result_text(
                    "rejected: every 'questions' entry needs a "
                    "non-empty 'question' string",
                    is_error=True,
                )
            opts = item.get("options")
            if opts is not None and (
                not isinstance(opts, list)
                or not all(isinstance(o, str) for o in opts)
            ):
                return _result_text(
                    "rejected: every 'questions' entry 'options' must "
                    "be a list of strings when provided",
                    is_error=True,
                )

    if not isinstance(question, str) or not question.strip():
        if not (isinstance(questions, list) and questions):
            return _result_text(
                "rejected: 'question' is required and must be a non-empty string",
                is_error=True,
            )
        question = ""  # batch present: questions[] wins

    if options is not None and (
        not isinstance(options, list)
        or not all(isinstance(o, str) for o in options)
    ):
        return _result_text(
            "rejected: 'options' must be a list of strings when provided",
            is_error=True,
        )
    if not isinstance(caller_delegation_id, str) or not caller_delegation_id.strip():
        return _result_text(
            "rejected: 'caller_delegation_id' is required "
            "(the asking delegation's id; set it in the tool call)",
            is_error=True,
        )
    _caller_rejection = _caller_id_rejection(caller_delegation_id)
    if _caller_rejection:
        return _result_text(_caller_rejection, is_error=True)

    body: dict[str, Any] = {
        "question": question or "",
        "caller_delegation_id": caller_delegation_id,
        "kind": "question",
        "audience": "human",
    }
    if options:
        body["options"] = list(options)
    if questions:
        body["questions"] = [
            {
                "question": str(item.get("question")),
                **(
                    {"options": list(item["options"])}
                    if item.get("options")
                    else {}
                ),
            }
            for item in questions
        ]

    token = _token_from_env_or_file()
    try:
        data = await _http_post(
            f"/api/delegations/{_url_id(caller_delegation_id)}/escalate",
            body,
            token,
        )
    except Exception as e:
        msg = str(e)
        return _result_text(f"error: {msg}", is_error=True)

    escalation_id = data.get("escalation_id", "?")
    return _result_text(
        f"escalated: {escalation_id} (no deadline — waits for answer; "
        "the turn holds until answered or skipped)",
        is_error=False,
    )


# Tool: escalate (M1.11)
#
# Specialist -> orchestrator non-blocking notice. A blocked
# specialist (missing context, conflicting instructions, needs a
# re-plan) reports up instead of guessing or failing silently.
# The specialist's own turn finishes normally. Mailbox rule: the
# chat loop resolves the notice as ``seen`` once a synthesis turn
# incorporates it (no human ack — the human was never its
# audience); questions and permission asks are never touched.
# Stragglers (filed after their turn's synthesis) stay pending for
# the human lanes until dismissed.
#
# Permission: the only sweave MCP tool specialists may call
# (``agent_permission.py`` denies defer/list/ask_human explicitly
# and allows this one by omission).


async def _escalate(ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
    """Escalate a notice to the orchestrator (non-blocking).

    Arguments:
    * ``message`` (str, required): what is blocked + what is needed.
    * ``caller_delegation_id`` (str, required): the escalating
      delegation's id; the escalation is keyed to it.

    Returns ``"escalated: <escalation_id> (to orchestrator)"`` on
    success; ``"rejected: <reason>"`` with ``isError=True``
    otherwise.
    """
    args = params.arguments or {}
    message = args.get("message")
    caller_delegation_id = args.get("caller_delegation_id")

    if not isinstance(message, str) or not message.strip():
        return _result_text(
            "rejected: 'message' is required and must be a non-empty string",
            is_error=True,
        )
    if not isinstance(caller_delegation_id, str) or not caller_delegation_id.strip():
        return _result_text(
            "rejected: 'caller_delegation_id' is required "
            "(the escalating delegation's id; set it in the tool call)",
            is_error=True,
        )
    _caller_rejection = _caller_id_rejection(caller_delegation_id)
    if _caller_rejection:
        return _result_text(_caller_rejection, is_error=True)

    body: dict[str, Any] = {
        "question": message.strip(),
        "caller_delegation_id": caller_delegation_id.strip(),
        "kind": "escalation",
        "audience": "orchestrator",
    }
    token = _token_from_env_or_file()
    try:
        data = await _http_post(
            f"/api/delegations/{_url_id(caller_delegation_id.strip())}/escalate",
            body,
            token,
        )
    except Exception as e:
        return _result_text(f"error: {e}", is_error=True)
    escalation_id = data.get("escalation_id", "?")
    return _result_text(
        f"escalated: {escalation_id} (to orchestrator; "
        "your turn continues — state the block in your summary too)",
        is_error=False,
    )


async def _verdict(ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
    """A reviewer files its decision on the finished task it reviews.

    The server derives the judged record from the caller's own record
    (``sweave.runtime.review.review_target_of``) and answers one
    contract line: ``verdict:`` or ``rejected:``.
    """
    args = params.arguments or {}
    caller_delegation_id = args.get("caller_delegation_id")
    if not isinstance(caller_delegation_id, str) or not caller_delegation_id.strip():
        return _result_text(
            "rejected: 'caller_delegation_id' is required "
            "(your delegation id; set it in the tool call)",
            is_error=True,
        )
    _caller_rejection = _caller_id_rejection(caller_delegation_id)
    if _caller_rejection:
        return _result_text(_caller_rejection, is_error=True)
    body: dict[str, Any] = {
        "caller_delegation_id": caller_delegation_id.strip(),
        "decision": args.get("decision"),
        "comments": args.get("comments") or "",
    }
    if isinstance(args.get("confidence"), int | float):
        body["confidence"] = args["confidence"]
    try:
        data = await _http_post("/api/mcp/verdict", body, _token_from_env_or_file())
    except Exception as e:
        return _result_text(f"error: {e}", is_error=True)
    text = str(data.get("text") or "error: empty response")
    return _result_text(text, is_error=not text.startswith("verdict:"))


def _handoff_text(data: dict[str, Any]) -> types.CallToolResult:
    """The server's single contract line; ``rejected:`` lines are errors."""
    text = str(data.get("text") or "error: empty response")
    return _result_text(text, is_error=not text.startswith(("queued:", "escalated:", "reported:")))


async def _hand_off(ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
    """Hand a separate stream of work to a NEW session (orchestrator only).

    Unlike ``defer``, this turn never waits on it: the new session runs on
    its own and its report arrives in a later turn. Returns ``queued:``,
    ``escalated:`` (awaiting human confirmation) or ``rejected: <reason>``.
    """
    args = params.arguments or {}
    brief = args.get("brief")
    caller_delegation_id = args.get("caller_delegation_id")
    if not isinstance(brief, str) or not brief.strip():
        return _result_text(
            "rejected: 'brief' is required and must be a non-empty string", is_error=True
        )
    _caller_rejection = _caller_id_rejection(caller_delegation_id)
    if _caller_rejection:
        return _result_text(_caller_rejection, is_error=True)
    body: dict[str, Any] = {
        "brief": brief.strip(),
        "title": args.get("title") if isinstance(args.get("title"), str) else None,
        "reason": str(args.get("reason") or ""),
        "caller_delegation_id": str(caller_delegation_id).strip(),
    }
    try:
        data = await _http_post("/api/mcp/handoffs", body, _token_from_env_or_file())
    except Exception as e:
        return _result_text(f"error: {e}", is_error=True)
    return _handoff_text(data)


async def _report_back(ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
    """Send this handed-off session's one structured report to its origin."""
    args = params.arguments or {}
    caller_delegation_id = args.get("caller_delegation_id")
    _caller_rejection = _caller_id_rejection(caller_delegation_id)
    if _caller_rejection:
        return _result_text(_caller_rejection, is_error=True)
    body: dict[str, Any] = {
        "status": args.get("status"),
        "summary": args.get("summary"),
        "outcomes": args.get("outcomes") or [],
        "artifacts": args.get("artifacts") or [],
        "open_questions": args.get("open_questions") or [],
        "caller_delegation_id": str(caller_delegation_id).strip(),
    }
    try:
        data = await _http_post("/api/mcp/handoffs/report", body, _token_from_env_or_file())
    except Exception as e:
        return _result_text(f"error: {e}", is_error=True)
    return _handoff_text(data)


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------


def _managed_session() -> bool:
    """True iff this server was launched by a Sweave-managed serve.

    Standalone opencode sessions discover the same per-project
    ``opencode.json`` via upward config resolution and would
    otherwise pay full MCP-tool context overhead for tools that can
    only work against the Sweave API anyway. Managed spawns always
    carry ``SWEAVE_MCP_TOKEN`` (lifespan export -> opencode.json
    ``environment`` block -> serve env, empty-string when absent so
    ``bool()`` stays False); standalone sessions never do.
    Unprovisioned servers list zero tools AND reject calls.
    """
    return bool(os.environ.get("SWEAVE_MCP_TOKEN"))


def build_server() -> Server:
    # NOTE: handlers are registered against the *params* models, not
    # the full request models. The runner validates the incoming
    # ``params`` member against the registered type: registering
    # ``CallToolRequest`` (whose ``params`` field is required) rejects
    # every tools/call with -32602 "Invalid request parameters"
    # (2026-09-09: list_specialists/defer/ask_human were all broken
    # over the wire; tools/list only worked by accident of all-default
    # fields). The params models are the SDK's documented contract.
    server = Server("sweave-mcp")
    server.add_request_handler(
        "tools/list", types.PaginatedRequestParams, _list_tools_handler
    )
    server.add_request_handler(
        "tools/call", types.CallToolRequestParams, _call_tool_dispatcher
    )
    return server


async def _list_tools_handler(
    ctx: Any, params: types.PaginatedRequestParams
) -> types.ListToolsResult:
    # Outside a Sweave-managed session the tool schemas are pure
    # context overhead (they cannot work without the Sweave API +
    # token), so list nothing. Silent by design: exiting non-zero
    # would spam every standalone launch with MCP errors.
    if not _managed_session():
        return types.ListToolsResult(tools=[])
    return types.ListToolsResult(
        tools=[
            types.Tool(
                name="list_specialists",
                description=(
                    "Resolved specialists (name + one line). No secrets "
                    "or prompts. Pick a defer target."
                ),
                inputSchema={"type": "object", "properties": {}, "required": []},
            ),
            types.Tool(
                name="defer",
                description=(
                    "Hand work to a named specialist as a child "
                    "delegation. Returns `queued: <id>` (end your turn; "
                    "a follow-up turn synthesizes blocking children) "
                    "or `rejected: <reason>` (specialist busy / depth / "
                    "budget — end your turn and follow up, or pick "
                    "another target). Optional `review`: false skips "
                    "the automatic reviewer for the child (it still "
                    "lands in review for the human to promote) and "
                    "requires `review_reason`."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "target": {"type": "string", "description": "Specialist name (list_specialists if unsure)."},
                        "task": {"type": "string", "description": "The work. Be specific; the specialist has no other context."},
                        "reason": {"type": "string", "description": "Why this specialist (trace + training signal)."},
                        "caller_delegation_id": {
                            "type": "string",
                            "description": "Your delegation id; links the chain.",
                        },
                        "estimate": {
                            "type": "object",
                            "description": (
                                "Optional {tokens, seconds} cost guess "
                                "(record-only)."
                            ),
                        },
                        "blocking": {
                            "type": "boolean",
                            "description": (
                                "True = your turn waits for it and "
                                "synthesizes the result; false = "
                                "fire-and-forget to Children."
                            ),
                        },
                        "review": {
                            "type": "boolean",
                            "description": (
                                "Review choice. true = a reviewer may "
                                "start as today; false = no automatic "
                                "reviewer (the task still lands in "
                                "review for the human to promote) — "
                                "requires review_reason. Omitted = "
                                "reviewed as today."
                            ),
                        },
                        "review_reason": {
                            "type": "string",
                            "description": (
                                "Why the reviewer is skipped (required "
                                "when review is false, at most 2000 "
                                "chars)."
                            ),
                        },
                    },
                    "required": ["target", "task", "caller_delegation_id"],
                },
            ),
            types.Tool(
                name="hand_off",
                description=(
                    "Start a NEW session for a separate stream of work you "
                    "will not wait on (defer is for work this turn needs). "
                    "Returns `queued: <id> session <sid>`, `escalated:` "
                    "(the human must approve) or `rejected: <reason>`. "
                    "Its report arrives in a later turn."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "brief": {"type": "string", "description": "Everything the new session needs; it has no other context."},
                        "title": {"type": "string", "description": "Short session name."},
                        "reason": {"type": "string", "description": "Why a separate session (shown to the human)."},
                        "caller_delegation_id": {"type": "string", "description": "Your delegation id."},
                    },
                    "required": ["brief", "reason", "caller_delegation_id"],
                },
            ),
            types.Tool(
                name="report_back",
                description=(
                    "Only in a session started by a handoff: send the ONE "
                    "report back to the session that handed off. Call it "
                    "when the brief is done (or cannot be)."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "status": {"type": "string", "enum": ["completed", "partial", "abandoned"]},
                        "summary": {"type": "string", "description": "What happened, at most 2000 chars."},
                        "outcomes": {"type": "array", "items": {"type": "string"}},
                        "artifacts": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "kind": {"type": "string", "enum": ["branch", "pr", "file", "delegation"]},
                                    "ref": {"type": "string"},
                                },
                                "required": ["kind", "ref"],
                            },
                        },
                        "open_questions": {"type": "array", "items": {"type": "string"}},
                        "caller_delegation_id": {"type": "string", "description": "Your delegation id."},
                    },
                    "required": ["status", "summary", "caller_delegation_id"],
                },
            ),
            types.Tool(
                name="ask_human",
                description=(
                    "Ask the human a blocking question (replaces the "
                    "native question tool). No deadline: the turn holds "
                    "until answered or skipped. Answer: POST "
                    "/api/delegations/{id}/answer; skip: POST "
                    "/api/delegations/{id}/skip."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "question": {
                            "type": "string",
                            "description": (
                                "The question for the human (legacy "
                                "single ask). Required unless "
                                "'questions' is provided."
                            ),
                        },
                        "options": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": (
                                "Optional choices (rendered as buttons; "
                                "absent = free-form input)."
                            ),
                        },
                        "questions": {
                            "type": "array",
                            "maxItems": 5,
                            "description": (
                                "Optional batch form: [{question, "
                                "options?}] (max 5); one card, every "
                                "question answered before the turn "
                                "proceeds. Wins over question/options."
                            ),
                            "items": {
                                "type": "object",
                                "properties": {
                                    "question": {"type": "string"},
                                    "options": {
                                        "type": "array",
                                        "items": {"type": "string"},
                                    },
                                },
                                "required": ["question"],
                            },
                        },
                        "caller_delegation_id": {
                            "type": "string",
                            "description": "Your delegation id; keys the escalation.",
                        },
                    },
                    "required": ["question", "caller_delegation_id"],
                },
            ),
            types.Tool(
                name="escalate",
                description=(
                    "Notice to the orchestrator (non-blocking). Use when "
                    "blocked or needing a re-plan; your turn continues — "
                    "state the block in your summary too. Lands in the "
                    "audit log needing attention."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "message": {
                            "type": "string",
                            "description": "What is blocked + what is needed.",
                        },
                        "caller_delegation_id": {
                            "type": "string",
                            "description": "Your delegation id; keys the escalation.",
                        },
                    },
                    "required": ["message", "caller_delegation_id"],
                },
            ),
            types.Tool(
                name="verdict",
                description=(
                    "Reviewers only: file your decision on the finished "
                    "task you were started to review. approve, or "
                    "request_changes with the blocking findings as "
                    "comments (that starts the fix round). Call it once, "
                    "at the end. Returns `verdict:` or `rejected:`."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "decision": {
                            "type": "string",
                            "enum": ["approve", "request_changes"],
                        },
                        "comments": {
                            "type": "string",
                            "description": "Findings, blocking first, with file references.",
                        },
                        "confidence": {"type": "number"},
                        "caller_delegation_id": {
                            "type": "string",
                            "description": "Your delegation id (the reviewer's).",
                        },
                    },
                    "required": ["decision", "caller_delegation_id"],
                },
            ),
        ]
    )


# Dispatcher: route by tool name (the server only registers one
# request handler per JSON-RPC method, not per tool).
async def _call_tool_dispatcher(
    ctx: Any, params: types.CallToolRequestParams
) -> types.CallToolResult:
    # Belt-and-braces with the empty tools/list above: a client that
    # cached tool names (or calls blind) gets a clean rejection,
    # never an authenticated call.
    if not _managed_session():
        return _result_text(
            "sweave tools are unavailable outside Sweave-managed "
            "sessions (no SWEAVE_MCP_TOKEN). Launch via Sweave.",
            is_error=True,
        )
    if params.name == "defer":
        return await _defer(ctx, params)
    if params.name == "list_specialists":
        return await _list_specialists(ctx, params)
    if params.name == "ask_human":
        return await _ask_human(ctx, params)
    if params.name == "escalate":
        return await _escalate(ctx, params)
    if params.name == "hand_off":
        return await _hand_off(ctx, params)
    if params.name == "report_back":
        return await _report_back(ctx, params)
    if params.name == "verdict":
        return await _verdict(ctx, params)
    return _result_text(f"unknown tool: {params.name}", is_error=True)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


async def main() -> None:
    # Best-effort: pre-create the token so the per-project opencode.json
    # env block can read it via SWEAVE_MCP_TOKEN (set by step 3's plumbing).
    get_or_create_token()
    server = build_server()
    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            server.create_initialization_options(),
        )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        sys.exit(0)
