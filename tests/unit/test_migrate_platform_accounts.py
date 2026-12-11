"""One-time migration of the old admins_id list into auth platform accounts."""

import json

import pytest

from scripts import migrate_platform_accounts as migrate


def _write_config(tmp_path, admins):
    path = tmp_path / "cmd_config.json"
    path.write_text(
        json.dumps({"admins_id": admins, "other": 1}, indent=2),
        encoding="utf-8",
    )
    return path


def test_build_payload_carries_platform_and_admin_role():
    payload = migrate.build_payload("alice", "qq", "actor-1")

    assert payload == {
        "platform": "qq",
        "platform_user_id": "alice",
        "role_name": "platform:admin",
        "actor_id": "actor-1",
    }


@pytest.mark.asyncio
async def test_migrate_removes_admins_id(tmp_path, monkeypatch):
    path = _write_config(tmp_path, ["alice", "bob"])
    calls = []

    async def fake_create(payload, *, auth_url, auth_token):
        calls.append(payload["platform_user_id"])
        return True

    monkeypatch.setattr(migrate, "create_account", fake_create)

    count = await migrate.migrate(
        path,
        platform="qq",
        auth_url="http://auth:8001",
        auth_token="secret",
        actor_id="actor-1",
    )

    assert count == 2
    assert calls == ["alice", "bob"]
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert "admins_id" not in saved
    assert saved["other"] == 1


@pytest.mark.asyncio
async def test_existing_account_is_treated_as_success(tmp_path, monkeypatch):
    path = _write_config(tmp_path, ["alice"])

    async def fake_create(payload, *, auth_url, auth_token):
        return True  # 409 is normalized to True by create_account

    monkeypatch.setattr(migrate, "create_account", fake_create)

    assert (
        await migrate.migrate(
            path,
            platform="qq",
            auth_url="http://auth:8001",
            auth_token="secret",
            actor_id="actor-1",
        )
        == 1
    )
    assert "admins_id" not in json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.asyncio
async def test_failure_keeps_config(tmp_path, monkeypatch):
    path = _write_config(tmp_path, ["alice"])

    async def fake_create(payload, *, auth_url, auth_token):
        raise RuntimeError("auth down")

    monkeypatch.setattr(migrate, "create_account", fake_create)

    with pytest.raises(RuntimeError):
        await migrate.migrate(
            path,
            platform="qq",
            auth_url="http://auth:8001",
            auth_token="secret",
            actor_id="actor-1",
        )
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["admins_id"] == ["alice"]


def test_main_returns_nonzero_on_failure(tmp_path, monkeypatch):
    path = _write_config(tmp_path, ["alice"])

    async def failing_migrate(*_args, **_kwargs):
        raise RuntimeError("auth down")

    monkeypatch.setattr(migrate, "migrate", failing_migrate)

    rc = migrate.main(
        [
            "--config",
            str(path),
            "--platform",
            "qq",
            "--auth-url",
            "http://auth:8001",
            "--auth-token",
            "secret",
            "--actor-id",
            "actor-1",
        ]
    )

    assert rc != 0
