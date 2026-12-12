"""会话控制"""

import abc
import asyncio
import copy
import functools
import json
import sys
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import bot.core.message.components as Comp
from bot.core.distributed.lease import Lease
from bot.core.distributed.runtime import enabled, state_key, sync_redis_client
from bot.core.platform import BotMessageEvent

SHARED_HANDLERS = {}


def register_shared_session_handler(name, handler):
    """Register a recoverable callback while loading the same plugin on every pod.

    Args:
        name: Stable, versioned callback identity.
        handler: Callback accepting a controller and the next message event.
    """
    SHARED_HANDLERS[name] = handler


USER_SESSIONS: dict[str, "SessionWaiter"] = {}  # 存储 SessionWaiter 实例
FILTERS: list["SessionFilter"] = []  # 存储 SessionFilter 实例


class SessionController:
    """控制一个 Session 是否已经结束"""

    def __init__(self) -> None:
        self.future = asyncio.Future()
        self.state = {}
        self._on_change = None
        self.current_event: asyncio.Event | None = None
        """当前正在等待的所用的异步事件"""
        self.ts: float | None = None
        """上次保持(keep)开始时的时间"""
        self.timeout: float | int | None = None
        """上次保持(keep)开始时的超时时间"""

        self.history_chains: list[list[Comp.BaseMessageComponent]] = []

    def stop(self, error: Exception | None = None) -> None:
        """立即结束这个会话"""
        if self._on_change:
            self._on_change(True)
        if self.current_event and not self.current_event.is_set():
            self.current_event.set()
        if not self.future.done():
            if error:
                self.future.set_exception(error)
            else:
                self.future.set_result(None)

    def keep(self, timeout: float = 0, reset_timeout=False) -> None:
        """保持这个会话

        Args:
            timeout (float): 必填。会话超时时间。
            当 reset_timeout 设置为 True 时, 代表重置超时时间, timeout 必须 > 0, 如果 <= 0 则立即结束会话。
            当 reset_timeout 设置为 False 时, 代表继续维持原来的超时时间, 新 timeout = 原来剩余的timeout + timeout (可以 < 0)

        """
        if self.future.done():
            return

        new_ts = time.time()

        if reset_timeout:
            if timeout <= 0:
                self.stop()
                return
        else:
            assert self.timeout is not None
            assert self.ts is not None
            left_timeout = self.timeout - (new_ts - self.ts)
            timeout = left_timeout + timeout
            if timeout <= 0:
                self.stop()
                return

        if self.current_event and not self.current_event.is_set():
            self.current_event.set()  # 通知上一个 keep 结束

        new_event = asyncio.Event()
        self.ts = new_ts
        self.current_event = new_event
        self.timeout = timeout

        if self._on_change:
            self._on_change(False)
        asyncio.create_task(self._holding(new_event, timeout))  # 开始新的 keep

    async def _holding(self, event: asyncio.Event, timeout: float) -> None:
        """等待事件结束或超时"""
        try:
            await asyncio.wait_for(event.wait(), timeout)
        except TimeoutError:
            if not self.future.done():
                self.future.set_exception(TimeoutError("等待超时"))
        except asyncio.CancelledError:
            pass  # 避免报错
        # finally:

    def get_history_chains(self) -> list[list[Comp.BaseMessageComponent]]:
        """获取历史消息链"""
        return self.history_chains


class SessionFilter:
    """如何界定一个会话"""

    @abc.abstractmethod
    def filter(self, event: BotMessageEvent) -> str:
        """根据事件返回一个会话标识符"""


class DefaultSessionFilter(SessionFilter):
    def filter(self, event: BotMessageEvent) -> str:
        """默认实现，返回统一消息来源字符串作为会话标识符"""
        return event.unified_msg_origin


class SessionWaiter:
    def __init__(
        self,
        session_filter: SessionFilter,
        session_id: str,
        record_history_chains: bool,
        *,
        recovery_handler: str | None = None,
    ) -> None:
        self.session_id = session_id
        self.recovery_handler = recovery_handler
        self._shared_token = uuid.uuid4().hex
        self.session_filter = session_filter
        self.handler: (
            Callable[[SessionController, BotMessageEvent], Awaitable[Any]] | None
        ) = None  # 处理函数

        self.session_controller = SessionController()
        self.record_history_chains = record_history_chains
        self._registered = False
        """是否记录历史消息链"""

        self._lock = asyncio.Lock()
        """需要保证一个 session 同时只有一个 trigger"""

    def start_wait(
        self,
        handler: Callable[[SessionController, BotMessageEvent], Awaitable[Any]],
        timeout: int = 30,
    ) -> asyncio.Future[None]:
        """Register immediately; the caller must close the waiter on exit.

        Args:
            handler: Callback for an eligible message.
            timeout: Number of seconds to wait for a message.

        Returns:
            The completion future, which can be awaited after asynchronous setup.
        """
        if enabled():
            if (
                not self.recovery_handler
                or self.recovery_handler not in SHARED_HANDLERS
            ):
                raise ValueError(
                    "HA session waiters require a callback registered on every replica"
                )
            self.session_controller._on_change = self._save_shared
        self.handler = handler
        FILTERS.append(self.session_filter)
        self._registered = True
        USER_SESSIONS[self.session_id] = self

        self.session_controller.keep(timeout, reset_timeout=True)
        return self.session_controller.future

    def _save_shared(self, stopped=False):
        if not enabled():
            return
        redis = sync_redis_client()
        key = state_key("session", self.session_id)
        if stopped:
            redis.eval(
                "if redis.call('HGET',KEYS[1],'token') == ARGV[1] then return redis.call('DEL',KEYS[1]) end return 0",
                1,
                key,
                self._shared_token,
            )
            return
        controller = self.session_controller
        deadline = (controller.ts or time.time()) + (controller.timeout or 0)
        descriptor = json.dumps(
            {
                "handler": self.recovery_handler,
                "filter_module": type(self.session_filter).__module__,
                "filter_type": type(self.session_filter).__qualname__,
                "filter_state": self.session_filter.__dict__,
                "deadline": deadline,
                "state": controller.state,
                "history": [
                    [part.model_dump(mode="json") for part in chain]
                    for chain in controller.history_chains
                ],
                "record_history": self.record_history_chains,
            },
            allow_nan=False,
        )
        redis.eval(
            "local token=redis.call('HGET',KEYS[1],'token'); if token and token ~= ARGV[1] then return redis.error_reply('Session already owned') end redis.call('HSET',KEYS[1],'token',ARGV[1],'data',ARGV[2]); redis.call('EXPIRE',KEYS[1],ARGV[3]); return 1",
            1,
            key,
            self._shared_token,
            descriptor,
            max(1, int(deadline - time.time()) + 120),
        )
        redis.zadd("lkm:bot:session:index", {self.session_id: deadline})

    @classmethod
    async def matching(cls, event):
        """Find local or recoverable shared waiters after routing the message.

        Args:
            event: Message whose filter identities are evaluated.

        Returns:
            A session identifier, or None if no active registration matches.
        """
        for session_filter in tuple(FILTERS):
            session_id = session_filter.filter(event)
            session = USER_SESSIONS.get(session_id)
            if session and not session.session_controller.future.done():
                if (
                    enabled()
                    and sync_redis_client().hget(
                        state_key("session", session_id), "token"
                    )
                    != session._shared_token
                ):
                    session.close()
                    continue
                return session_id
        if not enabled():
            return None
        from bot.core.distributed.runtime import redis_client

        redis = redis_client()
        now = time.time()
        await redis.zremrangebyscore("lkm:bot:session:index", "-inf", now)
        for identity in await redis.zrangebyscore("lkm:bot:session:index", now, "+inf"):
            raw = await redis.hget(state_key("session", identity), "data")
            if not raw:
                continue
            descriptor = json.loads(raw)
            module = sys.modules.get(descriptor["filter_module"])
            cls_filter = module
            for name in descriptor["filter_type"].split("."):
                cls_filter = getattr(cls_filter, name, None)
            if not isinstance(cls_filter, type) or not issubclass(
                cls_filter, SessionFilter
            ):
                continue
            filter_inst = cls_filter.__new__(cls_filter)
            filter_inst.__dict__.update(descriptor["filter_state"])
            if filter_inst.filter(event) == identity:
                return identity
        return None

    async def register_wait(
        self,
        handler: Callable[[SessionController, BotMessageEvent], Awaitable[Any]],
        timeout: int = 30,
    ) -> Any:
        """等待外部输入并处理"""
        try:
            return await self.start_wait(handler, timeout)
        finally:
            self.close()

    def close(self) -> None:
        """Release this registration and finish its timeout task."""
        if not self._registered:
            return
        self._registered = False
        if enabled():
            self._save_shared(True)
        if USER_SESSIONS.get(self.session_id) is self:
            USER_SESSIONS.pop(self.session_id)
        try:
            FILTERS.remove(self.session_filter)
        except ValueError:
            pass
        self.session_controller.stop()
        # A timeout can fire before the caller reaches its await.
        future = self.session_controller.future
        if not future.cancelled():
            future.exception()

    @classmethod
    async def trigger(cls, session_id: str, event: BotMessageEvent) -> None:
        if not enabled():
            return await cls._trigger_local(session_id, event)
        from bot.core import db_helper
        from bot.core.distributed.runtime import redis_client

        lease = Lease(
            state_key("session:dispatch", session_id), ttl_s=15, engine=db_helper.engine
        )
        if not await lease.acquire():
            return

        async def invoke():
            redis = redis_client()
            key = state_key("session", session_id)
            stored = await redis.hgetall(key)
            if not stored:
                return
            descriptor = json.loads(stored["data"])
            remaining = descriptor["deadline"] - time.time()
            if remaining <= 0:
                return
            local = USER_SESSIONS.get(session_id)
            if local and local._shared_token == stored["token"]:
                await asyncio.wait_for(cls._trigger_local(session_id, event), remaining)
                if not local.session_controller.future.done():
                    local._save_shared()
                return
            handler = SHARED_HANDLERS.get(descriptor["handler"])
            if handler is None:
                raise RuntimeError(
                    "Shared session callback is unavailable on this replica"
                )
            successor = uuid.uuid4().hex
            transferred = await redis.eval(
                "if redis.call('HGET',KEYS[1],'token') == ARGV[1] then redis.call('HSET',KEYS[1],'token',ARGV[2]); return 1 end return 0",
                1,
                key,
                stored["token"],
                successor,
            )
            if not transferred:
                return
            stored["token"] = successor
            controller = SessionController()
            controller.state = descriptor["state"]
            from bot.core.distributed.messages import restore_components

            controller.history_chains = [
                restore_components(chain) for chain in descriptor.get("history", [])
            ]
            if descriptor.get("record_history"):
                controller.history_chains.append(
                    [copy.deepcopy(part) for part in event.get_messages()]
                )
            controller.keep(remaining, reset_timeout=True)

            # Persist explicit state; coroutine stacks and captured SDK objects are never serialized.
            def save(stopped=False):
                if stopped:
                    sync_redis_client().eval(
                        "if redis.call('HGET',KEYS[1],'token') == ARGV[1] then return redis.call('DEL',KEYS[1]) end return 0",
                        1,
                        key,
                        stored["token"],
                    )
                else:
                    descriptor["state"] = controller.state
                    descriptor["history"] = [
                        [part.model_dump(mode="json") for part in chain]
                        for chain in controller.history_chains
                    ]
                    descriptor["deadline"] = controller.ts + controller.timeout
                    sync_redis_client().zadd(
                        "lkm:bot:session:index", {session_id: descriptor["deadline"]}
                    )
                    sync_redis_client().eval(
                        "if redis.call('HGET',KEYS[1],'token') == ARGV[1] then redis.call('HSET',KEYS[1],'data',ARGV[2]); redis.call('EXPIRE',KEYS[1],ARGV[3]); return 1 end return 0",
                        1,
                        key,
                        stored["token"],
                        json.dumps(descriptor),
                        max(1, int(controller.timeout) + 120),
                    )

            controller._on_change = save
            await asyncio.wait_for(handler(controller, event), remaining)
            if not controller.future.done():
                save()

        async def stop():
            return None

        await lease.supervise(invoke, stop)

    @classmethod
    async def _trigger_local(cls, session_id: str, event: BotMessageEvent) -> None:
        """外部输入触发会话处理"""
        session = USER_SESSIONS.get(session_id)
        if not session or session.session_controller.future.done():
            return

        async with session._lock:
            if not session.session_controller.future.done():
                if session.record_history_chains:
                    session.session_controller.history_chains.append(
                        [copy.deepcopy(comp) for comp in event.get_messages()],
                    )
                try:
                    # TODO: 这里使用 create_task，跟踪 task，防止超时后这里 handler 仍然在执行
                    assert session.handler is not None
                    await session.handler(session.session_controller, event)
                except Exception as e:
                    session.session_controller.stop(e)


def session_waiter(timeout: int = 30, record_history_chains: bool = False):
    """装饰器：自动将函数注册为 SessionWaiter 处理函数，并等待外部输入触发执行。

    :param timeout: 超时时间（秒）
    :param record_history_chain: 是否自动记录历史消息链。可以通过 controller.get_history_chains() 获取。深拷贝。
    """

    def decorator(
        func: Callable[[SessionController, BotMessageEvent], Awaitable[Any]],
    ):
        module = getattr(func, "__module__", None)
        name = getattr(func, "__qualname__", None)
        handler_key = None
        if isinstance(module, str) and isinstance(name, str):
            handler_key = f"{module}:{name}"
            register_shared_session_handler(handler_key, func)
        elif enabled():
            raise ValueError("HA waiters require an importable named callback")

        @functools.wraps(func)
        async def wrapper(
            event: BotMessageEvent,
            session_filter: SessionFilter | None = None,
            *args,
            **kwargs,
        ):
            if not session_filter:
                session_filter = DefaultSessionFilter()
            if not isinstance(session_filter, SessionFilter):
                raise ValueError("session_filter 必须是 SessionFilter")

            session_id = session_filter.filter(event)
            waiter = SessionWaiter(
                session_filter,
                session_id,
                record_history_chains,
                recovery_handler=handler_key,
            )
            return await waiter.register_wait(func, timeout)

        return wrapper

    return decorator
