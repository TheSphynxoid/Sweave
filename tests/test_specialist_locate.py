"""locate() — location-aware specialist lookup (2026-09-14).

Regression: the live ``Sweave/.sweave/agents.json`` holds full
``scope="global"`` copies (pre-2026-09-11 shape). The list showed
"global", the UI sent ``?scope=global``, the router resolved with
``project_dir=None`` (skipping the project file), fell through to the
seed view, and PUT 400d "seed view ... cannot be edited here".
``locate()`` searches by FILE LOCATION (project -> global -> seed) so
reads and writes agree.
"""

from __future__ import annotations

from pathlib import Path

from sweave.runtime.specialist_store import (
    ProjectSpecialistStore,
    Specialist,
    SpecialistResolver,
)


def _rec(name: str, scope: str, harness: str = "opencode") -> Specialist:
    return Specialist(
        name=name,
        scope=scope,  # type: ignore[arg-type]
        is_orchestrator=False,
        role_ref=None,
        description=f"{name} desc",
        system_prompt=f"{name} prompt",
        harness=harness,
        current_model=None,
    )


def _resolver(tmp_path: Path) -> SpecialistResolver:
    r = SpecialistResolver()
    r.global_store = __import__(
        "sweave.runtime.specialist_store", fromlist=["GlobalSpecialistStore"]
    ).GlobalSpecialistStore(tmp_path / "g.json")
    r._seed_defs = {}
    return r


def test_locate_project_record(tmp_path: Path):
    r = _resolver(tmp_path)
    proj = tmp_path / "proj"
    proj.mkdir()
    ProjectSpecialistStore(proj).upsert(_rec("alpha", "project"))
    rec, loc = r.locate("alpha", project_dir=proj)
    assert loc == "project" and rec is not None and rec.name == "alpha"


def test_locate_mis_scoped_project_record(tmp_path: Path):
    """The live shape: scope='global' LABEL inside the PROJECT file."""
    r = _resolver(tmp_path)
    proj = tmp_path / "proj"
    proj.mkdir()
    ProjectSpecialistStore(proj).upsert(_rec("backend-specialist", "global"))
    rec, loc = r.locate("backend-specialist", project_dir=proj)
    assert loc == "project" and rec is not None
    # ...while the old scope-hinted lookup misses the project file and
    # falls to the seed view (or None) — the 400 shape.
    assert r.resolve("backend-specialist", project_dir=None) is None


def test_locate_global_record(tmp_path: Path):
    r = _resolver(tmp_path)
    r.global_store.upsert(_rec("beta", "global"))
    rec, loc = r.locate("beta", project_dir=tmp_path / "proj")
    assert loc == "global" and rec is not None and rec.name == "beta"


def test_locate_project_shadows_global(tmp_path: Path):
    r = _resolver(tmp_path)
    proj = tmp_path / "proj"
    proj.mkdir()
    ProjectSpecialistStore(proj).upsert(_rec("dup", "project", harness="sweave-engine"))
    r.global_store.upsert(_rec("dup", "global", harness="opencode"))
    rec, loc = r.locate("dup", project_dir=proj)
    assert loc == "project" and rec is not None and rec.harness == "sweave-engine"


def test_locate_unknown_and_orchestrator(tmp_path: Path):
    r = _resolver(tmp_path)
    assert r.locate("nope", project_dir=tmp_path) == (None, None)
    assert r.locate("orchestrator", project_dir=tmp_path) == (None, None)


def test_update_round_trip_on_located_store(tmp_path: Path):
    """Write-back goes to the store the record's SCOPE names.

    The invariant is unchanged (an edit lands in the file the record
    belongs to); the mechanism is not. ``update()`` used to route on
    the caller's ``project_dir`` alone, so a ``scope="global"`` record
    was written into whichever project happened to dispatch it — that
    is how the global config ended up shadowed by a project copy of
    itself in ``sweave/.sweave/agents.json``.
    """
    r = _resolver(tmp_path)
    proj = tmp_path / "proj"
    proj.mkdir()

    # A project-scope record round-trips through the project store.
    ProjectSpecialistStore(proj).upsert(_rec("gamma", "project", harness="opencode"))
    rec, loc = r.locate("gamma", project_dir=proj)
    assert loc == "project" and rec is not None
    rec.harness = "sweave-engine"
    r.update(rec, project_dir=proj)
    assert ProjectSpecialistStore(proj).get("gamma").harness == "sweave-engine"  # type: ignore[union-attr]
    assert r.global_store.get("gamma") is None

    # A global-scope record round-trips through the GLOBAL store, even
    # when a project is what dispatched it.
    r.global_store.upsert(_rec("delta", "global", harness="opencode"))
    rec2, loc2 = r.locate("delta", project_dir=proj)
    assert loc2 == "global" and rec2 is not None
    rec2.harness = "sweave-engine"
    r.update(rec2, project_dir=proj)
    assert r.global_store.get("delta").harness == "sweave-engine"  # type: ignore[union-attr]
    # The project store never learned the name — no shadow copy.
    assert ProjectSpecialistStore(proj).get("delta") is None


def test_global_record_never_materialises_into_a_project_store(tmp_path: Path):
    """The shadowing trap itself: a global record written back during
    a project dispatch must not appear in that project's agents.json."""
    r = _resolver(tmp_path)
    proj = tmp_path / "proj"
    proj.mkdir()
    rec = _rec("eps", "global", harness="opencode")
    r.update(rec, project_dir=proj)
    assert not (proj / ".sweave" / "agents.json").exists()
    assert r.global_store.get("eps") is not None
