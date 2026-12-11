"""Migrate the legacy ``admins_id`` list into auth platform accounts.

Run once before removing the config key from deployments. Re-running is safe:
auth returns 409 for an existing ``(platform, platform_user_id)`` pair, which is
treated as success. The config key is removed only after every id succeeds.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

import httpx

_CREATE_PATH = "/api/v1/auth/internal/platform-accounts"


def build_payload(admin_id: str, platform: str, actor_id: str) -> dict[str, str]:
    """Build the auth create-account body for one legacy admin id."""
    return {
        "platform": platform,
        "platform_user_id": str(admin_id),
        "role_name": "platform:admin",
        "actor_id": actor_id,
    }


async def create_account(
    payload: dict[str, str], *, auth_url: str, auth_token: str
) -> bool:
    """Create one account; an existing row (409) counts as success."""
    async with httpx.AsyncClient(
        base_url=auth_url.rstrip("/"),
        headers={"Authorization": f"Bearer {auth_token}"},
        timeout=30.0,
    ) as client:
        response = await client.post(_CREATE_PATH, json=payload)
    if response.status_code in (200, 201, 409):
        return True
    response.raise_for_status()
    return True


async def migrate(
    config_path: Path,
    *,
    platform: str,
    auth_url: str,
    auth_token: str,
    actor_id: str,
) -> int:
    """Create accounts for every legacy admin id, then drop the config key."""
    text = await asyncio.to_thread(config_path.read_text, encoding="utf-8")
    data = json.loads(text)
    admins = data.get("admins_id") or []
    if not isinstance(admins, list):
        raise ValueError("admins_id must be a list")

    for admin_id in admins:
        await create_account(
            build_payload(str(admin_id), platform, actor_id),
            auth_url=auth_url,
            auth_token=auth_token,
        )

    if admins:
        data.pop("admins_id", None)
        await asyncio.to_thread(
            config_path.write_text,
            json.dumps(data, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    return len(admins)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--platform", required=True)
    parser.add_argument("--auth-url", required=True)
    parser.add_argument("--auth-token", required=True)
    parser.add_argument("--actor-id", required=True)
    args = parser.parse_args(argv)

    try:
        count = asyncio.run(
            migrate(
                args.config,
                platform=args.platform,
                auth_url=args.auth_url,
                auth_token=args.auth_token,
                actor_id=args.actor_id,
            )
        )
    except Exception as exc:
        print(f"migrate_platform_accounts failed: {exc}", file=sys.stderr)
        return 1
    print(f"migrated {count} platform admins")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
