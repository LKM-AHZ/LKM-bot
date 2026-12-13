"""Guard the SQLite import path used to move legacy deployments to PostgreSQL."""

import importlib.util
import sqlite3
from pathlib import Path


def test_import_inventory_never_creates_or_writes_the_sqlite_source(tmp_path):
    """The one-off importer opens the legacy store read-only."""
    path = tmp_path / "source.db"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE records (id INTEGER PRIMARY KEY, payload TEXT)")
        connection.execute("INSERT INTO records VALUES (1, 'keep')")
    original = path.read_bytes()
    spec = importlib.util.spec_from_file_location(
        "bot_pg_import", Path(__file__).parents[1] / "scripts/migrate_sqlite_to_pg.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    first = module.source_report(path)
    assert first == module.source_report(path)
    assert first[0]["rows"] == 1
    assert path.read_bytes() == original
