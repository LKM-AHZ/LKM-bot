import asyncio
import copy
import io
import os
import re
import shutil
import sys
import uuid
import zipfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
import pytest_asyncio
from werkzeug.datastructures import FileStorage

from bot.core import LogBroker
from bot.core.core_lifecycle import BotCoreLifecycle
from bot.core.db.sqlite import SQLiteDatabase
from bot.core.desktop_runtime import DESKTOP_MANAGED_RESTART_MESSAGE
from bot.core.message.interactive_ui import ViewSpec
from bot.core.resource_settings import ResourceRef
from bot.core.skills.skill_manager import SkillInfo
from bot.core.star.star import StarMetadata, star_registry
from bot.core.star.star_handler import star_handlers_registry
from bot.core.utils.pip_installer import PipInstallError
from bot.dashboard.asgi_runtime import FastAPIAppAdapter, jsonify
from bot.dashboard.server import BotDashboard
from bot.dashboard.services import auth_service
from bot.dashboard.services.auth_service import DASHBOARD_JWT_COOKIE_NAME
from bot.dashboard.services.plugin_page_service import PluginPageService
from bot.dashboard.services.plugin_service import PluginService
from bot.dashboard.services.skills_service import SkillsService
from tests.fixtures.helpers import (
    MockPluginBuilder,
    create_mock_updater_install,
)

PLUGIN_PAGE_DEMO_NAME = "bot_plugin_page_demo"
PLUGIN_PAGE_DEMO_PAGE_NAME = "bridge-demo"


def test_skills_service_marks_inactive_plugin_skills(monkeypatch):
    skills = [
        SkillInfo(
            name="local-skill",
            description="",
            path="SKILL.md",
            active=True,
            source_type="local_only",
        ),
        SkillInfo(
            name="active-plugin-skill",
            description="",
            path="SKILL.md",
            active=True,
            source_type="plugin",
            plugin_name="bot_plugin_active",
            plugin_id="unknown/active",
        ),
        SkillInfo(
            name="inactive-plugin-skill",
            description="",
            path="SKILL.md",
            active=True,
            source_type="plugin",
            plugin_name="bot_plugin_inactive",
            plugin_id="unknown/inactive",
        ),
    ]
    skill_manager = SimpleNamespace(
        list_skills=MagicMock(return_value=skills),
        get_sandbox_skills_cache_status=lambda: {},
    )
    plugins = [
        StarMetadata(
            name="active",
            display_name="Active Plugin",
            root_dir_name="bot_plugin_active",
            activated=True,
        ),
        StarMetadata(
            name="inactive",
            display_name="Inactive Plugin",
            root_dir_name="bot_plugin_inactive",
            activated=False,
        ),
    ]
    core_lifecycle = SimpleNamespace(
        bot_config={"provider_settings": {}},
        plugin_manager=SimpleNamespace(
            context=SimpleNamespace(get_all_stars=lambda: plugins)
        ),
    )
    monkeypatch.setattr(
        "bot.dashboard.services.skills_service.SkillManager",
        lambda: skill_manager,
    )

    result = SkillsService(core_lifecycle).get_skills()

    assert result["runtime"] == "none"
    skill_manager.list_skills.assert_called_once_with(
        active_only=False,
        runtime="none",
        show_sandbox_path=False,
        include_same_names=True,
    )
    assert [skill["name"] for skill in result["skills"]] == [
        "local-skill",
        "active-plugin-skill",
        "inactive-plugin-skill",
    ]
    assert result["skills"][1]["plugin_display_name"] == "Active Plugin"
    assert result["skills"][1]["plugin_active"] is True
    assert result["skills"][2]["plugin_display_name"] == "Inactive Plugin"
    assert result["skills"][2]["plugin_active"] is False
    assert result["skills"][2]["resource"]["source_id"] == "unknown/inactive"


def _removed_md5_hint_alias_key() -> str:
    return "le" + "gacy_pwd_hint"


def _assert_cookie_samesite_strict(cookie_header: str) -> None:
    """Assert that a cookie header carries a strict SameSite attribute.

    Args:
        cookie_header: The raw Set-Cookie header value to inspect.
    """
    assert "samesite=strict" in cookie_header.lower()


async def _wait_for_update_progress(
    test_client,
    authenticated_header: dict,
    progress_id: str,
    *,
    use_v1: bool = True,
) -> dict:
    """Wait until a dashboard update task reaches a terminal status.

    Args:
        test_client: Quart/FastAPI adapter test client.
        authenticated_header: Headers for authenticated dashboard requests.
        progress_id: Update progress id to poll.
        use_v1: Poll the current WebUI endpoint instead of its legacy fallback.

    Returns:
        The progress response payload.
    """
    path = (
        f"/api/v1/updates/progress/{progress_id}"
        if use_v1
        else f"/api/update/progress?id={progress_id}"
    )
    for _ in range(100):
        response = await test_client.get(path, headers=authenticated_header)
        data = await response.get_json()
        if data["data"].get("status") in {"success", "error"}:
            return data
        await asyncio.sleep(0.01)
    pytest.fail(f"Update task did not finish: {progress_id}")


@pytest.fixture
def registered_plugin_page(core_lifecycle_td: BotCoreLifecycle, monkeypatch):
    plugin_root = (
        Path(core_lifecycle_td.plugin_manager.plugin_store_path) / PLUGIN_PAGE_DEMO_NAME
    )
    page_root = plugin_root / "pages" / PLUGIN_PAGE_DEMO_PAGE_NAME
    i18n_root = plugin_root / ".astrbot-plugin" / "i18n"
    shared_root = page_root / "shared"
    images_root = page_root / "images"
    shared_root.mkdir(parents=True, exist_ok=True)
    images_root.mkdir(parents=True, exist_ok=True)
    i18n_root.mkdir(parents=True, exist_ok=True)

    (page_root / "index.html").write_text(
        """
<!doctype html>
<html>
  <head>
    <meta charset="utf-8" />
    <title>Plugin Page Demo</title>
    <link rel="stylesheet" href="shared/base.css" />
  </head>
  <body>
    <h1>Single plugin Page with internal navigation</h1>
    <div id="app"></div>
    <script type="module" src="app.js"></script>
  </body>
</html>
""".strip(),
        encoding="utf-8",
    )
    (page_root / "app.js").write_text(
        """
import React from "react";
import "./shared/common.js";

function renderTabs() {
  return ["dashboard", "settings"];
}

window.renderTabs = renderTabs;
""".strip(),
        encoding="utf-8",
    )
    (shared_root / "common.js").write_text(
        "window.__pluginCommonLoaded = true;\n", encoding="utf-8"
    )
    (shared_root / "base.css").write_text(
        'body { background-image: url("../images/logo.svg"); }\n',
        encoding="utf-8",
    )
    (images_root / "logo.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg"></svg>\n',
        encoding="utf-8",
    )
    (i18n_root / "zh-CN.json").write_text(
        """
{
  "metadata": {
    "display_name": "插件页面演示"
  },
  "pages": {
    "bridge-demo": {
      "title": "Bridge 演示页"
    }
  }
}
""".strip(),
        encoding="utf-8",
    )

    plugin = StarMetadata(
        name=PLUGIN_PAGE_DEMO_NAME,
        author="LKMBot Test",
        desc="Plugin Page demo",
        version="1.0.0",
        display_name="Plugin Page Demo",
        root_dir_name=PLUGIN_PAGE_DEMO_NAME,
        activated=True,
    )

    monkeypatch.setattr(
        core_lifecycle_td.plugin_manager.context,
        "get_all_stars",
        lambda: [plugin],
    )

    try:
        yield plugin
    finally:
        shutil.rmtree(plugin_root, ignore_errors=True)


@pytest_asyncio.fixture(scope="module")
async def core_lifecycle_td(tmp_path_factory, dashboard_test_config):
    """Creates and initializes a core lifecycle instance with a temporary database."""
    tmp_db_path = tmp_path_factory.mktemp("data") / "test_data_v3.db"
    db = SQLiteDatabase(str(tmp_db_path))
    log_broker = LogBroker()
    core_lifecycle = BotCoreLifecycle(log_broker, db)
    core_lifecycle.bot_config = dashboard_test_config
    await core_lifecycle.initialize()
    try:
        yield core_lifecycle
    finally:
        # 优先停止核心生命周期以释放资源（包括关闭 MCP 等后台任务）
        try:
            _stop_res = core_lifecycle.stop()
            if asyncio.iscoroutine(_stop_res):
                await _stop_res
        except Exception:
            # 停止过程中如有异常，不影响后续清理
            pass


@pytest.fixture(scope="module")
def app(core_lifecycle_td: BotCoreLifecycle):
    """Creates a FastAPIAppAdapter app instance for testing."""
    shutdown_event = asyncio.Event()
    # The db instance is already part of the core_lifecycle_td
    server = BotDashboard(core_lifecycle_td, core_lifecycle_td.db, shutdown_event)
    server.app._dashboard_server = server  # expose for test cleanup
    return server.app


class _ConfigWithAttributes(dict):
    """Minimal config stub that supports the generated-password attribute."""


def test_dashboard_serves_data_dist_when_index_exists(
    core_lifecycle_td: BotCoreLifecycle,
    monkeypatch,
    tmp_path,
):
    data_dir = tmp_path / "data"
    user_dist = data_dir / "dist"
    user_dist.mkdir(parents=True)
    (user_dist / "index.html").write_text("panel", encoding="utf-8")

    monkeypatch.setattr(
        "bot.core.dashboard_assets.get_bot_data_path",
        lambda: str(data_dir),
    )

    shutdown_event = asyncio.Event()
    server = BotDashboard(core_lifecycle_td, core_lifecycle_td.db, shutdown_event)

    assert server.data_path == str(user_dist.absolute())


def test_dashboard_ignores_data_dist_without_index(
    core_lifecycle_td: BotCoreLifecycle,
    monkeypatch,
    tmp_path,
):
    data_dir = tmp_path / "data"
    (data_dir / "dist").mkdir(parents=True)

    monkeypatch.setattr(
        "bot.core.dashboard_assets.get_bot_data_path",
        lambda: str(data_dir),
    )

    monkeypatch.setattr(
        "bot.core.dashboard_assets.__file__",
        str(tmp_path / "bot" / "core" / "dashboard_assets.py"),
    )

    shutdown_event = asyncio.Event()
    server = BotDashboard(core_lifecycle_td, core_lifecycle_td.db, shutdown_event)

    assert server.data_path is None


_TEST_JWT_UID = "test-admin"
_TEST_PERMISSIONS = sorted(
    {
        "bot.dashboard." + scope.replace(":", ".")
        for scope in (
            "bot",
            "provider",
            "persona",
            "im",
            "config",
            "chat",
            "data",
            "file",
            "plugin",
            "mcp",
            "skill",
            "kb",
            "system",
            "tool",
            "chat:admin",
        )
    }
    | {"platform.account.read", "platform.account.manage"}
)


@pytest.fixture(autouse=True)
def _allow_dashboard_authz(monkeypatch: pytest.MonkeyPatch) -> None:
    """Integration deployments resolve permissions through AUTH; tests grant them all."""

    async def _resolve_user(uid: str) -> dict:
        assert uid == _TEST_JWT_UID
        return {"permissions": _TEST_PERMISSIONS}

    monkeypatch.setattr("bot.lkm.authz.resolve_user", _resolve_user)


@pytest_asyncio.fixture(scope="module")
async def authenticated_header(
    app: FastAPIAppAdapter, core_lifecycle_td: BotCoreLifecycle
) -> dict[str, str]:
    """Mint the same dashboard JWT the SSO exchange produces."""
    token = auth_service.AuthService(
        core_lifecycle_td.db, core_lifecycle_td.bot_config
    ).generate_jwt("lkmbot", auth_source="sso", user_id=_TEST_JWT_UID)
    return {"Authorization": f"Bearer {token}"}


def _dashboard_cookie_header(core_lifecycle_td: BotCoreLifecycle) -> dict[str, str]:
    """Authenticate with the httpOnly SSO cookie instead of a Bearer header."""
    token = auth_service.AuthService(
        core_lifecycle_td.db, core_lifecycle_td.bot_config
    ).generate_jwt("lkmbot", auth_source="sso", user_id=_TEST_JWT_UID)
    return {"Cookie": f"{DASHBOARD_JWT_COOKIE_NAME}={token}"}


@pytest.mark.asyncio
async def test_public_versions_endpoint_does_not_require_auth(app: FastAPIAppAdapter):
    test_client = app.test_client()

    response = await test_client.get("/api/v1/stats/versions")
    data = await response.get_json()

    assert response.status_code == 200
    assert data["status"] == "ok"
    assert data["data"]["astrbot_version"]
    assert "webui_version" in data["data"]
    assert "bot_code_version" in data["data"]
    assert "change_pwd_hint" not in data["data"]
    assert "md5_pwd_hint" not in data["data"]
    assert "password_upgrade_required" not in data["data"]


@pytest.mark.asyncio
async def test_plugin_web_api_supports_dynamic_route(
    app: FastAPIAppAdapter,
    core_lifecycle_td: BotCoreLifecycle,
    authenticated_header: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
):
    calls = []

    async def group_detail(name: str):
        calls.append(name)
        return jsonify({"name": name})

    monkeypatch.setattr(
        core_lifecycle_td.star_context,
        "registered_web_apis",
        [
            (
                f"/{PLUGIN_PAGE_DEMO_NAME}/groups/<name>",
                group_detail,
                ["GET"],
                "Group detail",
            ),
        ],
    )

    test_client = app.test_client()
    response = await test_client.get(
        f"/api/v1/plugins/extensions/{PLUGIN_PAGE_DEMO_NAME}/groups/example",
        headers=authenticated_header,
    )
    data = await response.get_json()

    assert response.status_code == 200
    assert data == {"name": "example"}
    assert calls == ["example"]


def test_plugin_page_view_content_path_escapes_plugin_name():
    assert (
        PluginPageService.build_plugin_page_view_content_path(
            "plugin with space", "main page", "token"
        )
        == "/api/v1/plugins/plugin%20with%20space/views/main%20page/_t/token/"
    )
    assert (
        PluginPageService.build_plugin_page_view_content_path(
            "plugin with space", "main page", "token", "assets/main file.js"
        )
        == "/api/v1/plugins/plugin%20with%20space/views/main%20page/_t/token/assets/main%20file.js"
    )


@pytest.mark.asyncio
async def test_plugin_get_excludes_scanned_pages(
    app: FastAPIAppAdapter,
    authenticated_header: dict,
    registered_plugin_page: StarMetadata,
):
    test_client = app.test_client()
    response = await test_client.get("/api/v1/plugins", headers=authenticated_header)
    assert response.status_code == 200
    data = await response.get_json()
    assert data["status"] == "ok"

    plugin = next(
        item for item in data["data"] if item["name"] == PLUGIN_PAGE_DEMO_NAME
    )
    assert plugin["activated"] is True
    assert "page" not in plugin
    assert "pages" in plugin
    assert isinstance(plugin["pages"], list)
    assert PLUGIN_PAGE_DEMO_PAGE_NAME in plugin["pages"]
    assert "icon_url" not in plugin["views"][0]


@pytest.mark.asyncio
async def test_plugin_view_list_issues_a_scoped_icon_url(
    app: FastAPIAppAdapter,
    core_lifecycle_td: BotCoreLifecycle,
    authenticated_header: dict,
    registered_plugin_page: StarMetadata,
):
    pages = PluginPageService(core_lifecycle_td.plugin_manager)
    root = pages.get_plugin_root_dir(registered_plugin_page)
    svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="18" height="18"/>'
    (root / "icons").mkdir()
    (root / "icons" / "dashboard.svg").write_bytes(svg)
    registered_plugin_page.views = [
        ViewSpec(name=PLUGIN_PAGE_DEMO_PAGE_NAME, icon="icons/dashboard.svg"),
    ]

    client = app.test_client()
    listing = await client.get("/api/v1/plugins", headers=authenticated_header)
    assert listing.status_code == 200
    plugin = next(
        item
        for item in (await listing.get_json())["data"]
        if item["name"] == PLUGIN_PAGE_DEMO_NAME
    )
    icon_url = plugin["views"][0]["icon_url"]
    assert "dashboard.svg" not in icon_url
    response = await client.get(icon_url)
    assert response.status_code == 200
    assert await response.get_data() == svg
    assert response.headers["content-type"] == "image/svg+xml"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in response.headers["content-security-policy"]

    other_page = icon_url.replace(f"/views/{PLUGIN_PAGE_DEMO_PAGE_NAME}/", "/views/other/")
    assert (await client.get(other_page)).status_code == 401
    asset_url = icon_url.replace("/icon/", "/_t/") + "/app.js"
    assert (await client.get(asset_url)).status_code == 401
    registered_plugin_page.activated = False
    assert (await client.get(icon_url)).status_code == 404


@pytest.mark.parametrize(
    "icon_path",
    ["missing.svg", "../outside.svg", "C:/outside.svg", "pages/bridge-demo/app.js", "linked.svg"],
)
@pytest.mark.asyncio
async def test_plugin_view_icon_rejects_unavailable_files(
    app: FastAPIAppAdapter,
    core_lifecycle_td: BotCoreLifecycle,
    authenticated_header: dict,
    registered_plugin_page: StarMetadata,
    icon_path: str,
):
    if icon_path == "linked.svg":
        service = PluginPageService(core_lifecycle_td.plugin_manager)
        root = service.get_plugin_root_dir(registered_plugin_page)
        outside = root.parent / "outside.svg"
        outside.write_text("<svg/>", encoding="utf-8")
        try:
            (root / icon_path).symlink_to(outside)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                pytest.skip("symlink creation is not permitted on this platform")
            raise

    registered_plugin_page.views = [ViewSpec(name=PLUGIN_PAGE_DEMO_PAGE_NAME, icon=icon_path)]
    client = app.test_client()
    view = await client.get(
        f"/api/v1/plugins/{PLUGIN_PAGE_DEMO_NAME}/views/{PLUGIN_PAGE_DEMO_PAGE_NAME}",
        headers=authenticated_header,
    )
    assert view.status_code == 200
    icon_url = (await view.get_json())["data"]["icon_url"]
    assert (await client.get(icon_url)).status_code == 404


@pytest.mark.asyncio
async def test_plugin_detail_includes_scanned_page_component(
    app: FastAPIAppAdapter,
    authenticated_header: dict,
    registered_plugin_page: StarMetadata,
):
    test_client = app.test_client()
    response = await test_client.get(
        f"/api/v1/plugins/by-id?plugin_id={PLUGIN_PAGE_DEMO_NAME}",
        headers=authenticated_header,
    )
    assert response.status_code == 200
    data = await response.get_json()
    assert data["status"] == "ok"

    page_components = [
        component
        for component in data["data"]["components"]
        if component["type"] == "page"
    ]
    assert page_components == [
        {
            "type": "page",
            "name": PLUGIN_PAGE_DEMO_PAGE_NAME,
            "title": PLUGIN_PAGE_DEMO_PAGE_NAME,
            "page_name": PLUGIN_PAGE_DEMO_PAGE_NAME,
            "i18n_key": f"views.{PLUGIN_PAGE_DEMO_PAGE_NAME}",
            "description": "",
            "plugin_name": PLUGIN_PAGE_DEMO_NAME,
            "plugin_marketplace_name": PLUGIN_PAGE_DEMO_NAME.replace("_", "-"),
        }
    ]


@pytest.mark.asyncio
async def test_plugin_page_entry_returns_signed_content_path(
    app: FastAPIAppAdapter,
    authenticated_header: dict,
    registered_plugin_page: StarMetadata,
):
    test_client = app.test_client()
    response = await test_client.get(
        (
            f"/api/v1/plugins/view?plugin_id={PLUGIN_PAGE_DEMO_NAME}"
            f"&page_name={PLUGIN_PAGE_DEMO_PAGE_NAME}"
        ),
        headers=authenticated_header,
    )
    assert response.status_code == 200
    data = await response.get_json()
    assert data["status"] == "ok"
    assert data["data"]["name"] == PLUGIN_PAGE_DEMO_PAGE_NAME
    assert data["data"]["title"] == PLUGIN_PAGE_DEMO_PAGE_NAME
    assert data["data"]["i18n_key"] == f"views.{PLUGIN_PAGE_DEMO_PAGE_NAME}"
    assert data["data"]["content_path"].startswith(
        f"/api/v1/plugins/{PLUGIN_PAGE_DEMO_NAME}/views/{PLUGIN_PAGE_DEMO_PAGE_NAME}/_t/"
    )
    assert "asset_token=" in data["data"]["content_path"]


@pytest.mark.asyncio
async def test_plugin_page_view_token_path_serves_raw_assets(
    app: FastAPIAppAdapter,
    authenticated_header: dict,
    registered_plugin_page: StarMetadata,
):
    """Path-token view URLs serve assets without content rewriting."""
    test_client = app.test_client()
    entry_response = await test_client.get(
        (
            f"/api/v1/plugins/view?plugin_id={PLUGIN_PAGE_DEMO_NAME}"
            f"&page_name={PLUGIN_PAGE_DEMO_PAGE_NAME}"
        ),
        headers=authenticated_header,
    )
    assert entry_response.status_code == 200
    content_path = (await entry_response.get_json())["data"]["content_path"]

    # The signed entry document is fetchable anonymously via its path token.
    anonymous_client = app.test_client()
    html_response = await anonymous_client.get(content_path)
    assert html_response.status_code == 200
    html_text = (await html_response.get_data()).decode("utf-8")
    assert "Single plugin Page with internal navigation" in html_text
    # Bridge SDK is still injected and carries the token for its own fetch.
    bridge_sdk_url = re.search(
        r'src="([^"]*bridge-sdk\.js[^"]*)"',
        html_text,
    )
    assert bridge_sdk_url is not None
    assert "asset_token=" in bridge_sdk_url.group(1)
    # Relative asset URLs are NOT rewritten on the path-token route.
    app_js_url = re.search(
        r'src="([^"]*app\.js[^"]*)"',
        html_text,
    )
    assert app_js_url is not None
    assert "/api/plugin/page/content/" not in app_js_url.group(1)

    # A relative asset resolves under the path-token prefix and is served raw.
    asset_response = await anonymous_client.get(urlsplit(content_path).path + "app.js")
    assert asset_response.status_code == 200

    # A token scoped to another plugin is rejected.
    other_path = urlsplit(content_path).path.replace(
        f"/plugins/{PLUGIN_PAGE_DEMO_NAME}/",
        "/plugins/another_plugin/",
    )
    other_response = await anonymous_client.get(other_path)
    assert other_response.status_code == 401

    # No token at all is rejected.
    no_token_response = await anonymous_client.get(
        f"/api/v1/plugins/{PLUGIN_PAGE_DEMO_NAME}/views/"
        f"{PLUGIN_PAGE_DEMO_PAGE_NAME}/_t//app.js"
    )
    assert no_token_response.status_code in (401, 404)


@pytest.mark.asyncio
async def test_plugin_page_legacy_content_route_is_removed(
    app: FastAPIAppAdapter,
    authenticated_header: dict,
    registered_plugin_page: StarMetadata,
):
    """The query-token content route was replaced by path-token view URLs."""
    test_client = app.test_client()
    response = await test_client.get(
        f"/api/plugin/page/content/{PLUGIN_PAGE_DEMO_NAME}/{PLUGIN_PAGE_DEMO_PAGE_NAME}/",
        headers=authenticated_header,
    )
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_plugin_page_view_supports_cookie_auth(
    app: FastAPIAppAdapter,
    core_lifecycle_td: BotCoreLifecycle,
    registered_plugin_page: StarMetadata,
):
    test_client = app.test_client()

    entry_response = await test_client.get(
        (
            f"/api/v1/plugins/view?plugin_id={PLUGIN_PAGE_DEMO_NAME}"
            f"&page_name={PLUGIN_PAGE_DEMO_PAGE_NAME}"
        ),
        headers=_dashboard_cookie_header(core_lifecycle_td),
    )
    assert entry_response.status_code == 200
    content_path = (await entry_response.get_json())["data"]["content_path"]

    response = await test_client.get(content_path)
    assert response.status_code == 200
    content = (await response.get_data()).decode("utf-8")
    assert "Single plugin Page with internal navigation" in content
    assert response.headers["X-Frame-Options"] == "SAMEORIGIN"
    assert response.headers["Cache-Control"] == "no-store"
    assert "frame-ancestors 'self'" in response.headers["Content-Security-Policy"]

    # Relative asset URLs stay untouched and resolve under the token path.
    asset_url_match = re.search(r'src="([^"]*app\.js[^"]*)"', content)
    assert asset_url_match is not None
    asset_response = await test_client.get(
        urlsplit(content_path).path + asset_url_match.group(1)
    )
    assert asset_response.status_code == 200
    asset_content = (await asset_response.get_data()).decode("utf-8")
    assert "renderTabs" in asset_content
    assert 'from "react"' in asset_content
    assert "shared/common.js" in asset_content
    assert "/api/plugin/page/content/" not in asset_content

    bridge_url_match = re.search(r'src="([^"]*bridge-sdk\.js[^"]*)"', content)
    assert bridge_url_match is not None
    assert "asset_token=" in bridge_url_match.group(1)
    bridge_response = await test_client.get(bridge_url_match.group(1))
    assert bridge_response.status_code == 200
    bridge_content = (await bridge_response.get_data()).decode("utf-8")
    assert "BotPluginPage" in bridge_content


@pytest.mark.asyncio
async def test_plugin_page_view_issues_scoped_asset_token(
    app: FastAPIAppAdapter,
    core_lifecycle_td: BotCoreLifecycle,
    authenticated_header: dict,
    registered_plugin_page: StarMetadata,
):
    test_client = app.test_client()
    entry_response = await test_client.get(
        (
            f"/api/v1/plugins/view?plugin_id={PLUGIN_PAGE_DEMO_NAME}"
            f"&page_name={PLUGIN_PAGE_DEMO_PAGE_NAME}"
        ),
        headers=authenticated_header,
    )
    assert entry_response.status_code == 200
    content_path = (await entry_response.get_json())["data"]["content_path"]
    asset_token = parse_qs(urlsplit(content_path).query).get("asset_token", [""])[0]
    assert asset_token
    payload = jwt.decode(
        asset_token,
        core_lifecycle_td.bot_config["dashboard"]["jwt_secret"],
        algorithms=["HS256"],
    )
    assert payload["exp"] - payload["iat"] == 8 * 60 * 60

    html_response = await test_client.get(content_path)
    assert html_response.status_code == 200
    html_text = (await html_response.get_data()).decode("utf-8")
    bridge_sdk_url = re.search(
        r'src="([^"]*bridge-sdk\.js[^"]*)"',
        html_text,
    )
    assert bridge_sdk_url is not None
    assert "asset_token=" in bridge_sdk_url.group(1)

    anonymous_client = app.test_client()
    bridge_response = await anonymous_client.get(bridge_sdk_url.group(1))
    assert bridge_response.status_code == 200
    bridge_js = (await bridge_response.get_data()).decode("utf-8")
    assert "window.BotPluginView?.__setInitialContext" in bridge_js
    assert "window.BotPluginPage = window.BotPluginView;" in bridge_js
    assert '"locale": "zh-CN"' in bridge_js
    assert '"displayName": "插件页面演示"' in bridge_js
    assert '"pageTitle": "Bridge 演示页"' in bridge_js

    # A stale dashboard cookie does not block a valid view token.
    stale_cookie_response = await anonymous_client.get(
        bridge_sdk_url.group(1),
        headers={"Cookie": f"{DASHBOARD_JWT_COOKIE_NAME}=stale.dashboard.token"},
    )
    assert stale_cookie_response.status_code == 200

    # Scoped view tokens are rejected outside plugin view paths.
    out_of_scope_response = await anonymous_client.get(
        f"/api/v1/plugins?asset_token={asset_token}"
    )
    assert out_of_scope_response.status_code == 401


@pytest.mark.asyncio
async def test_plugin_page_bridge_sdk_includes_is_dark_when_theme_param_provided(
    app: FastAPIAppAdapter,
    authenticated_header: dict,
    registered_plugin_page: StarMetadata,
):
    """Bridge SDK initial context should include isDark based on ?theme= query param."""
    authorized_client = app.test_client()
    entry_response = await authorized_client.get(
        (
            f"/api/v1/plugins/view?plugin_id={PLUGIN_PAGE_DEMO_NAME}"
            f"&page_name={PLUGIN_PAGE_DEMO_PAGE_NAME}"
        ),
        headers=authenticated_header,
    )
    assert entry_response.status_code == 200
    content_path = (await entry_response.get_json())["data"]["content_path"]
    response = await authorized_client.get(content_path)
    assert response.status_code == 200
    html_text = (await response.get_data()).decode("utf-8")
    bridge_sdk_url = re.search(
        r'src="([^"]*bridge-sdk\.js[^"]*)"',
        html_text,
    )
    assert bridge_sdk_url is not None

    anonymous_client = app.test_client()

    # theme=dark → isDark: true
    dark_response = await anonymous_client.get(bridge_sdk_url.group(1) + "&theme=dark")
    assert dark_response.status_code == 200
    dark_js = (await dark_response.get_data()).decode("utf-8")
    assert '"isDark": true' in dark_js

    # theme=light → isDark: false
    light_response = await anonymous_client.get(
        bridge_sdk_url.group(1) + "&theme=light"
    )
    assert light_response.status_code == 200
    light_js = (await light_response.get_data()).decode("utf-8")
    assert '"isDark": false' in light_js

    # no theme param → isDark: false (default)
    base_response = await anonymous_client.get(bridge_sdk_url.group(1))
    assert base_response.status_code == 200
    base_js = (await base_response.get_data()).decode("utf-8")
    assert '"isDark": false' in base_js

    # invalid theme value → should NOT be treated as dark
    invalid_response = await anonymous_client.get(
        bridge_sdk_url.group(1) + "&theme=invalid"
    )
    assert invalid_response.status_code == 200
    invalid_js = (await invalid_response.get_data()).decode("utf-8")
    assert '"isDark": false' in invalid_js


@pytest.mark.asyncio
async def test_plugin_page_view_propagates_theme(
    app: FastAPIAppAdapter,
    authenticated_header: dict,
    registered_plugin_page: StarMetadata,
):
    """The theme query param reaches the view HTML and the bridge SDK URL."""
    test_client = app.test_client()
    entry_response = await test_client.get(
        (
            f"/api/v1/plugins/view?plugin_id={PLUGIN_PAGE_DEMO_NAME}"
            f"&page_name={PLUGIN_PAGE_DEMO_PAGE_NAME}"
        ),
        headers=authenticated_header,
    )
    assert entry_response.status_code == 200
    content_path = (await entry_response.get_json())["data"]["content_path"]

    # theme=dark -> data-theme and color-scheme on <html>, theme on bridge URL
    dark_response = await test_client.get(content_path + "&theme=dark")
    assert dark_response.status_code == 200
    dark_html = (await dark_response.get_data()).decode("utf-8")
    assert 'data-theme="dark"' in dark_html
    assert '<meta name="color-scheme" content="dark">' in dark_html
    bridge_sdk_url = re.search(
        r'src="([^"]*bridge-sdk\.js[^"]*)"',
        dark_html,
    )
    assert bridge_sdk_url is not None
    assert parse_qs(urlsplit(bridge_sdk_url.group(1)).query).get("theme") == ["dark"]

    # theme=light -> data-theme="light" and matching color-scheme meta
    light_response = await test_client.get(content_path + "&theme=light")
    assert light_response.status_code == 200
    light_html = (await light_response.get_data()).decode("utf-8")
    assert 'data-theme="light"' in light_html
    assert '<meta name="color-scheme" content="light">' in light_html

    # no theme param -> no data-theme or color-scheme meta on <html>
    no_theme_response = await test_client.get(content_path)
    assert no_theme_response.status_code == 200
    no_theme_html = (await no_theme_response.get_data()).decode("utf-8")
    assert "data-theme=" not in no_theme_html
    assert "color-scheme" not in no_theme_html


@pytest.mark.asyncio
async def test_plugin_page_view_blocks_path_traversal(
    app: FastAPIAppAdapter,
    authenticated_header: dict,
    registered_plugin_page: StarMetadata,
):
    test_client = app.test_client()
    entry_response = await test_client.get(
        (
            f"/api/v1/plugins/view?plugin_id={PLUGIN_PAGE_DEMO_NAME}"
            f"&page_name={PLUGIN_PAGE_DEMO_PAGE_NAME}"
        ),
        headers=authenticated_header,
    )
    assert entry_response.status_code == 200
    content_path = urlsplit(
        (await entry_response.get_json())["data"]["content_path"]
    ).path

    response = await test_client.get(f"{content_path}..%2Fmain.py")
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_logout_clears_cookie_for_plugin_page(
    app: FastAPIAppAdapter,
    core_lifecycle_td: BotCoreLifecycle,
    registered_plugin_page: StarMetadata,
):
    test_client = app.test_client()

    entry_url = (
        f"/api/v1/plugins/view?plugin_id={PLUGIN_PAGE_DEMO_NAME}"
        f"&page_name={PLUGIN_PAGE_DEMO_PAGE_NAME}"
    )
    response = await test_client.get(
        entry_url, headers=_dashboard_cookie_header(core_lifecycle_td)
    )
    assert response.status_code == 200

    logout_response = await test_client.post("/api/v1/auth/logout")
    assert logout_response.status_code == 200
    clear_cookie_header = next(
        (
            value
            for value in logout_response.headers.getlist("Set-Cookie")
            if DASHBOARD_JWT_COOKIE_NAME in value
        ),
        "",
    )
    assert clear_cookie_header
    assert f"{DASHBOARD_JWT_COOKIE_NAME}=;" in clear_cookie_header
    assert "Max-Age=0" in clear_cookie_header
    _assert_cookie_samesite_strict(clear_cookie_header)

    response = await test_client.get(entry_url)
    assert response.status_code == 401
    bridge_response = await test_client.get("/api/v1/plugins/page-bridge-sdk.js")
    assert bridge_response.status_code == 401


@pytest.mark.asyncio
async def test_get_stat(app: FastAPIAppAdapter, authenticated_header: dict):
    test_client = app.test_client()
    response = await test_client.get("/api/v1/stats")
    assert response.status_code == 401
    response = await test_client.get("/api/v1/stats", headers=authenticated_header)
    assert response.status_code == 200
    data = await response.get_json()
    assert data["status"] == "ok" and "platform" in data["data"]


@pytest.mark.asyncio
async def test_dashboard_ssl_missing_cert_and_key_falls_back_to_http(
    core_lifecycle_td: BotCoreLifecycle,
    monkeypatch,
):
    shutdown_event = asyncio.Event()
    server = BotDashboard(core_lifecycle_td, core_lifecycle_td.db, shutdown_event)
    original_dashboard_config = copy.deepcopy(
        core_lifecycle_td.bot_config.get("dashboard", {}),
    )
    warning_messages = []
    info_messages = []

    async def fake_serve(app, config, shutdown_trigger):
        return config

    def capture(messages):
        def append(message, *args):
            messages.append(message % args if args else message)

        return append

    try:
        core_lifecycle_td.bot_config["dashboard"]["ssl"] = {
            "enable": True,
            "cert_file": "",
            "key_file": "",
        }
        monkeypatch.setattr(server, "check_port_in_use", lambda port: False)
        monkeypatch.setattr("bot.dashboard.server.serve", fake_serve)
        monkeypatch.setattr(
            "bot.dashboard.server.logger.warning",
            capture(warning_messages),
        )
        monkeypatch.setattr(
            "bot.dashboard.server.logger.info",
            capture(info_messages),
        )

        config = await server.run()

        assert getattr(config, "certfile", None) is None
        assert getattr(config, "keyfile", None) is None
        assert any(
            "cert_file or key_file is missing" in message
            for message in warning_messages
        )
        assert any("Starting WebUI at http://" in message for message in info_messages)
    finally:
        core_lifecycle_td.bot_config["dashboard"] = original_dashboard_config


@pytest.mark.asyncio
async def test_agent_config_accepts_default_persona(
    app: FastAPIAppAdapter,
    authenticated_header: dict,
):
    test_client = app.test_client()
    response = await test_client.post(
        "/api/v1/agent-configs",
        json={
            "name": "planner",
            "runtime": "bot",
            "config": {"persona": {"persona_id": "default"}},
        },
        headers=authenticated_header,
    )
    assert response.status_code == 200
    saved = (await response.get_json())["data"]
    try:
        response = await test_client.get(
            f"/api/v1/agent-configs/{saved['config_id']}",
            headers=authenticated_header,
        )
        assert response.status_code == 200
        assert (await response.get_json())["data"]["config"]["persona"][
            "persona_id"
        ] == "default"
    finally:
        await test_client.delete(
            f"/api/v1/agent-configs/{saved['config_id']}",
            headers=authenticated_header,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [[], "x"])
async def test_batch_delete_sessions_rejects_non_object_payload(
    app: FastAPIAppAdapter, authenticated_header: dict, payload
):
    test_client = app.test_client()
    response = await test_client.post(
        "/api/v1/chat/sessions/batch-delete",
        json=payload,
        headers=authenticated_header,
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_batch_delete_sessions_masks_internal_error(
    app: FastAPIAppAdapter, authenticated_header: dict, monkeypatch
):
    test_client = app.test_client()

    create_session_response = await test_client.get(
        "/api/v1/chat/sessions/new", headers=authenticated_header
    )
    assert create_session_response.status_code == 200
    create_session_data = await create_session_response.get_json()
    session_id = create_session_data["data"]["session_id"]

    async def _raise_error(*args, **kwargs):
        raise RuntimeError("secret-internal-error")

    monkeypatch.setattr(
        "bot.dashboard.services.chat_service.ChatService.delete_session_internal",
        _raise_error,
    )

    response = await test_client.post(
        "/api/v1/chat/sessions/batch-delete",
        json={"session_ids": [session_id]},
        headers=authenticated_header,
    )

    assert response.status_code == 200
    data = await response.get_json()
    assert data["status"] == "ok"
    assert data["data"]["deleted_count"] == 0
    assert data["data"]["failed_count"] == 1
    assert data["data"]["failed_items"][0]["session_id"] == session_id
    assert data["data"]["failed_items"][0]["reason"] == "internal_error"


@pytest.mark.asyncio
async def test_batch_delete_sessions_uses_batch_lookup(
    app: FastAPIAppAdapter,
    authenticated_header: dict,
    core_lifecycle_td: BotCoreLifecycle,
    monkeypatch,
):
    test_client = app.test_client()
    db = core_lifecycle_td.db

    create_session_response = await test_client.get(
        "/api/v1/chat/sessions/new", headers=authenticated_header
    )
    assert create_session_response.status_code == 200
    create_session_data = await create_session_response.get_json()
    session_id = create_session_data["data"]["session_id"]

    original_batch_lookup = db.get_platform_sessions_by_ids
    called = {"batch_lookup_count": 0}

    async def _wrapped_batch_lookup(session_ids: list[str]):
        called["batch_lookup_count"] += 1
        return await original_batch_lookup(session_ids)

    # 不应单个查询
    async def _should_not_call_single_lookup(session_id: str):
        raise AssertionError(
            f"single-session lookup should not be called: {session_id}"
        )

    monkeypatch.setattr(db, "get_platform_sessions_by_ids", _wrapped_batch_lookup)
    monkeypatch.setattr(
        db, "get_platform_session_by_id", _should_not_call_single_lookup
    )

    response = await test_client.post(
        "/api/v1/chat/sessions/batch-delete",
        json={"session_ids": [session_id]},
        headers=authenticated_header,
    )

    assert response.status_code == 200
    data = await response.get_json()
    assert data["status"] == "ok"
    assert data["data"]["deleted_count"] == 1
    assert data["data"]["failed_count"] == 0
    assert called["batch_lookup_count"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path_template",
    [
        "/api/v1/chat/sessions/{session_id}",
    ],
)
async def test_get_chat_session_rejects_session_owned_by_another_user(
    app: FastAPIAppAdapter,
    authenticated_header: dict,
    core_lifecycle_td: BotCoreLifecycle,
    path_template: str,
):
    test_client = app.test_client()
    session_id = f"foreign_get_session_{uuid.uuid4().hex[:8]}"
    await core_lifecycle_td.db.create_platform_session(
        creator="not_dashboard_user",
        platform_id="webchat",
        session_id=session_id,
        display_name="Foreign Session",
        is_group=0,
    )
    await core_lifecycle_td.platform_message_history_manager.insert(
        platform_id="webchat",
        user_id=session_id,
        content={
            "type": "user",
            "message": [{"type": "text", "text": "foreign session secret"}],
        },
        sender_id="not_dashboard_user",
        sender_name="not_dashboard_user",
    )

    response = await test_client.get(
        path_template.format(session_id=session_id),
        headers=authenticated_header,
    )

    assert response.status_code == 200
    data = await response.get_json()
    assert data["status"] == "error"
    assert data["message"] == "Permission denied"


@pytest.mark.asyncio
@pytest.mark.skip(reason="Upstream dashboard plugins listing not synced")
async def test_plugins(
    app: FastAPIAppAdapter,
    authenticated_header: dict,
    core_lifecycle_td: BotCoreLifecycle,
    monkeypatch,
):
    """Test plugin endpoints with mocked repository operations."""
    test_client = app.test_client()

    # 已经安装的插件
    response = await test_client.get("/api/v1/plugins", headers=authenticated_header)
    assert response.status_code == 200
    data = await response.get_json()
    assert data["status"] == "ok"
    for plugin in data["data"]:
        assert "installed_at" in plugin
        assert "components" not in plugin
        installed_at = plugin["installed_at"]
        if installed_at is None:
            continue
        assert isinstance(installed_at, str)
        datetime.fromisoformat(installed_at)

    # Keep marketplace requests independent of external services and local caches.
    market_plugins = {
        "test/market-plugin": {
            "name": "market-plugin",
            "repo": "https://github.com/test/market-plugin",
        }
    }
    get_online_plugins = AsyncMock(return_value=(market_plugins, None))
    monkeypatch.setattr(PluginService, "get_online_plugins", get_online_plugins)
    response = await test_client.get(
        "/api/plugin/market_list",
        headers=authenticated_header,
    )
    assert response.status_code == 200
    data = await response.get_json()
    assert data["status"] == "ok"
    assert data["data"] == {
        "test/market-plugin": {
            **market_plugins["test/market-plugin"],
            "astrbot_version_supported": True,
            "bot_support_message": None,
        }
    }
    get_online_plugins.assert_awaited_once_with(
        custom_registry=None, force_refresh=False
    )

    # 使用 MockPluginBuilder 创建测试插件
    plugin_store_path = core_lifecycle_td.plugin_manager.plugin_store_path
    monkeypatch.syspath_prepend(str(Path(plugin_store_path).parent.parent))
    builder = MockPluginBuilder(plugin_store_path)

    # 定义测试插件
    test_plugin_name = "test_mock_plugin"
    test_repo_url = f"https://github.com/test/{test_plugin_name}"

    # 创建 Mock 函数
    mock_install = create_mock_updater_install(
        builder,
        repo_to_plugin={test_repo_url: test_plugin_name},
    )
    # 设置 Mock
    monkeypatch.setattr(
        core_lifecycle_td.plugin_manager._updater, "install", mock_install
    )
    monkeypatch.setattr(
        core_lifecycle_td.plugin_manager,
        "inspect_plugin_repository",
        AsyncMock(return_value={}),
    )

    try:
        # 插件安装
        response = await test_client.post(
            "/api/v1/plugins/install/github",
            json={"url": test_repo_url},
            headers=authenticated_header,
        )
        assert response.status_code == 200
        data = await response.get_json()
        assert data["status"] == "ok", (
            f"安装失败: {data.get('message', 'unknown error')}"
        )

        response = await test_client.get(
            f"/api/v1/plugins?name={test_plugin_name}",
            headers=authenticated_header,
        )
        assert response.status_code == 200
        data = await response.get_json()
        assert data["status"] == "ok"
        assert len(data["data"]) >= 1
        target = next(
            (item for item in data["data"] if item["name"] == test_plugin_name),
            None,
        )
        assert target is not None
        assert "components" not in target
        installed_at = target["installed_at"]
        assert installed_at is not None
        datetime.fromisoformat(installed_at)
        assert target["install_source"]["install_method"] == "repository"
        assert target["install_source"]["repo"] == test_repo_url
        assert target["updates_enabled"] is True
        assert target["update_disabled_reason"] == ""

        response = await test_client.get(
            f"/api/v1/plugins/by-id?plugin_id={test_plugin_name}",
            headers=authenticated_header,
        )
        assert response.status_code == 200
        data = await response.get_json()
        assert data["status"] == "ok"
        assert data["data"]["name"] == test_plugin_name
        assert "components" in data["data"]
        assert isinstance(data["data"]["components"], list)

        # 验证插件已注册
        exists = any(md.name == test_plugin_name for md in star_registry)
        assert exists is True, f"插件 {test_plugin_name} 未成功载入"

        async def download_update(*args, **kwargs):
            staged = Path(await mock_install(*args, **kwargs))
            (staged / ".updated").write_text("ok", encoding="utf-8")
            return str(staged)

        monkeypatch.setattr(
            core_lifecycle_td.plugin_manager._updater, "install", download_update
        )
        # Git URL installs can be explicitly reinstalled from their repository.
        response = await test_client.post(
            "/api/v1/plugins/update",
            json={"plugin_id": test_plugin_name},
            headers=authenticated_header,
        )
        assert response.status_code == 200
        data = await response.get_json()
        assert data["status"] == "ok"

        plugin_dir = builder.get_plugin_path(test_plugin_name)
        assert (plugin_dir / ".updated").read_text(encoding="utf-8") == "ok"

        # 插件卸载
        response = await test_client.delete(
            f"/api/v1/plugins/by-id?plugin_id={test_plugin_name}",
            headers=authenticated_header,
        )
        assert response.status_code == 200
        data = await response.get_json()
        assert data["status"] == "ok"

        # 验证插件已卸载
        exists = any(md.name == test_plugin_name for md in star_registry)
        assert exists is False, f"插件 {test_plugin_name} 未成功卸载"
        exists = any(
            test_plugin_name in md.handler_module_path for md in star_handlers_registry
        )
        assert exists is False, f"插件 {test_plugin_name} handler 未成功清理"

    finally:
        # 清理测试插件
        builder.cleanup(test_plugin_name)


@pytest.mark.asyncio
async def test_plugins_when_installed_at_unresolved(
    app: FastAPIAppAdapter,
    authenticated_header: dict,
    monkeypatch,
):
    """Tests plugin payload when installed_at cannot be resolved."""
    test_client = app.test_client()

    monkeypatch.setattr(PluginService, "get_plugin_installed_at", lambda *_args: None)

    response = await test_client.get("/api/v1/plugins", headers=authenticated_header)
    assert response.status_code == 200
    data = await response.get_json()
    assert data["status"] == "ok"

    for plugin in data["data"]:
        assert "name" in plugin
        assert "installed_at" in plugin
        assert plugin["installed_at"] is None


@pytest.mark.asyncio
async def test_commands_api(app: FastAPIAppAdapter, authenticated_header: dict):
    """Tests the command management API endpoints."""
    test_client = app.test_client()

    # GET /api/v1/commands - list commands
    response = await test_client.get("/api/v1/commands", headers=authenticated_header)
    assert response.status_code == 200
    data = await response.get_json()
    assert data["status"] == "ok"
    assert "items" in data["data"]
    assert "summary" in data["data"]
    summary = data["data"]["summary"]
    assert "total" in summary
    assert "disabled" in summary
    assert "conflicts" in summary

    # GET /api/v1/commands/conflicts - list conflicts
    response = await test_client.get(
        "/api/v1/commands/conflicts", headers=authenticated_header
    )
    assert response.status_code == 200
    data = await response.get_json()
    assert data["status"] == "ok"
    # conflicts is a list
    assert isinstance(data["data"], list)


@pytest.mark.asyncio
async def test_check_update(
    app: FastAPIAppAdapter,
    authenticated_header: dict,
    core_lifecycle_td: BotCoreLifecycle,
    monkeypatch,
):
    """测试检查更新 API，使用 Mock 避免真实网络调用。"""
    test_client = app.test_client()

    # Mock 更新检查和网络请求
    async def mock_check_update(*args, **kwargs):
        """Mock 更新检查，返回无新版本。"""
        return None  # None 表示没有新版本

    async def mock_get_dashboard_version(*args, **kwargs):
        """Mock Dashboard 版本获取。"""
        from bot.core.config.default import VERSION

        return f"v{VERSION}"  # 返回当前版本

    monkeypatch.setattr(
        core_lifecycle_td.bot_updater,
        "check_update",
        mock_check_update,
    )
    monkeypatch.setattr(
        "bot.dashboard.services.update_service.get_dashboard_version",
        mock_get_dashboard_version,
    )

    response = await test_client.get(
        "/api/v1/updates/check", headers=authenticated_header
    )
    assert response.status_code == 200
    data = await response.get_json()
    assert data["status"] == "success"
    assert data["data"]["has_new_version"] is False


@pytest.mark.asyncio
async def test_get_releases_serializes_release_info_at_api_boundary(
    app: FastAPIAppAdapter,
    authenticated_header: dict,
    core_lifecycle_td: BotCoreLifecycle,
    monkeypatch,
):
    from bot.core.zip_updater import ReleaseInfo

    async def mock_get_releases():
        return [
            ReleaseInfo(
                version="v99.0.0",
                published_at="2026-08-01T00:00:00Z",
                body="release notes",
            )
        ]

    monkeypatch.setattr(
        core_lifecycle_td.bot_updater,
        "get_releases",
        mock_get_releases,
    )

    response = await app.test_client().get(
        "/api/v1/updates/releases",
        headers=authenticated_header,
    )

    assert response.status_code == 200
    data = await response.get_json()
    assert data["data"] == [
        {
            "tag_name": "v99.0.0",
            "published_at": "2026-08-01T00:00:00Z",
            "body": "release notes",
        }
    ]


@pytest.mark.asyncio
async def test_restart_core_rejects_desktop_managed_backend(
    app: FastAPIAppAdapter,
    authenticated_header: dict,
    core_lifecycle_td: BotCoreLifecycle,
    monkeypatch,
):
    test_client = app.test_client()
    restart_called = False

    async def mock_restart():
        nonlocal restart_called
        restart_called = True

    monkeypatch.setenv("BOT_DESKTOP_MANAGED", "1")
    monkeypatch.setattr(core_lifecycle_td, "restart", mock_restart)

    response = await test_client.post(
        "/api/v1/system/restart",
        headers=authenticated_header,
    )

    assert response.status_code == 400
    data = await response.get_json()
    assert data["status"] == "error"
    assert data["message"] == DESKTOP_MANAGED_RESTART_MESSAGE
    assert restart_called is False


@pytest.mark.asyncio
async def test_do_update(
    app: FastAPIAppAdapter,
    authenticated_header: dict,
    core_lifecycle_td: BotCoreLifecycle,
    monkeypatch,
):
    test_client = app.test_client()
    calls = []

    async def mock_update(*args, **kwargs):
        from bot.core.updater import UpdateProgress

        calls.append((args, kwargs))
        callback = kwargs.get("progress_callback")
        if callback:
            await callback(
                UpdateProgress(
                    stage="core",
                    status="done",
                    message="prepared",
                    overall_percent=92,
                    downloaded_bytes=10,
                    total_bytes=10,
                    speed_kib_per_second=1,
                )
            )

    async def mock_pip_install(*args, **kwargs):
        """Mocks pip install to prevent actual installation."""
        return

    monkeypatch.setattr(
        core_lifecycle_td.bot_updater,
        "update",
        mock_update,
    )
    monkeypatch.setattr(
        "bot.dashboard.services.update_service.pip_installer.install",
        mock_pip_install,
    )

    response = await test_client.post(
        "/api/v1/updates/core",
        headers=authenticated_header,
        json={"version": "v3.4.0", "reboot": False, "progress_id": "test-progress"},
    )
    assert response.status_code == 200
    data = await response.get_json()
    assert data["status"] == "ok"
    assert data["data"]["id"] == "test-progress"

    progress_data = await _wait_for_update_progress(
        test_client,
        authenticated_header,
        "test-progress",
    )
    assert len(calls) == 1
    assert calls[0][0] == ()
    assert calls[0][1]["version"] == "v3.4.0"
    assert callable(calls[0][1]["progress_callback"])

    assert progress_data["status"] == "ok"
    assert progress_data["data"]["status"] == "success"
    assert progress_data["data"]["overall_percent"] == 100


@pytest.mark.asyncio
async def test_do_update_reports_updater_failure(
    app: FastAPIAppAdapter,
    authenticated_header: dict,
    core_lifecycle_td: BotCoreLifecycle,
    monkeypatch,
):
    test_client = app.test_client()
    calls = []

    async def mock_update(*args, **kwargs):
        del args, kwargs
        calls.append("update")
        raise RuntimeError("update failed")

    monkeypatch.setattr(
        core_lifecycle_td.bot_updater,
        "update",
        mock_update,
    )

    response = await test_client.post(
        "/api/v1/updates/core",
        headers=authenticated_header,
        json={"version": "v3.4.0", "reboot": False, "progress_id": "atomic-fail"},
    )
    data = await response.get_json()

    assert response.status_code == 200
    assert data["status"] == "ok"
    progress_data = await _wait_for_update_progress(
        test_client,
        authenticated_header,
        "atomic-fail",
    )
    assert progress_data["data"]["status"] == "error"
    assert calls == ["update"]


@pytest.mark.asyncio
async def test_cli_update_guidance_in_polled_progress(
    app: FastAPIAppAdapter,
    authenticated_header: dict,
    core_lifecycle_td: BotCoreLifecycle,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ASTRBOT_CLI", "1")
    update = AsyncMock(side_effect=RuntimeError("unexpected download"))
    monkeypatch.setattr(core_lifecycle_td.bot_updater, "update", update)
    client = app.test_client()
    response = await client.post(
        "/api/v1/updates/core",
        headers=authenticated_header,
        json={"version": "v4.30.2", "progress_id": "cli-progress"},
    )
    started = await response.get_json()
    assert started["status"] == "ok"
    polled = await _wait_for_update_progress(
        client, authenticated_header, started["data"]["id"], use_v1=True
    )
    progress = polled["data"]
    assert progress["status"] == "error"
    assert progress.get("error_code") == "cli_update_required"
    assert "uv tool upgrade astrbot" in progress["message"]
    assert "python -m pip install --upgrade astrbot" in progress["message"]
    assert "original Python environment" in progress["message"]
    assert "https://docs.astrbot.app/en/deploy/update#package" in progress["message"]
    assert progress["overall_percent"] == 0
    update.assert_not_awaited()


@pytest.mark.asyncio
async def test_do_update_rejects_desktop_managed_backend(
    app: FastAPIAppAdapter,
    authenticated_header: dict,
    core_lifecycle_td: BotCoreLifecycle,
    monkeypatch,
):
    test_client = app.test_client()
    calls = []

    async def mock_update(*args, **kwargs):
        del args, kwargs
        calls.append("update")

    async def mock_restart():
        calls.append("restart")

    monkeypatch.setenv("BOT_DESKTOP_MANAGED", "1")
    monkeypatch.setattr(
        core_lifecycle_td.bot_updater,
        "update",
        mock_update,
    )
    monkeypatch.setattr(core_lifecycle_td, "restart", mock_restart)

    response = await test_client.post(
        "/api/v1/updates/core",
        headers=authenticated_header,
        json={"version": "v3.4.0", "progress_id": "desktop-progress"},
    )

    assert response.status_code == 200
    data = await response.get_json()
    assert data["status"] == "error"
    assert data["message"] == DESKTOP_MANAGED_RESTART_MESSAGE
    assert calls == []


@pytest.mark.asyncio
async def test_do_update_hides_internal_error_message_in_response_and_progress(
    app: FastAPIAppAdapter,
    authenticated_header: dict,
    core_lifecycle_td: BotCoreLifecycle,
    monkeypatch,
):
    test_client = app.test_client()

    async def mock_update(*args, **kwargs):
        del args, kwargs
        raise RuntimeError("secret stack trace")

    monkeypatch.setattr(
        core_lifecycle_td.bot_updater,
        "update",
        mock_update,
    )

    response = await test_client.post(
        "/api/v1/updates/core",
        headers=authenticated_header,
        json={"version": "v3.4.0", "reboot": False, "progress_id": "failed-progress"},
    )
    data = await response.get_json()

    assert response.status_code == 200
    assert data["status"] == "ok"
    assert "secret stack trace" not in str(data)

    progress_data = await _wait_for_update_progress(
        test_client,
        authenticated_header,
        "failed-progress",
    )

    assert progress_data["status"] == "ok"
    assert progress_data["data"]["status"] == "error"
    assert progress_data["data"]["message"] == "更新失败，请查看服务端日志。"
    assert "secret stack trace" not in str(progress_data)


@pytest.mark.asyncio
async def test_install_pip_package_returns_generic_error_message(
    app: FastAPIAppAdapter,
    authenticated_header: dict,
    monkeypatch,
):
    test_client = app.test_client()

    async def mock_pip_install(*args, **kwargs):
        del args, kwargs
        raise PipInstallError("install failed", code=2)

    monkeypatch.setattr(
        "bot.dashboard.services.update_service.pip_installer.install",
        mock_pip_install,
    )

    response = await test_client.post(
        "/api/v1/pip/install",
        headers=authenticated_header,
        json={"package": "demo-package"},
    )

    assert response.status_code == 200
    data = await response.get_json()
    assert data["status"] == "error"
    assert data["message"] == "An internal error has occurred."


class _FakeNeoSkills:
    async def list_candidates(self, **kwargs):
        _ = kwargs
        return [
            {
                "id": "cand-1",
                "skill_key": "neo.demo",
                "status": "evaluated_pass",
                "payload_ref": "pref-1",
            }
        ]

    async def list_releases(self, **kwargs):
        _ = kwargs
        return [
            {
                "id": "rel-1",
                "skill_key": "neo.demo",
                "candidate_id": "cand-1",
                "stage": "stable",
                "active": True,
            }
        ]

    async def get_payload(self, payload_ref: str):
        return {
            "payload_ref": payload_ref,
            "payload": {"skill_markdown": "# Demo"},
        }

    async def evaluate_candidate(self, candidate_id: str, **kwargs):
        return {"candidate_id": candidate_id, **kwargs}

    async def promote_candidate(self, candidate_id: str, stage: str = "canary"):
        return {
            "id": "rel-2",
            "skill_key": "neo.demo",
            "candidate_id": candidate_id,
            "stage": stage,
        }

    async def rollback_release(self, release_id: str):
        return {"id": "rb-1", "rolled_back_release_id": release_id}


class _FakeNeoBayClient:
    def __init__(self, endpoint_url: str, access_token: str):
        self.endpoint_url = endpoint_url
        self.access_token = access_token
        self.skills = _FakeNeoSkills()

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        _ = exc_type, exc, tb
        return False


@pytest.mark.asyncio
async def test_neo_skills_routes(
    app: FastAPIAppAdapter,
    authenticated_header: dict,
    core_lifecycle_td: BotCoreLifecycle,
    monkeypatch,
):
    provider_settings = core_lifecycle_td.bot_config.setdefault("provider_settings", {})
    sandbox = provider_settings.setdefault("sandbox", {})
    sandbox["shipyard_neo_endpoint"] = "http://neo.test"
    sandbox["shipyard_neo_access_token"] = "neo-token"

    fake_shipyard_neo_module = SimpleNamespace(BayClient=_FakeNeoBayClient)
    monkeypatch.setitem(sys.modules, "shipyard_neo", fake_shipyard_neo_module)

    async def _fake_sync_release(self, client, **kwargs):
        _ = self, client, kwargs
        return SimpleNamespace(
            skill_key="neo.demo",
            local_skill_name="neo_demo",
            release_id="rel-2",
            candidate_id="cand-1",
            payload_ref="pref-1",
            map_path="data/skills/neo_skill_map.json",
            synced_at="2026-01-01T00:00:00Z",
        )

    async def _fake_sync_skills_to_active_sandboxes():
        return

    monkeypatch.setattr(
        "bot.dashboard.services.skills_service.NeoSkillSyncManager.sync_release",
        _fake_sync_release,
    )
    monkeypatch.setattr(
        "bot.dashboard.services.skills_service.sync_skills_to_active_sandboxes",
        _fake_sync_skills_to_active_sandboxes,
    )

    test_client = app.test_client()

    response = await test_client.get(
        "/api/v1/skills/neo/candidates", headers=authenticated_header
    )
    assert response.status_code == 200
    data = await response.get_json()
    assert data["status"] == "ok"
    assert isinstance(data["data"], list)
    assert data["data"][0]["id"] == "cand-1"

    response = await test_client.get(
        "/api/v1/skills/neo/releases", headers=authenticated_header
    )
    assert response.status_code == 200
    data = await response.get_json()
    assert data["status"] == "ok"
    assert isinstance(data["data"], list)
    assert data["data"][0]["id"] == "rel-1"

    response = await test_client.get(
        "/api/v1/skills/neo/payload?payload_ref=pref-1", headers=authenticated_header
    )
    assert response.status_code == 200
    data = await response.get_json()
    assert data["status"] == "ok"
    assert data["data"]["payload_ref"] == "pref-1"

    response = await test_client.post(
        "/api/v1/skills/neo/evaluate",
        json={"candidate_id": "cand-1", "passed": True, "score": 0.95},
        headers=authenticated_header,
    )
    assert response.status_code == 200
    data = await response.get_json()
    assert data["status"] == "ok"
    assert data["data"]["candidate_id"] == "cand-1"
    assert data["data"]["passed"] is True

    response = await test_client.post(
        "/api/v1/skills/neo/evaluate",
        json={"candidate_id": "cand-1", "passed": "false", "score": 0.0},
        headers=authenticated_header,
    )
    assert response.status_code == 200
    data = await response.get_json()
    assert data["status"] == "ok"
    assert data["data"]["passed"] is False

    response = await test_client.post(
        "/api/v1/skills/neo/promote",
        json={"candidate_id": "cand-1", "stage": "stable"},
        headers=authenticated_header,
    )
    assert response.status_code == 200
    data = await response.get_json()
    assert data["status"] == "ok"
    assert data["data"]["release"]["id"] == "rel-2"
    assert data["data"]["sync"]["local_skill_name"] == "neo_demo"

    response = await test_client.post(
        "/api/v1/skills/neo/rollback",
        json={"release_id": "rel-2"},
        headers=authenticated_header,
    )
    assert response.status_code == 200
    data = await response.get_json()
    assert data["status"] == "ok"
    assert data["data"]["rolled_back_release_id"] == "rel-2"

    response = await test_client.post(
        "/api/v1/skills/neo/sync",
        json={"release_id": "rel-2"},
        headers=authenticated_header,
    )
    assert response.status_code == 200
    data = await response.get_json()
    assert data["status"] == "ok"
    assert data["data"]["skill_key"] == "neo.demo"


@pytest.mark.asyncio
async def test_batch_upload_skills_returns_error_when_all_files_invalid(
    app: FastAPIAppAdapter,
    authenticated_header: dict,
):
    test_client = app.test_client()

    response = await test_client.post(
        "/api/v1/skills/batch",
        headers=authenticated_header,
        files={
            "files": FileStorage(
                stream=io.BytesIO(b"not-a-zip"),
                filename="invalid.txt",
                content_type="text/plain",
            ),
        },
    )

    assert response.status_code == 200
    data = await response.get_json()
    assert data["status"] == "error"
    assert data["message"] == "Upload failed for all 1 file(s)."


@pytest.mark.asyncio
async def test_batch_upload_skills_accepts_zip_files(
    app: FastAPIAppAdapter,
    authenticated_header: dict,
    monkeypatch,
):
    async def _fake_sync_skills_to_active_sandboxes():
        return

    def _fake_install_skill_from_zip(
        self,
        zip_path: str,
        *,
        overwrite: bool = True,
    ):
        _ = self, overwrite
        assert zip_path.endswith(".zip")
        return "demo_skill"

    monkeypatch.setattr(
        "bot.dashboard.services.skills_service.sync_skills_to_active_sandboxes",
        _fake_sync_skills_to_active_sandboxes,
    )
    monkeypatch.setattr(
        "bot.dashboard.services.skills_service.SkillManager.install_skill_from_zip",
        _fake_install_skill_from_zip,
    )

    test_client = app.test_client()

    response = await test_client.post(
        "/api/v1/skills/batch",
        headers=authenticated_header,
        files={
            "files": FileStorage(
                stream=io.BytesIO(b"fake-zip"),
                filename="demo_skill.zip",
                content_type="application/zip",
            ),
        },
    )

    assert response.status_code == 200
    data = await response.get_json()
    assert data["status"] == "ok"
    assert data["message"] == "All 1 skill(s) uploaded successfully."
    assert data["data"]["total"] == 1
    assert data["data"]["succeeded"] == [
        {"filename": "demo_skill.zip", "name": "demo_skill"}
    ]
    assert data["data"]["failed"] == []


@pytest.mark.asyncio
async def test_batch_upload_skills_accepts_valid_skill_archive(
    app: FastAPIAppAdapter,
    authenticated_header: dict,
    monkeypatch,
    tmp_path,
):
    data_dir = tmp_path / "data"
    skills_dir = tmp_path / "skills"
    temp_dir = tmp_path / "temp"
    data_dir.mkdir()
    skills_dir.mkdir()
    temp_dir.mkdir()

    async def _fake_sync_skills_to_active_sandboxes():
        return

    monkeypatch.setattr(
        "bot.dashboard.services.skills_service.sync_skills_to_active_sandboxes",
        _fake_sync_skills_to_active_sandboxes,
    )
    monkeypatch.setattr(
        "bot.core.skills.skill_manager.get_bot_data_path",
        lambda: str(data_dir),
    )
    monkeypatch.setattr(
        "bot.core.skills.skill_manager.get_bot_skills_path",
        lambda: str(skills_dir),
    )
    monkeypatch.setattr(
        "bot.core.skills.skill_manager.get_bot_temp_path",
        lambda: str(temp_dir),
    )
    monkeypatch.setattr(
        "bot.dashboard.services.skills_service.get_bot_temp_path",
        lambda: str(temp_dir),
    )

    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "demo_skill/SKILL.md",
            "---\nname: demo-skill\ndescription: Demo skill\n---\n",
        )
        zf.writestr("demo_skill/notes.txt", "hello")
        zf.writestr("__MACOSX/demo_skill/._SKILL.md", "")
        zf.writestr("__MACOSX/._demo_skill", "")
    archive.seek(0)

    test_client = app.test_client()

    response = await test_client.post(
        "/api/v1/skills/batch",
        headers=authenticated_header,
        files={
            "files": FileStorage(
                stream=archive,
                filename="demo_skill.zip",
                content_type="application/zip",
            ),
        },
    )

    assert response.status_code == 200
    data = await response.get_json()
    assert data["status"] == "ok"
    assert data["data"]["succeeded"] == [
        {"filename": "demo_skill.zip", "name": "demo_skill"}
    ]
    assert data["data"]["failed"] == []
    assert (skills_dir / "demo_skill" / "SKILL.md").exists()


@pytest.mark.asyncio
async def test_batch_upload_skills_partial_success(
    app: FastAPIAppAdapter,
    authenticated_header: dict,
    monkeypatch,
):
    async def _fake_sync_skills_to_active_sandboxes():
        return

    def _fake_install_skill_from_zip(
        self,
        zip_path: str,
        *,
        overwrite: bool = True,
    ):
        _ = self, overwrite
        if "ok_skill" in zip_path:
            return "ok_skill"
        raise RuntimeError("install failed")

    monkeypatch.setattr(
        "bot.dashboard.services.skills_service.sync_skills_to_active_sandboxes",
        _fake_sync_skills_to_active_sandboxes,
    )
    monkeypatch.setattr(
        "bot.dashboard.services.skills_service.SkillManager.install_skill_from_zip",
        _fake_install_skill_from_zip,
    )

    test_client = app.test_client()

    boundary = "----BotBatchBoundary"
    body = (
        (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="files"; filename="ok_skill.zip"\r\n'
            "Content-Type: application/zip\r\n\r\n"
        ).encode()
        + b"fake-zip-1\r\n"
        + (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="files"; filename="bad_skill.zip"\r\n'
            "Content-Type: application/zip\r\n\r\n"
        ).encode()
        + b"fake-zip-2\r\n"
        + f"--{boundary}--\r\n".encode()
    )
    headers = dict(authenticated_header)
    headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"

    response = await test_client.post(
        "/api/v1/skills/batch",
        headers=headers,
        data=body,
    )

    assert response.status_code == 200
    data = await response.get_json()
    assert data["status"] == "ok"
    assert data["message"] == "Partial success: 1/2 skill(s) uploaded."
    assert data["data"]["total"] == 2
    assert data["data"]["succeeded"] == [
        {"filename": "ok_skill.zip", "name": "ok_skill"}
    ]
    assert data["data"]["failed"] == [
        {"filename": "bad_skill.zip", "error": "install failed"}
    ]


@pytest.mark.asyncio
async def test_skill_file_browser_and_editor_security(
    app: FastAPIAppAdapter,
    authenticated_header: dict,
    monkeypatch,
    tmp_path,
    require_symlink,
):
    async def _fake_sync_skills_to_active_sandboxes():
        return

    skills_root = tmp_path / "skills"
    skill_dir = skills_root / "demo_skill"
    skill_dir.mkdir(parents=True)
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text(
        "---\ndescription: Demo skill\n---\n# Demo\n",
        encoding="utf-8",
    )
    (skill_dir / "notes.txt").write_text("notes", encoding="utf-8")
    (skill_dir / "large.md").write_text("x" * (512 * 1024 + 1), encoding="utf-8")
    (skill_dir / "binary.md").write_bytes(b"\xff\xfe\x00")
    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("outside", encoding="utf-8")
    if hasattr(os, "symlink"):
        os.symlink(outside_file, skill_dir / "outside-link.txt")

    monkeypatch.setattr(
        "bot.core.skills.skill_manager.get_bot_skills_path",
        lambda: str(skills_root),
    )
    monkeypatch.setattr(
        "bot.dashboard.services.skills_service.sync_skills_to_active_sandboxes",
        _fake_sync_skills_to_active_sandboxes,
    )

    test_client = app.test_client()

    list_response = await test_client.get(
        "/api/v1/skills/files?skill_name=demo_skill",
        headers=authenticated_header,
    )
    list_data = await list_response.get_json()
    assert list_data["status"] == "ok"
    listed_paths = {item["path"] for item in list_data["data"]["entries"]}
    assert "SKILL.md" in listed_paths
    assert "outside-link.txt" not in listed_paths

    read_response = await test_client.get(
        "/api/v1/skills/file?skill_name=demo_skill&path=SKILL.md",
        headers=authenticated_header,
    )
    read_data = await read_response.get_json()
    assert read_data["status"] == "ok"
    assert "# Demo" in read_data["data"]["content"]

    update_response = await test_client.put(
        "/api/v1/skills/file",
        json={
            "skill_name": "demo_skill",
            "path": "SKILL.md",
            "content": "# Updated\n",
        },
        headers=authenticated_header,
    )
    update_data = await update_response.get_json()
    assert update_data["status"] == "ok"
    assert skill_md.read_text(encoding="utf-8") == "# Updated\n"

    traversal_response = await test_client.get(
        "/api/v1/skills/file?skill_name=demo_skill&path=../outside.txt",
        headers=authenticated_header,
    )
    traversal_data = await traversal_response.get_json()
    assert traversal_data["status"] == "error"

    symlink_response = await test_client.get(
        "/api/v1/skills/file?skill_name=demo_skill&path=outside-link.txt",
        headers=authenticated_header,
    )
    symlink_data = await symlink_response.get_json()
    assert symlink_data["status"] == "error"

    large_response = await test_client.get(
        "/api/v1/skills/file?skill_name=demo_skill&path=large.md",
        headers=authenticated_header,
    )
    large_data = await large_response.get_json()
    assert large_data["status"] == "error"
    assert large_data["message"] == "File is too large"

    binary_response = await test_client.get(
        "/api/v1/skills/file?skill_name=demo_skill&path=binary.md",
        headers=authenticated_header,
    )
    binary_data = await binary_response.get_json()
    assert binary_data["status"] == "error"
    assert binary_data["message"] == "File is not valid UTF-8 text"


@pytest.mark.asyncio
async def test_skill_editor_resolves_same_named_skills_by_source(
    app, authenticated_header, monkeypatch, tmp_path
):
    skills_root = tmp_path / "skills"
    plugins_root = tmp_path / "plugins"
    local_ref = ResourceRef("skill", "local", None, "shared")
    directories = {local_ref: skills_root / "shared"}
    plugins = [
        StarMetadata(
            name="demo", author=author, root_dir_name=f"{author}_demo", activated=True
        )
        for author in ("alice", "bob")
    ]
    for plugin in plugins:
        directories[ResourceRef("skill", "plugin", plugin.plugin_id, "shared")] = (
            plugins_root / plugin.root_dir_name / "skills" / "shared"
        )
    for ref, directory in directories.items():
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text(ref.key, encoding="utf-8")
        (directory / f"{directory.parent.parent.name}.txt").touch()

    monkeypatch.setattr(
        "bot.core.skills.skill_manager.get_bot_skills_path", lambda: skills_root
    )
    monkeypatch.setattr(
        "bot.core.skills.skill_manager.get_bot_plugin_path",
        lambda: plugins_root,
    )
    monkeypatch.setattr("bot.core.star.star.star_registry", plugins)
    monkeypatch.setattr(
        "bot.dashboard.services.skills_service.sync_skills_to_active_sandboxes",
        AsyncMock(),
    )

    client = app.test_client()
    for ref, directory in directories.items():
        params = {"skill_name": ref.name, "resource_key": ref.key}
        response = await client.get(
            "/api/v1/skills/files", params=params, headers=authenticated_header
        )
        data = await response.get_json()
        assert data["status"] == "ok"
        paths = {item["path"] for item in data["data"]["entries"]}
        assert paths == {"SKILL.md", f"{directory.parent.parent.name}.txt"}

        params["path"] = "SKILL.md"
        response = await client.get(
            "/api/v1/skills/file", params=params, headers=authenticated_header
        )
        data = await response.get_json()
        assert data["status"] == "ok"
        assert data["data"]["content"] == ref.key
        assert data["data"]["editable"] is (ref == local_ref)

        response = await client.put(
            "/api/v1/skills/file",
            json={**params, "content": "Updated"},
            headers=authenticated_header,
        )
        data = await response.get_json()
        editable = ref == local_ref
        assert data["status"] == ("ok" if editable else "error")
        if not editable:
            assert data["message"] == "Plugin-provided skill is read-only."
        assert (directory / "SKILL.md").read_text(encoding="utf-8") == (
            "Updated" if editable else ref.key
        )
