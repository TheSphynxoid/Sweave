"""Engine Go-slice tests: opencode-go provider on the native engine.

Hermetic: a localhost stub plays the Go gateway
(OpenAI-compatible `/chat/completions`, records auth + model id).
The REAL sidecar executes; the REAL adapter drives it. No paid
quota, no network — the live probe (ox-alpha-free, $0) is a
separate, user-approved step.

Covers: chat-flavor turn (Bearer key, model id passthrough,
tokens_used), a gateway that does not serve a model's mapped
transport failing loud with that transport named, auth_missing with
no credential anywhere, explicit-key-beats-store order.
Responses-flavor routing lives in test_engine_responses.py (the old
rejection test for it was deleted when the responses transport landed
— its premise is false now, and it hung the file: the sidecar
attempted /responses against this stub, which only speaks
/chat/completions).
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
                    "stream": req.get("stream"),
                    "user_agent": self.headers.get("User-Agent", ""),
                    "session": self.headers.get("x-opencode-session", ""),
                }
            )
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            try:
                self.wfile.write(
                    _sse_chunk({"choices": [{"delta": {"content": "GO OK"}}]})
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
    home = tmp_path_factory.mktemp("go-fake-home")
    data_dir = tmp_path_factory.mktemp("go-data")
    repo_root = Path(__file__).resolve().parents[1]
    proc = spawn_sidecar(
        ["node", str(repo_root / "sweave-engine" / "src" / "serve.js"), "--port", "0", "--data-dir", str(data_dir)],
        env={
            **os.environ,
            "HOME": str(home),
            "USERPROFILE": str(home),  # node homedir() on Windows
            "SWEAVE_ENGINE_BASE_OPENCODE_GO": stub_url,
            "SWEAVE_ENGINE_KEY_OPENCODE_GO": "test-go-key",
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
        memory_bank="session-go",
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
async def test_go_chat_flavor_turn(sidecar, stub_url):
    """opencode-go chat model: Bearer key + model id reach the gateway."""
    HITS.clear()
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(_spec("opencode-go/ox-alpha-free"))
    trace = _Trace()
    result = await proc.send(_message("say GO OK"), trace=trace)
    assert result.success, result.error
    assert result.output == "GO OK"
    assert len(HITS) == 1
    assert HITS[0]["auth"] == "Bearer test-go-key"
    assert HITS[0]["model"] == "ox-alpha-free"
    assert HITS[0]["stream"] is True
    assert len([p for n, p in trace.events if n == "tokens_used"]) == 1


@needs_node
async def test_go_validated_client_headers_stable(sidecar, stub_url):
    """Go validated-client contract: own UA + stable x-opencode-session."""
    HITS.clear()
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(_spec("opencode-go/ox-alpha-free"))
    first = await proc.send(_message("one"), trace=_Trace())
    second = await proc.send(_message("two"), trace=_Trace())
    assert first.success and second.success
    assert len(HITS) == 2
    for hit in HITS:
        assert hit["user_agent"] == "sweave-engine/0.1.0"
        assert hit["session"].startswith("eng_")
    assert HITS[0]["session"] == HITS[1]["session"]


@needs_node
async def test_go_messages_flavor_names_its_transport(sidecar, stub_url):
    """A messages-flavor model IS called on /messages, and a gateway
    that does not serve it fails loud naming the transport.

    The test used to be named ``..._rejected_before_provider`` and
    asserted ``HITS == []``, which read as a turn-start rejection with
    no provider hit. There is no such gate: the messages transport is
    implemented, so the request goes out and the gateway answers. It
    passed for the wrong reason — the stub 404s on /messages and the
    word "messages" leaked in through the URL. The engine now names the
    transport in the error (retry.js providerHttpError is the single
    owner), which is the property worth pinning.
    """
    HITS.clear()
    from sweave.harness.engine import SweaveEngineHarness

    proc = await SweaveEngineHarness().spawn(_spec("opencode-go/minimax-m3"))
    result = await proc.send(_message("hi"), trace=_Trace())
    assert not result.success
    error = result.error or ""
    assert "messages transport" in error, error
    assert "POST /messages" in error, error
    # The provider was called, on the path its flavor maps to.
    assert HITS == [{"transport_attempt": "/messages"}], HITS


@needs_node
async def test_go_no_credential_is_auth_missing(sidecar, stub_url, monkeypatch):
    """No key in env AND no store entry: named auth_missing, no hit."""
    monkeypatch.delenv("SWEAVE_ENGINE_KEY_OPENCODE_GO", raising=False)
    monkeypatch.delenv("OPENCODE_GO_API_KEY", raising=False)
    # NOTE: the module sidecar was spawned WITH a test key in ITS env,
    # so this test drives a second sidecar whose HOME is empty (no
    # auth-store to bootstrap) and whose env carries no key.
    import tempfile

    from sweave.harness.engine import SweaveEngineHarness

    HITS.clear()
    empty_home = tempfile.mkdtemp(prefix="go-noauth-home-")
    repo_root = Path(__file__).resolve().parents[1]
    proc = spawn_sidecar(
        ["node", str(repo_root / "sweave-engine" / "src" / "serve.js"), "--port", "0"],
        env={
            **os.environ,
            "HOME": empty_home,
            "USERPROFILE": empty_home,
            "SWEAVE_ENGINE_BASE_OPENCODE_GO": stub_url,
            "SWEAVE_ENGINE_KEY_OPENCODE_GO": "",
            "OPENCODE_GO_API_KEY": "",
        },
    )
    try:
        line = read_port_line(proc)
        assert line.startswith("SWEAVE_ENGINE_PORT="), line
        url = f"http://127.0.0.1:{line.split('=', 1)[1]}"
        monkeypatch.setenv("SWEAVE_ENGINE_URL", url)
        engine_proc = await SweaveEngineHarness().spawn(
            _spec("opencode-go/ox-alpha-free")
        )
        result = await engine_proc.send(_message("hi"), trace=_Trace())
    finally:
        stop_sidecar(proc)
    assert not result.success
    assert "auth_missing" in (result.error or "")
    assert HITS == []


@needs_node
async def test_go_explicit_key_beats_store(sidecar, stub_url, tmp_path):
    """SWEAVE_ENGINE_KEY_* wins over the auth-store bootstrap."""
    from sweave.harness.engine import SweaveEngineHarness

    HITS.clear()
    proc = await SweaveEngineHarness().spawn(_spec("opencode-go/ox-alpha-free"))
    result = await proc.send(_message("hi"), trace=_Trace())
    assert result.success, result.error
    # The module sidecar env carries SWEAVE_ENGINE_KEY_OPENCODE_GO.
    assert HITS and HITS[0]["auth"] == "Bearer test-go-key"


@needs_node
async def test_go_sweave_store_tier(stub_url, tmp_path):
    """~/.sweave/credentials.json feeds the sidecar (owned credentials).

    No key in env anywhere; the ONLY credential is the Sweave store
    under the sidecar's HOME. Proves the ownership tier end to end.
    """
    import tempfile

    from sweave.harness.engine import SweaveEngineHarness

    HITS.clear()
    home = Path(tempfile.mkdtemp(prefix="go-store-home-"))
    (home / ".sweave").mkdir()
    (home / ".sweave" / "credentials.json").write_text(
        json.dumps(
            {
                "providers": {
                    "opencode-go": {
                        "type": "api_key",
                        "key": "store-tier-key",
                        "fingerprint": "sha256:x",
                        "key_suffix": "-key",
                        "source": "manual",
                    }
                },
                "adopted_from_opencode": {},
            }
        ),
        encoding="utf-8",
    )
    repo_root = Path(__file__).resolve().parents[1]
    env = {
        **os.environ,
        "HOME": str(home),
        "USERPROFILE": str(home),
        "SWEAVE_ENGINE_BASE_OPENCODE_GO": stub_url,
        "SWEAVE_API_URL": stub_url,
        "SWEAVE_MCP_TOKEN": "stub-token",
    }
    env.pop("SWEAVE_ENGINE_KEY_OPENCODE_GO", None)
    env.pop("OPENCODE_GO_API_KEY", None)
    proc = spawn_sidecar(
        ["node", str(repo_root / "sweave-engine" / "src" / "serve.js"), "--port", "0"],
        env=env,
    )
    saved = os.environ.get("SWEAVE_ENGINE_URL")
    try:
        line = read_port_line(proc)
        assert line.startswith("SWEAVE_ENGINE_PORT="), line
        os.environ["SWEAVE_ENGINE_URL"] = (
            f"http://127.0.0.1:{line.split('=', 1)[1]}"
        )
        engine_proc = await SweaveEngineHarness().spawn(
            _spec("opencode-go/ox-alpha-free")
        )
        result = await engine_proc.send(_message("hi"), trace=_Trace())
    finally:
        if saved is None:
            os.environ.pop("SWEAVE_ENGINE_URL", None)
        else:
            os.environ["SWEAVE_ENGINE_URL"] = saved
        stop_sidecar(proc)
    assert result.success, result.error
    assert HITS and HITS[0]["auth"] == "Bearer store-tier-key"
