"""Live run observation (HARNESS_HARDENING_PLAN Step W).

Question: what is a running delegation doing and costing right now?
Owner: ``sweave.stats.run_watch.fold_run`` (a pure fold over the
trace, which ``TraceLog`` alone writes). The session projector only
reads ``tokens_used``, written once at the END of a turn, so a running
specialist showed nothing; the per-step data is in ``step.boundary``.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

from sweave.stats.run_watch import build_watch, fold_run

T0 = datetime(2026, 11, 23, 4, 0, 0)


def _ts(seconds: float) -> str:
    return (T0 + timedelta(seconds=seconds)).isoformat()


def _boundary(sec, inp, read, ctx=None):
    tokens = {"input": inp, "output": 10, "reasoning": 0, "cache": {"read": read, "write": 0}}
    if ctx is not None:
        tokens["context_input"] = ctx
    return {"ts": _ts(sec), "event": "step.boundary", "reason": "tool", "tokens": tokens}


def _bash(sec, command, *, failed=False, output="ok"):
    started = {"ts": _ts(sec), "event": "tool.started", "tool": "bash",
               "state": {"status": "pending", "input": {"command": command}}}
    if failed:
        done = {"ts": _ts(sec + 1), "event": "tool.failed", "tool": "bash",
                "state": {"status": "error", "input": {"command": command},
                          "error": "bash: exit 1: boom"}}
    else:
        done = {"ts": _ts(sec + 1), "event": "tool.completed", "tool": "bash",
                "state": {"status": "completed", "input": {"command": command},
                          "output": output}}
    return [started, done]


def _running_trace():
    ev = [
        {"ts": _ts(0), "event": "status_changed", "status": "running", "agent": "eng"},
        {"ts": _ts(0.5), "event": "model_used",
         "model_wire": "opencode-go/glm-5.3-flash+max"},
    ]
    ev += _bash(1, "pytest -q")
    ev.append(_boundary(2, 1000, 900))
    ev += _bash(3, "pytest -q", failed=True)
    ev.append(_boundary(4, 2000, 100, ctx=2000))
    ev += _bash(5, "timeout 60 node --test x | tail",
                output="ok\n[pipeline stages exited: 124 0 — stage 1 timed out; ...]")
    ev.append(_boundary(6, 3000, 0))
    ev.append({"ts": _ts(7), "event": "tool.started", "tool": "read",
               "state": {"status": "pending", "input": {"filePath": "a.py"}}})
    ev.append({"ts": _ts(8), "event": "permission.asked", "permission": "external_directory",
               "patterns": ["C:\\Temp\\x.txt"], "tool": "write"})
    return ev


def test_running_delegation_shows_live_numbers_without_tokens_used():
    out = fold_run(_running_trace(), now=T0 + timedelta(seconds=68))
    assert out["status"] == "running"
    assert out["steps"] == 3
    assert out["input_tokens"] == 6000
    assert out["cache_read"] == 1000
    assert out["cache_share"] == round(1000 / 6000, 3)
    assert out["context_peak"] == 3000  # max(per-step input, context_input)
    assert out["tool_calls"] == 4
    assert out["bash_calls"] == 3
    assert out["bash_failures"] == 1
    assert out["masked_failures"] == 1  # the A1 stage annotation
    assert out["asks"] == 1
    assert out["last_event"] == "permission.asked"
    assert out["idle_seconds"] == 60
    assert out["top_command"] == {"command": "pytest -q", "count": 2}
    assert out["model"] == "opencode-go/glm-5.3-flash+max"
    assert out["ended"] is None


def test_recent_cache_share_reads_only_the_last_window():
    ev = [_boundary(i, 1000, 1000) for i in range(30)]
    ev += [_boundary(30 + i, 1000, 0) for i in range(20)]
    out = fold_run(ev, recent=20)
    assert out["recent_cache_share"] == 0.0
    assert out["cache_share"] == round(30000 / 50000, 3)


def test_trip_boundary_totals_are_not_double_counted():
    ev = [_boundary(0, 100, 50), _boundary(1, 100, 50)]
    ev.append({"ts": _ts(2), "event": "step.boundary", "reason": "max_steps",
               "tokens": {"input": 200, "output": 20, "reasoning": 0,
                          "cache": {"read": 100, "write": 0}},
               "handoff": {"iterations": 2, "toolCalls": 0}})
    out = fold_run(ev)
    assert out["steps"] == 2
    assert out["input_tokens"] == 200
    assert out["tripped"] == "max_steps"


def test_finished_turn_falls_back_to_tokens_used_when_no_boundaries():
    ev = [{"ts": _ts(0), "event": "tokens_used", "input": 500, "output": 5,
           "cache_read": 250, "context_input": 400}]
    out = fold_run(ev)
    assert out["input_tokens"] == 500
    assert out["cache_share"] == 0.5
    assert out["context_peak"] == 400


def test_record_wins_for_status_and_end_and_limit_gives_pct():
    rec = SimpleNamespace(delegation_id="d1", agent="eng", status="failed",
                          error="[chat error: max_steps: ...]", model="", kind="task",
                          parent_session_id=None, parent_task_id=None)
    out = fold_run(_running_trace(), record=rec, context_limit=10000,
                   pending={"status": "pending", "kind": "permission", "question": "Engine asks..."})
    assert out["delegation_id"] == "d1"
    assert out["status"] == "failed"
    assert out["ended"] == "[chat error: max_steps: ...]"
    assert out["context_pct"] == 0.3
    assert out["pending"] == {"kind": "permission", "question": "Engine asks..."}


def test_empty_trace_degrades_to_zeros():
    out = fold_run([])
    assert out["steps"] == 0 and out["cache_share"] is None and out["idle_seconds"] is None


def test_build_watch_scopes_to_the_session_tree():
    chat = SimpleNamespace(delegation_id="chat-1", agent="orchestrator", status="done",
                           error=None, model="m", kind="chat", parent_session_id="s1",
                           parent_task_id=None, created_at=T0)
    child = SimpleNamespace(delegation_id="c1", agent="eng", status="running", error=None,
                            model="m", kind="task", parent_session_id=None,
                            parent_task_id="chat-1", created_at=T0 + timedelta(seconds=1))
    other = SimpleNamespace(delegation_id="x", agent="eng", status="done", error=None,
                            model="m", kind="task", parent_session_id="s2",
                            parent_task_id=None, created_at=T0)
    traces = {"c1": _running_trace()}
    out = build_watch(
        [chat, child, other], session_id="s1",
        trace_reader=lambda d: traces.get(d, []),
        meta_reader=lambda m: {"opencode-go/glm-5.3-flash": {"limit": {"context": 1000000}}},
        pending_reader=lambda d: None,
        now=T0 + timedelta(seconds=10),
    )
    ids = [d["delegation_id"] for d in out["delegations"]]
    assert ids == ["chat-1", "c1"]
    c1 = out["delegations"][1]
    assert c1["context_limit"] == 1000000
    assert c1["steps"] == 3


def test_an_open_tool_call_is_named():
    """A parent inside a joined ``defer`` (or ``ask_human``) is waiting,
    not stalled: the fold names the open call so the watcher can tell."""
    ev = [
        {"ts": _ts(0), "event": "tool.started", "tool": "defer", "callID": "c1",
         "state": {"status": "pending", "input": {"target": "eng"}}},
    ]
    assert fold_run(ev)["open_tool"] == "defer"
    ev.append({"ts": _ts(5), "event": "tool.completed", "tool": "defer", "callID": "c1",
               "state": {"status": "completed", "output": "done: x"}})
    assert fold_run(ev)["open_tool"] is None


def test_a_batched_question_is_named_by_its_first_entry():
    pend = {"status": "pending", "kind": "question", "question": "",
            "questions": [{"question": "Which way?", "options": ["a", "b"]},
                          {"question": "And this?"}]}
    out = fold_run([], pending=pend)
    assert out["pending"]["question"] == "Which way? (+1 more)"


# -- Compactions and open_detail (A4 small fixes, 2026-11-23) ----------


def _compaction(sec, covered=180, *, fallback=False, inp=5000, cache=0):
    """The engine's compaction boundary (sweave-engine/src/loop.js):
    a step.boundary with reason "compaction", a tokens payload that
    belongs to the SUMMARY call, and a compaction object."""
    return {
        "ts": _ts(sec), "event": "step.boundary", "reason": "compaction",
        "tokens": {"input": inp, "output": 300, "reasoning": 0,
                   "cache": {"read": cache, "write": 0}},
        "compaction": {"coveredMessages": covered, "filesRead": 4,
                       "filesChanged": 1, "fallback": fallback},
    }


def test_a_compaction_boundary_is_counted_and_excluded_from_steps():
    """A compaction boundary is not a model step, but its summary call is
    billed: excluded from steps and the recent-cache window, counted
    into the run's input/cache totals (the Measurement row is cost)."""
    ev = [_boundary(0, 1000, 900), _compaction(1, cache=4000), _boundary(2, 2000, 100)]
    out = fold_run(ev)
    assert out["steps"] == 2  # the compaction is not a step
    assert out["input_tokens"] == 8000  # 1000 + 2000 + the summary call's 5000
    assert out["cache_read"] == 5000  # 900 + 100 + 4000
    assert out["recent_cache_share"] == 0.333  # steps only: 1000 / 3000
    assert out["compactions"] == 1
    assert out["last_compaction"] == {"covered": 180, "fallback": False}
    assert isinstance(out["last_compaction"]["covered"], int)  # renders "180", not "180.0"


def test_compaction_fallback_is_surfaced():
    """A summary call that fell back (engine sets comp.fallback) is
    visible in last_compaction — a fallback summary is lossy."""
    ev = [_compaction(0, covered=90, fallback=True)]
    out = fold_run(ev)
    assert out["compactions"] == 1
    assert out["steps"] == 0 and out["input_tokens"] == 5000
    assert out["last_compaction"] == {"covered": 90, "fallback": True}


def test_open_bash_call_carries_its_command():
    """The stall line must name what the agent is stuck IN: an open
    bash call carries the shortened command; other tools carry None;
    completion clears both."""
    long_cmd = "pytest -q tests/  " + "-x  " * 80 + "  \n  tail more"
    ev = [{"ts": _ts(0), "event": "tool.started", "tool": "bash", "callID": "c1",
           "state": {"status": "pending", "input": {"command": long_cmd}}}]
    out = fold_run(ev)
    assert out["open_tool"] == "bash"
    detail = out["open_detail"]
    assert detail.startswith("pytest -q tests/ -x")
    assert len(detail) <= 120 and "\n" not in detail and "  " not in detail
    ev.append({"ts": _ts(5), "event": "tool.completed", "tool": "bash", "callID": "c1",
               "state": {"status": "completed", "output": "ok"}})
    cleared = fold_run(ev)
    assert cleared["open_tool"] is None and cleared["open_detail"] is None


def test_open_non_bash_call_has_no_detail():
    """A non-bash open call names the tool; open_detail stays None."""
    ev = [{"ts": _ts(0), "event": "tool.started", "tool": "read", "callID": "c2",
           "state": {"status": "pending", "input": {"filePath": "a.py"}}}]
    out = fold_run(ev)
    assert out["open_tool"] == "read"
    assert out["open_detail"] is None


def test_open_detail_tracks_the_same_call_open_tool_names():
    """Two calls in flight: the detail belongs to the LAST one started
    (the same selection open_tool uses) — a finished older call must
    not leak its command."""
    ev = [
        {"ts": _ts(0), "event": "tool.started", "tool": "bash", "callID": "c1",
         "state": {"status": "pending", "input": {"command": "old-done-cmd"}}},
        {"ts": _ts(1), "event": "tool.completed", "tool": "bash", "callID": "c1",
         "state": {"status": "completed", "output": "ok"}},
        {"ts": _ts(2), "event": "tool.started", "tool": "bash", "callID": "c2",
         "state": {"status": "pending", "input": {"command": "pytest -q tests/x"}}},
        {"ts": _ts(3), "event": "tool.started", "tool": "read", "callID": "c3",
         "state": {"status": "pending", "input": {"filePath": "a.py"}}},
    ]
    out = fold_run(ev)
    assert out["open_tool"] == "read"
    assert out["open_detail"] is None
    ev.pop()  # the read call never lands: bash is the open one again
    out = fold_run(ev)
    assert out["open_tool"] == "bash"
    assert out["open_detail"] == "pytest -q tests/x"
