"""Behavioral checks for event storage, migration, and runner compatibility."""

import asyncio

import pytest
from sqlalchemy import text

from bot.core.agent.conversation_events import ConversationEventWriter
from bot.core.db.conversation import ConversationConflictError
from tests.pg_support import make_test_database


@pytest.mark.asyncio
async def test_concurrent_writers_and_idempotent_delivery(database):
    conv = await database.create_conversation("umo", "p")
    store = database.conversation_store
    snapshot = await store.read(conv.conversation_id)
    writers = [ConversationEventWriter(store, snapshot) for _ in range(2)]
    event_ids = ["b2b69141-452b-4a14-b9cb-87b279a2cd98", "plugin-delivery-1"]
    results = await asyncio.gather(
        *(
            writer.append("plugin.test.result", {"value": i}, event_id=event_ids[i])
            for i, writer in enumerate(writers)
        )
    )
    assert {event.event_id for event in results} == set(event_ids)
    assert len({event.seq for event in results}) == 2
    repeated = await writers[0].append(
        "plugin.test.result", {"value": 0}, event_id=event_ids[0]
    )
    assert repeated.event_id == event_ids[0]
    with pytest.raises(ConversationConflictError):
        await writers[0].append(
            "plugin.test.result", {"value": "different"}, event_id=event_ids[0]
        )
    assert len(await store.events(conv.conversation_id)) == 3


@pytest.mark.asyncio
async def test_plugin_manager_entrypoint_isolates_explicit_conversations(database):
    from bot.core.conversation_mgr import ConversationManager

    manager = ConversationManager(database)
    store = database.conversation_store
    writers = []
    for plugin_id in ("memory", "search"):
        conv = await database.create_conversation(plugin_id, "p")
        writer = await manager.create_event_writer(
            conv.conversation_id, unified_msg_origin=plugin_id
        )
        writers.append(writer)

    await asyncio.gather(
        *(
            manager.append_message(plugin_id, cid=writer.cid)
            for writer, plugin_id in zip(writers, ("memory", "search"))
        )
    )
    for writer, plugin_id in zip(writers, ("memory", "search")):
        snapshot = await store.read(writer.cid)
        assert snapshot.messages == [{"role": "user", "content": plugin_id}]
        assert writer.get_messages() == []
        with pytest.raises(ConversationConflictError):
            await writer.save_history([{"role": "user", "content": "stale"}])

    with pytest.raises(ValueError, match="not accessible"):
        await manager.create_event_writer(writers[0].cid, unified_msg_origin="other")


@pytest.mark.asyncio
async def test_legacy_sqlite_event_schema_is_rejected_on_pg_import():
    """Imports must upgrade legacy event schemas before PostgreSQL."""
    from bot.core.db.migration.migra_conversation_events import migrate_conversations

    db = make_test_database()
    await db.initialize()
    async with db.engine.begin() as connection:
        await connection.execute(text("CREATE TABLE conversations (id INTEGER)"))
        await connection.execute(text("INSERT INTO conversations VALUES (1)"))
    try:
        async with db.AsyncSessionLocal() as session:
            with pytest.raises(ValueError, match="Upgrade the legacy SQLite"):
                await migrate_conversations(db.conversation_store, session=session)
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_webchat_edit_preserves_original_branch_and_side_thread(database):
    store = database.conversation_store
    umo = "webchat:FriendMessage:webchat!alice!session1"
    conv = await store.create(umo=umo, platform_id="webchat")
    writer = ConversationEventWriter(store, await store.read(conv.conversation_id))
    await writer.start_turn({"kind": "im_wake"}, event_id="t1")
    user = await database.insert_platform_message_history(
        "webchat", "session1", {"type": "user", "message": []}, turn_id="t1"
    )
    await writer.save_history(
        [{"role": "user", "content": "old"}, {"role": "assistant", "content": "answer"}]
    )
    bot = await database.insert_platform_message_history(
        "webchat", "session1", {"type": "bot", "message": []}, turn_id="t1"
    )
    await writer.finish_turn("completed")
    side = await store.create(
        umo="webchat:FriendMessage:webchat!alice!side",
        platform_id="webchat",
        source_event_id=bot.context_event_id,
    )
    snapshot = await store.read(conv.conversation_id)
    replacement = await store.rewind_webchat(
        conv.conversation_id,
        user.id,
        content={"type": "user", "message": [{"type": "plain", "text": "edited"}]},
        expected_head=snapshot.revision.head_seq,
        expected_leaf=snapshot.revision.leaf_event_id,
    )
    assert replacement.id != user.id
    assert (await store.read(conv.conversation_id)).messages == []
    assert [
        m["content"] for m in (await store.read(side.conversation_id)).messages
    ] == ["old", "answer"]
    visible = await database.get_platform_message_history("webchat", "session1")
    assert [r.id for r in visible] == [replacement.id]
    assert (
        await database.get_platform_message_history_by_id(user.id)
    ).is_active is False


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["completed", "failed", "cancelled"])
async def test_assistant_usage_survives_rebase_without_entering_context(database, status):
    conv = await database.create_conversation("umo", "p")
    store = database.conversation_store
    writer = ConversationEventWriter(store, await store.read(conv.conversation_id))
    await writer.start_turn({"kind": "agent"})
    message = {"role": "assistant", "content": "partial"}
    if status != "completed":
        message["_no_save"] = True
    writer.stage_messages([message], assistant={
        "event_id": "response",
        "metadata": {"status": status, "usage": {"input_tokens": 10, "output_tokens": 3}},
    })
    await writer.finish_turn(status)
    assert (await store.read(writer.cid)).messages == ([message] if status == "completed" else [])
    await store.append(writer.cid, [], history=[{"role": "user", "content": "replacement"}], origin="plugin")
    events = await store.events(writer.cid)
    recorded = [e for e in events if e.payload and "usage" in e.payload]
    assert len(recorded) == 1
    assert recorded[0].event_id == "response"
    assert recorded[0].payload["status"] == status
    for kind in ("request.started", "request.finished"):
        with pytest.raises(ValueError, match="Unknown event type"):
            await store.append(writer.cid, [{"type": kind, "payload": {}}])


@pytest.mark.asyncio
async def test_compaction_rebase_keeps_newest_duplicate_identities(database):
    store = database.conversation_store
    sys_msg = {"role": "system", "content": "note"}
    user = {"role": "user", "content": "continue"}
    reply = {"role": "assistant", "content": "Working."}
    conv = await store.create(
        umo="umo",
        platform_id="p",
        content=[sys_msg, user, reply, sys_msg, user, reply, user],
    )
    before = await store.read(conv.conversation_id)
    writer = ConversationEventWriter(store, before)
    compacted = [
        sys_msg,
        {"role": "user", "content": "summary"},
        {"role": "assistant", "content": "ack"},
        *before.messages[4:],
    ]
    writer.stage_history(compacted, reason="compaction", origin="system")
    await writer.flush()

    after = await store.read(writer.cid)
    assert after.messages == compacted
    assert after.entries[0] == before.entries[0]
    assert after.entries[3:] == before.entries[4:]
