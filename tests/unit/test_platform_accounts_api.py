"""Platform-account management: auth-gated dependency and auth proxy calls."""

import datetime
from types import SimpleNamespace

import jwt
import pytest

from bot.dashboard.api import platform_accounts as api
from bot.dashboard.responses import ApiError
from bot.lkm import authz


def _token(payload_extra: dict | None = None) -> str:
    payload = {
        "username": "panel-admin",
        "exp": datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=1),
    }
    payload.update(payload_extra or {})
    return jwt.encode(payload, "secret", algorithm="HS256")


def _request(headers: dict | None = None, *, auth_mode: str = "local"):
    service = SimpleNamespace(config={"dashboard": {"auth_mode": auth_mode}})
    app = SimpleNamespace(
        state=SimpleNamespace(
            jwt_secret="secret",
            services=SimpleNamespace(auth=service),
        )
    )
    return SimpleNamespace(
        headers=headers or {"Authorization": f"Bearer {_token({'uid': 'uid-1'})}"},
        cookies={},
        query_params={},
        app=app,
    )


class _Resolver:
    def __init__(self, permissions):
        self.permissions = permissions

    async def __call__(self, _uid):
        return {"status": "active", "permissions": self.permissions}


@pytest.mark.asyncio
async def test_dependency_requires_permission(monkeypatch):
    monkeypatch.setattr(authz, "resolve_user", _Resolver([]))

    with pytest.raises(ApiError) as exc:
        await api.require_platform_permission(_request(), "platform.account.manage")

    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_dependency_returns_user_context(monkeypatch):
    monkeypatch.setattr(
        authz,
        "resolve_user",
        _Resolver(["platform.account.read"]),
    )

    context = await api.require_platform_permission(_request(), "platform.account.read")

    assert context.user_id == "uid-1"


@pytest.mark.asyncio
async def test_dependency_rejects_api_keys():
    with pytest.raises(ApiError) as exc:
        await api.require_platform_permission(
            _request({"Authorization": "ApiKey abk_test"}),
            "platform.account.read",
        )

    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_dependency_rejects_uid_less_token(monkeypatch):
    monkeypatch.setattr("bot.lkm.sso._load_sso_public_key", lambda: None)
    token = _token()
    with pytest.raises(ApiError) as exc:
        await api.require_platform_permission(
            _request({"Authorization": f"Bearer {token}"}, auth_mode="both"),
            "platform.account.read",
        )

    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_proxy_calls_include_actor(monkeypatch):
    calls = []

    async def fake_request(method, path, **kwargs):
        calls.append((method, path, kwargs))
        return {"rows": [], "total": 0}

    monkeypatch.setattr(authz, "_request", fake_request)

    await authz.list_platform_accounts({"page": 1})
    await authz.create_platform_account(
        {"platform": "qq", "platform_user_id": "1", "actor_id": "a"}
    )
    await authz.update_platform_account(
        "acct-1", {"role_name": "platform:admin", "actor_id": "a"}
    )
    await authz.delete_platform_account("acct-1", "a")

    assert calls[0][0] == "GET"
    assert calls[0][2]["params"] == {"page": 1}
    assert calls[1][0] == "POST"
    assert calls[1][2]["json"]["actor_id"] == "a"
    assert calls[2][1].endswith("/acct-1")
    assert calls[3][0] == "DELETE"
    assert calls[3][2]["params"] == {"actor_id": "a"}
