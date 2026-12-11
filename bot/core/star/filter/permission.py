import enum

from bot.core.config import BotConfig
from bot.core.platform.bot_message_event import BotMessageEvent

from . import HandlerFilter


class PermissionType(enum.Flag):
    """Command permissions; MEMBER also allows administrators."""

    ADMIN = enum.auto()
    MEMBER = enum.auto()
    GROUP_ADMIN = enum.auto()
    SHARED_GROUP_ADMIN = enum.auto()


COMMAND_PERMISSION_TYPES = {
    "admin": PermissionType.ADMIN,
    "member": PermissionType.MEMBER,
    "group_admin": PermissionType.GROUP_ADMIN,
    "shared_group_admin": PermissionType.SHARED_GROUP_ADMIN,
}


class PermissionTypeFilter(HandlerFilter):
    def __init__(
        self, permission_type: PermissionType, raise_error: bool = True
    ) -> None:
        self.permission_type = permission_type
        self.raise_error = raise_error

    def filter(self, event: BotMessageEvent, cfg: BotConfig) -> bool:
        """Check the sender's permission in the current chat.

        Args:
            event: Incoming command event.
            cfg: Active LKMBot configuration.

        Returns:
            Whether the sender may run the command.
        """
        permissions = event.get_extra("_platform_permissions")
        has_points = isinstance(permissions, (list, tuple))
        if has_points:
            admin = "bot.command.admin" in permissions
            member = admin or "bot.command.member" in permissions
        else:
            # Synthetic events (cron/background) carry a resolved role but no points.
            admin = event.is_admin()
            member = True

        if self.permission_type == PermissionType.ADMIN:
            return admin
        if self.permission_type == PermissionType.GROUP_ADMIN:
            return admin if event.get_group_id() else True
        if self.permission_type == PermissionType.SHARED_GROUP_ADMIN:
            if not event.get_group_id():
                return True
            # The pipeline marks actual isolation, including platform support.
            return admin or bool(event.get_extra("_session_isolated", False))
        return member
