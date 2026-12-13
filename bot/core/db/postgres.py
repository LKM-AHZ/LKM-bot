"""PostgreSQL backend with serialized, versioned schema initialization."""

import asyncio
import os
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.engine import make_url

from bot.core.db import BaseDatabase
from bot.core.db.dialect import SCHEMA_LOCK
from bot.core.db.repository import RepositoryDatabase


class PostgreSQLDatabase(RepositoryDatabase):
    """Reuse the application repository methods with PostgreSQL SQL primitives."""

    def __init__(self, url: str) -> None:
        parsed = make_url(url)
        if parsed.drivername not in {"postgresql", "postgresql+psycopg"}:
            raise ValueError("PostgreSQL requires the psycopg driver")
        self.DATABASE_URL = parsed.set(drivername="postgresql+psycopg").render_as_string(hide_password=False)
        self.inited = False
        self._initialize_lock = asyncio.Lock()
        BaseDatabase.__init__(self)

    async def _initialize_schema(self) -> None:
        from alembic import command
        from alembic.config import Config

        def upgrade(connection):
            config = Config()
            config.set_main_option("script_location", str(Path(__file__).parent / "pg_migrations"))
            config.attributes["connection"] = connection
            command.upgrade(config, "head")

        async with self.engine.begin() as connection:
            await connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": SCHEMA_LOCK})
            from bot.core.db.dialect import CONVERSATION_WRITE_LOCK

            # Do not start serving while an offline import owns the cutover lock.
            await connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": CONVERSATION_WRITE_LOCK})
            if os.environ.get("LKM_BOT_MIGRATE_ON_START", "true").lower() in {"1", "true"}:
                await connection.run_sync(upgrade)
            else:
                from alembic.script import ScriptDirectory

                config = Config()
                config.set_main_option("script_location", str(Path(__file__).parent / "pg_migrations"))
                expected = ScriptDirectory.from_config(config).get_current_head()
                actual = (await connection.execute(text("SELECT version_num FROM alembic_version"))).scalars().all()
                if actual != [expected]:
                    raise RuntimeError("Bot schema is not at the image's migration head")
        self.inited = True

    def get_preference_sync(self, scope, scope_id, key):
        """Read preferences through a dedicated synchronous PostgreSQL pool.

        Args:
            scope: Preference namespace.
            scope_id: Namespace owner.
            key: Preference identity.

        Returns:
            Decoded value or None when absent.
        """
        from bot.core.db.sync_store import shared_state_connection

        with shared_state_connection(self.DATABASE_URL) as connection:
            row = connection.execute("SELECT value FROM preferences WHERE scope=? AND scope_id=? AND key=?", (scope, scope_id, key)).fetchone()
            return row["value"] if row else None

    def get_preferences_sync(self, scope, scope_id=None, key=None):
        """Read a preference range from shared storage.

        Args:
            scope: Preference namespace.
            scope_id: Optional namespace owner.
            key: Optional preference identity.

        Returns:
            Preference model values from the current shared snapshot.
        """
        from bot.core.db.po import Preference
        from bot.core.db.sync_store import shared_state_connection

        query = "SELECT * FROM preferences WHERE scope=?"
        parameters = [scope]
        if scope_id is not None:
            query += " AND scope_id=?"
            parameters.append(scope_id)
        if key is not None:
            query += " AND key=?"
            parameters.append(key)
        with shared_state_connection(self.DATABASE_URL) as connection:
            return [Preference.model_validate(dict(row)) for row in connection.execute(query, parameters).fetchall()]
