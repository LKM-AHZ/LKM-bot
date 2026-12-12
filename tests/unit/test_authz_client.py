"""LKM-auth authorization client: caching and failure behavior."""

import pytest

from bot.lkm import authz


def _snapshot(permissions=None, *, registered=True, status="active"):
    return {
        "registered": registered,
        "status": status,
        "roles": ["platform:member"],
        "permissions": permissions or [],
    }


@pytest.fixture(autouse=True)
def _clean():
    authz.clear_cache()
    yield
    authz.clear_cache()


def test_platform_key_mapping():
    assert authz.platform_key("aiocqhttp") == "qq"
    assert authz.platform_key("qq") == "qq"
    assert authz.platform_key("discord") == "discord"
    assert authz.platform_key("webchat") == "webchat"
    assert authz.platform_key("lark") == "lark"


@pytest.mark.asyncio
async def test_resolve_platform_caches_by_identity(monkeypatch):
    calls = []

    async def fake_request(method, path, **kwargs):
        calls.append((method, path, kwargs))
        return _snapshot(["bot.tool.member"])

    monkeypatch.setattr(authz, "_request", fake_request)

    first = await authz.resolve_platform("discord", "1")
    second = await authz.resolve_platform("discord", "1")

    assert first == second
    assert len(calls) == 1
    assert calls[0][1] == "/api/v1/auth/internal/authz/resolve"
    assert calls[0][2]["json"]["platform_user_id"] == "1"


@pytest.mark.asyncio
async def test_unregistered_account_is_returned_verbatim(monkeypatch):
    async def fake_request(method, path, **kwargs):
        return _snapshot(["bot.tool.member"], registered=False, status="unregistered")

    monkeypatch.setattr(authz, "_request", fake_request)

    snapshot = await authz.resolve_platform("discord", "missing")

    assert snapshot["registered"] is False
    assert snapshot["status"] == "unregistered"


@pytest.mark.asyncio
async def test_cache_evicts_oldest(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(authz, "_now", lambda: clock[0])
    monkeypatch.setattr(authz, "_CACHE_MAX", 2)

    async def fake_request(method, path, **kwargs):
        return _snapshot()

    monkeypatch.setattr(authz, "_request", fake_request)

    for index in range(3):
        await authz.resolve_platform("qq", str(index))

    assert len(authz._cache) == 2
    assert ("platform", "qq", "0") not in authz._cache


@pytest.mark.asyncio
async def test_unconfigured_raises(monkeypatch):
    monkeypatch.setattr(authz, "_config", lambda: ("", ""))

    with pytest.raises(authz.AuthzUnavailable):
        await authz.resolve_platform("qq", "1")


@pytest.mark.asyncio
async def test_expired_admin_snapshot_is_rejected_and_evicted_when_auth_fails(
    monkeypatch,
):
    clock = [1000.0]
    monkeypatch.setattr(authz, "_now", lambda: clock[0])
    calls = 0

    async def fake_request(method, path, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return _snapshot(["bot.tool.admin"])
        raise authz.AuthzUnavailable("down")

    monkeypatch.setattr(authz, "_request", fake_request)
    await authz.resolve_platform("qq", "1")
    clock[0] += 59
    assert await authz.check_platform("qq", "1", "bot.tool.admin")
    clock[0] += 1
    with pytest.raises(authz.AuthzUnavailable):
        await authz.resolve_platform("qq", "1")
    assert ("platform", "qq", "1") not in authz._cache
    assert calls == 2


@pytest.mark.asyncio
async def test_auth_failure_without_cache_raises(monkeypatch):
    async def fake_request(method, path, **kwargs):
        raise authz.AuthzUnavailable("down")

    monkeypatch.setattr(authz, "_request", fake_request)

    with pytest.raises(authz.AuthzUnavailable):
        await authz.resolve_platform("qq", "cold")


@pytest.mark.asyncio
async def test_check_platform_reads_snapshot_permissions(monkeypatch):
    async def fake_request(method, path, **kwargs):
        return _snapshot(["bot.tool.admin"])

    monkeypatch.setattr(authz, "_request", fake_request)

    assert await authz.check_platform("qq", "1", "bot.tool.admin")
    assert not await authz.check_platform("qq", "1", "bot.command.member")


@pytest.mark.asyncio
async def test_platform_admin_names_filters_active_admins(monkeypatch):
    calls = []

    async def fake_request(method, path, **kwargs):
        calls.append((method, path, kwargs))
        return {
            "rows": [
                {"platform_user_id": "alice", "role_name": "platform:admin"},
                {"platform_user_id": "bob", "role_name": "platform:member"},
            ]
        }

    monkeypatch.setattr(authz, "_request", fake_request)

    names = await authz.platform_admin_names("webchat")

    assert names == ("alice",)
    assert calls[0][2]["params"]["role"] == "platform:admin"
    assert calls[0][2]["params"]["status"] == "active"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [403, 409, 422])
async def test_platform_management_preserves_auth_business_status(monkeypatch, status):
    import httpx

    from bot.dashboard.api import platform_accounts
    from bot.dashboard.api.auth import AuthContext
    from bot.dashboard.responses import ApiError

    def reject(request):
        return httpx.Response(status, json={"message": "Business rejection"})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(authz, "_config", lambda: ("http://auth", "internal"))
    monkeypatch.setattr(
        authz.httpx,
        "AsyncClient",
        lambda **kw: real_client(**kw, transport=httpx.MockTransport(reject)),
    )
    with pytest.raises(ApiError) as result:
        await platform_accounts.create_platform_account(
            {"platform": "discord", "platform_user_id": "1"},
            AuthContext(username="admin", scopes=["*"], user_id="actor"),
        )
    assert result.value.status_code == status
    assert result.value.data == {"message": "Business rejection"}
