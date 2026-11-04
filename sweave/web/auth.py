"""Local trust boundary for the sweave API (2026-10-02 security pass).

Pure-ASGI middleware (``BaseHTTPMiddleware`` cannot see websocket
scopes). One owner for three rules:

1. **Token gate** — every ``/api/*`` request (except ``/api/version``,
   the documented unauthenticated smoke probe) and every ``/ws``
   handshake must present the shared MCP token
   (:func:`sweave.mcp.get_or_create_token` — same token the engine
   sidecar and MCP stdio server already carry): the
   ``X-Sweave-MCP-Token`` header for programmatic clients, or the
   ``sweave_auth`` cookie for the SPA (HttpOnly, SameSite=Strict —
   browsers attach it same-origin, so the UI needed zero changes).
   Comparison is constant-time.

2. **Browser-origin defence** — a request carrying an ``Origin``
   header that is not the server's own origin is a cross-origin
   browser request (drive-by POST, DNS rebinding): 403. "The server's
   own origin" is port-aware as of the 2026-10-06 audit: the hostname
   must be loopback-shaped (or the configured host) AND the port must
   be the one the request itself addressed — a different local port is
   a different origin, and the old hostname-only match let any other
   local server's page ride the ambient cookie. The rule covers
   ``/ws`` too (a cookie-authed WS handshake is a browser handshake —
   browsers cannot set custom WS headers — so without it any page on
   any localhost port could read the full event stream). Requests
   presenting the token *header* skip this check: the header is the
   strong secret (curl, the sidecar, the dev proxy — whose forwarded
   Origin is its own port by design), and a cross-origin browser
   fetch carrying it would need a preflight this app never answers.
   Header-less clients (curl, python, TestClient, the sidecar) are
   not browsers and are outside CSRF/rebinding scope; the token still
   gates them.

3. **Cookie issuance discipline** — the ``sweave_auth`` cookie is set
   only on non-``/api`` paths whose ``Host`` is loopback-shaped. A
   DNS-rebound Host must never receive ``Set-Cookie``: that is the
   chain that would arm same-origin ``/api`` calls under an
   attacker's origin. Non-loopback binds skip the Host allowlist
   (documented weaker posture — the token still gates ``/api``).

Also enforced here: a 10 MiB ``Content-Length`` cap (413) — no route
legitimately ships bodies that large, and unbounded chat/task bodies
were a trivial memory flood.

The gate is disabled only by flipping ``app.state.auth_enabled`` —
production builds leave it on (``build_app()``), the pytest suite
turns it off in one autouse fixture (``tests/conftest.py``), and the
dedicated gate tests in ``tests/test_api_auth.py`` pin the enabled
behaviour. No config flag: a config-controlled auth switch would be
a rule violated on purpose (AGENTS.md B1).
"""

from __future__ import annotations

import secrets as _secrets
from typing import Any

TOKEN_HEADER = "x-sweave-mcp-token"
COOKIE_NAME = "sweave_auth"
#: The one /api path reachable without the token (smoke probe,
#: documented as such since M1.prep).
_PUBLIC_API_PATHS = frozenset({"/api/version"})
#: Loopback-shaped Host parts allowed to receive Set-Cookie / serve
#: the SPA. ``::1`` arrives bracketed in the Host header.
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
#: Content-Length cap for request bodies.
MAX_BODY_BYTES = 10 * 1024 * 1024

_STATUS_TEXT = {401: "Unauthorized", 403: "Forbidden", 413: "Payload Too Large"}


def _expected_token(app: Any) -> str:
    """The shared MCP token. Imported lazily: sweave.mcp pulls the
    mcp SDK, which the middleware must not require at import time."""
    from sweave.mcp import get_or_create_token

    return get_or_create_token()


def _headers(scope: dict) -> list[tuple[bytes, bytes]]:
    return [(k.decode("latin-1"), v.decode("latin-1")) for k, v in scope.get("headers", [])]


def _get_header(scope: dict, name: str) -> str | None:
    low = name.lower()
    for k, v in _headers(scope):
        if k.lower() == low:
            return v
    return None


def _cookie_value(scope: dict, name: str) -> str | None:
    raw = _get_header(scope, "cookie")
    if not raw:
        return None
    for part in raw.split(";"):
        if "=" in part:
            k, _, v = part.partition("=")
            if k.strip() == name:
                return v.strip()
    return None


def _header_token_ok(scope: dict, expected: str) -> bool:
    """True iff the request presents the token via the *header* —
    the strong secret (programmatic client, engine sidecar, dev
    proxy). A browser page cannot set it on a WS handshake at all,
    and a cross-origin fetch with it requires a preflight this app
    never answers, so header-auth requests are outside the
    browser-origin defence's scope by construction."""
    presented = _get_header(scope, TOKEN_HEADER)
    if not presented:
        return False
    return _secrets.compare_digest(
        presented.encode("utf-8"), expected.encode("utf-8")
    )


def _token_ok(scope: dict, expected: str) -> bool:
    presented = _get_header(scope, TOKEN_HEADER) or _cookie_value(
        scope, COOKIE_NAME
    )
    if not presented:
        return False
    return _secrets.compare_digest(
        presented.encode("utf-8"), expected.encode("utf-8")
    )


def _host_part(scope: dict) -> str:
    host = _get_header(scope, "host") or ""
    if host.startswith("["):  # IPv6 bracket form
        return host[1 : host.find("]")] if "]" in host else host
    return host.split(":")[0].strip().lower()


def _host_port(scope: dict) -> int | None:
    """The port carried by the request's own Host header (``None`` =
    no explicit port, i.e. the scheme default). Handles the IPv6
    bracket form (``[::1]:8100``)."""
    host = _get_header(scope, "host") or ""
    if host.startswith("["):
        close = host.find("]")
        if close == -1:
            return None
        rest = host[close + 1 :]
        if rest.startswith(":") and rest[1:].isdigit():
            return int(rest[1:])
        return None
    if ":" in host:
        candidate = host.rsplit(":", 1)[1]
        if candidate.isdigit():
            return int(candidate)
    return None


def _configured_host(app: Any) -> str | None:
    """Best-effort configured bind host (empty when state is not up)."""
    try:
        state = app.state.app_state
        return str(state.config_manager.get().server.host).lower()
    except Exception:  # noqa: BLE001 -- fail closed, never crash the gate
        return None


def _origin_ok(scope: dict, app: Any) -> bool:
    """True unless a browser cross-origin request is detected.

    No ``Origin`` header → not a browser request → outside scope.
    ``Origin`` present → must be the server's own origin: hostname in
    the loopback family (or the configured host) AND the same port the
    request itself addressed (the Host header; default 80 when absent,
    matching browser Origin serialization). A different port is a
    different origin — the previous hostname-only match accepted
    ``http://localhost:<any-port>`` and let any other local server's
    page ride the ambient cookie (2026-10-06 audit). A request that
    carries an Origin but no Host header cannot be matched at all and
    fails closed; browsers always send Host, so only an anomaly gets
    treated this way."""
    origin = _get_header(scope, "origin")
    if not origin:
        return True
    if not (_get_header(scope, "host") or "").strip():
        return False
    try:
        from urllib.parse import urlparse

        parsed = urlparse(origin)
        host_part = parsed.hostname or ""
        scheme = (parsed.scheme or "").lower()
        origin_port = parsed.port
    except Exception:  # noqa: BLE001
        return False
    allowed = set(_LOOPBACK_HOSTS)
    configured = _configured_host(app)
    if configured:
        allowed.add(configured)
    if host_part.lower() not in allowed:
        return False
    if origin_port is None:
        origin_port = 443 if scheme in ("https", "wss") else 80
    host_port = _host_port(scope)
    if host_port is None:
        host_port = 80
    return origin_port == host_port


async def _send_http_error(send, status: int, message: str) -> None:
    import json as _json

    body = _json.dumps({"detail": message}).encode("utf-8")
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
    ]
    if status == 401:
        headers.append(
            (b"www-authenticate", b'X-Sweave-MCP-Token realm="sweave"')
        )
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": headers,
        }
    )
    await send({"type": "http.response.body", "body": body})


def _set_cookie_header(expected: str) -> bytes:
    return (
        f"{COOKIE_NAME}={expected}; Path=/; HttpOnly; SameSite=Strict"
    ).encode("ascii")


class SweaveAuthMiddleware:
    """See module docstring. Constructed by ``app.add_middleware``."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        app = scope.get("app")
        if app is None or not getattr(app.state, "auth_enabled", True):
            await self.app(scope, receive, send)
            return

        path: str = scope.get("path", "")
        expected = _expected_token(app)

        if scope["type"] == "websocket":
            # /ws carries the full event stream: token required, via
            # the header (programmatic clients, the sidecar, the dev
            # proxy) or the cookie (browser). A cookie-authed
            # handshake is a browser handshake (WS cannot set custom
            # headers), so the same port-aware origin rule as HTTP
            # applies — without it any page on any localhost port
            # could read the stream with the ambient cookie.
            if _header_token_ok(scope, expected):
                await self.app(scope, receive, send)
                return
            if _token_ok(scope, expected):
                if _origin_ok(scope, app):
                    await self.app(scope, receive, send)
                    return
                await send(
                    {
                        "type": "websocket.close",
                        "code": 1008,
                        "reason": "cross-origin websocket rejected",
                    }
                )
                return
            await send(
                {
                    "type": "websocket.close",
                    "code": 1008,
                    "reason": "missing or invalid sweave auth token",
                }
            )
            return

        # -- http scope ------------------------------------------------
        is_api = path.startswith("/api")
        # Browser-origin defence (rule 2), port-aware. Header-auth
        # requests skip it (see _header_token_ok); everyone else —
        # i.e. cookie-carrying browsers — gets the check before any
        # body is read.
        if not _header_token_ok(scope, expected) and not _origin_ok(
            scope, app
        ):
            await _send_http_error(send, 403, "cross-origin request rejected")
            return

        if is_api and path not in _PUBLIC_API_PATHS:
            length = _get_header(scope, "content-length")
            if length and length.isdigit() and int(length) > MAX_BODY_BYTES:
                await _send_http_error(send, 413, "request body too large")
                return
            if not _token_ok(scope, expected):
                await _send_http_error(
                    send,
                    401,
                    "missing or invalid X-Sweave-MCP-Token / sweave_auth cookie",
                )
                return
            await self.app(scope, receive, send)
            return

        # Non-/api paths (SPA, assets) are public to the local
        # operator, but Set-Cookie only goes out to loopback-shaped
        # hosts — a DNS-rebound Host must never mint a cookie.
        if is_api:  # /api/version — public, no cookie logic
            await self.app(scope, receive, send)
            return

        host = _host_part(scope)
        configured = _configured_host(app)
        allowed_hosts = set(_LOOPBACK_HOSTS)
        if configured:
            allowed_hosts.add(configured)
        if host not in allowed_hosts:
            await _send_http_error(
                send, 403, "unrecognised Host header for the local UI"
            )
            return

        presented = _cookie_value(scope, COOKIE_NAME)
        if presented is not None and _secrets.compare_digest(
            presented.encode("utf-8"), expected.encode("utf-8")
        ):
            await self.app(scope, receive, send)  # already authed, no re-set
            return

        async def _send_with_cookie(message: dict) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers.append((b"set-cookie", _set_cookie_header(expected)))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, _send_with_cookie)
