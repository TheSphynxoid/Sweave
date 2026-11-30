"""Engine retry tests (user ruling: wait and retry like opencode).

Sidecar retries transient provider failures INSIDE the turn (same
history, no rotation): 429 / 5xx / 408 / rate-limit / network-down /
transient-text 400s. Auth, deterministic bad-request, quota-exhausted
and context-overflow never retry.

Live half: a scripted stub provider fails N times (429 with
``retry-after-ms``, then 500) before succeeding — the turn recovers
and the attempt count matches. 401 fails after exactly one attempt;
``max_retries=0`` disables.

Contract half: ``turn_retries`` schema bounds, protocol validation,
harness wire body, runtime forwarding, ChatLoop default.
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


# ---------------------------------------------------------------------------
# Scripted stub provider
# ---------------------------------------------------------------------------


STUB: dict = {"script": [], "hits": 0, "bodies": []}


class _StubHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # quiet
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b"{}"
        try:
            STUB["bodies"].append(json.loads(raw.decode("utf-8")))
        except ValueError:
            STUB["bodies"].append({})
        STUB["hits"] += 1
        if STUB["script"]:
            status, headers, body = STUB["script"].pop(0)
            payload = body.encode()
            self.send_response(status)
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            try:
                self.wfile.write(payload)
            except (ConnectionResetError, BrokenPipeError):
                pass
            return
        chunks = [
            {"choices": [{"delta": {"content": "recovered"}}]},
            {"choices": [{"delta": {}}], "usage": {"prompt_tokens": 2, "completion_tokens": 1}},
        ]
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for c in chunks:
            try:
                self.wfile.write(f"data: {json.dumps(c)}\n\n".encode())
                self.wfile.flush()
            except (ConnectionResetError, BrokenPipeError):
                return
        try:
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except (ConnectionResetError, BrokenPipeError):
            pass


@pytest.fixture(scope="module")
def stub_url():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _StubHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{port}"
    server.shutdown()


@pytest.fixture(scope="module")
def sidecar(tmp_path_factory, stub_url):
    if node_missing:
        pytest.skip("node not on PATH")
    data_dir = tmp_path_factory.mktemp("engine-retry-data")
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
            "SWEAVE_ENGINE_BASE_OPENROUTER": stub_url,
            "SWEAVE_ENGINE_KEY_OPENROUTER": "stub-key",
            # The reasoning regression test below needs the responses
            # flavor, which only multi-flavor providers select — point
            # the `opencode` catalog entry at the same stub.
            "SWEAVE_ENGINE_BASE_OPENCODE": stub_url,
            "SWEAVE_ENGINE_KEY_OPENCODE": "stub-key",
        },
    )
    line = read_port_line(proc)
    assert line.startswith("SWEAVE_ENGINE_PORT=")
    port = line.split("=", 1)[1]
    url = f"http://127.0.0.1:{port}"
    wait_for_health(url)
    saved = {k: os.environ.get(k) for k in ("SWEAVE_ENGINE_URL",)}
    os.environ["SWEAVE_ENGINE_URL"] = url
    try:
        yield url
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        stop_sidecar(proc)


def _spec(tmp_path: Path, **overrides):
    from sweave.harness.base import AgentSpec

    base = dict(
        name="orchestrator",
        role="orchestrator",
        model="openrouter/retry-probe",
        system_prompt="",
        worktree_path=tmp_path,
        memory_bank="",
        tools=[],
        env={},
        harness="sweave-engine",
    )
    base.update(overrides)
    return AgentSpec(**base)


def _message(text="hi", metadata=None):
    from sweave.harness.base import Message

    return Message(type="user", content=text, metadata=metadata or {})


class _FakeTrace:
    def append(self, *a: object) -> None:
        pass


async def _send(proc, text="hi", metadata=None):
    chunks: list[str] = []
    result = await proc.send(
        _message(text, metadata), on_chunk=chunks.append, trace=_FakeTrace()
    )
    return result, chunks


# ---------------------------------------------------------------------------
# Live: recovery + attempt counts
# ---------------------------------------------------------------------------


@needs_node
async def test_recovers_after_transient_failures(sidecar, tmp_path: Path):
    """429 (retry-after-ms) + 500, then success: the turn recovers on
    the third attempt with the default budget."""
    from sweave.harness.engine import SweaveEngineHarness

    STUB["script"] = [
        (429, {"retry-after-ms": "30"}, '{"error": "rate limit, slow down"}'),
        (500, {}, '{"error": "internal error"}'),
    ]
    STUB["hits"] = 0
    proc = await SweaveEngineHarness().attach("eng_retry_1", _spec(tmp_path))
    result, _ = await _send(proc)
    assert result.success, result.error
    assert result.output == "recovered"
    assert STUB["hits"] == 3


@needs_node
async def test_auth_failure_never_retries(sidecar, tmp_path: Path):
    from sweave.harness.engine import SweaveEngineHarness

    STUB["script"] = [(401, {}, '{"error": "invalid api key"}')]
    STUB["hits"] = 0
    proc = await SweaveEngineHarness().attach("eng_retry_2", _spec(tmp_path))
    result, _ = await _send(proc)
    assert not result.success
    assert "401" in (result.error or "")
    assert STUB["hits"] == 1


@needs_node
async def test_transient_400_retries(sidecar, tmp_path: Path):
    """400 with transient text (gateway "Model is unavailable" blip)
    retries like a 503, then succeeds on the next attempt."""
    from sweave.harness.engine import SweaveEngineHarness

    STUB["script"] = [(400, {}, '{"error": "Model is unavailable"}')]
    STUB["hits"] = 0
    proc = await SweaveEngineHarness().attach("eng_retry_400t", _spec(tmp_path))
    result, _ = await _send(proc)
    assert result.success, result.error
    assert result.output == "recovered"
    assert STUB["hits"] == 2


@needs_node
async def test_deterministic_400_fails_fast(sidecar, tmp_path: Path):
    """400 with deterministic text (poisoned-history shape) fails after
    exactly one attempt — no backoff burn against a wall."""
    from sweave.harness.engine import SweaveEngineHarness

    STUB["script"] = [
        (400, {}, '{"error": "No tool output found for function call call_x"}')
    ]
    STUB["hits"] = 0
    proc = await SweaveEngineHarness().attach("eng_retry_400d", _spec(tmp_path))
    result, _ = await _send(proc)
    assert not result.success
    assert "400" in (result.error or "")
    assert STUB["hits"] == 1


@needs_node
async def test_digit_only_400_text_fails_fast(sidecar, tmp_path: Path):
    """Review fix: a bare status digit inside deterministic 400 text
    ("exceeds maximum 500 items") must not buy backoff — the digit
    pattern alone never retries a 400."""
    from sweave.harness.engine import SweaveEngineHarness

    STUB["script"] = [
        (400, {}, '{"error": "bad request: exceeds maximum 500 items"}')
    ]
    STUB["hits"] = 0
    proc = await SweaveEngineHarness().attach("eng_retry_400n", _spec(tmp_path))
    result, _ = await _send(proc)
    assert not result.success
    assert "400" in (result.error or "")
    assert STUB["hits"] == 1


@needs_node
async def test_408_retries(sidecar, tmp_path: Path):
    """408 Request Timeout is timeout-class: retry, then succeed."""
    from sweave.harness.engine import SweaveEngineHarness

    STUB["script"] = [(408, {}, '{"error": "Request Timeout"}')]
    STUB["hits"] = 0
    proc = await SweaveEngineHarness().attach("eng_retry_408", _spec(tmp_path))
    result, _ = await _send(proc)
    assert result.success, result.error
    assert result.output == "recovered"
    assert STUB["hits"] == 2


@needs_node
async def test_variant_effort_sent_and_stripped_on_400(
    sidecar, tmp_path: Path
):
    """Agent parity for +variant: `reasoning_effort` rides the chat
    body; a gateway rejecting it gets one stripped retry (2 hits,
    second body bare) and the turn still succeeds."""
    from sweave.harness.engine import SweaveEngineHarness

    STUB["script"] = [
        (400, {}, '{"error": "Invalid value for reasoning_effort: high"}')
    ]
    STUB["hits"] = 0
    STUB["bodies"] = []
    proc = await SweaveEngineHarness().attach(
        "eng_retry_effort", _spec(tmp_path, model="openrouter/retry-probe+high")
    )
    result, _ = await _send(
        proc, metadata={"reasoning_options": [{"type": "effort", "values": ["high"]}]}
    )
    assert result.success, result.error
    assert result.output == "recovered"
    assert STUB["hits"] == 2
    assert STUB["bodies"][0].get("reasoning_effort") == "high"
    assert "reasoning_effort" not in STUB["bodies"][1]
    # The stripped effort value reaches the harness metadata.
    assert result.metadata.get("variant_stripped") == {
        "variant": "high",
        "fields": ["reasoning_effort"],
    }


@needs_node
async def test_max_retries_zero_disables(sidecar, tmp_path: Path):
    from sweave.harness.engine import SweaveEngineHarness

    STUB["script"] = [(429, {"retry-after-ms": "10"}, '{"error": "slow down"}')]
    STUB["hits"] = 0
    proc = await SweaveEngineHarness().attach("eng_retry_3", _spec(tmp_path))
    result, _ = await _send(proc, metadata={"max_retries": 0})
    assert not result.success
    assert STUB["hits"] == 1


@needs_node
async def test_loop_path_retries_too(sidecar, tmp_path: Path):
    """Agentic (tool) turns retry whole provider attempts as well."""
    from sweave.harness.engine import SweaveEngineHarness

    STUB["script"] = [(503, {}, '{"error": "service unavailable"}')]
    STUB["hits"] = 0
    proc = await SweaveEngineHarness().attach(
        "eng_retry_4", _spec(tmp_path, tools=["read"])
    )
    result, _ = await _send(
        proc, metadata={"permission_map": {}, "role": "specialist"}
    )
    assert result.success, result.error
    assert result.output == "recovered"
    assert STUB["hits"] == 2


@needs_node
async def test_loop_path_streams_reasoning(sidecar, tmp_path: Path):
    """Agentic (tool) turns forward provider reasoning, not just text.

    Regression (2026-09-14): the loop's responses branch called
    ``providerResponsesStream`` without ``onReasoning``, so thinking
    models on tool turns streamed nothing until the first text token
    (long thinking phases looked like a dead stream, then the full
    text popped). The chat flavor was unaffected, so this test pins
    the responses flavor (``opencode/gpt-5``; the fixture points that
    catalog entry at the stub) on the loop path.
    """
    from sweave.harness.engine import SweaveEngineHarness

    sse = (
        'data: {"type": "response.reasoning_summary_text.delta", '
        '"delta": "hmm"}\n\n'
        'data: {"type": "response.output_text.delta", "delta": "hello"}\n\n'
        'data: {"type": "response.completed", "response": {"usage": '
        '{"input_tokens": 2, "output_tokens": 1}}}\n\n'
        "data: [DONE]\n\n"
    )
    STUB["script"] = [(200, {}, sse)]
    STUB["hits"] = 0
    proc = await SweaveEngineHarness().attach(
        "eng_think_1", _spec(tmp_path, tools=["read"], model="opencode/gpt-5")
    )
    seen_reasoning: list[str] = []

    class _RecTrace:
        def append(self, kind: str, payload=None) -> None:
            if kind == "reasoning":
                seen_reasoning.append(str((payload or {}).get("text", "")))

    result = await proc.send(
        _message("hi", {"permission_map": {}, "role": "specialist"}),
        on_chunk=lambda t: None,
        trace=_RecTrace(),
    )
    assert result.success, result.error
    assert result.output == "hello"
    assert "".join(seen_reasoning) == "hmm"


# ---------------------------------------------------------------------------
# Contract: schema / protocol / wire / forwarding / loop default
# ---------------------------------------------------------------------------


def test_turn_retries_schema_bounds():
    from pydantic import ValidationError

    from sweave.config.schemas import RoutingConfig

    assert RoutingConfig().turn_retries == 3
    assert RoutingConfig(turn_retries=0).turn_retries == 0
    assert RoutingConfig(turn_retries=10).turn_retries == 10
    with pytest.raises(ValidationError):
        RoutingConfig(turn_retries=-1)
    with pytest.raises(ValidationError):
        RoutingConfig(turn_retries=11)


def test_protocol_max_retries_validation():
    from sweave.engine.protocol import validate_run_request

    body = {
        "session_id": "eng_x",
        "composed_prompt": "hi",
        "tools": [],
        "permission_map": {},
        "model": {"provider": "openrouter", "model_id": "m"},
        "turn_timeout": 60.0,
        "cwd": ".",
    }
    assert validate_run_request({**body, "max_retries": 2})["max_retries"] == 2
    assert "max_retries" not in validate_run_request(dict(body))
    with pytest.raises(ValueError, match="bad:max_retries"):
        validate_run_request({**body, "max_retries": -1})
    with pytest.raises(ValueError, match="bad:max_retries"):
        validate_run_request({**body, "max_retries": "many"})


@pytest.mark.asyncio
async def test_harness_sends_max_retries_when_set(tmp_path: Path):
    from sweave.engine.protocol import PROTOCOL_VERSION
    from sweave.harness.base import AgentSpec
    from sweave.harness.engine import SweaveEngineProcess

    seen: list[dict] = []

    class _FakeResp:
        status_code = 200
        headers = {"X-Sweave-Engine-Protocol": PROTOCOL_VERSION}

        def raise_for_status(self) -> None:
            pass

        async def aread(self) -> bytes:
            return b""

        async def aiter_lines(self):
            yield 'data: {"event": "done", "output": "ok"}'
            yield 'data: {"event": "tokens_used", "input": 1, "output": 1}'

    class _FakeCM:
        async def __aenter__(self):
            return _FakeResp()

        async def __aexit__(self, *a: object) -> bool:
            return False

    class _FakeClient:
        def stream(self, method: str, url: str, json=None, **kw):
            seen.append(json)
            return _FakeCM()

    spec = AgentSpec(
        name="o", role="o", model="", system_prompt="",
        worktree_path=tmp_path, memory_bank="", tools=[],
        env={}, harness="sweave-engine",
    )
    proc = SweaveEngineProcess(spec, "http://127.0.0.1:9", "eng_wire_1")
    proc._client = _FakeClient()  # type: ignore[assignment]
    from sweave.harness.base import Message

    await proc.send(
        Message(
            type="user",
            content="hi",
            metadata={"max_retries": 2, "write_scope": str(tmp_path)},
        )
    )
    assert seen and seen[0]["max_retries"] == 2
    assert seen[0]["write_scope"] == str(tmp_path)
    await proc.send(Message(type="user", content="hi", metadata={}))
    assert "max_retries" not in seen[1]
    assert "write_scope" not in seen[1]


@pytest.mark.asyncio
async def test_runtime_forwards_max_retries(tmp_path: Path):
    """``run(max_retries=..)`` lands on the engine message metadata."""
    from sweave.harness.base import AgentResult, harness_registry
    from sweave.harness.engine import ENGINE_HARNESS_NAME
    from sweave.runtime.delegation_store import Delegation
    from sweave.runtime.serve_runner import ServeRunnerRegistry
    from sweave.runtime.specialist_runtime import SpecialistRuntime
    from sweave.runtime.specialist_store import Specialist
    from sweave.runtime.trace_log import TraceLog

    captured: list[dict] = []

    class _FakeProcess:
        _session_id = "eng_fwd_1"

        async def send(
            self, msg, on_chunk=None, trace=None, on_reasoning=None,
            on_tool=None, on_compaction=None, **kwargs,
        ):
            captured.append(dict(msg.metadata))
            return AgentResult(success=True, output="done")

    class _FakeHarness:
        name = ENGINE_HARNESS_NAME

        async def spawn(self, spec):
            return _FakeProcess()

        async def attach(self, session_id, spec):
            return _FakeProcess()

        def get_default_tools(self):
            return []

    harness_registry._harnesses[ENGINE_HARNESS_NAME] = _FakeHarness()
    try:
        rt = SpecialistRuntime(runners=ServeRunnerRegistry())
        spec = Specialist(name="orchestrator", is_orchestrator=True, harness="sweave-engine")
        d = Delegation(agent="orchestrator", task="hi", project_name="p")
        trace = TraceLog("d-fwd", base_dir=tmp_path)
        out = await rt.run(
            specialist=spec, delegation=d, worktree_path=tmp_path,
            message="hi", trace=trace, max_retries=4,
        )
        assert out == "done"
        assert captured and captured[0].get("max_retries") == 4
    finally:
        from sweave.harness.engine import SweaveEngineHarness

        harness_registry._harnesses[ENGINE_HARNESS_NAME] = SweaveEngineHarness()


def test_chat_loop_retry_default():
    import inspect

    from sweave.chat.loop import ChatLoop

    sig = inspect.signature(ChatLoop.__init__)
    assert sig.parameters["turn_retries"].default == 3


def test_run_request_accepts_the_model_sized_history_fields():
    """Step R (HARNESS_HARDENING_PLAN): ``context_limit`` (tokens, from
    the registry) and ``history_fraction`` ride the run body as additive
    optional fields (no protocol bump, ``a3c9ee2`` precedent); the
    Python validator mirrors serve.js validateRun."""
    from sweave.engine.protocol import validate_run_request

    body = {
        "session_id": "eng_x",
        "composed_prompt": "hi",
        "tools": [],
        "permission_map": {},
        "model": {"provider": "openrouter", "model_id": "m"},
        "turn_timeout": 60.0,
        "cwd": ".",
    }
    ok = validate_run_request({**body, "context_limit": 1_000_000, "history_fraction": 0.5})
    assert ok["context_limit"] == 1_000_000
    for bad in (0, -5, "big", True):
        with pytest.raises(ValueError, match="bad:context_limit"):
            validate_run_request({**body, "context_limit": bad})
    for bad in (0, 1.5, "half"):
        with pytest.raises(ValueError, match="bad:history_fraction"):
            validate_run_request({**body, "history_fraction": bad})


def test_run_request_accepts_folder_scope():
    """B2 (HARNESS_HARDENING_PLAN): the per-project folder-scope knob
    rides the run body as an additive optional bool (no protocol bump);
    absent = True = the engine's own default."""
    from sweave.engine.protocol import PROTOCOL_VERSION, validate_run_request

    body = {
        "session_id": "eng_x",
        "composed_prompt": "hi",
        "tools": [],
        "permission_map": {},
        "model": {"provider": "openrouter", "model_id": "m"},
        "turn_timeout": 60.0,
        "cwd": ".",
    }
    assert PROTOCOL_VERSION == "5"  # v5 (spend gate); this additive field never bumped it
    assert validate_run_request({**body, "folder_scope": False})["folder_scope"] is False
    assert validate_run_request({**body, "folder_scope": True})["folder_scope"] is True
    for bad in ("false", 1, 0, None, []):
        with pytest.raises(ValueError, match="bad:folder_scope"):
            validate_run_request({**body, "folder_scope": bad})


@pytest.mark.asyncio
async def test_harness_forwards_folder_scope_when_set(tmp_path: Path):
    """B2: the runtime's ``folder_scope`` decision (computed Python
    side from the project overlay) lands on the /run body; absent or
    non-bool metadata is omitted (older engines tolerate it either
    way, but the honest wire only carries booleans)."""
    from sweave.engine.protocol import PROTOCOL_VERSION
    from sweave.harness.base import AgentSpec, Message
    from sweave.harness.engine import SweaveEngineProcess

    seen: list[dict] = []

    class _FakeResp:
        status_code = 200
        headers = {"X-Sweave-Engine-Protocol": PROTOCOL_VERSION}

        def raise_for_status(self) -> None:
            pass

        async def aread(self) -> bytes:
            return b""

        async def aiter_lines(self):
            yield 'data: {"event": "done", "output": "ok"}'

    class _FakeCM:
        async def __aenter__(self):
            return _FakeResp()

        async def __aexit__(self, *a: object) -> bool:
            return False

    class _FakeClient:
        def stream(self, method: str, url: str, json=None, **kw):
            seen.append(json)
            return _FakeCM()

    spec = AgentSpec(
        name="o", role="o", model="", system_prompt="",
        worktree_path=tmp_path, memory_bank="", tools=[],
        env={}, harness="sweave-engine",
    )
    proc = SweaveEngineProcess(spec, "http://127.0.0.1:9", "eng_wire_3")
    proc._client = _FakeClient()  # type: ignore[assignment]
    await proc.send(Message(type="user", content="hi",
                            metadata={"folder_scope": False}))
    assert seen[0]["folder_scope"] is False
    await proc.send(Message(type="user", content="hi",
                            metadata={"folder_scope": True}))
    assert seen[1]["folder_scope"] is True
    # Absent / junk metadata stays off the wire (the engine defaults).
    await proc.send(Message(type="user", content="hi", metadata={}))
    await proc.send(Message(type="user", content="hi",
                            metadata={"folder_scope": "nope"}))
    assert "folder_scope" not in seen[2]
    assert "folder_scope" not in seen[3]


@pytest.mark.asyncio
async def test_harness_forwards_context_limit_when_set(tmp_path: Path):
    """Step R: ``context_limit`` / ``history_fraction`` metadata land
    on the /run body; absent or invalid values are omitted."""
    from sweave.engine.protocol import PROTOCOL_VERSION
    from sweave.harness.base import AgentSpec, Message
    from sweave.harness.engine import SweaveEngineProcess

    seen: list[dict] = []

    class _FakeResp:
        status_code = 200
        headers = {"X-Sweave-Engine-Protocol": PROTOCOL_VERSION}

        def raise_for_status(self) -> None:
            pass

        async def aread(self) -> bytes:
            return b""

        async def aiter_lines(self):
            yield 'data: {"event": "done", "output": "ok"}'

    class _FakeCM:
        async def __aenter__(self):
            return _FakeResp()

        async def __aexit__(self, *a: object) -> bool:
            return False

    class _FakeClient:
        def stream(self, method: str, url: str, json=None, **kw):
            seen.append(json)
            return _FakeCM()

    spec = AgentSpec(
        name="o", role="o", model="", system_prompt="",
        worktree_path=tmp_path, memory_bank="", tools=[],
        env={}, harness="sweave-engine",
    )
    proc = SweaveEngineProcess(spec, "http://127.0.0.1:9", "eng_wire_2")
    proc._client = _FakeClient()  # type: ignore[assignment]
    await proc.send(Message(type="user", content="hi",
                            metadata={"context_limit": 1_000_000, "history_fraction": 0.4}))
    assert seen[0]["context_limit"] == 1_000_000
    assert seen[0]["history_fraction"] == 0.4
    await proc.send(Message(type="user", content="hi",
                            metadata={"context_limit": 0, "history_fraction": 3}))
    assert "context_limit" not in seen[1] and "history_fraction" not in seen[1]


@pytest.mark.asyncio
async def test_runtime_resolves_the_models_context_limit(tmp_path: Path):
    """Step R: the runtime looks the turn's model up in the registry
    (``model_meta``, wired to ``ConfigManager.get_model_meta``) and puts
    ``limit.context`` on the engine message; unknown model = absent."""
    from sweave.harness.base import AgentResult, harness_registry
    from sweave.harness.engine import ENGINE_HARNESS_NAME, SweaveEngineHarness
    from sweave.runtime.delegation_store import Delegation
    from sweave.runtime.serve_runner import ServeRunnerRegistry
    from sweave.runtime.specialist_runtime import SpecialistRuntime
    from sweave.runtime.specialist_store import Specialist
    from sweave.runtime.trace_log import TraceLog

    captured: list[dict] = []

    class _FakeProcess:
        _session_id = "eng_ctx_1"

        async def send(self, msg, on_chunk=None, trace=None, on_reasoning=None, on_tool=None, on_compaction=None, **kwargs):
            captured.append(dict(msg.metadata))
            return AgentResult(success=True, output="done")

    class _FakeHarness:
        name = ENGINE_HARNESS_NAME

        async def spawn(self, spec):
            return _FakeProcess()

        async def attach(self, session_id, spec):
            return _FakeProcess()

        def get_default_tools(self):
            return []

    meta = {"opencode-go/glm-5.3-flash": {"limit": {"context": 1_000_000}}}
    harness_registry._harnesses[ENGINE_HARNESS_NAME] = _FakeHarness()
    try:
        rt = SpecialistRuntime(runners=ServeRunnerRegistry())
        rt.model_meta = lambda q=None: meta.get(q, {}) if q else meta
        spec = Specialist(name="eng", harness="sweave-engine")
        spec.set_model_ref({"provider": "opencode-go", "model_id": "glm-5.3-flash",
                            "variant": "max"})
        for i, ref in enumerate((None, {"provider": "x", "model_id": "unknown"})):
            d = Delegation(agent="eng", task="hi", project_name="p")
            await rt.run(specialist=spec, delegation=d, worktree_path=tmp_path,
                         message="hi", trace=TraceLog(f"d-ctx{i}", base_dir=tmp_path),
                         model_ref=ref)
        assert captured[0].get("context_limit") == 1_000_000
        assert "context_limit" not in captured[1]
    finally:
        harness_registry._harnesses[ENGINE_HARNESS_NAME] = SweaveEngineHarness()
