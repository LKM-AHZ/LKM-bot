"""PostgreSQL SQL primitives shared by the stores."""

from sqlalchemy import Boolean, Float, Integer, String, cast, func, literal, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert

CONVERSATION_WRITE_LOCK = 0x4C4B4D424F540002
SCHEMA_LOCK = 0x4C4B4D424F540001


def upsert(model):
    """Build a PostgreSQL insert supporting ``ON CONFLICT`` clauses.

    Args:
        model: SQLModel model or table.

    Returns:
        A PostgreSQL insert statement.
    """
    return pg_insert(model)


async def begin_write(session):
    """Serialize conversation mutations across replicas until transaction end.

    Args:
        session: Session whose transaction owns the write lock.
    """
    await session.execute(
        text("SELECT pg_advisory_xact_lock(:key)"),
        {"key": CONVERSATION_WRITE_LOCK},
    )


def json_value(value, path):
    """Extract a typed scalar from a JSON column.

    Args:
        value: JSON expression.
        path: Literal dotted JSON path.

    Returns:
        A SQL scalar with consistent numeric and boolean comparisons.
    """
    result = cast(value, JSONB)
    for key in path.removeprefix("$.").split("."):
        result = result[key]
    result = result.astext
    if path.endswith(("._no_save", ".include_in_context")):
        return cast(result, Boolean)
    if path.endswith(".ts"):
        return cast(result, Float)
    return result


def json_items(value, *, path=None, integers=False):
    """Expand a JSON array into key/value rows.

    Args:
        value: JSON column or encoded JSON array.
        path: Optional top-level array field.
        integers: Decode an array of integer identities instead of JSON objects.

    Returns:
        A table-valued alias with key and value columns.
    """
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
