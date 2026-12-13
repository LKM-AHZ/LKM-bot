"""
LKMBot 测试配置

提供共享的 pytest fixtures 和测试工具。
"""

import asyncio
import copy
import json
import os
import sys
from asyncio import Queue
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio

# 使用 tests/fixtures/helpers.py 中的共享工具函数，避免重复定义

# 将项目根目录添加到 sys.path
PROJECT_ROOT = Path(__file__).parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# 设置测试环境变量
os.environ.setdefault("TESTING", "true")
os.environ.setdefault("BOT_TEST_MODE", "true")

# Nested conftests can import bot.core before pytest_configure runs.
# Its global config reads and may write cmd_config.json during import.
_test_root = TemporaryDirectory(prefix="bot-pytest-")
_test_env = pytest.MonkeyPatch()
_test_env.setenv("BOT_ROOT", _test_root.name)

# PostgreSQL is the only runtime backend. Resolve a test server (or a
# throwaway docker instance) and pin ``LKM_BOT_DATABASE_URL`` before any
# ``bot.*`` module import constructs its global ``db_helper``.
from tests import pg_support  # noqa: E402
from tests._pg_bootstrap import resolve_admin_url  # noqa: E402

_ADMIN_URL = resolve_admin_url()
if _ADMIN_URL:
    pg_support.configure(_ADMIN_URL)
    os.environ["LKM_BOT_DATABASE_URL"] = _ADMIN_URL
    pg_support.ensure_template()
    _global_db = pg_support.clone_database()
    os.environ["LKM_BOT_DATABASE_URL"] = pg_support.url_for(
        pg_support.database_name(_global_db)
    )
    import bot.core  # noqa: E402

    _previous_helper = bot.core.db_helper
    bot.core.db_helper = _global_db
    for _module in list(sys.modules.values()):
        if getattr(_module, "db_helper", None) is _previous_helper:
            _module.db_helper = _global_db
    _shared_preferences = getattr(bot.core, "sp", None)
    if _shared_preferences is not None:
        _shared_preferences.db_helper = _global_db
    del _previous_helper, _module, _shared_preferences
else:
    os.environ.setdefault(
        "LKM_BOT_DATABASE_URL",
        "postgresql+psycopg://unavailable:unavailable@127.0.0.1:1/lkm_bot_unavailable",
    )


# ============================================================
# 测试收集和排序
# ============================================================


def pytest_collection_modifyitems(session, config, items):  # noqa: ARG001
    """重新排序测试：单元测试优先，集成测试在后。"""
    unit_tests = []
    integration_tests = []
    deselected = []
    profile = config.getoption("--test-profile") or os.environ.get(
        "BOT_TEST_PROFILE", "all"
    )

    for item in items:
        item_path = Path(str(item.path))
        is_integration = "integration" in item_path.parts

        if is_integration:
            if item.get_closest_marker("integration") is None:
                item.add_marker(pytest.mark.integration)
            item.add_marker(pytest.mark.tier_d)
            integration_tests.append(item)
        else:
            if item.get_closest_marker("unit") is None:
                item.add_marker(pytest.mark.unit)
            if any(
                item.get_closest_marker(marker) is not None
                for marker in ("platform", "provider", "slow")
            ):
                item.add_marker(pytest.mark.tier_c)
            unit_tests.append(item)

    # 单元测试 -> 集成测试
    ordered_items = unit_tests + integration_tests
    if profile == "blocking":
        selected_items = []
        for item in ordered_items:
            if item.get_closest_marker("tier_c") or item.get_closest_marker("tier_d"):
                deselected.append(item)
            else:
                selected_items.append(item)
        if deselected:
            config.hook.pytest_deselected(items=deselected)
        items[:] = selected_items
        return

    items[:] = ordered_items


def pytest_addoption(parser):
    """增加测试执行档位选择。"""
    parser.addoption(
        "--test-profile",
        action="store",
        default=None,
        choices=["all", "blocking"],
        help="Select test profile. 'blocking' excludes auto-classified tier_c/tier_d tests.",
    )


def pytest_configure(config):
    """Register cleanup hooks for the isolated test data root."""
    config.add_cleanup(_test_root.cleanup)
    config.add_cleanup(_test_env.undo)


def pytest_sessionfinish():
    """Release pooled connections before Windows removes the isolated data root."""
    if core := sys.modules.get("bot.core"):
        asyncio.run(core.db_helper.engine.dispose())
    if pg_support.available():
        pg_support.shutdown()


# ============================================================
# 全局可变状态的测试间隔离
# ============================================================


@pytest.fixture(autouse=True)
def _isolate_star_registry():
    """每测后把 star_registry / star_map 复原到本测开始前的样子。

    两者是 ``bot.core.star.star`` 的模块级可变全局（``star_manager`` 经
    ``from .star import star_registry`` 共享同一对象），而不少测试会 append/clear 它们。
    串行时测试顺序固定、尚能自洽；xdist 并行下分发顺序变化，残留会漂到别的用例上——
    典型症状是 ``test_skill_metadata_enrichment`` 里 ``len(skills) == 1`` 偶发多出内置
    star 的技能（SkillManager 会按 star_registry 里 reserved 的插件去扫
    ``bot/builtin_stars/*/skills``）。进程启动时该注册表为空，故复原即隔离。
    """
    from bot.core.star.star import star_map, star_registry

    registry_snapshot = list(star_registry)
    map_snapshot = dict(star_map)
    # 测试前也清空：内置 star 的注册来自 import/加载副作用，一旦发生过就永久留在模块级
    # 全局里。串行时靠 test_plugin_manager 的 clear() 顺带擦干净、恰好赶在 skill 用例之前，
    # 并行下分发顺序一变就漏出来（SkillManager 会按 reserved 插件去扫
    # bot/builtin_stars/*/skills，令 ``len(skills) == 1`` 断言多出内置技能）。
    # 清空使每个用例都从与进程启动一致的干净态开始；测后再还原现场。
    star_registry.clear()
    star_map.clear()
    yield
    star_registry[:] = registry_snapshot
    star_map.clear()
    star_map.update(map_snapshot)


# ============================================================
# 临时目录和文件 Fixtures
# ============================================================


@pytest.fixture
def temp_dir(tmp_path: Path) -> Path:
    """创建临时目录用于测试。"""
    return tmp_path


@pytest.fixture
def require_symlink(tmp_path: Path) -> Path:
    """Skip the test when symlink creation is denied by the OS.

    Windows only allows symbolic links with admin or developer-mode
    privileges, so tests that build symlink fixtures cannot run there.
    """
    probe = tmp_path / ".symlink_probe"
    try:
        probe.symlink_to(tmp_path)
    except OSError as exc:
        # 1314 (ERROR_PRIVILEGE_NOT_HELD): Windows requires admin or
        # developer mode. Anything else is a real error and must fail.
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("symlink creation is not permitted on this platform")
        raise
    probe.unlink()
    return tmp_path


@pytest.fixture
def event_queue() -> Queue:
    """Create a shared asyncio queue fixture for tests."""
    return Queue()


@pytest.fixture
def platform_settings() -> dict:
    """Create a shared empty platform settings fixture for adapter tests."""
    return {}


@pytest.fixture
def temp_data_dir(temp_dir: Path) -> Path:
    """创建模拟的 data 目录结构。"""
    data_dir = temp_dir / "data"
    data_dir.mkdir()

    # 创建必要的子目录
    (data_dir / "config").mkdir()
    (data_dir / "plugins").mkdir()
    (data_dir / "temp").mkdir()
    (data_dir / "attachments").mkdir()

    return data_dir


@pytest.fixture
def temp_config_file(temp_data_dir: Path) -> Path:
    """创建临时配置文件。"""
    config_path = temp_data_dir / "config" / "cmd_config.json"
    default_config = {
        "provider": [],
        "platform": [],
        "provider_settings": {},
        "default_personality": None,
        "timezone": "Asia/Shanghai",
    }
    config_path.write_text(json.dumps(default_config, indent=2), encoding="utf-8")
    return config_path


# ============================================================
# Mock Fixtures
# ============================================================


@pytest.fixture
def mock_provider():
    """创建模拟的 Provider。"""
    provider = MagicMock()
    provider.provider_config = {
        "id": "test-provider",
        "type": "openai_chat_completion",
        "model": "gpt-4o-mini",
    }
    provider.get_model = MagicMock(return_value="gpt-4o-mini")
    provider.text_chat = AsyncMock()
    provider.text_chat_stream = AsyncMock()
    provider.terminate = AsyncMock()
    return provider


@pytest.fixture
def mock_platform():
    """创建模拟的 Platform。"""
    platform = MagicMock()
    platform.platform_name = "test_platform"
    platform.platform_meta = MagicMock()
    platform.platform_meta.support_proactive_message = False
    platform.send_message = AsyncMock()
    platform.terminate = AsyncMock()
    return platform


@pytest.fixture
def mock_conversation():
    """创建模拟的 Conversation。"""
    from bot.core.db.po import ConversationV2

    return ConversationV2(
        conversation_id="test-conv-id",
        platform_id="test_platform",
        user_id="test_user",
        content=[],
        persona_id=None,
    )


@pytest.fixture
def mock_event():
    """创建模拟的 BotMessageEvent。"""
    event = MagicMock()
    event.unified_msg_origin = "test_umo"
    event.session_id = "test_session"
    event.message_str = "Hello, world!"
    event.message_obj = MagicMock()
    event.message_obj.message = []
    event.message_obj.sender = MagicMock()
    event.message_obj.sender.user_id = "test_user"
    event.message_obj.sender.nickname = "Test User"
    event.message_obj.group = None
    event.get_platform_name = MagicMock(return_value="test_platform")
    event.get_platform_id = MagicMock(return_value="test_platform")
    event.get_group_id = MagicMock(return_value=None)
    event.get_extra = MagicMock(return_value=None)
    event.set_extra = MagicMock()
    event.trace = MagicMock()
    event.platform_meta = MagicMock()
    event.platform_meta.support_proactive_message = False
    return event


# ============================================================
# 配置 Fixtures
# ============================================================


@pytest.fixture
def bot_config(temp_config_file: Path):
    """创建 BotConfig 实例。"""
    from bot.core.config.bot_config import BotConfig

    return BotConfig(str(temp_config_file))


@pytest.fixture(scope="module")
def dashboard_test_config(tmp_path_factory):
    """Create a separate persisted configuration for each dashboard test module."""
    from bot.core.config.bot_config import BotConfig
    from bot.core.config.default import DEFAULT_CONFIG

    path = tmp_path_factory.mktemp("dashboard-config") / "cmd_config.json"
    return BotConfig(str(path), default_config=copy.deepcopy(DEFAULT_CONFIG))


@pytest.fixture
def main_agent_build_config():
    """创建 MainAgentBuildConfig 实例。"""
    from bot.core.bot_agent_runtime.main_agent import MainAgentBuildConfig

    return MainAgentBuildConfig(
        tool_call_timeout=60,
        tool_schema_mode="full",
        provider_wake_prefix="",
        streaming_response=True,
        sanitize_context_by_modalities=False,
        kb_agentic_mode=False,
        file_extract_enabled=False,
        context_limit_reached_strategy="truncate_by_turns",
        llm_safety_mode=True,
        computer_use_runtime="local",
        add_cron_tools=True,
    )


# ============================================================
# 数据库 Fixtures
# ============================================================


def _require_pg() -> None:
    if not pg_support.available():
        pytest.skip(
            "PostgreSQL test database unavailable; set LKM_BOT_TEST_DATABASE_URL "
            "or LKM_TEST_PG_AUTOSTART=1"
        )


@pytest.fixture(autouse=True)
def _reset_db_singletons():
    """Point process-wide DB singletons back at the shared test database."""
    core = sys.modules.get("bot.core")
    if core is not None and pg_support.available():
        url = core.db_helper.DATABASE_URL
        button_module = sys.modules.get("bot.core.platform.button_interaction")
        if button_module is not None:
            button_module._button_callback_registry.configure(url)
        view_module = sys.modules.get("bot.core.message.interactive_ui")
        if view_module is not None:
            view_module.view_store.database_url = url
    yield


@pytest.fixture(autouse=True)
def _drop_pg_clones():
    """Drop the cloned databases created by one test when it finishes."""
    before = pg_support.snapshot() if pg_support.available() else set()
    yield
    if pg_support.available():
        pg_support.drop_since(before)


@pytest_asyncio.fixture
async def temp_db():
    """创建一个独立克隆的 PostgreSQL 数据库实例。"""
    _require_pg()
    db = pg_support.clone_database()
    try:
        yield db
    finally:
        await db.engine.dispose()


@pytest_asyncio.fixture
async def pg_db(temp_db):
    """Alias of ``temp_db`` with the PostgreSQL-first name used by new tests."""
    return temp_db


# ============================================================
# Context Fixtures
# ============================================================


@pytest_asyncio.fixture
async def mock_context(
    bot_config,
    temp_db,
    mock_provider,
    mock_platform,
):
    """创建模拟的插件上下文。"""
    from asyncio import Queue

    from bot.core.star.context import Context

    event_queue = Queue()

    provider_manager = MagicMock()
    provider_manager.get_using_provider = MagicMock(return_value=mock_provider)
    provider_manager.get_using_provider_async = AsyncMock(
        side_effect=lambda *args, **kwargs: provider_manager.get_using_provider(
            *args,
            **kwargs,
        )
    )
    provider_manager.get_provider_by_id = MagicMock(return_value=mock_provider)

    platform_manager = MagicMock()
    conversation_manager = MagicMock()
    message_history_manager = MagicMock()
    persona_manager = MagicMock()
    persona_manager.personas_v3 = []
    bot_config_mgr = MagicMock()
    knowledge_base_manager = MagicMock()
    cron_manager = MagicMock()

    context = Context(
        event_queue,
        bot_config,
        temp_db,
        provider_manager,
        platform_manager,
        conversation_manager,
        message_history_manager,
        persona_manager,
        bot_config_mgr,
        knowledge_base_manager,
        cron_manager,
    )

    return context


# ============================================================
# Provider Request Fixtures
# ============================================================


@pytest.fixture
def provider_request():
    """创建 ProviderRequest 实例。"""
    from bot.core.provider.entities import ProviderRequest

    return ProviderRequest(
        prompt="Hello",
        session_id="test_session",
        image_urls=[],
        contexts=[],
        system_prompt="You are a helpful assistant.",
    )


@pytest_asyncio.fixture
async def database(temp_db):
    """Provide an initialized PostgreSQL database for event-storage tests."""
    await temp_db.initialize()
    return temp_db
