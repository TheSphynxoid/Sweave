"""Engine Zen-slice tests: opencode provider on the native engine.

Hermetic twin of the Go file: a localhost stub plays the Zen gateway
(OpenAI-compatible `/chat/completions`). Same gateway family as Go,
different paths (`/zen/v1/*`); gpt → responses, claude → messages,
gemini → google-gated, compatible attempted.
"""

from __future__ import annotations

import json
import os
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from tests.sidecars import (
    read_port_line,
    spawn_sidecar,
    stop_sidecar,
    wait_for_health,
)

node_missing = shutil.which("node") is None
needs_node = pytest.mark.skipif(node_missing, reason="node not on PATH")

HITS: list[dict] = []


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

    def do_POST(self):
        # Always drain the body: an unread body stays in the socket buffer and
        # the next keep-alive request on this connection parses as
        # `{"model":...}POST` -> 501 (the phantom provider-stub failure).
        req = self._read_json()
        if self.path == "/chat/completions":
            HITS.append(
                {
                    "auth": self.headers.get("Authorization", ""),
                    "model": req.get("model", ""),
                }
            )
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            try:
                self.wfile.write(
                    _sse_chunk({"choices": [{"delta": {"content": "ZEN OK"}}]})
                )
                self.wfile.flush()
                self.wfile.write(
                    _sse_chunk(
                        {
                            "choices": [{"delta": {}}],
                            "usage": {"prompt_tokens": 7, "completion_tokens": 2},
                        }
                    )
                )
                self.wfile.flush()
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
            except (ConnectionResetError, BrokenPipeError):
                pass
            return
        HITS.append({"transport_attempt": self.path})
        body = json.dumps({"error": "stub: unknown POST " + self.path}).encode()
        self.send_response(404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (ConnectionResetError, BrokenPipeError):
            pass


@pytest.fixture(scope="module")
def stub_url():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{port}"
    server.shutdown()


@pytest.fixture(scope="module")
def sidecar(stub_url, tmp_path_factory):
    if node_missing:
        pytest.skip("node not on PATH")
    home = tmp_path_factory.mktemp("zen-fake-home")
    data_dir = tmp_path_factory.mktemp("zen-data")
    repo_root = Path(__file__).resolve().parents[1]
    proc = spawn_sidecar(
        ["node", str(repo_root / "sweave-engine" / "src" / "serve.js"), "--port", "0", "--data-dir", str(data_dir)],
        env={
            **os.environ,
            "HOME": str(home),
            "USERPROFILE": str(home),
            "SWEAVE_ENGINE_BASE_OPENCODE": stub_url,
            "SWEAVE_ENGINE_KEY_OPENCODE": "test-zen-key",
            "SWEAVE_API_URL": stub_url,
            "SWEAVE_MCP_TOKEN": "stub-token",
        },
    )
    line = read_port_line(proc)
    assert line.startswith("SWEAVE_ENGINE_PORT="), line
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


def _spec(model: str):
    from sweave.harness.base import AgentSpec

    return AgentSpec(
        name="worker",
        role="specialist",
        model=model,
        system_prompt="",
        worktree_path=Path("."),
        memory_bank="session-zen",
        tools=[],
        harness="sweave-engine",
    )


def _message(text: str):
    from sweave.harness.base import Message

    return Message(type="user", content=text, metadata={})


class _Trace:
    def __init__(self):
        self.events = []

    def append(self, name, payload):
        self.events.append((name, payload))


@needs_node
async def test_zen_free_model_turn(sidecar, stub_url):
    """deepseek-v4-flash-free: Bearer key + model id reach Zen."""
    HITS.clear()
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(
        _spec("opencode/deepseek-v4-flash-free")
    )
    trace = _Trace()
    result = await proc.send(_message("say ZEN OK"), trace=trace)
    assert result.success, result.error
    assert result.output == "ZEN OK"
    assert len(HITS) == 1
    assert HITS[0]["auth"] == "Bearer test-zen-key"
    assert HITS[0]["model"] == "deepseek-v4-flash-free"
    assert len([p for n, p in trace.events if n == "tokens_used"]) == 1


@needs_node
async def test_zen_gpt_flavor_names_its_transport(sidecar, stub_url):
    """A responses-flavor model IS called on /responses; a gateway
    that does not serve it fails loud naming the transport.

    Was named ``..._rejected_before_provider``/``..._rejected`` and
    asserted ``HITS == []``, implying a turn-start rejection with no
    provider hit. There is no such gate for an implemented transport:
    the request goes out and the gateway answers. It passed for the
    wrong reason — the stub 404s and the flavor name leaked in
    through the URL. See the go twin for the longer version.
    """
    HITS.clear()
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(_spec("opencode/gpt-5.4-mini"))
    result = await proc.send(_message("hi"), trace=_Trace())
    assert not result.success
    error = result.error or ""
    assert "responses transport" in error, error
    assert "POST /responses" in error, error
    assert HITS == [{"transport_attempt": "/responses"}], HITS


@needs_node
async def test_zen_claude_flavor_names_its_transport(sidecar, stub_url):
    """Claude is a messages-flavor model: called on /messages, and a
    gateway without that endpoint fails loud naming the transport."""
    HITS.clear()
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(_spec("opencode/claude-sonnet-4-5"))
    result = await proc.send(_message("hi"), trace=_Trace())
    assert not result.success
    error = result.error or ""
    assert "messages transport" in error, error
    assert "POST /messages" in error, error
    assert HITS == [{"transport_attempt": "/messages"}], HITS


@needs_node
async def test_zen_gemini_flavor_rejected_before_provider(sidecar, stub_url):
    """The google flavor has NO transport, so this one IS a real
    turn-start rejection: named, and the provider is never called."""
    HITS.clear()
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(_spec("opencode/gemini-3.5-flash"))
    result = await proc.send(_message("hi"), trace=_Trace())
    assert not result.success
    assert "google" in (result.error or "")
    assert HITS == []
