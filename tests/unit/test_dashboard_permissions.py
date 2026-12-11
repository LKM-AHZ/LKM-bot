"""Dashboard JWT permissions: uid propagation and scope-to-point checks."""

import datetime
from types import SimpleNamespace

import jwt
import pytest

from bot.dashboard.api import auth as auth_api
from bot.dashboard.responses import ApiError
from bot.dashboard.services.auth_service import AuthService
from bot.lkm import authz


def _token(payload_extra: dict | None = None) -> str:
    payload = {
        "username": "panel-user",
        "exp": datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=1),
    }
    payload.update(payload_extra or {})
    return jwt.encode(payload, "secret", algorithm="HS256")


def _request(token: str, *, auth_mode: str = "local"):
    service = SimpleNamespace(config={"dashboard": {"auth_mode": auth_mode}})
    app = SimpleNamespace(
        state=SimpleNamespace(
            jwt_secret="secret",
            services=SimpleNamespace(auth=service),
        )
    )
    return SimpleNamespace(
        headers={"Authorization": f"Bearer {token}"},
        cookies={},
        query_params={},
        app=app,
    )


def test_generate_jwt_carries_user_id():
    service = AuthService.__new__(AuthService)
    service.config = {"dashboard": {"jwt_secret": "secret"}}

    token = service.generate_jwt("panel-user", user_id="uid-1")

    payload = jwt.decode(token, "secret", algorithms=["HS256"])
    assert payload["uid"] == "uid-1"
    assert payload["username"] == "panel-user"


@pytest.mark.asyncio
async def test_scope_maps_to_dashboard_permission(monkeypatch):
    monkeypatch.setattr(
        authz,
        "resolve_user",
        AsyncMockResult({"status": "active", "permissions": ["bot.dashboard.chat"]}),
    )

    context = await auth_api.require_scope(_request(_token({"uid": "uid-1"})), "chat")

    assert context.user_id == "uid-1"
    assert context.username == "panel-user"


@pytest.mark.asyncio
async def test_missing_permission_is_forbidden(monkeypatch):
    monkeypatch.setattr(
        authz,
        "resolve_user",
        AsyncMockResult({"status": "active", "permissions": []}),
    )

    with pytest.raises(ApiError) as exc:
        await auth_api.require_scope(_request(_token({"uid": "uid-1"})), "chat")

    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_uid_less_token_allowed_only_in_local_dev(monkeypatch):
    monkeypatch.setattr("bot.lkm.sso._load_sso_public_key", lambda: None)

    context = await auth_api.require_scope(_request(_token()), "chat")

    assert context.user_id is None


@pytest.mark.asyncio
async def test_uid_less_token_denied_in_both_mode(monkeypatch):
    monkeypatch.setattr("bot.lkm.sso._load_sso_public_key", lambda: None)

    with pytest.raises(ApiError) as exc:
        await auth_api.require_scope(_request(_token(), auth_mode="both"), "chat")

    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_uid_less_token_denied_when_sso_is_configured(monkeypatch):
    monkeypatch.setattr("bot.lkm.sso._load_sso_public_key", lambda: "pem")

    with pytest.raises(ApiError) as exc:
        await auth_api.require_scope(_request(_token()), "chat")

    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_auth_failure_returns_503(monkeypatch):
    async def unavailable(_uid):
        raise authz.AuthzUnavailable("down")

    monkeypatch.setattr(authz, "resolve_user", unavailable)

    with pytest.raises(ApiError) as exc:
        await auth_api.require_scope(_request(_token({"uid": "uid-1"})), "chat")

    assert exc.value.status_code == 503


class AsyncMockResult:
    def __init__(self, result):
        self.result = result

    async def __call__(self, _uid):
        return self.result
