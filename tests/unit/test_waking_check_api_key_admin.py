from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from bot.core.pipeline.waking_check.stage import (
    WakingCheckStage,
    star_handlers_registry,
)
from bot.lkm import authz


def _stage() -> WakingCheckStage:
    stage = WakingCheckStage()
    stage.ctx = SimpleNamespace(bot_config={"wake_prefix": [], "plugin_set": ["*"]})
    stage.ignore_bot_self_message = False
    stage.friend_message_needs_wake_prefix = False
    stage.ignore_at_all = False
    stage.disable_builtin_commands = False
    stage.no_permission_reply = True
    stage.ctx.plugin_manager = SimpleNamespace(
        context=SimpleNamespace(get_config=lambda **_: stage.ctx.bot_config)
    )
    stage._umo_auto_name_recorder = MagicMock()
    return stage


def _event(api_key_allow_admin_role, *, role="member", role_resolved=False):
    event = MagicMock()
    event.message_str = "hello"
    event.role = role
    event.get_sender_id.return_value = "admin-user"
    event.get_messages.return_value = []
    event.is_private_chat.return_value = True
    event.get_platform_name.return_value = "webchat"
    extras = {"_api_key_allow_admin_role": api_key_allow_admin_role}
    if role_resolved:
        extras["_role_resolved"] = True
    event.get_extra.side_effect = lambda key=None, default=None: extras.get(
        key, default
    )
    return event


def _snapshot(permissions, *, status="active"):
    return {
        "registered": True,
        "status": status,
        "roles": ["platform:admin" if permissions else "platform:member"],
        "permissions": permissions,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("api_key_allow_admin_role", "expected_role"),
    [
        (False, "member"),
        (True, "admin"),
        (None, "admin"),
    ],
)
async def test_waking_check_enforces_api_key_admin_authorization(
    api_key_allow_admin_role,
    expected_role,
    monkeypatch,
):
    """Only explicitly authorized API requests may assume an admin role."""
    stage = _stage()
    event = _event(api_key_allow_admin_role)
    monkeypatch.setattr(
        authz,
        "resolve_platform",
        AsyncMock(return_value=_snapshot(["bot.tool.admin"])),
    )
    monkeypatch.setattr(
        star_handlers_registry,
        "get_handlers_by_event_type",
        lambda *_args, **_kwargs: [],
    )

    await stage.process(event)

    assert event.role == expected_role


@pytest.mark.asyncio
async def test_waking_check_attaches_platform_permissions(monkeypatch):
    stage = _stage()
    event = _event(None)
    permissions = ["bot.command.admin", "bot.tool.admin"]
    monkeypatch.setattr(
        authz, "resolve_platform", AsyncMock(return_value=_snapshot(permissions))
    )
    monkeypatch.setattr(
        star_handlers_registry,
        "get_handlers_by_event_type",
        lambda *_args, **_kwargs: [],
    )

    await stage.process(event)

    event.set_extra.assert_any_call("_platform_permissions", permissions)


@pytest.mark.asyncio
async def test_disabled_platform_account_stops_event(monkeypatch):
    stage = _stage()
    event = _event(None)
    monkeypatch.setattr(
        authz,
        "resolve_platform",
        AsyncMock(return_value=_snapshot([], status="disabled")),
    )

    await stage.process(event)

    event.stop_event.assert_called_once()


@pytest.mark.asyncio
async def test_role_resolved_event_skips_auth(monkeypatch):
    stage = _stage()
    event = _event(None, role="admin", role_resolved=True)
    resolve = AsyncMock()
    monkeypatch.setattr(authz, "resolve_platform", resolve)

    await stage.process(event)

    resolve.assert_not_awaited()
    assert event.role == "admin"


@pytest.mark.asyncio
async def test_auth_unavailable_defaults_to_member(monkeypatch):
    stage = _stage()
    event = _event(None, role="admin")
    monkeypatch.setattr(
        authz,
        "resolve_platform",
        AsyncMock(side_effect=authz.AuthzUnavailable("down")),
    )
    monkeypatch.setattr(
        star_handlers_registry,
        "get_handlers_by_event_type",
        lambda *_args, **_kwargs: [],
    )

    await stage.process(event)

    assert event.role == "member"
