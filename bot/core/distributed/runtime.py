"""Redis clients and atomic operations shared across bot replicas."""

import hashlib
import math
import os
import uuid
from functools import lru_cache

INSTANCE_ID = uuid.uuid4().hex


def enabled() -> bool:
    """Return whether a shared Redis runtime is configured."""
    return bool(os.environ.get("LKM_BOT_REDIS_URL") or os.environ.get("LKM_BOT_REDIS_SENTINELS"))


def _client_options():
    return {"decode_responses": True, "socket_connect_timeout": 2, "socket_timeout": 2, "health_check_interval": 15}


def _sentinels():
    addresses = []
    for address in os.environ["LKM_BOT_REDIS_SENTINELS"].split(","):
        host, port = address.strip().rsplit(":", 1)
        addresses.append((host, int(port)))
    return addresses


@lru_cache(maxsize=1)
def redis_client():
    """Get the asynchronous Redis client; configured failures never fall back.

    Returns:
        A Redis client or Sentinel master proxy.

    Raises:
        RuntimeError: If shared state has no Redis configuration.
    """
    if not enabled():
        raise RuntimeError("Shared bot state requires LKM_BOT_REDIS_URL or LKM_BOT_REDIS_SENTINELS")
    if os.environ.get("LKM_BOT_REDIS_SENTINELS"):
        from redis.asyncio.sentinel import Sentinel

        sentinel = Sentinel(_sentinels(), sentinel_kwargs={"password": os.environ.get("LKM_BOT_REDIS_SENTINEL_PASSWORD") or None, **_client_options()}, **_client_options())
        return sentinel.master_for(os.environ.get("LKM_BOT_REDIS_MASTER", "mymaster"), password=os.environ.get("LKM_BOT_REDIS_PASSWORD") or None, db=int(os.environ.get("LKM_BOT_REDIS_DB", "4")))
    from redis.asyncio import Redis

    return Redis.from_url(os.environ["LKM_BOT_REDIS_URL"], **_client_options())


@lru_cache(maxsize=1)
def sync_redis_client():
    """Get a synchronous Redis client for plugin registration and rendering.

    Returns:
        A Redis client using the same database as the asynchronous client.
    """
    if not enabled():
        raise RuntimeError("Shared bot state has no Redis configuration")
    if os.environ.get("LKM_BOT_REDIS_SENTINELS"):
        from redis.sentinel import Sentinel

        sentinel = Sentinel(_sentinels(), sentinel_kwargs={"password": os.environ.get("LKM_BOT_REDIS_SENTINEL_PASSWORD") or None, **_client_options()}, **_client_options())
        return sentinel.master_for(os.environ.get("LKM_BOT_REDIS_MASTER", "mymaster"), password=os.environ.get("LKM_BOT_REDIS_PASSWORD") or None, db=int(os.environ.get("LKM_BOT_REDIS_DB", "4")))
    from redis import Redis

    return Redis.from_url(os.environ["LKM_BOT_REDIS_URL"], **_client_options())


def state_key(namespace: str, identity: str) -> str:
    """Keep user identifiers and tokens out of Redis key names.

    Args:
        namespace: State category under the bot prefix.
        identity: Sensitive or unbounded logical identity.

    Returns:
        A bounded, namespaced key.
    """
    return f"lkm:bot:{namespace}:" + hashlib.sha256(identity.encode()).hexdigest()


async def consume_once(namespace: str, identity: str, ttl: float) -> bool:
    """Atomically claim a replay-sensitive operation with a bounded lifetime.

    Args:
        namespace: Replay namespace.
        identity: Stable idempotency identity.
        ttl: Positive retention seconds.

    Returns:
        True only for the first successful claim.
    """
    if not math.isfinite(ttl) or ttl <= 0:
        return False
    if not await redis_client().set(state_key(namespace, identity), INSTANCE_ID, nx=True, ex=max(1, math.ceil(ttl))):
        return False
    from bot.core import db_helper

    if db_helper.engine.dialect.name != "postgresql":
        return True
    from sqlalchemy import text

    async with db_helper.engine.begin() as connection:
        claimed = await connection.scalar(text("""INSERT INTO bot_execution_claims(namespace,identity,expires_at)
            VALUES (:namespace,:identity,now()+make_interval(secs=>:ttl))
            ON CONFLICT(namespace,identity) DO UPDATE SET expires_at=excluded.expires_at
            WHERE bot_execution_claims.expires_at < now() RETURNING true"""),
            {"namespace": namespace, "identity": hashlib.sha256(identity.encode()).hexdigest(), "ttl": math.ceil(ttl)})
        return bool(claimed)


RATE_LIMIT_SCRIPT = """
local clock = redis.call('TIME')
local now = clock[1] * 1000 + math.floor(clock[2] / 1000)
local window = tonumber(ARGV[1])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now-window)
if redis.call('ZCARD', KEYS[1]) < tonumber(ARGV[2]) then
    redis.call('ZADD', KEYS[1], now, ARGV[3])
    redis.call('PEXPIRE', KEYS[1], window+1000)
    return 0
end
local first = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
return math.max(1, tonumber(first[2])+window-now)
"""


async def rate_limit(identity: str, count: int, window: float) -> float:
    """Reserve a shared sliding-window slot using Redis server time.

    Args:
        identity: Session being limited.
        count: Allowed requests per window.
        window: Window duration in seconds.

    Returns:
        Seconds to wait, or zero when the slot was reserved.
    """
    delay = await redis_client().eval(RATE_LIMIT_SCRIPT, 1, state_key("rate", identity), max(1, math.ceil(window*1000)), count, uuid.uuid4().hex)
    return float(delay) / 1000
