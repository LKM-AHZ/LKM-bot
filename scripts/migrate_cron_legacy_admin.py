"""Mark pre-upgrade dashboard cron jobs with ``legacy_admin``.

Dashboard-created jobs used to run as admin without storing a creator. New
jobs store ``creator_user_id``; old rows without it are marked here so the
cron manager keeps their previous admin semantics until an admin re-saves them.
Idempotent.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path


def migrate(db_path: Path) -> int:
    """Return the number of cron jobs marked ``legacy_admin``."""
    connection = sqlite3.connect(db_path)
    try:
        rows = connection.execute("SELECT job_id, payload FROM cron_jobs").fetchall()
        changed = 0
        for job_id, raw in rows:
            try:
                payload = json.loads(raw or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(payload, dict):
                continue
            if (
                payload.get("origin") != "api"
                or payload.get("creator_user_id")
                or payload.get("legacy_admin")
            ):
                continue
            payload["legacy_admin"] = True
            connection.execute(
                "UPDATE cron_jobs SET payload = ? WHERE job_id = ?",
                (json.dumps(payload, ensure_ascii=False), job_id),
            )
            changed += 1
        connection.commit()
        return changed
    finally:
        connection.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        changed = migrate(args.db)
    except Exception as exc:
        print(f"migrate_cron_legacy_admin failed: {exc}", file=sys.stderr)
        return 1
    print(f"marked {changed} legacy cron jobs")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
