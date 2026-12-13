"""Offline memory maintenance: stats, search, import, export and self-check.

The script talks to the PostgreSQL database configured by
``LKM_BOT_DATABASE_URL`` (or ``--database-url``).

Examples:
    python scripts/life/memory_tool.py stats
    python scripts/life/memory_tool.py search --q 迁移 --umo aiocqhttp:GroupMessage:1
    python scripts/life/memory_tool.py import --path mai_memory/ \
        --umo aiocqhttp:GroupMessage:1 --apply
    python scripts/life/memory_tool.py selfcheck
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from bot.core.db import create_database  # noqa: E402
from bot.life.memory.importer import MemoryImporter  # noqa: E402
from bot.life.memory.store import MemoryStore  # noqa: E402


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--database-url",
        default=os.environ.get("LKM_BOT_DATABASE_URL", ""),
        help="PostgreSQL URL (defaults to LKM_BOT_DATABASE_URL)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("stats", help="Print memory counters")

    search = sub.add_parser("search", help="Search one session's memory")
    search.add_argument("--umo", required=True)
    search.add_argument("--q", required=True)
    search.add_argument(
        "--mode",
        default="hybrid",
        choices=["search", "time", "hybrid", "episode", "aggregate"],
    )
    search.add_argument("--limit", type=int, default=5)

    importer = sub.add_parser("import", help="Import a MaiBot memory export")
    importer.add_argument("--path", required=True)
    importer.add_argument("--umo", required=True)
    importer.add_argument("--kind", default="summary")
    importer.add_argument(
        "--apply",
        action="store_true",
        help="Write the rows; without it the import is a dry run",
    )

    exporter = sub.add_parser("export", help="Export memories to JSON")
    exporter.add_argument("--umo", default=None)
    exporter.add_argument("--out", default="data/life/memory/export.json")

    sub.add_parser("selfcheck", help="Validate the memory tables")
    return parser.parse_args()


async def _open_store(database_url: str, retention_days: int = 0) -> tuple:
    database = create_database(database_url)
    await database.initialize()
    store = MemoryStore(database, retention_days=retention_days)
    await store.ensure_schema()
    return database, store


async def _run(args: argparse.Namespace) -> int:
    if not args.database_url:
        print(
            "LKM_BOT_DATABASE_URL (or --database-url) is required",
            file=sys.stderr,
        )
        return 1

    database, store = await _open_store(args.database_url)
    try:
        if args.command == "stats":
            print(json.dumps(await store.stats(), ensure_ascii=False, indent=2))
            return 0

        if args.command == "search":
            hits = await store.search(
                args.umo, query=args.q, mode=args.mode, limit=args.limit
            )
            payload = [
                {
                    "kind": hit.get("kind"),
                    "content": hit.get("content"),
                    "score": hit.get("score"),
                    "ts": hit.get("ts"),
                }
                for hit in hits
            ]
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0

        if args.command == "import":
            result = await MemoryImporter(store).import_path(
                args.path,
                session_key=args.umo,
                default_kind=args.kind,
                dry_run=not args.apply,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            if not args.apply:
                print("dry run: pass --apply to write the rows", file=sys.stderr)
            return 0 if result["errors"] == 0 else 1

        if args.command == "export":
            rows = await store.export(args.umo)
            out = Path(args.out)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(  # noqa: ASYNC240  # one-off export write
                json.dumps(rows, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            print(f"exported {len(rows)} memories to {out}")
            return 0

        stats = await store.stats()
        problems: list[str] = []
        if stats["total"] and not stats["embedded"]:
            problems.append("memories exist but none is vectorized")
        if stats["total"] and stats["latest_ts"] is None:
            problems.append("memories exist but the newest timestamp is missing")
        report = {"stats": stats, "problems": problems}
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if not problems else 2
    finally:
        await database.engine.dispose()


def main() -> int:
    """Run the CLI.

    Returns:
        Process exit code.
    """
    return asyncio.run(_run(_parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
