"""The variant is stored as its own field (model variants plan, Task 5).

Question: where does a selected variant live once it is saved?
Owner: the record that stores the selection — ``Delegation.variant``
(schema 19) and the specialist record's JSON model ref. A model value is
never written with a ``+`` (spec §3 anti-goal); a legacy ``+`` string is
read once through ``sweave.models_ref`` and split.
"""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from sweave.models_ref import ref_from_api
from sweave.runtime.delegation_store import SCHEMA_VERSION, Delegation
from sweave.runtime.specialist_store import Specialist
from tests.test_m1_2_step3 import _create_project, client  # noqa: F401 — fixture


def test_schema_is_18():
    assert SCHEMA_VERSION >= 18  # variant landed in v18


def test_legacy_delegation_migrates_variant():
    d = Delegation.from_dict({"schema_version": 17, "agent": "a", "model": "p/m+high", "task": "t"})
    assert (d.model, d.variant, d.schema_version) == ("p/m", "high", SCHEMA_VERSION)


def test_constructed_delegation_splits_a_plus_model():
    d = Delegation(agent="a", model="opencode-go/glm-5.3-flash+max", task="t")
    assert (d.model, d.variant) == ("opencode-go/glm-5.3-flash", "max")
    assert d.model_ref() == {"provider": "opencode-go", "model_id": "glm-5.3-flash", "variant": "max"}


def test_explicit_variant_wins_and_bare_model_has_none():
    assert Delegation(agent="a", model="p/m", variant="low", task="t").model_ref()["variant"] == "low"
    assert "variant" not in Delegation(agent="a", model="p/m", task="t").model_ref()


def test_written_delegation_contains_no_plus():
    d = Delegation(agent="a", model="p/m+high", task="t")
    assert "+" not in d.to_dict()["model"]


def test_ref_from_api_explicit_variant_and_legacy_plus():
    assert ref_from_api("p/m", "high") == {"provider": "p", "model_id": "m", "variant": "high"}
    assert ref_from_api("p/m+high", None) == {"provider": "p", "model_id": "m", "variant": "high"}
    assert ref_from_api("p/m+high", "low")["variant"] == "low"


def test_specialist_public_view_splits_variant():
    s = Specialist(name="alpha", scope="global")
    s.set_model_ref({"provider": "p", "model_id": "m", "variant": "high"})
    view = s.public_dict()
    assert view["current_model"] == "p/m"
    assert view["current_variant"] == "high"


def test_api_accepts_variant_field(client: TestClient, tmp_path: Path):  # noqa: F811
    _create_project(client, tmp_path)
    client.post("/api/specialists", json={"name": "alpha", "scope": "project"})
    r = client.put("/api/specialists/alpha/model", json={"model": "opencode/claude-3", "variant": "high"})
    assert r.status_code == 200, r.text
    assert (r.json()["current_model"], r.json()["current_variant"]) == ("opencode/claude-3", "high")


def test_api_accepts_legacy_plus_once(client: TestClient, tmp_path: Path):  # noqa: F811
    _create_project(client, tmp_path)
    client.post("/api/specialists", json={"name": "alpha", "scope": "project"})
    r = client.put("/api/specialists/alpha/model", json={"model": "opencode/claude-3+high"})
    assert r.status_code == 200, r.text
    assert (r.json()["current_model"], r.json()["current_variant"]) == ("opencode/claude-3", "high")


def test_defer_without_model_carries_the_specialists_variant(client: TestClient, tmp_path: Path):  # noqa: F811
    """A task submitted to a specialist with no model runs on the
    specialist's pick — variant included (it used to ride the ``+``)."""
    _create_project(client, tmp_path)
    client.post("/api/specialists", json={"name": "alpha", "scope": "project"})
    client.put("/api/specialists/alpha/model", json={"model": "opencode/claude-3", "variant": "high"})
    r = client.post("/api/v2/tasks", json={"task": "do it", "agent": "alpha"})
    assert r.status_code in (200, 201), r.text
    rec = client.get(f"/api/delegations/{r.json()['delegation_id']}").json()
    assert (rec["model"], rec["variant"]) == ("opencode/claude-3", "high")


def test_create_and_update_take_current_variant(client: TestClient, tmp_path: Path):  # noqa: F811
    """POST/PUT /api/specialists carry the variant beside current_model."""
    _create_project(client, tmp_path)
    r = client.post(
        "/api/specialists",
        json={"name": "alpha", "scope": "project", "current_model": "opencode/claude-3", "current_variant": "high"},
    )
    assert r.status_code in (200, 201), r.text
    assert (r.json()["current_model"], r.json()["current_variant"]) == ("opencode/claude-3", "high")
    r = client.put("/api/specialists/alpha", json={"current_model": "opencode/claude-3", "current_variant": "low"})
    assert r.status_code == 200, r.text
    assert r.json()["current_variant"] == "low"


def test_create_with_legacy_plus_stores_no_plus(client: TestClient, tmp_path: Path):  # noqa: F811
    _create_project(client, tmp_path)
    client.post(
        "/api/specialists",
        json={"name": "alpha", "scope": "project", "current_model": "opencode/claude-3+high"},
    )
    stored = [f for f in tmp_path.rglob("agents.*") if "claude-3" in f.read_text(encoding="utf-8")]
    assert stored, "the specialist record was not found on disk"
    for f in stored:
        assert "claude-3+high" not in f.read_text(encoding="utf-8"), f
    lst = [s for s in client.get("/api/specialists").json()["specialists"] if s["name"] == "alpha"]
    assert (lst[0]["current_model"], lst[0]["current_variant"]) == ("opencode/claude-3", "high")
