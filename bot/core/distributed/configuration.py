"""Refresh runtime configuration from shared files without restarting the panel."""

import asyncio
import copy
import hashlib
import json
import os
import time
from pathlib import Path


async def watch_configuration(lifecycle):
    """Reload changed profiles, adapters, providers and plugin code on each pod.

    Args:
        lifecycle: Fully initialized bot lifecycle with shared data storage.
    """
    from bot.core import logger
    from bot.core.utils.bot_path import get_bot_data_path

    fingerprints = {}
    plugin_fingerprint = None
    next_cleanup = 0.0
    while True:
        try:
            manager = lifecycle.bot_config_mgr
            metadata = await manager._load_abconf_mapping()
            if manager.abconf_data != metadata:
                manager.abconf_data = metadata
                manager._load_all_configs()
            await lifecycle.umop_config_router.initialize()
            for identity, current in tuple(manager.confs.items()):
                path = Path(current.config_path)
                encoded = await asyncio.to_thread(path.read_bytes)
                digest = hashlib.sha256(encoded).hexdigest()
                # Compare file content to the in-memory config as well: local API
                # writes may already have refreshed this process before the watcher.
                loaded = json.loads(encoded.decode("utf-8-sig"))
                old = copy.deepcopy(dict(current))
                if os.environ.get("LKM_BOT_DASHBOARD_JWT_SECRET") and "dashboard" in loaded:
                    loaded["dashboard"]["jwt_secret"] = os.environ["LKM_BOT_DASHBOARD_JWT_SECRET"]
                if loaded == old:
                    fingerprints[identity] = digest
                    continue
                if fingerprints.get(identity) == digest:
                    continue
                old_platforms = {item["id"]: item for item in old.get("platform", [])}
                new_platforms = {item["id"]: item for item in loaded.get("platform", [])}
                object.__setattr__(current, "_shared_config_digest", digest)
                current.clear()
                current.update(loaded)
                if identity == "default":
                    platforms = lifecycle.platform_manager
                    platforms.platforms_config = current["platform"]
                    platforms.settings = current["platform_settings"]
                    for platform_id in old_platforms.keys()-new_platforms.keys():
                        await platforms.terminate_platform(platform_id)
                    for platform_id, config in new_platforms.items():
                        if old_platforms.get(platform_id) != config:
                            await platforms.reload(config)
                    old_providers = {item["id"]: item for item in old.get("provider", [])}
                    new_providers = {item["id"]: item for item in loaded.get("provider", [])}
                    for provider_id in old_providers.keys()-new_providers.keys():
                        await lifecycle.provider_manager.terminate_provider(provider_id)
                    for provider_id, config in new_providers.items():
                        if old_providers.get(provider_id) != config:
                            await lifecycle.provider_manager.reload(config)
                await lifecycle.reload_pipeline_scheduler(identity)
                fingerprints[identity] = digest
            def plugin_digest():
                digest = hashlib.sha256()
                directory = Path(get_bot_data_path()) / "plugins"
                for path in sorted(directory.rglob("*")):
                    if path.is_file() and path.suffix in {".py", ".yaml", ".json"} and "__pycache__" not in path.parts:
                        digest.update(path.relative_to(directory).as_posix().encode())
                        digest.update(path.read_bytes())
                return digest.hexdigest()
            current_plugins = await asyncio.to_thread(plugin_digest)
            if plugin_fingerprint is not None and current_plugins != plugin_fingerprint:
                await lifecycle.plugin_manager.reload()
            plugin_fingerprint = current_plugins
            if lifecycle.db.engine.dialect.name == "postgresql" and time.monotonic() >= next_cleanup:
                from sqlalchemy import text

                async with lifecycle.db.engine.begin() as connection:
                    await connection.execute(text("DELETE FROM bot_execution_claims WHERE ctid IN (SELECT ctid FROM bot_execution_claims WHERE expires_at<now() LIMIT 1000)"))
                    await connection.execute(text("DELETE FROM button_callbacks WHERE token IN (SELECT token FROM button_callbacks WHERE (payload::jsonb->>'e')::double precision < extract(epoch FROM now())-86400 LIMIT 1000)"))
                next_cleanup = time.monotonic()+300
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Shared bot configuration refresh failed")
        await asyncio.sleep(5)
