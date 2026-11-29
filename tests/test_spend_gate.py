"""Spend limits Task 4: the spend gate, the one owner of go / wait / halt.

Question: before a provider call, may this delegation spend? Owner:
``sweave/spend/gate.py`` (the verdict); consumers: the engine's
pre-call check (``POST /api/engine/spend-gate``) and the opencode
backstop. The per-run question lives on the run's ROOT delegation slot
in the EscalationStore (one question per run, never per child).
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest

from sweave.config.schemas import SpendConfig
from sweave.projects import Session
from sweave.spend.gate import SpendGate
from sweave.spend.meter import DelegationFacts, RunSpend, WindowSpend

RATES = {"cost": {"input": 2.0, "output": 10.0}}
META = {"anthropic/claude-x": RATES, "opencode-go/glm": RATES}


class FakeMeter:
    def __init__(self):
        self.window = 0.0
        self.runs: dict[str, float] = {}
        self.unpriced: dict[str, list[str]] = {}
        self.known: dict[str, DelegationFacts] = {}

    def add(self, did, root=None, model="anthropic/claude-x", session="s1"):
        self.known[did] = DelegationFacts(did, root or did, session, model, model.split("/")[0])

    def facts(self, did):
        return self.known.get(did)

    def window_spend(self, cfg):
        return WindowSpend(spent_usd=self.window, window_start=datetime(2026, 11, 1))

    def run_spend(self, root, cfg=None):
        return RunSpend(spent_usd=self.runs.get(root, 0.0), unpriced=bool(self.unpriced.get(root)))

    def unpriced_models(self, root, cfg=None):
        return list(self.unpriced.get(root, []))


class Env:
    def __init__(self, tmp_path, spend: dict | None = None):
        from sweave.runtime.escalation import EscalationStore

        self.meter = FakeMeter()
        self.store = EscalationStore(base_dir=tmp_path, timeout_seconds=None)
        self.spend = SpendConfig(**(spend or {}))
        self.session = Session(id="s1", project_name="p", name="n")
        self.published: list[tuple[str, dict]] = []
        cm = SimpleNamespace(
            get=lambda: SimpleNamespace(spend=self.spend),
            get_model_meta=lambda *a: META,
        )
        pm = SimpleNamespace(get_session_meta=lambda sid: self.session if sid == "s1" else None)

        async def publish(event, data):
            self.published.append((event, data))

        self.gate = SpendGate(
            meter=self.meter, escalation_store=self.store, config_manager=cm,
            project_manager=pm, publish=publish,
        )


GLOBAL_10 = {"global": {"limit_usd": 10.0}}
RUN_2 = {"per_run": {"limit_usd": 2.0}}


async def test_unknown_delegation_goes(tmp_path):
    env = Env(tmp_path, GLOBAL_10)
    env.meter.window = 99
    assert (await env.gate.verdict("ghost")).verdict == "go"


async def test_subscription_always_goes(tmp_path):
    env = Env(tmp_path, {**GLOBAL_10, **RUN_2})
    env.meter.add("d1", model="opencode-go/glm")
    env.meter.window = 99
    env.meter.runs["d1"] = 99
    assert (await env.gate.verdict("d1")).verdict == "go"


async def test_under_limits_goes(tmp_path):
    env = Env(tmp_path, {**GLOBAL_10, **RUN_2})
    env.meter.add("d1")
    env.meter.window, env.meter.runs["d1"] = 1.0, 0.5
    v = await env.gate.verdict("d1")
    assert v.verdict == "go" and v.code is None


async def test_global_halt_beats_everything(tmp_path):
    env = Env(tmp_path, {**GLOBAL_10, **RUN_2})
    env.meter.add("d1")
    env.meter.runs["d1"] = 5.0
    assert (await env.gate.verdict("d1")).verdict == "wait"  # run question raised
    env.meter.window = 10.0
    v = await env.gate.verdict("d1")
    assert (v.verdict, v.code) == ("halt", "spend_halted")
    assert v.spent_usd == 10.0 and v.limit_usd == 10.0
    assert (await env.store.get(delegation_id="d1"))["status"] == "skipped"


async def test_global_lowered_mid_run_halts_pay_per_use_only(tmp_path):
    env = Env(tmp_path, GLOBAL_10)
    env.meter.add("paid")
    env.meter.add("sub", model="opencode-go/glm")
    env.meter.window = 4.0
    assert (await env.gate.verdict("paid")).verdict == "go"
    env.spend = SpendConfig(**{"global": {"limit_usd": 3.0}})
    assert (await env.gate.verdict("paid")).code == "spend_halted"
    assert (await env.gate.verdict("sub")).verdict == "go"


async def test_run_limit_raises_one_question_for_parallel_children(tmp_path):
    env = Env(tmp_path, RUN_2)
    for did in ("root", "k1", "k2"):
        env.meter.add(did, root="root")
    env.meter.runs["root"] = 2.0
    verdicts = [await env.gate.verdict(d) for d in ("k1", "root", "k2")]
    assert [v.verdict for v in verdicts] == ["wait", "wait", "wait"]
    rec = await env.store.get(delegation_id="root")
    assert rec["kind"] == "spend" and rec["status"] == "pending"
    assert rec["options"] == ["keep going", "stop"]
    assert rec["question"] == (
        "This run has spent $2.00 of its $2.00 limit. Keep going (another $2.00) or stop?"
    )
    for kid in ("k1", "k2"):
        assert await env.store.get(delegation_id=kid) is None


async def test_keep_going_extends_allowance_by_one_limit(tmp_path):
    env = Env(tmp_path, RUN_2)
    for did in ("root", "k1"):
        env.meter.add(did, root="root")
    env.meter.runs["root"] = 2.1
    assert (await env.gate.verdict("k1")).verdict == "wait"
    await env.store.answer(delegation_id="root", response="keep going")
    assert (await env.gate.verdict("k1")).verdict == "go"
    assert (await env.gate.verdict("root")).verdict == "go"
    env.meter.runs["root"] = 4.0  # allowance = 2.1 + 2.0 = 4.1
    assert (await env.gate.verdict("k1")).verdict == "go"
    env.meter.runs["root"] = 4.1
    assert (await env.gate.verdict("k1")).verdict == "wait"  # asks again
    assert (await env.store.get(delegation_id="root"))["status"] == "pending"


@pytest.mark.parametrize("settle", ["stop", "skip"])
async def test_stop_and_skip_halt_with_spend_stopped(tmp_path, settle):
    env = Env(tmp_path, RUN_2)
    env.meter.add("root")
    env.meter.runs["root"] = 3.0
    await env.gate.verdict("root")
    if settle == "stop":
        await env.store.answer(delegation_id="root", response="stop")
    else:
        await env.store.skip(delegation_id="root")
    v = await env.gate.verdict("root")
    assert (v.verdict, v.code) == ("halt", "spend_stopped")
    assert (await env.gate.verdict("root")).code == "spend_stopped"  # stays stopped


async def test_occupied_slot_waits_without_overwriting(tmp_path):
    env = Env(tmp_path, RUN_2)
    env.meter.add("root")
    env.meter.runs["root"] = 3.0
    await env.store.create_or_reuse(
        delegation_id="root", question="allow edit?", options=["allow once", "deny"],
        kind="permission", timeout_seconds=None,
    )
    assert (await env.gate.verdict("root")).verdict == "wait"
    rec = await env.store.get(delegation_id="root")
    assert rec["kind"] == "permission" and rec["status"] == "pending"
    await env.store.answer(delegation_id="root", response="allow once")
    assert (await env.gate.verdict("root")).verdict == "wait"
    assert (await env.store.get(delegation_id="root"))["kind"] == "spend"


async def test_raising_override_releases_wait(tmp_path):
    env = Env(tmp_path, RUN_2)
    env.meter.add("root")
    env.meter.runs["root"] = 3.0
    assert (await env.gate.verdict("root")).verdict == "wait"
    env.session.run_limit_override_usd = 5.0
    assert (await env.gate.verdict("root")).verdict == "go"
    assert (await env.store.get(delegation_id="root"))["status"] == "skipped"


async def test_disarmed_session_has_no_run_limit(tmp_path):
    env = Env(tmp_path, RUN_2)
    env.meter.add("root")
    env.meter.runs["root"] = 30.0
    env.session.run_limit_armed = False
    assert (await env.gate.verdict("root")).verdict == "go"


async def test_unpriced_refused_at_start_only_when_armed(tmp_path):
    env = Env(tmp_path)
    env.meter.add("d1", model="anthropic/no-rates")
    assert (await env.gate.verdict("d1", at_start=True)).verdict == "go"  # nothing armed
    env.spend = SpendConfig(**GLOBAL_10)
    v = await env.gate.verdict("d1", at_start=True)
    assert (v.verdict, v.code) == ("halt", "spend_unpriced")
    assert "anthropic/no-rates" in v.reason and "subscription" in v.reason
    assert "models.custom.yaml" in v.reason
    assert (await env.gate.verdict("d1")).verdict == "go"  # only checked at start
    env.meter.add("d2")
    assert (await env.gate.verdict("d2", at_start=True)).verdict == "go"  # has rates


async def test_warning_published_once_per_window(tmp_path):
    env = Env(tmp_path, GLOBAL_10)
    env.meter.add("d1")
    env.meter.window = 8.5
    await env.gate.verdict("d1")
    await env.gate.verdict("d1")
    warnings = [d for e, d in env.published if e == "spend.warning"]
    assert len(warnings) == 1
    assert warnings[0]["spent_usd"] == 8.5 and warnings[0]["limit_usd"] == 10.0


@pytest.fixture
def client(tmp_path, monkeypatch):
    from pathlib import Path as PathCls

    from fastapi.testclient import TestClient

    monkeypatch.setattr(PathCls, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("SWEAVE_MOCK_OPENCODE", "1")
    from sweave.web.server import app

    with TestClient(app) as c:
        yield c


def test_endpoint_requires_token_and_returns_verdict(client):
    from sweave.mcp import get_or_create_token

    assert client.post("/api/engine/spend-gate", json={"delegation_id": "x"}).status_code in (
        401, 403,
    )
    r = client.post(
        "/api/engine/spend-gate",
        json={"delegation_id": "nobody", "at_start": True},
        headers={"X-Sweave-MCP-Token": get_or_create_token()},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["verdict"] == "go"
    assert set(body) == {"verdict", "code", "reason", "spent_usd", "limit_usd"}
