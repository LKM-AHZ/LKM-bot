"""One-time conversion of legacy conversation histories and their display links."""

from copy import deepcopy
from datetime import UTC, datetime

from sqlalchemy import text

from bot.core.db.conversation import (
    CONTEXT_TYPES,
    persistent_entries,
    persistent_messages,
    same_conversation_owner,
)
from bot.core.utils.event_id import new_event_id


def linearize_legacy_events(
    conversations: list[dict], events: list[dict]
) -> tuple[list[dict], list[dict]]:
    """Convert tree histories into independent linear segments without losing positions.

    Args:
        conversations: Legacy V3 metadata dictionaries.
        events: Legacy V3 events containing parent_event_id.

    Returns:
        Detached metadata and events, with original event identities preserved.

    Raises:
        ValueError: An ancestor is missing, cyclic, or owned by another user.
    """
    conversations, events = deepcopy(conversations), deepcopy(events)
    by_id = {event["event_id"]: event for event in events}
    owners = {conv["id"]: conv for conv in conversations}
    grouped = {conv["id"]: [] for conv in conversations}
    for event in events:
        if event["conversation_ref"] not in grouped:
            raise ValueError("Event owner is missing during linear migration")
        grouped[event["conversation_ref"]].append(event)
    result = []
    # Complete ancestry reconstruction is confined to one-time migration. Normal
    # requests use the indexed baseline and tail instead.
    for conv in conversations:
        sequence, last = 0, None
        current = conv.get("leaf_event_id")
        pending = sorted(grouped[conv["id"]], key=lambda row: row["seq"])
        pending.append({"type": "_selected_leaf", "event_id": None, "payload": {}})
        for old in pending:
            kind = old["type"]
            sources = []
            if kind == "message.appended" and old.get("parent_event_id") != last:
                sources.append(old.get("parent_event_id"))
            elif kind == "turn.started":
                source = old["payload"].get("base_leaf_event_id")
                source_event = by_id.get(source)
                if source is not None and source_event is None:
                    raise ValueError("Turn base is missing during linear migration")
                if source_event and source_event["conversation_ref"] != conv["id"]:
                    sources.append(source)
            elif kind == "_selected_leaf" and current != last:
                sources.append(current)
            for source in sources:
                path, seen, cursor = [], set(), source
                while cursor is not None:
                    if cursor in seen or cursor not in by_id:
                        raise ValueError(
                            "Broken context ancestry during linear migration"
                        )
                    seen.add(cursor)
                    ancestor = by_id[cursor]
                    owner = owners.get(ancestor["conversation_ref"])
                    if (
                        not owner
                        or not same_conversation_owner(owner["umo"], conv["umo"])
                        or ancestor["type"] not in CONTEXT_TYPES
                    ):
                        raise ValueError(
                            "Inaccessible context ancestor during linear migration"
                        )
                    if ancestor["version"] != 1 or ancestor["payload"] is None:
                        raise ValueError(
                            "Unsupported legacy context during linear migration"
                        )
                    path.append(ancestor)
                    if ancestor["type"] == "context.rebased":
                        break
                    cursor = ancestor.get("parent_event_id")
                entries = []
                for ancestor in reversed(path):
                    if ancestor["type"] == "context.rebased":
                        entries = persistent_entries(ancestor["payload"]["messages"])
                    else:
                        effective = persistent_messages(
                            [ancestor["payload"]["message"]]
                        )
                        if (
                            ancestor["payload"].get("include_in_context", True)
                            and effective
                        ):
                            entries.append(
                                {"id": ancestor["event_id"], "message": effective[0]}
                            )
                sequence += 1
                baseline = last = new_event_id()
                result.append(
                    {
                        "conversation_ref": conv["id"],
                        "seq": sequence,
                        "event_id": baseline,
                        "type": "context.rebased",
                        "version": 1,
                        "payload": {
                            "reason": "migration",
                            "origin": "system",
                            "source_event_id": source,
                            "messages": entries,
                        },
                        "created_at": old.get("created_at")
                        or conv.get("updated_at")
                        or datetime.now(UTC),
                    }
                )
                if kind == "turn.started":
                    old["payload"]["base_leaf_event_id"] = baseline
            if kind == "_selected_leaf":
                continue
            sequence += 1
            event = {
                key: value
                for key, value in old.items()
                if key not in {"parent_event_id", "replay_from_event_id"}
            }
            event["seq"] = sequence
            if kind == "context.rebased":
                event["payload"].setdefault("origin", "unknown")
            if kind in CONTEXT_TYPES:
                last = event["event_id"]
            result.append(event)
        for name in ("head_seq", "leaf_event_id", "replay_from_event_id"):
            conv.pop(name, None)
    return conversations, result


async def migrate_conversations(store, *, session=None) -> None:
    """Refuse importing a legacy SQLite event schema into PostgreSQL.

    Offline legacy stores must be upgraded before import; the PostgreSQL schema
    starts at the current event layout. When the import session carries a
    legacy ``conversations`` table with rows, abort instead of rewriting the
    read-only source.

    Args:
        store: Unused runtime store, kept for the importer call site.
        session: Optional import transaction; the caller owns its commit.
    """
    del store
    if session is None:
        return
    from sqlalchemy import inspect

    connection = await session.connection()
    exists = await connection.run_sync(
        lambda sync: inspect(sync).has_table("conversations")
    )
    if not exists:
        return
    count = await session.scalar(text("SELECT count(*) FROM conversations"))
    if count:
        raise ValueError(
            "Upgrade the legacy SQLite event schema before PostgreSQL import"
        )
