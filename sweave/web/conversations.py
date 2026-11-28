"""Session conversations: one specialist's engine session inside one session.

Spec: ``docs/superpowers/specs/2026-11-22-session-tree-specialist-chats-design.md``
(§3-§4). Read-only projector; never writes and never raises on a missing
trace or journal.

Owners (AGENTS.md A3), stated once:

* **Which conversations a session has** is answered by delegation records:
  every specialist delegation records the engine session it ran in
  (``Delegation.engine_session_id``). ``Session.specialist_sessions`` holds
  only the *current* binding per name, so it cannot list a conversation from
  before a rebind; the records can.
* **What a conversation contains** is the engine journal, projected by
  :func:`sweave.web.transcript_view.render_transcript_blocks`.

A conversation is keyed by its engine session id, never by the specialist's
name: a name breaks on rename and is inherited by a recreated specialist.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from sweave.runtime.delegation_store import Delegation
from sweave.timestamps import stamp

TITLE_MAX_CHARS = 80

Harness = Literal["engine", "opencode", "unknown"]
Placement = Literal["exact", "approximate", "unplaced"]


def harness_of(conversation_id: str) -> Harness:
    """Which harness an engine session id belongs to, from its prefix."""
    if conversation_id.startswith("eng_"):
        return "engine"
    if conversation_id.startswith("ses_"):
        return "opencode"
    return "unknown"


def _members(records: Iterable[Delegation], session_id: str) -> list[Delegation]:
    """Specialist delegations of this session that ran in a known engine session."""
    return [
        r
        for r in records
        if r.kind == "task"
        and r.parent_session_id == session_id
        and r.engine_session_id
    ]


def _activity(record: Delegation) -> datetime:
    return record.updated_at or record.created_at


def _title(task: str) -> str:
    first = (task or "").strip().splitlines()[0] if (task or "").strip() else ""
    return first[:TITLE_MAX_CHARS]


def list_conversations(
    records: Iterable[Delegation], session_id: str
) -> list[dict[str, Any]]:
    """The session's conversations, newest activity first.

    ``earlier`` marks every conversation of an agent except its most recent
    one -- the rows a rebind left behind.
    """
    groups: dict[str, list[Delegation]] = {}
    for record in _members(records, session_id):
        groups.setdefault(str(record.engine_session_id), []).append(record)
    rows: list[dict[str, Any]] = []
    for conversation_id, tasks in groups.items():
        tasks.sort(key=lambda r: r.created_at)
        latest = max(tasks, key=_activity)
        rows.append(
            {
                "conversation_id": conversation_id,
                "agent": latest.agent,
                "harness": harness_of(conversation_id),
                "latest_status": latest.status,
                "task_count": len(tasks),
                "last_activity": stamp(_activity(latest)),
                "earlier": False,
            }
        )
    rows.sort(key=lambda r: r["last_activity"], reverse=True)
    seen_agents: set[str] = set()
    for row in rows:  # newest first, so the first row per agent is its latest
        row["earlier"] = row["agent"] in seen_agents
        seen_agents.add(row["agent"])
    return rows


def _traced_user_message_ids(trace_dir: Path, delegation_id: str) -> list[str]:
    from sweave.web.detail_view import _read_trace_events

    try:
        events = _read_trace_events(trace_dir, delegation_id)
    except Exception:  # noqa: BLE001 - a bad trace never fails the view
        return []
    return [
        str(ev["id"])
        for ev in events
        if ev.get("event") == "engine_user_message" and ev.get("id")
    ]


def _place_tasks(
    tasks: list[Delegation],
    blocks: list[dict[str, Any]],
    trace_dir: Path,
) -> list[dict[str, Any]]:
    """Where each task starts in the conversation.

    Exact when the task's traced ``engine_user_message`` id names a block;
    otherwise the next unclaimed block after the previous task (approximate),
    or no block at all (unplaced).
    """
    index_of = {
        str(b.get("user_message_id") or ""): i
        for i, b in enumerate(blocks)
        if b.get("user_message_id")
    }
    claimed: set[int] = set()
    exact: dict[str, int] = {}
    for task in tasks:
        for umid in _traced_user_message_ids(trace_dir, task.delegation_id):
            index = index_of.get(umid)
            if index is not None and index not in claimed:
                exact[task.delegation_id] = index
                claimed.add(index)
                break
    out: list[dict[str, Any]] = []
    cursor = -1
    for task in tasks:
        placement: Placement
        if task.delegation_id in exact:
            block_index: int | None = exact[task.delegation_id]
            placement = "exact"
            cursor = block_index
        else:
            block_index = next(
                (i for i in range(cursor + 1, len(blocks)) if i not in claimed), None
            )
            if block_index is None:
                placement = "unplaced"
            else:
                placement = "approximate"
                claimed.add(block_index)
                cursor = block_index
        out.append(
            {
                "delegation_id": task.delegation_id,
                "title": _title(task.task),
                "status": task.status,
                "branch": task.branch,
                "block_index": block_index,
                "placement": placement,
            }
        )
    return out


def render_conversation(
    records: Iterable[Delegation],
    session_id: str,
    conversation_id: str,
    *,
    trace_dir: Path,
    journal_path: Path | None = None,
) -> dict[str, Any] | None:
    """One conversation, or None when it is not one of this session's.

    The membership check is the security boundary: the route never renders
    an arbitrary engine session, only one a delegation of this session ran in.
    """
    tasks = sorted(
        (r for r in _members(records, session_id) if r.engine_session_id == conversation_id),
        key=lambda r: r.created_at,
    )
    if not tasks:
        return None
    harness = harness_of(conversation_id)
    blocks: list[dict[str, Any]] = []
    if harness == "engine":
        from sweave.web.transcript_view import render_transcript_blocks

        events: list[dict[str, Any]] = []
        for task in tasks:
            try:
                from sweave.web.detail_view import _read_trace_events

                events.extend(_read_trace_events(trace_dir, task.delegation_id))
            except Exception:  # noqa: BLE001
                continue
        try:
            blocks = (
                render_transcript_blocks(conversation_id, events, journal_path=journal_path)
                or []
            )
        except Exception:  # noqa: BLE001 - the view never raises on the journal
            blocks = []
    return {
        "conversation_id": conversation_id,
        "agent": tasks[-1].agent,
        "harness": harness,
        "transcript_available": harness == "engine" and bool(blocks),
        "blocks": blocks,
        "tasks": _place_tasks(tasks, blocks, trace_dir),
    }
