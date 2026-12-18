"""WhatsApp Cloud API 适配器测试：入站解析、统一 Webhook 校验与出站消息组装。"""

import asyncio
import hashlib
import hmac
import json
from typing import Any
from unittest.mock import AsyncMock

import pytest

from bot.api.event import MessageChain
from bot.api.message_components import (
    ActionRow,
    Button,
    ButtonInteraction,
    Image,
    Plain,
)
from bot.core.platform.button_interaction import (
    decode_button_callback,
    encode_button_callback,
)
from bot.core.platform.sources.whatsapp.whatsapp_adapter import (
    WhatsAppPlatformAdapter,
)
from bot.core.platform.sources.whatsapp.whatsapp_event import WhatsAppMessageEvent
from tests.fixtures.helpers import make_platform_config


def _build_adapter() -> WhatsAppPlatformAdapter:
    return WhatsAppPlatformAdapter(
        make_platform_config(
            "whatsapp",
            whatsapp_access_token="test-token",
            whatsapp_phone_number_id="123456789",
            whatsapp_verify_token="verify-me",
            whatsapp_app_secret="test-secret",
        ),
        {},
        asyncio.Queue(),
    )


class _FakeRequest:
    def __init__(
        self,
        *,
        args: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        body: bytes = b"",
        payload: Any = None,
        method: str = "POST",
    ) -> None:
        self.args = args or {}
        self.headers = headers or {}
        self._body = body
        self._payload = payload
        self.method = method

    async def get_data(self) -> bytes:
        return self._body

    async def get_json(self, silent: bool = False) -> Any:
        return self._payload


def _text_message(text: str = "hello", sender: str = "8613800000000") -> dict:
    return {
        "from": sender,
        "id": "wamid.msg-1",
        "timestamp": "1700000000",
        "type": "text",
        "text": {"body": text},
    }


def _signed_payload(payload: dict, secret: str = "test-secret") -> tuple[bytes, str]:
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return body, f"sha256={digest}"


@pytest.mark.asyncio
async def test_whatsapp_action_row_builds_reply_buttons():
    row = ActionRow(
        fallback_text="Choose an action",
        buttons=[
            Button(
                id="approve",
                label="Approve",
                action=Button.CallbackAction(data={"request_id": 42}),
            ),
            Button(
                id="reject",
                label="Reject",
                action=Button.CallbackAction(data={"request_id": 42}),
            ),
        ],
    )

    message = await WhatsAppMessageEvent._component_to_message_object(row)

    assert message is not None
    assert message["type"] == "interactive"
    assert message["interactive"]["type"] == "button"
    assert message["interactive"]["body"]["text"] == "Choose an action"
    buttons = message["interactive"]["action"]["buttons"]
    assert [b["reply"]["title"] for b in buttons] == ["Approve", "Reject"]
    action_id, data = decode_button_callback(buttons[0]["reply"]["id"])
    assert action_id == "approve"
    assert data == {"request_id": 42}


@pytest.mark.asyncio
async def test_whatsapp_url_action_row_uses_cta_url():
    row = ActionRow(
        fallback_text="Read docs",
        buttons=[
            Button(
                id="docs",
                label="Documentation",
                action=Button.UrlAction(url="https://example.com/docs"),
            )
        ],
    )

    message = await WhatsAppMessageEvent._component_to_message_object(row)

    assert message is not None
    assert message["interactive"]["type"] == "cta_url"
    params = message["interactive"]["action"]["parameters"]
    assert params["display_text"] == "Documentation"
    assert params["url"] == "https://example.com/docs"


@pytest.mark.asyncio
async def test_whatsapp_text_is_chunked_to_api_limit():
    chain = MessageChain([Plain("x" * 5000)])

    messages = await WhatsAppMessageEvent.build_whatsapp_messages(chain)

    assert len(messages) == 2
    assert all(m["type"] == "text" for m in messages)
    assert all(len(m["text"]["body"]) <= 4096 for m in messages)


@pytest.mark.asyncio
async def test_whatsapp_adapter_requires_config():
    with pytest.raises(ValueError, match="whatsapp_access_token"):
        WhatsAppPlatformAdapter(
            make_platform_config("whatsapp"), {}, asyncio.Queue()
        )


@pytest.mark.asyncio
async def test_whatsapp_webhook_verifies_token():
    adapter = _build_adapter()
    request = _FakeRequest(
        args={
            "hub.mode": "subscribe",
            "hub.verify_token": "verify-me",
            "hub.challenge": "challenge-123",
        },
        method="GET",
    )

    result = await adapter.webhook_callback(request)

    assert result == ("challenge-123", 200)


@pytest.mark.asyncio
async def test_whatsapp_webhook_rejects_wrong_verify_token():
    adapter = _build_adapter()
    request = _FakeRequest(
        args={
            "hub.mode": "subscribe",
            "hub.verify_token": "wrong",
            "hub.challenge": "challenge-123",
        },
        method="GET",
    )

    assert await adapter.webhook_callback(request) == ("verification failed", 403)


@pytest.mark.asyncio
async def test_whatsapp_webhook_rejects_invalid_signature():
    adapter = _build_adapter()
    body = json.dumps({"entry": []}).encode("utf-8")
    request = _FakeRequest(
        headers={"x-hub-signature-256": "sha256=deadbeef"},
        body=body,
        payload={"entry": []},
    )

    assert await adapter.webhook_callback(request) == ("invalid signature", 403)


@pytest.mark.asyncio
async def test_whatsapp_webhook_accepts_signed_message_and_enqueues_event():
    adapter = _build_adapter()
    payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "waba-1",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {
                                "display_phone_number": "15550000000",
                                "phone_number_id": "123456789",
                            },
                            "contacts": [
                                {
                                    "profile": {"name": "Alice"},
                                    "wa_id": "8613800000000",
                                }
                            ],
                            "messages": [_text_message("hello bot")],
                        },
                    }
                ],
            }
        ],
    }
    body, signature = _signed_payload(payload)
    request = _FakeRequest(
        headers={"x-hub-signature-256": signature},
        body=body,
        payload=payload,
    )

    assert await adapter.webhook_callback(request) == ("ok", 200)
    assert adapter._event_queue.qsize() == 1
    event = adapter._event_queue.get_nowait()
    assert event.message_str == "hello bot"
    assert event.session_id == "8613800000000"
    assert event.message_obj.sender.nickname == "Alice"
    assert event.message_obj.message_id == "wamid.msg-1"


@pytest.mark.asyncio
async def test_whatsapp_duplicate_message_id_is_skipped():
    adapter = _build_adapter()
    message = _text_message("dup")
    payload = {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "metadata": {"phone_number_id": "123456789"},
                            "messages": [message],
                        }
                    }
                ]
            }
        ]
    }

    await adapter.handle_webhook_event(payload)
    await adapter.handle_webhook_event(payload)

    assert adapter._event_queue.qsize() == 1


@pytest.mark.asyncio
async def test_whatsapp_interactive_button_reply_becomes_button_interaction():
    adapter = _build_adapter()
    callback_data = encode_button_callback("approve", {"request_id": 42})
    abm = await adapter.convert_message(
        {
            "from": "8613800000000",
            "id": "wamid.btn-1",
            "timestamp": "1700000000",
            "type": "interactive",
            "interactive": {
                "type": "button_reply",
                "button_reply": {"id": callback_data, "title": "Approve"},
            },
        }
    )

    assert abm is not None
    assert len(abm.message) == 1
    interaction = abm.message[0]
    assert isinstance(interaction, ButtonInteraction)
    assert interaction.action_id == "approve"
    assert interaction.data == {"request_id": 42}
    event = adapter.create_event(abm)
    assert event.is_button_interaction()


@pytest.mark.asyncio
async def test_whatsapp_media_message_downloads_and_builds_image():
    adapter = _build_adapter()
    adapter.whatsapp_api.download_media = AsyncMock(
        return_value=(b"\x89PNG\r\n", "image/png")
    )
    abm = await adapter.convert_message(
        {
            "from": "8613800000000",
            "id": "wamid.img-1",
            "timestamp": "1700000000",
            "type": "image",
            "image": {"id": "media-1", "caption": "look"},
        }
    )

    assert abm is not None
    assert isinstance(abm.message[0], Image)
    assert isinstance(abm.message[1], Plain)
    assert abm.message[1].text == "look"
    adapter.whatsapp_api.download_media.assert_awaited_once_with("media-1")


@pytest.mark.asyncio
async def test_whatsapp_event_sends_outbound_messages():
    adapter = _build_adapter()
    abm = await adapter.convert_message(_text_message("hi"))
    assert abm is not None
    event = adapter.create_event(abm)
    event.whatsapp_api.send_messages = AsyncMock(return_value=True)

    await event.send(MessageChain([Plain("reply text")]))

    event.whatsapp_api.send_messages.assert_awaited_once_with(
        "8613800000000",
        [{"type": "text", "text": {"body": "reply text"}}],
    )
