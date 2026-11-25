"""Security identifier gate tests (2026-10-02 security pass).

The live-confirmed attack this file pins: ``GET
/api/delegations/..%5C..%5Csecret/detail`` read arbitrary
``*.jsonl`` files because Starlette path params admit backslashes and
absolute paths, and the id was interpolated into a filesystem path
unvalidated. Every identifier→path site now routes through
:mod:`sweave.security`; these tests hold both the validator itself
and the highest-value call sites (detail read, project delete, worktree
removal, task submit, MCP caller ids).
"""

from __future__ import annotations

import os

import pytest

from sweave.security import (
    UnsafeIdentifier,
    require_safe_identifier,
    require_strict_identifier,
    slugify,
)

# ---------------------------------------------------------------------------
# Validator unit tests
# ---------------------------------------------------------------------------


class TestRequireSafeIdentifier:
    """Lenient rule: blocks everything that escapes a directory or
    injects an argument; allows human-legitimate names."""

    @pytest.mark.parametrize(
        "bad",
        [
            "..",
            "../..",
            "..\\..\\..\\secret",
            "C:\\Users\\user\\secret",
            "C:secret",
            "/etc/passwd",
            "a/b",
            "a\\b",
            "-force",
            ".hidden",
            "trailing.",
            "trailing space ",
            "CON",
            "nul.txt",
            "com1",
            "a..b",
            "",
            "   ",
            "bad*name",
            'bad"name',
            "bad|name",
            "bad?name",
            "bad<name",
            "bad:name",
        ],
    )
    def test_rejects_dangerous(self, bad: str):
        with pytest.raises(UnsafeIdentifier):
            require_safe_identifier(bad, field="test")

    def test_rejects_non_string(self):
        with pytest.raises(UnsafeIdentifier):
            require_safe_identifier(None, field="test")
        with pytest.raises(UnsafeIdentifier):
            require_safe_identifier(123, field="test")

    def test_rejects_control_chars(self):
        with pytest.raises(UnsafeIdentifier):
            require_safe_identifier("bad\x00name", field="test")

    @pytest.mark.parametrize(
        "good",
        [
            "abc123",
            "d34db33fcafe",
            "chat-0a1b2c3d4e5f",
            "undo-sweave-20261002-101010-abc123",
            "my project",  # space: lenient accepts legacy project names
            "proj+1",
            "proj(1)",
            "プログラム",  # non-ASCII is a legal Windows filename
        ],
    )
    def test_accepts_legitimate(self, good: str):
        assert require_safe_identifier(good, field="test") == good

    def test_error_names_field_not_value(self):
        with pytest.raises(UnsafeIdentifier) as ei:
            require_safe_identifier("../etc", field="delegation_id")
        assert "delegation_id" in str(ei.value)
        # the raw value must not be echoed into the error
        assert "../etc" not in str(ei.value)


class TestRequireStrictIdentifier:
    @pytest.mark.parametrize(
        "good", ["abc", "code-specialist", "d34db33fcafe", "a.b_c-d"]
    )
    def test_accepts_slugs(self, good: str):
        assert require_strict_identifier(good, field="test") == good

    @pytest.mark.parametrize(
        "bad", ["my project", "proj+1", "proj(1)", "a:b", "a/b", "-x", ".x"]
    )
    def test_rejects_non_slug(self, bad: str):
        with pytest.raises(UnsafeIdentifier):
            require_strict_identifier(bad, field="test")


class TestSlugify:
    def test_collapses_exotic_chars(self):
        assert slugify("data pipeline/x:y", field="test") == "data_pipeline_x_y"

    def test_caps_length(self):
        assert len(slugify("a" * 500, field="test")) <= 64

    def test_rejects_empty(self):
        with pytest.raises(UnsafeIdentifier):
            slugify("///", field="test")


# ---------------------------------------------------------------------------
# Choke points
# ---------------------------------------------------------------------------


class TestTraceLogGate:
    def test_traversal_id_rejected_at_constructor(self, tmp_path):
        from sweave.runtime.trace_log import TraceLog

        with pytest.raises(UnsafeIdentifier):
            TraceLog("..\\..\\secret", base_dir=tmp_path)

    def test_path_for_rejects_absolute(self, tmp_path):
        from sweave.runtime.trace_log import TraceLog

        with pytest.raises(UnsafeIdentifier):
            TraceLog.path_for(tmp_path, "C:\\Users\\user\\secret")

    def test_read_trace_rejects_traversal(self, tmp_path):
        from sweave.runtime.trace_log import read_trace

        with pytest.raises(UnsafeIdentifier):
            read_trace("../../secret", base_dir=tmp_path)

    def test_legit_id_still_writes(self, tmp_path):
        from sweave.runtime.trace_log import TraceLog

        log = TraceLog("chat-0a1b2c3d4e5f", base_dir=tmp_path)
        log.append("status_changed", {"status": "queued"})
        log.close()
        assert (tmp_path / "chat-0a1b2c3d4e5f.jsonl").exists()


class TestWorktreeGate:
    def _manager(self, tmp_path):
        from sweave.workspace.manager import WorktreeManager

        return WorktreeManager(base_path=str(tmp_path / "wts"))

    @pytest.mark.parametrize(
        "task_id,agent",
        [
            ("..", "reviewer"),
            ("../../etc", "reviewer"),
            ("C:\\evil", "reviewer"),
            ("abc", "..\\..\\evil"),
        ],
    )
    def test_create_rejects_traversal(self, tmp_path, task_id, agent):
        with pytest.raises(UnsafeIdentifier):
            self._manager(tmp_path).create_worktree(task_id, agent)

    def test_remove_rejects_traversal(self, tmp_path):
        with pytest.raises(UnsafeIdentifier):
            self._manager(tmp_path).remove_worktree("..", "reviewer", force=True)

    def test_base_flag_injection_rejected(self, tmp_path):
        with pytest.raises(UnsafeIdentifier):
            self._manager(tmp_path).create_worktree("abc", "reviewer", base="--force")

    def test_base_ref_legit_shape_passes_gate(self, tmp_path):
        """The gate must not reject the real lineage refs:
        ``sweave/<task>/<agent>``."""
        from sweave.security import UnsafeIdentifier
        from sweave.workspace.manager import _validate_worktree_ids

        try:
            _validate_worktree_ids("d34db33f", "reviewer", "sweave/d34db33f/reviewer")
        except UnsafeIdentifier:
            pytest.fail("legit lineage base rejected by the gate")


class TestProjectDeleteGate:
    def test_delete_traversal_name_raises_before_rmtree(self, tmp_home):
        from sweave.projects import ProjectManager

        pm = ProjectManager()
        with pytest.raises(UnsafeIdentifier):
            pm.delete_project("..")

    def test_save_traversal_name_raises(self, tmp_home):
        from sweave.projects import ProjectManager

        pm = ProjectManager()
        from sweave.projects import Project

        bad = Project(name="..", path="C:\\tmp")
        with pytest.raises(UnsafeIdentifier):
            pm.save_project(bad)


# ---------------------------------------------------------------------------
# MCP caller-id gate
# ---------------------------------------------------------------------------


class TestMcpCallerIdGate:
    def test_rejection_line_for_traversal(self):
        from sweave.mcp import _caller_id_rejection

        assert _caller_id_rejection("../x") is not None
        assert _caller_id_rejection("d34db33fcafe") is None

    def test_url_id_encodes_fragment(self):
        from sweave.mcp import _url_id

        assert _url_id("a#b") == "a%23b"
        assert _url_id("d34db33fcafe") == "d34db33fcafe"


# ---------------------------------------------------------------------------
# Route-level gates (the live-confirmed C1 attack, replayed against the
# app — must be 400, not 200 with file contents)
# ---------------------------------------------------------------------------


@pytest.fixture
def client(monkeypatch, tmp_path):
    from pathlib import Path as PathCls

    monkeypatch.setattr(PathCls, "home", classmethod(lambda cls: tmp_path))

    from sweave.web import state as state_mod

    original_build = state_mod.AppState.build

    @classmethod
    def build_with_stub_agents(cls, config_manager):  # type: ignore[no-untyped-def]
        state = original_build.__func__(cls, config_manager)  # type: ignore[attr-defined]
        state.dynamic_agents_path = tmp_path / "agents.yaml"
        return state

    monkeypatch.setattr(state_mod.AppState, "build", build_with_stub_agents)

    from fastapi.testclient import TestClient

    from sweave.web.server import app

    with TestClient(app) as c:
        yield c


class TestDetailRouteTraversal:
    def test_backslash_traversal_is_400(self, client, tmp_path):
        # Plant the decoy OUTSIDE the traces dir, exactly like the
        # live probe: file exists, id traverses to it.
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "secret.jsonl").write_text(
            '{"event": "tokens_used", "input": 111}\n', encoding="utf-8"
        )
        r = client.get("/api/delegations/..%5C..%5Coutside%5Csecret/detail")
        assert r.status_code == 400
        assert "111" not in r.text

    def test_absolute_path_id_is_400(self, client, tmp_path):
        abs_id = str(tmp_path).replace("\\", "%5C")
        r = client.get(f"/api/delegations/{abs_id}/detail")
        # Windows: "C:%5C..." is one segment and the id gate refuses it
        # (400). POSIX: "/tmp/..." splits into segments and never matches
        # the route (404) -- the id cannot reach a path join either way.
        assert r.status_code == (400 if os.name == "nt" else 404)

    def test_unknown_plain_id_still_degrades_200(self, client):
        # The degrade contract survives: an unknown but SAFE id is a
        # 200 with null sections (M1.9), not a 400.
        r = client.get("/api/delegations/deadbeefcafe/detail")
        assert r.status_code == 200
        assert r.json()["transcript"] is None


class TestProjectDeleteRouteTraversal:
    def test_delete_dotdot_is_400(self, client):
        # Plain ".." is resolved away by HTTP clients before the wire
        # (httpx normalises dot segments) — the encoded form is what
        # a raw-socket attacker sends and what the server must survive.
        r = client.delete("/api/projects/%2E%2E")
        assert r.status_code == 400

    def test_delete_traversal_chain_is_400(self, client):
        r = client.delete("/api/projects/..%5C..%5C..")
        assert r.status_code == 400


class TestWorktreeRouteTraversal:
    def test_delete_traversal_pair_is_400(self, client):
        r = client.delete("/api/worktrees/..%5C..%5Cx/reviewer")
        assert r.status_code == 400
        r = client.delete("/api/worktrees/abc/..%5C..%5Cx")
        assert r.status_code == 400


class TestSubmitTaskGate:
    def test_submit_with_traversal_agent_is_400(self, client):
        r = client.post(
            "/api/v2/tasks",
            json={"task": "do things", "agent": "..\\..\\evil"},
        )
        assert r.status_code == 400

    def test_submit_with_traversal_parent_is_400(self, client):
        r = client.post(
            "/api/v2/tasks",
            json={"task": "do things", "parent_task_id": "../../etc"},
        )
        assert r.status_code in (400, 404)  # 400 from the gate, never a write
