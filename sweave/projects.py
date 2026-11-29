from __future__ import annotations

import json
import threading
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from sweave.runtime.locking import (
    atomic_write_json_sync,
    atomic_write_text_sync,
)
from sweave.timestamps import parse_stamp, stamp

#: Session storage schema v2 (lazy-load split): ``{id}.json`` carries the
#: session meta (everything EXCEPT messages); bodies live in
#: ``{id}.messages.jsonl`` (one ``Message.to_dict()`` per line) and fault
#: in on ``get_session``. v1 files (embedded ``"messages"`` array)
#: migrate once on load.
#: v3 (session handoff v1): adds ``handoff_of`` / ``handoff_policy``;
#: additive, v2 files load with both None.
#: v4 (session tree): adds ``handoff_detached_at``; additive, v3 files load
#: with None.
#: v5 (spend limits): adds ``spend_meter_visible`` / ``run_limit_armed`` /
#: ``run_limit_override_usd``; additive, v4 files load with the defaults.
SESSION_SCHEMA_VERSION = 5
SESSION_MODE_ORCHESTRATE = "orchestrate"
SESSION_MODE_DIRECT = "direct"
SESSION_MODES = (SESSION_MODE_ORCHESTRATE, SESSION_MODE_DIRECT)

#: Suffix for the per-session message log beside ``{id}.json``.
MESSAGES_SUFFIX = ".messages.jsonl"

#: Cap for faulted-in transcripts. Only opened sessions occupy the
#: cache (boot faults nothing), so this bounds a long-running server,
#: not the working set. Eviction drops idle bodies only; a holder of
#: an evicted object must re-``get_session`` (the ChatLoop's
#: per-session lock serialises turns, so live turns never race it).
BODY_CACHE_CAP = 50


class SessionRevisionConflict(ValueError):
    def __init__(self, expected: int, actual: int) -> None:
        super().__init__(
            f"Session revision conflict: expected {expected}, current {actual}"
        )
        self.expected = expected
        self.actual = actual


@dataclass
class SessionOperation:
    operation_id: str
    revision: int
    kind: str
    duplicate: bool
    status: str
    result_id: str | None = None
    result: dict[str, Any] | None = None
    error: str | None = None


@dataclass
class Message:
    """A single message in a session conversation."""
    id: str
    role: str  # "user", "assistant", "system", "tool"
    content: str
    timestamp: datetime = field(default_factory=datetime.now)
    agent: str | None = None  # Which agent produced this (for assistant messages)
    tool_name: str | None = None
    tool_args: dict | None = None
    tool_result: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "role": self.role,
            "content": self.content,
            "timestamp": stamp(self.timestamp),
            "agent": self.agent,
            "tool_name": self.tool_name,
            "tool_args": self.tool_args,
            "tool_result": self.tool_result,
            "metadata": self.metadata,
        }

    @classmethod
    def from_dict(cls, data: dict) -> Message:
        return cls(
            id=data["id"],
            role=data["role"],
            content=data["content"],
            timestamp=parse_stamp(data["timestamp"]),
            agent=data.get("agent"),
            tool_name=data.get("tool_name"),
            tool_args=data.get("tool_args"),
            tool_result=data.get("tool_result"),
            metadata=data.get("metadata", {}),
        )


@dataclass
class ChildSession:
    """A specialist agent session spawned from a parent session.

    The ``delegation_id`` field (M1.1) is the M1.prep-era link to the
    runtime :class:`~sweave.runtime.delegation_store.Delegation` record.
    The Children tab in the UI v1 render path reads this field to
    jump from a child entry to the corresponding delegation's full
    trace / manifest. Bridge writes happen in
    :meth:`sweave.runtime.job_runner.JobRunner._run` — a new child
    entry is added to the parent session the moment a delegation is
    submitted. Pre-M1.1 child entries have ``delegation_id=None`` and
    the UI falls back to the v1 fields.

    R4 removes the bridge entirely when the Children tab reads
    delegations directly.
    """
    id: str
    parent_session_id: str
    agent_name: str
    task: str
    worktree_path: Path | None = None
    status: str = "running"  # "running", "completed", "failed"
    created_at: datetime = field(default_factory=datetime.now)
    completed_at: datetime | None = None
    output: str = ""
    error: str | None = None
    # M1.1: link to the runtime Delegation record (None for pre-M1.1
    # children; the UI v1 render path treats None as "legacy entry").
    delegation_id: str | None = None

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "parent_session_id": self.parent_session_id,
            "agent_name": self.agent_name,
            "task": self.task,
            "worktree_path": str(self.worktree_path) if self.worktree_path else None,
            "status": self.status,
            "created_at": stamp(self.created_at),
            "completed_at": stamp(self.completed_at) if self.completed_at else None,
            "output": self.output,
            "error": self.error,
            "delegation_id": self.delegation_id,
        }

    @classmethod
    def from_dict(cls, data: dict) -> ChildSession:
        return cls(
            id=data["id"],
            parent_session_id=data["parent_session_id"],
            agent_name=data["agent_name"],
            task=data["task"],
            worktree_path=Path(data["worktree_path"]) if data.get("worktree_path") else None,
            status=data.get("status", "running"),
            created_at=parse_stamp(data["created_at"]),
            completed_at=parse_stamp(data["completed_at"]) if data.get("completed_at") else None,
            output=data.get("output", ""),
            error=data.get("error"),
            # M1.1: optional on read; legacy JSON files predate the field.
            delegation_id=data.get("delegation_id"),
        )


@dataclass
class Session:
    """An orchestrated conversation within a project.

    A session can spawn child sessions (specialist agent runs).
    Each session has its own message history and context.
    """
    id: str
    project_name: str
    name: str
    created_at: datetime = field(default_factory=datetime.now)
    updated_at: datetime = field(default_factory=datetime.now)

    # Session state
    status: str = "active"  # "active", "paused", "completed"
    current_agent: str | None = None
    mode: str = SESSION_MODE_ORCHESTRATE
    direct_worktree_path: str | None = None
    direct_branch: str | None = None
    context: dict[str, Any] = field(default_factory=dict)

    # Session handoff v1: ``handoff_of`` is the handoff delegation id
    # that created this session and ``handoff_origin`` the session that
    # handed off (both None = not a handoff target; both written once by
    # HandoffService); ``handoff_policy`` is the per-session override of
    # auto/confirm/disabled (None = fall through to project/global config).
    handoff_of: str | None = None
    handoff_origin: str | None = None
    # Session tree: when the user detached this session from its origin.
    # Written once by HandoffService.detach; readers treat the link as absent.
    handoff_detached_at: datetime | None = None
    handoff_policy: str | None = None

    # Spend limits (session v5): show/hide the meter chip, arm/disarm the
    # per-run limit (None = armed iff config ``spend.per_run.limit_usd``
    # is set) and the per-session amount override. The global limit has
    # no per-session field by design (user ruling 2026-11-29).
    spend_meter_visible: bool = True
    run_limit_armed: bool | None = None
    run_limit_override_usd: float | None = None

    # Messages and children
    messages: list[Message] = field(default_factory=list)
    children: list[ChildSession] = field(default_factory=list)

    # Memory - scoped to session
    memory_bank: str = ""

    # M1.7 step 1: per-Session orchestrator binding.
    # Lazy-load split: schema v2 marks the meta/jsonl shape. Legacy
    # session files (no schema_version, embedded "messages") load as
    # v1 and migrate once on load (bodies split out, meta rewritten).
    schema_version: int = SESSION_SCHEMA_VERSION
    # The orchestrator's durable opencode session id (M1.7 step 1;
    # replaces the per-Project Specialist.session_id binding that
    # M1.3 used). One orchestrator conversation per (project, session)
    # -- three Sweave sessions get three independent orchestrator
    # contexts.
    orchestrator_session_id: str | None = None
    # SPECIALIST engine session ids, keyed by specialist name. Same
    # owner, same unit, same reason as ``orchestrator_session_id``:
    # a conversation belongs to the chat Session that dispatched it,
    # never to the Specialist CONFIG record (whose ``scope`` answers
    # "which config wins", not "whose transcript is this"). Incident
    # 2026-09-27: the ``scope="global"`` ``software-engineer`` record
    # carried a session id minted in the Sweave project, so a
    # delegation in project TP resumed a 1040-message transcript of
    # this repo AND its 2026-09-14 charter ("isolated git worktree:
    # C:\\Users\\user\\sweave"). Two failure shapes fell out of the
    # old home, both wrong: a persisted record = ONE conversation
    # reused across every project forever; a seed view = a brand new
    # conversation per delegation (no memory at all). This map is the
    # unit the design actually wants -- per (session, specialist).
    # Additive meta field, no schema bump: pre-existing session files
    # load as {} and simply mint on first dispatch.
    specialist_sessions: dict[str, str] = field(default_factory=dict)
    # M1.7 step 4: the multi-source "what's new" delta. The runtime
    # uses these to compute the per-turn "what's new" section of the
    # composed prompt: memory entries with ts > last_memory_recall_ts,
    # plus git diff since last_git_snapshot. Set on first recall /
    # first snapshot; updated on each subsequent turn. None means
    # "no prior turn" (the runtime initialises last_memory_recall_ts
    # to "now" on the first turn of a new session -- the user
    # doesn't want a flood of historical entries as their first view).
    last_memory_recall_ts: datetime | None = None
    last_git_snapshot: str | None = None
    # Lazy-load split: mirrors the jsonl line count so list paths
    # never fault bodies. Synced on load/append/rewrite; when bodies
    # are resident, len(messages) is truth and the manager heals drift.
    message_count: int = 0
    revision: int = 0
    operation_receipts: dict[str, dict[str, Any]] = field(default_factory=dict)
    undo_state: dict[str, Any] | None = None
    # The resolved envelope of the most recent turn (plan §2/§7: the
    # CURRENT envelope is authoritative, old context stays history).
    # Additive meta field, no schema bump: legacy files load with None
    # and the UI reads it as "no turn has run under this shape yet".
    last_turn_envelope: dict[str, Any] | None = None

    def __post_init__(self):
        if not self.memory_bank:
            self.memory_bank = f"session-{self.id}"

    def add_message(self, role: str, content: str, **kwargs) -> Message:
        msg = Message(
            id=str(uuid.uuid4())[:8],
            role=role,
            content=content,
            **kwargs,
        )
        self.messages.append(msg)
        self.updated_at = datetime.now()
        return msg

    def add_child(self, agent_name: str, task: str, worktree_path: Path | None = None) -> ChildSession:
        child = ChildSession(
            id=str(uuid.uuid4())[:8],
            parent_session_id=self.id,
            agent_name=agent_name,
            task=task,
            worktree_path=worktree_path,
        )
        self.children.append(child)
        self.updated_at = datetime.now()
        return child

    def to_dict(
        self, include_messages: bool = True, *, include_hidden: bool = False
    ) -> dict:
        if include_messages:
            messages = [
                m.to_dict()
                for m in self.messages
                if include_hidden or not m.metadata.get("undo_hidden")
            ]
            count = len(self.messages)
        else:
            messages = None
            count = self.message_count
        return {
            "id": self.id,
            "project_name": self.project_name,
            "name": self.name,
            "created_at": stamp(self.created_at),
            "updated_at": stamp(self.updated_at),
            "status": self.status,
            "current_agent": self.current_agent,
            "mode": self.mode,
            "direct_worktree_path": self.direct_worktree_path,
            "direct_branch": self.direct_branch,
            "handoff_of": self.handoff_of,
            "handoff_origin": self.handoff_origin,
            "handoff_detached_at": (
                stamp(self.handoff_detached_at) if self.handoff_detached_at else None
            ),
            "handoff_policy": self.handoff_policy,
            "spend_meter_visible": self.spend_meter_visible,
            "run_limit_armed": self.run_limit_armed,
            "run_limit_override_usd": self.run_limit_override_usd,
            "context": self.context,
            **({"messages": messages} if messages is not None else {}),
            "children": [c.to_dict() for c in self.children],
            "memory_bank": self.memory_bank,
            "schema_version": self.schema_version,
            "message_count": count,
            "revision": self.revision,
            "undo_state": self.undo_state,
            "last_turn_envelope": self.last_turn_envelope,
            "orchestrator_session_id": self.orchestrator_session_id,
            "specialist_sessions": dict(self.specialist_sessions),
            "last_memory_recall_ts": (
                stamp(self.last_memory_recall_ts)
                if self.last_memory_recall_ts is not None
                else None
            ),
            "last_git_snapshot": self.last_git_snapshot,
        }

    def meta_dict(self) -> dict:
        """Meta-only shape: what ``{id}.json`` stores (no bodies)."""
        data = self.to_dict(include_messages=False)
        data["operation_receipts"] = self.operation_receipts
        return data

    @classmethod
    def from_dict(cls, data: dict) -> Session:
        # M1.7: legacy session files (pre-M1.7) lack schema_version /
        # orchestrator_session_id / last_memory_recall_ts /
        # last_git_snapshot; the dataclass defaults apply.
        # Lazy-load split: v1 files carry an embedded "messages"
        # array (migrated on load, never written); v2 files omit it
        # and carry message_count instead.
        last_recall_raw = data.get("last_memory_recall_ts")
        last_recall = (
            parse_stamp(last_recall_raw)
            if isinstance(last_recall_raw, str)
            else last_recall_raw
        )
        mode = data.get("mode", SESSION_MODE_ORCHESTRATE)
        if mode not in SESSION_MODES:
            mode = SESSION_MODE_ORCHESTRATE
        embedded = data.get("messages") or []
        session = cls(
            id=data["id"],
            project_name=data["project_name"],
            name=data["name"],
            created_at=parse_stamp(data["created_at"]),
            updated_at=parse_stamp(data["updated_at"]),
            status=data.get("status", "active"),
            current_agent=data.get("current_agent"),
            mode=mode,
            direct_worktree_path=data.get("direct_worktree_path"),
            direct_branch=data.get("direct_branch"),
            handoff_of=data.get("handoff_of"),
            handoff_origin=data.get("handoff_origin"),
            handoff_detached_at=(
                parse_stamp(data["handoff_detached_at"])
                if isinstance(data.get("handoff_detached_at"), str)
                else None
            ),
            handoff_policy=data.get("handoff_policy"),
            spend_meter_visible=bool(data.get("spend_meter_visible", True)),
            run_limit_armed=data.get("run_limit_armed"),
            run_limit_override_usd=data.get("run_limit_override_usd"),
            context=data.get("context", {}),
            memory_bank=data.get("memory_bank", ""),
            schema_version=data.get("schema_version", 1),
            message_count=data.get("message_count", len(embedded)),
            revision=int(data.get("revision", 0)),
            operation_receipts=dict(data.get("operation_receipts", {})),
            undo_state=data.get("undo_state"),
            last_turn_envelope=data.get("last_turn_envelope"),
            orchestrator_session_id=data.get("orchestrator_session_id"),
            specialist_sessions=dict(data.get("specialist_sessions") or {}),
            last_memory_recall_ts=last_recall,
            last_git_snapshot=data.get("last_git_snapshot"),
        )
        session.messages = [Message.from_dict(m) for m in embedded]
        session.children = [ChildSession.from_dict(c) for c in data.get("children", [])]
        return session


def _migrate_default_harness(value: object) -> str:
    """Normalise the display-only project harness label.

    Missing or legacy ``"opencode"`` values become ``"sweave-engine"``
    (the post-step-4 default); any other stored value passes through
    untouched. Safe: nothing reads this field for selection.
    """
    if not value or value == "opencode":
        return "sweave-engine"
    return str(value)


@dataclass
class Project:
    """A project = a folder on disk with its own config, memory, and worktrees."""
    name: str
    path: Path
    description: str = ""
    created_at: datetime = field(default_factory=datetime.now)
    updated_at: datetime = field(default_factory=datetime.now)

    # Project-specific settings
    # Display-only project fallback label (2026-09-14: NOTHING reads
    # this for selection — per-specialist harness wins, then the
    # operator config default. Default + legacy-"opencode" migrate to
    # sweave-engine so the Settings row stops contradicting reality).
    default_harness: str = "sweave-engine"
    memory_bank: str = ""  # Auto-set to "project-{name}" if empty

    # Model overrides for this project
    model_overrides: dict[str, str] = field(default_factory=dict)

    # Routing rules specific to this project
    routing_rules: list[dict[str, str]] = field(default_factory=list)

    # Project-scoped agents (in addition to global)
    agents: list[dict[str, Any]] = field(default_factory=list)

    # M1.9 step 2: per-project worktree base path. Overrides the
    # global ``config.git.worktree_base`` for this project. ``None``
    # means "use the global default" -- the legacy behaviour. The
    # scratch-project convention: the dev repo is never its own
    # live-gate target; a scratch project always sets
    # ``worktree_base`` to a temp dir.
    worktree_base: str | None = None

    # M1.12: user-declared permission roots (ruling 2026-09-10:
    # human-declared only -- specialists never nominate). Outside-cwd
    # paths under these roots resolve to "allow" in the rendered
    # opencode permission block (in addition to the built-in roots:
    # cwd subfolders, the project's worktrees, and ~/.sweave). Paths
    # NOT under any root (and not the cwd) ask the human via the
    # M1.12 blocking-question flow, never a silent allow.
    permission_roots: list[str] = field(default_factory=list)

    def __post_init__(self):
        if not self.memory_bank:
            self.memory_bank = f"project-{self.name}"

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "path": str(self.path),
            "description": self.description,
            "created_at": stamp(self.created_at),
            "updated_at": stamp(self.updated_at),
            "default_harness": self.default_harness,
            "memory_bank": self.memory_bank,
            "model_overrides": self.model_overrides,
            "routing_rules": self.routing_rules,
            "agents": self.agents,
            "worktree_base": self.worktree_base,
            "permission_roots": self.permission_roots,
        }

    @classmethod
    def from_dict(cls, data: dict) -> Project:
        project = cls(
            name=data["name"],
            path=Path(data["path"]),
            description=data.get("description", ""),
            created_at=parse_stamp(data["created_at"]),
            updated_at=parse_stamp(data["updated_at"]),
            default_harness=_migrate_default_harness(data.get("default_harness")),
            memory_bank=data.get("memory_bank", ""),
            model_overrides=data.get("model_overrides", {}),
            routing_rules=data.get("routing_rules", []),
            agents=data.get("agents", []),
            # M1.9 step 2: legacy project files (pre-M1.9) have no
            # ``worktree_base`` field -- the global default wins.
            worktree_base=data.get("worktree_base"),
            # M1.12: legacy project files (pre-M1.12) have no
            # ``permission_roots`` -- the empty list is the legacy
            # behaviour (default roots only).
            permission_roots=list(data.get("permission_roots", [])),
        )
        return project


class ProjectManager:
    """Manages projects and sessions."""

    def __init__(self, base_path: Path = None):
        self.base_path = base_path or Path.home() / ".sweave"
        self.base_path.mkdir(parents=True, exist_ok=True)

        self.projects_dir = self.base_path / "projects"
        self.projects_dir.mkdir(parents=True, exist_ok=True)

        self.global_config_path = self.base_path / "config.json"
        self._projects: dict[str, Project] = {}
        self._sessions: dict[str, Session] = {}
        # Body cache: session ids whose transcripts are resident.
        # _sessions ALWAYS holds the meta shells; .messages is
        # populated only for ids in _bodies (LRU, BODY_CACHE_CAP).
        self._bodies: OrderedDict[str, None] = OrderedDict()
        self._active_project: str | None = None
        self._active_session: str | None = None
        # Per-project write locks. Created lazily. threading.Lock (not asyncio)
        # because ProjectManager is currently sync; the lock is the cheapest
        # thing that serialises concurrent JSON writes for the same project.
        # M1.6 (delegation/deferral async paths) may introduce a parallel
        # asyncio.Lock set on the AppState.
        self._project_locks: dict[str, threading.Lock] = {}
        self._project_locks_meta = threading.Lock()

    def load(self):
        """Load projects and session METAS from disk (lazy-load split).

        Boot faults zero message bytes: only ``{id}.json`` metas are
        parsed. Transcripts fault in per session on ``get_session``.
        v1 session files (embedded ``"messages"``) migrate once here:
        bodies split to ``{id}.messages.jsonl``, meta rewritten
        without them. Skips stray ``*.tmp`` files; malformed JSON is
        logged and skipped so one bad file does not poison the load.
        """
        # Fresh-boot semantics: drop any resident transcripts (a
        # re-load must re-fault from disk, never serve stale lists).
        self._bodies.clear()
        # Load global config
        if self.global_config_path.exists():
            try:
                # UTF-8: writes go through atomic_write_json_sync
                # (utf-8); the read side must match or any non-ASCII
                # content (e.g. an emoji in a chat message) breaks
                # the load on locale-default (cp1252) systems.
                with open(self.global_config_path, encoding="utf-8") as f:
                    global_config = json.load(f)
                self._active_project = global_config.get("active_project")
                self._active_session = global_config.get("active_session")
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                # Corrupt global config shouldn't kill the server; the
                # active-project pointers will be None and the user can
                # re-set them via /api/projects/{name}/active.
                self._active_project = None
                self._active_session = None

        # Load projects
        for project_dir in self.projects_dir.iterdir():
            if not project_dir.is_dir():
                continue
            config_file = project_dir / "project.json"
            if not config_file.exists():
                continue
            try:
                with open(config_file, encoding="utf-8") as f:
                    data = json.load(f)
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                continue
            try:
                project = Project.from_dict(data)
            except (KeyError, ValueError):
                continue
            self._projects[project.name] = project

            # Load session metas for this project (no bodies)
            sessions_dir = project_dir / "sessions"
            if not sessions_dir.exists():
                continue
            for session_file in sessions_dir.glob("*.json"):
                # Skip tmp files left by an interrupted atomic_write_json.
                if session_file.name.endswith(".tmp"):
                    continue
                try:
                    with open(session_file, encoding="utf-8") as f:
                        meta = json.load(f)
                except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                    continue
                try:
                    session = self._load_shell(sessions_dir, session_file, meta)
                except (KeyError, ValueError):
                    continue
                self._sessions[session.id] = session

    @staticmethod
    def _messages_path(session_file: Path) -> Path:
        """The ``{id}.messages.jsonl`` beside a ``{id}.json`` meta."""
        return session_file.with_name(session_file.stem + MESSAGES_SUFFIX)

    def _load_shell(
        self, sessions_dir: Path, session_file: Path, meta: dict
    ) -> Session:
        """Build a meta shell from a parsed ``{id}.json`` (no bodies).

        v1 files (embedded ``"messages"`` array) migrate once: bodies
        move to the jsonl, the meta is rewritten without them (atomic).
        """
        embedded = meta.get("messages")
        if embedded:
            data = dict(meta)
            data.pop("messages", None)
            lines = [json.dumps(m, ensure_ascii=False) for m in embedded]
            atomic_write_text_sync(
                self._messages_path(session_file),
                "".join(line + "\n" for line in lines),
            )
            data["message_count"] = len(embedded)
            data["schema_version"] = SESSION_SCHEMA_VERSION
            atomic_write_json_sync(session_file, data)
            meta = data
        else:
            if meta.get("message_count") is None:
                # v2 file written before the count existed (or a
                # hand-made meta): backfill from the jsonl line count.
                messages_path = self._messages_path(session_file)
                count = 0
                try:
                    with open(messages_path, encoding="utf-8") as f:
                        for line in f:
                            if line.strip():
                                count += 1
                except OSError:
                    count = 0
                meta = dict(meta)
                meta["message_count"] = count
                meta["schema_version"] = SESSION_SCHEMA_VERSION
        session = Session.from_dict(meta)
        session.messages = []
        return session

    def save_global(self):
        """Save global config (atomic)."""
        config = {
            "active_project": self._active_project,
            "active_session": self._active_session,
        }
        atomic_write_json_sync(self.global_config_path, config)

    def _lock_for(self, project_name: str) -> threading.Lock:
        """Return the per-project write lock, creating it lazily.

        The first call for *project_name* creates a fresh ``threading.Lock``;
        subsequent calls return the same lock. A meta-lock serialises the
        ``_project_locks`` dict itself so two concurrent first-callers can't
        race to insert.
        """
        existing = self._project_locks.get(project_name)
        if existing is not None:
            return existing
        with self._project_locks_meta:
            existing = self._project_locks.get(project_name)
            if existing is None:
                existing = threading.Lock()
                self._project_locks[project_name] = existing
            return existing

    def save_project(self, project: Project):
        """Save project config (atomic, per-project lock).

        The name is identifier-validated (2026-10-02 security pass)
        before it becomes a directory: a name like ``..`` used to
        register + ``mkdir`` happily, arming ``delete_project`` to
        ``rmtree`` outside ``~/.sweave/projects``.
        """
        from sweave.security import require_safe_identifier

        require_safe_identifier(project.name, field="project name")
        project.updated_at = datetime.now()
        project_dir = self.projects_dir / project.name
        project_dir.mkdir(parents=True, exist_ok=True)
        config_file = project_dir / "project.json"
        with self._lock_for(project.name):
            atomic_write_json_sync(config_file, project.to_dict())

    def change_log_dir(self, project_name: str) -> Path:
        """Where a project's change log lives (one owner for the path).

        Chat turns and child delegations both write it; a second spelling of
        this path would split one session's rows across two logs.
        """
        return self.projects_dir / project_name / "changes"

    def _session_paths(self, session: Session) -> tuple[Path, Path]:
        """Meta + messages paths for a session (dirs created)."""
        project_dir = self.projects_dir / session.project_name
        sessions_dir = project_dir / "sessions"
        sessions_dir.mkdir(parents=True, exist_ok=True)
        session_file = sessions_dir / f"{session.id}.json"
        return session_file, self._messages_path(session_file)

    def _save_session_meta_locked(self, session: Session) -> None:
        if session.id in self._bodies:
            session.message_count = len(session.messages)
        session.updated_at = datetime.now()
        session_file, _ = self._session_paths(session)
        atomic_write_json_sync(session_file, session.meta_dict())

    def save_session(self, session: Session):
        """Save session META only (atomic, per-project lock).

        Bodies are never rewritten here: new rows go through
        :meth:`append_message` (one appended line), edits to history
        through :meth:`save_messages` (explicit rewrite). If bodies
        are resident the count is healed from the list first, so the
        meta never drifts from a mutated in-memory transcript.
        """
        with self._lock_for(session.project_name):
            self._save_session_meta_locked(session)

    def begin_session_operation(
        self,
        session_id: str,
        operation_id: str,
        expected_revision: int | None = None,
        kind: str = "chat",
    ) -> SessionOperation:
        session = self._sessions.get(session_id)
        if session is None:
            raise ValueError(f"Session '{session_id}' not found")
        with self._lock_for(session.project_name):
            existing = session.operation_receipts.get(operation_id)
            if existing is not None:
                return SessionOperation(
                    operation_id=operation_id,
                    revision=int(existing.get("revision", session.revision)),
                    kind=str(existing.get("kind", kind)),
                    duplicate=True,
                    status=str(existing.get("status", "accepted")),
                    result_id=existing.get("result_id"),
                    result=existing.get("result"),
                    error=existing.get("error"),
                )
            actual = int(session.revision)
            if expected_revision is not None and int(expected_revision) != actual:
                raise SessionRevisionConflict(int(expected_revision), actual)
            session.revision = actual + 1
            session.operation_receipts[operation_id] = {
                "kind": kind,
                "revision": session.revision,
                "status": "accepted",
            }
            if len(session.operation_receipts) > 128:
                for old_id in list(session.operation_receipts)[:-128]:
                    session.operation_receipts.pop(old_id, None)
            self._save_session_meta_locked(session)
            return SessionOperation(
                operation_id=operation_id,
                revision=session.revision,
                kind=kind,
                duplicate=False,
                status="accepted",
            )

    def complete_session_operation(
        self,
        session_id: str,
        operation_id: str,
        *,
        result_id: str | None = None,
        result: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> None:
        session = self._sessions.get(session_id)
        if session is None:
            return
        with self._lock_for(session.project_name):
            receipt = session.operation_receipts.get(operation_id)
            if receipt is None:
                return
            receipt["status"] = "failed" if error else "completed"
            if result_id is not None:
                receipt["result_id"] = result_id
            if result is not None:
                receipt["result"] = result
            if error is not None:
                receipt["error"] = error
            self._save_session_meta_locked(session)

    def save_messages(self, session: Session):
        """Rewrite the message log from the resident transcript.

        For history edits (rerun supersede flags, etc.) — the rare
        path. The hot append path is :meth:`append_message`.
        """
        session_file, messages_path = self._session_paths(session)
        with self._lock_for(session.project_name):
            atomic_write_text_sync(
                messages_path,
                "".join(
                    json.dumps(m.to_dict(), ensure_ascii=False) + "\n"
                    for m in session.messages
                ),
            )
            session.message_count = len(session.messages)
            session.updated_at = datetime.now()
            atomic_write_json_sync(session_file, session.meta_dict())
        self._touch_body(session.id)

    def append_message(self, session_id: str, role: str, content: str, **kwargs) -> Message:
        """Append one message: fault bodies, add the row, append one
        jsonl line, bump the meta count. O(1) in the transcript
        length — this is the hot path (every send/receive)."""
        session = self._sessions.get(session_id)
        if session is None:
            raise ValueError(f"Session '{session_id}' not found")
        self._ensure_bodies(session)
        msg = session.add_message(role=role, content=content, **kwargs)
        session_file, messages_path = self._session_paths(session)
        with self._lock_for(session.project_name):
            with open(messages_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(msg.to_dict(), ensure_ascii=False) + "\n")
            session.message_count = len(session.messages)
            session.updated_at = datetime.now()
            atomic_write_json_sync(session_file, session.meta_dict())
        self._touch_body(session.id)
        return msg

    def _touch_body(self, session_id: str) -> None:
        """Mark a transcript recently used, evicting idle bodies past
        the cap. Eviction clears the list on the shell object; holders
        of an evicted object must re-``get_session``."""
        self._bodies[session_id] = None
        self._bodies.move_to_end(session_id)
        while len(self._bodies) > BODY_CACHE_CAP:
            old_id, _ = self._bodies.popitem(last=False)
            if old_id == session_id:
                self._bodies[old_id] = None
                break
            old = self._sessions.get(old_id)
            if old is not None:
                old.messages = []

    def _ensure_bodies(self, session: Session) -> Session:
        """Fault a shell's transcript in from its jsonl (LRU-cached)."""
        if session.id in self._bodies:
            self._bodies.move_to_end(session.id)
            return session
        _, messages_path = self._session_paths(session)
        rows: list[Message] = []
        try:
            with self._lock_for(session.project_name):
                with open(messages_path, encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if line:
                            rows.append(Message.from_dict(json.loads(line)))
        except FileNotFoundError:
            # No log yet (meta-only session) = empty transcript.
            rows = []
        session.messages = rows
        if len(rows) != session.message_count:
            # Self-heal: a crash between the jsonl append and the meta
            # write leaves the count behind; the log is truth.
            session.message_count = len(rows)
            self.save_session(session)
        self._touch_body(session.id)
        return session

    # Project operations
    def create_project(self, name: str, path: Path, description: str = "") -> Project:
        """Create a new project from a folder path."""
        if name in self._projects:
            raise ValueError(f"Project '{name}' already exists")

        path = Path(path).resolve()
        if not path.exists():
            raise ValueError(f"Path '{path}' does not exist")
        if not path.is_dir():
            raise ValueError(f"Path '{path}' is not a directory")

        project = Project(
            name=name,
            path=path,
            description=description or f"Project at {path}",
        )
        self._projects[name] = project
        self.save_project(project)

        # Set as active if first project
        if self._active_project is None:
            self.set_active_project(name)

        return project

    def get_project(self, name: str) -> Project | None:
        return self._projects.get(name)

    def list_projects(self) -> list[Project]:
        return list(self._projects.values())

    def set_active_project(self, name: str):
        if name not in self._projects:
            raise ValueError(f"Project '{name}' not found")
        self._active_project = name
        self._active_session = None  # Reset session when switching project
        self.save_global()

    def get_active_project(self) -> Project | None:
        if self._active_project:
            return self._projects.get(self._active_project)
        return None

    def delete_project(self, name: str):
        # 2026-10-02 security pass: validate BEFORE anything touches
        # the filesystem — a traversal-shaped name must never reach
        # the rmtree below (``~/.sweave/projects / ".."`` is the whole
        # home dir).
        from sweave.security import require_safe_identifier

        require_safe_identifier(name, field="project name")
        if name not in self._projects:
            raise ValueError(f"Project '{name}' not found")

        # Delete project directory
        import shutil
        project_dir = self.projects_dir / name
        if project_dir.exists():
            shutil.rmtree(project_dir)

        # Also delete sessions from memory
        doomed = {
            sid for sid, s in self._sessions.items() if s.project_name == name
        }
        self._sessions = {
            sid: s for sid, s in self._sessions.items() if s.project_name != name
        }
        for sid in doomed:
            self._bodies.pop(sid, None)

        del self._projects[name]

        if self._active_project == name:
            self._active_project = None
            self.save_global()

    # Session operations
    def create_session(self, project_name: str, session_name: str = None) -> Session:
        project = self.get_project(project_name)
        if not project:
            raise ValueError(f"Project '{project_name}' not found")

        if not session_name:
            session_name = f"Session {datetime.now().strftime('%Y-%m-%d %H:%M')}"

        session = Session(
            id=f"{project_name}-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}",
            project_name=project_name,
            name=session_name,
        )
        self._sessions[session.id] = session
        self.save_session(session)

        # Auto-set as active if first session
        if self._active_session is None or self.get_active_session() is None:
            self.set_active_session(session.id)

        return session

    def get_session(self, session_id: str) -> Session | None:
        """Return a session with its transcript faulted in."""
        session = self._sessions.get(session_id)
        if session is None:
            return None
        return self._ensure_bodies(session)

    def get_session_meta(self, session_id: str) -> Session | None:
        """Return the meta shell WITHOUT faulting bodies.

        For callers that only need name/status/children/context
        (bridges, titling pre-checks, counts) — never pulls the
        transcript off disk. ``.messages`` is empty unless already
        resident; use :meth:`get_session` for the transcript.
        """
        return self._sessions.get(session_id)

    def rename_session(self, session_id: str, name: str) -> Session:
        """Rename a session (manual rename + auto-titling share it).

        Raises LookupError for unknown ids, ValueError for blank
        names. Names are capped at 120 chars (UI rows).
        """
        session = self._sessions.get(session_id)
        if session is None:
            raise LookupError(f"Session '{session_id}' not found")
        cleaned = (name or "").strip()
        if not cleaned:
            raise ValueError("Session name must be non-empty")
        session.name = cleaned[:120]
        self.save_session(session)
        return session

    def set_session_spend(self, session_id: str, changes: dict) -> Session:
        """Update the per-session spend controls (spend limits Task 2).

        ``changes`` holds any of ``spend_meter_visible`` (bool),
        ``run_limit_armed`` (bool | None), ``run_limit_override_usd``
        (number >= 0 | None). Raises LookupError for unknown ids,
        ValueError for a bad value; nothing is written on error.
        """
        session = self._sessions.get(session_id)
        if session is None:
            raise LookupError(f"Session '{session_id}' not found")
        if "spend_meter_visible" in changes and not isinstance(
            changes["spend_meter_visible"], bool
        ):
            raise ValueError("spend_meter_visible must be true or false")
        armed = changes.get("run_limit_armed")
        if armed is not None and not isinstance(armed, bool):
            raise ValueError("run_limit_armed must be true, false or null")
        override = changes.get("run_limit_override_usd")
        if override is not None and (
            isinstance(override, bool) or not isinstance(override, int | float) or override < 0
        ):
            raise ValueError("run_limit_override_usd must be a number >= 0 or null")
        for key in ("spend_meter_visible", "run_limit_armed", "run_limit_override_usd"):
            if key in changes:
                value = changes[key]
                if key == "run_limit_override_usd" and value is not None:
                    value = float(value)
                setattr(session, key, value)
        self.save_session(session)
        return session

    def set_session_mode(self, session_id: str, mode: str) -> Session:
        session = self._sessions.get(session_id)
        if session is None:
            raise LookupError(f"Session '{session_id}' not found")
        if mode not in SESSION_MODES:
            raise ValueError(f"Unknown session mode: {mode!r}")
        session.mode = mode
        self.save_session(session)
        return session

    def list_sessions(self, project_name: str | None = None) -> list[Session]:
        if project_name:
            return [s for s in self._sessions.values() if s.project_name == project_name]
        return list(self._sessions.values())

    def set_active_session(self, session_id: str):
        if session_id not in self._sessions:
            raise ValueError(f"Session '{session_id}' not found")
        self._active_session = session_id
        self.save_global()

    def get_active_session(self) -> Session | None:
        if self._active_session:
            return self._sessions.get(self._active_session)
        return None

    def delete_session(self, session_id: str):
        if session_id not in self._sessions:
            raise ValueError(f"Session '{session_id}' not found")

        session = self._sessions[session_id]
        project_dir = self.projects_dir / session.project_name
        session_file = project_dir / "sessions" / f"{session_id}.json"
        messages_path = self._messages_path(session_file)
        with self._lock_for(session.project_name):
            if session_file.exists():
                session_file.unlink()
            messages_path.unlink(missing_ok=True)
        self._bodies.pop(session_id, None)

        del self._sessions[session_id]

        if self._active_session == session_id:
            self._active_session = None
            self.save_global()

    # Memory bank resolution - hierarchical
    def get_memory_bank(self, scope: str = "project") -> str:
        """Resolve memory bank based on scope and active project/session.

        Scopes:
          - "global": always returns "global"
          - "project": returns project's bank
          - "session": returns session's bank
        """
        if scope == "global":
            return "global"

        active_session = self.get_active_session()
        if scope == "session" and active_session:
            return active_session.memory_bank

        active_project = self.get_active_project()
        if active_project:
            return active_project.memory_bank

        return "global"

    def get_available_memory_banks(self) -> list[dict]:
        """Get all available memory banks for the current project/session context."""
        banks = [{"id": "global", "scope": "global", "name": "Global"}]

        active_project = self.get_active_project()
        if active_project:
            banks.append({
                "id": active_project.memory_bank,
                "scope": "project",
                "name": f"Project: {active_project.name}",
            })

        active_session = self.get_active_session()
        if active_session:
            banks.append({
                "id": active_session.memory_bank,
                "scope": "session",
                "name": f"Session: {active_session.name}",
            })

        return banks


# Global instance
project_manager = ProjectManager()
