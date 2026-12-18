"""WhatsApp Cloud API 平台适配器（Meta 官方接口，统一 Webhook 模式）。

- 入站：Meta POST 到统一 webhook 地址，HMAC-SHA256 校验 ``X-Hub-Signature-256``；
  GET 的 ``hub.mode=subscribe`` 握手里回显 ``hub.challenge``。
- 出站：Graph API ``/{phone_number_id}/messages``（文本/图片/视频/音频/文件/按钮）。
- 会话：Cloud API 面向 1:1 对话，会话 id 即用户 ``wa_id``。
"""

from __future__ import annotations

import asyncio
import mimetypes
import time
import uuid
from pathlib import Path
from typing import Any, cast

from bot.api import logger
from bot.api.event import MessageChain
from bot.api.message_components import (
    ButtonInteraction,
    File,
    Image,
    Plain,
    Record,
    Video,
)
from bot.core.platform import (
    BotMessage,
    MessageMember,
    MessageType,
    Platform,
    PlatformMetadata,
)
from bot.core.platform.bot_message_event import MessageSession
from bot.core.platform.button_interaction import decode_button_callback_async
from bot.core.utils.bot_path import get_bot_temp_path
from bot.core.utils.webhook_utils import log_webhook_info

from ...register import register_platform_adapter
from .whatsapp_api import WhatsAppAPIClient
from .whatsapp_event import WhatsAppMessageEvent

WHATSAPP_CONFIG_METADATA = {
    "whatsapp_access_token": {
        "description": "WhatsApp Cloud API 访问令牌",
        "type": "string",
        "hint": "Meta 应用生成的 System User 永久令牌（或临时访问令牌）。",
        "secret": True,
        "show_key": True,
    },
    "whatsapp_phone_number_id": {
        "description": "WhatsApp 手机号 ID",
        "type": "string",
        "hint": "Meta 开发者后台 WhatsApp 号码的 Phone number ID（不是手机号本身）。",
    },
    "whatsapp_verify_token": {
        "description": "Webhook 验证令牌",
        "type": "string",
        "hint": "在 Meta 后台配置 Webhook 时填写的 verify token，用于校验订阅握手。",
        "secret": True,
        "show_key": True,
    },
    "whatsapp_app_secret": {
        "description": "Meta 应用密钥",
        "type": "string",
        "hint": "Meta 应用的 App Secret，用于校验 X-Hub-Signature-256 签名。",
        "secret": True,
        "show_key": True,
    },
}

WHATSAPP_I18N_RESOURCES = {
    "zh-CN": {
        "whatsapp_access_token": {
            "description": "WhatsApp Cloud API 访问令牌",
            "hint": "Meta 应用生成的 System User 永久令牌（或临时访问令牌）。",
        },
        "whatsapp_phone_number_id": {
            "description": "WhatsApp 手机号 ID",
            "hint": "Meta 开发者后台 WhatsApp 号码的 Phone number ID（不是手机号本身）。",
        },
        "whatsapp_verify_token": {
            "description": "Webhook 验证令牌",
            "hint": "在 Meta 后台配置 Webhook 时填写的 verify token。",
        },
        "whatsapp_app_secret": {
            "description": "Meta 应用密钥",
            "hint": "Meta 应用的 App Secret，用于校验 X-Hub-Signature-256 签名。",
        },
    },
    "en-US": {
        "whatsapp_access_token": {
            "description": "WhatsApp Cloud API Access Token",
            "hint": "System User permanent token or temporary access token from Meta app.",
        },
        "whatsapp_phone_number_id": {
            "description": "WhatsApp Phone Number ID",
            "hint": "Phone number ID from Meta dashboard (not the phone number itself).",
        },
        "whatsapp_verify_token": {
            "description": "Webhook Verify Token",
            "hint": "Verify token configured in Meta webhook settings.",
        },
        "whatsapp_app_secret": {
            "description": "Meta App Secret",
            "hint": "App secret used to verify X-Hub-Signature-256.",
        },
    },
}

_REQUIRED_CONFIG_KEYS = (
    "whatsapp_access_token",
    "whatsapp_phone_number_id",
    "whatsapp_verify_token",
    "whatsapp_app_secret",
)


@register_platform_adapter(
    "whatsapp",
    "WhatsApp Cloud API 适配器",
    support_streaming_message=False,
    config_metadata=WHATSAPP_CONFIG_METADATA,
    i18n_resources=WHATSAPP_I18N_RESOURCES,
)
class WhatsAppPlatformAdapter(Platform):
    def __init__(
        self,
        platform_config: dict,
        platform_settings: dict,
        event_queue: asyncio.Queue,
    ) -> None:
        super().__init__(platform_config, event_queue)
        self.config["unified_webhook_mode"] = True
        self.settings = platform_settings
        self._event_id_timestamps: dict[str, float] = {}
        self.shutdown_event = asyncio.Event()

        missing = [
            key
            for key in _REQUIRED_CONFIG_KEYS
            if not str(platform_config.get(key, "")).strip()
        ]
        if missing:
            raise ValueError(
                "WhatsApp 适配器缺少必填配置: " + ", ".join(missing),
            )

        self.phone_number_id = str(platform_config["whatsapp_phone_number_id"]).strip()
        self.whatsapp_api = WhatsAppAPIClient(
            access_token=str(platform_config["whatsapp_access_token"]),
            phone_number_id=self.phone_number_id,
            app_secret=str(platform_config["whatsapp_app_secret"]),
            verify_token=str(platform_config["whatsapp_verify_token"]),
            api_version=str(platform_config.get("whatsapp_api_version") or "v21.0"),
        )

    async def send_by_session(
        self,
        session: MessageSession,
        message_chain: MessageChain,
    ) -> None:
        messages = await WhatsAppMessageEvent.build_whatsapp_messages(message_chain)
        if messages:
            await self.whatsapp_api.send_messages(session.session_id, messages)
        await super().send_by_session(session, message_chain)

    def meta(self) -> PlatformMetadata:
        return PlatformMetadata(
            name="whatsapp",
            description="WhatsApp Cloud API 适配器",
            id=cast(str, self.config.get("id", "whatsapp")),
            support_streaming_message=False,
        )

    async def run(self) -> None:
        webhook_uuid = self.config.get("webhook_uuid")
        if webhook_uuid:
            log_webhook_info(f"{self.meta().id}(WhatsApp)", webhook_uuid)
        else:
            logger.warning(
                "[WhatsApp] webhook_uuid 为空，统一 Webhook 可能无法接收消息。"
            )
        await self.shutdown_event.wait()

    async def terminate(self) -> None:
        self.shutdown_event.set()
        await self.whatsapp_api.close()

    async def webhook_callback(self, request: Any) -> Any:
        # GET 订阅验证：hub.mode=subscribe 时回显 hub.challenge。
        args = getattr(request, "args", None)
        mode = args.get("hub.mode") if args is not None else None
        if mode is not None:
            token = args.get("hub.verify_token") if args is not None else None
            challenge = args.get("hub.challenge", "") if args is not None else ""
            if str(mode) == "subscribe" and self.whatsapp_api.verify_token_matches(
                token
            ):
                return str(challenge), 200
            logger.warning("[WhatsApp] webhook verification failed")
            return "verification failed", 403

        raw_body = await request.get_data()
        headers = getattr(request, "headers", None) or {}
        signature = headers.get("x-hub-signature-256") or headers.get(
            "X-Hub-Signature-256"
        )
        if not self.whatsapp_api.verify_signature(raw_body, signature):
            logger.warning("[WhatsApp] invalid webhook signature")
            return "invalid signature", 403

        try:
            payload = await request.get_json(silent=False)
        except Exception as e:
            logger.warning("[WhatsApp] invalid webhook body: %s", e)
            return "bad request", 400
        if not isinstance(payload, dict):
            return "bad request", 400

        await self.handle_webhook_event(payload)
        return "ok", 200

    async def handle_webhook_event(self, payload: dict[str, Any]) -> None:
        entries = payload.get("entry")
        if not isinstance(entries, list):
            return
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            changes = entry.get("changes")
            if not isinstance(changes, list):
                continue
            for change in changes:
                if not isinstance(change, dict):
                    continue
                value = change.get("value")
                if not isinstance(value, dict):
                    continue
                metadata = value.get("metadata")
                if isinstance(metadata, dict):
                    incoming_phone = str(metadata.get("phone_number_id", "")).strip()
                    if incoming_phone and incoming_phone != self.phone_number_id:
                        # 同一应用下多个号码共用一个 webhook 时只处理本实例号码
                        continue

                contact_names: dict[str, str] = {}
                for contact in value.get("contacts") or []:
                    if not isinstance(contact, dict):
                        continue
                    wa_id = str(contact.get("wa_id", "")).strip()
                    profile = contact.get("profile")
                    name = ""
                    if isinstance(profile, dict):
                        name = str(profile.get("name", "")).strip()
                    if wa_id:
                        contact_names[wa_id] = name

                messages = value.get("messages")
                if not isinstance(messages, list):
                    continue
                for message in messages:
                    if not isinstance(message, dict):
                        continue
                    message_id = str(message.get("id", "")).strip()
                    if message_id and self._is_duplicate_event(message_id):
                        logger.debug(
                            "[WhatsApp] duplicate message skipped: %s", message_id
                        )
                        continue
                    sender = str(message.get("from", "")).strip()
                    abm = await self.convert_message(
                        message, contact_name=contact_names.get(sender, "")
                    )
                    if abm is None:
                        continue
                    await self.handle_msg(abm)

    async def convert_message(
        self,
        message: dict[str, Any],
        *,
        contact_name: str = "",
    ) -> BotMessage | None:
        sender = str(message.get("from", "")).strip()
        if not sender:
            return None

        components = await self._parse_message_components(message)
        if not components:
            return None

        abm = BotMessage()
        abm.self_id = self.phone_number_id or self.meta().id
        abm.message = components
        abm.raw_message = message
        abm.message_id = str(message.get("id") or uuid.uuid4().hex)

        raw_ts = str(message.get("timestamp", "")).strip()
        abm.timestamp = int(raw_ts) if raw_ts.isdigit() else int(time.time())

        abm.type = MessageType.FRIEND_MESSAGE
        abm.session_id = sender
        abm.sender = MessageMember(
            user_id=sender,
            nickname=(contact_name or sender[:8] or "unknown"),
        )
        abm.message_str = self._build_message_str(components)
        return abm

    async def _parse_message_components(
        self, message: dict[str, Any]
    ) -> list[Any]:
        msg_type = str(message.get("type", "")).strip().lower()
        message_id = str(message.get("id", "")).strip()

        if msg_type == "text":
            body = str((message.get("text") or {}).get("body", ""))
            return [Plain(text=body)] if body else []

        if msg_type == "button":
            button = message.get("button")
            if not isinstance(button, dict):
                return []
            payload = str(button.get("payload", "")).strip()
            title = str(button.get("text", "")).strip()
            interaction = await self._decode_interaction(
                payload, message_id or str(message.get("id") or uuid.uuid4().hex)
            )
            if interaction is not None:
                return [interaction]
            return [Plain(text=title or "[button]")]

        if msg_type == "interactive":
            interactive = message.get("interactive")
            if not isinstance(interactive, dict):
                return []
            reply = interactive.get("button_reply") or interactive.get("list_reply")
            if isinstance(reply, dict):
                reply_id = str(reply.get("id", "")).strip()
                title = str(reply.get("title", "")).strip()
                interaction = await self._decode_interaction(
                    reply_id,
                    message_id or str(message.get("id") or uuid.uuid4().hex),
                )
                if interaction is not None:
                    return [interaction]
                return [Plain(text=title or "[interactive]")]
            return [Plain(text="[interactive]")]

        if msg_type in {"image", "sticker"}:
            media = message.get(msg_type)
            if not isinstance(media, dict):
                return []
            component = await self._build_media_component(
                "image", str(media.get("id", "")).strip(), message_id
            )
            if component is None:
                return [Plain(text=f"[{msg_type}]")]
            components: list[Any] = [component]
            caption = str(media.get("caption", "")).strip()
            if caption:
                components.append(Plain(text=caption))
            return components

        if msg_type in {"video", "audio", "document"}:
            media = message.get(msg_type)
            if not isinstance(media, dict):
                return []
            component = await self._build_media_component(
                msg_type,
                str(media.get("id", "")).strip(),
                message_id,
                original_name=str(media.get("filename", "") or ""),
            )
            if component is None:
                return [Plain(text=f"[{msg_type}]")]
            components = [component]
            caption = str(media.get("caption", "")).strip()
            if caption:
                components.append(Plain(text=caption))
            return components

        if msg_type == "location":
            location = message.get("location")
            if not isinstance(location, dict):
                return []
            lat = location.get("latitude")
            lng = location.get("longitude")
            return [Plain(text=f"[location] {lat}, {lng}")]

        if msg_type == "contacts":
            contacts = message.get("contacts")
            if not isinstance(contacts, list) or not contacts:
                return []
            first = contacts[0] if isinstance(contacts[0], dict) else {}
            name = str((first.get("name") or {}).get("formatted_name", "")).strip()
            phones = first.get("phones")
            phone = ""
            if isinstance(phones, list) and phones and isinstance(phones[0], dict):
                phone = str(phones[0].get("phone", "")).strip()
            return [Plain(text=f"[contact] {name} {phone}".strip())]

        if msg_type in {"reaction", "system", "request_welcome"}:
            return []

        return [Plain(text=f"[{msg_type}]")]

    async def _decode_interaction(
        self, payload: str, interaction_id: str
    ) -> ButtonInteraction | None:
        if not payload:
            return None
        try:
            action_id, data = await decode_button_callback_async(
                payload, allow_expired=True
            )
        except ValueError:
            logger.debug("[WhatsApp] ignored unrecognized button payload")
            return None
        return ButtonInteraction(
            action_id=action_id,
            data=data,
            interaction_id=interaction_id,
            source_message_id=None,
            callback_data=payload,
        )

    async def _build_media_component(
        self,
        kind: str,
        media_id: str,
        message_id: str,
        original_name: str = "",
    ) -> Any | None:
        if not media_id:
            return None
        downloaded = await self.whatsapp_api.download_media(media_id)
        if not downloaded:
            return None
        content_bytes, content_type = downloaded
        if kind in {"image", "sticker"}:
            return Image.fromBytes(content_bytes)
        suffix = self._guess_suffix(
            content_type,
            {
                "video": ".mp4",
                "audio": ".ogg",
                "document": ".bin",
            }.get(kind, ".bin"),
        )
        file_path = self._store_temp_content(
            kind,
            message_id or media_id,
            content_bytes,
            suffix,
            original_name=original_name,
        )
        if kind == "video":
            return Video(file=file_path, path=file_path)
        if kind == "audio":
            return Record(file=file_path, url=file_path)
        filename = original_name or f"{message_id or media_id}{suffix}"
        return File(name=filename, file=file_path, url=file_path)

    @staticmethod
    def _guess_suffix(content_type: str | None, fallback: str) -> str:
        if not content_type:
            return fallback
        base_type = content_type.split(";", 1)[0].strip().lower()
        guessed = mimetypes.guess_extension(base_type)
        return guessed or fallback

    @staticmethod
    def _store_temp_content(
        content_type: str,
        message_id: str,
        content: bytes,
        suffix: str,
        original_name: str = "",
    ) -> str:
        temp_dir = Path(get_bot_temp_path())
        temp_dir.mkdir(parents=True, exist_ok=True)
        name_prefix = f"whatsapp_{content_type}"
        if original_name:
            safe_stem = Path(original_name).stem.strip()
            safe_stem = "".join(
                ch if ch.isalnum() or ch in ("-", "_", ".") else "_" for ch in safe_stem
            ).strip("._")
            if safe_stem:
                name_prefix = safe_stem[:64]
        safe_msg_id = "".join(
            ch for ch in message_id if ch.isalnum() or ch in ("-", "_")
        )[:64]
        file_path = temp_dir / f"{name_prefix}_{safe_msg_id}_{uuid.uuid4().hex[:6]}"
        file_path = file_path.with_suffix(suffix)
        file_path.write_bytes(content)
        return str(file_path.resolve())

    @staticmethod
    def _build_message_str(components: list[Any]) -> str:
        parts: list[str] = []
        for comp in components:
            if isinstance(comp, Plain):
                parts.append(comp.text)
            elif isinstance(comp, Image):
                parts.append("[image]")
            elif isinstance(comp, Video):
                parts.append("[video]")
            elif isinstance(comp, Record):
                parts.append("[audio]")
            elif isinstance(comp, File):
                parts.append(str(comp.name or "[file]"))
            else:
                parts.append(f"[{getattr(comp, 'type', 'unknown')}]")
        return " ".join(i for i in parts if i).strip()

    def _clean_expired_events(self) -> None:
        current = time.time()
        expired = [
            event_id
            for event_id, ts in self._event_id_timestamps.items()
            if current - ts > 1800
        ]
        for event_id in expired:
            del self._event_id_timestamps[event_id]

    def _is_duplicate_event(self, event_id: str) -> bool:
        self._clean_expired_events()
        if event_id in self._event_id_timestamps:
            return True
        self._event_id_timestamps[event_id] = time.time()
        return False

    def create_event(self, message: BotMessage) -> WhatsAppMessageEvent:
        return WhatsAppMessageEvent(
            message_str=message.message_str,
            message_obj=message,
            platform_meta=self.meta(),
            session_id=message.session_id,
            whatsapp_api=self.whatsapp_api,
        )

    async def handle_msg(self, abm: BotMessage) -> None:
        self.commit_event(self.create_event(abm))
