"""Spend limits Task 6: the opencode backstop and the titling skip.

Question: who stops a run that never asks the pre-call gate? The engine
asks before every provider call (Task 5); an opencode turn does not, so
the gate (``sweave/spend/gate.py``, the one owner of "is the global
window over its limit") watches the meter and aborts each live opencode
turn once the window is over. Engine turns are left to their own gate.
Titling is a provider call Sweave makes itself: while the window is
halted, ``request_title`` makes none.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace

from sweave.config.schemas import SpendConfig
from sweave.projects import Session
from sweave.spend.gate import SpendGate
from sweave.spend.meter import DelegationFacts, SpendMeter

RATES = {"cost": {"input": 2.0, "output": 10.0}}
META = {"openrouter/q": RATES}
TS = "2026-11-29T15:00:00"
NOW = datetime(2026, 11, 29, 16, 0)


def _facts(did):
    return DelegationFacts(did, did, "s1", "openrouter/q", "openrouter")


def _step(did, inp):
    return {
        "event": "step.boundary", "delegation_id": did, "ts": TS, "reason": "tool",
        "cost": 0, "input_basis": "exclusive",
        "tokens": {"input": inp, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}},
    }


class Env:
    def __init__(self, spend: dict):
        self.facts = {d: _facts(d) for d in ("d_oc", "d_oc2", "d_eng")}
        self.meter = SpendMeter(resolve=self.facts.get, meta_of=lambda _m: META, clock=lambda: NOW)
        self.spend = SpendConfig(**spend)
        cm = SimpleNamespace(
            get=lambda: SimpleNamespace(spend=self.spend), get_model_meta=lambda *a: META,
        )
        pm = SimpleNamespace(get_session_meta=lambda sid: Session(id="s1", project_name="p", name="n"))
        self.gate = SpendGate(
            meter=self.meter, escalation_store=None, config_manager=cm, project_manager=pm,
        )
        self.sessions = {"d_oc": "ses_1", "d_oc2": "ses_2", "d_eng": "eng_1"}
        self.aborted: list[str] = []

        async def abort(did):
            self.aborted.append(did)

        self.gate.attach_backstop(abort=abort, engine_session_of=self.sessions.get)


async def _settle():
    for _ in range(5):
        await asyncio.sleep(0)


async def test_opencode_turn_over_the_window_is_aborted_once():
    env = Env({"global": {"limit_usd": 1.0, "period": "manual"}})
    env.meter.observe(_step("d_oc", 400_000))  # $0.80: under
    await _settle()
    assert env.aborted == []
    env.meter.observe(_step("d_oc", 200_000))  # $1.20: over
    env.meter.observe(_step("d_oc", 100_000))  # still over: no second abort
    await _settle()
    assert env.aborted == ["d_oc"]


async def test_engine_turns_are_left_to_their_own_gate():
    env = Env({"global": {"limit_usd": 1.0, "period": "manual"}})
    env.meter.observe(_step("d_eng", 1_000_000))  # $2.00, engine harness
    await _settle()
    assert env.aborted == []
    env.meter.observe(_step("d_oc2", 10))  # another opencode turn spends while halted
    await _settle()
    assert env.aborted == ["d_oc2"]


async def test_no_limit_no_abort():
    env = Env({})
    env.meter.observe(_step("d_oc", 10_000_000))
    await _settle()
    assert env.aborted == []


async def test_subscription_spend_never_triggers_the_backstop():
    env = Env({"global": {"limit_usd": 1.0, "period": "manual"},
               "billing": {"openrouter": "subscription"}})
    env.meter.observe(_step("d_oc", 10_000_000))
    await _settle()
    assert env.aborted == []


async def test_request_title_skips_while_halted(tmp_path):
    from sweave.chat import titling

    def factory():
        raise AssertionError("a title turn was built while the spend window is halted")

    pm = SimpleNamespace(get_session=lambda sid: Session(id=sid, project_name="p", name="New session"))
    out = await titling.request_title(
        project_manager=pm, publish=lambda *a, **k: None, session_id="s1",
        user_text="hi", reply_text="hello", models=["openrouter/q"], worktree_path=tmp_path,
        harness_factory=factory, spend_halted=lambda: True,
    )
    assert out is None


class _Store:
    def __init__(self, project_dir, recs):
        self.project_dir = project_dir
        self._recs = recs

    def get(self, did):
        return self._recs.get(did)


def _stores(tmp_path, **recs):
    store = _Store(tmp_path, recs)
    return SimpleNamespace(known_projects_stores=lambda: [store])


async def test_wiring_aborts_a_task_via_the_runtime_and_a_chat_turn_via_the_chat_loop(tmp_path):
    from sweave.spend.wiring import make_backstop_abort, make_engine_session_lookup

    task = SimpleNamespace(delegation_id="t1", kind="task", agent="coder",
                           worktree_path=str(tmp_path / "wt"), engine_session_id="ses_t",
                           parent_session_id="s1")
    chat = SimpleNamespace(delegation_id="c1", kind="chat", agent="orchestrator",
                           worktree_path=None, engine_session_id="ses_c", parent_session_id="s9")
    stores = _stores(tmp_path, t1=task, c1=chat)
    runtime_calls, chat_calls = [], []

    async def abort_live_turn(**kw):
        runtime_calls.append(kw)
        return "acknowledged"

    async def kill_parent_turn(session_id, delegation_id):
        chat_calls.append((session_id, delegation_id))
        return "acknowledged"

    chat_loop = SimpleNamespace(runtime=SimpleNamespace(abort_live_turn=abort_live_turn),
                                _kill_parent_turn=kill_parent_turn)
    lookup = make_engine_session_lookup(stores)
    assert lookup("t1") == "ses_t" and lookup("ghost") is None
    abort = make_backstop_abort(stores, chat_loop)
    await abort("t1")
    await abort("c1")
    await abort("ghost")
    assert runtime_calls == [{"specialist_name": "coder", "worktree_path": tmp_path / "wt",
                              "engine_session_id": "ses_t"}]
    assert chat_calls == [("s9", "c1")]
