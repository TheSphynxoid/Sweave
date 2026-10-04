"""Engine permission endpoint: the slot discipline it must assert.

The one-record-per-delegation escalation slot is OWNED by
:class:`~sweave.runtime.escalation.EscalationStore`. Two consumers
project that invariant onto it:

* ``permission_bridge.resolve_hijack_request`` — asserts it (refuses
  an occupied slot, ``slot_occupied``);
* ``sweave.web.routers.engine.resolve_engine_permission`` — the engine
  endpoint, which until now asserted NOTHING: it passed a
  ``reuse_request_id`` (so it could reuse its own ask) but never
  checked who occupied the slot, so any other writer's live ask was
  silently overwritten.

The engine side of that pair matters because the engine's answer poll
(``sweave-engine/src/sweave.js``) is keyed on ``delegation_id`` alone
and treats an empty response as ``"once"`` (allow). A destroyed record
therefore meant the gated tool ran on someone else's answer.

``tests/test_engine_permission_gate_blocks.py`` pins the same defect
end-to-end through the real sidecar; these are the cheap unit-level
pins on the endpoint contract itself.
"""

from __future__ import annotations

from sweave.runtime.escalation import EscalationStore
from sweave.web.routers.engine import (
    _occupant_blocks_slot,
    map_engine_answer,
    resolve_engine_permission,
)

_PERM_META = {"permission": "external_directory", "patterns": ["C:\\tmp\\secret.txt"]}


def _perm(did: str, request_id: str, target: str) -> dict:
    return {
        "delegation_id": did,
        "question": f"Engine asks external_directory for {target}",
        "options": ["allow once", "always allow", "deny"],
        "metadata": {"requestId": request_id, **_PERM_META},
        "wait": False,
    }


# --- the rule ---------------------------------------------------------------


def test_slot_rule_is_a_pure_function():
    """Owner decision (AGENTS.md A3): the rule lives in ONE place."""
    # Not a dict / no record -> does not block.
    assert _occupant_blocks_slot(None, "eng_A") is False
    # Settled records never block (the slot is free to re-ask).
    assert (
        _occupant_blocks_slot(
            {"status": "answered", "kind": "question"}, "eng_A"
        )
        is False
    )
    # A human question / notice owns its slot unconditionally.
    assert (
        _occupant_blocks_slot(
            {"status": "pending", "kind": "question", "metadata": None}, "eng_A"
        )
        is True
    )
    # A stranger's live permission ask blocks.
    assert (
        _occupant_blocks_slot(
            {"status": "pending", "kind": "permission", "metadata": {"requestID": "eng_B"}},
            "eng_A",
        )
        is True
    )
    # This very ask does not block itself.
    assert (
        _occupant_blocks_slot(
            {"status": "pending", "kind": "permission", "metadata": {"requestID": "eng_A"}},
            "eng_A",
        )
        is False
    )
    # A pre-ID-era permission corpse carries no requestID and may be reclaimed.
    assert (
        _occupant_blocks_slot(
            {"status": "pending", "kind": "permission", "metadata": {"permission": "bash"}},
            "eng_A",
        )
        is False
    )


# --- the endpoint -----------------------------------------------------------


async def test_engine_endpoint_refuses_an_occupied_slot(tmp_path):
    """A live foreign ask is never overwritten; the ask fails closed."""
    store = EscalationStore(base_dir=tmp_path / "esc", timeout_seconds=None)
    await store.create(
        delegation_id="dlg-x",
        question="Which database should I use?",
        options=["Postgres", "SQLite"],
        kind="question",
        audience="human",
    )
    out = await resolve_engine_permission(
        _perm("dlg-x", "eng_perm_1", "C:\\tmp\\secret.txt"), escalation_store=store
    )
    assert out["status"] == "error"
    assert out["reason"] == "slot_occupied"
    assert out["response"] == "reject"
    # The stranger's question survives untouched — no cross-talk.
    rec = await store.get(delegation_id="dlg-x")
    assert rec is not None
    assert rec["question"] == "Which database should I use?"
    assert rec["status"] == "pending"


async def test_engine_endpoint_refuses_a_strangers_permission_ask(tmp_path):
    """Same rule, two permission asks: the live one keeps the slot."""
    store = EscalationStore(base_dir=tmp_path / "esc", timeout_seconds=None)
    first = await resolve_engine_permission(
        _perm("dlg-z", "eng_A", "C:\\tmp\\a.txt"), escalation_store=store
    )
    assert first["status"] == "pending"
    second = await resolve_engine_permission(
        _perm("dlg-z", "eng_B", "C:\\tmp\\b.txt"), escalation_store=store
    )
    assert second["status"] == "error"
    assert second["reason"] == "slot_occupied"
    rec = await store.get(delegation_id="dlg-z")
    assert rec is not None
    assert (rec.get("metadata") or {}).get("requestID") == "eng_A"
    assert rec["question"].endswith("a.txt")


async def test_engine_endpoint_reuses_its_own_pending_ask(tmp_path):
    """The same ask retrying (same requestID) reuses, never duplicates.

    The reuse path is what ``create_or_reuse(reuse_request_id=...)``
    exists for; the guard must not break it.
    """
    store = EscalationStore(base_dir=tmp_path / "esc", timeout_seconds=None)
    first = await resolve_engine_permission(
        _perm("dlg-r", "eng_same", "C:\\tmp\\a.txt"), escalation_store=store
    )
    second = await resolve_engine_permission(
        _perm("dlg-r", "eng_same", "C:\\tmp\\a.txt"), escalation_store=store
    )
    assert first["status"] == "pending"
    assert second["status"] == "pending"
    assert first["escalation_id"] == second["escalation_id"]


async def test_engine_record_carries_a_canonical_request_id(tmp_path):
    """loop.js sends ``requestId``; the store's reuse key reads ``requestID``.

    Without normalization the endpoint's own reuse key could never match
    its own record, so the ask it creates was unrecognizable as "mine".
    """
    store = EscalationStore(base_dir=tmp_path / "esc", timeout_seconds=None)
    await resolve_engine_permission(
        _perm("dlg-m", "eng_meta", "C:\\tmp\\a.txt"), escalation_store=store
    )
    rec = await store.get(delegation_id="dlg-m")
    assert rec is not None
    meta = rec.get("metadata") or {}
    assert meta.get("requestID") == "eng_meta"
    # The caller's original spelling survives (additive, not a rewrite).
    assert meta.get("requestId") == "eng_meta"


async def test_answer_mapping_still_fails_closed():
    """Unchanged contract, re-pinned next to the guard."""
    assert map_engine_answer("answered", "allow once") == "once"
    assert map_engine_answer("answered", "always allow") == "always"
    assert map_engine_answer("answered", "deny") == "reject"
    assert map_engine_answer("skipped", "") == "reject"
    assert map_engine_answer("timeout", "") == "reject"
    # A status we do not recognise must never grant.
    assert map_engine_answer("weird", "allow once") == "reject"
