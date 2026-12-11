"""Legacy dashboard cron jobs get the admin compatibility flag."""

import json
import sqlite3

from scripts import migrate_cron_legacy_admin as migrate


def _db(tmp_path):
    path = tmp_path / "bot.db"
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE cron_jobs (job_id TEXT PRIMARY KEY, payload TEXT)")
    connection.executemany(
        "INSERT INTO cron_jobs (job_id, payload) VALUES (?, ?)",
        [
            (
                "legacy",
                json.dumps({"origin": "api", "session": "qq:GroupMessage:1"}),
            ),
            (
                "new",
                json.dumps({"origin": "api", "creator_user_id": "uid"}),
            ),
            (
                "tool",
                json.dumps({"origin": "tool", "sender_id": "alice"}),
            ),
        ],
    )
    connection.commit()
    connection.close()
    return path


def test_marks_only_creatorless_api_jobs(tmp_path):
    path = _db(tmp_path)

    assert migrate.migrate(path) == 1
    assert migrate.migrate(path) == 0

    connection = sqlite3.connect(path)
    payloads = {
        job_id: json.loads(payload)
        for job_id, payload in connection.execute(
            "SELECT job_id, payload FROM cron_jobs"
        )
    }
    connection.close()
    assert payloads["legacy"]["legacy_admin"] is True
    assert "legacy_admin" not in payloads["new"]
    assert "legacy_admin" not in payloads["tool"]
