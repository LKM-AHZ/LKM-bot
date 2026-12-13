"""Canonical trace model, correlation, bounded storage, and migration tests."""

import asyncio
import gc
import json
import logging
import re
import runpy
import threading
import time
import weakref
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from opentelemetry.sdk.trace import Span, TracerProvider
from opentelemetry.trace import format_span_id, get_current_span, get_tracer_provider
from sqlalchemy import text

from bot.core.event_bus import EventBus
from bot.core.log import LogBroker, LogManager
from bot.core.platform.bot_message import BotMessage, MessageMember
from bot.core.platform.bot_message_event import BotMessageEvent
from bot.core.platform.message_type import MessageType
from bot.core.platform.platform_metadata import PlatformMetadata
from bot.core.utils import trace as trace_module
from bot.core.utils.telemetry import (
    MAX_ATTRIBUTE_BYTES,
    bounded_attributes,
)
from bot.core.utils.trace import TraceSpan, trace_execution
from bot.core.utils.trace_store import (
    MAX_FRAME_BYTES,
    TRACE_SCHEMA,
    TraceStore,
)


@pytest.fixture
def capture(monkeypatch):
    """Capture immutable snapshots without writing to the default path."""
    frames = []

    class CaptureStore:
        def append(self, payload, **kwargs):
            frames.append(json.loads(json.dumps(payload)))
            return True

    monkeypatch.setitem(trace_module.bot_config, "trace_enable", True)
    monkeypatch.setattr(trace_module, "get_trace_store", lambda *_: CaptureStore())
    monkeypatch.setattr(trace_module, "_get_log_broker", lambda: None)
    return frames


def test_standard_ids_parents_and_immutable_snapshots(capture):
    trace = TraceSpan("message", "qq:Group:123", "Test", "Hello")
    assert re.fullmatch("[0-9a-f]{32}", trace.trace_id)
    assert re.fullmatch("[0-9a-f]{16}", trace.span_id)
    with trace.context():
        root = get_current_span()
        trace.record("event_received", platform_id="qq", kind="message")
        trace.record(
            "handler_start",
            kind="plugin_handler",
            plugin="test",
            handler_full_name="test.handler",
        )
        handler = get_current_span()
        handler_id = format_span_id(handler.get_span_context().span_id)
        trace.record("agent_start", kind="agent")
        agent = get_current_span()
        agent_id = format_span_id(agent.get_span_context().span_id)
        trace.record("agent_tool_call", tool_name="weather")
        trace.record("agent_tool_result", tool_result="Sunny")
        trace.record("agent_end", status="success")
        assert (
            format_span_id(get_current_span().get_span_context().span_id) == handler_id
        )
        trace.record("handler_end", handler_full_name="test.handler", status="success")
        assert (
            format_span_id(get_current_span().get_span_context().span_id)
            == trace.span_id
        )
        trace.record("response_sent", kind="response", source="core", message="Sunny")
        trace.record("pipeline_end", status="success")
    assert not get_current_span().get_span_context().is_valid
    spans = {
        frame["span"]["span_id"]: frame["span"] for frame in capture if "span" in frame
    }
    assert len(spans) == 4
    assert spans[trace.span_id]["attributes"]["bot.kind"] == "message"
    assert spans[handler_id]["attributes"]["bot.kind"] == "plugin_handler"
    assert spans[agent_id]["attributes"]["bot.kind"] == "agent"
    assert any(span["attributes"]["bot.kind"] == "tool" for span in spans.values())
    for frame in capture:
        for model in (frame.get("span", {}), frame.get("event", {})):
            assert (
                not {"bot.action", "bot.end_action", "bot.duration_ms"}
                & model.get("attributes", {}).keys()
            )
    assert spans[handler_id]["parent_span_id"] == trace.span_id
    assert spans[agent_id]["parent_span_id"] == handler_id
    assert all(span["end_time_unix_nano"] for span in spans.values())
    assert capture[0]["span"]["end_time_unix_nano"] is None
    assert capture[0]["trace"]["state"] == "running"
    assert capture[-1]["trace"]["state"] == "completed"
    assert not trace._pending
    assert agent.parent == handler.get_span_context()
    for sdk_span in (root, handler, agent):
        assert isinstance(sdk_span, Span) and not sdk_span.is_recording()
        packet = spans[format_span_id(sdk_span.context.span_id)]
        assert str(sdk_span.start_time) == packet["start_time_unix_nano"]
        assert str(sdk_span.end_time) == packet["end_time_unix_nano"]
        assert sdk_span.status.status_code.value == packet["status"]["code"]
        assert dict(sdk_span.attributes) == packet["attributes"]
    events = [frame["event"] for frame in capture if "event" in frame]
    assert len(events) == len(root.events) == 1
    assert root.events[0].name == events[0]["name"] == "response_sent"
    assert str(root.events[0].timestamp) == events[0]["time_unix_nano"]
    assert dict(root.events[0].attributes) == events[0]["attributes"]
    assert all("events" not in frame.get("span", {}) for frame in capture)


def test_sdk_context_is_isolated_and_restores_foreign_span(capture):
    """Use standard context without taking ownership of other providers.

    Args:
        capture: Immutable trace snapshots.
    """
    global_provider = get_tracer_provider()
    provider = TracerProvider(shutdown_on_exit=False)
    try:
        with provider.get_tracer("plugin").start_as_current_span("plugin") as foreign:
            trace = TraceSpan("message")
            assert trace._root.parent is None
            assert trace._root.context.trace_id != foreign.context.trace_id
            with trace_execution(trace):
                assert get_current_span() is trace._root
            assert get_current_span() is foreign
            assert foreign.is_recording()
        assert get_tracer_provider() is global_provider
    finally:
        provider.shutdown()


def test_sdk_disabled_does_not_break_messages(capture, monkeypatch):
    """Respect the SDK kill switch without emitting invalid trace IDs.

    Args:
        capture: Immutable trace snapshots.
        monkeypatch: Pytest patch manager.
    """
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    module = runpy.run_path(trace_module.__file__)
    trace = module["TraceSpan"]("disabled")
    with trace_execution(trace):
        assert not get_current_span().is_recording()
        trace.record("event_received")
        trace.record("agent_start")
    assert not capture


def test_agent_and_command_types_are_independent_and_persisted(persisted, capture):
    """Keep listener hooks distinct while preserving both call classifications.

    Args:
        persisted: Isolated trace database.
        capture: Immutable trace snapshots.
    """
    trace = TraceSpan("message")
    with trace.context():
        trace.record(
            "handler_start",
            handler_full_name="plugin.listener",
            handler_category="listener",
        )
        trace.record(
            "handler_end", handler_full_name="plugin.listener", status="success"
        )
        assert trace._summary["has_commands"] is False
        trace.record(
            "handler_start",
            handler_full_name="plugin.command",
            handler_category="command",
        )
        trace.record(
            "handler_end", handler_full_name="plugin.command", status="success"
        )
        assert trace._summary["has_commands"] is True
        assert trace._summary["has_models"] is False
        trace.record("agent_start")
        trace.record("agent_end", status="success")
        trace.record("pipeline_end", status="success")
    for frame in capture:
        assert persisted.append(frame)
    assert persisted.flush()
    summary = persisted.list_traces()["traces"][0]
    assert summary["has_commands"] is True and summary["has_models"] is True
    with persisted.engine.begin() as connection:
        summary.pop("has_commands")
        connection.execute(
            text(
                f"UPDATE {TRACE_SCHEMA}.traces SET data=CAST(:data AS jsonb) "
                "WHERE trace_id=:trace_id"
            ),
            {"data": json.dumps(summary), "trace_id": trace.trace_id},
        )
    legacy = persisted.list_traces()["traces"][0]
    assert legacy["has_commands"] is True
    assert persisted.get_trace(trace.trace_id)["trace"].get("has_commands") is None


def test_internal_transitions_and_timing_are_not_persisted(capture):
    """Keep call matching internal while preserving handler metadata.

    Args:
        capture: Immutable trace snapshots.
    """
    trace = TraceSpan("message")
    with trace.context():
        trace.record("event_received")
        trace.record(
            "handler_start",
            handler_full_name="plugin.handler",
            handler_type="AdapterMessageEvent",
            duration_ms=999,
        )
        handler_id = format_span_id(get_current_span().get_span_context().span_id)
        trace.record(
            "handler_end",
            handler_full_name="plugin.handler",
            status="success",
            duration_ms=999,
        )
        trace.record("pipeline_end", status="success", duration_ms=999)
    handler = next(
        frame["span"]
        for frame in reversed(capture)
        if frame.get("span", {}).get("span_id") == handler_id
    )
    assert handler["attributes"]["bot.kind"] == "plugin_handler"
    assert handler["attributes"]["bot.handler_type"] == "AdapterMessageEvent"
    assert handler["end_time_unix_nano"]
    for frame in capture:
        assert (
            not {"bot.action", "bot.end_action", "bot.duration_ms"}
            & frame.get("span", {}).get("attributes", {}).keys()
        )


@pytest.mark.asyncio
async def test_logs_correlate_and_detached_contexts_expire(capture):
    trace = TraceSpan("message")
    broker = LogBroker()
    log = logging.Logger("bot.trace_test")
    LogManager.set_queue_handler(log, broker)
    release = asyncio.Event()

    async def late_log():
        await release.wait()
        log.info("Detached")

    with trace.context():
        trace.record("event_received")
        log.info("Root")
        trace.record("handler_start", handler_full_name="plugin.handler")
        child_id = format_span_id(get_current_span().get_span_context().span_id)
        task = asyncio.create_task(late_log())
        log.warning("Handler")
        trace.record(
            "handler_end", handler_full_name="plugin.handler", status="success"
        )
        log.info("Root again")
        trace.record("pipeline_end", status="success")
    release.set()
    await task
    entries = list(broker.log_cache)
    assert entries[0]["trace_id"] == trace.trace_id
    assert entries[0]["span_id"] == trace.span_id
    assert entries[1]["span_id"] == child_id
    assert entries[1]["severity_number"] == 13
    assert entries[1]["body"] == "Handler"
    assert entries[2]["span_id"] == trace.span_id
    assert "trace_id" not in entries[-1]


@pytest.mark.asyncio
async def test_concurrent_abandoned_spans_end(capture):
    trace = TraceSpan("message")
    release = asyncio.Event()

    async def child(name):
        trace.record("handler_start", handler_full_name=name)
        context = get_current_span()
        await release.wait()
        assert not context.is_recording()

    with pytest.raises(RuntimeError, match="Cancelled"), trace_execution(trace):
        trace.record("event_received")
        tasks = [asyncio.create_task(child(name)) for name in ("a", "b")]
        await asyncio.sleep(0)
        raise RuntimeError("Cancelled")
    release.set()
    await asyncio.gather(*tasks)
    assert not trace._pending
    ended = [
        frame["span"]
        for frame in capture
        if frame.get("span", {}).get("end_time_unix_nano")
    ]
    assert len(ended) == 3
    assert all(span["status"]["code"] == 2 for span in ended)


def test_pause_preserves_completion(capture, monkeypatch):
    trace = TraceSpan("message")
    with trace_execution(trace):
        trace.record("event_received")
        trace.record("handler_start", handler_full_name="test.handler")
        monkeypatch.setitem(trace_module.bot_config, "trace_enable", False)
        trace.record("agent_start")
        trace.record("handler_end", handler_full_name="test.handler", status="success")
    count = len(capture)
    with trace_execution(TraceSpan("disabled")):
        assert not get_current_span().get_span_context().is_valid
    assert len(capture) == count
    assert capture[-1]["trace"]["state"] == "completed"
    assert capture[-1]["trace"]["span_count"] == 2


def test_limits_preserve_completion(capture):
    attrs = bounded_attributes(
        {
            "bot.body": "字" * 50000,
            "bot.object": {"nested": ["x" * 50000] * 100},
        }
    )
    assert len(json.dumps(attrs, ensure_ascii=False).encode()) <= MAX_ATTRIBUTE_BYTES
    assert attrs["bot.truncated"] is True
    assert all(isinstance(value, (str, bool, int, float)) for value in attrs.values())
    trace = TraceSpan("message")
    with trace.context():
        trace.record("event_received")
        for index in range(400):
            trace.record("handler_start", handler_full_name=str(index))
            trace.record("handler_end", handler_full_name=str(index), status="success")
        trace.record("pipeline_end", status="success")
    assert trace._span_count <= 128
    assert trace._summary["truncated"] is True
    assert capture[-1]["trace"]["state"] == "completed"


@pytest.fixture
def persisted(capture):
    """Create a trace store on an isolated PostgreSQL clone."""
    from tests.pg_support import make_test_database

    database = make_test_database()
    store = TraceStore(
        database.DATABASE_URL,
        {"trace_db_max_mb": 8, "trace_retention_days": 7},
    )
    yield store
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("reroute", [False, True], ids=["initial", "after-isolation"])
async def test_discarded_message_finishes_trace(persisted, monkeypatch, reroute):
    """Close and persist dropped traces while continuing to dispatch other messages.

    Args:
        persisted: Isolated trace database.
        monkeypatch: Pytest patch manager.
        reroute: Whether the missing scheduler is selected after session isolation.
    """
    live = []
    monkeypatch.setattr(trace_module, "get_trace_store", lambda *_: persisted)
    monkeypatch.setattr(
        trace_module, "_get_log_broker", lambda: SimpleNamespace(publish=live.append)
    )
    message = BotMessage()
    message.type = MessageType.GROUP_MESSAGE
    message.set_group("room")
    message.sender = MessageMember(user_id="alice")
    platform = PlatformMetadata("aiocqhttp", "Test adapter", "qq")
    dropped = BotMessageEvent("", message, platform, "room")
    healthy = BotMessageEvent("", message, platform, "other-room")
    routes = {
        dropped.unified_msg_origin: {"id": "isolate", "name": "Isolation profile"}
        if reroute
        else {"id": "missing", "name": "Missing profile"},
        "qq:GroupMessage:alice_room": {"id": "missing", "name": "Missing profile"},
        healthy.unified_msg_origin: {"id": "healthy", "name": "Healthy profile"},
    }
    executed = []

    async def execute(event):
        executed.append(event)

    schedulers = {
        "isolate": SimpleNamespace(
            ctx=SimpleNamespace(
                bot_config={"platform_settings": {"unique_session": True}}
            ),
            execute=execute,
        ),
        "healthy": SimpleNamespace(
            ctx=SimpleNamespace(bot_config={}), execute=execute
        ),
    }
    queue = AsyncMock(spec=asyncio.Queue)
    queue.get.side_effect = [dropped, healthy, asyncio.CancelledError]
    bus = EventBus(queue, schedulers, SimpleNamespace(get_conf_info=routes.__getitem__))
    with pytest.raises(asyncio.CancelledError):
        await bus.dispatch()
    await asyncio.gather(*list(bus._pending_tasks))

    assert executed == [healthy]
    assert not bus._pending_tasks
    assert dropped.session_id == ("alice_room" if reroute else "room")
    frames = [
        frame for frame in live if frame["trace"]["trace_id"] == dropped.trace.trace_id
    ]
    assert frames[0]["trace"]["state"] == "running"
    assert "bot.config_name" not in frames[0]["trace"]["attributes"]
    assert frames[1]["trace"]["state"] == "running"
    assert frames[1]["trace"]["attributes"]["bot.config_name"] == "Missing profile"
    assert frames[-1]["trace"]["state"] == "completed"
    assert await asyncio.to_thread(persisted.flush)
    stored = persisted.get_trace(dropped.trace.trace_id)
    assert stored is not None
    assert stored["trace"] == frames[-1]["trace"]
    root = frames[-1]["span"]
    stored_root = next(
        span for span in stored["spans"] if span["span_id"] == dropped.trace.span_id
    )
    assert stored_root == root
    assert frames[-1]["trace"]["has_errors"] is True
    assert root["end_time_unix_nano"] is not None
    assert root["status"]["code"] == 2
    assert root["status"]["message"] == (
        "Message discarded: no pipeline scheduler for the selected profile."
    )
    assert root["attributes"]["bot.error"] == root["status"]["message"]
    assert root["attributes"]["bot.config_name"] == "Missing profile"
    stored_healthy = persisted.get_trace(healthy.trace.trace_id)
    assert stored_healthy is not None
    assert stored_healthy["trace"]["attributes"]["bot.config_name"] == "Healthy profile"


def test_trace_cleanup_matches_exact_adapter(persisted, capture):
    """Remove a complete trace and its children without SQL wildcard matching."""
    ids = ["bot_%", "BOT_%", "bot_ab", "bot_%-other"]
    traces = []
    for platform_id in ids:
        trace = TraceSpan("message", f"{platform_id}:GroupMessage:room:1")
        trace.record("event_received")
        trace.record("response_sent", message="Reply")
        trace.record("pipeline_end", status="success")
        traces.append(trace)
    for frame in capture:
        assert persisted.append(frame)
    assert persisted.flush()

    assert persisted.clear_history(platform_id="bot_%") == {"removed_traces": 1}
    assert persisted.get_trace(traces[0].trace_id) is None
    assert all(persisted.get_trace(trace.trace_id) for trace in traces[1:])
    with persisted.engine.begin() as connection:
        for table in ("spans", "events"):
            assert (
                connection.scalar(
                    text(
                        f"SELECT COUNT(*) FROM {TRACE_SCHEMA}.{table} "
                        "WHERE trace_id=:trace_id"
                    ),
                    {"trace_id": traces[0].trace_id},
                )
                == 0
            )


def test_database_pages_filters_details_and_restart(persisted, capture):
    traces = []
    for index in range(4):
        trace = TraceSpan("message", "qq:Group:123", "Test", f"Message {index}")
        with trace.context():
            trace.record("event_received")
            trace.record(
                "handler_start",
                plugin="test",
                plugin_display_name="Display Test",
                handler_full_name="test.handler",
            )
            trace.record(
                "handler_end",
                handler_full_name="test.handler",
                status="error" if index == 2 else "success",
            )
            trace.record(
                "response_sent", kind="response", source="plugin:test", message="Reply"
            )
            if index != 3:
                trace.record("pipeline_end", status="success")
        traces.append(trace)
    for frame in capture:
        assert persisted.append(frame)
    assert persisted.flush()
    first = persisted.list_traces(limit=2)
    second = persisted.list_traces(limit=2, cursor=first["cursor"])
    numbered = persisted.list_traces(limit=2, page=2)
    assert numbered["page"] == 2
    assert [item["trace_id"] for item in numbered["traces"]] == [
        item["trace_id"] for item in second["traces"]
    ]
    assert persisted.list_traces(limit=2, page=999)["page"] == 2
    assert persisted.list_traces(limit=2, errors=True, page=999)["page"] == 1
    with pytest.raises(ValueError):
        persisted.list_traces(page=0)
    with pytest.raises(ValueError):
        persisted.list_traces(page=2, cursor=first["cursor"])
    assert first["total"] == 4
    assert len(first["traces"]) == len(second["traces"]) == 2
    assert {item["trace_id"] for item in first["traces"]}.isdisjoint(
        item["trace_id"] for item in second["traces"]
    )
    assert persisted.list_traces(errors=True)["total"] == 1
    assert persisted.list_traces(plugins=True, query="Display Test")["total"] == 4
    assert persisted.list_traces(models=True)["total"] == 0
    detail = persisted.get_trace(traces[0].trace_id)
    assert len(detail["spans"]) == 2
    assert any(
        event["name"] == "response_sent"
        for span in detail["spans"]
        for event in span.get("events", [])
    )
    assert persisted.get_trace("0" * 32) is None
    persisted.close()
    restarted = TraceStore(persisted.database_url, persisted.config)
    try:
        assert restarted.flush()
        detail = restarted.get_trace(traces[3].trace_id)
        assert detail["trace"]["state"] == "interrupted"
        assert detail["trace"]["has_errors"] is True
        assert all(span["end_time_unix_nano"] for span in detail["spans"])
    finally:
        restarted.close()


def test_trace_reads_use_indexed_state_and_flags(persisted, capture):
    """Keep summary and detail consistent with indexed filter columns.

    Args:
        persisted: Isolated trace database.
        capture: In-memory trace frames.
    """
    trace = TraceSpan("message")
    trace.record("event_received")
    trace.record("pipeline_end", status="success")
    nonmatching = []
    for _ in range(3):
        other = TraceSpan("message")
        other.record("event_received")
        other.record("pipeline_end", status="success")
        nonmatching.append(other)

    for frame in capture:
        assert persisted.append(frame)
    assert persisted.flush()

    # Simulate indexed updates without updating the JSON snapshots.
    with persisted.engine.begin() as connection:
        connection.execute(
            text(
                f"UPDATE {TRACE_SCHEMA}.traces SET state='interrupted', "
                "has_errors=1, has_models=1, has_plugins=1 "
                "WHERE trace_id=:trace_id"
            ),
            {"trace_id": trace.trace_id},
        )
        # Each decoy is missing one predicate. Ignoring any filter must fail.
        for other, flags in zip(nonmatching, ((0, 1, 1), (1, 0, 1), (1, 1, 0))):
            connection.execute(
                text(
                    f"UPDATE {TRACE_SCHEMA}.traces SET has_errors=:has_errors, "
                    "has_models=:has_models, has_plugins=:has_plugins "
                    "WHERE trace_id=:trace_id"
                ),
                {
                    "has_errors": flags[0],
                    "has_models": flags[1],
                    "has_plugins": flags[2],
                    "trace_id": other.trace_id,
                },
            )

    assert persisted.list_traces()["total"] == 4
    listing = persisted.list_traces(errors=True, models=True, plugins=True)
    assert listing["total"] == 1
    assert [item["trace_id"] for item in listing["traces"]] == [trace.trace_id]
    summary = listing["traces"][0]
    detail = persisted.get_trace(trace.trace_id)["trace"]
    for result in (summary, detail):
        assert result["state"] == "interrupted"
        assert result["has_errors"] is True
        assert result["has_models"] is True
        assert result["has_plugins"] is True


# Keep node IDs below Windows' PYTEST_CURRENT_TEST environment variable limit.
@pytest.mark.parametrize(
    "prompt",
    ["x" * 8192, "字" * 20000, "x" * 131072],
    ids=["ascii-8k", "unicode-20k", "ascii-128k"],
)
def test_long_prompt_is_preserved_in_spans_events_and_database(
    persisted, capture, prompt
):
    trace = TraceSpan("message")
    with trace.context():
        trace.record("event_received")
        trace.record("agent_start", system_prompt=prompt)
        trace.record("bot_agent_prepare", system_prompt=prompt)
        trace.record("agent_end", status="success")
        trace.record("pipeline_end", status="success")
    assert capture[-1]["trace"]["truncated"] is False
    for frame in capture:
        assert persisted.append(frame)
    assert persisted.flush()
    detail = persisted.get_trace(trace.trace_id)
    agent = next(span for span in detail["spans"] if span["parent_span_id"])
    assert agent["attributes"]["bot.system_prompt"] == prompt
    assert agent["events"][0]["attributes"]["bot.system_prompt"] == prompt
    assert detail["trace"]["truncated"] is False


def test_retention_deletes_whole_traces(persisted, capture):
    trace = TraceSpan("message")
    trace.record("event_received")
    trace.record("response_sent", message="Reply")
    trace.record("pipeline_end", status="success")
    for frame in capture:
        assert persisted.append(frame)
    assert persisted.flush()
    with persisted.engine.begin() as connection:
        connection.execute(
            text(f"UPDATE {TRACE_SCHEMA}.traces SET updated_ns=:cutoff"),
            {"cutoff": time.time_ns() - 8 * 86400 * 10**9},
        )
    persisted._prune()
    with persisted.engine.begin() as connection:
        for table in ("traces", "spans", "events"):
            assert (
                connection.scalar(
                    text(f"SELECT COUNT(*) FROM {TRACE_SCHEMA}.{table}")
                )
                == 0
            )


def test_oversized_queue_records_are_rejected(persisted):
    assert persisted.append({"oversized": "x" * MAX_FRAME_BYTES}) is False
    assert persisted.dropped == 1
    assert persisted._pending_bytes == 0


def test_orphan_cleanup_preserves_live_and_pending_traces(
    persisted, capture, monkeypatch
):
    """Recover dropped completion frames without retaining dead trace objects.

    Args:
        persisted: Isolated trace database.
        capture: Enable recording without production storage or live clients.
        monkeypatch: Pytest patch manager.
    """
    monkeypatch.setattr(trace_module, "get_trace_store", lambda *_: persisted)
    assert persisted.flush()
    live = TraceSpan("live")
    live.record("event_received")
    abandoned = TraceSpan("abandoned")
    abandoned.record("event_received")
    abandoned_id = abandoned.trace_id
    reference = weakref.ref(abandoned)
    del abandoned
    gc.collect()
    assert reference() is None
    assert abandoned_id not in persisted._active_traces
    assert persisted.flush()

    entered, release = threading.Event(), threading.Event()
    original_write = persisted._write

    def held_write(connection, batch):
        """Pause persistence to force a rejected terminal frame."""
        entered.set()
        assert release.wait(5)
        original_write(connection, batch)

    monkeypatch.setattr(persisted, "_write", held_write)
    persisted.queue.maxsize = 1
    lost = TraceSpan("lost completion")
    try:
        lost.record("event_received")
        assert entered.wait(5)
        lost.record("response_sent", message="done")
        lost.record("pipeline_end", status="success")
        assert persisted.dropped == 1
        # Even a finished owner must remain protected until queued frames drain.
        with persisted.engine.begin() as connection:
            persisted._interrupt_inactive(connection)
        assert lost.trace_id in persisted._pending_traces
        assert persisted.get_trace(live.trace_id)["trace"]["state"] == "running"
        release.set()
        assert persisted.flush()
        assert not persisted._pending_traces
        assert lost.trace_id not in persisted._active_traces
        with persisted.engine.begin() as connection:
            persisted._interrupt_inactive(connection)
        detail = persisted.get_trace(lost.trace_id)
        assert detail["trace"]["state"] == "interrupted"
        assert all(span["end_time_unix_nano"] for span in detail["spans"])
        assert persisted.clear_history()["removed_traces"] == 2
        assert persisted.get_trace(live.trace_id)["trace"]["state"] == "running"
    finally:
        release.set()
        live.record("pipeline_end", status="success")
    assert persisted.flush()
    assert persisted.dropped == 1
    assert persisted._pending_bytes == 0


@pytest.mark.parametrize("same_timestamp", [False, True])
def test_stale_updates_do_not_reopen_completed_trace(
    persisted, capture, same_timestamp
):
    trace = TraceSpan("message", message_outline="Literal % _")
    trace.record("event_received")
    trace.record("pipeline_end", status="success")
    for frame in reversed(capture):
        # Wall-clock timestamps can collide on Windows even for distinct updates.
        if same_timestamp:
            frame["time_unix_nano"] = capture[-1]["time_unix_nano"]
            frame["trace"]["updated_time_unix_nano"] = frame["time_unix_nano"]
        assert persisted.append(frame)
    assert persisted.flush()
    detail = persisted.get_trace(trace.trace_id)
    assert detail["trace"]["state"] == "completed"
    assert detail["spans"][0]["end_time_unix_nano"]
    assert persisted.list_traces(query="% _")["total"] == 1
    assert persisted.list_traces(query="other%")["total"] == 0


def test_capacity_prunes_complete_traces_with_cascade(persisted, capture):
    trace = TraceSpan("message")
    trace.record("event_received")
    trace.record("pipeline_end", status="success")
    for index in range(80):
        frame = json.loads(json.dumps(capture[-1]))
        frame["trace"]["trace_id"] = frame["span"]["trace_id"] = f"{index:032x}"
        frame["trace"]["root_span_id"] = frame["span"]["span_id"] = f"{index:016x}"
        frame["trace"]["attributes"]["bot.payload"] = "x" * 340000
        assert persisted.append(frame)
        if index % 16 == 0:
            assert persisted.flush()
    assert persisted.flush()
    persisted.config["trace_db_max_mb"] = 1
    persisted._prune()
    with persisted.engine.begin() as connection:
        count = connection.scalar(
            text(f"SELECT COUNT(*) FROM {TRACE_SCHEMA}.traces")
        )
        assert 0 < count < 80
        assert (
            connection.scalar(text(f"SELECT COUNT(*) FROM {TRACE_SCHEMA}.spans"))
            == count
        )
        assert (
            sum(
                connection.scalar(
                    text(
                        f"SELECT COALESCE(SUM(size_bytes), 0) "
                        f"FROM {TRACE_SCHEMA}.{table}"
                    )
                )
                or 0
                for table in ("traces", "spans", "events")
            )
            < 32 * 1024 * 1024
        )


@pytest.mark.asyncio
async def test_background_broker_delivery_is_bounded_and_wakes_reader():
    broker = LogBroker()
    queue = broker.register()
    try:
        waiting = asyncio.create_task(queue.get())
        await asyncio.to_thread(broker.publish, {"type": "trace", "value": 1})
        assert (await asyncio.wait_for(waiting, 1))["value"] == 1
        thread = threading.Thread(
            target=lambda: [broker.publish({"type": "trace"}) for _ in range(5000)]
        )
        thread.start()
        thread.join()
        assert broker._pending_callbacks[queue] <= queue.maxsize
        await asyncio.sleep(0)
        assert queue.qsize() <= queue.maxsize
        assert not broker.log_cache
    finally:
        broker.unregister(queue)


def test_trace_cleanup_barrier_preserves_later_writes(persisted, capture, monkeypatch):
    """Ensure a cleanup command never deletes writes queued after it."""
    old = TraceSpan("old")
    old.record("event_received")
    old.record("pipeline_end", status="success")
    old_frame = capture[-1]
    new = TraceSpan("new")
    new.record("event_received")
    new.record("pipeline_end", status="success")
    new_frame = capture[-1]
    entered = threading.Event()
    release = threading.Event()
    original_write = persisted._write

    def held_write(connection, batch):
        """Hold the first write while cleanup and another write are queued."""
        if not entered.is_set():
            entered.set()
            assert release.wait(5)
        original_write(connection, batch)

    monkeypatch.setattr(persisted, "_write", held_write)
    results = []
    cleanup = threading.Thread(target=lambda: results.append(persisted.clear_history()))
    try:
        assert persisted.append(old_frame)
        assert entered.wait(5)
        cleanup.start()
        # Inspect the synchronized queue to avoid timing-dependent sleeps.
        with persisted.queue.not_empty:
            assert persisted.queue.not_empty.wait_for(
                lambda: bool(persisted.queue.queue), 5
            )
        assert persisted.append(new_frame)
        release.set()
        cleanup.join(5)
        assert not cleanup.is_alive()
        assert results[0]["removed_traces"] == 1
        assert persisted.flush()
        assert persisted.get_trace(old.trace_id) is None
        assert persisted.get_trace(new.trace_id)["trace"]["state"] == "completed"
    finally:
        release.set()
        if cleanup.ident is not None:
            cleanup.join(5)
