"""Turn attribution: which paths the agent believes it changed (Step 2).

The PRIMARY source, per the plan's §Attribution -- more precise than a
watcher, because it names both the tool and the path, and it cannot miss an
agent write because it *is* the thing doing the writing. For agent writes a
watcher is redundant, and ruling 3c settled the watcher off.

What this is NOT, and the distinction is the whole point of Step 2: this is
**attribution**, a belief. It is not detection. A ``bash`` call carries a
command and no path, so every path a turn touches through bash is MISSED here
-- measured, not assumed: of 4 changed paths in the Step 0 probe, the tool
stream named 2. The authority for "what actually changed" is the
reconciliation diff over two recorded trees
(:meth:`sweave.workspace.changes.ChangeLog.reconcile`), which needs no trust
in this event stream at all.

So the two are complementary and must not be conflated (AGENTS.md's A2):

* ``attributed_paths`` -- what we believe WE touched. Useful for "which tool
  did what", for the permission comparison, and for the Step 5 projection.
* the tree diff -- what actually changed. Authoritative, and the only thing
  an undo may rely on.

Three decisions worth stating, because each has a wrong answer:

- **Only write-capable tools attribute.** ``read``/``grep``/``glob`` name
  paths they did not change; counting them would inflate the set with paths
  that appear in the diff for unrelated reasons and make the attributed-vs-
  actual comparison useless. ``bash`` has no path at all and is counted as a
  known blind spot rather than guessed at.
- **An unresolvable path is COUNTED, not kept** (ruling 3e). A ``write`` whose
  ``filePath`` resolves outside the worktree contributes to
  ``unresolved`` and never to ``paths``, so ``paths`` stays a set of paths
  that exist relative to the tree the diff is taken over. Silently keeping
  the raw string is how a ledger ends up naming something that is not there.
- **A tool that errored still attributes.** It ran, and it may have written
  before failing. Only ``pending`` is excluded, since nothing has happened
  yet.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

#: Tools that CAN change the filesystem. Includes ``bash``, which is the
#: whole point: a bash call writes wherever it likes and reports no path, so
#: it is the measured blind spot reconciliation exists to cover. It must
#: therefore reach the pathless-write counter, or that counter reads zero on
#: every ordinary turn while the turn quietly changed files.
WRITE_TOOLS: frozenset[str] = frozenset({
    "write", "edit", "patch", "multiedit", "multifileedit", "apply_patch",
    "bash",
})

#: The subset of :data:`WRITE_TOOLS` that names the path it wrote. Only these
#: can contribute to ``paths``; ``bash`` contributes to ``pathless_writes``
#: instead. Kept separate so "can write" and "says what it wrote" are not
#: conflated -- they are different facts and Step 0 measured the gap between
#: them.
PATH_BEARING_WRITE_TOOLS: frozenset[str] = WRITE_TOOLS - {"bash"}

#: Tools that cannot change anything, listed so the omission is a decision on
#: record rather than an absence. A path from one of these describes a read.
NON_ATTRIBUTING_TOOLS: frozenset[str] = frozenset({
    "read", "glob", "grep", "git", "todo",
    "defer", "list_specialists", "ask_human", "escalate",
})

# Input keys that may carry a written path, in priority order.
_PATH_KEYS: tuple[str, ...] = ("filePath", "file_path", "path", "file")


@dataclass
class Attribution:
    """One turn's belief about what it changed."""

    #: Resolved, worktree-relative POSIX paths. Always real paths.
    paths: set[str] = field(default_factory=set)
    #: Path-bearing events whose path did not resolve inside the worktree.
    unresolved: int = 0
    #: tool name -> the paths it claimed. Step 5's "which tool" dimension;
    #: the file set is faithful, the tool attribution is exactly as precise as
    #: the event stream, and no more.
    by_tool: dict[str, set[str]] = field(default_factory=dict)
    #: Write-capable calls that named no path (bash, or a malformed event).
    #: Non-zero is the visible form of the blind spot.
    pathless_writes: int = 0

    def as_record_fields(self) -> dict[str, Any]:
        """The shape :class:`~sweave.workspace.changes.SessionChange` stores."""
        return {
            "attributed_paths": sorted(self.paths),
            "attributed_unresolved": self.unresolved,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "paths": sorted(self.paths),
            "unresolved": self.unresolved,
            "by_tool": {k: sorted(v) for k, v in sorted(self.by_tool.items())},
            "pathless_writes": self.pathless_writes,
        }


class TurnAttributor:
    """Collects one turn's tool events into an :class:`Attribution`.

    Fed from the same ``on_tool`` chain that builds the chat tool rows, so
    there is exactly one reader of the harness event stream and no second
    place where a tool's path could be parsed differently.
    """

    def __init__(self, worktree: Path | str) -> None:
        self.worktree = Path(worktree).resolve()
        self.paths: set[str] = set()
        self.unresolved = 0
        self.by_tool: dict[str, set[str]] = {}
        self.pathless_writes = 0

    # -- path resolution ------------------------------------------------

    def _resolve(self, raw: Any) -> str | None:
        """A worktree-relative POSIX path, or None if it is not ours.

        Absolute paths are accepted when they land inside the worktree --
        opencode and the native engine both emit those. Relative paths are
        taken against the worktree, which is the turn's cwd in Direct mode.
        Anything landing outside is not this tree's business and is counted
        as unresolved rather than recorded.
        """
        if not isinstance(raw, str) or not raw.strip():
            return None
        candidate = Path(raw.strip())
        if not candidate.is_absolute():
            candidate = self.worktree / candidate
        try:
            resolved = candidate.resolve()
        except (OSError, RuntimeError):
            return None
        try:
            return resolved.relative_to(self.worktree).as_posix()
        except ValueError:
            return None

    def _extract_paths(self, tool_input: Any) -> list[str]:
        """Every path-bearing string under the known input keys.

        Recurses because harnesses disagree on shape: a flat
        ``{"filePath": "x"}``, a list under ``files``, or a list of dicts under
        ``patches`` all occur. The leaf case is the one that matters most and
        the easiest to get wrong -- a string leaf is a PATH, not a container
        to keep descending into, and treating it as a container yields
        nothing at all while looking like it worked.
        """
        if isinstance(tool_input, str):
            return [tool_input] if tool_input.strip() else []
        if isinstance(tool_input, list | tuple):
            out: list[str] = []
            for item in tool_input:
                out.extend(self._extract_paths(item))
            return out
        if not isinstance(tool_input, dict):
            return []
        out = []
        for key in _PATH_KEYS:
            if key in tool_input:
                out.extend(self._extract_paths(tool_input[key]))
        return out

    @staticmethod
    def _read_input(event: dict[str, Any]) -> tuple[str, str, Any]:
        """``(tool, status, input)`` from either wire shape.

        The harnesses differ: opencode v2 parts nest everything under
        ``state``, the engine SSE flattens it. ``compact_tool_record`` copes
        with both, and so must this, or attribution silently reads an empty
        input on one harness and works on the other -- which is exactly the
        bug class the plan's reconciliation authority exists to catch.
        """
        raw_state = event.get("state") if isinstance(event.get("state"), dict) else {}
        tool = str(event.get("tool") or raw_state.get("tool") or "tool").strip().lower()
        status = str(
            event.get("status") or raw_state.get("status") or "unknown"
        ).strip().lower()
        tool_input = event.get("input")
        if tool_input is None:
            tool_input = raw_state.get("input", {})
        return tool, status, tool_input

    # -- collection -----------------------------------------------------

    def observe(self, event: Any) -> None:
        """Record one ``on_tool`` event. Never raises.

        Hot-path: this is called for every tool transition of every turn, so
        garbage in must not become a failed turn.
        """
        try:
            if not isinstance(event, dict):
                return
            tool, status, tool_input = self._read_input(event)
            if tool not in WRITE_TOOLS:
                return
            if status == "pending":
                return
            raws = self._extract_paths(tool_input)
            if not raws:
                # A write-capable call that named no path: bash, or a
                # malformed event. Counted, because a turn whose writes are
                # invisible is the case a reader of this record needs to see,
                # and a counter that ignored bash would read zero on every
                # ordinary turn.
                self.pathless_writes += 1
                return
            for raw in raws:
                resolved = self._resolve(raw)
                if resolved is None:
                    self.unresolved += 1
                    continue
                self.paths.add(resolved)
                self.by_tool.setdefault(tool, set()).add(resolved)
        except Exception:  # noqa: BLE001 - never fail a turn over attribution
            return

    def result(self) -> Attribution:
        return Attribution(
            paths=set(self.paths),
            unresolved=self.unresolved,
            by_tool={k: set(v) for k, v in self.by_tool.items()},
            pathless_writes=self.pathless_writes,
        )
