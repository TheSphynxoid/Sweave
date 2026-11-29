"""Engine permission gate: it BLOCKS, and a foreign ask cannot unblock it.

Reproduces and pins the engine-path cross-talk (the unasserted consumer
of the one-record-per-delegation escalation slot):

* ``POST /api/engine/permission`` (``sweave/web/routers/engine.py``)
  claims the slot WITHOUT checking who occupies it, unlike
  ``permission_bridge.resolve_hijack_request`` which refuses an
  occupied slot;
* the answer poll (``sweave-engine/src/sweave.js``) is keyed on
  ``delegation_id`` ALONE and treats a missing/empty response as
  ``"once"`` (allow).

So while a permission ask is live, ANY second writer on the same
delegation_id (the orchestrator's own blocking ``ask_human`` question,
which POSTs to ``/api/delegations/{id}/escalate`` and unconditionally
``create()``s) replaces the engine's record. The human then answers the
card they can actually see, and the gated tool call runs on that
answer — a read outside the worktree proceeds with no human ever
approving an outside path.

These tests drive the REAL sidecar against the REAL ``EscalationStore``
and the REAL ``resolve_engine_permission`` (not a stub), so the
overwrite is genuine store behaviour. ``test_engine_tools.py`` cannot see
this: its stub answers the poll from a fixed dict and never lets a
second writer take the slot.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from tests.sidecars import read_port_line, spawn_sidecar, stop_sidecar, wait_for_health

node_missing = shutil.which("node") is None
needs_node = pytest.mark.skipif(node_missing, reason="node not on PATH")

STATE: dict = {"store": None, "script": []}


def _sse(obj: dict) -> bytes:
    return f"data: {json.dumps(obj)}\n\n".encode()


class _Handler(BaseHTTPRequestHandler):
    """Provider + the two Sweave endpoints the permission round-trip uses.

    The Sweave side delegates to the PRODUCTION code paths
    (``resolve_engine_permission``) so the store semantics under test
    are the real ones.
    """

    protocol_version = "HTTP/1.1"

    def log_message(self, *a):  # quiet
        pass

    def handle_one_request(self):
        # These tests deliberately cancel a turn that is blocked polling
        # us, so the client socket dies mid-request. That is the test
        # doing its job, not a server fault - without this the
        # socketserver thread prints a ConnectionResetError traceback
        # that buries the real pytest summary.
        try:
            super().handle_one_request()
        except (ConnectionResetError, BrokenPipeError):
            self.close_connection = True

    def _read_json(self):
        n = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(n) if n else b"{}"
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
        parts = self.path.split("/")
        if len(parts) > 3 and parts[-1] == "escalation":
            did = parts[3]
            rec = asyncio.run(STATE["store"].get(delegation_id=did))
            if rec is None:
                return self._send(404, {"detail": "not found"})
            return self._send(200, rec)
        return self._send(404, {"detail": "unknown GET " + self.path})

    def do_POST(self):
        body = self._read_json()
        if self.path == "/api/engine/spend-gate":  # protocol v5: no limit armed
            return self._send(200, {"verdict": "go", "code": None, "reason": "", "spent_usd": None, "limit_usd": None})
        if self.path == "/api/engine/permission":
            from sweave.web.routers.engine import resolve_engine_permission

            out = asyncio.run(
                resolve_engine_permission(body, escalation_store=STATE["store"])
            )
            return self._send(200, out)
        if self.path == "/chat/completions":
            if not body.get("messages"):
                return self._send(
                    400, {"error": {"message": "no messages", "code": 400}}
                )
            step = STATE["script"].pop(0) if STATE["script"] else {"text": "DONE"}
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            try:
                if step.get("text"):
                    self.wfile.write(
                        _sse({"choices": [{"delta": {"content": step["text"]}}]})
                    )
                for i, call in enumerate(step.get("calls", [])):
                    self.wfile.write(
                        _sse(
                            {
                                "choices": [
                                    {
                                        "delta": {
                                            "tool_calls": [
                                                {
                                                    "index": i,
                                                    "id": f"call_{i}",
                                                    "type": "function",
                                                    "function": {
                                                        "name": call["name"],
                                                        "arguments": json.dumps(
                                                            call.get("args", {})
                                                        ),
                                                    },
                                                }
                                            ]
                                        }
                                    }
                                ]
                            }
                        )
                    )
                self.wfile.write(
                    _sse(
                        {
                            "choices": [{"delta": {}}],
                            "usage": {"prompt_tokens": 5, "completion_tokens": 2},
                        }
                    )
                )
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
            except (ConnectionResetError, BrokenPipeError):
                pass
            return
        return self._send(404, {"detail": "unknown POST " + self.path})


@pytest.fixture(scope="module")
def provider():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


@pytest.fixture(scope="module")
def store(tmp_path_factory):
    from sweave.runtime.escalation import EscalationStore

    s = EscalationStore(base_dir=tmp_path_factory.mktemp("engine-perm-esc"))
    STATE["store"] = s
    yield s
    STATE["store"] = None


@pytest.fixture(scope="module")
def sidecar(tmp_path_factory, provider):
    if node_missing:
        pytest.skip("node not on PATH")
    data_dir = tmp_path_factory.mktemp("engine-perm-data")
    repo_root = Path(__file__).resolve().parents[1]
    proc = spawn_sidecar(
        [
            "node",
            str(repo_root / "sweave-engine" / "src" / "serve.js"),
            "--port",
            "0",
            "--data-dir",
            str(data_dir),
        ],
        env={
            **os.environ,
            "SWEAVE_API_URL": provider,
            "SWEAVE_ENGINE_BASE_OPENROUTER": provider,
            "SWEAVE_MCP_TOKEN": "stub-token",
        },
    )
    line = read_port_line(proc)
    assert line.startswith("SWEAVE_ENGINE_PORT=")
    url = f"http://127.0.0.1:{line.split('=', 1)[1]}"
    wait_for_health(url)
    saved = os.environ.get("SWEAVE_ENGINE_URL")
    os.environ["SWEAVE_ENGINE_URL"] = url
    try:
        yield url
    finally:
        if saved is None:
            os.environ.pop("SWEAVE_ENGINE_URL", None)
        else:
            os.environ["SWEAVE_ENGINE_URL"] = saved
        stop_sidecar(proc)


def _outside_file(tmp_path, tag: str) -> Path:
    """A file OUTSIDE the turn cwd (== spec.worktree_path == tmp_path)."""
    d = tmp_path.parent / (tmp_path.name + f"-outside-{tag}")
    d.mkdir(exist_ok=True)
    f = d / "secret.txt"
    f.write_text("secret\n", encoding="utf-8")
    return f


def _spec(worktree: Path):
    from sweave.harness.base import AgentSpec

    return AgentSpec(
        name="worker",
        role="specialist",
        model="openrouter/test-model",
        system_prompt="",
        worktree_path=worktree,
        memory_bank="session-tools",
        tools=["read"],
        harness="sweave-engine",
    )


async def _wait_for_pending(store, did: str, *, tries: int = 60) -> dict | None:
    rec = None
    for _ in range(tries):
        await asyncio.sleep(0.25)
        rec = await store.get(delegation_id=did)
        if rec and rec.get("status") == "pending":
            return rec
    return rec


@needs_node
async def test_permission_ask_blocks_the_gated_tool_until_answered(
    sidecar, store, tmp_path
):
    """CONTROL: an unanswered ask holds the gate. Never answered here."""
    from sweave.harness.base import Message
    from sweave.harness.engine import SweaveEngineHarness

    target = _outside_file(tmp_path, "block")
    STATE["script"] = [
        {"calls": [{"name": "read", "args": {"filePath": str(target)}}]},
        {"text": "READ IT"},
    ]
    proc = await SweaveEngineHarness().spawn(_spec(tmp_path))
    turn = asyncio.ensure_future(
        proc.send(
            Message(
                type="user",
                content="read it",
                metadata={
                    "permission_map": {"read": "allow", "external_directory": "ask"},
                    "delegation_id": "dlg-block",
                },
            )
        )
    )
    rec = await _wait_for_pending(store, "dlg-block")
    assert rec is not None and rec["kind"] == "permission", rec
    assert rec["status"] == "pending"
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(asyncio.shield(turn), timeout=8)
    turn.cancel()
    # Unanswered, the provider never got its post-tool step: the read
    # did not run.
    assert STATE["script"], "provider should still owe the post-tool step"


@needs_node
async def test_foreign_answer_does_not_unblock_the_gated_tool(
    sidecar, store, tmp_path
):
    """THE BUG: a second writer takes the slot; its answer must NOT grant.

    Pre-fix this returns "READ IT": the engine's poll read the foreign
    record, ``mapPermissionResponse("Postgres")`` yields ``"once"``, and
    the outside-cwd read executed with nobody approving it.
    """
    from sweave.harness.base import Message
    from sweave.harness.engine import SweaveEngineHarness

    target = _outside_file(tmp_path, "crosstalk")
    STATE["script"] = [
        {"calls": [{"name": "read", "args": {"filePath": str(target)}}]},
        {"text": "READ IT"},
    ]
    proc = await SweaveEngineHarness().spawn(_spec(tmp_path))

    async def _drive():
        return await proc.send(
            Message(
                type="user",
                content="read it",
                metadata={
                    "permission_map": {"read": "allow", "external_directory": "ask"},
                    "delegation_id": "dlg-crosstalk",
                },
            )
        )

    turn = asyncio.ensure_future(_drive())
    live = await _wait_for_pending(store, "dlg-crosstalk")
    assert live is not None and live["kind"] == "permission", live

    # A different writer claims the same one-record slot: the
    # orchestrator's own blocking ask_human question (create(), no
    # reuse key -> an unconditional overwrite).
    await store.create(
        delegation_id="dlg-crosstalk",
        question="UNRELATED: which database should I use?",
        options=["Postgres", "SQLite"],
        kind="question",
        audience="human",
    )
    # The human answers the card they can see - the foreign question.
    await store.answer(delegation_id="dlg-crosstalk", response="Postgres")

    # The foreign answer must NOT settle the gate: pre-fix the turn
    # completed here (returning "READ IT" - the outside-cwd read had
    # run on someone else's answer to a database question).
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(asyncio.shield(turn), timeout=10)
    turn.cancel()
    # And the tool never executed: the engine emits nothing for the read.
    assert target.read_text(encoding="utf-8").strip() == "secret"
    assert STATE["script"], "provider should still owe the post-tool step"
