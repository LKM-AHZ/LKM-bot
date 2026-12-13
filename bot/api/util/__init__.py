from bot import __version__ as _BOT_VERSION
from bot.core.utils.bot_path import (
    get_bot_data_path,
    get_bot_plugin_data_path,
)
from bot.core.utils.session_waiter import (
    SessionController,
    SessionFilter,
    SessionWaiter,
    session_waiter,
)


def get_bot_version() -> str:
    """Return the running LKMBot core version for plugins.

    Returns:
        A PEP 440 version string such as ``4.30.4`` or ``4.30.0-beta.1``,
        without a leading ``v``.
    """
    return _BOT_VERSION


__all__ = [
    "SessionController",
    "SessionFilter",
    "SessionWaiter",
    "get_bot_data_path",
    "get_bot_plugin_data_path",
    "get_bot_version",
    "session_waiter",
]
