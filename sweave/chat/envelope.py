"""The per-turn execution envelope (SESSION_LIFECYCLE_PLAN §2).

One turn resolves into ONE envelope: mode, effective agent profile,
model, the cwd/worktree it runs in, the base commit it starts from, the
write scope, the permission roots, and the ids/branch/revision that
made it durable. The plan requires the envelope to be *observable* —
built in one place, recorded, and readable — because the server owns
every durable transition while the UI is allowed to render optimistic
copies of it.

What this module deliberately does NOT carry: the engine's per-run
permission map. That map is rebuilt on every ``/run`` by
``sweave/runtime/specialist_runtime.py`` (project roots + the
mode-selected write policy) and is traced there. The envelope records
the *inputs* to that decision -- ``write_policy`` and
``permission_roots`` -- so a reader can tell which policy ran without
this module importing (or drifting from) the runtime's maps.

The system-context epoch (ruling 16) is a FINGERPRINT, not a counter:
a short stable hash of the fields whose change means "the model is now
working under different instructions or in a different place". Two turns
with the same epoch ran under the same effective context; different
epochs mean the context moved. No durable counter, so nothing to drift
across restarts or two clients, and turn order already supplies the
ordering a counter would have given.

    >>> a = build_turn_envelope(mode="direct", cwd="C:/p", write_policy="direct_full")
    >>> b = build_turn_envelope(mode="direct", cwd="C:/p", write_policy="direct_full")
    >>> a["context_epoch"] == b["context_epoch"]
    True
    >>> build_turn_envelope(mode="orchestrate", cwd="C:/p")["context_epoch"] == a["context_epoch"]
    False

Deliberately NOT part of the epoch: the model and the session revision.
A model switch or another turn advancing the revision is a new turn,
not a new system context; including them would make every turn a new
epoch and the fingerprint worthless.
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Any

#: Fields whose change constitutes a new system context, in a fixed
#: order (the hash must be stable across processes and runs).
EPOCH_FIELDS: tuple[str, ...] = (
    "mode",
    "cwd",
    "worktree",
    "write_scope",
    "profile",
    "harness",
)

#: Envelope key order. ``None`` is kept (not dropped) for the optional
#: location values so the shape is stable for readers and diffs.
ENVELOPE_FIELDS: tuple[str, ...] = (
    "turn_id",
    "session_id",
    "mode",
    "profile",
    "harness",
    "model",
    "cwd",
    "worktree",
    "branch",
    "base_commit",
    "write_scope",
    "write_policy",
    "permission_roots",
    "session_revision",
    "engine_session_id",
    "context_epoch",
    "resolved_at",
)


def _epoch_material(envelope: dict[str, Any]) -> str:
    parts: list[str] = []
    for name in EPOCH_FIELDS:
        value = envelope.get(name)
        if name == "profile" and isinstance(value, dict):
            value = value.get("agent")
        parts.append("" if value is None else str(value))
    # Unit separator: no field value can contain it, so no two different
    # envelopes can hash alike by shifting content across fields.
    return "\x1f".join(parts)


def context_epoch(envelope: dict[str, Any]) -> str:
    """Short stable fingerprint of the envelope's system context.

    Stable across processes, restarts and machines for the same
    location/profile/mode, so a trace reader can compare epochs across
    turns and sessions; it is NOT a security or identity hash (no salt,
    no secret) -- it exists to answer "did the effective context move".
    """
    digest = hashlib.sha256(_epoch_material(envelope).encode("utf-8")).hexdigest()
    return f"ep_{digest[:12]}"


def build_turn_envelope(
    *,
    turn_id: str,
    session_id: str,
    mode: str,
    profile: str,
    harness: str | None,
    model: str | None,
    cwd: str,
    worktree: str | None = None,
    branch: str | None = None,
    base_commit: str | None = None,
    write_scope: str | None = None,
    write_policy: str,
    permission_roots: list[str] | None = None,
    session_revision: int = 0,
    engine_session_id: str | None = None,
) -> dict[str, Any]:
    """Resolve one turn's envelope, epoch included.

    ``base_commit``/``branch``/``write_scope`` are Direct-only by
    construction: an Orchestrate turn runs in the main checkout, which
    is deliberately NOT a rollback target (ruling 9), so it records no
    branch pointer and no write scope. ``engine_session_id`` is the
    durable binding as known at RESOLUTION time -- the first turn of a
    session legitimately has none yet; the binding that the run creates
    lands on the delegation record, not retroactively here.
    """
    envelope: dict[str, Any] = {
        "turn_id": turn_id,
        "session_id": session_id,
        "mode": mode,
        "profile": profile,
        "harness": harness,
        "model": model,
        "cwd": cwd,
        "worktree": worktree,
        "branch": branch,
        "base_commit": base_commit,
        "write_scope": write_scope,
        "write_policy": write_policy,
        "permission_roots": list(permission_roots or []),
        "session_revision": int(session_revision),
        "engine_session_id": engine_session_id,
    }
    envelope["context_epoch"] = context_epoch(envelope)
    envelope["resolved_at"] = datetime.now().isoformat()
    return envelope


def envelope_facts(envelope: dict[str, Any] | None) -> dict[str, Any]:
    """The subset worth pinning to the turn's user-message row.

    Message metadata is the per-turn record the UI and the transcript
    read, so it carries the *facts* (not the whole envelope): what the
    turn can be identified by, where it ran, under which write policy,
    and the epoch. The full envelope stays on the trace + session.
    """
    if not envelope:
        return {}
    return {
        "context_epoch": envelope.get("context_epoch"),
        "profile": envelope.get("profile"),
        "harness": envelope.get("harness"),
        "location": envelope.get("cwd"),
        "write_policy": envelope.get("write_policy"),
        "base_commit": envelope.get("base_commit"),
    }
