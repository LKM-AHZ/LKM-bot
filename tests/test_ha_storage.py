"""Guard dialect selection, private-history search and read-only import inventory."""

import importlib.util
import sqlite3
from pathlib import Path

from sqlalchemy.dialects import postgresql, sqlite

from bot.core.db import create_database
from bot.core.db.dialect import conversation_text, upsert
from bot.core.db.po import UmoAlias


def test_dialect_insert_and_maintenance_sql_use_the_selected_backend(tmp_path):
    database = create_database(f"sqlite+aiosqlite:///{tmp_path / 'bot.db'}")
    assert database.engine.dialect.name == "sqlite"
    postgres = create_database("postgresql://user:secret@localhost/lkm_bot")
    assert postgres.engine.dialect.name == "postgresql"
    assert postgres.engine.url.drivername == "postgresql+psycopg"
    for engine, dialect in ((database.engine, sqlite.dialect()), (postgres.engine, postgresql.dialect())):
        statement = upsert(UmoAlias, engine).values(umo="a", creator_sender_id="sender")
        statement = statement.on_conflict_do_update(index_elements=["umo"], set_={"creator_sender_id": statement.excluded.creator_sender_id})
        assert "ON CONFLICT" in str(statement.compile(dialect=dialect))
    query = conversation_text("SELECT 1 FROM conversation_events INDEXED BY ix_context_plugin_live WHERE json_extract(payload,'$.origin')=:origin", postgres.engine)
    assert "INDEXED BY" not in str(query)
    assert "->>'origin'" in str(query)
    assert ":origin" in str(query)


def test_import_inventory_never_creates_or_writes_the_sqlite_source(tmp_path):
    path = tmp_path / "source.db"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE records (id INTEGER PRIMARY KEY, payload TEXT)")
        connection.execute("INSERT INTO records VALUES (1, 'keep')")
    original = path.read_bytes()
    spec = importlib.util.spec_from_file_location("bot_pg_import", Path(__file__).parents[1] / "scripts/migrate_sqlite_to_pg.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    first = module.source_report(path)
    assert first == module.source_report(path)
    assert first[0]["rows"] == 1
    assert path.read_bytes() == original
