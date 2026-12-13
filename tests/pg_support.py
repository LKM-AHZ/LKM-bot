"""PostgreSQL fixtures and helpers for the bot test suite.

A schema-bearing template database is built once per pytest worker process;
every test that needs a database clones it with ``CREATE DATABASE ...
TEMPLATE`` (tens of milliseconds) and the clone is dropped when the test ends.
The admin connection must be able to CREATE/DROP DATABASE.
"""

from __future__ import annotations

import asyncio
import os
import threading
from typing import Any

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

_admin_url: str | None = None
_template: str | None = None
_counter = 0
_lock = threading.Lock()
_clones: dict[str, Any] = {}
_admin_engine = None


def configure(admin_url: str | None) -> None:
    """Point the helpers at a PostgreSQL admin URL (or None to disable)."""
    global _admin_url
    _admin_url = admin_url or None


def available() -> bool:
    """Return whether database-backed tests can run in this process."""
    return _admin_url is not None


def _engine():
    global _admin_engine
    if _admin_engine is None:
        assert _admin_url is not None
        _admin_engine = create_engine(
            make_url(_admin_url).set(drivername="postgresql+psycopg"),
            isolation_level="AUTOCOMMIT",
            pool_pre_ping=True,
            connect_args={"connect_timeout": 5},
        )
    return _admin_engine


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def url_for(database: str) -> str:
    """Return the psycopg URL pointing at one test database."""
    assert _admin_url is not None
    return (
        make_url(_admin_url)
        .set(drivername="postgresql+psycopg", database=database)
        .render_as_string(hide_password=False)
    )


def database_name(db: Any) -> str:
    """Return the database name behind a ``PostgreSQLDatabase`` instance."""
    return str(make_url(db.DATABASE_URL).database)


async def _initialize(url: str) -> None:
    from bot.core.db.postgres import PostgreSQLDatabase

    db = PostgreSQLDatabase(url)
    try:
        await db.initialize()
    finally:
        await db.engine.dispose()


def ensure_template() -> str:
    """Create (once per process) the schema-bearing template database."""
    global _template
    if _template is not None:
        return _template
    with _lock:
        if _template is not None:
            return _template
        name = f"lkm_bot_tmpl_{os.getpid()}"
        with _engine().connect() as connection:
            connection.execute(text(f"DROP DATABASE IF EXISTS {_quoted(name)} WITH (FORCE)"))
            connection.execute(text(f"CREATE DATABASE {_quoted(name)} TEMPLATE template0"))
        asyncio.run(_initialize(url_for(name)))
        # A template must reject connections before it can be cloned while
        # other pooled connections are still around.
        with _engine().connect() as connection:
            connection.execute(
                text(f"ALTER DATABASE {_quoted(name)} ALLOW_CONNECTIONS false")
            )
        _template = name
    return name


def make_test_database() -> Any:
    """Clone a fresh PostgreSQL database for one test.

    Skips the test when no PostgreSQL server is available, so pure-logic
    suites still run on machines without a database.
    """
    if not available():
        import pytest

        pytest.skip(
            "PostgreSQL test database unavailable; set LKM_BOT_TEST_DATABASE_URL "
            "or LKM_TEST_PG_AUTOSTART=1"
        )
    return clone_database()


def clone_database() -> Any:
    """Clone the template and return an uninitialized database handle."""
    global _counter
    template = ensure_template()
    with _lock:
        _counter += 1
        name = f"lkm_bot_{os.getpid()}_{_counter}"
    with _engine().connect() as connection:
        connection.execute(text(f"DROP DATABASE IF EXISTS {_quoted(name)} WITH (FORCE)"))
        connection.execute(
            text(f"CREATE DATABASE {_quoted(name)} TEMPLATE {_quoted(template)}")
        )
    from bot.core.db.postgres import PostgreSQLDatabase

    db = PostgreSQLDatabase(url_for(name))
    _clones[name] = db
    return db


def drop_database(name: str) -> None:
    """Dispose the handle (if tracked) and drop one test database."""
    db = _clones.pop(name, None)
    if db is not None:
        db.engine.sync_engine.dispose()
    if _admin_url is None:
        return
    try:
        with _engine().connect() as connection:
            connection.execute(
                text(f"DROP DATABASE IF EXISTS {_quoted(name)} WITH (FORCE)")
            )
    except Exception:  # pragma: no cover - admin connection already gone
        pass


def snapshot() -> set[str]:
    """Return the set of databases created so far in this process."""
    return set(_clones)


def drop_since(before: set[str]) -> None:
    """Drop every clone created after ``before`` was taken."""
    for name in set(_clones) - before:
        drop_database(name)


def shutdown() -> None:
    """Drop all clones and the template, and clear cached sync engines."""
    global _template, _admin_engine
    for name in list(_clones):
        drop_database(name)
    if _template is not None and _admin_url is not None:
        try:
            with _engine().connect() as connection:
                connection.execute(
                    text(f"DROP DATABASE IF EXISTS {_quoted(_template)} WITH (FORCE)")
                )
        except Exception:  # pragma: no cover
            pass
    _template = None
    if _admin_engine is not None:
        _admin_engine.dispose()
        _admin_engine = None
    try:
        from bot.core.db.sync_store import sync_engine

        sync_engine.cache_clear()
    except Exception:  # pragma: no cover
        pass
