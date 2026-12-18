"""WhatsApp Cloud API 出站消息组装与事件发送。"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Any

from bot.api import logger
from bot.api.event import BotMessageEvent, MessageChain
from bot.api.message_components import (
    ActionRow,
    At,
    BaseMessageComponent,
    Button,
    File,
    Image,
    Plain,
    Record,
    Video,
)
from bot.core.platform import Group
from bot.core.platform.button_interaction import encode_button_callback_async

from .whatsapp_api import WhatsAppAPIClient

TEXT_MAX_CHARS = 4096
BUTTON_LABEL_MAX_CHARS = 20
BUTTONS_PER_ROW = 3
INTERACTIVE_BODY_MAX_CHARS = 1024
FALLBACK_BODY = "Choose an option"


def _split_text(text: str, limit: int = TEXT_MAX_CHARS) -> list[str]:
    """按 WhatsApp 文本上限切块（尽量在句读处断开）。"""
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    remaining = text
    while len(remaining) > limit:
        window = remaining[:limit]
        cut = max(
            window.rfind("\n"),
            window.rfind("。"),
            window.rfind(". "),
            window.rfind("！"),
            window.rfind("？"),
        )
        if cut < limit // 2:
            cut = limit - 1
        chunks.append(remaining[: cut + 1].strip())
        remaining = remaining[cut + 1 :]
    if remaining.strip():
        chunks.append(remaining.strip())
    return [c for c in chunks if c]


class WhatsAppMessageEvent(BotMessageEvent):
    def __init__(
        self,
        message_str,
        message_obj,
        platform_meta,
        session_id,
        whatsapp_api: WhatsAppAPIClient,
    ) -> None:
        super().__init__(message_str, message_obj, platform_meta, session_id)
        self.whatsapp_api = whatsapp_api

    @staticmethod
    async def _component_to_message_object(
        segment: BaseMessageComponent,
    ) -> dict[str, Any] | None:
        if isinstance(segment, Plain):
            text = segment.text.strip()
            if not text:
                return None
            return {"type": "text", "text": {"body": text[:TEXT_MAX_CHARS]}}

        if isinstance(segment, At):
            name = str(segment.name or segment.qq or "").strip()
            if not name:
                return None
            return {
                "type": "text",
                "text": {"body": f"@{name}"[:TEXT_MAX_CHARS]},
            }

        if isinstance(segment, Image):
            link = await WhatsAppMessageEvent._resolve_media_link(segment)
            if not link:
                return None
            return {"type": "image", "image": {"link": link}}

        if isinstance(segment, Video):
            link = await WhatsAppMessageEvent._resolve_media_link(segment)
            if not link:
                return None
            return {"type": "video", "video": {"link": link}}

        if isinstance(segment, Record):
            link = await WhatsAppMessageEvent._resolve_media_link(segment)
            if not link:
                return None
            return {"type": "audio", "audio": {"link": link}}

        if isinstance(segment, File):
            link = await WhatsAppMessageEvent._resolve_media_link(segment)
            if not link:
                return None
            filename = str(segment.name or "").strip() or "file.bin"
            return {
                "type": "document",
                "document": {"link": link, "filename": filename[:240]},
            }

        if isinstance(segment, ActionRow):
            return await WhatsAppMessageEvent._build_interactive(segment)

        return None

    @staticmethod
    def _resolve_segment_url(segment: Any) -> str:
        for attr in ("url", "file"):
            candidate = str(getattr(segment, attr, "") or "").strip()
            if candidate.startswith("https://"):
                return candidate
        return ""

    @staticmethod
    async def _resolve_media_link(segment: Any) -> str:
        direct = WhatsAppMessageEvent._resolve_segment_url(segment)
        if direct:
            return direct
        try:
            return await segment.register_to_file_service()
        except Exception as e:
            logger.debug("[WhatsApp] resolve media link failed: %s", e)
            return ""

    @staticmethod
    async def _build_interactive(segment: ActionRow) -> dict[str, Any] | None:
        """把 ActionRow 转成 WhatsApp interactive 消息。

        - 回调按钮 → ``reply`` 按钮（最多 3 个，标题截断到 20 字）；
        - 链接按钮：单独一个时可发 ``cta_url``；与其他按钮混排时把链接附到正文
          （WhatsApp 按钮模板不支持混排 URL 按钮）。
        """
        callback_buttons: list[dict[str, Any]] = []
        url_notes: list[str] = []
        url_actions: list[tuple[str, str]] = []

        for button in segment.buttons:
            label = str(button.label or "").strip()[:BUTTON_LABEL_MAX_CHARS]
            if not label:
                continue
            if isinstance(button.action, Button.CallbackAction):
                callback_data = await encode_button_callback_async(
                    button.id,
                    button.action.data,
                    expires_at=segment.action_expires_at,
                )
                callback_buttons.append(
                    {
                        "type": "reply",
                        "reply": {"id": callback_data[:256], "title": label},
                    }
                )
            elif isinstance(button.action, Button.UrlAction):
                url_actions.append((label, str(button.action.url)))
                url_notes.append(f"{label}: {button.action.url}")

        fallback_text = str(segment.fallback_text or "").strip() or FALLBACK_BODY

        if not callback_buttons and len(url_actions) == 1:
            label, url = url_actions[0]
            return {
                "type": "interactive",
                "interactive": {
                    "type": "cta_url",
                    "body": {"text": fallback_text[:INTERACTIVE_BODY_MAX_CHARS]},
                    "action": {
                        "name": "cta_url",
                        "parameters": {"display_text": label, "url": url},
                    },
                },
            }

        if not callback_buttons:
            return None
        if len(callback_buttons) > BUTTONS_PER_ROW:
            raise ValueError("WhatsApp interactive messages support at most 3 buttons.")

        body_text = fallback_text
        if url_notes:
            body_text = body_text + "\n" + "\n".join(url_notes)
        return {
            "type": "interactive",
            "interactive": {
                "type": "button",
                "body": {"text": body_text[:INTERACTIVE_BODY_MAX_CHARS]},
                "action": {"buttons": callback_buttons},
            },
        }

    @classmethod
    async def build_whatsapp_messages(cls, message_chain: MessageChain) -> list[dict]:
        messages: list[dict] = []
        for segment in message_chain.chain:
            if isinstance(segment, Plain):
                text = segment.text.strip()
                if not text:
                    continue
                for chunk in _split_text(text):
                    messages.append(
                        {"type": "text", "text": {"body": chunk}}
                    )
                continue
            obj = await cls._component_to_message_object(segment)
            if obj:
                messages.append(obj)
        return messages

    async def send(self, message: MessageChain) -> None:
        messages = await self.build_whatsapp_messages(message)
        if not messages:
            return
        target_id = (self.get_sender_id() or self.get_group_id() or "").strip()
        if target_id:
            await self.whatsapp_api.send_messages(target_id, messages)
        await super().send(message)

    async def send_streaming(
        self,
        generator: AsyncGenerator,
        use_fallback: bool = False,
    ):
        """WhatsApp 无原生流式消息：按句读缓冲累积后整段发送。"""
        buffer = ""
        async for chain in generator:
            if isinstance(chain, MessageChain):
                for comp in chain.chain:
                    if isinstance(comp, Plain):
                        buffer += comp.text
                        if any(p in buffer for p in "。？！~…\n"):
                            text = buffer.strip()
                            buffer = ""
                            if text:
                                await self.send(MessageChain([Plain(text)]))
                    else:
                        if buffer.strip():
                            await self.send(MessageChain([Plain(buffer)]))
                            buffer = ""
                        await self.send(MessageChain([comp]))
        if buffer.strip():
            await self.send(MessageChain([Plain(buffer)]))
        return await super().send_streaming(generator, use_fallback)

    async def get_group(
        self,
        group_id: str | None = None,
        **kwargs,
    ) -> Group | None:
        """返回基础群信息（WhatsApp Cloud API 不暴露群元数据接口）。"""
        resolved_group_id = str(group_id or self.get_group_id()).strip()
        if not resolved_group_id:
            return None
        current_group = self.message_obj.group
        if current_group and current_group.group_id == resolved_group_id:
            return Group(
                group_id=resolved_group_id,
                group_name=current_group.group_name,
                group_avatar=current_group.group_avatar,
                group_owner=current_group.group_owner,
                group_admins=current_group.group_admins,
                members=current_group.members,
                member_count=current_group.member_count,
            )
        return Group(group_id=resolved_group_id)
