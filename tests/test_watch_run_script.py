"""``scripts/watch_run.py`` (HARNESS_HARDENING_PLAN Step W, part 3).

Question: does the watcher print each change worth acting on once,
and nothing on a poll where nothing changed?
Owner: the script's ``Watcher.step`` (a consumer of the watch route;
the measurements themselves are ``run_watch.fold_run``'s).
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

_PATH = Path(__file__).resolve().parents[1] / "scripts" / "watch_run.py"
_spec = importlib.util.spec_from_file_location("watch_run", _PATH)
watch_run = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(watch_run)


def _row(did="abcdef123456", **kw):
    base = {
        "delegation_id": did, "agent": "eng", "status": "running", "steps": 10,
        "input_tokens": 1_000_000, "cache_share": 0.8, "recent_cache_share": 0.8,
        "tool_calls": 10, "bash_calls": 5, "asks": 0, "pending": None,
        "top_command": None, "idle_seconds": 5, "wall_seconds": 600,
        "ceiling_asked": 0, "masked_failures": 0, "ended": None,
        "compactions": 0, "last_compaction": None,
    }
    base.update(kw)
    return base


def _snap(*rows):
    return {"delegations": list(rows)}


def test_first_snapshot_names_each_delegation_then_stays_quiet():
    w = watch_run.Watcher()
    first = w.step(_snap(_row()))
    assert first == ["new: 123456 eng running"]
    assert w.step(_snap(_row(steps=11))) == []


def test_status_change_and_end_print_once():
    w = watch_run.Watcher()
    w.step(_snap(_row()))
    lines = w.step(_snap(_row(status="review", ended="review")))
    assert lines == ["status: 123456 eng running -> review"]
    assert w.step(_snap(_row(status="review", ended="review"))) == []


def test_new_pending_question_prints_with_its_text():
    w = watch_run.Watcher()
    w.step(_snap(_row()))
    q = {"kind": "permission", "question": "Engine asks external_directory for C:\\Temp\\x"}
    lines = w.step(_snap(_row(pending=q, asks=1)))
    assert lines == ["ask: 123456 eng permission: Engine asks external_directory for C:\\Temp\\x"]
    assert w.step(_snap(_row(pending=q, asks=1))) == []


def test_stall_fires_once_and_rearms_after_activity():
    w = watch_run.Watcher(stall_seconds=300)
    w.step(_snap(_row()))
    assert w.step(_snap(_row(idle_seconds=301))) == ["stall: 123456 eng idle 301s (last 10 steps)"]
    assert w.step(_snap(_row(idle_seconds=400))) == []
    w.step(_snap(_row(idle_seconds=3)))
    assert w.step(_snap(_row(idle_seconds=305))) != []


def test_a_waiting_question_is_not_a_stall():
    w = watch_run.Watcher(stall_seconds=300)
    q = {"kind": "permission", "question": "q"}
    w.step(_snap(_row(pending=q)))
    assert w.step(_snap(_row(pending=q, idle_seconds=900))) == []


def test_cache_drop_fires_once_after_the_window_fills():
    w = watch_run.Watcher()
    w.step(_snap(_row(steps=5, recent_cache_share=0.1)))
    assert w.step(_snap(_row(steps=19, recent_cache_share=0.1))) == []
    lines = w.step(_snap(_row(steps=25, recent_cache_share=0.1)))
    assert lines == ["cache: 123456 eng last-20 cache share 10% (whole run 80%)"]
    assert w.step(_snap(_row(steps=26, recent_cache_share=0.1))) == []


def test_repeated_command_fires_at_each_threshold():
    w = watch_run.Watcher(repeat=5)
    w.step(_snap(_row()))
    cmd = {"command": "timeout 60 node --test x", "count": 5}
    assert w.step(_snap(_row(top_command=cmd))) == [
        "repeat: 123456 eng ran 5x: timeout 60 node --test x"
    ]
    assert w.step(_snap(_row(top_command={**cmd, "count": 7}))) == []
    assert w.step(_snap(_row(top_command={**cmd, "count": 10}))) != []


def test_ceiling_question_is_named():
    w = watch_run.Watcher()
    w.step(_snap(_row()))
    assert w.step(_snap(_row(ceiling_asked=1))) == ["ceiling: 123456 eng asked keep/stop"]


def test_measurement_row_matches_the_plan_table():
    row = _row(steps=192, input_tokens=14_023_817, cache_share=0.015, wall_seconds=6756,
               tool_calls=192, bash_calls=112, asks=2, status="review", ended="review",
               compactions=3)
    assert watch_run.measurement_row(row) == (
        "| | eng | 192 | 14.02M | 2% | 1h52 | 192 | 112 | 3 | 2 | review |"
    )


def test_measurement_row_without_compactions_key_still_works():
    """Old rows (pre-additive key) render 0 — the column never crashes."""
    row = _row(steps=1, input_tokens=100, status="review", ended="review")
    del row["compactions"]
    assert watch_run.measurement_row(row).split("|")[9].strip() == "0"


def test_all_ended_is_detected():
    assert watch_run.all_ended(_snap(_row(ended="done"), _row("b" * 12, ended="review")))
    assert not watch_run.all_ended(_snap(_row(ended="done"), _row("b" * 12)))
    assert not watch_run.all_ended(_snap())


def test_a_parent_waiting_on_a_joined_child_is_not_a_stall():
    w = watch_run.Watcher(stall_seconds=300)
    w.step(_snap(_row(open_tool="defer")))
    assert w.step(_snap(_row(open_tool="defer", idle_seconds=900))) == []
    w2 = watch_run.Watcher(stall_seconds=300)
    w2.step(_snap(_row(open_tool="bash")))
    assert w2.step(_snap(_row(open_tool="bash", idle_seconds=900))) != []


def test_stall_line_names_the_open_bash_command():
    """A4 small fix: a long legitimate test run must read as one — the
    stall line names the call in flight (tool + command), on one line,
    printed once with rearm as today."""
    w = watch_run.Watcher(stall_seconds=300)
    w.step(_snap(_row(open_tool="bash", open_detail="pytest -q tests/x")))
    lines = w.step(_snap(_row(open_tool="bash", open_detail="pytest -q tests/x",
                              idle_seconds=301)))
    assert lines == [
        "stall: 123456 eng idle 301s (last 10 steps, in: bash `pytest -q tests/x`)"
    ]
    assert w.step(_snap(_row(open_tool="bash", open_detail="pytest -q tests/x",
                             idle_seconds=400))) == []


def test_stall_line_names_a_detail_less_open_tool():
    """An open tool with no detail (non-bash) still names the tool."""
    w = watch_run.Watcher(stall_seconds=300)
    w.step(_snap(_row(open_tool="read")))
    lines = w.step(_snap(_row(open_tool="read", idle_seconds=301)))
    assert lines == ["stall: 123456 eng idle 301s (last 10 steps, in: read)"]


def test_stall_without_an_open_call_keeps_todays_shape():
    """open_tool None: the line is exactly what it was before."""
    w = watch_run.Watcher(stall_seconds=300)
    w.step(_snap(_row()))
    assert w.step(_snap(_row(idle_seconds=301))) == [
        "stall: 123456 eng idle 301s (last 10 steps)"
    ]


def test_compaction_increase_prints_once_per_increase():
    """Each new compaction prints one line with the LAST compaction's
    covered count (and flags a fallback summary); same count is quiet."""
    w = watch_run.Watcher()
    w.step(_snap(_row()))
    lines = w.step(_snap(_row(compactions=1,
                              last_compaction={"covered": 180, "fallback": False})))
    assert lines == ["compact: 123456 eng compaction #1 (covered 180 messages)"]
    assert w.step(_snap(_row(compactions=1,
                             last_compaction={"covered": 180, "fallback": False}))) == []
    lines = w.step(_snap(_row(compactions=2,
                              last_compaction={"covered": 260, "fallback": True})))
    assert lines == [
        "compact: 123456 eng compaction #2 (covered 260 messages) (fallback summary)"
    ]
