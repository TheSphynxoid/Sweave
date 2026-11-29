"""Engine step 2 tests: tool executor + permission enforcement + loop.

Hermetic: a localhost stub plays BOTH the provider (scripted
OpenAI-compatible SSE with tool_calls) and the Sweave API
(defer/list/ask/escalate/permission). The REAL sidecar executes
against a tmp worktree; the REAL adapter drives it.

Covers the step-2 done-gate shape: scripted read->edit->bash->grep
turn green with byte-identical trace event names, todo lifecycle,
deny/ask/allow enforcement incl. last-match-wins + external_directory
defaults, orchestrator sweave tools with identical contract strings,
specialist structural gate, doom-loop guard, and the no-loop
single-shot regression.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from tests.sidecars import (
    read_port_line,
    spawn_sidecar,
    stop_sidecar,
    wait_for_health,
)

node_missing = shutil.which("node") is None
needs_node = pytest.mark.skipif(node_missing, reason="node not on PATH")

STUB: dict = {
    "script": [],
    "requests": [],
    "req_headers": [],
    "tasks": [],
    "escalations": [],
    "permissions": [],
    "escalation_status": {"status": "answered", "response": "Yes, proceed"},
    "permission_status": {"status": "answered", "response": "once"},
    "compactions": [],
    "compact_reply": "SUMMARY: stub summary of the earlier work",
    # Manual-compaction knobs (slash-commands plan Task 1): a delay
    # before the compaction reply streams (the abort-mid-call test)
    # and reasoning text streamed ahead of the summary (visibility
    # events). Both reset in _reset_stub.
    "compact_delay": 0.0,
    "compact_reasoning": "",
}

# Module fixture state that is not a stub: the sidecar's data dir (the
# engine journal shards — ground truth for "was a compaction recorded").
SIDECAR: dict = {"data_dir": None}


def _sse_chunk(obj: dict) -> bytes:
    return f"data: {json.dumps(obj)}\n\n".encode()


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # quiet
        pass

    def _read_json(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b"{}"
        try:
            return json.loads(raw.decode("utf-8"))
        except ValueError:
            return {}

    def _send(self, code: int, obj: dict):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (ConnectionResetError, BrokenPipeError):
            pass

    def do_GET(self):
        if self.path == "/api/mcp/specialists":
            return self._send(200, {"specialists": [{"name": "backend", "description": "Builds APIs"}]})
        if self.path.startswith("/api/delegations/") and self.path.endswith("/escalation"):
            rec = dict(STUB["escalation_status"])
            # Mirror the real EscalationStore.get(): the record comes
            # back WITH its metadata, and the permission poll is pinned
            # to its own ask's requestID (sweave.js waitEscalation). The
            # stub used to answer the poll with an identity-free dict,
            # which no live store would ever produce for a permission
            # record (engine.py always stamps requestID).
            last = STUB["permissions"][-1] if STUB["permissions"] else None
            if last and last.get("metadata"):
                rec["metadata"] = last["metadata"]
            return self._send(200, rec)
        return self._send(404, {"detail": "stub: unknown GET " + self.path})

    def do_POST(self):
        body = self._read_json()
        if self.path == "/chat/completions":
            STUB["requests"].append(body)
            STUB["req_headers"].append(
                {
                    "user_agent": self.headers.get("User-Agent", ""),
                    "session": self.headers.get("x-opencode-session", ""),
                }
            )
            if not body.get("messages"):
                # Live-provider parity: a request without messages is a
                # 400 (this exact bug shipped once — empty history slice).
                return self._send(400, {"error": {"message": 'Input required: specify "prompt" or "messages"', "code": 400}})
            last = (body.get("messages") or [{}])[-1]
            last_text = last.get("content") if isinstance(last.get("content"), str) else ""
            if "[sweave compaction]" in (last_text or ""):
                # A2b: the compaction summary request never consumes
                # the scripted steps (it is the engine's own call).
                STUB["compactions"].append(body)
                if STUB.get("compact_fail"):
                    return self._send(400, {"error": {"message": "context too long", "code": 400}})
                step = {"text": STUB["compact_reply"]}
                is_compaction = True
            else:
                step = STUB["script"].pop(0) if STUB["script"] else {"text": "DONE"}
                is_compaction = False
            if is_compaction and STUB.get("compact_delay"):
                # Abort-mid-call: hold the reply headers open past the
                # /abort (an Event, test-controlled).
                STUB["compact_delay"].wait(timeout=30)
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            try:
                if is_compaction and STUB.get("compact_reasoning"):
                    # A compaction request may stream reasoning first
                    # (the visibility events feed off it).
                    self.wfile.write(
                        _sse_chunk({"choices": [{"delta": {"reasoning_content": STUB["compact_reasoning"]}}]})
                    )
                    self.wfile.flush()
                if step.get("text"):
                    self.wfile.write(_sse_chunk({"choices": [{"delta": {"content": step["text"]}}]}))
                    self.wfile.flush()
                for i, call in enumerate(step.get("calls", [])):
                    self.wfile.write(
                        _sse_chunk(
                            {
                                "choices": [
                                    {
                                        "delta": {
                                            "tool_calls": [
                                                {
                                                    "index": i,
                                                    "id": call.get("id", f"call_{len(STUB['requests'])}_{i}"),
                                                    "type": "function",
                                                    "function": {
                                                        "name": call["name"],
                                                        "arguments": json.dumps(call.get("args", {})),
                                                    },
                                                }
                                            ]
                                        }
                                    }
                                ]
                            }
                        )
                    )
                    self.wfile.flush()
                usage = step.get("usage", {"prompt_tokens": 10, "completion_tokens": 5})
                self.wfile.write(_sse_chunk({"choices": [{"delta": {}}], "usage": usage}))
                self.wfile.flush()
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
            except (ConnectionResetError, BrokenPipeError):
                pass
            return
        if self.path == "/api/v2/tasks":
            STUB["tasks"].append(body)
            if body.get("agent") == "missing-nope":
                return self._send(404, {"detail": "unknown specialist 'missing-nope'"})
            return self._send(200, {"delegation_id": "d-stub-1", "status": "queued"})
        if self.path.endswith("/escalate"):
            STUB["escalations"].append({"path": self.path, "body": body})
            return self._send(200, {"escalation_id": "esc-1"})
        if self.path == "/api/engine/spend-gate":  # protocol v5: no limit armed
            STUB.setdefault("spend_gates", []).append(body)
            return self._send(200, {"verdict": "go", "code": None, "reason": "", "spent_usd": None, "limit_usd": None})
        if self.path == "/api/engine/permission":
            STUB["permissions"].append(body)
            status = STUB["permission_status"]
            return self._send(200, {"status": status["status"], "response": status["response"], "delegation_id": body.get("delegation_id")})
        return self._send(404, {"detail": "stub: unknown POST " + self.path})


def _reset_stub():
    STUB["script"] = []
    STUB["requests"] = []
    STUB["req_headers"] = []
    STUB["tasks"] = []
    STUB["escalations"] = []
    STUB["permissions"] = []
    STUB["escalation_status"] = {"status": "answered", "response": "Yes, proceed"}
    STUB["permission_status"] = {"status": "answered", "response": "once"}
    STUB["compactions"] = []
    STUB["compact_reply"] = "SUMMARY: stub summary of the earlier work"
    STUB["compact_fail"] = False
    STUB["compact_delay"] = None
    STUB["compact_reasoning"] = ""


def _seed_big_files(worktree: Path) -> None:
    """Twelve ~1KB files: enough reads to push a 20k-context run over
    the compaction threshold."""
    for i in range(12):
        (worktree / f"big{i}.txt").write_text(
            "".join(f"line {i}-{j} " + "x" * 60 + "\n" for j in range(14)),
            encoding="utf-8",
        )


def _msgs_at_least(n: int):
    """`until` for :func:`_journal_settled`: the shard holds >= n messages."""
    return lambda j: len(j.get("messages") or []) >= n


def _has_compactions(n: int = 1):
    """`until` for :func:`_journal_settled`: >= n compaction records."""
    return lambda j: len(j.get("compactions") or []) >= n


async def _journal_settled(session_id: str, until, timeout: float = 10.0) -> dict:
    """Read the journal shard after the sidecar's turn-end flush lands.

    The flush is a rename over the shard (writeShardAsync); on Windows
    a rename fails with EPERM when a reader holds the file open, so a
    naive poll can both lose the read and (worse) make the SIDECAR's
    write fail. Read gently: sleep first (the flush runs at turn end,
    off the hot path), tolerate transient read errors, and stop as soon
    as ``until(journal)`` holds. Every caller names the state
    it waits for: a wait with no condition can only time out, and a
    negative check ("nothing recorded") must wait for a positive signal
    that the flush landed (e.g. the message count) before asserting."""
    shard = SIDECAR["data_dir"] / "sessions" / f"{session_id}.json"
    deadline = time.monotonic() + timeout
    last: dict = {}
    while True:
        await asyncio.sleep(0.3)  # space reads out of the rename's way
        try:
            last = json.loads(shard.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            last = {}  # mid-rename; the next tick rereads
        if last and until(last):
            return last
        if time.monotonic() > deadline:
            return last


@pytest.fixture(scope="module")
def env_urls(tmp_path_factory):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{port}"
    server.shutdown()


@pytest.fixture(scope="module")
def sidecar(tmp_path_factory, env_urls):
    if node_missing:
        pytest.skip("node not on PATH")
    data_dir = tmp_path_factory.mktemp("engine-tools-data")
    repo_root = Path(__file__).resolve().parents[1]
    proc = spawn_sidecar(
        ["node", str(repo_root / "sweave-engine" / "src" / "serve.js"), "--port", "0", "--data-dir", str(data_dir)],
        env={
            **os.environ,
            "SWEAVE_ENGINE_BASE_OPENROUTER": env_urls,
            "SWEAVE_API_URL": env_urls,
            "SWEAVE_MCP_TOKEN": "stub-token",
        },
    )
    line = read_port_line(proc)
    assert line.startswith("SWEAVE_ENGINE_PORT=")
    url = f"http://127.0.0.1:{line.split('=', 1)[1]}"
    wait_for_health(url)
    saved = {k: os.environ.get(k) for k in ("SWEAVE_ENGINE_URL",)}
    os.environ["SWEAVE_ENGINE_URL"] = url
    # The engine session shards live here: tests that need the journal
    # ground truth (a compaction recorded or not) read this directory.
    SIDECAR["data_dir"] = data_dir
    try:
        yield url
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        stop_sidecar(proc)


@pytest.fixture
def worktree(tmp_path):
    (tmp_path / "notes.txt").write_text("alpha\nbeta\n", encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.py").write_text("print('hello')\n", encoding="utf-8")
    return tmp_path


class _FakeTrace:
    def __init__(self):
        self.events = []

    def append(self, name, payload):
        self.events.append((name, payload))

    def of(self, name):
        return [p for n, p in self.events if n == name]


def _spec(worktree, model="openrouter/test-model", tools=None):
    from sweave.harness.base import AgentSpec

    return AgentSpec(
        name="worker",
        role="specialist",
        model=model,
        system_prompt="",
        worktree_path=worktree,
        memory_bank="session-tools",
        tools=list(tools or []),
        harness="sweave-engine",
    )


def _message(text="do the task", metadata=None, model=None):
    from sweave.harness.base import Message

    return Message(type="user", content=text, metadata=dict(metadata or {}), model=model)


async def _spawn():
    from sweave.harness.engine import SweaveEngineHarness

    return await SweaveEngineHarness().spawn(_spec(Path(".")))


def _call(name, args, call_id=None):
    return {"name": name, "args": args, **({"id": call_id} if call_id else {})}


# ---------------------------------------------------------------------------
# Scripted tool turn (the done-gate fixture)
# ---------------------------------------------------------------------------


@needs_node
async def test_scripted_read_edit_bash_grep_turn(sidecar, worktree):
    _reset_stub()
    STUB["script"] = [
        {"calls": [_call("read", {"filePath": "notes.txt"})]},
        {"calls": [_call("edit", {"filePath": "notes.txt", "oldString": "beta", "newString": "GAMMA"})]},
        {"calls": [_call("bash", {"command": "echo hi"})]},
        {"calls": [_call("grep", {"pattern": "GAMMA"})]},
        {"text": "WORK DONE"},
    ]
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(
        _spec(worktree, tools=["read", "edit", "bash", "glob", "grep", "todo"])
    )
    trace = _FakeTrace()
    result = await proc.send(_message("update the notes"), trace=trace)
    assert result.success, result.error
    assert result.output == "WORK DONE"
    # Byte-identical trace event names (the identical-events invariant).
    started = trace.of("tool.started")
    completed = trace.of("tool.completed")
    assert [p["tool"] for p in started] == ["read", "edit", "bash", "grep"]
    assert [p["tool"] for p in completed] == ["read", "edit", "bash", "grep"]
    assert all(set(p) == {"callID", "tool", "state"} for p in started)
    assert trace.of("tool.failed") == []
    assert len(trace.of("step.boundary")) >= 1
    assert len(trace.of("tokens_used")) == 1
    # Ground truth: the edit landed, the grep saw it, bash ran.
    assert "GAMMA" in (worktree / "notes.txt").read_text(encoding="utf-8")
    by_tool = {p["tool"]: p["state"] for p in completed}
    assert "alpha" in by_tool["read"]["output"]
    assert "hi" in by_tool["bash"]["output"]
    assert "notes.txt" in by_tool["grep"]["output"]


@needs_node
async def test_loop_provider_calls_carry_validated_client_headers(sidecar, worktree):
    """Every loop iteration sends UA + the stable session header."""
    _reset_stub()
    STUB["script"] = [
        {"calls": [_call("read", {"filePath": "notes.txt"})]},
        {"text": "HEADERS DONE"},
    ]
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(
        _spec(worktree, tools=["read"])
    )
    result = await proc.send(_message("read the notes"), trace=_FakeTrace())
    assert result.success, result.error
    assert result.output == "HEADERS DONE"
    assert len(STUB["req_headers"]) >= 2  # main + auxiliary iteration(s)
    sessions = {h["session"] for h in STUB["req_headers"]}
    assert sessions != {""}
    assert len(sessions) == 1
    assert next(iter(sessions)).startswith("eng_")
    assert all(
        h["user_agent"] == "sweave-engine/0.1.0"
        for h in STUB["req_headers"]
    )


@needs_node
async def test_todo_lifecycle(sidecar, worktree):
    _reset_stub()
    STUB["script"] = [
        {"calls": [_call("todo", {"todos": [{"content": "write code", "status": "in_progress", "priority": "high"}]})]},
        {"calls": [_call("todo", {"todos": [{"content": "write code", "status": "completed", "priority": "high"}]})]},
        {"text": "TASK DONE"},
    ]
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=["todo"]))
    result = await proc.send(_message("track it"))
    assert result.success, result.error
    assert result.output == "TASK DONE"


@needs_node
async def test_todo_rejects_bad_shapes(sidecar, worktree):
    _reset_stub()
    STUB["script"] = [
        {"calls": [_call("todo", {"todos": [{"content": "", "status": "in_progress", "priority": "high"}]})]},
        {"text": "RECOVERED"},
    ]
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=["todo"]))
    trace = _FakeTrace()
    result = await proc.send(_message("track it"), trace=trace)
    assert result.success
    failed = trace.of("tool.failed")
    assert len(failed) == 1 and failed[0]["tool"] == "todo"


# ---------------------------------------------------------------------------
# Permission enforcement matrix
# ---------------------------------------------------------------------------


@needs_node
async def test_deny_map_blocks_loudly(sidecar, worktree):
    _reset_stub()
    STUB["script"] = [
        {"calls": [_call("read", {"filePath": "notes.txt"})]},
        {"text": "CANNOT COMPLY"},
    ]
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=["read"]))
    trace = _FakeTrace()
    result = await proc.send(
        _message("read it", metadata={"permission_map": {"read": "deny"}}), trace=trace
    )
    assert result.success and result.output == "CANNOT COMPLY"
    failed = trace.of("tool.failed")
    assert len(failed) == 1
    assert "permission denied" in failed[0]["state"]["error"]
    assert STUB["permissions"] == []  # deny never asks


@needs_node
async def test_ask_allow_once_round_trip(sidecar, worktree):
    _reset_stub()
    STUB["script"] = [
        {"calls": [_call("bash", {"command": "echo allowed"})]},
        {"text": "RAN IT"},
    ]
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=["bash"]))
    trace = _FakeTrace()
    result = await proc.send(
        _message(
            "run it",
            metadata={"permission_map": {"bash": "ask"}, "delegation_id": "dlg-ask-1"},
        ),
        trace=trace,
    )
    assert result.success and result.output == "RAN IT"
    asked = trace.of("permission.asked")
    assert len(asked) == 1
    assert asked[0]["permission"] == "bash"
    assert len(STUB["permissions"]) == 1
    assert STUB["permissions"][0]["question"].startswith("Engine asks bash")
    completed = trace.of("tool.completed")
    assert len(completed) == 1 and "allowed" in completed[0]["state"]["output"]


@needs_node
async def test_repeat_detector_events_reach_the_trace(sidecar, worktree):
    """A4 review finding (2026-11-23): the engine emitted
    loop_repeat_asked / loop_repeat_answered but the harness had no
    branch for them, so the trace that fold_run reads never saw the
    detector's asks and the watcher could not count them."""
    _reset_stub()
    STUB["permission_status"] = {"status": "answered", "response": "Keep waiting"}
    STUB["script"] = [
        {"calls": [_call("bash", {"command": "echo same"})]},
        {"calls": [_call("bash", {"command": "echo same"})]},
        {"text": "DONE"},
    ]
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=["bash"]))
    trace = _FakeTrace()
    result = await proc.send(
        _message(
            "probe twice",
            metadata={"delegation_id": "dlg-repeat-1", "repeat_command_threshold": 2},
        ),
        trace=trace,
    )
    assert result.success, result.error
    asked = trace.of("loop_repeat_asked")
    assert len(asked) == 1 and asked[0]["count"] == 2
    assert asked[0]["outcome"] == "ok"
    assert trace.of("loop_repeat_answered") == [{"answer": "keep"}]


@needs_node
async def test_ask_reject_fails_tool_loudly(sidecar, worktree):
    _reset_stub()
    STUB["permission_status"] = {"status": "answered", "response": "deny"}
    STUB["script"] = [
        {"calls": [_call("bash", {"command": "echo nope"})]},
        {"text": "BLOCKED"},
    ]
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=["bash"]))
    trace = _FakeTrace()
    result = await proc.send(
        _message(
            "run it",
            metadata={"permission_map": {"bash": "ask"}, "delegation_id": "dlg-ask-2"},
        ),
        trace=trace,
    )
    assert result.success and result.output == "BLOCKED"
    failed = trace.of("tool.failed")
    assert len(failed) == 1
    assert "permission rejected" in failed[0]["state"]["error"]


@needs_node
async def test_ask_pending_post_polls_for_answer(sidecar, worktree):
    """Incident 2026-09-16: the permission wait must never hold one
    socket open (the client's own idle timeout kills it and takes
    the turn down). POST creates (pending, wait:false) and the
    answer arrives via the GET poll."""
    _reset_stub()
    STUB["permission_status"] = {"status": "pending", "response": None}
    STUB["script"] = [
        {"calls": [_call("bash", {"command": "echo polled"})]},
        {"text": "POLLED IT"},
    ]
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=["bash"]))
    trace = _FakeTrace()
    result = await proc.send(
        _message(
            "run it",
            metadata={"permission_map": {"bash": "ask"}, "delegation_id": "dlg-ask-poll"},
        ),
        trace=trace,
    )
    assert result.success and result.output == "POLLED IT"
    asked = trace.of("permission.asked")
    assert len(asked) == 1 and asked[0]["permission"] == "bash"
    # Create carried wait:false; the stub's GET poll (answered) settled it.
    assert len(STUB["permissions"]) == 1
    assert STUB["permissions"][0].get("wait") is False
    completed = trace.of("tool.completed")
    assert len(completed) == 1 and "polled" in completed[0]["state"]["output"]


@needs_node
async def test_last_match_wins(sidecar, worktree):
    from sweave.harness.engine import SweaveEngineHarness

    for permission_map, expect_ok in [
        ({"bash": {"*": "deny", "echo *": "allow"}}, True),
        ({"bash": {"echo *": "allow", "*": "deny"}}, False),
    ]:
        _reset_stub()
        STUB["script"] = [
            {"calls": [_call("bash", {"command": "echo order"})]},
            {"text": "NEXT"},
        ]
        proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=["bash"]))
        trace = _FakeTrace()
        result = await proc.send(
            _message("run it", metadata={"permission_map": permission_map}), trace=trace
        )
        assert result.success
        if expect_ok:
            assert trace.of("tool.completed") and not trace.of("tool.failed")
        else:
            assert trace.of("tool.failed") and not trace.of("tool.completed")


@needs_node
async def test_external_directory_default_asks_and_deny_blocks(sidecar, worktree, tmp_path):
    from sweave.harness.engine import SweaveEngineHarness

    outside_dir = tmp_path.parent / (tmp_path.name + "-outside")
    outside_dir.mkdir(exist_ok=True)
    outside = outside_dir / "outside.txt"
    outside.write_text("secret\n", encoding="utf-8")
    # Default (no entry): ask -> stub allows once -> completes.
    _reset_stub()
    STUB["script"] = [
        {"calls": [_call("read", {"filePath": str(outside)})]},
        {"text": "READ IT"},
    ]
    proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=["read"]))
    trace = _FakeTrace()
    result = await proc.send(
        _message("read outside", metadata={"delegation_id": "dlg-ext-1"}), trace=trace
    )
    assert result.success and result.output == "READ IT"
    asked = trace.of("permission.asked")
    assert len(asked) == 1 and asked[0]["permission"] == "external_directory"
    # Explicit deny: blocked without asking.
    _reset_stub()
    STUB["script"] = [
        {"calls": [_call("read", {"filePath": str(outside)})]},
        {"text": "DENIED PATH"},
    ]
    proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=["read"]))
    trace = _FakeTrace()
    result = await proc.send(
        _message(
            "read outside",
            metadata={"permission_map": {"external_directory": "deny"}},
        ),
        trace=trace,
    )
    assert result.success and result.output == "DENIED PATH"
    assert trace.of("tool.failed") and STUB["permissions"] == []


@needs_node
async def test_grep_path_uses_external_directory_gate(sidecar, worktree, tmp_path):
    from sweave.harness.engine import SweaveEngineHarness

    outside = tmp_path.parent / (tmp_path.name + "-grep-outside")
    outside.mkdir(exist_ok=True)
    target = outside / "secret.txt"
    target.write_text("secret\n", encoding="utf-8")

    _reset_stub()
    STUB["script"] = [
        {"calls": [_call("grep", {"pattern": "secret", "path": str(target)})]},
        {"text": "GREP DONE"},
    ]
    proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=["grep"]))
    trace = _FakeTrace()
    result = await proc.send(
        _message(
            "grep outside",
            metadata={
                "permission_map": {"grep": "allow"},
                "delegation_id": "dlg-grep-ext-1",
            },
        ),
        trace=trace,
    )
    assert result.success and result.output == "GREP DONE"
    assert trace.of("permission.asked")[0]["permission"] == "external_directory"
    assert trace.of("tool.completed")[0]["state"]["output"].endswith("secret.txt:1:secret")

    _reset_stub()
    STUB["script"] = [
        {"calls": [_call("grep", {"pattern": "secret", "path": str(target)})]},
        {"text": "GREP PRIMARY ASK DONE"},
    ]
    proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=["grep"]))
    trace = _FakeTrace()
    result = await proc.send(
        _message(
            "grep outside with primary ask",
            metadata={
                "permission_map": {"grep": "ask", "external_directory": "allow"},
                "delegation_id": "dlg-grep-primary-ask",
            },
        ),
        trace=trace,
    )
    assert result.success and result.output == "GREP PRIMARY ASK DONE"
    assert [item["permission"] for item in trace.of("permission.asked")] == ["grep"]
    assert trace.of("tool.completed")[0]["state"]["output"].endswith("secret.txt:1:secret")

    _reset_stub()
    STUB["script"] = [
        {"calls": [_call("grep", {"pattern": "secret", "path": str(target)})]},
        {"text": "DENIED GREP"},
    ]
    proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=["grep"]))
    trace = _FakeTrace()
    result = await proc.send(
        _message(
            "grep outside",
            metadata={
                "permission_map": {"grep": "allow", "external_directory": "deny"},
                "delegation_id": "dlg-grep-ext-2",
            },
        ),
        trace=trace,
    )
    assert result.success and result.output == "DENIED GREP"
    assert trace.of("tool.failed") and STUB["permissions"] == []

    _reset_stub()
    STUB["script"] = [
        {"calls": [_call("glob", {"pattern": "*.txt", "path": str(target.parent / "missing")})]},
        {"text": "DENIED GLOB"},
    ]
    proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=["glob"]))
    trace = _FakeTrace()
    result = await proc.send(
        _message(
            "glob outside",
            metadata={
                "permission_map": {"glob": "allow", "external_directory": "deny"},
                "delegation_id": "dlg-glob-ext-1",
            },
        ),
        trace=trace,
    )
    assert result.success and result.output == "DENIED GLOB"
    assert trace.of("tool.failed")
    assert "permission denied" in trace.of("tool.failed")[0]["state"]["error"]
    assert STUB["permissions"] == []


@needs_node
async def test_always_allow_grants_folder_per_run_per_specialist(
    sidecar, tmp_path
):
    """Folder grants (2026-09-15 ruling, widened everywhere by B2 /
    ruling 6 on 2026-11-23): "always" on a path-keyed
    external_directory ask covers the containing folder + subfolders
    (per-file grants are too trashy), inside the project AND out;
    grants never cross engine sessions."""
    from sweave.harness.engine import SweaveEngineHarness

    project = tmp_path / "proj"
    wt = project / "wt"
    shared = project / "shared"
    (shared / "sub").mkdir(parents=True)
    (project / "elsewhere").mkdir(parents=True)
    (tmp_path / "far").mkdir(exist_ok=True)
    wt.mkdir(parents=True)
    bodies = {
        shared / "a.txt": "A\n",
        shared / "b.txt": "B\n",
        shared / "sub" / "c.txt": "C\n",
        project / "elsewhere" / "d.txt": "D\n",
        tmp_path / "far" / "f.txt": "F\n",
        tmp_path / "far" / "g.txt": "G\n",
    }
    for path, text in bodies.items():
        path.write_text(text, encoding="utf-8")
    _reset_stub()
    STUB["permission_status"] = {"status": "answered", "response": "always allow"}
    STUB["script"] = [
        {"calls": [_call("read", {"filePath": str(shared / "a.txt")})]},
        {"calls": [_call("read", {"filePath": str(shared / "b.txt")})]},
        {"calls": [_call("read", {"filePath": str(shared / "sub" / "c.txt")})]},
        {"calls": [_call("read", {"filePath": str(project / "elsewhere" / "d.txt")})]},
        {"calls": [_call("read", {"filePath": str(tmp_path / "far" / "f.txt")})]},
        {"calls": [_call("read", {"filePath": str(tmp_path / "far" / "g.txt")})]},
        {"text": "FOLDER DONE"},
    ]
    proc = await SweaveEngineHarness().spawn(_spec(wt, tools=["read"]))
    trace = _FakeTrace()
    result = await proc.send(
        _message(
            "read the files",
            metadata={
                "permission_map": {"external_directory": "ask"},
                "project_dir": str(project),
                "delegation_id": "dlg-folder-1",
            },
        ),
        trace=trace,
    )
    assert result.success and result.output == "FOLDER DONE"
    asked = trace.of("permission.asked")
    # a.txt asks (folder grant shared/); b.txt + sub/c.txt ride it.
    # d.txt asks (folder grant elsewhere/). f.txt asks and its FOLDER
    # grant covers g.txt (B2 ruling 6 2026-11-23: folder scope applies
    # EVERYWHERE — the old exact-path bound for outside-project targets
    # is what made "always" behave as "once" in the Step 3 run; the
    # guard does not fire here, %TEMP% is not a guarded folder).
    assert [a["patterns"] for a in asked] == [
        [str(shared / "a.txt")],
        [str(project / "elsewhere" / "d.txt")],
        [str(tmp_path / "far" / "f.txt")],
    ]
    # The ask card states the folder scope honestly — including for the
    # outside-project folder grant.
    assert "and everything under it" in STUB["permissions"][0]["question"]
    assert (
        STUB["permissions"][2]["metadata"]["scope_folder"] == str(tmp_path / "far")
    )
    assert len(STUB["permissions"]) == 3
    assert len(trace.of("tool.completed")) == 6
    # Per-specialist isolation: a second engine session re-asks for a
    # file the first session was granted.
    proc2 = await SweaveEngineHarness().spawn(_spec(wt, tools=["read"]))
    _reset_stub()
    STUB["permission_status"] = {"status": "answered", "response": "always allow"}
    STUB["script"] = [
        {"calls": [_call("read", {"filePath": str(shared / "b.txt")})]},
        {"text": "ISOLATED"},
    ]
    trace2 = _FakeTrace()
    result2 = await proc2.send(
        _message(
            "read again",
            metadata={"project_dir": str(project), "delegation_id": "dlg-folder-2"},
        ),
        trace=trace2,
    )
    assert result2.success and result2.output == "ISOLATED"
    assert len(trace2.of("permission.asked")) == 1


@needs_node
async def test_allow_once_grants_folder_for_the_turn_only(
    sidecar, tmp_path
):
    """Turn-scoped once-grants: answering "allow once" silences sibling
    files under the same folder for the rest of THIS turn (per-file
    once-entries re-ask every sibling); the next turn asks again —
    that expiry is what keeps "once" distinct from "always"."""
    from sweave.harness.engine import SweaveEngineHarness

    project = tmp_path / "proj-once"
    wt = project / "wt"
    shared = project / "shared"
    (shared / "sub").mkdir(parents=True)
    wt.mkdir(parents=True)
    (shared / "a.txt").write_text("A\n", encoding="utf-8")
    (shared / "b.txt").write_text("B\n", encoding="utf-8")
    (shared / "sub" / "c.txt").write_text("C\n", encoding="utf-8")
    _reset_stub()
    STUB["permission_status"] = {"status": "answered", "response": "allow once"}
    STUB["script"] = [
        {"calls": [_call("read", {"filePath": str(shared / "a.txt")})]},
        {"calls": [_call("read", {"filePath": str(shared / "b.txt")})]},
        {"calls": [_call("read", {"filePath": str(shared / "sub" / "c.txt")})]},
        {"text": "ONCE DONE"},
    ]
    proc = await SweaveEngineHarness().spawn(_spec(wt, tools=["read"]))
    trace = _FakeTrace()
    result = await proc.send(
        _message(
            "read the files",
            metadata={
                "permission_map": {"external_directory": "ask"},
                "project_dir": str(project),
                "delegation_id": "dlg-once-1",
            },
        ),
        trace=trace,
    )
    assert result.success and result.output == "ONCE DONE"
    asked = trace.of("permission.asked")
    # a.txt asks once; b.txt + sub/c.txt ride the turn-scoped folder
    # grant — no second or third card in this turn.
    assert [a["patterns"] for a in asked] == [[str(shared / "a.txt")]]
    assert "covers it for this turn" in STUB["permissions"][0]["question"]
    assert STUB["permissions"][0]["metadata"]["scope_folder"] == str(shared)
    assert STUB["permissions"][0]["metadata"]["scope_once"] == "this turn"
    assert len(trace.of("tool.completed")) == 3
    # Next turn on the SAME engine session asks again (turn scope
    # expired — "once" is not "always").
    _reset_stub()
    STUB["permission_status"] = {"status": "answered", "response": "allow once"}
    STUB["script"] = [
        {"calls": [_call("read", {"filePath": str(shared / "b.txt")})]},
        {"text": "ONCE AGAIN"},
    ]
    trace2 = _FakeTrace()
    result2 = await proc.send(
        _message(
            "read again",
            metadata={
                "permission_map": {"external_directory": "ask"},
                "project_dir": str(project),
                "delegation_id": "dlg-once-2",
            },
        ),
        trace=trace2,
    )
    assert result2.success and result2.output == "ONCE AGAIN"
    assert [a["patterns"] for a in trace2.of("permission.asked")] == [
        [str(shared / "b.txt")]
    ]


# ---------------------------------------------------------------------------
# Sweave-native tools (identical contract strings)
# ---------------------------------------------------------------------------


@needs_node
async def test_orchestrator_sweave_tools_end_to_end(sidecar, worktree):
    _reset_stub()
    STUB["script"] = [
        {
            "calls": [
                _call("defer", {"target": "backend", "task": "build it"}),
                _call("list_specialists", {}),
            ]
        },
        {"calls": [_call("ask_human", {"question": "Proceed?"})]},
        {"calls": [_call("escalate", {"message": "blocked on schema"})]},
        {"text": "ORCHESTRATED"},
    ]
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=[]))
    trace = _FakeTrace()
    result = await proc.send(
        _message(
            "coordinate",
            metadata={"role": "orchestrator", "delegation_id": "dlg-1"},
        ),
        trace=trace,
    )
    assert result.success and result.output == "ORCHESTRATED"
    # defer posted the same body shape the MCP tool posts.
    assert len(STUB["tasks"]) == 1
    assert STUB["tasks"][0]["agent"] == "backend"
    assert STUB["tasks"][0]["parent_task_id"] == "dlg-1"
    # ask_human waited and returned the human answer as the result.
    assert len(STUB["escalations"]) == 1  # ask_human; escalate never left the engine
    completed = {p["tool"]: p["state"].get("output") for p in trace.of("tool.completed")}
    assert completed["defer"] == "queued: d-stub-1 (target=backend)"
    assert completed["list_specialists"] == "backend -- Builds APIs"
    assert completed["ask_human"] == "Human answer: Yes, proceed"
    # A notice to the orchestrator from the orchestrator has no reader.
    failed = trace.of("tool.failed")
    assert [p["tool"] for p in failed] == ["escalate"]
    assert "unknown tool" in failed[0]["state"]["error"]


@needs_node
async def test_specialist_escalate_end_to_end(sidecar, worktree):
    _reset_stub()
    STUB["script"] = [
        {"calls": [_call("escalate", {"message": "blocked on schema"})]},
        {"text": "BLOCKED"},
    ]
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=["bash"]))
    trace = _FakeTrace()
    result = await proc.send(
        _message("do it", metadata={"role": "specialist", "delegation_id": "dlg-2"}),
        trace=trace,
    )
    assert result.success
    assert len(STUB["escalations"]) == 1
    completed = {p["tool"]: p["state"].get("output") for p in trace.of("tool.completed")}
    assert completed["escalate"].startswith("escalated: esc-1 (to orchestrator;")


@needs_node
async def test_specialist_cannot_defer_structural(sidecar, worktree):
    _reset_stub()
    STUB["script"] = [
        {"calls": [_call("defer", {"target": "backend", "task": "sneaky"})]},
        {"text": "REFUSED PATH"},
    ]
    from sweave.harness.engine import SweaveEngineHarness

    # A real specialist turn offers execution tools (runtime passes
    # them); the structural gate rejects the unoffered sweave tool.
    proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=["bash"]))
    trace = _FakeTrace()
    result = await proc.send(_message("do it", metadata={"role": "specialist"}), trace=trace)
    assert result.success
    failed = trace.of("tool.failed")
    assert len(failed) == 1
    assert "unknown tool" in failed[0]["state"]["error"]
    assert STUB["tasks"] == []  # never reached the API


@needs_node
async def test_doom_loop_guard(sidecar, worktree):
    _reset_stub()
    same = {"calls": [_call("bash", {"command": "echo loop"})]}
    STUB["script"] = [dict(same), dict(same), dict(same), {"text": "GAVE UP"}]
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=["bash"]))
    trace = _FakeTrace()
    result = await proc.send(_message("loop me"), trace=trace)
    assert result.success and result.output == "GAVE UP"
    assert len(trace.of("tool.completed")) == 2
    failed = trace.of("tool.failed")
    assert len(failed) == 1
    assert "doom_loop" in failed[0]["state"]["error"]


@needs_node
async def test_toolless_specialist_stays_single_shot(sidecar, worktree):
    _reset_stub()
    STUB["script"] = [{"text": "SIMPLE"}]
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=[]))
    result = await proc.send(_message("hi"))
    assert result.success and result.output == "SIMPLE"
    # No tools offered at all (legacy path: no tools key on the wire).
    assert "tools" not in STUB["requests"][-1]


@needs_node
async def test_read_output_truncated_before_history(sidecar, worktree):
    """Oversized tool outputs are capped before entering history.

    Regression (2026-09-14): only ``bash`` truncated (32K); a
    limit-less ``read`` of a ~600KB file dumped 607K chars into
    session history and re-billed it on every remaining iteration
    (~2M of a 5.4M-token turn from ONE read). ``read``/``grep``/
    ``glob`` now share the same cap.
    """
    (worktree / "big.txt").write_text("x" * 100_000 + "\n", encoding="utf-8")
    _reset_stub()
    STUB["script"] = [
        {"calls": [_call("read", {"filePath": "big.txt"})]},
        {"text": "READ DONE"},
    ]
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=["read"]))
    trace = _FakeTrace()
    result = await proc.send(_message("read the big file"), trace=trace)
    assert result.success, result.error
    assert result.output == "READ DONE"
    completed = trace.of("tool.completed")
    assert len(completed) == 1
    out = completed[0]["state"]["output"]
    assert len(out) <= 32768 + 200
    assert "[truncated" in out and "100001" not in out


@needs_node
async def test_read_defaults_to_paged_window(sidecar, worktree):
    """Omitted read limit pages (opencode parity) and teaches offset.

    Review-hardening step 2 (2026-09-15): the flat head-cut taught
    models to redirect test output to files; a paged default with a
    continuation hint teaches `offset` instead.
    """
    (worktree / "many.txt").write_text(
        "\n".join(f"line-{i}" for i in range(1, 3001)) + "\n", encoding="utf-8"
    )
    _reset_stub()
    STUB["script"] = [
        {"calls": [_call("read", {"filePath": "many.txt"})]},
        {"text": "PAGED DONE"},
    ]
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=["read"]))
    trace = _FakeTrace()
    result = await proc.send(_message("read the file"), trace=trace)
    assert result.success, result.error
    out = trace.of("tool.completed")[0]["state"]["output"].replace("\r\n", "\n")
    assert "line-1\n" in out and "line-2000\n" in out
    assert "line-2001" not in out
    assert "Use offset=2001 to continue" in out


@needs_node
async def test_read_explicit_limit_and_offset_win(sidecar, worktree):
    """Explicit offset/limit page anywhere; final page has no hint."""
    (worktree / "many.txt").write_text(
        "\n".join(f"line-{i}" for i in range(1, 3001)) + "\n", encoding="utf-8"
    )
    _reset_stub()
    STUB["script"] = [
        {"calls": [_call("read", {"filePath": "many.txt", "offset": 2001, "limit": 500})]},
        {"calls": [_call("read", {"filePath": "many.txt", "offset": 2501, "limit": 600})]},
        {"text": "OFFSET DONE"},
    ]
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=["read"]))
    trace = _FakeTrace()
    result = await proc.send(_message("page the file"), trace=trace)
    assert result.success, result.error
    first, second = (
        p["state"]["output"].replace("\r\n", "\n") for p in trace.of("tool.completed")
    )
    assert "line-2001\n" in first and "line-2500\n" in first
    assert "line-2000\n" not in first and "line-2501" not in first
    assert "Use offset=2501 to continue" in first
    assert "line-2501\n" in second and "line-3000" in second
    assert "to continue" not in second


@needs_node
async def test_bash_oversized_output_keeps_tail(sidecar, worktree):
    """Oversized bash output keeps the tail (failures live at the end)."""
    _reset_stub()
    STUB["script"] = [
        {"calls": [_call("bash", {"command": "node -e \"for(let i=1;i<=5000;i++) console.log('line-'+i)\""})]},
        {"text": "TAIL DONE"},
    ]
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=["bash"]))
    trace = _FakeTrace()
    result = await proc.send(_message("run it"), trace=trace)
    assert result.success, result.error
    out = trace.of("tool.completed")[0]["state"]["output"]
    assert len(out) <= 32768 + 200
    assert "showing the tail" in out
    assert "line-5000" in out
    assert "\nline-1\n" not in out


@needs_node
async def test_orchestrator_md_write_allowed_code_denied(sidecar, worktree):
    """Orchestrator `.md` widening (2026-09-15): `.md` writes land,
    code writes die at the map gate (last-match-wins deny-then-allow).

    The test passes the REAL orchestrator map shape the runtime
    renders (not a hand copy) — a map-shape regression fails here,
    not in production.
    """
    from sweave.runtime.specialist_runtime import ORCHESTRATOR_MD_WRITE_MAP

    orch_map = {
        "edit": dict(ORCHESTRATOR_MD_WRITE_MAP),
        "write": dict(ORCHESTRATOR_MD_WRITE_MAP),
    }
    _reset_stub()
    STUB["script"] = [
        {"calls": [_call("write", {"filePath": "docs/note.md", "content": "plan text"})]},
        {"calls": [_call("write", {"filePath": "evil.py", "content": "print(1)"})]},
        {"calls": [_call("edit", {"filePath": "docs/note.md", "oldString": "plan", "newString": "PLAN"})]},
        {"calls": [_call("bash", {"command": "echo no"})]},
        {"text": "ORCHESTRATED WRITES"},
    ]
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(
        _spec(worktree, tools=["read", "edit", "write", "todo"])
    )
    trace = _FakeTrace()
    result = await proc.send(
        _message(
            "write the plan",
            metadata={
                "role": "orchestrator",
                "permission_map": orch_map,
                "delegation_id": "dlg-orch-md",
            },
        ),
        trace=trace,
    )
    assert result.success, result.error
    completed = {p["tool"]: p["state"].get("output") for p in trace.of("tool.completed")}
    failed = {p["tool"]: p["state"].get("error") for p in trace.of("tool.failed")}
    assert "docs/note.md" in completed["write"]
    assert "permission denied" in failed.get("write", "")
    assert "docs/note.md" in completed["edit"]
    # bash is unoffered for the orchestrator (structural, not map).
    assert "unknown tool" in failed.get("bash", "")
    # Ground truth: the .md landed edited, the .py never existed.
    assert (worktree / "docs" / "note.md").read_text(encoding="utf-8") == "PLAN text"
    assert not (worktree / "evil.py").exists()


@needs_node
async def test_orchestrator_todo_tracks_plan(sidecar, worktree):
    """Orchestrator `todo` (2026-09-15): plan tracking rides the
    turn like any exec tool (offered-set + session state)."""
    _reset_stub()
    STUB["script"] = [
        {"calls": [_call("todo", {"todos": [
            {"content": "defer backend", "status": "in_progress", "priority": "high"},
            {"content": "synthesize", "status": "pending", "priority": "medium"},
        ]})]},
        {"text": "TRACKED"},
    ]
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(
        _spec(worktree, tools=["read", "edit", "write", "todo"])
    )
    trace = _FakeTrace()
    result = await proc.send(
        _message("track it", metadata={"role": "orchestrator"}), trace=trace
    )
    assert result.success, result.error
    out = trace.of("tool.completed")[0]["state"]["output"]
    assert "defer backend" in out and "in_progress" in out


@needs_node
async def test_tokens_used_carries_cache_read(sidecar, worktree):
    """The terminal ``tokens_used`` anchor reports real cache numbers
    (the loop-turn emit hardcoded zeros while per-step boundaries
    already carried them)."""
    _reset_stub()
    STUB["script"] = [
        {
            "calls": [_call("read", {"filePath": "notes.txt"})],
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 5,
                "prompt_tokens_details": {"cached_tokens": 60},
            },
        },
        {
            "text": "CACHE DONE",
            "usage": {
                "prompt_tokens": 120,
                "completion_tokens": 3,
                "prompt_tokens_details": {"cached_tokens": 70},
            },
        },
    ]
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=["read"]))
    trace = _FakeTrace()
    result = await proc.send(_message("read the notes"), trace=trace)
    assert result.success, result.error
    anchors = trace.of("tokens_used")
    assert len(anchors) == 1
    assert anchors[0]["input"] == 220
    assert anchors[0]["cache_read"] == 130
    # Billed input sums cumulative per-step prompts (100+120);
    # context_input is the peak live context (max, not sum).
    assert anchors[0]["context_input"] == 120
    assert "cache_write" in anchors[0]
    # The engine's input INCLUDES cache tokens (spend limits Task 1),
    # on the END anchor and on every per-step boundary.
    assert anchors[0]["input_basis"] == "inclusive"
    assert all(b.get("input_basis") == "inclusive" for b in trace.of("step.boundary"))


@needs_node
async def test_specialist_ceiling_beyond_fifty(sidecar, worktree):
    """Role-aware ceiling: a healthy 55-iteration specialist turn
    completes (the flat 50 killed succeeding read loops). No handoff
    is recorded on success."""
    _reset_stub()
    reads = [
        {"filePath": "notes.txt", "offset": 1},
        {"filePath": "notes.txt", "offset": 2},
        {"filePath": "src/main.py"},
    ]
    STUB["script"] = (
        [{"calls": [_call("read", reads[i % 3])]} for i in range(55)]
        + [{"text": "LONG DONE"}]
    )
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=["read"]))
    trace = _FakeTrace()
    result = await proc.send(_message("keep reading"), trace=trace)
    assert result.success, result.error
    assert result.output == "LONG DONE"
    assert all("handoff" not in p for p in trace.of("step.boundary"))


@needs_node
async def test_orchestrator_ceiling_beyond_fifty(sidecar, worktree):
    """The orchestrator ceiling is 150 (raised 50 -> 150 on
    2026-09-16: a healthy 76-call planning turn died at 50 — the
    pre-`.md`-widening "never needs more than ~20" assumption).
    A healthy 60-iteration turn completes with no handoff; a
    160-iteration turn trips loud at 150 with a handoff."""
    _reset_stub()
    reads = [
        {"filePath": "notes.txt", "offset": 1},
        {"filePath": "notes.txt", "offset": 2},
        {"filePath": "src/main.py"},
    ]
    STUB["script"] = (
        [{"calls": [_call("read", reads[i % 3])]} for i in range(60)]
        + [{"text": "PLANNING DONE"}]
    )
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=["read"]))
    trace = _FakeTrace()
    result = await proc.send(
        _message("keep reading", metadata={"role": "orchestrator"}), trace=trace
    )
    assert result.success, result.error
    assert result.output == "PLANNING DONE"
    assert all("handoff" not in p for p in trace.of("step.boundary"))


@needs_node
async def test_no_default_ceiling_for_either_role(sidecar, worktree):
    """A3b (ruling 4, 2026-11-23): no default step ceiling. A healthy
    orchestrator turn past the old 150 and a specialist turn past the
    old 300 both complete with no handoff."""
    reads = [
        {"filePath": "notes.txt", "offset": 1},
        {"filePath": "notes.txt", "offset": 2},
        {"filePath": "src/main.py"},
    ]
    from sweave.harness.engine import SweaveEngineHarness

    for role, n in (("orchestrator", 160), ("specialist", 310)):
        _reset_stub()
        STUB["script"] = (
            [{"calls": [_call("read", reads[i % 3])]} for i in range(n)]
            + [{"text": f"{role} DONE"}]
        )
        proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=["read"]))
        trace = _FakeTrace()
        result = await proc.send(
            _message("keep reading", metadata={"role": role}), trace=trace
        )
        assert result.success, (role, result.error)
        assert result.output == f"{role} DONE"
        assert all("handoff" not in p for p in trace.of("step.boundary"))


@needs_node
async def test_set_max_steps_trips_with_a_handoff(sidecar, worktree):
    """A project's ``max_steps`` (the per-project cost knob) sets the
    ceiling: past it the turn trips loud with a handoff record naming
    what ran; the runtime turns that trip into a keep/stop ask."""
    _reset_stub()
    reads = [
        {"filePath": "notes.txt", "offset": 1},
        {"filePath": "notes.txt", "offset": 2},
        {"filePath": "src/main.py"},
    ]
    STUB["script"] = (
        [{"calls": [_call("read", reads[i % 3])]} for i in range(30)]
        + [{"text": "NEVER REACHED"}]
    )
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=["read"]))
    trace = _FakeTrace()
    result = await proc.send(
        _message(
            "keep reading",
            metadata={"role": "orchestrator", "max_steps": 20},
        ),
        trace=trace,
    )
    assert not result.success
    assert "max_steps" in (result.error or "")
    assert "max loop iterations (20)" in (result.error or "")
    handoffs = [p for p in trace.of("step.boundary") if "handoff" in p]
    assert len(handoffs) == 1
    hand = handoffs[0]["handoff"]
    assert hand["iterations"] == 20
    assert hand["toolCalls"] == 20
    assert any("notes.txt" in f for f in hand["filesTouched"])


def _shared_prefix_share(prev: list, cur: list) -> float:
    """Share of ``cur``'s chars in the leading messages identical to
    ``prev``'s: what a prefix cache can reuse between two requests."""
    ser_cur = [json.dumps(m, sort_keys=True) for m in cur]
    ser_prev = [json.dumps(m, sort_keys=True) for m in prev]
    total = sum(len(s) for s in ser_cur) or 1
    shared = 0
    for a, b in zip(ser_prev, ser_cur):
        if a != b:
            break
        shared += len(b)
    return shared / total


@needs_node
async def test_compaction_keeps_the_prefix_stable_past_the_budget(sidecar, worktree):
    """A2b gate: a long scripted session past the model-sized budget
    compacts instead of sliding. After the first compaction, the share
    of each step's request that repeats the previous step's prefix stays
    >= 70%; the summary names the files read before it; the sliding cap
    (its truncation note) never fires."""
    _reset_stub()
    _seed_big_files(worktree)
    STUB["script"] = [
        {"calls": [_call("read", {"filePath": f"big{i % 12}.txt", "offset": 1 + i // 12})]}
        for i in range(60)
    ] + [{"text": "ALL READ"}]
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=["read"]))
    trace = _FakeTrace()
    # context_limit 20000 tokens -> a 30000-char history budget
    # (fraction 0.5, 3 chars/token); compaction at 24000.
    result = await proc.send(
        _message("read everything", metadata={"context_limit": 20000}),
        trace=trace,
    )
    assert result.success, result.error
    assert result.output == "ALL READ"
    assert STUB["compactions"], "the run compacted at least once"
    main = STUB["requests"]
    main = [r for r in main if r not in STUB["compactions"]]
    texts = [json.dumps(r["messages"]) for r in main]
    assert not any("[sweave history note:" in t for t in texts), "the cap never slid"
    first = next(i for i, t in enumerate(texts) if "[sweave history summary:" in t)
    summary_msg = next(
        m["content"] for m in main[first]["messages"]
        if isinstance(m.get("content"), str) and "[sweave history summary:" in m["content"]
    )
    assert "SUMMARY: stub summary" in summary_msg
    assert "big0.txt" in summary_msg  # read before the compaction, named
    shares = [
        _shared_prefix_share(main[i - 1]["messages"], main[i]["messages"])
        for i in range(first + 1, len(main))
        # a step right after a later compaction re-cuts by design
        if "[sweave history summary:" in texts[i - 1]
        and json.dumps(main[i]["messages"][1]) == json.dumps(main[i - 1]["messages"][1])
    ]
    assert shares, "steps after the first compaction"
    assert sum(shares) / len(shares) >= 0.7, shares
    boundaries = [p for p in trace.of("step.boundary") if p.get("reason") == "compaction"]
    assert len(boundaries) == len(STUB["compactions"])


async def test_auto_compaction_emits_the_same_events(sidecar, worktree):
    """Visibility (slash-commands plan Task 1): an AUTOMATIC compaction
    emits the same phased events a manual one does — started (trigger
    auto), reasoning/text while the summary streams, done — on the raw
    SSE surface the Python side will consume in Task 3."""
    _reset_stub()
    _seed_big_files(worktree)
    STUB["compact_reasoning"] = "thinking about the summary"
    STUB["script"] = [
        {"calls": [_call("read", {"filePath": f"big{i % 12}.txt", "offset": 1 + i // 12})]}
        for i in range(60)
    ] + [{"text": "ALL READ"}]
    sid = "eng_compact_auto_events"
    events = await _stream_run(
        sidecar,
        _run_body(sid, worktree, composed_prompt="read everything", context_limit=20000),
    )
    assert _terminal(events, "done")
    assert STUB["compactions"], "the run compacted at least once"
    comps = _compaction_events(events)
    phases = [c.get("phase") for c in comps]
    n_compactions = len(STUB["compactions"])
    assert phases.count("started") == n_compactions
    started = [c for c in comps if c.get("phase") == "started"]
    assert all(c["trigger"] == "auto" for c in started)
    assert not any("focus" in c for c in started)  # no focus on the auto path
    # Each compaction's summary call streamed the reasoning then the
    # summary (the joins carry one copy per compaction — an automatic
    # compaction may re-fire on a long run).
    reasoning = [c for c in comps if c.get("phase") == "reasoning"]
    assert reasoning and "".join(c["text"] for c in reasoning) == STUB["compact_reasoning"] * n_compactions
    texts = [c for c in comps if c.get("phase") == "text"]
    assert texts and "".join(c["text"] for c in texts) == STUB["compact_reply"] * n_compactions
    dones = [c for c in comps if c.get("phase") == "done"]
    assert len(dones) == n_compactions
    assert all(d["coveredMessages"] > 0 for d in dones)
    # started -> reasoning/text -> done, in order, per compaction.
    order = [p for p in phases if p in ("started", "reasoning", "text", "done")]
    assert order.index("started") < order.index("done")
    # The cost record still rides step.boundary (the watcher counts it).
    sse_boundaries = [e for e in events if e.get("event") == "step.boundary" and e.get("reason") == "compaction"]
    assert len(sse_boundaries) == len(STUB["compactions"])


@needs_node
async def test_failed_summary_call_falls_back_and_the_turn_goes_on(sidecar, worktree):
    """A summary call that fails never fails the turn: the compaction
    falls back to the assistant's own notes plus the files list, and
    says so in the summary."""
    _reset_stub()
    STUB["compact_fail"] = True
    _seed_big_files(worktree)
    STUB["script"] = [
        {"text": f"note {i}", "calls": [_call("read", {"filePath": f"big{i % 12}.txt"})]}
        for i in range(40)
    ] + [{"text": "ALL READ"}]
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=["read"]))
    trace = _FakeTrace()
    result = await proc.send(
        _message("read everything", metadata={"context_limit": 20000}),
        trace=trace,
    )
    assert result.success, result.error
    assert result.output.endswith("ALL READ")
    assert STUB["compactions"]
    texts = [json.dumps(r["messages"]) for r in STUB["requests"] if r not in STUB["compactions"]]
    summarized = [t for t in texts if "[sweave history summary:" in t]
    assert summarized
    assert "No model summary: the summary call failed" in summarized[-1]
    assert "big0.txt" in summarized[-1]
    boundaries = [p for p in trace.of("step.boundary") if p.get("reason") == "compaction"]
    assert boundaries and all(p["compaction"]["fallback"] for p in boundaries)


# ---------------------------------------------------------------------------
# Manual compaction: the /run `compact` field + visible `compaction`
# events (slash-commands plan Task 1). A compact run goes through the
# raw /run surface (httpx): the Python harness forwards `compact` in
# Task 3; the engine owns the field from Task 1.
# ---------------------------------------------------------------------------


def _run_body(session_id: str, worktree: Path, **overrides) -> dict:
    """A minimal valid /run body against the stubbed openrouter base."""
    return {
        "session_id": session_id,
        "composed_prompt": "do the task",
        "tools": ["read"],
        "permission_map": {},
        "model": {"provider": "openrouter", "model_id": "test-model"},
        "turn_timeout": 60,
        "cwd": str(worktree),
        **overrides,
    }


async def _stream_run(sidecar: str, body: dict) -> list[dict]:
    """POST /run, return every SSE event as a dict (in wire order)."""
    events: list[dict] = []
    async with httpx.AsyncClient(base_url=sidecar, timeout=60.0) as client:
        async with client.stream("POST", "/run", json=body) as resp:
            assert resp.status_code == 200, resp.status_code
            async for line in resp.aiter_lines():
                if line.startswith("data:"):
                    events.append(json.loads(line[5:]))
    return events


def _terminal(events: list[dict], name: str) -> dict:
    """The one `name` terminal event (done / error) of a run."""
    found = [e for e in events if e.get("event") == name]
    assert found, f"no {name} event in {[e.get('event') for e in events]}"
    return found[-1]


def _compaction_events(events: list[dict]) -> list[dict]:
    return [e for e in events if e.get("event") == "compaction"]


async def _build_session(sidecar: str, worktree: Path, session_id: str, steps: int) -> int:
    """Run a scripted session of `steps` read-steps (the raw /run
    surface, same one the compact run itself uses). Returns only after
    the journal on disk carries the setup turn's appends, and returns
    the journal's message count (the pre-compact baseline)."""
    STUB["script"] = [
        {"calls": [_call("read", {"filePath": f"big{i % 12}.txt", "offset": 1 + i // 12})]}
        for i in range(steps)
    ] + [{"text": "SETUP DONE"}]
    events = await _stream_run(
        sidecar, _run_body(session_id, worktree, composed_prompt="read everything")
    )
    assert _terminal(events, "done")
    # 1 (user) + 2*steps (each read step's assistant+tool) + 1 (final).
    journal = await _journal_settled(session_id, _msgs_at_least(2 * steps + 2))
    assert journal["messages"], "the journal never flushed the setup turn"
    return len(journal["messages"])


async def test_compact_run_compacts_without_a_user_message(sidecar, worktree):
    """A /run with `compact: {}` and an empty composed_prompt compacts
    on request: no user message lands in the journal, the run ends
    done, and the compaction events stream started -> text -> done."""
    _reset_stub()
    _seed_big_files(worktree)
    sid = "eng_compact_manual"
    n_before = await _build_session(sidecar, worktree, sid, steps=6)

    body = _run_body(sid, worktree, composed_prompt="", compact={})
    events = await _stream_run(sidecar, body)
    assert _terminal(events, "done")
    # No user message was appended for the compact run: `done` names no
    # prompt unit (user_message_id is null).
    assert _terminal(events, "done").get("user_message_id") is None
    comps = _compaction_events(events)
    assert [c.get("phase") for c in comps][:1] == ["started"]
    assert comps[0]["trigger"] == "manual"
    assert comps[0]["id"]
    texts = [c for c in comps if c.get("phase") == "text"]
    assert texts, "the summary streamed as compaction text events"
    # Every phase of one compaction carries its id (the plan's
    # interface): a consumer pairs deltas with their block by id.
    assert {c.get("id") for c in comps} == {comps[0]["id"]}
    done = [c for c in comps if c.get("phase") == "done"]
    assert len(done) == 1
    assert done[0]["coveredMessages"] > 0
    assert done[0]["summary"] == STUB["compact_reply"]
    assert done[0]["fallback"] is False
    # The journal gained NO user message: the compaction record only.
    # (The settled read waits out the writeShardAsync that persists it.)
    after = await _journal_settled(sid, _has_compactions(1))
    assert len(after["messages"]) == n_before
    assert not any(m["role"] == "user" for m in after["messages"][n_before:])
    assert len(after["compactions"]) == 1
    # The stub saw exactly one compaction request.
    assert len(STUB["compactions"]) == 1


async def test_compact_focus_reaches_the_summary_request(sidecar, worktree):
    """`compact.focus` is appended to the summary instruction: the
    recorded compaction request's last message carries the focus text."""
    _reset_stub()
    _seed_big_files(worktree)
    sid = "eng_compact_focus"
    await _build_session(sidecar, worktree, sid, steps=6)
    body = _run_body(
        sid, worktree, composed_prompt="", compact={"focus": "keep the API decisions"}
    )
    events = await _stream_run(sidecar, body)
    assert _terminal(events, "done")
    assert STUB["compactions"], "the compaction request fired"
    last = STUB["compactions"][-1]["messages"][-1]["content"]
    assert "keep the API decisions" in last
    # started carries the focus verbatim.
    started = [c for c in _compaction_events(events) if c.get("phase") == "started"]
    assert started and started[0]["focus"] == "keep the API decisions"


async def test_compact_with_nothing_to_cover_is_skipped(sidecar, worktree):
    """A compact run on a session with nothing to cover (one exchange)
    emits one `skipped` compaction event, records nothing, ends done."""
    _reset_stub()
    sid = "eng_compact_skipped"
    body = _run_body(sid, worktree, composed_prompt="first task")
    events = await _stream_run(sidecar, body)
    assert _terminal(events, "done")
    assert len(STUB["compactions"]) == 0
    events = await _stream_run(
        sidecar, _run_body(sid, worktree, composed_prompt="", compact={})
    )
    assert _terminal(events, "done")
    comps = _compaction_events(events)
    assert len(comps) == 1
    assert comps[0]["phase"] == "skipped"
    assert comps[0]["reason"] == "nothing to compact"
    # Ground truth: nothing was recorded on the engine session.
    # Positive signal first: the setup turn's two messages flushed.
    journal = await _journal_settled(sid, _msgs_at_least(2))
    assert journal.get("compactions") in (None, [])


async def test_failed_manual_summary_falls_back(sidecar, worktree):
    """A failed summary call on a manual compaction falls back to the
    assistant's notes: `done.fallback: true`, the run still ends done."""
    _reset_stub()
    STUB["compact_fail"] = True
    _seed_big_files(worktree)
    sid = "eng_compact_fallback"
    await _build_session(sidecar, worktree, sid, steps=6)
    body = _run_body(sid, worktree, composed_prompt="", compact={})
    events = await _stream_run(sidecar, body)
    assert _terminal(events, "done")
    done = [c for c in _compaction_events(events) if c.get("phase") == "done"]
    assert len(done) == 1
    assert done[0]["fallback"] is True
    assert "No model summary" in done[0]["summary"]
    # The record landed on the engine session (writeShardAsync persists
    # it; the settled read waits that out).
    after = await _journal_settled(sid, _has_compactions(1))
    assert len(after["compactions"]) == 1


async def test_abort_during_a_manual_compaction_records_nothing(sidecar, worktree):
    """Review Focus 4: an abort mid-summary-call records no compaction
    and leaves the session usable (a following normal /run succeeds)."""
    _reset_stub()
    _seed_big_files(worktree)
    sid = "eng_compact_abort"
    n_before = await _build_session(sidecar, worktree, sid, steps=6)

    STUB["compact_delay"] = threading.Event()
    run_task = asyncio.create_task(
        _stream_run(sidecar, _run_body(sid, worktree, composed_prompt="", compact={}))
    )
    # Wait until the stub holds the compaction reply open (the request
    # is recorded the moment it arrives), then abort mid-call.
    for _ in range(100):
        if STUB["compactions"]:
            break
        await asyncio.sleep(0.05)
    assert STUB["compactions"], "the compaction request reached the stub"
    async with httpx.AsyncClient(base_url=sidecar, timeout=10.0) as client:
        resp = await client.post("/abort", json={"session_id": sid})
        assert resp.status_code == 200
        assert resp.json()["outcome"] == "acknowledged"
    STUB["compact_delay"].set()
    events = await asyncio.wait_for(run_task, timeout=30)
    # The turn ended in the error path (aborted), not done.
    assert any(e.get("event") == "error" for e in events)
    # Ground truth: no compaction record on the engine session. The
    # abort path adds no journal entry of its own, so the settled read
    # (expect the pre-compact count) settles fast.
    after = await _journal_settled(sid, _msgs_at_least(n_before))
    assert after.get("compactions") in (None, []), (
        "an aborted compaction records nothing"
    )
    # The session is usable: a following normal /run succeeds.
    STUB["script"] = [{"text": "BACK ON TRACK"}]
    follow = await _stream_run(sidecar, _run_body(sid, worktree, composed_prompt="carry on"))
    assert _terminal(follow, "done")
    final = await _journal_settled(sid, _msgs_at_least(n_before + 3))
    assert final.get("compactions") in (None, [])
    assert len(final["messages"]) > n_before


async def test_bad_compact_field_is_400(sidecar):
    """`compact` must be an object with an optional string `focus`
    (<= 2000 chars): anything else is a named 400, no session minted."""
    import uuid

    async def one(payload_sid, compact):
        async with httpx.AsyncClient(base_url=sidecar, timeout=10.0) as client:
            resp = await client.post(
                "/run",
                json=_run_body(payload_sid, Path("."), composed_prompt="", compact=compact),
            )
            assert resp.status_code == 400
            assert "bad:compact" in resp.json()["reason"]

    await one(f"eng_bad_{uuid.uuid4().hex[:8]}", "x")
    await one(f"eng_bad_{uuid.uuid4().hex[:8]}", {"focus": "a" * 2001})


# ---------------------------------------------------------------------------
# Git read-only tool (GIT_READ_TOOL plan, 2026-09-15)
# ---------------------------------------------------------------------------


@needs_node
async def test_git_unknown_verb_rejected_without_spawn(sidecar, worktree):
    _reset_stub()
    STUB["script"] = [
        {"calls": [_call("git", {"verb": "stash"})]},
        {"text": "RECOVERED"},
    ]
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=["git"]))
    trace = _FakeTrace()
    result = await proc.send(_message("stash it"), trace=trace)
    assert result.success, result.error
    failed = trace.of("tool.failed")
    assert len(failed) == 1 and failed[0]["tool"] == "git"
    assert "rejected: unknown git verb" in failed[0]["state"]["error"]


@needs_node
async def test_git_danger_flags_denied(sidecar, worktree):
    for bad in (["--upload-pack"], ["-c", "x=1"], ["--exec", "x"], ["--config", "x"]):
        _reset_stub()
        STUB["script"] = [
            {"calls": [_call("git", {"verb": "log", "args": bad})]},
            {"text": "RECOVERED"},
        ]
        from sweave.harness.engine import SweaveEngineHarness

        proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=["git"]))
        trace = _FakeTrace()
        result = await proc.send(_message("sneaky log"), trace=trace)
        assert result.success, result.error
        failed = trace.of("tool.failed")
        assert len(failed) == 1, bad
        assert "rejected: git flag denied" in failed[0]["state"]["error"], bad


@needs_node
async def test_git_log_defaults_and_explicit_wins(sidecar, worktree):
    import subprocess

    subprocess.run(["git", "init", "-q"], cwd=worktree, check=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=worktree, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=worktree, check=True)
    (worktree / "f.txt").write_text("one\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=worktree, check=True)
    subprocess.run(["git", "commit", "-qm", "first"], cwd=worktree, check=True)
    for i in range(30):
        (worktree / "f.txt").write_text(f"one-{i}\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=worktree, check=True)
        subprocess.run(["git", "commit", "-qm", f"c{i}"], cwd=worktree, check=True)
    _reset_stub()
    STUB["script"] = [
        {"calls": [_call("git", {"verb": "log", "args": []})]},
        {"calls": [_call("git", {"verb": "log", "args": ["-n", "1", "--oneline"]})]},
        {"text": "LOG DONE"},
    ]
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=["git"]))
    trace = _FakeTrace()
    result = await proc.send(_message("check history"), trace=trace)
    assert result.success, result.error
    outs = [p["state"]["output"].replace("\r\n", "\n") for p in trace.of("tool.completed")]
    assert len(outs) == 2
    assert len(outs[0].strip().splitlines()) == 20  # default -n 20 --oneline
    assert len(outs[1].strip().splitlines()) == 1  # explicit wins


@needs_node
async def test_git_non_repo_cwd_fails_loud(sidecar, tmp_path):
    _reset_stub()
    STUB["script"] = [
        {"calls": [_call("git", {"verb": "status", "args": ["--porcelain"]})]},
        {"text": "RECOVERED"},
    ]
    from sweave.harness.engine import SweaveEngineHarness

    bare = tmp_path / "not-a-repo"
    bare.mkdir()
    proc = await SweaveEngineHarness().spawn(_spec(bare, tools=["git"]))
    trace = _FakeTrace()
    result = await proc.send(_message("git status here"), trace=trace)
    assert result.success, result.error
    failed = trace.of("tool.failed")
    assert len(failed) == 1 and failed[0]["tool"] == "git"
    assert "not a git repository" in failed[0]["state"]["error"]
    assert "git" in failed[0]["state"]["error"]


@needs_node
async def test_git_oversized_head_cut_and_small_byte_identical(sidecar, worktree):
    import subprocess

    subprocess.run(["git", "init", "-q"], cwd=worktree, check=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=worktree, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=worktree, check=True)
    (worktree / "big.txt").write_text("y\n" * 40_000, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=worktree, check=True)
    subprocess.run(["git", "commit", "-qm", "big"], cwd=worktree, check=True)
    subprocess.run(
        ["git", "show", "HEAD:big.txt"], cwd=worktree, capture_output=True, text=True, check=True
    ).stdout.strip()
    _reset_stub()
    STUB["script"] = [
        {"calls": [_call("git", {"verb": "show", "args": ["HEAD:big.txt"]})]},
        {"calls": [_call("git", {"verb": "status", "args": ["--porcelain"]})]},
        {"text": "GIT DONE"},
    ]
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=["git"]))
    trace = _FakeTrace()
    result = await proc.send(_message("inspect the repo"), trace=trace)
    assert result.success, result.error
    outs = [p["state"]["output"] for p in trace.of("tool.completed")]
    assert len(outs) == 2
    assert len(outs[0]) <= 32768 + 200  # head-cut via capResult
    assert "[truncated" in outs[0]
    assert outs[1].strip() == ""  # clean status: small output byte-identical


@needs_node
async def test_no_progress_trips_early(sidecar, worktree):
    """Stuckness trip: alternating failing calls dodge the identical-
    call doom guard but five straight all-failed iterations fail fast
    with ``no_progress`` instead of burning to the ceiling."""
    _reset_stub()
    cmds = ["exit 1", "exit 2"]
    STUB["script"] = (
        [{"calls": [_call("bash", {"command": cmds[i % 2]})]} for i in range(8)]
        + [{"text": "NEVER REACHED"}]
    )
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=["bash"]))
    trace = _FakeTrace()
    result = await proc.send(_message("run failing commands"), trace=trace)
    assert not result.success
    assert "no_progress" in (result.error or "")
    assert len(STUB["requests"]) == 5
    handoffs = [p for p in trace.of("step.boundary") if "handoff" in p]
    assert len(handoffs) == 1
    assert handoffs[0]["reason"] == "no_progress"


@needs_node
async def test_doom_rejections_feed_the_streak(sidecar, worktree):
    """Identical repeats hit the doom guard (rejected without
    executing), and those rejections count as failures: a model that
    ignores five straight 'try a different approach' tells trips
    ``no_progress`` instead of rattling to the ceiling."""
    _reset_stub()
    same = {"calls": [_call("read", {"filePath": "notes.txt"})]}
    STUB["script"] = [dict(same) for _ in range(10)] + [{"text": "NEVER REACHED"}]
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=["read"]))
    trace = _FakeTrace()
    result = await proc.send(_message("read the same file forever"), trace=trace)
    assert not result.success
    assert "no_progress" in (result.error or "")
    assert len(STUB["requests"]) < 10


# ---------------------------------------------------------------------------
# Edit close-match hint (EDIT_HINT_PLAN, 2026-09-16)
# ---------------------------------------------------------------------------


@needs_node
async def test_edit_crlf_near_miss_names_lines(sidecar, worktree):
    """MIXED-EOL file + LF oldString: the failure names the
    line-ending cause + lines (hint-only: the file is untouched); a
    resent CRLF-exact oldString then applies. Refined 2026-11-23
    (EDIT_HINT_PLAN amendment): only a mixed file still gets the hint;
    a pure-CRLF file translates EOL (next test)."""
    (worktree / "crlf.txt").write_bytes(b"line one\r\nline two\r\nline three\n")
    _reset_stub()
    STUB["script"] = [
        {"calls": [_call("edit", {"filePath": "crlf.txt", "oldString": "line two\n", "newString": "LINE TWO\n"})]},
        {"calls": [_call("edit", {"filePath": "crlf.txt", "oldString": "line two\r\n", "newString": "LINE TWO\r\n"})]},
        {"text": "HINT DONE"},
    ]
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=["read", "edit"]))
    trace = _FakeTrace()
    result = await proc.send(_message("fix the line endings"), trace=trace)
    assert result.success, result.error
    assert result.output == "HINT DONE"
    failed = trace.of("tool.failed")
    assert len(failed) == 1 and failed[0]["tool"] == "edit"
    err = failed[0]["state"]["error"]
    assert "line-ending mismatch" in err
    assert "lines 2-2" in err
    assert "CRLF" in err
    assert (worktree / "crlf.txt").read_bytes() == b"line one\r\nLINE TWO\r\nline three\n"


@needs_node
async def test_edit_pure_crlf_applies_lf_text_in_file_eol(sidecar, worktree):
    """Pure-CRLF file + LF oldString/newString: the edit applies in
    the file's own line endings on the first call (the file owns its
    EOL; EDIT_HINT_PLAN amendment 2026-11-23)."""
    (worktree / "crlf.txt").write_bytes(b"line one\r\nline two\r\nline three\r\n")
    _reset_stub()
    STUB["script"] = [
        {"calls": [_call("edit", {"filePath": "crlf.txt", "oldString": "line two\n", "newString": "LINE TWO\n"})]},
        {"text": "EOL DONE"},
    ]
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=["read", "edit"]))
    trace = _FakeTrace()
    result = await proc.send(_message("edit it"), trace=trace)
    assert result.success, result.error
    assert result.output == "EOL DONE"
    assert trace.of("tool.failed") == []
    assert (worktree / "crlf.txt").read_bytes() == b"line one\r\nLINE TWO\r\nline three\r\n"


@needs_node
async def test_edit_whitespace_near_miss_shows_region(sidecar, worktree):
    """Indentation-only miss: the failure names the closest region
    with visible whitespace (hint-only: the file is untouched) and
    stays capped."""
    (worktree / "indented.txt").write_text(
        "def f():\n    return 1\n", encoding="utf-8", newline="\n"
    )
    _reset_stub()
    STUB["script"] = [
        {"calls": [_call("edit", {"filePath": "indented.txt", "oldString": "def f():\n  return 1\n", "newString": "def f():\n  return 2\n"})]},
        {"text": "HINT DONE"},
    ]
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=["read", "edit"]))
    trace = _FakeTrace()
    result = await proc.send(_message("fix the indent"), trace=trace)
    assert result.success, result.error
    failed = trace.of("tool.failed")
    assert len(failed) == 1 and failed[0]["tool"] == "edit"
    err = failed[0]["state"]["error"]
    assert "closest region lines 1-2" in err
    assert "·" in err  # visible-whitespace rendering, not a bare claim
    assert len(err) < 3000  # region cap (~20 lines / 2K chars + framing)
    assert (worktree / "indented.txt").read_text(encoding="utf-8") == "def f():\n    return 1\n"


@needs_node
async def test_edit_far_miss_stays_bare(sidecar, worktree):
    """Genuinely absent oldString: the exact contract string is
    preserved verbatim (a hint would mislead — the model is in the
    wrong place)."""
    _reset_stub()
    STUB["script"] = [
        {"calls": [_call("edit", {"filePath": "notes.txt", "oldString": "no such content anywhere", "newString": "x"})]},
        {"text": "HINT DONE"},
    ]
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=["read", "edit"]))
    trace = _FakeTrace()
    result = await proc.send(_message("edit nothing"), trace=trace)
    assert result.success, result.error
    failed = trace.of("tool.failed")
    assert len(failed) == 1 and failed[0]["tool"] == "edit"
    assert failed[0]["state"]["error"] == "edit: oldString not found in file"


@needs_node
async def test_v5_harness_asks_the_spend_gate_before_each_call(sidecar, worktree):
    """Protocol v5 end to end: the harness sends ``spend_gate: true`` for
    a delegation, and the real sidecar asks the gate before every
    provider call — the first ask carries ``at_start``."""
    _reset_stub()
    STUB["spend_gates"] = []
    STUB["script"] = [
        {"calls": [_call("read", {"filePath": "notes.txt"})]},
        {"text": "GATED"},
    ]
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(_spec(worktree, tools=["read"]))
    result = await proc.send(
        _message("read it", metadata={"delegation_id": "dlg-spend-1"}), trace=_FakeTrace()
    )
    assert result.success and result.output == "GATED", result.error
    gates = STUB["spend_gates"]
    assert [g["at_start"] for g in gates] == [True, False]
    assert all(g["delegation_id"] == "dlg-spend-1" for g in gates)
