"""WhatsApp Cloud API（Meta Graph API）客户端。

统一 Webhook 模式下：
- 入站：Meta 以 POST 推送 ``whatsapp_business_account`` 事件，``X-Hub-Signature-256``
  为 HMAC-SHA256(app_secret, raw_body) 的十六进制摘要（带 ``sha256=`` 前缀）；
- 订阅验证：GET 带 ``hub.mode=subscribe`` / ``hub.verify_token`` / ``hub.challenge``；
- 出站：``POST /{api_version}/{phone_number_id}/messages``，每次请求只能带一条消息。
- 入站媒体：先 ``GET /{media_id}`` 拿临时 URL，再带 Bearer 下载字节。
"""

from __future__ import annotations

import hashlib
import hmac
from typing import Any

import aiohttp

from bot.api import logger

GRAPH_API_BASE = "https://graph.facebook.com"


class WhatsAppAPIClient:
    def __init__(
        self,
        *,
        access_token: str,
        phone_number_id: str,
        app_secret: str,
        verify_token: str,
        api_version: str = "v21.0",
        timeout_seconds: int = 30,
    ) -> None:
        self.access_token = access_token.strip()
        self.phone_number_id = phone_number_id.strip()
        self.app_secret = app_secret.strip()
        self.verify_token = verify_token.strip()
        self.api_version = api_version.strip() or "v21.0"
        self.timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        self._session: aiohttp.ClientSession | None = None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=self.timeout)
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    @property
    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.access_token}"}

    @property
    def _messages_url(self) -> str:
        return (
            f"{GRAPH_API_BASE}/{self.api_version}/"
            f"{self.phone_number_id}/messages"
        )

    def verify_signature(self, raw_body: bytes, signature: str | None) -> bool:
        """校验 ``X-Hub-Signature-256``（``sha256=<hex>``）。"""
        if not signature or not self.app_secret:
            return False
        provided = signature.strip()
        if provided.lower().startswith("sha256="):
            provided = provided[7:]
        expected = hmac.new(
            self.app_secret.encode("utf-8"),
            raw_body,
            hashlib.sha256,
        ).hexdigest()
        return hmac.compare_digest(expected, provided.lower())

    def verify_token_matches(self, token: str | None) -> bool:
        """校验 GET 订阅握手里的 ``hub.verify_token``。"""
        if not token or not self.verify_token:
            return False
        return hmac.compare_digest(self.verify_token, str(token))

    async def send_messages(self, to: str, messages: list[dict[str, Any]]) -> bool:
        """按顺序发送消息；Cloud API 每条消息一个请求（``messages`` 数组上限 1）。"""
        ok = True
        for message in messages:
            payload = {
                "messaging_product": "whatsapp",
                "recipient_type": "individual",
                "to": to,
                **message,
            }
            if await self._post_message(payload) is None:
                ok = False
        return ok

    async def _post_message(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        return await self._request_json(
            "POST",
            self._messages_url,
            payload=payload,
            op_name="send message",
        )

    async def _request_json(
        self,
        method: str,
        url: str,
        *,
        payload: dict[str, Any] | None = None,
        params: dict[str, str] | None = None,
        op_name: str = "request",
    ) -> dict[str, Any] | None:
        session = await self._get_session()
        headers = dict(self._auth_headers)
        if payload is not None:
            headers["Content-Type"] = "application/json"
        try:
            async with session.request(
                method, url, json=payload, params=params, headers=headers
            ) as resp:
                if resp.status >= 400:
                    body = await resp.text()
                    logger.error(
                        "[WhatsApp] %s failed: status=%s body=%s",
                        op_name,
                        resp.status,
                        body,
                    )
                    return None
                try:
                    data = await resp.json(content_type=None)
                except Exception:
                    return {}
                return data if isinstance(data, dict) else {}
        except Exception as e:
            logger.error("[WhatsApp] %s request failed: %s", op_name, e)
            return None

    async def get_media_info(self, media_id: str) -> dict[str, Any] | None:
        return await self._request_json(
            "GET",
            f"{GRAPH_API_BASE}/{self.api_version}/{media_id}",
            op_name="get media info",
        )

    async def download_media(
        self,
        media_id: str,
    ) -> tuple[bytes, str | None] | None:
        """下载入站媒体，返回 ``(字节, mime_type)``；失败返回 ``None``。"""
        info = await self.get_media_info(media_id)
        if not info:
            return None
        url = str(info.get("url") or "").strip()
        if not url:
            return None
        mime_type = info.get("mime_type")
        session = await self._get_session()
        try:
            async with session.get(url, headers=self._auth_headers) as resp:
                if resp.status != 200:
                    body = await resp.text()
                    logger.warning(
                        "[WhatsApp] download media failed: media_id=%s status=%s body=%s",
                        media_id,
                        resp.status,
                        body,
                    )
                    return None
                return await resp.read(), str(mime_type) if mime_type else None
        except Exception as e:
            logger.warning("[WhatsApp] download media failed: %s", e)
            return None
