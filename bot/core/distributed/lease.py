"""Token-owned Redis leases with conservative expiry and PostgreSQL fencing."""

import asyncio
import hashlib
import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import suppress

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from bot.core.distributed.runtime import redis_client

_RENEW = """
if redis.call('GET',KEYS[1]) == ARGV[1] then
    return redis.call('PEXPIRE',KEYS[1],ARGV[2])
end
return 0
"""
_RELEASE = """
if redis.call('GET',KEYS[1]) == ARGV[1] then
    return redis.call('DEL',KEYS[1])
end
return 0
"""


class Lease:
    """A lease whose owner must stop on any renewal uncertainty."""

    def __init__(self, name: str, ttl_s: int = 15, *, client=None, engine=None):
        if ttl_s < 6:
            raise ValueError("Lease TTL must be at least six seconds")
        self.name = name if name.startswith("lkm:bot:") else f"lkm:bot:{name}"
        self.ttl_s = ttl_s
        self.token = uuid.uuid4().hex
        self.client = client if client is not None else redis_client()
        self.engine = engine
        self.deadline = 0.0
        self._connection = None
        self._fence_engine = None
        self._pg_key = int.from_bytes(hashlib.sha256(self.name.encode()).digest()[:8], "big", signed=True)

    @property
    def owned(self) -> bool:
        """Whether ownership is still inside its conservative local deadline."""
        return time.monotonic() < self.deadline

    async def acquire(self) -> bool:
        """Acquire Redis ownership and, in HA mode, a dedicated database fence.

        Returns:
            False if another owner holds either lock.
        """
        started = time.monotonic()
        try:
            if not await self.client.set(self.name, self.token, nx=True, px=self.ttl_s*1000):
                return False
            if self.engine is not None and self.engine.dialect.name == "postgresql":
                async with asyncio.timeout(5):
                    self._fence_engine = create_async_engine(self.engine.url, poolclass=NullPool, connect_args={"connect_timeout": 3})
                    self._connection = await self._fence_engine.connect()
                    locked = await self._connection.scalar(text("SELECT pg_try_advisory_lock(:key)"), {"key": self._pg_key})
                    if not locked:
                        await self.release()
                        return False
                    await self._connection.commit()
            self.deadline = started + self.ttl_s - 2
            if not self.owned:
                await self.release()
                return False
            return True
        except BaseException:
            await self.release()
            raise

    async def renew(self) -> bool:
        """Extend ownership only while the original deadline remains valid.

        Returns:
            False on loss, expiration, or any dependency failure.
        """
        started = time.monotonic()
        if not self.owned:
            return False
        try:
            async with asyncio.timeout(min(2, max(0.01, self.deadline-started))):
                if self._connection is not None:
                    await self._connection.execute(text("SELECT 1"))
                    await self._connection.commit()
                renewed = await self.client.eval(_RENEW, 1, self.name, self.token, self.ttl_s*1000)
            if not renewed or time.monotonic() >= self.deadline:
                self.deadline = 0
                return False
            self.deadline = started + self.ttl_s - 2
            return self.owned
        except Exception:
            self.deadline = 0
            return False

    async def release(self) -> None:
        """Release only this owner's token and discard the database session."""
        self.deadline = 0
        with suppress(Exception):
            await self.client.eval(_RELEASE, 1, self.name, self.token)
        if self._connection is not None:
            connection, self._connection = self._connection, None
            try:
                async with asyncio.timeout(2):
                    await connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": self._pg_key})
                    await connection.commit()
            except BaseException:
                await connection.invalidate()
                raise
            finally:
                await connection.close()
        if self._fence_engine is not None:
            engine, self._fence_engine = self._fence_engine, None
            await engine.dispose()

    async def supervise(self, run: Callable[[], Awaitable], stop: Callable[[], Awaitable], *, background=False) -> None:
        """Run one consumer until it exits or loses its lease, then stop it.

        Args:
            run: Consumer entry point; called after ownership is acquired.
            stop: Cleanup that must finish before releasing the database fence.
        """
        task = asyncio.create_task(run())
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=min(self.ttl_s/3, max(0, self.deadline-time.monotonic())))
                if task in done:
                    await task
                    if not background:
                        return
                    # Some SDKs return after opening a background socket.
                    await asyncio.sleep(self.ttl_s/3)
                if not await self.renew():
                    raise RuntimeError("Bot consumer lost lease ownership")
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            try:
                await stop()
            finally:
                await self.release()
