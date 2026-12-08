"""Static panel serving when an operator mounts an explicit build."""

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from bot.core.dashboard_assets import resolve_dashboard_dist
from bot.dashboard.api.static_files import router


@pytest.mark.asyncio
async def test_explicit_panel_serves_entry_and_assets(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "bot.core.dashboard_assets.get_bot_data_path", lambda: str(tmp_path / "data")
    )
    dist = tmp_path / "panel"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text('<script src="/bot/assets/app.js"></script>')
    (dist / "assets" / "app.js").write_text("console.log('panel');")
    assert resolve_dashboard_dist() is None
    assert resolve_dashboard_dist(dist) == dist.absolute()

    app = FastAPI()
    app.state.dashboard_static_folder = str(dist)
    app.include_router(router)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        entry = await client.get("/")
        assert entry.status_code == 200
        assert "/bot/assets/app.js" in entry.text
        assert (await client.get("/assets/app.js")).status_code == 200
        assert (await client.get("/api/absent")).status_code == 404
