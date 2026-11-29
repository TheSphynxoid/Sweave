"""Provider balances: what the provider itself says is left.

Question: how much credit does the provider report? Owner: the
provider. Only OpenRouter publishes it for an ordinary API key
(``GET /api/v1/key`` for the key's limit and usage, ``/api/v1/credits``
for the account). Security (SECURITY_PLAN): the key is sent only to
``https://openrouter.ai``, and the reply is reduced to numbers before
it reaches the browser — no key material, no unknown fields. Cached 60 s.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any

import httpx

OPENROUTER_BASE = "https://openrouter.ai/api/v1"
TIMEOUT_S = 10.0
CACHE_S = 60.0
UNAVAILABLE: dict[str, Any] = {"available": False}

_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


def clear_cache() -> None:
    _CACHE.clear()


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


async def _get_data(client: httpx.AsyncClient, path: str, key: str) -> dict[str, Any]:
    resp = await client.get(
        f"{OPENROUTER_BASE}{path}",
        headers={"Authorization": f"Bearer {key}"},
        timeout=TIMEOUT_S,
    )
    resp.raise_for_status()
    data = resp.json().get("data")
    return data if isinstance(data, dict) else {}


async def fetch_openrouter(key: str, client: httpx.AsyncClient) -> dict[str, Any]:
    """The key's limit, remaining and usage (USD). A key with no limit
    falls back to the account's credits for ``remaining_usd``. Numbers
    only; raises on transport or HTTP failure (the caller reduces it)."""
    info = await _get_data(client, "/key", key)
    limit = _num(info.get("limit"))
    used = _num(info.get("usage"))
    remaining = _num(info.get("limit_remaining"))
    if remaining is None:
        try:
            credits = await _get_data(client, "/credits", key)
        except httpx.HTTPError:
            credits = {}
        total, spent = _num(credits.get("total_credits")), _num(credits.get("total_usage"))
        if total is not None and spent is not None:
            remaining = round(total - spent, 6)
    return {
        "available": True,
        "limit_usd": limit,
        "remaining_usd": remaining,
        "used_usd": used,
        "fetched_at": datetime.now().replace(microsecond=0).isoformat(),
    }


async def provider_balance(
    provider: str,
    key: str | None,
    *,
    client_factory: Callable[[], httpx.AsyncClient] | None = None,
    now: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """``{available: false}`` unless the provider publishes a balance and
    a key is configured. Never raises; failures carry a fixed reason."""
    if provider != "openrouter" or not key:
        return dict(UNAVAILABLE)
    cache_key = hashlib.sha256(f"{provider}:{key}".encode()).hexdigest()
    hit = _CACHE.get(cache_key)
    if hit is not None and now() - hit[0] < CACHE_S:
        return dict(hit[1])
    factory = client_factory or (lambda: httpx.AsyncClient(timeout=TIMEOUT_S))
    try:
        async with factory() as client:
            out = await fetch_openrouter(key, client)
    except Exception:  # noqa: BLE001 -- the reason is fixed text: never echo a reply
        return {"available": False, "error": "the provider did not return a balance"}
    _CACHE[cache_key] = (now(), out)
    return dict(out)
