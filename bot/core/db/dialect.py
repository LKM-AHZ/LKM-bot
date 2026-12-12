"""SQL primitives shared by the SQLite and PostgreSQL stores."""

import re

from sqlalchemy import Boolean, Float, Integer, String, cast, func, literal, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

CONVERSATION_WRITE_LOCK = 0x4C4B4D424F540002
SCHEMA_LOCK = 0x4C4B4D424F540001


def upsert(model, bind):
    """Build an insert supporting the current database's conflict clauses.

    Args:
        model: SQLModel model or table.
        bind: Engine, connection, or session selecting the SQL dialect.

    Returns:
        A dialect-specific insert statement.
    """
    dialect = bind.get_bind().dialect if hasattr(bind, "get_bind") else bind.dialect
    return (pg_insert if dialect.name == "postgresql" else sqlite_insert)(model)


async def begin_write(session):
    """Serialize conversation mutations across replicas until transaction end.

    Args:
        session: Session whose transaction owns the write lock.
    """
    if session.get_bind().dialect.name == "postgresql":
        await session.execute(
            text("SELECT pg_advisory_xact_lock(:key)"),
            {"key": CONVERSATION_WRITE_LOCK},
        )
    else:
        await session.execute(text("BEGIN IMMEDIATE"))


def json_value(value, path, bind):
    """Extract a typed scalar from a JSON column for the current dialect.

    Args:
        value: JSON expression.
        path: Literal dotted JSON path.
        bind: Engine or session selecting the dialect.

    Returns:
        A SQL scalar with consistent numeric and boolean comparisons.
    """
    dialect = bind.get_bind().dialect if hasattr(bind, "get_bind") else bind.dialect
    if dialect.name != "postgresql":
        return func.json_extract(value, path)
    result = cast(value, JSONB)
    for key in path.removeprefix("$.").split("."):
        result = result[key]
    result = result.astext
    if path.endswith(("._no_save", ".include_in_context")):
        return cast(result, Boolean)
    if path.endswith(".ts"):
        return cast(result, Float)
    return result


def json_items(value, bind, *, path=None, integers=False):
    """Expand an array into portable key/value rows.

    Args:
        value: JSON column or encoded JSON array.
        bind: Engine or session selecting the dialect.
        path: Optional top-level array field.
        integers: Decode an array of integer identities instead of JSON objects.

    Returns:
        A table-valued alias with key and value columns.
    """
    dialect = bind.get_bind().dialect if hasattr(bind, "get_bind") else bind.dialect
    if dialect.name != "postgresql":
        return (
            func.json_each(value, path).table_valued("key", "value")
            if path
            else func.json_each(value).table_valued("key", "value")
        )
    array = cast(literal(value, String) if isinstance(value, str) else value, JSONB)
    if path:
        array = array[path.removeprefix("$.")]
        return (
            func.jsonb_array_elements(array)
            .table_valued("value", with_ordinality="key")
            .render_derived()
        )
    rows = (
        func.jsonb_array_elements_text(array)
        .table_valued("value", with_ordinality="key")
        .render_derived()
    )
    from sqlalchemy import select

    scalar = cast(rows.c.value, Integer if integers else String)
    return select(rows.c.key, scalar.label("value")).subquery()


def conversation_text(sql, bind):
    """Compile the legacy conversation maintenance SQL for its actual dialect.

    Only static repository SQL is accepted. SQLite query-plan hints and scalar
    JSON paths have direct PostgreSQL equivalents; values remain bound parameters.

    Args:
        sql: Static maintenance SQL with literal scalar JSON paths.
        bind: Engine or session selecting the dialect.

    Returns:
        A bound-parameter capable SQL text statement.
    """
    dialect = bind.get_bind().dialect if hasattr(bind, "get_bind") else bind.dialect
    if dialect.name == "postgresql":
        sql = re.sub(r" INDEXED BY [a-zA-Z_][a-zA-Z_0-9]*", "", sql)
        sql = re.sub(r"=\+([a-zA-Z_][a-zA-Z_0-9.]+)", r"=\1", sql)
        sql = re.sub(
            r"json_extract\(([^,()]+),\s*'\$\.([a-zA-Z_][a-zA-Z_0-9]*)'\)",
            lambda match: f"(CAST({match[1]} AS jsonb)->>'{match[2]}')",
            sql,
        )
    return text(sql)
