"""API icindeki tarayici sure siniri ve kopmus istemci denetimi."""
import asyncio
import subprocess
import sys
from types import SimpleNamespace

import pytest

from src.engine import fetcher
from src.lib import reaper
from src.schemas.scrape import ScrapeRequest


def _fake_browser() -> subprocess.Popen:
    # Isaretler gercek Chromium komut satiriyla ayni; surec yalniz uyur.
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)", "chrome", "/ms-playwright/fake"]
    )


def test_old_browser_is_killed_and_young_one_survives():
    proc = _fake_browser()
    try:
        reaper.reap_orphan_browsers(3600, drain_children=False)
        assert proc.poll() is None
        reaper.reap_orphan_browsers(0, drain_children=False)
        assert proc.wait(timeout=5) == -9
    finally:
        proc.kill()


async def test_periodic_sweep_does_not_steal_child_exit_status():
    task = asyncio.create_task(reaper.reap_periodically(3600, 0))
    try:
        for _ in range(5):
            child = await asyncio.create_subprocess_exec(sys.executable, "-c", "raise SystemExit(7)")
            assert await asyncio.wait_for(child.wait(), 10) == 7
    finally:
        task.cancel()


async def test_periodic_sweep_survives_an_error(monkeypatch):
    calls = []

    def sweep(*_args, **_kwargs):
        calls.append(1)
        raise RuntimeError("boom")

    monkeypatch.setattr(reaper, "reap_orphan_browsers", sweep)
    task = asyncio.create_task(reaper.reap_periodically(1, 0))
    await asyncio.sleep(0.2)
    task.cancel()
    assert len(calls) > 1


@pytest.mark.parametrize("abandoned", [True, False])
async def test_abandoned_request_never_starts_a_browser(monkeypatch, abandoned):
    started = []
    monkeypatch.setattr(fetcher, "_fetch_sync", lambda request: started.append(request) or "ok")
    request = ScrapeRequest.model_validate({"url": "https://example.com", "mode": "stealthy"})

    async def is_abandoned() -> bool:
        return abandoned

    if abandoned:
        with pytest.raises(fetcher.ClientDisconnectedError):
            await fetcher.fetch_page(request, is_abandoned)
        assert started == []
    else:
        assert await fetcher.fetch_page(request, is_abandoned) == "ok"
        assert len(started) == 1


async def test_api_starts_and_stops_the_sweep(monkeypatch):
    from src import main

    seen = SimpleNamespace(args=None, cancelled=False)

    async def fake(max_age, interval):
        seen.args = (max_age, interval)
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            seen.cancelled = True
            raise

    monkeypatch.setattr(main, "reap_periodically", fake)
    async with main.lifespan(main.app):
        await asyncio.sleep(0)
    assert seen.args == (240, 30)
    assert seen.cancelled
