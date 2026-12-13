"""Bounded trace history stored in the shared PostgreSQL database."""

from __future__ import annotations

import atexit
import json
import logging
import socket
import threading
import time
from collections.abc import Mapping
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeoutError
from dataclasses import dataclass
from queue import Empty, Full, Queue
from typing import Any
from weakref import WeakValueDictionary

from sqlalchemy import text

from bot.core.db.sync_store import sync_engine

logger = logging.getLogger("bot")
QUEUE_BYTES = 128 * 1024 * 1024
MAX_FRAME_BYTES = 2 * 1024 * 1024

TRACE_SCHEMA = "bot_trace"
TRACE_STORE_LOCK = 0x4C4B4D424F540003
# Running traces from another replica are interrupted only after this silence.
STALE_RUNNING_NS = 24 * 3600 * 10**9

#: Idempotent schema statements; the Alembic revision imports the same tuple.
TRACE_SCHEMA_DDL: tuple[str, ...] = (
    f"CREATE SCHEMA IF NOT EXISTS {TRACE_SCHEMA}",
    f"CREATE TABLE IF NOT EXISTS {TRACE_SCHEMA}.trace_meta(version INTEGER NOT NULL)",
    f"INSERT INTO {TRACE_SCHEMA}.trace_meta SELECT 1 "
    f"WHERE NOT EXISTS (SELECT 1 FROM {TRACE_SCHEMA}.trace_meta)",
    f"""CREATE TABLE IF NOT EXISTS {TRACE_SCHEMA}.traces(
        trace_id TEXT PRIMARY KEY, start_ns BIGINT NOT NULL,
        updated_ns BIGINT NOT NULL, state TEXT NOT NULL,
        has_errors INTEGER NOT NULL, has_models INTEGER NOT NULL,
        has_plugins INTEGER NOT NULL, search TEXT NOT NULL,
        data JSONB NOT NULL, size_bytes INTEGER NOT NULL,
        root_span_id TEXT NOT NULL, instance_id TEXT NOT NULL)""",
    f"CREATE INDEX IF NOT EXISTS traces_time ON {TRACE_SCHEMA}.traces(start_ns DESC, trace_id DESC)",
    f"CREATE INDEX IF NOT EXISTS traces_errors ON {TRACE_SCHEMA}.traces(has_errors, start_ns DESC)",
    f"CREATE INDEX IF NOT EXISTS traces_models ON {TRACE_SCHEMA}.traces(has_models, start_ns DESC)",
    f"CREATE INDEX IF NOT EXISTS traces_plugins ON {TRACE_SCHEMA}.traces(has_plugins, start_ns DESC)",
    f"CREATE INDEX IF NOT EXISTS traces_instance ON {TRACE_SCHEMA}.traces(instance_id, state)",
    f"""CREATE TABLE IF NOT EXISTS {TRACE_SCHEMA}.spans(
        span_id TEXT PRIMARY KEY,
        trace_id TEXT NOT NULL REFERENCES {TRACE_SCHEMA}.traces(trace_id) ON DELETE CASCADE,
        parent_span_id TEXT, data JSONB NOT NULL, size_bytes INTEGER NOT NULL)""",
    f"CREATE INDEX IF NOT EXISTS spans_trace ON {TRACE_SCHEMA}.spans(trace_id)",
    f"""CREATE TABLE IF NOT EXISTS {TRACE_SCHEMA}.events(
        event_id TEXT PRIMARY KEY,
        trace_id TEXT NOT NULL REFERENCES {TRACE_SCHEMA}.traces(trace_id) ON DELETE CASCADE,
        span_id TEXT NOT NULL, time_ns BIGINT NOT NULL,
        data JSONB NOT NULL, size_bytes INTEGER NOT NULL)""",
    f"CREATE INDEX IF NOT EXISTS events_trace ON {TRACE_SCHEMA}.events(trace_id, time_ns)",
)


def _decoded(value: Any) -> dict:
    """Return a JSON column value as a dict."""
    if isinstance(value, (str, bytes, bytearray)):
        return json.loads(value)
    return dict(value or {})


@dataclass
class _HistoryCleanup:
    future: Future
    platform_id: str | None


class TraceStore:
    """Store span updates and events using one bounded background writer."""

    def __init__(self, database_url: str, config: Mapping[str, Any]) -> None:
        self.database_url = database_url
        self.config = config
        self.engine = sync_engine(database_url)
        # Host-scoped so a restart closes its own abandoned traces while
        # replicas on other hosts stay untouched.
        self.instance_id = socket.gethostname()
        self.queue: Queue = Queue()
        self._lock = threading.Lock()
        self._pending_bytes = 0
        self._pending_traces: dict[str, int] = {}
        self._active_traces: WeakValueDictionary[str, Any] = WeakValueDictionary()
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._failed = False
        self.dropped = 0
        self.last_error: str | None = None
        self._last_warning = 0.0
        self._thread = threading.Thread(
            target=self._run, name="trace-pg", daemon=True
        )
        self._thread.start()

    def append(self, payload: dict, *, owner: Any = None) -> bool:
        """Queue an immutable snapshot without blocking message processing.

        Args:
            payload: A trace summary with an optional span update or event.
            owner: Live trace object, held weakly until execution finishes.

        Returns:
            Whether the bounded queue accepted the snapshot.
        """
        encoded = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        )
        size = len(encoded.encode())
        trace_id = payload.get("trace", {}).get("trace_id")
        with self._lock:
            if owner is not None:
                if owner._finished:
                    self._active_traces.pop(trace_id, None)
                else:
                    self._active_traces[trace_id] = owner
            if (
                self._stop.is_set()
                or self._failed
                or size > MAX_FRAME_BYTES
                or self._pending_bytes + size > QUEUE_BYTES
            ):
                accepted = False
            else:
                try:
                    self.queue.put_nowait((encoded, size))
                    self._pending_bytes += size
                    self._pending_traces[trace_id] = (
                        self._pending_traces.get(trace_id, 0) + 1
                    )
                    accepted = True
                except Full:
                    accepted = False
            if not accepted:
                self.dropped += 1
        if not accepted and time.monotonic() - self._last_warning > 30:
            self._last_warning = time.monotonic()
            logger.warning(
                "Trace persistence rejected a record: queue/capacity unavailable (dropped=%s).",
                self.dropped,
            )
        return accepted

    def flush(self, timeout: float = 5) -> bool:
        """Wait for accepted snapshots to commit.

        Args:
            timeout: Maximum seconds to wait.

        Returns:
            Whether the barrier committed without a storage error.
        """
        if self._failed or self._stop.is_set():
            return False
        done = threading.Event()
        try:
            self.queue.put((done, 0), timeout=timeout)
        except Full:
            return False
        return done.wait(timeout) and self.last_error is None

    def close(self) -> None:
        """Drain the writer and release it."""
        self._stop.set()
        self._thread.join(timeout=5)
        if self._thread.is_alive():
            logger.error(
                "Trace database writer did not finish within the shutdown deadline."
            )

    def clear_history(self, *, platform_id: str | None = None) -> dict:
        """Clear finished history using the same queue as trace writes.

        Running traces are retained so their later updates remain complete.

        Args:
            platform_id: Restrict cleanup to this exact adapter instance, or
                clear all finished traces when omitted.

        Returns:
            The number of removed message traces.

        Raises:
            RuntimeError: If the writer is unavailable or cleanup times out.
        """
        if not self._ready.wait(5) or self._failed or self._stop.is_set():
            raise RuntimeError(self.last_error or "Trace writer is unavailable.")
        result = Future()
        try:
            self.queue.put((_HistoryCleanup(result, platform_id), 0), timeout=5)
        except Full as exc:
            raise RuntimeError("Trace cleanup queue is full.") from exc
        try:
            return result.result(timeout=15)
        except FutureTimeoutError as exc:
            result.cancel()
            raise RuntimeError(
                "Trace cleanup timed out; check storage status."
            ) from exc

    def _interrupt_inactive(self, connection) -> None:
        """Close orphaned records without interrupting live or queued traces.

        Args:
            connection: Writer-owned transaction.
        """
        with self._lock:
            protected = set(self._pending_traces)
            protected.update(
                trace_id
                for trace_id, owner in self._active_traces.items()
                if not owner._finished
            )
        stale_before = time.time_ns() - STALE_RUNNING_NS
        params = {
            "instance": self.instance_id,
            "stale": stale_before,
            "protected": list(protected),
        }
        guard = (
            "state='running' AND (instance_id=:instance OR updated_ns < :stale)"
        )
        if protected:
            guard += " AND trace_id <> ALL(:protected)"
        connection.execute(
            text(
                f"""UPDATE {TRACE_SCHEMA}.traces SET state='interrupted', has_errors=1,
                data = data || jsonb_build_object('state','interrupted',
                    'has_errors', true, 'end_time_unix_nano', updated_ns::text)
                WHERE {guard}"""
            ),
            params,
        )
        connection.execute(
            text(
                f"""UPDATE {TRACE_SCHEMA}.spans SET data = data || jsonb_build_object(
                    'end_time_unix_nano',
                    (SELECT t.updated_ns::text FROM {TRACE_SCHEMA}.traces t
                     WHERE t.trace_id = spans.trace_id),
                    'status', jsonb_build_object(
                        'code', 2,
                        'message', 'Execution ended before persistence completed'))
                WHERE trace_id IN (SELECT trace_id FROM {TRACE_SCHEMA}.traces
                                   WHERE state='interrupted')
                  AND (data->>'end_time_unix_nano') IS NULL"""
            )
        )

    def _prune(self, force: bool = False) -> None:
        """Evict complete traces as units under one retry lock.

        Args:
            force: Whether to free additional space after a write failure.
        """
        with self.engine.begin() as connection:
            locked = connection.scalar(
                text("SELECT pg_try_advisory_xact_lock(:key)"),
                {"key": TRACE_STORE_LOCK},
            )
            if not locked:
                return
            self._interrupt_inactive(connection)
            max_mb = self.config.get("trace_db_max_mb", 80)
            max_mb = (
                max(32, max_mb)
                if isinstance(max_mb, int) and not isinstance(max_mb, bool) and max_mb > 0
                else 80
            )
            days = self.config.get("trace_retention_days", 7)
            days = (
                days
                if isinstance(days, int) and not isinstance(days, bool) and days > 0
                else 7
            )
            connection.execute(
                text(
                    f"DELETE FROM {TRACE_SCHEMA}.traces "
                    "WHERE state != 'running' AND updated_ns < :cutoff"
                ),
                {"cutoff": time.time_ns() - days * 86400 * 10**9},
            )
            budget = max_mb * 1024 * 1024
            logical = self._logical_bytes(connection)
            if force or logical > budget * 0.75:
                target = max(0, logical - max(budget // 4, logical - int(budget * 0.6)))
                while logical > target:
                    oldest = connection.execute(
                        text(
                            f"SELECT trace_id FROM {TRACE_SCHEMA}.traces "
                            "WHERE state != 'running' ORDER BY start_ns, trace_id LIMIT 32"
                        )
                    ).scalars().all()
                    if not oldest:
                        break
                    connection.execute(
                        text(
                            f"DELETE FROM {TRACE_SCHEMA}.traces "
                            "WHERE trace_id = ANY(:ids)"
                        ),
                        {"ids": oldest},
                    )
                    logical = self._logical_bytes(connection)

    def storage_bytes(self) -> int:
        """Return the logical size of all trace rows."""
        with self.engine.begin() as connection:
            return self._logical_bytes(connection)

    def _logical_bytes(self, connection) -> int:
        return sum(
            int(
                connection.scalar(
                    text(f"SELECT COALESCE(SUM(size_bytes), 0) FROM {TRACE_SCHEMA}.{table}")
                )
                or 0
            )
            for table in ("traces", "spans", "events")
        )

    def _write(self, connection, batch: list[dict]) -> None:
        """Upsert bounded snapshots in one transaction.

        Args:
            connection: Writer-owned transaction.
            batch: Snapshots to persist atomically.
        """
        for payload in batch:
            summary = payload["trace"]
            trace_id = summary["trace_id"]
            data = json.dumps(summary, ensure_ascii=False, separators=(",", ":"))
            attrs = summary["attributes"]
            search = " ".join(
                str(attrs.get("bot." + key, ""))
                for key in ("umo", "sender_name", "message_outline", "plugins")
            )
            connection.execute(
                text(
                    f"""INSERT INTO {TRACE_SCHEMA}.traces(
                        trace_id, start_ns, updated_ns, state, has_errors,
                        has_models, has_plugins, search, data, size_bytes,
                        root_span_id, instance_id)
                    VALUES (:trace_id, :start_ns, :updated_ns, :state, :has_errors,
                        :has_models, :has_plugins, :search, CAST(:data AS jsonb),
                        :size_bytes, :root_span_id, :instance_id)
                    ON CONFLICT(trace_id) DO UPDATE SET
                        updated_ns=excluded.updated_ns, state=excluded.state,
                        has_errors=GREATEST(traces.has_errors, excluded.has_errors),
                        has_models=GREATEST(traces.has_models, excluded.has_models),
                        has_plugins=GREATEST(traces.has_plugins, excluded.has_plugins),
                        search=excluded.search, data=excluded.data,
                        size_bytes=excluded.size_bytes,
                        instance_id=excluded.instance_id
                    WHERE excluded.updated_ns >= traces.updated_ns
                        AND (traces.state = 'running' OR excluded.state != 'running')"""
                ),
                {
                    "trace_id": trace_id,
                    "start_ns": int(summary["start_time_unix_nano"]),
                    "updated_ns": int(payload["time_unix_nano"]),
                    "state": summary["state"],
                    "has_errors": int(bool(summary["has_errors"])),
                    "has_models": int(bool(summary["has_models"])),
                    "has_plugins": int(bool(summary["has_plugins"])),
                    "search": search,
                    "data": data,
                    "size_bytes": len(data.encode()),
                    "root_span_id": summary["root_span_id"],
                    "instance_id": self.instance_id,
                },
            )
            if "span" in payload:
                span = payload["span"]
                data = json.dumps(span, ensure_ascii=False, separators=(",", ":"))
                connection.execute(
                    text(
                        f"""INSERT INTO {TRACE_SCHEMA}.spans
                        (span_id, trace_id, parent_span_id, data, size_bytes)
                        VALUES (:span_id, :trace_id, :parent_span_id,
                            CAST(:data AS jsonb), :size_bytes)
                        ON CONFLICT(span_id) DO UPDATE SET
                            data=excluded.data, size_bytes=excluded.size_bytes
                        WHERE (spans.data->>'end_time_unix_nano') IS NULL
                            OR (excluded.data->>'end_time_unix_nano') IS NOT NULL"""
                    ),
                    {
                        "span_id": span["span_id"],
                        "trace_id": trace_id,
                        "parent_span_id": span["parent_span_id"],
                        "data": data,
                        "size_bytes": len(data.encode()),
                    },
                )
            if "event" in payload:
                event = payload["event"]
                data = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
                connection.execute(
                    text(
                        f"""INSERT INTO {TRACE_SCHEMA}.events
                        (event_id, trace_id, span_id, time_ns, data, size_bytes)
                        VALUES (:event_id, :trace_id, :span_id, :time_ns,
                            CAST(:data AS jsonb), :size_bytes)
                        ON CONFLICT(event_id) DO NOTHING"""
                    ),
                    {
                        "event_id": event["event_id"],
                        "trace_id": trace_id,
                        "span_id": event["span_id"],
                        "time_ns": int(event["time_unix_nano"]),
                        "data": data,
                        "size_bytes": len(data.encode()),
                    },
                )

    def _run(self) -> None:
        """Own the database connection, batch writes, and bounded retention."""
        try:
            with self.engine.begin() as connection:
                for statement in TRACE_SCHEMA_DDL:
                    connection.execute(text(statement))
                version = connection.scalar(
                    text(f"SELECT version FROM {TRACE_SCHEMA}.trace_meta")
                )
                if version != 1:
                    raise ValueError("Unsupported trace database schema version.")
                self._interrupt_inactive(connection)
            self._prune()
            self._ready.set()
            last_prune = time.monotonic()
            while not self._stop.is_set() or not self.queue.empty():
                try:
                    first = self.queue.get(timeout=0.1)
                except Empty:
                    if time.monotonic() - last_prune >= 60:
                        self._prune()
                        last_prune = time.monotonic()
                    continue
                items = [first]
                for _ in range(31):
                    # Cleanup is a barrier: never batch later writes before it.
                    if isinstance(items[-1][0], _HistoryCleanup):
                        break
                    try:
                        items.append(self.queue.get_nowait())
                    except Empty:
                        break
                batch = [json.loads(item) for item, _ in items if isinstance(item, str)]
                written = False
                try:
                    with self.engine.begin() as connection:
                        self._write(connection, batch)
                    written = True
                    # All frames in this batch have committed. Later queued frames
                    # still protect their trace from orphan reconciliation.
                    with self._lock:
                        for payload in batch:
                            trace_id = payload["trace"]["trace_id"]
                            self._pending_traces[trace_id] -= 1
                            if not self._pending_traces[trace_id]:
                                del self._pending_traces[trace_id]
                    if batch:
                        self.last_error = None
                    if time.monotonic() - last_prune >= 10:
                        self._prune()
                        last_prune = time.monotonic()
                    command = items[-1][0]
                    if (
                        isinstance(command, _HistoryCleanup)
                        and command.future.set_running_or_notify_cancel()
                    ):
                        with self.engine.begin() as connection:
                            self._interrupt_inactive(connection)
                            query = (
                                f"DELETE FROM {TRACE_SCHEMA}.traces "
                                "WHERE state != 'running'"
                            )
                            parameters: dict[str, Any] = {}
                            if command.platform_id is not None:
                                prefix = command.platform_id + ":"
                                query += (
                                    " AND left(data->'attributes'->>'bot.umo', :length)"
                                    " = :prefix"
                                )
                                parameters = {
                                    "length": len(prefix),
                                    "prefix": prefix,
                                }
                            result = connection.execute(text(query), parameters)
                            removed = int(result.rowcount or 0)
                        self.last_error = None
                        command.future.set_result({"removed_traces": removed})
                except Exception as exc:
                    self.last_error = str(exc)
                    self.dropped += len(batch) if not written else 0
                    if not written:
                        with self._lock:
                            for payload in batch:
                                trace_id = payload["trace"]["trace_id"]
                                self._pending_traces[trace_id] -= 1
                                if not self._pending_traces[trace_id]:
                                    del self._pending_traces[trace_id]
                    logger.error("Trace database write failed: %s", exc)
                    for item, _ in items:
                        if isinstance(item, _HistoryCleanup) and not item.future.done():
                            item.future.set_exception(exc)
                finally:
                    for item, size in items:
                        with self._lock:
                            self._pending_bytes -= size
                        if isinstance(item, threading.Event):
                            item.set()
                        self.queue.task_done()
        except Exception as exc:
            self._failed = True
            self.last_error = str(exc)
            logger.error("Trace database initialization failed: %s", exc)
            while True:
                try:
                    item, size = self.queue.get_nowait()
                except Empty:
                    break
                with self._lock:
                    self._pending_bytes -= size
                    self.dropped += int(size > 0)
                    if isinstance(item, str):
                        trace_id = json.loads(item)["trace"]["trace_id"]
                        self._pending_traces[trace_id] -= 1
                        if not self._pending_traces[trace_id]:
                            del self._pending_traces[trace_id]
                if isinstance(item, threading.Event):
                    item.set()
                elif isinstance(item, _HistoryCleanup) and not item.future.done():
                    item.future.set_exception(RuntimeError(self.last_error))
                self.queue.task_done()
        finally:
            self._ready.set()

    def list_traces(
        self,
        *,
        limit: int = 50,
        page: int = 1,
        cursor: str | None = None,
        query: str = "",
        errors: bool = False,
        models: bool = False,
        plugins: bool = False,
        start_time: int | None = None,
        end_time: int | None = None,
    ) -> dict:
        """Read one numbered or keyset page, never all stored span bodies.

        Args:
            limit: Maximum summaries, capped at 100.
            page: One-based page number; mutually exclusive with a cursor.
            cursor: Previous page's timestamp and trace ID.
            query: Message, session, sender, or plugin search.
            errors: Require an error.
            models: Require an Agent call.
            plugins: Require a plugin call.
            start_time: Inclusive minimum trace start time, in Unix seconds.
            end_time: Inclusive maximum trace start time, in Unix seconds.

        Returns:
            Summaries, filtered count, next cursor, and storage health.

        Raises:
            RuntimeError: If initialization failed.
            ValueError: If the page or cursor is invalid.
        """
        if not self._ready.wait(5) or self._failed:
            raise RuntimeError(self.last_error or "Trace database is not ready.")
        limit = min(100, max(1, limit))
        if page < 1 or (cursor and page != 1):
            raise ValueError("Invalid trace page.")
        conditions, params = [], {}
        if start_time is not None:
            conditions.append("start_ns >= :start_ns")
            params["start_ns"] = start_time * 1_000_000_000
        if end_time is not None:
            conditions.append("start_ns <= :end_ns")
            params["end_ns"] = end_time * 1_000_000_000
        for key, enabled in (
            ("has_errors", errors),
            ("has_models", models),
            ("has_plugins", plugins),
        ):
            if enabled:
                conditions.append(key + "=1")
        if query:
            conditions.append("search LIKE :query ESCAPE '\\'")
            params["query"] = (
                "%"
                + query[:256]
                .replace("\\", "\\\\")
                .replace("%", "\\%")
                .replace("_", "\\_")
                + "%"
            )
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        with self.engine.begin() as connection:
            total = int(
                connection.scalar(
                    text(f"SELECT COUNT(*) FROM {TRACE_SCHEMA}.traces" + where),
                    params,
                )
                or 0
            )
            page = min(page, max(1, (total + limit - 1) // limit))
            if cursor:
                stamp, trace_id = cursor.split(":", 1)
                if len(trace_id) != 32 or any(
                    c not in "0123456789abcdef" for c in trace_id
                ):
                    raise ValueError("Invalid trace cursor.")
                conditions.append(
                    "(start_ns < :stamp OR (start_ns = :stamp AND trace_id < :trace_id))"
                )
                params.update(
                    stamp=int(stamp), trace_id=trace_id, limit=limit + 1,
                    offset=(page - 1) * limit,
                )
            else:
                params.update(limit=limit + 1, offset=(page - 1) * limit)
            where = " WHERE " + " AND ".join(conditions) if conditions else ""
            rows = connection.execute(
                text(
                    f"SELECT data, state, has_errors, has_models, has_plugins, "
                    f"start_ns, trace_id FROM {TRACE_SCHEMA}.traces"
                    + where
                    + " ORDER BY start_ns DESC, trace_id DESC "
                    "LIMIT :limit OFFSET :offset"
                ),
                params,
            ).all()
            summaries = []
            for data, state, has_errors, has_models, has_plugins, *_ in rows[:limit]:
                summary = _decoded(data)
                # The indexed columns are authoritative for filtering and display.
                summary.update(
                    state=state,
                    has_errors=bool(has_errors),
                    has_models=bool(has_models),
                    has_plugins=bool(has_plugins),
                )
                summaries.append(summary)
            # Older summaries predate command flags; derive only those flags
            # from this page's indexed spans without loading full trace detail.
            legacy = {
                summary["trace_id"]: summary
                for summary in summaries
                if "has_commands" not in summary
            }
            if legacy:
                for trace_id, data in connection.execute(
                    text(
                        f"SELECT trace_id, data FROM {TRACE_SCHEMA}.spans "
                        "WHERE trace_id = ANY(:ids)"
                    ),
                    {"ids": list(legacy)},
                ):
                    if (
                        _decoded(data)
                        .get("attributes", {})
                        .get("bot.handler_category")
                        == "command"
                    ):
                        legacy[trace_id]["has_commands"] = True
                for summary in legacy.values():
                    summary.setdefault("has_commands", False)
        return {
            "traces": summaries,
            "total": total,
            "page": page,
            "cursor": f"{rows[limit - 1][5]}:{rows[limit - 1][6]}"
            if len(rows) > limit
            else None,
            "storage": {"dropped": self.dropped, "error": self.last_error},
        }

    def get_trace(self, trace_id: str) -> dict | None:
        """Read one bounded trace and its spans/events.

        Args:
            trace_id: ID of the requested trace.

        Returns:
            Complete detail, or None when evicted or absent.

        Raises:
            RuntimeError: If storage initialization failed.
        """
        if not self._ready.wait(5) or self._failed:
            raise RuntimeError(self.last_error or "Trace database is not ready.")
        with self.engine.begin() as connection:
            row = connection.execute(
                text(
                    f"SELECT data, state, has_errors, has_models, has_plugins "
                    f"FROM {TRACE_SCHEMA}.traces WHERE trace_id=:trace_id"
                ),
                {"trace_id": trace_id},
            ).first()
            if not row:
                return None
            spans = [
                _decoded(item[0])
                for item in connection.execute(
                    text(
                        f"SELECT data FROM {TRACE_SCHEMA}.spans "
                        "WHERE trace_id=:trace_id LIMIT 128"
                    ),
                    {"trace_id": trace_id},
                )
            ]
            events = [
                _decoded(item[0])
                for item in connection.execute(
                    text(
                        f"SELECT data FROM {TRACE_SCHEMA}.events "
                        "WHERE trace_id=:trace_id ORDER BY time_ns, event_id LIMIT 256"
                    ),
                    {"trace_id": trace_id},
                )
            ]
            by_id = {span["span_id"]: span for span in spans}
            for event in events:
                owner = by_id.get(event["span_id"])
                if owner is not None:
                    owner.setdefault("events", []).append(event)
            summary = _decoded(row[0])
            summary.update(
                state=row[1],
                has_errors=bool(row[2]),
                has_models=bool(row[3]),
                has_plugins=bool(row[4]),
            )
            return {"trace": summary, "spans": spans}


_store: TraceStore | None = None
_store_lock = threading.Lock()


def get_trace_store(config: Mapping[str, Any] | None = None) -> TraceStore:
    """Get the process-wide dedicated writer.

    Args:
        config: Global configuration, or None to resolve it lazily.

    Returns:
        The shared trace store.
    """
    global _store
    with _store_lock:
        if _store is None:
            if config is None:
                from bot.core import bot_config

                config = bot_config
            from bot.core.config.default import DATABASE_URL

            _store = TraceStore(DATABASE_URL, config)
            atexit.register(_store.close)
        return _store


def close_trace_store() -> None:
    """Flush an initialized trace store without creating a new one."""
    if _store is not None:
        _store.close()
