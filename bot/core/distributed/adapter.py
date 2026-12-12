"""Per-account adapter leadership and cross-replica proactive sends."""

import asyncio
import hashlib
import json
import time
import uuid

from bot.core.distributed.lease import Lease
from bot.core.distributed.runtime import consume_once, redis_client, state_key
from bot.core.distributed.messages import restore_components
from bot.core.message.message_event_result import MessageChain
from bot.core.platform.message_session import MessageSession


def account_key(config: dict) -> str:
    """Build a stable lease identity without exposing account credentials.

    Args:
        config: Adapter configuration shared by replicas.

    Returns:
        A platform and account-scoped lease name.
    """
    kind = config["type"]
    identity = config.get({"telegram": "telegram_token", "discord": "discord_token", "lark": "app_id"}.get(kind, "id"))
    if not identity:
        raise ValueError("An HA adapter requires an account identity")
    # Telegram bot IDs and Discord token account segments survive credential rotation.
    if kind == "telegram":
        identity = str(identity).split(":", 1)[0]
    elif kind == "discord":
        identity = str(identity).split(".", 1)[0]
    digest = hashlib.sha256(str(identity).encode()).hexdigest()
    return f"lkm:bot:adapter:{kind}:{digest}"


class AdapterLeadership:
    """Keep a single consumer active and route sends from follower processes."""

    def __init__(self, inst, settings, event_queue, engine, event_bus=None):
        self.inst = inst
        self.settings = settings
        self.event_queue = event_queue
        self.engine = engine
        self.event_bus = event_bus
        self.name = account_key(inst.config)
        self.lease = None
        self._sender = inst.send_by_session
        inst.send_by_session = self.send
        inst._ha_leadership = self

    async def send(self, session, message_chain):
        """Send locally as leader or ask the current account leader to send.

        Args:
            session: Serializable destination.
            message_chain: Message components with shared media paths or URLs.
        """
        if self.lease and self.lease.owned:
            return await self._sender(session, message_chain)
        request_id = uuid.uuid4().hex
        reply = state_key("adapter:reply", request_id)
        request = {"id": request_id, "session": str(session), "deadline": time.time()+30,
                   "chain": [part.model_dump(mode="json") for part in message_chain.chain],
                   "use_t2i_": message_chain.use_t2i_, "use_markdown_": message_chain.use_markdown_, "type": message_chain.type}
        queue = self.name + ":sends"
        redis = redis_client()
        await redis.rpush(queue, json.dumps(request))
        await redis.expire(queue, 120)
        try:
            result = None
            deadline = time.monotonic()+35
            while time.monotonic() < deadline and result is None:
                result = await redis.blpop(reply, timeout=1)
            if not result:
                raise TimeoutError("Adapter send outcome is unknown; do not retry automatically")
            receipt = json.loads(result[1])
            if not receipt.get("ok"):
                raise RuntimeError(receipt.get("error", "Adapter send failed"))
        finally:
            await redis.delete(reply)

    async def _serve_sends(self):
        redis = redis_client()
        while self.lease and self.lease.owned:
            item = await redis.blpop(self.name + ":sends", timeout=1)
            if not item:
                continue
            request = json.loads(item[1])
            if not self.lease.owned or request["deadline"] <= time.time():
                continue
            reply = state_key("adapter:reply", request["id"])
            try:
                if not await consume_once("adapter:send", request["id"], 86400):
                    continue
                parts = restore_components(request["chain"])
                chain = MessageChain(chain=parts, use_t2i_=request["use_t2i_"], use_markdown_=request["use_markdown_"], type=request["type"])
                await self._sender(MessageSession.from_str(request["session"]), chain)
                receipt = {"ok": True}
            except Exception:
                receipt = {"ok": False, "error": "Adapter send failed; outcome may be unknown"}
            await redis.rpush(reply, json.dumps(receipt))
            await redis.expire(reply, 60)

    async def run(self):
        """Campaign repeatedly, rebuilding terminated SDK clients before takeover."""
        from bot.core import logger
        from bot.core.platform.platform import PlatformStatus

        rebuild = False
        while True:
            lease = Lease(self.name, engine=self.engine)
            self.lease = lease
            try:
                if not await lease.acquire():
                    self.inst.status = PlatformStatus.PENDING
                    await asyncio.sleep(2)
                    continue
                if rebuild:
                    replacement = type(self.inst)(self.inst.config, self.settings, self.event_queue)
                    identity = self.inst.client_self_id
                    self.inst.__dict__.clear()
                    self.inst.__dict__.update(replacement.__dict__)
                    self.inst.client_self_id = identity
                    self._sender = type(self.inst).send_by_session.__get__(self.inst)
                    self.inst.send_by_session = self.send
                    self.inst._ha_leadership = self
                rebuild = True
                if self.event_bus is not None:
                    self.event_bus.stopped_platforms.discard(self.inst.meta().id)
                self.inst.status = PlatformStatus.RUNNING
                sends = asyncio.create_task(self._serve_sends())
                async def stop():
                    self.inst.status = PlatformStatus.PENDING
                    sends.cancel()
                    await asyncio.gather(sends, return_exceptions=True)
                    if self.event_bus is not None:
                        await self.event_bus.stop_platform(self.inst.meta().id)
                    # Lease handoff must never delete platform-wide slash commands.
                    if hasattr(self.inst, "enable_command_register"):
                        self.inst.enable_command_register = False
                    await self.inst.terminate()
                async def run():
                    consumer = asyncio.create_task(self.inst.run())
                    try:
                        done, _ = await asyncio.wait({consumer, sends}, return_when=asyncio.FIRST_COMPLETED)
                        if sends in done:
                            await sends
                            raise RuntimeError("Adapter send dispatcher exited")
                        await consumer
                        if self.inst.config["type"] != "lark":
                            raise RuntimeError("Adapter consumer exited")
                        # Lark opens background SDK tasks and returns from run().
                        await sends
                    finally:
                        consumer.cancel()
                        await asyncio.gather(consumer, return_exceptions=True)
                await lease.supervise(run, stop)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Adapter leader stopped; campaigning after cleanup")
                await asyncio.sleep(2)
            finally:
                self.lease = None
                await lease.release()
