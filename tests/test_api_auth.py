"""App-level auth gate tests (2026-10-02 security pass).

The suite-wide autouse fixture in ``tests/conftest.py`` turns the
gate OFF; these tests re-enable it and pin the enabled behaviour:

* every ``/api`` route except ``/api/version`` requires the shared
  MCP token (header or SPA cookie), ``/ws`` included;
* cross-origin browser requests are 403 regardless of the token —
  and since the 2026-10-06 audit fix, *port-aware*: a different
  local port is a different origin, on ``/api`` and on ``/ws`` both;
* requests presenting the token *header* skip the browser check
  (the strong secret; the dev proxy's forwarded Origin is its own
  port by design);
* the SPA cookie is minted only for loopback-shaped Hosts — the
  DNS-rebinding chain dies there;
* oversized bodies are 413.
"""

from __future__ import annotations

from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient


@contextmanager
def _auth_gate(monkeypatch, tmp_path, base_url: str = "http://127.0.0.1:8100"):
    """The auth gate ENABLED against the real app lifespan, with a
    tmp-home token. Yields ``(client, token)``; ``base_url`` sets the
    Host header the gate sees (loopback family with the production
    port by default)."""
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

    from sweave.mcp import get_or_create_token
    from sweave.web.server import app

    app.state.auth_enabled = True
    try:
        token = get_or_create_token()
        with TestClient(app, base_url=base_url) as c:
            yield c, token
    finally:
        app.state.auth_enabled = False


@pytest.fixture
def auth_client(monkeypatch, tmp_path):
    """TestClient with the auth gate ENABLED and a tmp-home token."""
    with _auth_gate(monkeypatch, tmp_path) as (c, token):
        yield c, token


class TestApiTokenGate:
    def test_config_without_token_is_401(self, auth_client):
        client, _ = auth_client
        r = client.get("/api/config")
        assert r.status_code == 401

    def test_config_with_wrong_token_is_401(self, auth_client):
        client, _ = auth_client
        r = client.get(
            "/api/config", headers={"X-Sweave-MCP-Token": "not-the-token"}
        )
        assert r.status_code == 401

    def test_config_with_token_header_is_200(self, auth_client):
        client, token = auth_client
        r = client.get("/api/config", headers={"X-Sweave-MCP-Token": token})
        assert r.status_code == 200

    def test_version_is_the_public_smoke_probe(self, auth_client):
        client, _ = auth_client
        r = client.get("/api/version")
        assert r.status_code == 200

    def test_mutation_route_requires_token_too(self, auth_client):
        # H4: the escalate/answer self-approval chain needs the gate
        # on the mutating routes, not just reads.
        client, _ = auth_client
        r = client.post("/api/delegations/deadbeefcafe/answer", json={"response": "y"})
        assert r.status_code == 401


class TestBrowserOriginDefence:
    def test_cross_origin_with_cookie_is_403(self, auth_client):
        # The attack shape: a cross-origin browser request riding the
        # ambient cookie. (A token-HEADER request is a trusted client
        # — curl, the sidecar, the dev proxy — and skips the browser
        # check by design; a browser page cannot set the header on
        # /ws at all, and a cross-origin fetch with it needs a
        # preflight this app never answers.)
        client, token = auth_client
        r = client.get(
            "/api/config",
            headers={
                "Cookie": f"sweave_auth={token}",
                "Origin": "http://evil.example",
            },
        )
        assert r.status_code == 403

    def test_same_loopback_origin_passes(self, auth_client):
        client, token = auth_client
        r = client.get(
            "/api/config",
            headers={
                "X-Sweave-MCP-Token": token,
                "Origin": "http://127.0.0.1:8100",
            },
        )
        assert r.status_code == 200


class TestOriginPortCheck:
    """A different local port is a different origin (2026-10-06
    audit): the hostname-only match let the page of any other local
    server (another dev server, a compromised local tool) ride the
    ambient ``sweave_auth`` cookie — on ``/api`` and, worst, on
    ``/ws``, where the full event stream is readable."""

    def test_cross_port_loopback_origin_with_cookie_is_403(
        self, monkeypatch, tmp_path
    ):
        with _auth_gate(monkeypatch, tmp_path) as (client, token):
            r = client.get(
                "/api/config",
                headers={
                    "Cookie": f"sweave_auth={token}",
                    "Origin": "http://localhost:9999",
                },
            )
            assert r.status_code == 403

    def test_cross_port_origin_with_token_header_passes(
        self, monkeypatch, tmp_path
    ):
        # The dev-proxy shape: a trusted internal client presents the
        # strong secret, and the Origin it forwards is its own port by
        # design. Browsers cannot set the header on /ws at all, and a
        # cross-origin fetch with it needs a preflight this app never
        # answers — so skipping the browser check for header-auth is
        # safe.
        with _auth_gate(monkeypatch, tmp_path) as (client, token):
            r = client.get(
                "/api/config",
                headers={
                    "X-Sweave-MCP-Token": token,
                    "Origin": "http://localhost:9999",
                },
            )
            assert r.status_code == 200

    def test_loopback_alias_same_port_passes(self, monkeypatch, tmp_path):
        # Host 127.0.0.1, page origin localhost — the loopback family
        # stays interchangeable as long as the port matches.
        with _auth_gate(monkeypatch, tmp_path) as (client, token):
            r = client.get(
                "/api/config",
                headers={
                    "Cookie": f"sweave_auth={token}",
                    "Origin": "http://localhost:8100",
                },
            )
            assert r.status_code == 200

    def test_ws_cookie_auth_with_cross_port_origin_is_rejected(
        self, monkeypatch, tmp_path
    ):
        with _auth_gate(monkeypatch, tmp_path) as (client, token):
            with pytest.raises(Exception):
                with client.websocket_connect(
                    "/ws",
                    # TestClient quirk: WS handshakes keep the
                    # "testserver" Host regardless of base_url, so the
                    # Host the gate must see is set explicitly here.
                    headers={
                        "Host": "127.0.0.1:8100",
                        "Cookie": f"sweave_auth={token}",
                        "Origin": "http://localhost:9999",
                    },
                ):
                    pass

    def test_ws_cookie_auth_with_same_port_origin_connects(
        self, monkeypatch, tmp_path
    ):
        with _auth_gate(monkeypatch, tmp_path) as (client, token):
            with client.websocket_connect(
                "/ws",
                headers={
                    "Host": "127.0.0.1:8100",
                    "Cookie": f"sweave_auth={token}",
                    "Origin": "http://127.0.0.1:8100",
                },
            ) as ws:
                # Inside the context = the handshake passed the gate.
                _ = ws


class TestSpaCookie:
    def test_spa_load_mints_cookie_and_cookie_authenticates(
        self, monkeypatch, tmp_path
    ):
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


        from sweave.web.server import app

        app.state.auth_enabled = True
        try:
            # Loopback Host: the cookie must be minted here.
            with TestClient(app, base_url="http://127.0.0.1:8100") as c:
                r = c.get("/")
                set_cookie = r.headers.get("set-cookie", "")
                assert "sweave_auth=" in set_cookie
                assert "HttpOnly" in set_cookie
                assert "SameSite=Strict" in set_cookie
                # httpx carries the cookie jar on follow-up requests
                r2 = c.get("/api/config")
                assert r2.status_code == 200
        finally:
            app.state.auth_enabled = False

    def test_rebound_host_gets_no_cookie(self, monkeypatch, tmp_path):
        from pathlib import Path as PathCls

        monkeypatch.setattr(PathCls, "home", classmethod(lambda cls: tmp_path))

        from sweave.web.server import app

        app.state.auth_enabled = True
        try:
            # A DNS-rebound Host (not loopback) serves nothing that
            # could mint a same-origin cookie.
            with TestClient(app, base_url="http://evil.example:8100") as c:
                r = c.get("/")
                assert r.status_code == 403
                assert "set-cookie" not in r.headers
        finally:
            app.state.auth_enabled = False


class TestBodySizeCap:
    def test_oversized_content_length_is_413(self, auth_client, monkeypatch):
        client, token = auth_client
        import sweave.web.auth as auth_mod

        monkeypatch.setattr(auth_mod, "MAX_BODY_BYTES", 100)
        r = client.post(
            "/api/v2/tasks",
            headers={
                "X-Sweave-MCP-Token": token,
                "Content-Length": "1000",
                "Content-Type": "application/json",
            },
            content=b"x" * 1000,
        )
        assert r.status_code == 413


class TestWsGate:
    def test_ws_without_token_is_rejected(self, auth_client):
        client, _ = auth_client
        with pytest.raises(Exception):  # WebSocketDisconnect on refused handshake
            with client.websocket_connect("/ws"):
                pass

    def test_ws_with_token_header_connects(self, auth_client):
        client, token = auth_client
        with client.websocket_connect(
            "/ws", headers={"X-Sweave-MCP-Token": token}
        ) as ws:
            # The bus is wired by lifespan; being inside the context
            # means the handshake passed the gate.
            _ = ws
