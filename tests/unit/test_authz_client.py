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
async def test_stale_snapshot_is_used_when_auth_fails(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(authz, "_now", lambda: clock[0])
    calls = {"count": 0}

    async def fake_request(method, path, **kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            return _snapshot(["bot.tool.admin"])
        raise authz.AuthzUnavailable("down")

    monkeypatch.setattr(authz, "_request", fake_request)

    await authz.resolve_platform("qq", "1")
    clock[0] += 61
    snapshot = await authz.resolve_platform("qq", "1")

    assert snapshot["permissions"] == ["bot.tool.admin"]
    assert calls["count"] == 2


@pytest.mark.asyncio
@pytest.mark.asyncio
async def test_stale_snapshot_expires_after_cap(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(authz, "_now", lambda: clock[0])
    calls = {"count": 0}

    async def fake_request(method, path, **kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            return _snapshot(["bot.tool.admin"])
        raise authz.AuthzUnavailable("down")

    monkeypatch.setattr(authz, "_request", fake_request)

    await authz.resolve_platform("qq", "1")
    clock[0] += authz._STALE_MAX_SECONDS + 1
    with pytest.raises(authz.AuthzUnavailable):
        await authz.resolve_platform("qq", "1")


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
