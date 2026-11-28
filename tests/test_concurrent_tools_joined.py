"""Concurrent-tools Step 2: the "delivered in-turn" receipt.

* ``POST /api/delegations/{child_id}/joined`` — the ONE writer of the
  ``joined_in_turn_at`` field (plan F2 ruling). Refuses unless the
  caller IS the child's ``parent_task_id`` and the child is
  join-settled (``is_join_settled`` — never an inline status set);
  idempotent on a second call (no re-write, same success).
* ``POST /api/v2/tasks`` returns the resolved ``blocking`` so the
  engine never re-derives the default (``resolve_blocking``'s
  chat-parent join is server-owned).
* ChatLoop excludes delivered-in-turn children from the synthesis
  join; a turn whose only joined child was delivered in-turn runs no
  synthesis round; a mixed turn synthesizes only the undelivered
  child.
"""

from __future__ import annotations

import asyncio
import os
from datetime import datetime
from pathlib import Path

import pytest

from sweave.timestamps import stamp

# ---------------------------------------------------------------------------
# Endpoint: POST /api/delegations/{child_id}/joined
# ---------------------------------------------------------------------------


@pytest.fixture
def joined_client(tmp_path, monkeypatch):
    """TestClient over the real app with one seeded project store.

    The store is reached through ``state.delegation_stores`` exactly as
    the router does, so the endpoint's ``_all_stores`` scan finds the
    seeded records.
    """
    from pathlib import Path as PathCls

    monkeypatch.setattr(PathCls, "home", classmethod(lambda cls: tmp_path))
    from sweave.web.server import app

    with TestClient(app) as client:
        state = app.state.app_state
        store = asyncio.run(state.delegation_stores_for(tmp_path / "proj"))
        yield client, state, store


from fastapi.testclient import TestClient  # noqa: E402


def _seed_child(store, child_id: str, parent_id: str | None, status: str):
    from sweave.runtime.delegation_store import Delegation

    rec = Delegation(
        delegation_id=child_id,
        task_id=child_id,
        agent="backend",
        model="",
        task="child work",
        project_name="proj",
        parent_task_id=parent_id,
        status=status,
        blocking=True,
    )
    asyncio.run(store.add(rec))
    return rec


def test_joined_success_marks_once(joined_client):
    """The right caller on a settled child marks it delivered; a
    second POST is idempotent (same 200, timestamp unchanged)."""
    client, _state, store = joined_client
    _seed_child(store, "child-joined-1", "parent-chat-1", "done")
    r1 = client.post(
        "/api/delegations/child-joined-1/joined",
        json={"caller_task_id": "parent-chat-1"},
    )
    assert r1.status_code == 200, r1.text
    body = r1.json()
    assert body["joined_in_turn"] is True
    assert body["created"] is True
    ts = store.get("child-joined-1").joined_in_turn_at
    assert ts is not None
    first_iso = body["joined_in_turn_at"]
    assert first_iso == stamp(ts)
    # Idempotent: second call does NOT re-write the timestamp.
    r2 = client.post(
        "/api/delegations/child-joined-1/joined",
        json={"caller_task_id": "parent-chat-1"},
    )
    assert r2.status_code == 200, r2.text
    assert r2.json()["joined_in_turn"] is True
    assert r2.json()["created"] is False
    assert r2.json()["joined_in_turn_at"] == first_iso
    assert store.get("child-joined-1").joined_in_turn_at == ts


def test_joined_review_child_is_settled(joined_client):
    """``review`` is join-settled (is_join_settled — never an inline
    set): a review child may be delivered in-turn."""
    client, _state, store = joined_client
    _seed_child(store, "child-review-1", "parent-chat-2", "review")
    r = client.post(
        "/api/delegations/child-review-1/joined",
        json={"caller_task_id": "parent-chat-2"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["joined_in_turn"] is True
    assert store.get("child-review-1").joined_in_turn_at is not None


def test_joined_wrong_caller_refused(joined_client):
    """caller != child.parent_task_id -> 409 + refusal logged, no write."""
    client, _state, store = joined_client
    _seed_child(store, "child-wrong-1", "parent-chat-3", "done")
    r = client.post(
        "/api/delegations/child-wrong-1/joined",
        json={"caller_task_id": "some-other-delegation"},
    )
    assert r.status_code == 409, r.text
    assert "was not deferred by" in r.text
    assert store.get("child-wrong-1").joined_in_turn_at is None


def test_joined_unsettled_child_refused(joined_client):
    """A running child owes the chain work -> refusal, no write."""
    client, _state, store = joined_client
    _seed_child(store, "child-running-1", "parent-chat-4", "running")
    r = client.post(
        "/api/delegations/child-running-1/joined",
        json={"caller_task_id": "parent-chat-4"},
    )
    assert r.status_code == 409, r.text
    assert "settled" in r.text
    assert store.get("child-running-1").joined_in_turn_at is None


def test_joined_queued_child_refused(joined_client):
    """``queued`` is not settled either (same one-owner predicate)."""
    client, _state, store = joined_client
    _seed_child(store, "child-queued-1", "parent-chat-5", "queued")
    r = client.post(
        "/api/delegations/child-queued-1/joined",
        json={"caller_task_id": "parent-chat-5"},
    )
    assert r.status_code == 409
    assert store.get("child-queued-1").joined_in_turn_at is None


def test_joined_unknown_child_404(joined_client):
    client, _state, _store = joined_client
    r = client.post(
        "/api/delegations/nope-not-here/joined",
        json={"caller_task_id": "parent-chat-6"},
    )
    assert r.status_code == 404, r.text


def test_joined_unsafe_identifier_400(joined_client):
    """2026-10-02 security pass: both ids reach filesystem paths via
    the store — traversal-shaped ids are a 400 at entry."""
    client, _state, _store = joined_client
    r = client.post(
        "/api/delegations/..%5C..%5Csecret/joined",
        json={"caller_task_id": "parent-chat-7"},
    )
    assert r.status_code == 400, r.text


# ---------------------------------------------------------------------------
# ChatLoop exclusion: delivered-in-turn children never re-delivered
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _mock_opencode_env_joined():
    old = os.environ.get("SWEAVE_MOCK_OPENCODE")
    os.environ["SWEAVE_MOCK_OPENCODE"] = "1"
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("SWEAVE_MOCK_OPENCODE", None)
        else:
            os.environ["SWEAVE_MOCK_OPENCODE"] = old


def _loop_with_children(
    tmp_path: Path,
    bodies: list[str],
    sends: list[str],
    during_first_send: list | None = None,
):
    """A real run_turn harness: canned wire, the turn's project store
    reachable via the resolver, one orchestrator specialist.

    ``during_first_send``: a one-item list the test fills with an async
    callable after the loop exists; it runs inside the orchestrator's
    first send, which is when a real orchestrator defers. Seeding
    children there is deterministic. Seeding "after the turn registered"
    raced the stubbed send: on a fast machine (the first Linux run) the
    turn had already passed its scan and no synthesis ran."""
    from sweave.chat.loop import ChatLoop
    from sweave.projects import ProjectManager
    from sweave.runtime.delegation_store import PerProjectDelegationStores
    from sweave.runtime.serve_runner import ServeRunnerRegistry
    from sweave.runtime.specialist_runtime import SpecialistRuntime
    from sweave.runtime.specialist_store import Specialist

    pm = ProjectManager(base_path=tmp_path / "projects")
    pm.create_project("demo", path=tmp_path)
    session = pm.create_session("demo", session_name="s1")
    stores = PerProjectDelegationStores()
    esc_store_dir = tmp_path / "esc"

    runtime = SpecialistRuntime(runners=ServeRunnerRegistry())

    async def fake_send(self, body=None, trace=None, on_chunk=None,
                        on_reasoning=None, **kwargs):
        bodies.append(str(body.get("parts", [{}])[0].get("text", "")))
        if len(bodies) == 1 and during_first_send:
            await during_first_send[0]()
        if sends:
            return sends.pop(0)
        return "ok"

    runtime._send_message = fake_send  # type: ignore[assignment]
    factories = {
        "orchestrator": Specialist(
            name="orchestrator",
            scope="project",
            is_orchestrator=True,
            system_prompt="seed",
            harness="opencode",
            current_model=None,
        )
    }
    loop = ChatLoop(
        project_manager=pm,
        specialist_runtime=runtime,
        specialist_factory=lambda n, project=None: factories.get(n),
        project_dir_resolver=lambda name: tmp_path,  # so the store below is the turn's
        delegation_stores=stores,
        event_bus=None,
        turn_timeout=10.0,
        model_resolver=lambda agent, project=None: "deepseek-flash",
        escalation_store=EscalationStoreShim(esc_store_dir),
    )
    return loop, session, pm, stores


class EscalationStoreShim:
    """Minimal EscalationStore stand-in (none of these turns escalates)."""

    def __init__(self, base_dir: Path) -> None:
        self.base_dir = base_dir

    async def get(self, delegation_id: str):
        return None


async def _seed_join_child(
    stores,
    project_dir: Path,
    parent_id: str,
    child_id: str,
    *,
    delivered: bool,
    status: str = "done",
    blocking: bool = True,
    output: str = "child output",
):
    from sweave.runtime.delegation_store import Delegation

    store = stores.for_project_now(project_dir)
    rec = Delegation(
        delegation_id=child_id,
        task_id=child_id,
        agent=child_id,
        model="hy3",
        task="child work",
        project_name="demo",
        parent_task_id=parent_id,
        status=status,
        blocking=blocking,
        output=output,
        completed_at=datetime.now(),
    )
    if delivered:
        rec.joined_in_turn_at = datetime.now()
    await store.add(rec)
    return rec


def _turn_delegation_id(loop, session_id: str) -> str:
    did = loop._turn_delegations.get(session_id)
    assert did, "turn delegation never registered"
    return did


@pytest.mark.asyncio
async def test_turn_whose_only_joined_child_was_delivered_runs_no_synthesis(tmp_path: Path):
    """A turn whose ONLY joined child was delivered in-turn takes the
    fast path: one orchestrator turn, no synthesis round, single
    persisted assistant message (the plan's goal state)."""
    bodies: list[str] = []
    sends = ["I deferred the work; result in hand."]
    loop, session, pm, stores = _loop_with_children(tmp_path, bodies, sends)

    main = asyncio.ensure_future(
        loop.run_turn(session_id=session.id, user_content="do X")
    )
    did = None
    for _ in range(500):
        await asyncio.sleep(0.01)
        did = loop._turn_delegations.get(session.id)
        if did:
            break
    assert did, "turn delegation never registered"
    # Seed the delivered child while the turn runs (the round-0 scan
    # reads the turn's project store).
    await _seed_join_child(
        stores, tmp_path, did, "child-delivered-1", delivered=True,
    )
    result = await asyncio.wait_for(main, timeout=30)
    assert result["content"] == "I deferred the work; result in hand."
    # ONLY the round-0 turn ran (no synthesis round).
    assert len(bodies) == 1, bodies
    from tests.test_chat_loop import _assistant_messages

    assistants = _assistant_messages(pm, session.id)
    assert len(assistants) == 1
    assert assistants[0].content == "I deferred the work; result in hand."


@pytest.mark.asyncio
async def test_mixed_turn_synthesizes_only_the_undelivered_child(tmp_path: Path):
    """One delivered-in-turn child + one join-settled undelivered
    child: the synthesis round runs and its prompt lists ONLY the
    undelivered child."""
    bodies: list[str] = []
    sends = ["I deferred both.", "Synthesis of the undelivered one."]
    hook: list = []
    loop, session, pm, stores = _loop_with_children(tmp_path, bodies, sends, hook)

    async def seed() -> None:
        did = _turn_delegation_id(loop, session.id)
        await _seed_join_child(
            stores, tmp_path, did, "child-delivered-2", delivered=True,
        )
        await _seed_join_child(
            stores, tmp_path, did, "child-undelivered-3", delivered=False,
            output="Y result",
        )

    hook.append(seed)
    result = await asyncio.wait_for(
        loop.run_turn(session_id=session.id, user_content="do X and Y"),
        timeout=30,
    )
    assert result["content"] == "Synthesis of the undelivered one."
    assert len(bodies) == 2, bodies
    synthesis_body = bodies[1]
    # The synthesis prompt names ONLY the undelivered child: exactly
    # one Child Results heading (the synthesis builder's per-child
    # format), the undelivered agent + its output present, the
    # delivered child's agent + output absent.
    assert "Child Results (1 specialist)" in synthesis_body
    assert "Child 1: child-undelivered-3" in synthesis_body
    assert "Y result" in synthesis_body
    assert "child-delivered-2" not in synthesis_body
    assert "Child Results (2 specialists)" not in synthesis_body
    from tests.test_chat_loop import _assistant_messages

    assistants = _assistant_messages(pm, session.id)
    assert len(assistants) == 2


def test_v2_submit_response_carries_resolved_blocking(tmp_path, monkeypatch):
    """/api/v2/tasks response carries the RESOLVED blocking: a chat
    parent with the flag omitted resolves True in the response; an
    explicit False stays False. The engine must never re-derive the
    default."""
    from pathlib import Path as PathCls

    monkeypatch.setattr(PathCls, "home", classmethod(lambda cls: tmp_path))
    from sweave.web.server import app

    with TestClient(app) as client:
        state = app.state.app_state
        store = asyncio.run(state.delegation_stores_for(tmp_path / "proj"))
        parent = _seed_child(store, "chat-parent-1", None, "running")
        parent.kind = "chat"
        asyncio.run(store.update(parent.delegation_id, kind="chat"))
        # The submit's JobRunner pins records to the project the
        # resolver names (gotcha 6: a child's project comes from its
        # parent, never the focused project) — wire the same dir so
        # the record lands in the store this test reads.
        state.job_runner.project_dir_resolver = lambda name: tmp_path / "proj"
        # Omitted on a chat parent -> resolved True in the response.
        r = client.post(
            "/api/v2/tasks",
            json={
                "task": "do it",
                "agent": "backend",
                "parent_task_id": "chat-parent-1",
                "project_name": "proj",
            },
        )
        assert r.status_code == 200, r.text
        assert r.json()["blocking"] is True
        # Explicit False stays False (and the record agrees).
        r2 = client.post(
            "/api/v2/tasks",
            json={
                "task": "do that too",
                "agent": "reviewer",
                "parent_task_id": "chat-parent-1",
                "project_name": "proj",
                "blocking": False,
            },
        )
        assert r2.status_code == 200, r2.text
        assert r2.json()["blocking"] is False
        assert store.get(r2.json()["delegation_id"]).blocking is False
        assert store.get(r.json()["delegation_id"]).blocking is True


# ---------------------------------------------------------------------------
# Step 3 follow-up (the reviewer's race): a child delivered after the
# round-0 scan but before the wait settles leaves `children` empty —
# the synthesis names the delivered-in-turn children instead of
# reading a stall.
# ---------------------------------------------------------------------------


def test_delivered_in_turn_note_unit():
    """delivered_in_turn_note: pure helper — None on empty; names
    agent + task snippet; says delivered-in-turn + synthesise from
    tool results."""
    from sweave.chat.synthesis import delivered_in_turn_note

    assert delivered_in_turn_note([]) is None

    from sweave.runtime.delegation_store import Delegation

    rec = Delegation(
        delegation_id="child-d",
        task_id="child-d",
        agent="backend",
        model="",
        task="build the widget",
        project_name="demo",
        parent_task_id="parent-1",
        status="done",
        blocking=True,
        output="the widget",
    )
    rec.joined_in_turn_at = datetime.now()
    note = delivered_in_turn_note([rec])
    assert note is not None
    assert "backend" in note
    assert "build the widget" in note
    assert "delivered in-turn" in note
    assert "tool results" in note
    assert "not a stall" in note
    # A long task is snippeted at the skip-note width.
    rec2 = Delegation(
        delegation_id="child-d2",
        task_id="child-d2",
        agent="frontend",
        model="",
        task="x" * 300,
        project_name="demo",
        parent_task_id="parent-1",
        status="done",
        blocking=True,
    )
    rec2.joined_in_turn_at = datetime.now()
    note2 = delivered_in_turn_note([rec2])
    assert note2 is not None
    assert "…" in note2
    assert "x" * 300 not in note2


@pytest.mark.asyncio
async def test_delivered_after_scan_but_before_wait_gets_named_in_synthesis(
    tmp_path: Path,
):
    """Deterministic replay of the reviewer's race: one DELIVERED
    join child + one RUNNING fire-and-forget sibling, both seeded
    while the turn runs. The round-0 scan excludes the delivered
    child and keeps the f-f one, so the wait takes the empty-join-set
    early return -> `not children` -> the synthesis names BOTH: the
    delivered-in-turn note names the delivered child, the skip note
    names the still-running sibling. Still exactly 2 orchestrator
    turns."""
    bodies: list[str] = []
    sends = ["I deferred two.", "Synthesis turn."]
    hook: list = []
    loop, session, pm, stores = _loop_with_children(tmp_path, bodies, sends, hook)

    async def seed() -> None:
        # Both children land during the orchestrator's send: the scan
        # excludes the delivered join child and the f-f sibling is not
        # in the join set, so the join set is empty (the path above).
        did = _turn_delegation_id(loop, session.id)
        await _seed_join_child(
            stores, tmp_path, did, "child-delivered-4", delivered=True,
            status="done", output="delivered output",
        )
        await _seed_join_child(
            stores, tmp_path, did, "child-running-5", delivered=False,
            status="running", blocking=False,
        )

    hook.append(seed)
    result = await asyncio.wait_for(
        loop.run_turn(session_id=session.id, user_content="do X and Y"),
        timeout=30,
    )
    assert result["content"] == "Synthesis turn."
    assert len(bodies) == 2, bodies
    synthesis_body = bodies[1]
    # The delivered-in-turn note names the delivered child…
    assert "delivered in-turn" in synthesis_body
    assert "child-delivered-4" in synthesis_body
    assert "tool results" in synthesis_body
    # …and the skip note names the still-running fire-and-forget
    # sibling (both server-built notes ride the synthesis body).
    assert "Fire-and-forget handoff" in synthesis_body
    assert "child-running-5" in synthesis_body
    # The turn count is unchanged: round 0 + synthesis, no third call.
    from tests.test_chat_loop import _assistant_messages

    assistants = _assistant_messages(pm, session.id)
    assert len(assistants) == 2
