from bot.api.event import BotMessageEvent, MessageEventResult
from bot.core import star
from bot.core.config.default import VERSION
from bot.core.dashboard_assets import get_dashboard_version
from bot.core.star import command_management

from ..i18n import MESSAGES, translate


class HelpCommand:
    def __init__(self, context: star.Context) -> None:
        self.context = context

    async def _query_bot_notice(self):
        """Return the operator's notice text.

        This used to fetch an announcement feed from the upstream project's site on every /help.
        A self-hosted bot should not phone home for help text, so the notice is simply absent unless
        an operator wires one in.
        """
        return ""

    async def _build_reserved_command_lines(self, locale: str, umo: str) -> list[str]:
        """Build localized help from the active command configuration.

        Args:
            locale: System language for built-in command descriptions.
            umo: Session identifier used to hide runtime-gated commands.

        Returns:
            Help lines preserving command renames and enabled states.
        """
        commands = await command_management.list_commands()

        cfg = self.context.get_config(umo=umo)
        sandbox_enabled = (
            cfg.get("provider_settings", {}).get("computer_use_runtime", "none")
            == "sandbox"
        )

        lines: list[str] = []

        def walk(items: list[dict], indent: int = 0) -> None:
            for item in items:
                if not item.get("reserved") or not item.get("enabled"):
                    continue
                # 仅展示顶级指令或指令组
                if item.get("type") == "sub_command":
                    continue
                if item.get("parent_signature"):
                    continue

                effective = (
                    item.get("effective_command")
                    or item.get("original_command")
                    or item.get("handler_name")
                )
                if not effective or effective in [
                    "set",
                    "unset",
                    "help",
                    "dashboard_update",
                ]:
                    continue
                if (
                    item.get("handler_name") == "sandbox"
                    and item.get("module_path")
                    == "bot.builtin_stars.builtin_commands.main"
                    and not sandbox_enabled
                ):
                    continue

                description = item.get("description") or ""
                description_key = f"command.{item.get('handler_name')}"
                if (
                    item.get("module_path") == "bot.builtin_stars.builtin_commands.main"
                    and description_key in MESSAGES["zh-CN"]
                ):
                    description = translate(description_key, locale)
                desc_text = f" - {description}" if description else ""
                indent_prefix = "  " * indent
                lines.append(f"{indent_prefix}/{effective}{desc_text}")

        walk(commands)
        return lines

    async def help(self, event: BotMessageEvent) -> None:
        """查看帮助"""
        notice = ""
        try:
            notice = await self._query_bot_notice()
        except BaseException:
            pass

        dashboard_version = await get_dashboard_version()
        umo = event.unified_msg_origin
        locale = await self.context.get_locale(umo)
        command_lines = await self._build_reserved_command_lines(locale, umo)
        commands_section = (
            "\n".join(command_lines)
            if command_lines
            else translate("no_commands", locale)
        )

        header = f"LKMBot v{VERSION}"
        if dashboard_version:
            header += f"(WebUI: {dashboard_version})"
        msg_parts = [header, commands_section]
        if notice:
            msg_parts.append(notice)
        msg = "\n".join(msg_parts)

        event.set_result(MessageEventResult().message(msg).use_t2i(False))
