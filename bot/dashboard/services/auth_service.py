from __future__ import annotations

import datetime

import jwt

from bot.core.config.bot_config import BotConfig
from bot.core.db import BaseDatabase

CHAT_ADMIN_SCOPE = "chat:admin"

DEFAULT_OPEN_API_SCOPES = (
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
)

ALL_OPEN_API_SCOPES = (*DEFAULT_OPEN_API_SCOPES, CHAT_ADMIN_SCOPE)

OPEN_API_SCOPE_INCLUDES = {
    "config": ("bot", "provider"),
}

DASHBOARD_JWT_COOKIE_NAME = "bot_dashboard_jwt"
DASHBOARD_JWT_COOKIE_MAX_AGE = 7 * 24 * 60 * 60


class AuthService:
    """Mint dashboard session tokens exchanged from community SSO tickets."""

    def __init__(self, db: BaseDatabase, config: BotConfig) -> None:
        self.db = db
        self.config = config

    def generate_jwt(
        self,
        username: str,
        *,
        auth_source: str | None = None,
        user_id: str | None = None,
    ) -> str:
        """Sign a dashboard HS256 token for an already-authenticated identity.

        Args:
            username: Display name shown by the panel.
            auth_source: Optional provenance marker (``sso`` / ``session``).
            user_id: Community account id, used for authorization lookups.

        Returns:
            Encoded dashboard JWT.
        """
        payload: dict[str, object] = {
            "username": username,
            "exp": datetime.datetime.now(datetime.UTC) + datetime.timedelta(days=7),
        }
        if user_id:
            payload["uid"] = str(user_id)
        if auth_source:
            payload["auth_source"] = auth_source
        jwt_secret = self.config["dashboard"].get("jwt_secret", None)
        if not jwt_secret:
            raise ValueError("JWT secret is not set in the cmd_config.")
        return jwt.encode(payload, jwt_secret, algorithm="HS256")
