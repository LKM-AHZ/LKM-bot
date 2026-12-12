"""Shared-state failure modes; requires isolated PostgreSQL and Redis databases."""

import asyncio
import os
import uuid
from types import SimpleNamespace

import pytest
import pytest_asyncio

from bot.core.db import create_database
from bot.core.distributed import runtime
from bot.core.distributed.lease import Lease

pytestmark = [pytest.mark.integration, pytest.mark.slow]


@pytest_asyncio.fixture
async def shared(monkeypatch):
    database_url = os.environ.get("LKM_BOT_TEST_DATABASE_URL")
    redis_url = os.environ.get("LKM_BOT_TEST_REDIS_URL")
    if not database_url or not redis_url:
        pytest.skip("Set isolated LKM_BOT_TEST_DATABASE_URL and LKM_BOT_TEST_REDIS_URL")
    monkeypatch.setenv("LKM_BOT_REDIS_URL", redis_url)
    monkeypatch.delenv("LKM_BOT_REDIS_SENTINELS", raising=False)
    monkeypatch.setenv("LKM_BOT_MIGRATE_ON_START", "true")
    runtime.redis_client.cache_clear()
    runtime.sync_redis_client.cache_clear()
    database = create_database(database_url)
    await database.initialize()
    import bot.core

    monkeypatch.setattr(bot.core, "db_helper", database)
    redis = runtime.redis_client()
    await redis.ping()
    yield database, redis
    await redis.aclose()
    runtime.sync_redis_client().close()
    runtime.redis_client.cache_clear()
    runtime.sync_redis_client.cache_clear()
    await database.engine.dispose()


@pytest.mark.asyncio
async def test_only_one_consumer_runs_and_lost_owner_cannot_delete_successor(shared):
    database, redis = shared
    name = "test:adapter:" + uuid.uuid4().hex
    first = Lease(name, client=redis, engine=database.engine)
    second = Lease(name, client=redis, engine=database.engine)
    assert await first.acquire()
    assert not await second.acquire()
    stopped = asyncio.Event()
    async def run():
        await asyncio.Event().wait()
    async def stop():
        stopped.set()
    task = asyncio.create_task(first.supervise(run, stop))
    await redis.set(first.name, "successor", ex=30)
    with pytest.raises(RuntimeError, match="lost lease"):
        await asyncio.wait_for(task, 8)
    assert stopped.is_set()
    assert await redis.get(first.name) == "successor"
    await redis.delete(first.name)
    assert await second.acquire()
    await second.release()


@pytest.mark.asyncio
async def test_replay_is_atomic_and_survives_loss_of_the_redis_claim(shared):
    database, redis = shared
    identity = uuid.uuid4().hex
    results = await asyncio.gather(*(runtime.consume_once("test:sso", identity, 120) for _ in range(12)))
    assert results.count(True) == 1
    await redis.delete(runtime.state_key("test:sso", identity))
    assert not await runtime.consume_once("test:sso", identity, 120)
    window = uuid.uuid4().hex
    slots = await asyncio.gather(*(runtime.rate_limit(window, 2, 30) for _ in range(8)))
    assert sum(delay == 0 for delay in slots) == 2
    assert all(delay > 0 for delay in slots if delay != 0)


@pytest.mark.asyncio
async def test_postgres_and_sqlite_preserve_upserts_and_private_search(shared, tmp_path):
    postgres, _ = shared
    sqlite = create_database(f"sqlite+aiosqlite:///{tmp_path / 'parity.db'}")
    await sqlite.initialize()
    marker = uuid.uuid4().hex
    secret = "private-" + marker
    visible = "visible-" + marker
    try:
        for database in (sqlite, postgres):
            umo = "test:GroupMessage:" + marker
            await asyncio.gather(*(database.upsert_umo_auto_name(umo, "sender", "same") for _ in range(3)))
            await database.upsert_umo_sender(umo, marker, "first")
            await database.upsert_umo_sender(umo, marker, "")
            rows = await database.get_umo_senders(sender_ids=[marker], search=marker)
            assert rows[0][0].sender_name == "first"
            conv = await database.create_conversation(umo, "test", content=[{"role": "user", "content": [{"type": "text", "text": visible}, {"type": "text", "text": secret, "_no_save": True}]}])
            matches, count = await database.get_filtered_conversations(search_query=visible)
            assert conv.conversation_id in {row.conversation_id for row in matches}
            _, hidden_count = await database.get_filtered_conversations(search_query=secret)
            assert hidden_count == 0
    finally:
        await sqlite.engine.dispose()


@pytest.mark.asyncio
async def test_waiter_recovers_on_another_replica_and_shared_responses_cross_instances(shared):
    from bot.core.platform.sources.webchat.webchat_queue_mgr import WebChatQueueMgr
    from bot.core.utils import session_waiter as waiting

    database, redis = shared
    identity = uuid.uuid4().hex
    seen = []
    async def callback(controller, event):
        seen.append(controller.state["step"])
        controller.stop()
    waiting.register_shared_session_handler(identity, callback)
    waiter = waiting.SessionWaiter(waiting.DefaultSessionFilter(), identity, False, recovery_handler=identity)
    waiter.session_controller.state["step"] = 2
    waiter.start_wait(callback, timeout=30)
    waiting.USER_SESSIONS.pop(identity)
    waiting.FILTERS.remove(waiter.session_filter)
    event = SimpleNamespace(unified_msg_origin=identity)
    try:
        assert await waiting.SessionWaiter.matching(event) == identity
        await waiting.SessionWaiter.trigger(identity, event)
        assert seen == [2]
        assert await waiting.SessionWaiter.matching(event) is None
        receiving, sending = WebChatQueueMgr(), WebChatQueueMgr()
        request = "test-" + uuid.uuid4().hex
        queue = receiving.get_or_create_back_queue(request, identity)
        assert request in sending.list_back_request_ids(identity)
        assert await sending.put_back_queue(request, {"type": "plain", "data": "from another pod"})
        assert (await asyncio.wait_for(queue.get(), 4))["data"] == "from another pod"
        receiving.remove_back_queue(request)
    finally:
        waiter.close()
        waiting.SHARED_HANDLERS.pop(identity, None)


@pytest.mark.asyncio
async def test_cron_registration_and_schedule_claim_are_shared(shared):
    from bot.core.cron.manager import CronJobManager

    database, redis = shared
    managers = [CronJobManager(database), CronJobManager(database)]
    calls = []
    async def handler():
        calls.append("ran")
    name = "test-" + uuid.uuid4().hex
    jobs = [await manager.add_basic_job(name=name, cron_expression="0 0 1 1 *", handler=handler) for manager in managers]
    assert jobs[0].job_id == jobs[1].job_id
    try:
        for manager in managers:
            await manager.start(SimpleNamespace())
        async def elected():
            while sum(manager._started for manager in managers) != 1:
                await asyncio.sleep(0.05)
        await asyncio.wait_for(elected(), 6)
        leader = next(manager for manager in managers if manager._started)
        slot = "2026-01-01T00:00:00+00:00"
        await asyncio.gather(*(leader._run_scheduled(jobs[0].job_id, slot) for _ in range(3)))
        assert calls == ["ran"]
    finally:
        for manager in managers:
            await manager.shutdown()
        await database.delete_cron_job(jobs[0].job_id)


@pytest.mark.asyncio
async def test_import_resumes_without_overwriting_conflicts_or_modifying_source(shared, tmp_path):
    import importlib.util
    import sqlite3
    from pathlib import Path

    from sqlalchemy import text

    database, redis = shared
    schema = "test_import_" + uuid.uuid4().hex
    source = tmp_path / "frozen.db"
    with sqlite3.connect(source) as connection:
        connection.execute("CREATE TABLE items(id INTEGER PRIMARY KEY,payload TEXT,enabled INTEGER,created_at TEXT)")
        connection.execute("INSERT INTO items VALUES (1, '{\"key\":1}', 1, '2026-12-12T00:00:00')")
    original = source.read_bytes()
    spec = importlib.util.spec_from_file_location("bot_pg_import_integration", Path(__file__).parents[2] / "scripts/migrate_sqlite_to_pg.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    try:
        async with database.engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            await connection.execute(text(f'CREATE TABLE "{schema}".items(id INTEGER PRIMARY KEY,payload JSON,enabled BOOLEAN,created_at TIMESTAMP)'))
        first = await module.import_file(source, database.engine, batch_size=1, schema=schema)
        second = await module.import_file(source, database.engine, batch_size=1, schema=schema)
        assert first == second
        assert first[0]["source_sha256"] == first[0]["destination_sha256"]
        async with database.engine.begin() as connection:
            await connection.execute(text(f'UPDATE "{schema}".items SET enabled=false'))
        with pytest.raises(ValueError, match="Conflicting data"):
            await module.import_file(source, database.engine, batch_size=1, schema=schema)
        assert source.read_bytes() == original
    finally:
        async with database.engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
