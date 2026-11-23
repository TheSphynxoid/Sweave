"""Watch a Sweave run and print only what needs attention.

HARNESS_HARDENING_PLAN Step W, part 3: the operator's watcher. It polls
``GET /api/stats/watch`` (the measurements are
``sweave.stats.run_watch.fold_run``'s; this script only decides what is
worth a line) and prints one line per change worth acting on:

  new / status   a delegation appears or changes status
  ask            a question or permission ask is waiting on a human
  stall          a running delegation has been silent past --stall
                 (a waiting question is not a stall); names the open
                 call — "in: bash `pytest -q ...`" — when one is
                 in flight, so a long test run reads as one
  cache          the last-20-step cache share fell under --cache-floor
  repeat         the same bash command ran --repeat, 2x, 4x... times
  loop           the engine's repeated-command detector asked
                 keep/stop (A4), and its answer
  ceiling        the ceiling keep/stop question was filed
  compact        the engine compacted history (per increase; names the
                 covered message count, flags a fallback summary)

When every delegation has ended it prints the Measurement rows for
``docs/HARNESS_HARDENING_PLAN.md`` and exits 0. Each line is flushed,
so a Monitor can run it directly:

  python scripts/watch_run.py --session <id> --base http://127.0.0.1:8100 \\
      --home C:/Users/me/sweave-dogfood/home

No dependencies beyond the standard library.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

#: Tools whose call blocks on someone else (a child, a human); an
#: open call of one of these means "waiting", not "stalled".
WAITING_TOOLS = frozenset({"defer", "ask_human", "hand_off"})


def _short(did: str) -> str:
    return (did or "?")[-6:]


def _pct(share: float | None) -> str:
    return "—" if share is None else f"{share * 100:.0f}%"


def _duration(seconds: int | None) -> str:
    if not seconds:
        return "—"
    h, rem = divmod(int(seconds), 3600)
    return f"{h}h{rem // 60:02d}" if h else f"{rem // 60} min"


def measurement_row(row: dict[str, Any]) -> str:
    """One row of the plan's Measurement table (the run column blank).

    Columns (plan order): Delegation | Steps | Input tokens | Cache
    read | Wall time | Tool calls | `bash` | Compactions | Asks |
    Ended — per-model work grouped before the human-facing asks.
    """
    return (
        f"| | {row.get('agent')} | {row.get('steps', 0)} | "
        f"{row.get('input_tokens', 0) / 1e6:.2f}M | {_pct(row.get('cache_share'))} | "
        f"{_duration(row.get('wall_seconds'))} | {row.get('tool_calls', 0)} | "
        f"{row.get('bash_calls', 0)} | {row.get('compactions', 0)} | "
        f"{row.get('asks', 0)} | {row.get('ended') or row.get('status')} |"
    )


def _in_clause(row: dict[str, Any]) -> str:
    """The "in: <tool> `<command>`" clause naming the open call.

    A4 small fix: a stall during a long legitimate test run must read
    as one — the stall line names what the agent is stuck in (inside
    its parentheses). The command appears only when the fold carries
    one (bash); the waiting-tool skip above means an open
    defer/ask_human/hand_off never reaches this text.
    """
    tool = row.get("open_tool")
    if not tool:
        return ""
    detail = row.get("open_detail")
    return f", in: {tool} `{detail}`" if detail else f", in: {tool}"


def all_ended(snapshot: dict[str, Any]) -> bool:
    rows = snapshot.get("delegations") or []
    return bool(rows) and all(r.get("ended") for r in rows)


class Watcher:
    """Turns successive snapshots into change lines (each printed once)."""

    def __init__(
        self,
        *,
        stall_seconds: int = 300,
        cache_floor: float = 0.5,
        window: int = 20,
        repeat: int = 5,
    ) -> None:
        self.stall_seconds = stall_seconds
        self.cache_floor = cache_floor
        self.window = window
        self.repeat = repeat
        self._seen: dict[str, dict[str, Any]] = {}

    def step(self, snapshot: dict[str, Any]) -> list[str]:
        lines: list[str] = []
        for row in snapshot.get("delegations") or []:
            did = str(row.get("delegation_id") or "")
            who = f"{_short(did)} {row.get('agent')}"
            prev = self._seen.get(did)
            mem = prev["_mem"] if prev else {
                "stalled": False, "cache_low": False, "repeat_at": 0, "ask": None,
            }
            status = row.get("status")
            if prev is None:
                lines.append(f"new: {who} {status}")
            elif prev.get("status") != status:
                lines.append(f"status: {who} {prev.get('status')} -> {status}")

            pending = row.get("pending")
            ask_key = json.dumps(pending, sort_keys=True) if pending else None
            if ask_key and ask_key != mem["ask"]:
                q = " ".join(str(pending.get("question") or "").split())[:200]
                lines.append(f"ask: {who} {pending.get('kind')}: {q}")
            mem["ask"] = ask_key

            live = not row.get("ended")
            idle = row.get("idle_seconds")
            # Waiting on a joined child or a human answer is not a stall
            # (B2 run, 2026-11-23: the first live false positive).
            waiting = row.get("open_tool") in WAITING_TOOLS
            if (
                live and not pending and not waiting
                and isinstance(idle, int) and idle >= self.stall_seconds
            ):
                if not mem["stalled"]:
                    steps_txt = f"last {row.get('steps', 0)} steps"
                    lines.append(f"stall: {who} idle {idle}s ({steps_txt}{_in_clause(row)})")
                    mem["stalled"] = True
            elif isinstance(idle, int) and idle < self.stall_seconds:
                mem["stalled"] = False

            recent = row.get("recent_cache_share")
            if live and row.get("steps", 0) >= self.window and recent is not None:
                if recent < self.cache_floor and not mem["cache_low"]:
                    lines.append(
                        f"cache: {who} last-{self.window} cache share {_pct(recent)} "
                        f"(whole run {_pct(row.get('cache_share'))})"
                    )
                    mem["cache_low"] = True
                elif recent >= self.cache_floor + 0.1:
                    mem["cache_low"] = False

            top = row.get("top_command") or {}
            count = int(top.get("count") or 0)
            threshold = max(self.repeat, mem["repeat_at"] * 2) if mem["repeat_at"] else self.repeat
            if count >= threshold:
                cmd = " ".join(str(top.get("command") or "").split())[:160]
                lines.append(f"repeat: {who} ran {count}x: {cmd}")
                mem["repeat_at"] = count

            if prev is not None and row.get("ceiling_asked", 0) > prev.get("ceiling_asked", 0):
                lines.append(f"ceiling: {who} asked keep/stop")

            # A4: the engine's own repeated-command detector asked (and
            # what the human answered). New counts print once.
            if prev is not None and row.get("repeat_command_asked", 0) > prev.get(
                "repeat_command_asked", 0
            ):
                last = row.get("last_repeat") or {}
                cmd_txt = " ".join(str(last.get("command") or "").split())[:160]
                lines.append(
                    f"loop: {who} same command {last.get('count')}x "
                    f"({last.get('outcome')}) — asked keep/stop: {cmd_txt}"
                )
            if prev is not None and row.get("repeat_command_answered", 0) > prev.get(
                "repeat_command_answered", 0
            ):
                lines.append(f"loop: {who} repeat answer recorded")

            # A4 small fix: history compactions are visible. One line
            # per increase (like ceiling/loop), naming the LAST
            # compaction's covered count — so "steps stopped moving but
            # the run kept going" has an answer.
            if prev is not None and row.get("compactions", 0) > prev.get("compactions", 0):
                last = row.get("last_compaction") or {}
                covered = last.get("covered")
                fallback = " (fallback summary)" if last.get("fallback") else ""
                covered_txt = f" (covered {covered} messages)" if covered else ""
                lines.append(f"compact: {who} compaction #{row.get('compactions', 0)}{covered_txt}{fallback}")

            self._seen[did] = {**row, "_mem": mem}
        return lines


def _fetch(base: str, token: str, params: dict[str, str]) -> dict[str, Any]:
    url = f"{base.rstrip('/')}/api/stats/watch?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"X-Sweave-MCP-Token": token})
    with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 — operator URL
        return json.loads(resp.read().decode("utf-8"))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    target = ap.add_mutually_exclusive_group(required=True)
    target.add_argument("--session", help="chat session id (watches its whole tree)")
    target.add_argument("--delegation", help="one delegation id")
    ap.add_argument("--base", default="http://127.0.0.1:8088")
    ap.add_argument("--home", default=str(Path.home()),
                    help="home folder holding .sweave/mcp_token (the server's home)")
    ap.add_argument("--interval", type=float, default=20.0)
    ap.add_argument("--stall", type=int, default=300)
    ap.add_argument("--cache-floor", type=float, default=0.5)
    ap.add_argument("--repeat", type=int, default=5)
    ap.add_argument("--once", action="store_true", help="print one snapshot's lines and exit")
    args = ap.parse_args(argv)

    token = (Path(args.home) / ".sweave" / "mcp_token").read_text(encoding="utf-8").strip()
    params = {"session_id": args.session} if args.session else {"delegation_id": args.delegation}
    watcher = Watcher(stall_seconds=args.stall, cache_floor=args.cache_floor, repeat=args.repeat)
    failures = 0
    while True:
        try:
            snap = _fetch(args.base, token, params)
            failures = 0
        except (urllib.error.URLError, OSError, ValueError) as e:
            failures += 1
            if failures in (1, 5, 20):
                print(f"watch: fetch failed ({failures}x): {e}", flush=True)
            time.sleep(args.interval)
            continue
        for line in watcher.step(snap):
            print(line, flush=True)
        if args.once:
            return 0
        if all_ended(snap):
            print("ended: all delegations settled; Measurement rows:", flush=True)
            for row in snap.get("delegations") or []:
                print(measurement_row(row), flush=True)
            return 0
        time.sleep(args.interval)


if __name__ == "__main__":
    sys.exit(main())
