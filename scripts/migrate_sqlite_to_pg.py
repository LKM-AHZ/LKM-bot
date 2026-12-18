"""Import frozen, read-only bot SQLite stores into PostgreSQL without overwrites."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any


def canonical(value: Any) -> str:
    """Encode values consistently for source and destination reconciliation.

    Args:
        value: A row, scalar, decoded JSON value, or timestamp.

    Returns:
        A stable JSON representation suitable for checksums.
    """
    def normalize(item):
        if isinstance(item, (datetime, date)):
            return item.isoformat()
        if isinstance(item, bytes):
            return {"bytes": item.hex()}
        if isinstance(item, dict):
            return {key: normalize(value) for key, value in item.items()}
        if isinstance(item, (tuple, list)):
            return [normalize(value) for value in item]
        return item

    return json.dumps(normalize(value), sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def read_only(path: Path) -> sqlite3.Connection:
    """Read a stable snapshot without creating or modifying the SQLite source.

    Args:
        path: An existing database from a stopped bot deployment.

    Returns:
        A connection in a read transaction; close it to release the snapshot.
    """
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
    connection.execute("BEGIN")
    return connection


def inventory(connection):
    """Describe source tables, excluding SQLite internals and derived FTS data.

    Args:
        connection: Read-only source snapshot.

    Returns:
        Ordered application table names.
    """
    return [row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' AND name NOT LIKE 'documents_fts%' ORDER BY name"
    )]


def source_report(path: Path) -> list[dict]:
    """Calculate source counts and raw checksums without connecting to PostgreSQL.

    Args:
        path: Frozen SQLite file.

    Returns:
        Table inventory for a dry run.
    """
    report = []
    with closing(read_only(path)) as source:
        for table in inventory(source):
            quoted = '"' + table.replace('"', '""') + '"'
            info = source.execute(f"PRAGMA table_info({quoted})").fetchall()
            keys = [row[1] for row in sorted(info, key=lambda row: row[5]) if row[5]]
            if not keys:
                keys = [row[1] for row in info]
            order = ",".join('"' + key.replace('"', '""') + '"' for key in keys)
            digest, count = hashlib.sha256(), 0
            for row in source.execute(f"SELECT * FROM {quoted} ORDER BY {order}"):
                digest.update((canonical(dict(row)) + "\n").encode())
                count += 1
            report.append({"table": table, "rows": count, "sha256": digest.hexdigest(), "checksum_format": "raw-sqlite-v1"})
    return report


def normalize_row(row, table):
    """Decode SQLite's serialized values using the destination column types.

    Args:
        row: Source row mapping.
        table: Reflected destination table.

    Returns:
        Typed column values; unknown source columns cause an explicit failure.
    """
    from sqlalchemy import JSON, Boolean, DateTime

    unknown = set(row) - set(table.c.keys())
    if unknown:
        raise ValueError(f"Unexpected source columns in {table.name}: {sorted(unknown)}")
    result = dict(row)
    for column in table.columns:
        value = result.get(column.name)
        if value is None:
            continue
        if isinstance(column.type, JSON) and isinstance(value, str):
            result[column.name] = json.loads(value)
        elif isinstance(column.type, Boolean):
            if value not in (0, 1, False, True):
                raise ValueError(f"Invalid boolean in {table.name}.{column.name}")
            result[column.name] = bool(value)
        elif isinstance(column.type, DateTime) and isinstance(value, str):
            parsed = datetime.fromisoformat(value)
            if not column.type.timezone and parsed.tzinfo is not None:
                parsed = parsed.astimezone(UTC).replace(tzinfo=None)
            result[column.name] = parsed
    return result


async def import_file(path: Path, engine, *, batch_size: int, schema: str | None = None):
    """Copy batches without changing conflicting rows, then reconcile each row.

    Args:
        path: Frozen SQLite source.
        engine: Initialized destination engine.
        batch_size: Maximum rows committed together.
        schema: Vector collection schema, or None for public application tables.

    Returns:
        Per-table normalized source and destination checksums.

    Raises:
        ValueError: If data conflicts, a table is missing, or counts differ.
    """
    from sqlalchemy import Integer, MetaData, and_, func, select, text
    from sqlalchemy.dialects.postgresql import insert

    metadata = MetaData(schema=schema)
    async with engine.begin() as connection:
        await connection.execute(text("""CREATE TABLE IF NOT EXISTS public.bot_import_progress (
            source TEXT NOT NULL,table_name TEXT NOT NULL,imported_rows BIGINT NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),PRIMARY KEY(source,table_name))"""))
        await connection.run_sync(lambda sync: metadata.reflect(sync, schema=schema))
    report = []
    source_key = await asyncio.to_thread(lambda: hashlib.sha256(str(path.resolve()).encode()).hexdigest())
    with closing(read_only(path)) as source:
        for name in inventory(source):
            quoted = '"' + name.replace('"', '""') + '"'
            table = metadata.tables.get(f"{schema}.{name}" if schema else name)
            if table is None:
                count = source.execute(f"SELECT count(*) FROM {quoted}").fetchone()[0]
                if count:
                    raise ValueError(f"Source table {name} has no destination; upgrade SQLite to the current event schema before freezing it")
                continue
            keys = list(table.primary_key.columns)
            if not keys:
                raise ValueError(f"Source table {name} has no stable primary key")
            order = ",".join('"' + col.name.replace('"', '""') + '"' for col in keys)
            cursor = source.execute(f"SELECT * FROM {quoted} ORDER BY {order}")
            source_digest, target_digest, count = hashlib.sha256(), hashlib.sha256(), 0
            while batch := cursor.fetchmany(batch_size):
                async with engine.begin() as connection:
                    for raw in batch:
                        values = normalize_row(dict(raw), table)
                        await connection.execute(insert(table).values(**values).on_conflict_do_nothing())
                        stored = (await connection.execute(select(table).where(and_(*(key == values[key.name] for key in keys))))).mappings().one()
                        actual = {key: stored[key] for key in values}
                        expected = canonical(values)
                        observed = canonical(actual)
                        if expected != observed:
                            raise ValueError(f"Conflicting data in {name}; destination rows were not overwritten")
                        source_digest.update((expected + "\n").encode())
                        target_digest.update((observed + "\n").encode())
                        count += 1
                    await connection.execute(text("""INSERT INTO public.bot_import_progress(source,table_name,imported_rows)
                        VALUES (:source,:table,:count) ON CONFLICT(source,table_name)
                        DO UPDATE SET imported_rows=excluded.imported_rows,updated_at=now()"""),
                        {"source": source_key, "table": (schema or "public")+"."+name, "count": count})
            async with engine.begin() as connection:
                target_count = await connection.scalar(select(func.count()).select_from(table))
                if target_count != count and name != "button_callbacks":
                    raise ValueError(f"Row-count mismatch in {name}: source={count}, destination={target_count}; keep both runtimes stopped")
                for key in keys:
                    if isinstance(key.type, Integer) and key.autoincrement is not False and len(keys) == 1:
                        relation = (schema or "public") + "." + name
                        sequence = await connection.scalar(text("SELECT pg_get_serial_sequence(:table,:column)"), {"table": relation, "column": key.name})
                        if sequence:
                            highest = await connection.scalar(select(func.max(key)))
                            await connection.execute(text("SELECT setval(CAST(:sequence AS regclass),:value,:called)"), {"sequence": sequence, "value": max(1, highest or 1), "called": highest is not None})
            report.append({"table": name, "rows": count, "destination_total_rows": target_count, "source_sha256": source_digest.hexdigest(), "destination_sha256": target_digest.hexdigest(), "checksum_format": "typed-json-v1"})
    return report


async def migrate(args):
    """Initialize and import while holding an exclusive cutover lock.

    Args:
        args: Parsed CLI arguments.

    Returns:
        Reconciliation reports for all selected stores.
    """
    from sqlalchemy import text

    if not args.database_url or not args.database_url.startswith("postgresql"):
        raise ValueError("--database-url must select PostgreSQL")
    # bot.core reads this at import time; set it before the first bot import.
    os.environ.setdefault("LKM_BOT_DATABASE_URL", args.database_url)
    from bot.core.db import create_database
    from bot.core.db.dialect import CONVERSATION_WRITE_LOCK
    from bot.core.db.schema import register_models

    register_models()
    database = create_database(args.database_url)
    await database.initialize()
    try:
        async with database.engine.connect() as guard:
            await guard.execute(text("SELECT pg_advisory_lock(:key)"), {"key": CONVERSATION_WRITE_LOCK})
            await guard.commit()
            try:
                async with database.engine.begin() as conn:
                    await conn.execute(text("""CREATE TABLE IF NOT EXISTS bot_import_progress (
                        source TEXT NOT NULL,table_name TEXT NOT NULL,imported_rows BIGINT NOT NULL,
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),PRIMARY KEY(source,table_name))"""))
                files = [args.sqlite_path]
                callbacks = args.button_callback_path or args.sqlite_path.with_name(args.sqlite_path.stem+"_button_callbacks.db")
                if callbacks.exists():
                    files.append(callbacks)
                knowledge = args.knowledge_base_path or args.sqlite_path.parent / "knowledge_base" / "kb.db"
                if knowledge.exists():
                    files.append(knowledge)
                reports = {str(path): await import_file(path, database.engine, batch_size=args.batch_size) for path in files}
                # Collection documents are namespaced by their stable data-relative path.
                data_path = args.sqlite_path.parent.resolve()
                for path in sorted(data_path.rglob("*.db")):
                    if path in files or "logs" in path.relative_to(data_path).parts:
                        continue
                    with closing(read_only(path)) as source:
                        if "documents" not in inventory(source):
                            continue
                    from bot.core.db.vec_db.faiss_impl.document_storage import (
                        BaseDocModel,
                    )

                    relative = path.resolve().relative_to(data_path).as_posix()
                    schema = "bot_vec_" + hashlib.sha256(relative.encode()).hexdigest()[:24]
                    async with database.engine.begin() as conn:
                        await conn.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{schema}"'))
                        translated = await conn.execution_options(schema_translate_map={None: schema})
                        await translated.run_sync(BaseDocModel.metadata.create_all)
                    reports[str(path)] = await import_file(path, database.engine, batch_size=args.batch_size, schema=schema)
                return reports
            finally:
                # Never return an advisory-locked connection to the pool.
                try:
                    await guard.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": CONVERSATION_WRITE_LOCK})
                    await guard.commit()
                except BaseException:
                    await guard.invalidate()
                    raise
    finally:
        await database.engine.dispose()


def main():
    """Import only when explicitly invoked; dry-run never writes either database."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sqlite-path", type=Path, required=True)
    parser.add_argument("--database-url")
    parser.add_argument("--knowledge-base-path", type=Path)
    parser.add_argument("--button-callback-path", type=Path)
    parser.add_argument("--batch-size", type=int, default=250)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.batch_size < 1 or args.batch_size > 10000:
        parser.error("--batch-size must be between 1 and 10000")
    if args.dry_run:
        paths = [args.sqlite_path]
        callbacks = args.button_callback_path or args.sqlite_path.with_name(args.sqlite_path.stem+"_button_callbacks.db")
        knowledge = args.knowledge_base_path or args.sqlite_path.parent / "knowledge_base" / "kb.db"
        paths += [path for path in (knowledge, callbacks) if path.exists()]
        for path in sorted(args.sqlite_path.parent.rglob("*.db")):
            if path in paths or "logs" in path.relative_to(args.sqlite_path.parent).parts:
                continue
            with closing(read_only(path)) as source:
                if "documents" in inventory(source):
                    paths.append(path)
        print(json.dumps({str(path): source_report(path) for path in paths}, indent=2))
    else:
        try:
            reports = asyncio.run(migrate(args))
        except Exception as exc:
            # Database driver exceptions may include connection URLs or row values.
            raise SystemExit(f"Migration stopped ({type(exc).__name__}); source unchanged. Resolve the conflict before resuming.") from None
        print(json.dumps(reports, indent=2))


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    main()
