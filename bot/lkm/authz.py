"""Authorization lookups against LKM-auth for platform and panel principals.

The auth service owns the permission catalog. This client resolves principals
and caches snapshots in-process. A failed refresh falls back to the last known
snapshot; a cold cache raises :class:`AuthzUnavailable` so callers can decide
whether to deny (admin paths) or treat the sender as a default member.
"""

from __future__ import annotations

import os
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx


def _log():
    """Panel logger: LogManager injects the fields loguru formatting needs."""
    from bot.core.log import LogManager

    return LogManager.GetLogger("bot.lkm.authz")


AUTH_BASE_URL_ENV = "LKM_AUTH_BASE_URL"
AUTH_TOKEN_ENV = "LKM_AUTH_INTERNAL_TOKEN"
DEFAULT_TIMEOUT_S = 8.0
CONNECT_TIMEOUT_S = 3.0

_TTL_SECONDS = 60.0
#: A stale snapshot may bridge a short outage, but never outlives this window.
_STALE_MAX_SECONDS = 300.0
_CACHE_MAX = 4096
# ponytail: in-process 60s TTL; permission changes are visible within 60s.
_cache: dict[tuple[str, ...], tuple[float, dict[str, Any]]] = {}
_now = time.monotonic

_PLATFORM_ALIASES = {
    "aiocqhttp": "qq",
    "qq": "qq",
    "discord": "discord",
    "webchat": "webchat",
}


class AuthzUnavailable(Exception):
    """AUTH is unconfigured, unreachable, or returned an unexpected payload."""


def clear_cache() -> None:
    """Drop every cached snapshot (tests and explicit invalidation)."""
    _cache.clear()


def platform_key(raw: str) -> str:
    """Map an adapter platform name to the auth platform key."""
    value = str(raw or "").strip()
    return _PLATFORM_ALIASES.get(value, value)


def _config() -> tuple[str, str]:
    base = (os.environ.get(AUTH_BASE_URL_ENV, "") or "").strip().rstrip("/")
    token = (os.environ.get(AUTH_TOKEN_ENV, "") or "").strip()
    return base, token


async def _request(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
    """Perform one auth internal request and return its JSON object."""
    base, token = _config()
    if not base or not token:
        raise AuthzUnavailable("AUTH authorization is not configured")
    timeout = httpx.Timeout(
        DEFAULT_TIMEOUT_S, connect=min(CONNECT_TIMEOUT_S, DEFAULT_TIMEOUT_S)
    )
    try:
        async with httpx.AsyncClient(
            base_url=base,
            headers={"Authorization": f"Bearer {token}"},
            timeout=timeout,
        ) as client:
            response = await client.request(method, path, **kwargs)
            response.raise_for_status()
            data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise AuthzUnavailable(f"AUTH authorization failed: {exc}") from exc
    if not isinstance(data, dict):
        raise AuthzUnavailable("AUTH returned a non-object body")
    return data


async def _cached(
    key: tuple[str, ...], fetch: Callable[[], Awaitable[dict[str, Any]]]
) -> dict[str, Any]:
    cached = _cache.get(key)
    if cached is not None and _now() - cached[0] < _TTL_SECONDS:
        return cached[1]
    try:
        value = await fetch()
    except Exception as exc:
        # Prefer a stale snapshot over breaking message handling during a short
        # outage; after the cap, fail closed instead of trusting revoked rights.
        if cached is not None and _now() - cached[0] <= _STALE_MAX_SECONDS:
            _log().warning("AUTH authorization unavailable; using stale snapshot")
            return cached[1]
        if isinstance(exc, AuthzUnavailable):
            raise
        raise AuthzUnavailable(str(exc)) from exc
    if len(_cache) >= _CACHE_MAX:
        _cache.pop(next(iter(_cache)))
    _cache[key] = (_now(), value)
    return value


async def resolve_platform(platform: str, platform_user_id: str) -> dict[str, Any]:
    """Resolve a Discord/QQ/webchat principal and its permissions."""
    key = ("platform", platform_key(platform), str(platform_user_id))
    payload = {
        "principal_type": "platform_account",
        "platform": key[1],
        "platform_user_id": key[2],
    }

    async def fetch() -> dict[str, Any]:
        return await _request(
            "POST", "/api/v1/auth/internal/authz/resolve", json=payload
        )

    return await _cached(key, fetch)


async def resolve_user(user_id: str) -> dict[str, Any]:
    """Resolve a community user (bot panel session) and its permissions."""
    key = ("user", str(user_id))
    payload = {"principal_type": "user", "user_id": str(user_id)}

    async def fetch() -> dict[str, Any]:
        return await _request(
            "POST", "/api/v1/auth/internal/authz/resolve", json=payload
        )

    return await _cached(key, fetch)


async def check_platform(platform: str, platform_user_id: str, permission: str) -> bool:
    """Whether a platform principal currently holds ``permission``."""
    snapshot = await resolve_platform(platform, platform_user_id)
    permissions = snapshot.get("permissions")
    return isinstance(permissions, (list, tuple)) and permission in permissions


async def list_platform_accounts(params: dict[str, Any]) -> dict[str, Any]:
    """List platform accounts through the auth management seam."""
    return await _request(
        "GET", "/api/v1/auth/internal/platform-accounts", params=params
    )


async def create_platform_account(payload: dict[str, Any]) -> dict[str, Any]:
    """Create a platform account (payload must include ``actor_id``)."""
    return await _request(
        "POST", "/api/v1/auth/internal/platform-accounts", json=payload
    )


async def update_platform_account(
    account_id: str, payload: dict[str, Any]
) -> dict[str, Any]:
    """Patch a platform account (payload must include ``actor_id``)."""
    return await _request(
        "PATCH",
        f"/api/v1/auth/internal/platform-accounts/{account_id}",
        json=payload,
    )


async def delete_platform_account(account_id: str, actor_id: str) -> dict[str, Any]:
    """Delete a platform account with an explicit actor."""
    return await _request(
        "DELETE",
        f"/api/v1/auth/internal/platform-accounts/{account_id}",
        params={"actor_id": actor_id},
    )


async def platform_admin_names(platform: str) -> tuple[str, ...]:
    """Return active platform-admin ids for a platform (reserved usernames)."""
    key = ("admin_names", platform_key(platform))

    async def fetch() -> dict[str, Any]:
        return await _request(
            "GET",
            "/api/v1/auth/internal/platform-accounts",
            params={
                "platform": key[1],
                "role": "platform:admin",
                "status": "active",
                "page_size": 200,
            },
        )

    data = await _cached(key, fetch)
    rows = data.get("rows")
    if not isinstance(rows, list):
        return ()
    return tuple(
        str(row["platform_user_id"])
        for row in rows
        if isinstance(row, dict)
        and row.get("role_name") == "platform:admin"
        and row.get("status", "active") == "active"
        and row.get("platform_user_id")
    )
