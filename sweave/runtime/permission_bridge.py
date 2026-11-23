"""M1.12 amendment 1 (2026-09-10): in-band permission bridge.

The out-of-band ask converter (stall watchdog →
``_resolve_pending_permission``) never fired on the 2026-09-10
incident (session ``Sweave-20260910-071906-787887``): two consecutive
900s turn deaths on a live ``external_directory`` ask, with no
``stalled`` trace event and no escalation record. This module moves
the ask→question bridge INTO the opencode process:

* A tiny opencode plugin (bundled here, copied ONCE to a sweave-owned
  config island ``~/.sweave/opencode/plugins/`) subscribes the
  ``permission.asked`` event in-process and POSTs the ask to Sweave's
  HTTP endpoint (``POST /api/permission/hijack``).
* ``ServeRunner`` injects ``OPENCODE_CONFIG_DIR`` at spawn, so the
  plugin is loaded ONLY by serves sweave launched -- a standalone
  opencode in the same repo neither sees nor runs it (a project-dir
  ``.opencode/plugins/`` copy would auto-execute in every standalone
  session; user ruled against that 2026-09-10).
* The endpoint scope-evaluates against the project record: inside the
  built-in/user roots → allow immediately; outside → blocking human
  question (EscalationStore, kind=permission, no timeout — the M1.11
  ruling). The answer is POSTed back to the pinned wire
  (``POST /session/{sid}/permissions/{rid}``) by sweave, so the
  plugin never needs the serve's URL.
* The out-of-band stall-branch ask-dance stays as fallback for the
  plugin-absent / fetch-failed case (rare, not the primary).

Why a registry here: the plugin knows only WHO asked (sessionID +
requestID); sweave knows which serve + chat delegation owns that
session because ``SpecialistRuntime._ensure_session`` registers every
resolved ``(session_id → base_url, worktree_path, delegation_id)``
triple at turn start (:func:`register_session`).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# The island: sweave-owned plugins dir injected as OPENCODE_CONFIG_DIR
# into every ServeRunner-spawned serve (opencode searches it like
# .opencode/ but it lives under ~/.sweave, invisible to standalone
# opencode instances).
def _island_dir() -> Path:
    return Path.home() / ".sweave" / "opencode"

# Session registry: session_id -> {base_url, worktree, delegation_id,
# project}. Written by SpecialistRuntime on _ensure_session; read by
# the hijack endpoint to find the serve + the owning delegation when
# the human question must be routed (and to know which serve to POST
# the pinned reply to).
_SESSIONS: dict[str, dict[str, Any]] = {}


def register_session(
    session_id: str,
    base_url: str,
    worktree_path: str | Path,
    delegation_id: str | None = None,
) -> None:
    _SESSIONS[str(session_id)] = {
        "base_url": str(base_url),
        "worktree": str(worktree_path),
        "delegation_id": delegation_id,
    }


def lookup_session(session_id: str) -> dict[str, Any] | None:
    return _SESSIONS.get(str(session_id))


# ---- activity ferry (supervisor step 4, 2026-09-15) ------------------
#
# The opencode SSE bus is silent mid-tool, so the supervisor's pulse
# layer would be blind on the opencode path. The island plugin's
# ``tool.execute.before`` hook ferries tool starts here; we attribute
# via the session registry above and append a ``tool.started`` trace
# pulse — which ``JobRunner._last_pulse`` already counts. Zero
# supervisor code change by design. Unknown sessions degrade to a
# 200 no-op (never break the host); completions still arrive via
# the bus/parts path (no double-pulse problem: starts and
# completions are different event names).


def record_ferried_tool_started(
    payload: dict[str, Any], *, traces_dir: Any
) -> dict[str, Any]:
    """Attribute one ferried tool start as a trace pulse.

    Returns ``{"status": "ok", "noted": bool, ...}`` — always 200
    at the HTTP layer (mirror the hijack endpoint's never-raise
    contract). Never raises.
    """
    try:
        session_id = str(
            payload.get("session_id")
            or payload.get("sessionID")
            or payload.get("sessionId")
            or ""
        )
        if not session_id:
            return {"status": "ok", "noted": False, "reason": "missing session"}
        rec = lookup_session(session_id) or {}
        delegation_id = rec.get("delegation_id")
        if not delegation_id:
            return {"status": "ok", "noted": False, "reason": "unknown session"}
        from sweave.runtime.trace_log import TraceLog

        tool = str(payload.get("tool") or "unknown")
        target = str(payload.get("target") or "")[:200]
        trace = TraceLog(str(delegation_id), base_dir=traces_dir)
        trace.append(
            "tool.started",
            {
                "tool": tool,
                "state": {"status": "pending", "input": {"target": target}},
                "source": "ferry",
                "session_id": session_id,
            },
        )
        try:
            trace.close()
        except Exception:  # noqa: BLE001
            pass
        return {"status": "ok", "noted": True, "delegation_id": str(delegation_id)}
    except Exception as exc:  # noqa: BLE001
        logger.warning("activity_ferry: record failed: %s", exc)
        return {"status": "error", "noted": False, "reason": str(exc)}


# ---- plugin provisioning -------------------------------------------

PLUGIN_UNIQUE_MARKER = "_sweave_managed"


def _plugin_dir() -> Path:
    return _island_dir() / "plugins"


def plugin_path() -> Path:
    return _plugin_dir() / "sweave-permission.ts"


def bundled_plugin_source() -> str:
    """The plugin source shipped with the sweave package."""
    return (Path(__file__).resolve().parent / "permission_bridge_plugin.ts").read_text(
        encoding="utf-8"
    )


def ensure_permission_bridge() -> dict[str, str]:
    """Copy the bundled plugin into the config island and render the
    island ``opencode.json`` that registers it (idempotent: refreshed
    on every serve spawn so template improvements land on the next
    serve). Returns the env overrides for the serve spawn process
    (``OPENCODE_CONFIG_DIR`` + ``OPENCODE_CONFIG`` pointing at the
    island config).

    CRITICAL pin (2026-09-10 live gate): on serve 1.18.29 the
    ``OPENCODE_CONFIG_DIR`` custom directory does NOT load its
    ``plugins/`` subdir (docs say it does; the binary doesn't —
    ``config.plugin`` stayed empty). The ONLY seam that loaded the
    plugin was the ``plugin`` config array holding the absolute file
    path of the plugin. So the island config file carries that array;
    the plugin themselves is registered by absolute path, POSIX
    slashes (Bun URL-normalizes either way). Never raises: a failed
    copy means the bridge degrades to the existing out-of-band path,
    never a hard serve failure."""
    try:
        target_dir = _plugin_dir()
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / "sweave-permission.ts"
        source = bundled_plugin_source()
        current = target.read_text(encoding="utf-8") if target.exists() else None
        if current != source:
            target.write_text(source, encoding="utf-8")
        island_cfg = _island_dir() / "opencode.json"
        cfg_body = json.dumps({
            "$schema": "https://opencode.ai/config.json",
            "plugin": [target.as_posix()],
        }, indent=2)
        current_cfg = (
            island_cfg.read_text(encoding="utf-8")
            if island_cfg.exists() else None
        )
        if current_cfg != cfg_body:  # type: ignore[possibly-undefined]
            island_cfg.write_text(cfg_body, encoding="utf-8")
        logger.info(
            "permission_bridge: plugin %s registered via %s",
            target, island_cfg,
        )
        return {
            "OPENCODE_CONFIG_DIR": str(_island_dir()),
            "OPENCODE_CONFIG": str(island_cfg),
        }
    except OSError as e:
        logger.warning("permission_bridge: plugin provisioning failed: %s", e)
        return {}


# ---- scope evaluation ------------------------------------------------

# The protected stores (D2): plain names joined under the home folder
# by :func:`guard_folder_grant`. The guard is an INVARIANT (user
# ruling round 2, 2026-11-23) — always on, no on/off knob; the
# breadth limit below is the per-project knob.
_SECRET_STORE_MARKERS = (".sweave", ".ssh", ".aws", ".gnupg", ".config/gcloud", ".kube")

# Engine parity default (``DEFAULT_MAX_SUBFOLDERS`` in
# sweave-engine/src/loop.js); the per-project value arrives as a
# parameter. Measured evidence sits in PermissionsConfig's docstring.
_DEFAULT_MAX_SUBFOLDERS = 64


def _contained(rel: str | None) -> bool:
    """True when ``rel`` names containment (same path, or a descent
    that neither climbs nor switches drive) — the pure core shared by
    the two containment directions. ``None`` means resolution failed
    (never contained)."""
    if rel is None:
        return False
    return rel == "" or not (rel.startswith("..") or os.path.isabs(rel))


def count_subfolders_bounded(folder: Path, limit: int) -> int | None:
    """Count DIRECT subfolders, bounded: stop at limit+1 entries (a
    decision never needs to know more than "over the limit or not"),
    so a folder with 100k children costs O(limit), never O(children).
    None = unreadable (the caller fails closed). No caching: a fresh
    count per ask — a folder that just grew past the limit must
    re-guard immediately (staleness here is a security value).
    """
    try:
        seen = 0
        for entry in os.scandir(folder):
            if entry.is_dir():
                seen += 1
                if seen > limit:
                    return seen
        return seen
    except OSError:
        return None


def guard_folder_grant(
    folder: Path,
    *,
    max_subfolders: int | None = None,
    count_subfolders: Any = None,
) -> str | None:
    """The folder-grant guard, opencode-path parity with the engine's
    ``grantFolderGuard`` (sweave-engine/src/loop.js) — ONE rule, two
    consumers (A3): drive root, the home folder itself, a store in any
    containment direction (IS / CONTAINS / IS INSIDE), or a folder
    with more than ``max_subfolders`` direct subfolders. Returns the
    REFUSAL REASON (a string) or None when folder scope is safe.

    ``max_subfolders`` None = the shared default (64); 0 = never
    folder-grant. ``count_subfolders`` is the injectable counter seam
    (tests; production uses a bounded readdir). Fail closed: an
    unreadable folder refuses the grant.
    """
    counter = count_subfolders or count_subfolders_bounded
    try:
        f = folder.resolve()
    except OSError:
        return "could not resolve the folder"
    if f.parent == f:
        return "is a drive root"
    home = Path.home()
    if f == home:
        return "is the home folder"
    for marker in _SECRET_STORE_MARKERS:
        try:
            store = (home / marker).resolve()
        except OSError:
            continue
        try:
            down = store.relative_to(f)  # store inside folder (contains)
            up = None  # store is not an ancestor of folder here
        except ValueError:
            try:
                up = f.relative_to(store)  # folder inside store (inside)
                down = None
            except ValueError:
                down = up = None  # unrelated branches
        if _contained(str(down) if down is not None else None):
            return f"contains a secret store (~/{marker})"
        if _contained(str(up) if up is not None else None):
            return f"is inside a secret store (~/{marker})"
    limit = _DEFAULT_MAX_SUBFOLDERS if max_subfolders is None else int(max_subfolders)
    if limit < 0:
        limit = 0
    if limit == 0:
        # 0 = never folder-grant (the explicit stricter posture, engine
        # parity); even an empty folder refuses.
        return "folder grants are off for this project (limit 0)"
    try:
        seen = counter(f, limit)
    except Exception:  # noqa: BLE001 — fail closed
        return "could not count the folder's subfolders"
    if seen is None:
        return "could not count the folder's subfolders"
    if seen > limit:
        return f"has {seen} subfolders (over the {limit} folder-grant limit)"
    return None


def pattern_in_root(pattern: str, roots: list[Path]) -> bool:
    """True when a checked permission pattern lives under any root.

    Opencode's checked patterns are generated as
    ``path.join(dirname, "*")`` (platform separators); stripping the
    wildcard gives the directory actually being touched. Resolve
    before comparing so ``~``-rooted or relative matches normalize.
    """
    text = str(pattern).replace("*", "").rstrip("\\/").strip()
    if not text:
        return False
    candidate = Path(text)
    try:
        resolved = candidate.resolve()
    except OSError:
        return False
    for root in roots:
        try:
            if resolved.is_relative_to(root.resolve()):
                return True
        except (OSError, ValueError):
            continue
    return False


def scope_decision(
    *,
    patterns: list[str] | None,
    project_dir: Path | None,
    permission_roots: Any = None,
) -> bool:
    """True = in scope (auto-allow), False = out of scope (ask human).

    Built-in roots (same list the scoped render emits): ``~/.sweave``,
    the project dir itself, and the project's worktree base. Plus the
    human-declared ``Project.permission_roots``. Unknown/no project →
    out of scope (ask the human: never silent-auto-allow).
    """
    from sweave.runtime.mcp_config import _root_globs

    roots: list[Path] = []
    if project_dir is not None:
        # _root_globs already carries the resolved project dir itself
        # (fix A) plus built-ins — one source for the root list.
        roots.extend(_root_globs(Path(project_dir), permission_roots))
    seen: set[str] = set()
    unique: list[Path] = []
    for root in roots:
        key = str(root).lower()
        if key not in seen:
            seen.add(key)
            unique.append(root)
    if not unique:
        return False
    texts = patterns or []
    if not texts:
        return False
    # A checked id outside every root means the ask deserves a human.
    # The binary matches the last rendered rule per checked pattern;
    # our render's only "allow" rules are root-prefixed, so
    # root-ancestry of the stripped id is equivalent for the allow
    # side and strictly safer for the catch-all ("ask").
    return all(pattern_in_root(t, unique) for t in texts)


def scope_folder_for(
    patterns: list[str] | None,
    project_dir: Path | None,
    permission: str,
    *,
    max_subfolders: int | None = None,
    count_subfolders: Any = None,
) -> str | None:
    """Containing folder an always/once grant would cover, if any.

    Folder-granularity ruling (2026-09-15, extended to "allow once"),
    widened by B2 ruling 6 and guarded by the round-2 ruling: the
    containing folder is granted ONLY when the shared guard
    (:func:`guard_folder_grant` — the same rule the engine's
    ``grantFolderGuard`` enforces) passes it. Two bounds stack:

    * the PROJECT SUBTREE (this path's own bound — outside-project
      targets stay exact-path, fail closed; stricter than the engine,
      which scopes everywhere);
    * the GUARD — drive root, the home folder, a protected store in
      any containment direction (IS / CONTAINS / IS INSIDE), and the
      per-project breadth limit (a folder with more direct subfolders
      stays exact-path). The guard is an invariant; ``max_subfolders``
      is the only tunable (None = the shared default; 0 = never
      folder-grant).

    Opencode's checked ids arrive dirname-star shaped (``<dir>\\*``),
    so the stripped id already IS the folder; exact file paths fall
    back to their parent. Only ``external_directory`` is path-keyed —
    every other permission returns None (exact grant). The ask card
    renders this value (``scope_folder`` metadata) so the grant scope
    is stated honestly instead of per-file.
    """
    if permission != "external_directory" or not patterns:
        return None
    if project_dir is None:
        return None
    text = str(patterns[0]).replace("*", "").rstrip("\\/").strip()
    if not text:
        return None
    candidate = Path(text)
    try:
        folder = candidate if candidate.is_dir() else candidate.parent
        resolved = folder.resolve()
        root = Path(project_dir).resolve()
    except OSError:
        return None
    try:
        if not resolved.is_relative_to(root):
            return None
    except (OSError, ValueError):
        return None
    reason = guard_folder_grant(
        resolved,
        max_subfolders=max_subfolders,
        count_subfolders=count_subfolders,
    )
    if reason is not None:
        # Guarded: exact-path (fail closed), same refusal rules the
        # engine applies — one grant rule, two harnesses.
        return None
    return str(resolved)


# ---- endpoint-side resolution (wired in server.py) --------------------

# Memory-only once-folder grants: a human "allow once" blesses the
# asked folder for the issuing opencode session, so sibling files
# ride it without a second card (per-file once-entries re-ask every
# sibling — the complaint that motivated this). Keyed by opencode
# session id (per-specialist); a restart wipes the map; never
# persisted anywhere. Scoping note: the ferry path has no turn
# lifecycle (the plugin POSTs outside any turn boundary), so these
# are session-scoped — slightly wider than the engine's turn-scoped
# once-grants (cleared per /run). The distinction from "always" is
# still real: "always" is stored opencode-side (the binary owns it,
# potentially project-persistent); "once" lives only here and dies
# with the server process.
_ONCE_APPROVALS: dict[str, list[dict[str, str]]] = {}


def _folder_covers(folder: str, target: str) -> bool:
    """True when ``target`` is ``folder`` itself or descends from it
    (separator- and case-correct per platform — engine parity)."""
    f = os.path.normcase(os.path.normpath(folder))
    t = os.path.normcase(os.path.normpath(target))
    return bool(f and t) and (t == f or t.startswith(f + os.sep))


def record_once_approval(
    session_id: str,
    permission: str,
    patterns: list[str],
    folder_scope: str | None,
) -> None:
    """Remember one human "allow once" (folder rule, fail closed)."""
    entry: dict[str, str] = {"permission": permission}
    if folder_scope:
        entry["folder"] = folder_scope
    elif patterns:
        entry["pattern"] = patterns[0]
    else:
        return
    bucket = _ONCE_APPROVALS.setdefault(str(session_id), [])
    if entry not in bucket:
        bucket.append(entry)


def once_matches(
    session_id: str,
    permission: str,
    patterns: list[str],
) -> bool:
    """True when a remembered once-grant covers this ask (folder-prefix
    or exact match on the ask target, mirroring the engine's
    ``approvalMatches``)."""
    target = patterns[0] if patterns else ""
    if not target:
        return False
    for entry in _ONCE_APPROVALS.get(str(session_id), []):
        if entry.get("permission") != permission:
            continue
        folder = entry.get("folder")
        if folder and _folder_covers(folder, target):
            return True
        if entry.get("pattern") and entry["pattern"] == target:
            return True
    return False

async def resolve_hijack_request(
    payload: dict[str, Any],
    *,
    escalation_store: Any,
    project_manager: Any,
    config_manager: Any = None,
) -> dict[str, Any]:
    """Decide + execute the bridge answer for one ``permission.asked``.

    Returns ``{"response": "once"|"always"|"reject", "status": ...}``.
    The HTTP reply to the opencode serve happens HERE (the plugin
    only ferries the ask): the pinned wire
    ``POST {base_url}/session/{sid}/permissions/{rid}`` is fired by
    sweave once the scope decision (auto) or the human answer is in.

    Out-of-scope asks create a blocking human escalation (kind=
    permission, no timeout per the M1.11 ruling) under the
    delegation that owns the session (or ``session:{sid}`` when
    unknown), then await resolution forever.
    """
    import httpx

    from sweave.runtime.permission_watch import reply_permission_request

    session_id = str(payload.get("session_id") or "")
    request_id = str(payload.get("request_id") or "")
    permission = str(payload.get("permission") or "")
    patterns = [str(p) for p in (payload.get("patterns") or [])]
    command = str((payload.get("metadata") or {}).get("command", "") or "")
    if not session_id or not request_id:
        return {"status": "rejected", "reason": "missing ids"}
    rec = lookup_session(session_id) or {}
    base_url = str(rec.get("base_url") or "")
    if not base_url:
        # Session unregistered (spawn from outside the runtime): ask
        # the human anyway, reply is impossible without a serve.
        logger.warning(
            "permission_bridge: session %s not registered; asking human only",
            session_id,
        )
        state = {
            "delegation_id": f"session:{session_id}",
            "project": None,
            "roots": None,
        }
    else:
        state = {
            "delegation_id": str(rec.get("delegation_id") or f"session:{session_id}"),
            "project": None,
            "roots": None,
        }
        # Project record: the runner's worktree belongs to exactly one
        # project (root or one of its worktrees).
        worktree = Path(rec.get("worktree") or "")
        if project_manager is not None:
            try:
                for project in project_manager.list_projects():
                    pd = Path(project.path)
                    if worktree.resolve().is_relative_to(pd.resolve()):
                        state["project"] = project.name
                        state["roots"] = getattr(
                            project, "permission_roots", None
                        )
                        state["project_dir"] = str(pd)
                        break
            except Exception as e:  # noqa: BLE001
                logger.warning(
                    "permission_bridge: project resolve failed: %s", e
                )
    in_scope = scope_decision(
        patterns=patterns,
        project_dir=Path(state["project_dir"]) if state.get("project_dir") else None,
        permission_roots=state["roots"],
    )
    # The breadth limit for the guard (round-2 ruling): the project's
    # own effective config when a project was resolved AND a config
    # manager was wired; the shared default otherwise (tests, legacy
    # callers). Read per ask (fresh overlay read, two-file ruling);
    # any failure degrades to the default (fail closed, never a dead
    # ask).
    max_subfolders = None
    if config_manager is not None and state.get("project_dir"):
        try:
            max_subfolders = (
                config_manager.get_for_project(Path(state["project_dir"]))
                .permissions.max_subfolders_for_folder_grant
            )
        except Exception as e:  # noqa: BLE001 — default, never a dead ask
            logger.warning(
                "permission_bridge: breadth limit resolve failed (%s); "
                "using the shared default",
                e,
            )
            max_subfolders = None
    # The stall branch owns the reply when IT recorded first
    # (``created`` False below): only the creator posts. Defaults
    # True for the in-scope path, which creates no record but must
    # still fire its auto-allow reply.
    created = True
    if in_scope:
        response_value = "once"
        status = "auto_allowed"
    else:
        folder_scope = scope_folder_for(
            patterns,
            Path(state["project_dir"]) if state.get("project_dir") else None,
            permission,
            max_subfolders=max_subfolders,
        )
        summary = (
            f"opencode asks {permission} for {patterns}"
            + (f" (command: {command})" if command else "")
            + (
                f". 'Always allow' covers {folder_scope} and everything"
                f" under it; 'allow once' covers it for this session"
                if folder_scope
                else ". 'Allow once' covers this ask only"
            )
        )
        # Once-folder memory (see _ONCE_APPROVALS): a human "allow
        # once" earlier in this session blessed the folder, so sibling
        # files ride it with no second card. Checked BEFORE the slot
        # guard — a hit creates no record, so no slot conflict is
        # possible (a pending human question is left undisturbed).
        if once_matches(session_id, permission, patterns):
            if base_url:
                try:
                    async with httpx.AsyncClient(timeout=15.0) as client:
                        await reply_permission_request(
                            client, base_url, session_id, request_id, "once"
                        )
                except Exception as e:  # noqa: BLE001
                    logger.warning(
                        "permission_bridge: once-hit reply POST failed: %s", e
                    )
            return {
                "status": "auto_allowed_once",
                "response": "once",
                "delegation_id": state["delegation_id"],
            }
        # Slot guard (hygiene B4, kind-scoped in review): one record
        # per delegation. Refuse when the pending occupant is either
        # (a) NOT a permission ask — a human question / notice owns
        # its slot unconditionally (no-timeout questions can pend for
        # days by ruling; nothing auto-clears them), or (b) a
        # permission ask carrying a DIFFERENT requestID (a stranger's
        # live ask). A permission occupant WITHOUT any requestID is
        # a pre-ID-era corpse: no live waiter can own it (every
        # waiter since IDs existed keys on its own), so this ask may
        # reclaim the slot via create_or_reuse below. Same-requestID
        # reuses always flow through. Refusing fails this ask closed
        # (the serve-side ask times out on its own clock).
        try:
            occupying = await escalation_store.get(
                delegation_id=state["delegation_id"]
            )
        except Exception:
            occupying = None
        _occupant_id = (
            (occupying.get("metadata") or {}).get("requestID")
            if occupying
            else None
        )
        _occupant_kind = occupying.get("kind") if occupying else None
        if (
            occupying is not None
            and occupying.get("status") == "pending"
            and (
                _occupant_kind != "permission"
                or (_occupant_id is not None and _occupant_id != request_id)
            )
        ):
            logger.warning(
                "permission_bridge: slot occupied by %s (requestID %s); "
                "refusing to overwrite for %s",
                occupying.get("kind"),
                (occupying.get("metadata") or {}).get("requestID"),
                request_id,
            )
            return {
                "status": "error",
                "reason": "slot_occupied",
                "response": "reject",
            }
        # Atomic claim (incident 2026-09-11): the stall branch races
        # us on the same ask, and create() overwrites per
        # delegation_id — a double-ferried event must reuse, never
        # destroy the live record or double-post the reply.
        try:
            _, created = await escalation_store.create_or_reuse(
                delegation_id=state["delegation_id"],
                question=(
                    f"Permission required: {summary}. Answer 'allow once'"
                    f" / 'always allow' / 'deny' (or skip = deny)."
                ),
                options=["allow once", "always allow", "deny"],
                kind="permission",
                audience="human",
                timeout_seconds=None,
                metadata={
                    "requestID": request_id,
                    "sessionID": session_id,
                    "permission": permission,
                    "patterns": patterns,
                    "command": command,
                    "scope_folder": folder_scope,
                    "scope_once": "this session",
                },
                reuse_request_id=request_id,
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("permission_bridge: escalation create failed: %s", e)
            return {"status": "error", "reason": str(e)}
        # Review fix: bound the wait by ELAPSED time (5s), not by
        # consecutive-error count — a flapping store (error /
        # success-pending alternating) reset the old counter forever
        # and hung unbounded inside a fire-and-forget plugin POST.
        # Past the budget, fail closed LOUDLY as store_error
        # (distinguishable from a human deny) so forensics can tell
        # error-reject from human-reject.
        store_deadline = asyncio.get_running_loop().time() + 5.0
        while True:
            await asyncio.sleep(0.5)
            try:
                esc = (
                    await escalation_store.get(
                        delegation_id=state["delegation_id"]
                    )
                ) or {}
            except Exception:
                if asyncio.get_running_loop().time() >= store_deadline:
                    logger.warning(
                        "permission_bridge: escalation store unreadable "
                        "for ~5s on %s; failing closed",
                        state["delegation_id"],
                    )
                    esc = {}
                    break
                continue
            if esc.get("status") != "pending":
                break
        status = str(esc.get("status", ""))
        if not status:
            # Store-error exit above (esc == {}): fail closed, loudly.
            status = "store_error"
        if status == "answered":
            low = str(esc.get("response", "") or "").strip().lower()
            if "always" in low:
                response_value = "always"
            elif "deny" in low or "reject" in low or low == "no":
                response_value = "reject"
            else:
                response_value = "once"
                # Remember the once-grant (folder rule, fail closed)
                # so sibling files ride it without re-asking. Skips /
                # denies never record (fail closed).
                record_once_approval(
                    session_id, permission, patterns, folder_scope
                )
        else:
            response_value = "reject"
        # Ownership verify (hygiene B4): a NON-EMPTY record carrying
        # a DIFFERENT requestID must never be POSTed under our id —
        # that would steer a stranger's ask with their decision. The
        # store_error path (esc == {}) is exempt: there is no
        # stranger's decision to steal, and the POST target (serve
        # session + request id) comes from the plugin payload, not
        # the record — reject is our own fail-closed default. Records
        # without any requestID (legacy shapes) are unattributable
        # and pass through to the historical behavior.
        _answer_id = (esc.get("metadata") or {}).get("requestID") if esc else None
        if esc and _answer_id is not None and _answer_id != request_id:
            logger.warning(
                "permission_bridge: slot changed hands mid-wait "
                "(want %s, have %s); refusing to reply",
                request_id,
                (esc.get("metadata") or {}).get("requestID"),
            )
            return {
                "status": "error",
                "reason": "slot_changed",
                "response": "reject",
            }
    if base_url and created:
        # The stall branch owns the reply when it recorded first
        # (``created`` False): skip our POST or the same request id
        # is answered twice against the serve.
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                code = await reply_permission_request(
                    client, base_url, session_id, request_id, response_value
                )
            if code != 200:
                logger.warning(
                    "permission_bridge: reply POST rejected (HTTP %s)", code
                )
        except Exception as e:  # noqa: BLE001
            logger.warning("permission_bridge: reply POST failed: %s", e)
    return {
        "status": status,
        "response": response_value,
        "delegation_id": state["delegation_id"],
    }
