"""Apply PostgreSQL bot migrations using the same lock as application startup."""

import asyncio
import os

from bot.core.config.default import DATABASE_URL
from bot.core.db import create_database


async def main():
    """Initialize the configured database and close its connection pool."""
    os.environ["LKM_BOT_MIGRATE_ON_START"] = "true"
    database = create_database(DATABASE_URL)
    if database.engine.dialect.name != "postgresql":
        raise ValueError("Bot migration jobs require a PostgreSQL database")
    try:
        await database.initialize()
    finally:
        await database.engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
