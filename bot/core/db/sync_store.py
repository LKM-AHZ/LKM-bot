"""Synchronous storage used from rendering threads and interactive actions."""

from contextlib import contextmanager
from functools import lru_cache

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url


@lru_cache(maxsize=4)
def sync_engine(url):
    """Get a bounded shared connection pool for synchronous state operations.

    Args:
        url: PostgreSQL URL using psycopg.

    Returns:
        A synchronous SQLAlchemy engine.
    """
    return create_engine(make_url(url).set(drivername="postgresql+psycopg"), pool_pre_ping=True, pool_size=3, max_overflow=2, connect_args={"connect_timeout": 5})


class StateConnection:
    """Execute existing static state queries with named parameters on PostgreSQL."""

    def __init__(self, connection):
        self.connection = connection

    def execute(self, statement, parameters=()):
        """Execute a state query and return dictionary-addressable result rows.

        Args:
            statement: Static SQL with positional or named placeholders.
            parameters: Tuple or dictionary of bound values.

        Returns:
            A mapping result, preserving fetchone semantics.
        """
        if statement == "BEGIN IMMEDIATE":
            self.connection.execute(text("SELECT pg_advisory_xact_lock(5497563461952942083)"))
            return None
        if not isinstance(parameters, dict):
            pieces = statement.split("?")
            if len(pieces) != len(parameters) + 1:
                raise ValueError("Incorrect state query parameter count")
            statement = "".join(part + (f":p{i}" if i < len(parameters) else "") for i, part in enumerate(pieces))
            parameters = {f"p{i}": value for i, value in enumerate(parameters)}
        return self.connection.execute(text(statement), parameters).mappings()


@contextmanager
def shared_state_connection(url):
    """Open and commit a short shared state transaction.

    Args:
        url: PostgreSQL database URL.

    Yields:
        A state query connection, rolled back on errors.
    """
    with sync_engine(url).begin() as connection:
        yield StateConnection(connection)
