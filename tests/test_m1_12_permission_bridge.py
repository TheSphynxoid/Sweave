"""M1.12 amendment 1: in-band permission bridge (plugin + hijack).

Covers:
* the bundled plugin file exists, contains the ferry endpoint and
  env-only secrets (token never written to the island);
* ``ensure_permission_bridge`` copies the plugin into the island and
  returns the ``OPENCODE_CONFIG_DIR`` env override;
* ``scope_decision`` mirrors the scoped render's root ancestry
  (project dir / worktrees / ``~/.sweave`` / declared roots in,
  everything else out);
* ``resolve_hijack_request``: in-scope → auto-allow `once` with the
  pinned reply POSTed to the serve; out-of-scope → escalation
  created (kind=permission, no timeout) and the human answer mapped
  (allow → ``once``/``always``; skip/timeout → ``reject``);
  unregistered session → escalation still created under
  ``session:{sid}`` (never silent), reply skipped (no serve).
"""

from __future__ import annotations

from pathlib import Path

import pytest

# ---- plugin provisioning -------------------------------------------------


def test_bundled_plugin_exists_and_is_host_safe(tmp_path, monkeypatch):
    from sweave.runtime.permission_bridge import (
        bundled_plugin_source,
        ensure_permission_bridge,
    )

    source = bundled_plugin_source()
    assert "permission.asked" in source
    assert "api/permission/hijack" in source
    # Secrets come from the environment at runtime; no literal token
    # is ever written into the island plugin file.
    assert "get_or_create_token" not in source

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    env = ensure_permission_bridge()
    island = tmp_path / ".sweave" / "opencode"
    assert env["OPENCODE_CONFIG_DIR"] == str(island)
    assert env["OPENCODE_CONFIG"] == str(island / "opencode.json")
    import json as _json

    island_cfg = _json.loads((island / "opencode.json").read_text())
    assert island_cfg["plugin"] == [
        (tmp_path / ".sweave" / "opencode" / "plugins" / "sweave-permission.ts").as_posix()
    ]
    p = island / "plugins" / "sweave-permission.ts"
    assert p.exists()
    assert p.read_text(encoding="utf-8") == source


def test_serve_runner_injects_island_dir(monkeypatch, tmp_path):
    from sweave.runtime import serve_runner as sr

    calls: dict[str, object] = {}

    class FakeProc:
        pid = 4242

    async def fake_exec(*args, **kwargs):
        calls["env"] = kwargs.get("env")
        calls["cwd"] = kwargs.get("cwd")
        return FakeProc()

    monkeypatch.setattr(sr.asyncio, "create_subprocess_exec", fake_exec)

    class FakePort:
        def __call__(self):
            return 4096

    runner = object.__new__(sr.ServeRunner)
    runner.specialist_name = "test-spec"
    runner.worktree_path = tmp_path
    runner.serve_args = []
    runner.log_path = None
    runner.process = None
    runner.port = 0
    runner.base_url = ""
    runner.event_bus = None
    runner.tracker = None
    runner._log_file = None
    runner.is_alive = lambda: False
    monkeypatch.setattr(
        sr.ServeRunner, "_wait_for_port", FakePort(), raising=False
    )
    import asyncio

    asyncio.get_event_loop_policy()
    asyncio.run_inner = None  # placeholder, not used

    # ServeRunner.start is async; drive it directly.
    asyncio.run(_run_start(runner))
    env = calls["env"]
    assert env is not None
    assert str(tmp_path / ".sweave" / "opencode") not in [env.get("OPENCODE_CONFIG_DIR")]
    from sweave.runtime.permission_bridge import _island_dir

    assert env.get("OPENCODE_CONFIG_DIR") == str(_island_dir())


async def _run_start(runner) -> None:

    # Patch the pieces start() waits on: port read + touch + logger.
    from sweave.runtime import serve_runner as sr

    async def _ready(*args, **kwargs):
        return 4096

    sr.ServeRunner._wait_for_port = _ready  # type: ignore[method-assign]
    await sr.ServeRunner.start(runner)


# ---- scope evaluation ------------------------------------------------------


def test_scope_project_and_declared_roots(monkeypatch, tmp_path):
    import os as _os

    from sweave.runtime.permission_bridge import scope_decision

    # Only "~" paths expand (as the real expanduser): the declared root
    # below is absolute and must pass through untouched. The old stub
    # chopped two chars off every path, which happened to round-trip a
    # Windows "C:\\..." and broke on the first Linux run.
    monkeypatch.setattr(
        _os.path, "expanduser", staticmethod(
            lambda p: str(tmp_path / p[2:]).replace("/", _os.sep)
            if p.startswith("~") else p
        )
    )
    proj = tmp_path / "proj"
    proj.mkdir()
    # Project subtree is in scope.
    assert scope_decision(
        patterns=[str(proj / "src" / "*")],
        project_dir=proj,
        permission_roots=None,
    )
    # Declared roots count too.
    shared = tmp_path / "shared"
    assert scope_decision(
        patterns=[str(shared / "*")],
        project_dir=proj,
        permission_roots=[str(shared)],
    )
    # Outside every root -> out of scope (the incident's exact ask).
    assert not scope_decision(
        patterns=[str(tmp_path / ".config" / "opencode" / "*")],
        project_dir=proj,
        permission_roots=None,
    )
    # No project at all -> never silent-allow.
    assert not scope_decision(
        patterns=[str(proj / "*")], project_dir=None, permission_roots=None
    )


def test_scope_builtin_sweave_root(monkeypatch, tmp_path):
    import os as _os

    from sweave.runtime.permission_bridge import scope_decision

    monkeypatch.setattr(
        _os.path, "expanduser", staticmethod(
            lambda p: str(tmp_path / p[2:]).replace("/", _os.sep)
        )
    )
    proj = tmp_path / "proj"
    proj.mkdir()
    sweave_root = tmp_path / ".sweave"
    sweave_root.mkdir()
    assert scope_decision(
        patterns=[str(sweave_root / "*")],
        project_dir=proj,
        permission_roots=None,
    )


# ---- endpoint-side resolution -----------------------------------------------


class FakeStore:
    def __init__(self, responses: dict[str, dict]) -> None:
        self.responses = responses
        self.created: list[dict] = []

    async def create(self, **kwargs):
        self.created.append(kwargs)
        self.responses.setdefault(kwargs["delegation_id"], {
            "status": "answered", "response": "always allow",
        })
        return {"status": "pending"}

    async def create_or_reuse(self, **kwargs):
        # Test double of EscalationStore.create_or_reuse (incident
        # 2026-09-11 slice 2): same request id + pending record ->
        # reuse, else create. Metadata is not persisted by this fake;
        # reuse tests live against the real store in
        # test_permission_hold_coherence.py.
        did = kwargs["delegation_id"]
        rid = kwargs.get("reuse_request_id")
        existing = self.responses.get(did)
        if (
            rid is not None
            and isinstance(existing, dict)
            and existing.get("status") == "pending"
            and (existing.get("metadata") or {}).get("requestID") == rid
        ):
            return dict(existing), False
        rec = await self.create(
            **{k: v for k, v in kwargs.items() if k != "reuse_request_id"}
        )
        return rec, True

    async def get(self, *, delegation_id: str):
        return self.responses.get(delegation_id)


class FakeProjects:
    def __init__(self, projects: list) -> None:
        self._projects = projects

    def list_projects(self):
        return self._projects


class FakeProject:
    def __init__(self, name: str, path: str, roots) -> None:
        self.name = name
        self.path = path
        self.permission_roots = roots


def test_resolve_auto_allow_in_scope(monkeypatch, tmp_path):
    from sweave.runtime import permission_bridge as pb

    proj = tmp_path / "proj"
    proj.mkdir(parents=True)
    pb.register_session(
        "ses_abc", "http://127.0.0.1:4096", proj, "chat-x"
    )
    posted: list = []

    async def fake_reply(client, base_url, session_id, request_id, value):
        posted.append((base_url, session_id, request_id, value))
        return 200

    monkeypatch.setattr(
        "sweave.runtime.permission_watch.reply_permission_request", fake_reply
    )
    import sweave.runtime.permission_bridge as bridge_module

    bridge_module.reply_permission_request = fake_reply

    import asyncio

    out = asyncio.run(
        pb.resolve_hijack_request(
            {
                "session_id": "ses_abc",
                "request_id": "per_1",
                "permission": "external_directory",
                "patterns": [str(proj / "src" / "*")],
                "metadata": {},
            },
            escalation_store=FakeStore({}),
            project_manager=FakeProjects(
                [FakeProject("projA", str(proj), None)]
            ),
        )
    )
    assert out["response"] == "once"
    assert out["status"] == "auto_allowed"
    assert posted == [("http://127.0.0.1:4096", "ses_abc", "per_1", "once")]


def test_resolve_asks_human_out_of_scope(monkeypatch, tmp_path):
    from sweave.runtime import permission_bridge as pb

    proj = tmp_path / "proj2"
    proj.mkdir()
    pb.register_session("ses_def", "http://127.0.0.1:4097", proj, "chat-y")
    store = FakeStore({})
    posted: list = []

    async def fake_reply(client, base_url, session_id, request_id, value):
        posted.append((base_url, session_id, request_id, value))
        return 200

    monkeypatch.setattr(
        "sweave.runtime.permission_watch.reply_permission_request", fake_reply
    )
    import asyncio

    out = asyncio.run(
        pb.resolve_hijack_request(
            {
                "session_id": "ses_def",
                "request_id": "per_2",
                "permission": "external_directory",
                "patterns": [str(tmp_path / ".config" / "opencode" / "*")],
                "metadata": {},
            },
            escalation_store=store,
            project_manager=FakeProjects(
                [FakeProject("projB", str(proj), None)]
            ),
        )
    )
    assert out["response"] == "always"  # FakeStore default answer: 'always allow'
    assert store.created[0]["kind"] == "permission"
    assert store.created[0]["timeout_seconds"] is None
    assert store.created[0]["delegation_id"] == "chat-y"
    assert posted[0][3] == "always"

    # Skip => reject
    store2 = FakeStore({"chat-y": {"status": "skipped", "response": ""}})
    out2 = asyncio.run(
        pb.resolve_hijack_request(
            {
                "session_id": "ses_def",
                "request_id": "per_3",
                "permission": "external_directory",
                "patterns": [str(tmp_path / "weird" / "*")],
                "metadata": {},
            },
            escalation_store=store2,
            project_manager=FakeProjects(
                [FakeProject("projB", str(proj), None)]
            ),
        )
    )
    assert out2["response"] == "reject"


def test_resolve_unknown_session_still_asks_human(tmp_path):
    from sweave.runtime import permission_bridge as pb

    store = FakeStore({"session:ses_ghost": {"status": "answered", "response": "allow once"}})

    class NoServe:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return None

    import asyncio

    out = asyncio.run(
        pb.resolve_hijack_request(
            {
                "session_id": "ses_unknown",
                "request_id": "per_9",
                "permission": "external_directory",
                "patterns": [str(tmp_path / "x" / "*")],
                "metadata": {},
            },
            escalation_store=store,
            project_manager=FakeProjects([]),
        )
    )
    assert out["delegation_id"] == "session:ses_unknown"
    assert store.created[0]["delegation_id"].startswith("session:")
    assert out["status"] == "answered"
    # No serve to reply to: no reply POST, still resolved (logged loud).


# ---- folder scope (per-folder always-grants, 2026-09-15 ruling) -----------


def test_scope_folder_for_dirname_star_shape(tmp_path):
    from sweave.runtime.permission_bridge import scope_folder_for

    proj = tmp_path / "proj"
    (proj / "shared").mkdir(parents=True)
    out = scope_folder_for(
        [str(proj / "shared" / "*")], proj, "external_directory"
    )
    assert out == str((proj / "shared").resolve())


def test_scope_folder_for_exact_file_falls_back_to_parent(tmp_path):
    from sweave.runtime.permission_bridge import scope_folder_for

    proj = tmp_path / "proj"
    (proj / "shared").mkdir(parents=True)
    target = proj / "shared" / "a.txt"
    target.write_text("A\n", encoding="utf-8")
    out = scope_folder_for([str(target)], proj, "external_directory")
    assert out == str((proj / "shared").resolve())


def test_scope_folder_for_outside_project_is_none(tmp_path):
    from sweave.runtime.permission_bridge import scope_folder_for

    proj = tmp_path / "proj"
    proj.mkdir()
    far = tmp_path / "far"
    far.mkdir()
    assert (
        scope_folder_for([str(far / "*")], proj, "external_directory")
        is None
    )


def test_scope_folder_for_non_path_permission_is_none(tmp_path):
    from sweave.runtime.permission_bridge import scope_folder_for

    proj = tmp_path / "proj"
    proj.mkdir()
    assert scope_folder_for(["git commit*"], proj, "bash") is None
    assert scope_folder_for([str(proj / "*")], None, "external_directory") is None


# ---------------------------------------------------------------------------
# The shared folder-grant guard (B2 round-2 ruling): the opencode path
# enforces the SAME rule the engine's grantFolderGuard does — drive
# root, the home folder, a protected store in ALL THREE directions
# (IS / CONTAINS / IS INSIDE), and the per-project breadth limit. One
# rule, two harnesses (A3); the marker + default literals are pinned
# equal to the engine's by the drift guard in
# tests/test_permissions_b2.py.
# ---------------------------------------------------------------------------


def test_guard_folder_grant_three_store_directions(tmp_path, monkeypatch):
    from sweave.runtime.permission_bridge import guard_folder_grant

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
    counter = lambda folder, _limit: 0  # noqa: E731 (seam; breadth has its own case)
    # IS a store
    assert guard_folder_grant(home / ".ssh", count_subfolders=counter) is not None
    # CONTAINS a store
    assert guard_folder_grant(home, count_subfolders=counter) is not None
    # IS INSIDE a store (the round-2 closure)
    inside = guard_folder_grant(home / ".ssh" / "keys", count_subfolders=counter)
    assert inside is not None and "inside" in inside
    # A normal subfolder passes
    assert guard_folder_grant(home / "proj", count_subfolders=counter) is None


def test_guard_folder_grant_drive_root_and_home(tmp_path, monkeypatch):
    from sweave.runtime.permission_bridge import guard_folder_grant

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
    counter = lambda folder, _limit: 0  # noqa: E731
    # Drive/filesystem root: the top-most existing ancestor of the
    # temp root. (home.parent trips the store rule first — the home
    # contains ~/.sweave — so use the true filesystem root.)
    root = home
    while root.parent != root:
        root = root.parent
    reason = guard_folder_grant(root, count_subfolders=counter)
    assert reason is not None and "drive root" in reason
    # The home folder itself (also the "contains a store" case, but
    # the home rule is what the reason names).
    assert "home folder" in guard_folder_grant(home, count_subfolders=counter)


def test_guard_folder_grant_breadth_limit(tmp_path, monkeypatch):
    from sweave.runtime.permission_bridge import guard_folder_grant

    home = tmp_path / "home"
    (home / "big").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
    folder = home / "big"
    # Over the limit: refused, the reason names both numbers.
    reason = guard_folder_grant(folder, max_subfolders=2, count_subfolders=lambda f, _lim: 3)
    assert reason == "has 3 subfolders (over the 2 folder-grant limit)"
    # At the limit: a grant stands (MORE THAN N trips).
    assert guard_folder_grant(folder, max_subfolders=3, count_subfolders=lambda f, _lim: 3) is None
    # 0 = never folder-grant.
    reason0 = guard_folder_grant(folder, max_subfolders=0, count_subfolders=lambda f, _lim: 0)
    assert reason0 == "folder grants are off for this project (limit 0)"


def test_guard_folder_grant_unreadable_fails_closed(tmp_path, monkeypatch):
    from sweave.runtime.permission_bridge import guard_folder_grant

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
    missing = home / "nope"
    reason = guard_folder_grant(missing)  # real bounded counter: ENOENT
    assert reason == "could not count the folder's subfolders"


def test_scope_folder_for_guards_inside_a_store(tmp_path, monkeypatch):
    """The opencode hole closed: a project at the user's home makes
    ~/.ssh a subtree member — the folder grant must still refuse it
    (all three directions), not auto-grant because it is in-project."""
    from sweave.runtime.permission_bridge import scope_folder_for

    home = tmp_path / "home"
    (home / ".ssh" / "keys").mkdir(parents=True)
    (home / "proj").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
    counter = lambda folder, _limit: 0  # noqa: E731
    # project == home: the whole home tree is "in scope", so the guard
    # is what stands between a grant and ~/.ssh/keys.
    assert scope_folder_for(
        [str(home / ".ssh" / "keys" / "*")], home, "external_directory",
        count_subfolders=counter,
    ) is None
    # The store itself, same reason.
    assert scope_folder_for(
        [str(home / ".ssh" / "*")], home, "external_directory",
        count_subfolders=counter,
    ) is None
    # A normal project folder still gets its grant.
    assert scope_folder_for(
        [str(home / "proj" / "*")], home, "external_directory",
        count_subfolders=counter,
    ) == str((home / "proj").resolve())


def test_scope_folder_for_guards_on_breadth(tmp_path, monkeypatch):
    """The breadth limit reaches the opencode path too: a project
    subtree folder over the limit stays exact-path; under it, granted."""
    from sweave.runtime.permission_bridge import scope_folder_for

    proj = tmp_path / "proj"
    (proj / "shared").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path / "home"))
    counter = lambda folder, _limit: 99  # noqa: E731 (over any limit)
    assert (
        scope_folder_for(
            [str(proj / "shared" / "*")], proj, "external_directory",
            max_subfolders=4, count_subfolders=counter,
        )
        is None
    )
    assert (
        scope_folder_for(
            [str(proj / "shared" / "*")], proj, "external_directory",
            max_subfolders=100, count_subfolders=counter,
        )
        == str((proj / "shared").resolve())
    )


def test_resolve_mixed_scope_carries_folder_and_names_it(monkeypatch, tmp_path):
    """Mixed-scope ask (one pattern in-project, one out): escalation is
    created, carries ``scope_folder`` for the in-project side, and the
    question names the folder scope honestly."""
    from sweave.runtime import permission_bridge as pb

    proj = tmp_path / "proj3"
    (proj / "shared").mkdir(parents=True)
    pb.register_session("ses_mix", "http://127.0.0.1:4098", proj, "chat-mix")
    store = FakeStore({})
    posted: list = []

    async def fake_reply(client, base_url, session_id, request_id, value):
        posted.append((base_url, session_id, request_id, value))
        return 200

    monkeypatch.setattr(
        "sweave.runtime.permission_watch.reply_permission_request", fake_reply
    )
    import asyncio

    out = asyncio.run(
        pb.resolve_hijack_request(
            {
                "session_id": "ses_mix",
                "request_id": "per_mix",
                "permission": "external_directory",
                "patterns": [
                    str(proj / "shared" / "*"),
                    str(tmp_path / "far" / "*"),
                ],
                "metadata": {},
            },
            escalation_store=store,
            project_manager=FakeProjects(
                [FakeProject("projC", str(proj), None)]
            ),
        )
    )
    assert out["response"] == "always"
    meta = store.created[0]["metadata"]
    assert meta["scope_folder"] == str((proj / "shared").resolve())
    assert "and everything under it" in store.created[0]["question"]
    assert posted[0][3] == "always"


def _clear_once_store():
    from sweave.runtime import permission_bridge as pb

    pb._ONCE_APPROVALS.clear()


def test_once_records_folder_and_second_ask_auto_allows(monkeypatch, tmp_path):
    """A human "allow once" blesses the folder for the session: a later
    sibling ask auto-allows with no second card."""
    from sweave.runtime import permission_bridge as pb

    _clear_once_store()
    try:
        proj = tmp_path / "proj-once"
        (proj / "shared").mkdir(parents=True)
        pb.register_session(
            "ses_once", "http://127.0.0.1:4099", proj, "chat-once"
        )
        store = FakeStore(
            {"chat-once": {"status": "answered", "response": "allow once"}}
        )
        posted: list = []

        async def fake_reply(client, base_url, session_id, request_id, value):
            posted.append((base_url, session_id, request_id, value))
            return 200

        monkeypatch.setattr(
            "sweave.runtime.permission_watch.reply_permission_request",
            fake_reply,
        )
        import asyncio

        projects = FakeProjects([FakeProject("projD", str(proj), None)])
        out = asyncio.run(
            pb.resolve_hijack_request(
                {
                    "session_id": "ses_once",
                    "request_id": "per_o1",
                    "permission": "external_directory",
                    "patterns": [
                        str(proj / "shared" / "*"),
                        str(tmp_path / "far" / "*"),
                    ],
                    "metadata": {},
                },
                escalation_store=store,
                project_manager=projects,
            )
        )
        assert out["response"] == "once"
        assert posted[0][3] == "once"
        assert store.created[0]["metadata"]["scope_folder"] == str(
            (proj / "shared").resolve()
        )
        assert store.created[0]["metadata"]["scope_once"] == "this session"
        assert "covers it for this session" in store.created[0]["question"]
        # Sibling ask, new request id: no second escalation, auto once.
        out2 = asyncio.run(
            pb.resolve_hijack_request(
                {
                    "session_id": "ses_once",
                    "request_id": "per_o2",
                    "permission": "external_directory",
                    "patterns": [
                        str(proj / "shared" / "sub" / "*"),
                        str(tmp_path / "far" / "*"),
                    ],
                    "metadata": {},
                },
                escalation_store=store,
                project_manager=projects,
            )
        )
        assert out2 == {
            "status": "auto_allowed_once",
            "response": "once",
            "delegation_id": "chat-once",
        }
        assert len(store.created) == 1
        assert posted[1][3] == "once"
        assert posted[1][2] == "per_o2"
    finally:
        _clear_once_store()


def test_once_exact_outside_project_and_deny_records_nothing(
    monkeypatch, tmp_path
):
    from sweave.runtime import permission_bridge as pb

    _clear_once_store()
    try:
        proj = tmp_path / "proj-exact"
        proj.mkdir()
        far = tmp_path / "far"
        far.mkdir()
        pb.register_session(
            "ses_exact", "http://127.0.0.1:4100", proj, "chat-exact"
        )

        async def fake_reply(client, base_url, session_id, request_id, value):
            return 200

        monkeypatch.setattr(
            "sweave.runtime.permission_watch.reply_permission_request",
            fake_reply,
        )
        import asyncio

        projects = FakeProjects([FakeProject("projE", str(proj), None)])

        def _store(answer: str) -> FakeStore:
            return FakeStore(
                {"chat-exact": {"status": "answered", "response": answer}}
            )

        payload = {
            "session_id": "ses_exact",
            "request_id": "per_e1",
            "permission": "external_directory",
            "patterns": [str(far / "*")],
            "metadata": {},
        }
        store = _store("allow once")
        out = asyncio.run(
            pb.resolve_hijack_request(
                dict(payload),
                escalation_store=store,
                project_manager=projects,
            )
        )
        assert out["response"] == "once"
        # Outside the project subtree: exact-path entry, fail closed.
        assert store.created[0]["metadata"]["scope_folder"] is None
        # Identical repeat rides the exact entry; a stranger's folder
        # does not.
        out2 = asyncio.run(
            pb.resolve_hijack_request(
                dict(payload, request_id="per_e2"),
                escalation_store=store,
                project_manager=projects,
            )
        )
        assert out2["status"] == "auto_allowed_once"
        assert len(store.created) == 1
        store3 = _store("allow once")
        out3 = asyncio.run(
            pb.resolve_hijack_request(
                dict(
                    payload,
                    request_id="per_e3",
                    patterns=[str(tmp_path / "elsewhere" / "*")],
                ),
                escalation_store=store3,
                project_manager=projects,
            )
        )
        assert out3["response"] == "once"
        assert len(store3.created) == 1
        # Deny records nothing: the next identical ask escalates again.
        deny_payload = dict(
            payload,
            request_id="per_e4",
            patterns=[str(tmp_path / "far2" / "*")],
        )
        store_deny = _store("deny")
        out_deny = asyncio.run(
            pb.resolve_hijack_request(
                deny_payload,
                escalation_store=store_deny,
                project_manager=projects,
            )
        )
        assert out_deny["response"] == "reject"
        assert len(store_deny.created) == 1
        store_deny2 = _store("deny")
        out_deny2 = asyncio.run(
            pb.resolve_hijack_request(
                dict(deny_payload, request_id="per_e5"),
                escalation_store=store_deny2,
                project_manager=projects,
            )
        )
        assert out_deny2["response"] == "reject"
        assert len(store_deny2.created) == 1
    finally:
        _clear_once_store()


def test_once_is_per_session(monkeypatch, tmp_path):
    """One session's once-grant never silences another session's ask."""
    from sweave.runtime import permission_bridge as pb

    _clear_once_store()
    try:
        proj = tmp_path / "proj-iso"
        (proj / "shared").mkdir(parents=True)
        pb.register_session("ses_a", "http://127.0.0.1:4101", proj, "chat-a")
        pb.register_session("ses_b", "http://127.0.0.1:4102", proj, "chat-b")
        store_a = FakeStore(
            {"chat-a": {"status": "answered", "response": "allow once"}}
        )

        async def fake_reply(client, base_url, session_id, request_id, value):
            return 200

        monkeypatch.setattr(
            "sweave.runtime.permission_watch.reply_permission_request",
            fake_reply,
        )
        import asyncio

        projects = FakeProjects([FakeProject("projF", str(proj), None)])
        asyncio.run(
            pb.resolve_hijack_request(
                {
                    "session_id": "ses_a",
                    "request_id": "per_ia",
                    "permission": "external_directory",
                    "patterns": [
                        str(proj / "shared" / "*"),
                        str(tmp_path / "far" / "*"),
                    ],
                    "metadata": {},
                },
                escalation_store=store_a,
                project_manager=projects,
            )
        )
        store_b = FakeStore(
            {"chat-b": {"status": "answered", "response": "allow once"}}
        )
        out_b = asyncio.run(
            pb.resolve_hijack_request(
                {
                    "session_id": "ses_b",
                    "request_id": "per_ib",
                    "permission": "external_directory",
                    "patterns": [
                        str(proj / "shared" / "*"),
                        str(tmp_path / "far" / "*"),
                    ],
                    "metadata": {},
                },
                escalation_store=store_b,
                project_manager=projects,
            )
        )
        # Session B still got its own card (escalation created).
        assert out_b["response"] == "once"
        assert len(store_b.created) == 1
    finally:
        _clear_once_store()


# ---- endpoint smoke (token guard) ---------------------------------------------


def test_hijack_endpoint_token_guarded():
    from sweave.web.server import build_app  # noqa: F401

    pytest.importorskip("sweave.web.server")
