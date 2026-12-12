"""Platform-account management proxied to LKM-auth (admin-only)."""

from __future__ import annotations

from typing import Any

import jwt
from fastapi import APIRouter, Depends, Query, Request

from bot.dashboard.api.auth import (
    AuthContext,
    _extract_dashboard_jwt,
    _extract_raw_api_key,
    _local_dev_mode,
)
from bot.dashboard.responses import ApiError, ok
from bot.lkm import authz

router = APIRouter(tags=["PlatformAccounts"])


async def require_platform_permission(request: Request, permission: str) -> AuthContext:
    """Require an auth-backed admin session with ``permission``.

    API keys are rejected outright: management must be tied to a person.
    """
    if _extract_raw_api_key(request):
        raise ApiError("API keys cannot manage platform accounts", status_code=403)
    token = _extract_dashboard_jwt(request)
    if not token:
        raise ApiError("未授权", status_code=401)
    try:
        payload = jwt.decode(token, request.app.state.jwt_secret, algorithms=["HS256"])
    except jwt.ExpiredSignatureError as exc:
        raise ApiError("Token 过期", status_code=401) from exc
    except jwt.InvalidTokenError as exc:
        raise ApiError("Token 无效", status_code=401) from exc

    username = payload.get("username")
    if not isinstance(username, str) or not username.strip():
        raise ApiError("Token 无效", status_code=401)
    uid = payload.get("uid")
    if not isinstance(uid, str) or not uid.strip():
        if _local_dev_mode(request):
            return AuthContext(username=username, scopes=["*"], via="jwt")
        raise ApiError("Insufficient permission", status_code=403)
    try:
        snapshot = await authz.resolve_user(uid)
    except authz.AuthzRejected as exc:
        raise ApiError(
            "Authorization request rejected", status_code=exc.status_code, data=exc.data
        ) from exc
    except authz.AuthzUnavailable as exc:
        raise ApiError("Authorization unavailable", status_code=503) from exc
    permissions = snapshot.get("permissions") or []
    if permission not in permissions:
        raise ApiError("Insufficient permission", status_code=403)
    return AuthContext(username=username, scopes=["*"], via="jwt", user_id=uid)


async def _read(request: Request) -> AuthContext:
    return await require_platform_permission(request, "platform.account.read")


async def _manage(request: Request) -> AuthContext:
    return await require_platform_permission(request, "platform.account.manage")


def _actor(auth: AuthContext) -> str:
    if not auth.user_id:
        raise ApiError(
            "Managing platform accounts requires an auth-backed session",
            status_code=403,
        )
    return auth.user_id


@router.get("/platform-accounts")
async def list_platform_accounts(
    platform: str | None = Query(default=None),
    role: str | None = Query(default=None),
    q: str | None = Query(default=None),
    status: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    _auth: AuthContext = Depends(_read),
) -> dict[str, Any]:
    params = {
        key: value
        for key, value in {
            "platform": platform,
            "role": role,
            "q": q,
            "status": status,
            "page": page,
            "page_size": page_size,
        }.items()
        if value is not None
    }
    try:
        data = await authz.list_platform_accounts(params)
    except authz.AuthzRejected as exc:
        raise ApiError(
            "Authorization request rejected", status_code=exc.status_code, data=exc.data
        ) from exc
    except authz.AuthzUnavailable as exc:
        raise ApiError("Authorization unavailable", status_code=503) from exc
    return ok(data)


@router.post("/platform-accounts")
async def create_platform_account(
    payload: dict[str, Any],
    _auth: AuthContext = Depends(_manage),
) -> dict[str, Any]:
    body = dict(payload)
    body["actor_id"] = _actor(_auth)
    try:
        data = await authz.create_platform_account(body)
    except authz.AuthzRejected as exc:
        raise ApiError(
            "Authorization request rejected", status_code=exc.status_code, data=exc.data
        ) from exc
    except authz.AuthzUnavailable as exc:
        raise ApiError("Authorization unavailable", status_code=503) from exc
    return ok(data)


@router.patch("/platform-accounts/{account_id}")
async def update_platform_account(
    account_id: str,
    payload: dict[str, Any],
    _auth: AuthContext = Depends(_manage),
) -> dict[str, Any]:
    body = dict(payload)
    body["actor_id"] = _actor(_auth)
    try:
        data = await authz.update_platform_account(account_id, body)
    except authz.AuthzRejected as exc:
        raise ApiError(
            "Authorization request rejected", status_code=exc.status_code, data=exc.data
        ) from exc
    except authz.AuthzUnavailable as exc:
        raise ApiError("Authorization unavailable", status_code=503) from exc
    return ok(data)


@router.delete("/platform-accounts/{account_id}")
async def delete_platform_account(
    account_id: str,
    _auth: AuthContext = Depends(_manage),
) -> dict[str, Any]:
    try:
        data = await authz.delete_platform_account(account_id, _actor(_auth))
    except authz.AuthzRejected as exc:
        raise ApiError(
            "Authorization request rejected", status_code=exc.status_code, data=exc.data
        ) from exc
    except authz.AuthzUnavailable as exc:
        raise ApiError("Authorization unavailable", status_code=503) from exc
    return ok(data)
