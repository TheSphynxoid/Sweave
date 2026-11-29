"""Spend limits Task 7: provider balances (OpenRouter only).

Question: what does the provider itself say is left? Owner: the
provider (``openrouter.ai`` ``/api/v1/key`` + ``/api/v1/credits``);
``sweave/spend/balances.py`` only fetches and reduces to numbers.
Security rows: the key goes only to the provider's own host, and the
browser gets numbers only — never key material or unknown fields.
"""

from __future__ import annotations

import httpx
import pytest

from sweave.spend import balances

KEY = "sk-or-v1-SECRET-abcdef"
ALLOWED = {"available", "limit_usd", "remaining_usd", "used_usd", "fetched_at"}


def _transport(seen: list[httpx.Request], *, fail: bool = False):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if fail:
            return httpx.Response(500, json={"error": {"message": f"bad key {KEY}"}})
        if request.url.path == "/api/v1/key":
            return httpx.Response(200, json={"data": {
                "label": KEY[:12] + "...", "limit": 20.0, "usage": 7.5,
                "limit_remaining": 12.5, "is_free_tier": False, "secret_echo": KEY,
            }})
        if request.url.path == "/api/v1/credits":
            return httpx.Response(200, json={"data": {"total_credits": 50.0, "total_usage": 30.0}})
        return httpx.Response(404)

    return httpx.MockTransport(handler)


@pytest.fixture(autouse=True)
def _clear_cache():
    balances.clear_cache()
    yield
    balances.clear_cache()


async def test_fetch_goes_only_to_openrouter_and_returns_numbers_only():
    seen: list[httpx.Request] = []
    async with httpx.AsyncClient(transport=_transport(seen)) as client:
        out = await balances.fetch_openrouter(KEY, client)
    assert seen, "no request made"
    for req in seen:
        assert req.url.host == "openrouter.ai"
        assert req.url.scheme == "https"
        assert req.headers["Authorization"] == f"Bearer {KEY}"
    assert set(out) <= ALLOWED
    assert "SECRET" not in repr(out)
    assert out["available"] is True
    assert out["limit_usd"] == 20.0
    assert out["remaining_usd"] == 12.5
    assert out["used_usd"] == 7.5


async def test_unlimited_key_falls_back_to_account_credits():
    def handler(request):
        if request.url.path == "/api/v1/key":
            return httpx.Response(200, json={"data": {"limit": None, "usage": 3.0,
                                                      "limit_remaining": None}})
        return httpx.Response(200, json={"data": {"total_credits": 50.0, "total_usage": 30.0}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        out = await balances.fetch_openrouter(KEY, client)
    assert out["limit_usd"] is None
    assert out["remaining_usd"] == 20.0
    assert out["used_usd"] == 3.0


async def test_failure_is_unavailable_without_the_key():
    seen: list[httpx.Request] = []
    out = await balances.provider_balance(
        "openrouter", KEY, client_factory=lambda: httpx.AsyncClient(transport=_transport(seen, fail=True)),
    )
    assert out["available"] is False
    assert "SECRET" not in repr(out)


async def test_other_providers_and_missing_key_are_unavailable():
    assert (await balances.provider_balance("anthropic", KEY)) == {"available": False}
    assert (await balances.provider_balance("openrouter", None)) == {"available": False}


async def test_cached_for_sixty_seconds():
    seen: list[httpx.Request] = []
    clock = [1000.0]

    def factory():
        return httpx.AsyncClient(transport=_transport(seen))

    a = await balances.provider_balance("openrouter", KEY, client_factory=factory, now=lambda: clock[0])
    n = len(seen)
    clock[0] += 59
    b = await balances.provider_balance("openrouter", KEY, client_factory=factory, now=lambda: clock[0])
    assert len(seen) == n and a == b
    clock[0] += 2
    await balances.provider_balance("openrouter", KEY, client_factory=factory, now=lambda: clock[0])
    assert len(seen) == 2 * n
