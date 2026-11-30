"""Sweave-native engine harness adapter (step 1: chat path, no tools).

Speaks the versioned engine protocol (``sweave/engine/protocol.py``)
to the ``sweave-engine/`` sidecar over localhost HTTP/SSE. Mirrors the
: meth:`OpenCodeProcess.send` contract (``message.model`` wins,
optional ``on_chunk`` per token, ``tokens_used`` trace anchor) so the
runtime can drive either harness identically.

Version discipline (wire-drift ruling): the protocol version header
is checked on EVERY turn; a mismatch raises :class:`ProtocolMismatch`
at connect, never fails a turn cryptically.

Sidecar lifecycle: one shared sidecar per process, started lazily
(``node <root>/sweave-engine/src/serve.js --port 0`` with
``SWEAVE_ENGINE_PORT=N`` discovery on stdout). ``SWEAVE_ENGINE_URL``
points at an existing sidecar (tests + operators);
``SWEAVE_ENGINE_BIN`` overrides the serve script path.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from sweave.engine.protocol import (
    ENGINE_HARNESS_NAME,
    PROTOCOL_VERSION,
    PROTOCOL_VERSION_HEADER,
    TOOL_BASELINE,
    ProtocolMismatch,
    check_protocol_version,
    validate_run_request,
)
from sweave.harness.base import (
    AgentProcess,
    AgentResult,
    AgentSpec,
    Harness,
    Message,
    harness_registry,
)
from sweave.platform import creationflags_no_window

logger = logging.getLogger(__name__)

#: What separates the text of two model steps in a turn's recorded output.
STEP_GAP = "\n\n"


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _serve_script() -> Path:
    override = os.environ.get("SWEAVE_ENGINE_BIN")
    if override:
        return Path(override)
    return _repo_root() / "sweave-engine" / "src" / "serve.js"


@dataclass
class _Sidecar:
    base_url: str
    process: asyncio.subprocess.Process | None = None


_sidecar: _Sidecar | None = None
_sidecar_lock = asyncio.Lock()


async def _ensure_sidecar() -> _Sidecar:
    """Return the shared sidecar, starting it on first use."""
    global _sidecar
    existing_url = os.environ.get("SWEAVE_ENGINE_URL")
    if existing_url:
        return _Sidecar(base_url=existing_url.rstrip("/"))
    async with _sidecar_lock:
        if _sidecar is not None:
            return _sidecar
        node = shutil.which("node")
        if node is None:
            raise RuntimeError("sweave-engine: node not found on PATH")
        script = _serve_script()
        if not script.is_file():
            raise RuntimeError(f"sweave-engine: serve script missing: {script}")
        proc = await asyncio.create_subprocess_exec(
            node,
            str(script),
            "--port",
            "0",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env={**os.environ},
            # Windows: a flagless node.exe owns a visible console
            # window (the "CMD opens on every test try" report,
            # 2026-09-14). Every other spawn site already goes
            # through creationflags_no_window (platform.py).
            creationflags=creationflags_no_window(),
        )
        assert proc.stdout is not None
        base_url = None
        try:
            line = await asyncio.wait_for(proc.stdout.readline(), timeout=15.0)
            text = line.decode("utf-8", errors="replace").strip()
            if text.startswith("SWEAVE_ENGINE_PORT="):
                base_url = f"http://127.0.0.1:{text.split('=', 1)[1]}"
        except (TimeoutError, ValueError):
            base_url = None
        if base_url is None:
            try:
                proc.kill()
            except ProcessLookupError:  # noqa: BLE001
                pass
            raise RuntimeError(
                "sweave-engine: sidecar did not report a port within 15s"
            )
        _sidecar = _Sidecar(base_url=base_url, process=proc)
        # Tracking is best-effort and pid-gated: exotic spawn
        # wrappers (and test doubles) without a real pid skip it
        # instead of crashing the spawn (2026-09-15: the hermetic
        # no-window test's pid-less fake died here).
        pid = getattr(proc, "pid", None)
        if isinstance(pid, int):
            _write_sidecar_tracking(pid, base_url)
        return _sidecar


def _check_version(headers: Any) -> None:
    remote = headers.get(PROTOCOL_VERSION_HEADER)
    check_protocol_version(remote)


# ---------------------------------------------------------------------------
# Sidecar lifetime: tracking file + boot sweep + shutdown reap.
#
# The sidecar is one shared node process per server run, spawned lazily
# on the first engine turn. Two leaks stacked node processes in task
# managers (2026-09-14: a pile of "Node.js" entries surviving server
# stops): (1) graceful stops (Ctrl+C lifespan shutdown, which reaps
# opencode serves but never touched the sidecar) and (2) hard kills
# (console close / crash — CREATE_NO_WINDOW children aren't console
# attached, so they outlive the server and every restart spawned a
# fresh one). The tracking file + sweep mirror the opencode
# ``serves.json`` reclaim (same owner_pid + probe guards, same
# never-kill-foreign-process rule).
# ---------------------------------------------------------------------------

#: PID tracking file for the shared sidecars (``~/.sweave/``).
ENGINE_SIDECAR_TRACKING_FILENAME = "engine-sidecar.json"

# One slot per callback URL (2026-11-22). A sidecar's callback URL is fixed
# at spawn -- ``sweave.js`` reads ``SWEAVE_API_URL`` (else SWEAVE_HOST/PORT)
# from the env it inherited -- so a sidecar belongs to the server listening
# there and to no other. The slot key IS that URL; the sweep adopts only
# the slot matching this server's own (live incident: a :8088 server
# adopted the :8100 server's sidecar and every ``defer`` 404'd on 8100).
# A pre-slot flat file reads as one slot with an unknown URL ("").
_TRACKING_VERSION = 2


def _callback_url() -> str:
    """Where a sidecar spawned by this process calls back. Mirrors
    ``sweaveApiBase()`` in ``sweave-engine/src/sweave.js``."""
    explicit = os.environ.get("SWEAVE_API_URL")
    if explicit:
        return explicit.rstrip("/")
    host = os.environ.get("SWEAVE_HOST") or "127.0.0.1"
    port = os.environ.get("SWEAVE_PORT") or "8100"
    return f"http://{host}:{port}"


def _sidecar_tracking_path() -> Path:
    return Path.home() / ".sweave" / ENGINE_SIDECAR_TRACKING_FILENAME


def _read_sidecar_entries(
    tracking_path: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Slots by callback URL; {} when absent/unusable. A legacy flat
    entry is one slot keyed "" (callback unknown)."""
    path = Path(tracking_path) if tracking_path is not None else _sidecar_tracking_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    slots = data.get("sidecars")
    if isinstance(slots, dict):
        return {str(k): v for k, v in slots.items() if isinstance(v, dict)}
    if "pid" in data:
        return {str(data.get("api_url") or ""): data}
    return {}


def _store_sidecar_entries(
    entries: dict[str, dict[str, Any]], tracking_path: Path | None = None
) -> None:
    """Write the slots back; an empty set removes the file."""
    path = Path(tracking_path) if tracking_path is not None else _sidecar_tracking_path()
    if not entries:
        path.unlink(missing_ok=True)
        return
    from sweave.runtime.locking import atomic_write_text_sync

    atomic_write_text_sync(
        path, json.dumps({"version": _TRACKING_VERSION, "sidecars": entries}),
    )


def _write_sidecar_tracking(pid: int, base_url: str) -> None:
    """Record our sidecar in our slot (best-effort; a missing file just
    skips the sweep). Other servers' slots are kept. Two servers spawning
    in the same instant can lose one slot (read-modify-write, no lock):
    the cost is one untracked sidecar, which the stop reaps by handle."""
    try:
        port = int(base_url.rsplit(":", 1)[1].rstrip("/"))
        api_url = _callback_url()
        entries = _read_sidecar_entries()
        entries[api_url] = {
            "pid": pid, "port": port, "owner_pid": os.getpid(), "api_url": api_url,
        }
        _store_sidecar_entries(entries)
    except Exception as track_err:  # noqa: BLE001
        logger.warning("sidecar tracking write failed: %s", track_err)


def _prune_sidecar_tracking(
    tracking_path: Path | None = None, *, expected_pid: int | None = None
) -> None:
    """Drop the slot(s) naming *expected_pid*; with no pid, drop the file."""
    path = Path(tracking_path) if tracking_path is not None else _sidecar_tracking_path()
    try:
        if expected_pid is None:
            path.unlink(missing_ok=True)
            return
        entries = _read_sidecar_entries(path)
        kept = {
            k: v for k, v in entries.items()
            if _as_int(v.get("pid")) != expected_pid
        }
        if kept != entries:
            _store_sidecar_entries(kept, path)
    except (OSError, ValueError):
        pass


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _pid_alive(pid: int) -> bool:
    """Best-effort "does this pid exist" without psutil."""
    try:
        if os.name == "nt":
            import subprocess

            out = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                timeout=10,
                creationflags=creationflags_no_window(),
            )
            return f'"{pid}"' in (out.stdout or "")
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def _sidecar_cmdline(pid: int) -> str | None:
    """Command line of *pid*, or None when unreadable.

    Identity guard before killing: a stale pid may have been recycled
    by an unrelated process (possibly another Node app). Unknown
    means "don't touch" — the sweep leaves it alone.

    2026-10-02 security pass: *pid* is interpolated into a PowerShell
    ``-Command`` string below; the callers int-coerce, and this
    function now enforces it too — a non-int pid becomes a no-op
    (None) instead of a latent command-injection vector.
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    try:
        if os.name == "nt":
            import subprocess

            # CIM first (wmic is an optional feature on recent Win11).
            out = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}' | "
                    "Select-Object -ExpandProperty CommandLine)",
                ],
                capture_output=True,
                text=True,
                timeout=15,
                creationflags=creationflags_no_window(),
            )
            text = (out.stdout or "").strip()
            if text:
                return text
            out = subprocess.run(
                ["wmic", "process", "where", f"ProcessId={pid}",
                 "get", "CommandLine", "/value"],
                capture_output=True,
                text=True,
                timeout=15,
                creationflags=creationflags_no_window(),
            )
            return (out.stdout or "").strip() or None
        data = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(
            "utf-8", errors="replace"
        )
        return data.strip() or None
    except Exception:
        return None


def _sidecar_health(port: Any) -> tuple[bool, str | None]:
    """Does an engine sidecar answer ``GET /health`` on *port*?

    Returns ``(healthy, protocol_version)``. Version comes from the
    version header the sidecar sends on every response (adopting a
    foreign-version sidecar would fail every turn loudly at connect
    instead — better to start our own).
    """
    try:
        port_int = int(port)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False, None
    try:
        import urllib.request

        with urllib.request.urlopen(
            f"http://127.0.0.1:{port_int}/health", timeout=3
        ) as resp:
            if resp.status != 200:
                return False, None
            return True, resp.headers.get(PROTOCOL_VERSION_HEADER)
    except Exception:
        return False, None


def _kill_sidecar_pid(pid: int) -> None:
    """Force-kill *pid* with its child tree. Raises on failure."""
    if os.name == "nt":
        import subprocess

        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            capture_output=True,
            timeout=30,
            check=True,
            creationflags=creationflags_no_window(),
        )
    else:
        import signal
        import time

        os.kill(pid, signal.SIGTERM)
        time.sleep(1.0)
        try:
            os.kill(pid, 0)
        except OSError:
            return
        os.kill(pid, signal.SIGKILL)


def sweep_stale_sidecar(
    tracking_path: Path | None = None,
    *,
    _is_alive: Any | None = None,
    _health: Any | None = None,
    _cmdline: Any | None = None,
    _kill: Any | None = None,
) -> str | None:
    """Adopt or reap tracked sidecars. Returns an adopted base_url or None.

    Each slot of the tracking file is one sidecar, keyed by the callback
    URL it was spawned with:

    * slot is OUR callback URL and its port serves ``/health`` at our
      protocol version -> adopt it (a crash survivor of a previous run on
      this address) and take ownership of the slot.
    * owner server alive (and not us) -> leave it alone: its process, its
      callbacks. That includes a healthy sidecar calling back to another
      server -- adopting it would send our callbacks there.
    * otherwise (owner dead/unknown), pid alive AND its command line is
      our serve script -> kill it and drop the slot. A sidecar whose
      server is gone answers nobody, so it is reaped, never adopted.
    * pid dead, recycled (cmdline is something else), or unreadable ->
      drop the slot without killing: never kill on pid alone.

    stdlib only. The ``_*`` kwargs are test seams. Safe to call at
    every boot before the first engine turn.
    """
    path = Path(tracking_path) if tracking_path is not None else _sidecar_tracking_path()
    is_alive = _is_alive or _pid_alive
    health = _health or _sidecar_health
    cmdline = _cmdline or _sidecar_cmdline
    kill = _kill or _kill_sidecar_pid
    entries = _read_sidecar_entries(path)
    if not entries:
        # Absent, corrupt, or non-mapping: nothing adoptable. Prune a
        # corrupt file so every boot doesn't re-read it (atomic
        # writes mean a torn file can't be a concurrent writer).
        _prune_sidecar_tracking(path)
        return None
    ours = _callback_url()
    adopted: str | None = None
    kept: dict[str, dict[str, Any]] = {}
    for key, entry in entries.items():
        pid = _as_int(entry.get("pid"))
        if pid is None:
            continue
        port = entry.get("port")
        base_url = f"http://127.0.0.1:{port}" if _as_int(port) is not None else None
        if key == ours and base_url is not None and adopted is None:
            healthy, version = health(port)
            if healthy and version == PROTOCOL_VERSION:
                logger.info(
                    "sidecar sweep: adopting live sidecar pid=%d on %s", pid, base_url,
                )
                _adopt_sidecar(base_url)
                adopted = base_url
                kept[key] = {**entry, "owner_pid": os.getpid(), "api_url": ours}
                continue
        owner = _as_int(entry.get("owner_pid"))
        if owner is not None and owner != os.getpid() and is_alive(owner):
            if key != ours:
                logger.info(
                    "sidecar sweep: pid=%d calls back to %s, not %s; leaving "
                    "it to its live owner", pid, key or "<unknown>", ours,
                )
            kept[key] = entry  # a live server still owns it; touch nothing
            continue
        if is_alive(pid):
            cmd = cmdline(pid)
            if bool(cmd) and _serve_script().name in cmd:
                try:
                    kill(pid)
                    logger.info("sidecar sweep: reaped stale sidecar pid=%d", pid)
                except Exception as kill_err:  # noqa: BLE001
                    logger.warning(
                        "sidecar sweep: kill failed for pid=%d: %s", pid, kill_err
                    )
                    kept[key] = entry
            else:
                logger.warning(
                    "sidecar sweep: pid=%d alive but not our sidecar; leaving it alone",
                    pid,
                )
    if kept != entries:
        try:
            _store_sidecar_entries(kept, path)
        except OSError as store_err:
            logger.warning("sidecar sweep: tracking rewrite failed: %s", store_err)
    return adopted


def _adopt_sidecar(base_url: str) -> None:
    """Cache an externally-owned live sidecar (no process handle to reap)."""
    global _sidecar
    _sidecar = _Sidecar(base_url=base_url, process=None)


async def shutdown_sidecar() -> str:
    """Terminate the shared sidecar this process spawned (server shutdown).

    Graceful terminate, force-kill on timeout; prunes our tracking
    file when it still names our pid. Adopted (externally-owned),
    URL-configured, or absent sidecars are left alone — ``"not_ours"``.
    Never raises; returns ``"stopped"`` | ``"not_ours"``.
    """
    global _sidecar
    current = _sidecar
    if current is None or current.process is None:
        return "not_ours"
    proc = current.process
    try:
        pid: int | None = proc.pid
    except Exception:  # noqa: BLE001
        pid = None
    try:
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        except TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:  # noqa: BLE001
                pass
            await asyncio.gather(proc.wait(), return_exceptions=True)
    except (ProcessLookupError, AttributeError):  # noqa: BLE001
        pass
    except Exception as stop_err:  # noqa: BLE001
        logger.warning("sidecar shutdown failed: %s", stop_err)
    _sidecar = None
    _prune_sidecar_tracking(expected_pid=pid)
    return "stopped"


class SweaveEngineProcess:
    """Handle to one engine session (chat path)."""

    def __init__(
        self,
        spec: AgentSpec,
        base_url: str,
        session_id: str,
    ):
        self.spec = spec
        self.base_url = base_url
        self._session_id = session_id
        self.pid = -1  # no per-session subprocess; the sidecar is shared
        self._client = httpx.AsyncClient(base_url=base_url, timeout=60.0)
        self.trace_reasoning = False

    @property
    def session_id(self) -> str:
        return self._session_id

    @session_id.setter
    def session_id(self, value: str) -> None:
        self._session_id = value

    async def _ensure_session(self) -> str:
        if not self._session_id:
            self._session_id = f"eng_{uuid.uuid4().hex[:12]}"
        return self._session_id

    async def send(
        self,
        message: Message,
        on_chunk: Callable[[str], Any] | None = None,
        trace: Any = None,
        trace_reasoning: bool = False,
        on_reasoning: Callable[[str], Any] | None = None,
        on_tool: Callable[[dict[str, Any]], Any] | None = None,
        on_compaction: Callable[[dict[str, Any]], Any] | None = None,
    ) -> AgentResult:
        """POST /run and stream native tokens (same shape as opencode send).

        ``message.model`` (a ModelRef) wins over ``spec.model`` for
        this one turn; ``spec.model`` accepts the same
        ``provider/model`` string form the rest of Sweave uses and is
        split into the structured pair here. ``on_chunk`` fires per
        token (sync or async). ``on_reasoning`` mirrors it for
        ``reasoning`` events (engine thinking text, protocol v2):
        traced like the opencode path, never mixed into the output.
        ``on_tool`` mirrors both for ``tool.started | updated |
        completed | failed`` SSE (chat transparency): one normalized
        event per transition (see ``sweave.chat.tools.tool_event``);
        sync or async; a raising callback is logged, never fatal.
        ``on_compaction`` mirrors them for the phased ``compaction``
        SSE (slash-commands Task 1): the event dict VERBATIM per
        phase (the caller maps the wire names). ``message.metadata
        ["compact"]`` (a dict, ``{focus?}``) forwards into the run
        body — a compact run sends ``composed_prompt=""`` and ends
        with no token text, which is SUCCESS here (the compaction
        activity is the work). ``trace`` receives the ``tokens_used``
        terminal anchor verbatim (tool events arrive with step 2).
        """
        try:
            session_id = await self._ensure_session()
            ref = message.model or _parse_spec_model(
                self.spec.model, getattr(self.spec, "variant", None)
            )
            turn_timeout = _turn_timeout(message)
            body = {
                "session_id": session_id,
                "composed_prompt": message.content,
                "tools": list(self.spec.tools) if self.spec.tools else [],
                "permission_map": dict(
                    message.metadata.get("permission_map", {})
                ),
                "model": dict(ref) if ref else {},
                "turn_timeout": turn_timeout,
                "cwd": str(self.spec.worktree_path or ""),
            }
            # Retry budget (turn_retries setting): retries AFTER the
            # first provider attempt; absent keeps the sidecar default
            # (3). Only plain ints ride the wire (validated again
            # sidecar-side by validateRun).
            _retries = message.metadata.get("max_retries")
            if isinstance(_retries, bool):
                pass
            elif isinstance(_retries, int) and _retries >= 0:
                body["max_retries"] = _retries
            # Model-sized history budget (HARNESS_HARDENING_PLAN Step
            # R): the model's context window (tokens, registry
            # ``limit.context``) and an optional share override. Absent
            # or invalid = the engine's fixed history constants.
            # The registry's reasoning facts for the model (protocol v6):
            # the engine's variant resolver reads them; absent = the
            # model offers no variants.
            _ro = message.metadata.get("reasoning_options")
            if isinstance(_ro, list) and body["model"]:
                body["model"]["reasoning_options"] = [o for o in _ro if isinstance(o, dict)]
            _limit = message.metadata.get("context_limit")
            if (
                isinstance(_limit, int | float)
                and not isinstance(_limit, bool)
                and _limit > 0
            ):
                body["context_limit"] = _limit
            _frac = message.metadata.get("history_fraction")
            if (
                isinstance(_frac, int | float)
                and not isinstance(_frac, bool)
                and 0 < _frac <= 1
            ):
                body["history_fraction"] = _frac
            # Permissions scope (HARNESS_HARDENING_PLAN B2 + the
            # round-2 ruling, additive): the per-project decisions,
            # computed Python side from the project overlay and
            # carried in message metadata. Only a non-default decision
            # rides the wire; absent = the engine's own defaults
            # (folder scope on; breadth limit 64 — the guard CHECK has
            # no wire knob, see sweave/engine/protocol.py).
            _folder_scope = message.metadata.get("folder_scope")
            if isinstance(_folder_scope, bool):
                body["folder_scope"] = _folder_scope
            _max_sub = message.metadata.get("max_subfolders")
            if (
                isinstance(_max_sub, int | float)
                and not isinstance(_max_sub, bool)
                and float(_max_sub).is_integer()
                and _max_sub >= 0
            ):
                body["max_subfolders"] = int(_max_sub)
            # Repeated-command detector (HARNESS_HARDENING_PLAN A4,
            # additive): the ask threshold, when a project overrides the
            # engine's evidenced default of 5. Only a plain int >= 2
            # rides the wire; absent = the engine default.
            _repeat_threshold = message.metadata.get("repeat_command_threshold")
            if (
                isinstance(_repeat_threshold, int | float)
                and not isinstance(_repeat_threshold, bool)
                and float(_repeat_threshold).is_integer()
                and _repeat_threshold >= 2
            ):
                body["repeat_command_threshold"] = int(_repeat_threshold)
            # Step ceiling (A3b): the per-project cost knob; only a
            # plain int >= 1 rides the wire; absent = no ceiling.
            _max_steps = message.metadata.get("max_steps")
            if (
                isinstance(_max_steps, int | float)
                and not isinstance(_max_steps, bool)
                and float(_max_steps).is_integer()
                and _max_steps >= 1
            ):
                body["max_steps"] = int(_max_steps)
            # Step-2 additive passthrough (runtime-owned; absent keeps
            # step-1 behavior): delegation_id links sweave-tool calls,
            # role gates which sweave tools the loop offers.
            delegation_id = message.metadata.get("delegation_id")
            if isinstance(delegation_id, str) and delegation_id:
                body["delegation_id"] = delegation_id
                # Protocol v5: the engine asks the spend gate before every
                # provider call. Always on for a delegation (the gate
                # itself answers "go" when no limit is armed).
                body["spend_gate"] = True
            # Project root for bounding always-grants to the project
            # subtree (2026-09-15 ruling). Absent keeps the old
            # exact-path behavior — fail closed. Tolerated-and-ignored
            # by older sidecars (forward compatibility).
            project_dir = message.metadata.get("project_dir")
            if isinstance(project_dir, str) and project_dir:
                body["project_dir"] = project_dir
            write_scope = message.metadata.get("write_scope")
            if isinstance(write_scope, str) and write_scope:
                body["write_scope"] = write_scope
            role = message.metadata.get("role")
            if role in ("orchestrator", "specialist"):
                body["role"] = role
            turn_id = message.metadata.get("turn_id")
            if isinstance(turn_id, str) and turn_id:
                body["turn_id"] = turn_id
            mode = message.metadata.get("mode")
            if mode in ("orchestrate", "direct"):
                body["mode"] = mode
            # Session handoff: set only on an orchestrator turn in a
            # session started by a handoff (the engine then offers
            # report_back). Additive; older sidecars ignore it.
            handoff_id = message.metadata.get("handoff_id")
            if isinstance(handoff_id, str) and handoff_id:
                body["handoff_id"] = handoff_id
            # Reviewer verdict (slash-commands run 2 finding 1): set on
            # a reviewer started on a finished task; the engine then
            # offers the verdict tool. Additive; older sidecars ignore it.
            review_target = message.metadata.get("review_target")
            if isinstance(review_target, str) and review_target:
                body["review_target"] = review_target
            # Manual compaction (slash-commands Task 1, additive): the
            # caller's ``compact`` dict ({focus?}) rides the run body
            # verbatim — protocol.py validates the shape (focus <= 2000)
            # and serve.js mirrors it; composed_prompt may then be "".
            # Only a non-None dict forwards (absent = a normal turn).
            compact = message.metadata.get("compact")
            if isinstance(compact, dict):
                body["compact"] = compact
            try:
                validate_run_request(body)
            except ValueError as e:
                return AgentResult(
                    success=False, output="", error=f"engine bad_request: {e}"
                )
            output_parts: list[str] = []
            # Text from separate model steps (a tool call or a step
            # boundary in between) is separated by a blank line in the
            # recorded output; concatenated, the steps ran together
            # ("…sections:Now the tests…", slash-commands run 2).
            step_gap = False
            # No-rotation invariant: the turn's prompt id names the unit
            # a later /revert rewrites (protocol v3). Captured from the
            # `done` event into the result metadata — the runtime traces
            # it per delegation so edit-rerun can rewrite history.
            # `variant_stripped` (two-bucket taxonomy): which reasoning
            # features the sidecar dropped for gateway compat — the
            # runtime classifies provider-fault vs out-of-sync from it.
            user_message_id: str | None = None
            session_fresh = False
            variant_stripped: dict[str, Any] | None = None
            # A compact run legitimately ends with NO token text (the
            # compaction events are the work) — empty output is
            # success when compaction activity was seen (or compact
            # was sent at all).
            compaction_seen = isinstance(body.get("compact"), dict)
            try:
                async with self._client.stream(
                    "POST", "/run", json=body, timeout=turn_timeout + 30.0
                ) as resp:
                    _check_version(resp.headers)
                    if resp.status_code == 409:
                        detail = (await resp.aread()).decode(
                            "utf-8", errors="replace"
                        )
                        return AgentResult(
                            success=False,
                            output="",
                            error=f"engine turn_active: {detail[:500]}",
                        )
                    if resp.status_code == 400:
                        detail = (await resp.aread()).decode(
                            "utf-8", errors="replace"
                        )
                        return AgentResult(
                            success=False,
                            output="",
                            error=f"engine bad_request: {detail[:500]}",
                        )
                    resp.raise_for_status()
                    # Drain to EOF: the sidecar sends tokens_used AFTER
                    # done, so breaking on done would drop the anchor.
                    # The stream always ends right after (httpx timeout
                    # is the backstop against a misbehaving server).
                    async for line in resp.aiter_lines():
                        line = line.strip()
                        if not line.startswith("data:"):
                            continue
                        try:
                            event = json.loads(line[5:].strip())
                        except (ValueError, json.JSONDecodeError):
                            continue
                        # The sidecar only emits dict events; a non-dict
                        # (or null) here would AttributeError the turn
                        # below — skip it instead of dying on it.
                        if not isinstance(event, dict):
                            continue
                        kind = event.get("event")
                        if kind == "token":
                            text = event.get("text", "")
                            if step_gap and text.strip() and output_parts:
                                joined_tail = output_parts[-1]
                                if not joined_tail.endswith(STEP_GAP):
                                    output_parts.append(
                                        "\n" if joined_tail.endswith("\n") else STEP_GAP
                                    )
                            if text.strip():
                                step_gap = False
                            output_parts.append(text)
                            if on_chunk is not None:
                                try:
                                    result = on_chunk(text)
                                    if hasattr(result, "__await__"):
                                        await result
                                except Exception as cb_err:  # noqa: BLE001
                                    logger.warning(
                                        "SweaveEngineProcess.send: on_chunk "
                                        "callback raised: %s",
                                        cb_err,
                                    )
                        elif kind == "reasoning":
                            # Thinking capture (protocol v2, same
                            # contract as opencode reasoning parts):
                            # traced + forwarded, never output.
                            rtext = event.get("text", "")
                            if trace is not None:
                                try:
                                    trace.append("reasoning", {"text": rtext})
                                except Exception as trace_err:  # noqa: BLE001
                                    logger.warning(
                                        "SweaveEngineProcess.send: reasoning "
                                        "trace failed: %s",
                                        trace_err,
                                    )
                            if on_reasoning is not None:
                                try:
                                    result = on_reasoning(rtext)
                                    if hasattr(result, "__await__"):
                                        await result
                                except Exception as cb_err:  # noqa: BLE001
                                    logger.warning(
                                        "SweaveEngineProcess.send: on_reasoning "
                                        "callback raised: %s",
                                        cb_err,
                                    )
                        elif kind in (
                            "tool.started",
                            "tool.updated",
                            "tool.completed",
                            "tool.failed",
                        ):
                            step_gap = True
                            # Frozen-vocabulary trace parity with the
                            # opencode adapter: identical event names so
                            # `sweave log` and DetailView work unchanged.
                            # The same transitions feed on_tool (chat
                            # transparency) -- never gated on tracing.
                            if trace is not None:
                                try:
                                    trace.append(
                                        kind,
                                        {
                                            k: v
                                            for k, v in event.items()
                                            if k != "event"
                                        },
                                    )
                                except Exception as trace_err:  # noqa: BLE001
                                    logger.warning(
                                        "SweaveEngineProcess.send: %s "
                                        "trace failed: %s",
                                        kind,
                                        trace_err,
                                    )
                            if on_tool is not None:
                                from sweave.chat.tools import tool_event

                                try:
                                    _ev = tool_event(
                                        event.get("callID"),
                                        event.get("tool"),
                                        event.get("state"),
                                    )
                                    _result = on_tool(_ev)
                                    if hasattr(_result, "__await__"):
                                        await _result
                                except Exception as cb_err:  # noqa: BLE001
                                    logger.warning(
                                        "SweaveEngineProcess.send: on_tool "
                                        "callback raised: %s",
                                        cb_err,
                                    )
                        elif kind in (
                            "step.boundary",
                            "permission.asked",
                            "tokens_used",
                            "loop_repeat_asked",
                            "loop_repeat_answered",
                            "spend.waiting",
                            "spend.resumed",
                        ):
                            if kind == "step.boundary":
                                step_gap = True
                            # Frozen-vocabulary trace parity with the
                            # opencode adapter: identical event names so
                            # `sweave log` and DetailView work unchanged.
                            # The loop_repeat_* pair is the A4 detector's
                            # (engine-only); fold_run counts it.
                            if trace is not None:
                                try:
                                    payload = {
                                        k: v
                                        for k, v in event.items()
                                        if k != "event"
                                    }
                                    if kind in ("step.boundary", "tokens_used"):
                                        # The engine's input INCLUDES cache
                                        # tokens (chat semantics) — the
                                        # pricing.py input_basis marker.
                                        payload["input_basis"] = "inclusive"
                                    trace.append(kind, payload)
                                except Exception as trace_err:  # noqa: BLE001
                                    logger.warning(
                                        "SweaveEngineProcess.send: %s "
                                        "trace failed: %s",
                                        kind,
                                        trace_err,
                                    )
                        elif kind == "compaction":
                            # Visible compaction (slash-commands Task
                            # 1): phased events, both triggers. The
                            # event forwards VERBATIM (the caller maps
                            # the wire names); trace parity with the
                            # step.boundary group above (minus the
                            # "event" key, like every traced SSE kind).
                            if trace is not None:
                                try:
                                    trace.append(
                                        "compaction",
                                        {
                                            k: v for k, v in event.items()
                                            if k != "event"
                                        },
                                    )
                                except Exception as trace_err:  # noqa: BLE001
                                    logger.warning(
                                        "SweaveEngineProcess.send: compaction "
                                        "trace failed: %s",
                                        trace_err,
                                    )
                            compaction_seen = True
                            if on_compaction is not None:
                                try:
                                    result = on_compaction(event)
                                    if hasattr(result, "__await__"):
                                        await result
                                except Exception as cb_err:  # noqa: BLE001
                                    logger.warning(
                                        "SweaveEngineProcess.send: "
                                        "on_compaction callback raised: %s",
                                        cb_err,
                                    )
                        elif kind == "error":
                            code = event.get("code", "error")
                            msg = event.get("message", "")
                            err_result = AgentResult(
                                success=False,
                                output="".join(output_parts).strip(),
                                error=f"[chat error: {code}: {msg}]",
                            )
                            if user_message_id:
                                err_result.metadata["user_message_id"] = user_message_id
                            return err_result
                        elif kind == "done":
                            # Turn complete — keep draining: tokens_used
                            # follows done on the wire, then EOF ends us.
                            if isinstance(event.get("user_message_id"), str):
                                user_message_id = event["user_message_id"]
                            # Journal-loss signal (hygiene B5): the
                            # sidecar names a freshly-created session so
                            # the runtime can tell silent amnesia from a
                            # true resume.
                            if event.get("session_fresh") is True:
                                session_fresh = True
                            stripped = event.get("variant_stripped")
                            if isinstance(stripped, dict) and stripped:
                                variant_stripped = stripped
                            pass
            except ProtocolMismatch:
                raise
            except httpx.HTTPStatusError as e:
                upstream = (
                    e.response.text.strip()
                    if e.response is not None
                    else ""
                )
                return AgentResult(
                    success=False,
                    output="",
                    error=(
                        f"sweave-engine "
                        f"{e.response.status_code if e.response else '?'}: "
                        f"{upstream or str(e)}"
                    ),
                )
            output = "".join(output_parts).strip()
            if not output and not compaction_seen:
                return AgentResult(
                    success=False,
                    output="",
                    error="[chat error: incomplete_turn: engine returned no text]",
                )
            result = AgentResult(success=True, output=output)
            if user_message_id:
                result.metadata["user_message_id"] = user_message_id
            if session_fresh:
                result.metadata["session_fresh"] = True
            if variant_stripped:
                result.metadata["variant_stripped"] = variant_stripped
            return result
        except ProtocolMismatch:
            raise
        except Exception as e:  # noqa: BLE001
            return AgentResult(
                success=False, output="", error=f"[chat error: {type(e).__name__}: {e}]"
            )

    async def terminate(self) -> None:
        try:
            await self._client.aclose()
        except Exception:  # noqa: BLE001
            pass

    async def wait(self) -> AgentResult:
        return AgentResult(success=True, output="")


async def dispatch_engine_event(
    event: dict[str, Any],
    *,
    on_chunk: Callable[[str], Any] | None = None,
    on_reasoning: Callable[[str], Any] | None = None,
    on_tool: Callable[[dict[str, Any]], Any] | None = None,
    on_compaction: Callable[[dict[str, Any]], Any] | None = None,
) -> None:
    """Fire the callbacks ONE parsed SSE event addresses.

    The sync-or-async contract of :meth:`SweaveEngineProcess.send`
    (a raising callback is logged, never fatal), split out so the
    callback half of the dispatch is one function: the real send loop
    keeps the output-parts bookkeeping inline (token text) and the
    trace writes per kind, while test doubles replay scripted SSE
    through here and exercise exactly the contract the real loop
    implements. Unknown kinds are silent (forward compatibility: an
    older Python side ignores event names it does not know).
    """
    kind = event.get("event")
    if kind == "token":
        if on_chunk is not None:
            try:
                result = on_chunk(str(event.get("text", "")))
                if hasattr(result, "__await__"):
                    await result
            except Exception as cb_err:  # noqa: BLE001
                logger.warning(
                    "dispatch_engine_event: on_chunk callback raised: %s", cb_err
                )
    elif kind == "reasoning":
        if on_reasoning is not None:
            try:
                result = on_reasoning(str(event.get("text", "")))
                if hasattr(result, "__await__"):
                    await result
            except Exception as cb_err:  # noqa: BLE001
                logger.warning(
                    "dispatch_engine_event: on_reasoning callback raised: %s", cb_err
                )
    elif kind in ("tool.started", "tool.updated", "tool.completed", "tool.failed"):
        if on_tool is not None:
            from sweave.chat.tools import tool_event

            try:
                _ev = tool_event(
                    event.get("callID"), event.get("tool"), event.get("state")
                )
                _result = on_tool(_ev)
                if hasattr(_result, "__await__"):
                    await _result
            except Exception as cb_err:  # noqa: BLE001
                logger.warning(
                    "dispatch_engine_event: on_tool callback raised: %s", cb_err
                )
    elif kind == "compaction":
        if on_compaction is not None:
            try:
                result = on_compaction(event)
                if hasattr(result, "__await__"):
                    await result
            except Exception as cb_err:  # noqa: BLE001
                logger.warning(
                    "dispatch_engine_event: on_compaction callback raised: %s", cb_err
                )


def _parse_spec_model(
    spec_model: str | None, variant: str | None = None
) -> dict[str, str] | None:
    """Split a ``provider/model[+variant]`` string into a ModelRef."""
    from sweave.models_ref import parse_model_string

    if not spec_model or "/" not in spec_model:
        return None
    parsed = parse_model_string(spec_model)
    if not parsed or not parsed.get("provider") or not parsed.get("model_id"):
        return None
    ref: dict[str, str] = {"provider": parsed["provider"], "model_id": parsed["model_id"]}
    if variant or parsed.get("variant"):
        ref["variant"] = variant or parsed["variant"]
    return ref


def _turn_timeout(message: Message) -> float:
    try:
        value = message.metadata.get("turn_timeout", 1800.0)
        if isinstance(value, bool):
            return 1800.0
        value = float(value)
    except (TypeError, ValueError):
        return 1800.0
    return value if value > 0 else 1800.0


def sidecar_alive() -> bool | None:
    """No-ensure sidecar liveness for supervision (supervisor step 3).

    True = our sidecar process is running; False = it exited;
    None = no sidecar tracked in this process. Never spawns (a
    probe must not start work as a side effect) and never raises.
    Absence of tracking is unknown, not death — the supervisor
    trips only on certain death (False), never on None.
    """
    proc = _sidecar.process if _sidecar is not None else None
    if proc is None:
        return None
    rc = getattr(proc, "returncode", "missing")
    if rc == "missing":
        return None
    try:
        return rc is None
    except Exception:  # noqa: BLE001
        return None


class SweaveEngineHarness(Harness):
    """The native engine as a second Harness (best-offer, step-4 flip)."""

    name = ENGINE_HARNESS_NAME

    async def spawn(self, spec: AgentSpec) -> AgentProcess:
        sidecar = await _ensure_sidecar()
        return SweaveEngineProcess(
            spec=spec,
            base_url=sidecar.base_url,
            session_id=f"eng_{uuid.uuid4().hex[:12]}",
        )

    async def attach(self, session_id: str, spec: AgentSpec) -> AgentProcess:
        sidecar = await _ensure_sidecar()
        return SweaveEngineProcess(
            spec=spec, base_url=sidecar.base_url, session_id=session_id
        )

    def get_default_tools(self) -> list[str]:
        # Execution-tool baseline only. Sweave-native tools
        # (defer/list/ask/escalate) are granted structurally per
        # role in step 2, never via this list.
        return list(TOOL_BASELINE)

    async def health_check(self) -> bool:
        try:
            sidecar = await _ensure_sidecar()
            async with httpx.AsyncClient(
                base_url=sidecar.base_url, timeout=5.0
            ) as client:
                resp = await client.get("/health")
                _check_version(resp.headers)
                return resp.status_code == 200
        except ProtocolMismatch as pm_err:
            # Distinct from merely-unhealthy: a version drift means a
            # stale sidecar (SWEAVE_ENGINE_URL or a survivor); the
            # sweep spawns a second one instead of reporting drift.
            # Log loudly so the drift is visible, not silent.
            logger.warning(
                "SweaveEngineHarness.health_check: protocol mismatch "
                "(stale sidecar?): %s",
                pm_err,
            )
            return False
        except Exception:  # noqa: BLE001
            return False

    async def offered_variants(
        self, models: list[dict[str, Any]]
    ) -> dict[str, list[str]] | None:
        """Ask the running sidecar (``POST /variants``, protocol v6).

        Never starts the sidecar: a settings read must not spawn a
        process as a side effect (the same rule as ``abort_turn`` and
        ``sidecar_alive``). No sidecar, a failed call or an old sidecar
        without the route all mean ``None`` (no answer). Answers are
        cached per sidecar URL and per model facts, so a sidecar
        restart or a models sync asks again.
        """
        import json as _json

        existing_url = os.environ.get("SWEAVE_ENGINE_URL")
        if existing_url:
            base_url = existing_url.rstrip("/")
        elif _sidecar is not None and sidecar_alive() is not False:
            base_url = _sidecar.base_url
        else:
            return None
        cache: dict[tuple[str, str, str], list[str]] = self.__dict__.setdefault(
            "_offered_cache", {}
        )
        out: dict[str, list[str]] = {}
        ask: list[dict[str, Any]] = []
        keys: dict[str, tuple[str, str, str]] = {}
        for m in models:
            if not m.get("provider") or not m.get("model_id"):
                continue
            qualified = f"{m['provider']}/{m['model_id']}"
            opts = m.get("reasoning_options")
            opts = [o for o in opts if isinstance(o, dict)] if isinstance(opts, list) else []
            key = (base_url, qualified, _json.dumps(opts, sort_keys=True))
            if key in cache:
                out[qualified] = list(cache[key])
                continue
            keys[qualified] = key
            ask.append(
                {"provider": m["provider"], "model_id": m["model_id"], "reasoning_options": opts}
            )
        if ask:
            try:
                async with httpx.AsyncClient(base_url=base_url, timeout=5.0) as client:
                    resp = await client.post("/variants", json={"models": ask})
                if resp.status_code != 200:
                    return None
                answer = resp.json().get("variants")
            except Exception as err:  # noqa: BLE001 — no answer, not a failure
                logger.debug("SweaveEngineHarness.offered_variants: %s", err)
                return None
            if not isinstance(answer, dict):
                return None
            for qualified, key in keys.items():
                names = answer.get(qualified)
                if isinstance(names, list):
                    cache[key] = [str(n) for n in names]
                    out[qualified] = list(cache[key])
        return out

    async def abort_turn(self, session_id: str) -> bool:
        """POST /abort to the sidecar for *session_id* (best-effort).

        Returns True when the sidecar acknowledged the stop
        (signal delivered — past it the loop starts no new work).
        False when there is no live turn (409: already settled,
        nothing to stop), no sidecar, or the call fails. Never
        starts a sidecar just to abort: no sidecar means no live
        turn by definition. The caller also cancels the driving
        asyncio task.
        """
        import os

        existing_url = os.environ.get("SWEAVE_ENGINE_URL")
        if existing_url:
            base_url = existing_url.rstrip("/")
        else:
            if _sidecar is None:
                return False
            base_url = _sidecar.base_url
        try:
            async with httpx.AsyncClient(base_url=base_url, timeout=10.0) as client:
                resp = await client.post("/abort", json={"session_id": session_id})
            if resp.status_code == 200:
                return True
            return False
        except Exception as abort_err:  # noqa: BLE001
            logger.warning(
                "SweaveEngineHarness.abort_turn failed for %s: %s",
                session_id, abort_err,
            )
            return False


async def abort_engine_session(engine_session_id: str | None) -> bool:
    """Best-effort abort of one live engine turn (user-stop assist).

    Returns True when the sidecar was asked to stop; False when
    there is nothing to stop (no id, non-engine id, no harness) or
    the abort failed. Never raises — the asyncio task cancel the
    caller also issues backs the signal; the kill path (signal
    into tools, bash child kill) settles the sidecar turn promptly.
    No-rotation invariant: the caller keeps the session binding
    regardless — a stop kills the work, never the conversation.
    """
    if not engine_session_id or not engine_session_id.startswith("eng_"):
        return False
    try:
        harness = harness_registry.get(ENGINE_HARNESS_NAME)
        if harness is None:
            return False
        return await harness.abort_turn(engine_session_id)
    except Exception as abort_err:  # noqa: BLE001
        logger.warning(
            "abort_engine_session failed for %s: %s",
            engine_session_id, abort_err,
        )
        return False


async def revert_engine_session(
    engine_session_id: str | None, before_message_id: str
) -> tuple[bool, str]:
    """Rewrite engine history: drop *before_message_id* and everything
    after it (edit = history rewrite, never session rotation).

    Returns ``(True, "reverted")`` or ``(False, reason)``. Spawns the
    shared sidecar when needed (a rewrite targets an idle session, so
    starting the sidecar is safe — unlike abort, which never spawns).
    Never raises.
    """
    if not engine_session_id or not engine_session_id.startswith("eng_"):
        return False, "not_engine_id"
    if not before_message_id:
        return False, "no_message_id"
    try:
        sidecar = await _ensure_sidecar()
    except Exception as exc:  # noqa: BLE001
        return False, f"sidecar_unavailable: {type(exc).__name__}"
    try:
        async with httpx.AsyncClient(
            base_url=sidecar.base_url, timeout=15.0
        ) as client:
            resp = await client.post(
                "/revert",
                json={
                    "session_id": engine_session_id,
                    "before_message": before_message_id,
                },
            )
        if resp.status_code == 200:
            return True, "reverted"
        return False, f"revert_rejected_{resp.status_code}"
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "revert_engine_session failed for %s: %s",
            engine_session_id, exc,
        )
        return False, f"revert_failed: {type(exc).__name__}"


harness_registry.register(SweaveEngineHarness())
