"""Moonraker reader concurrency against the HTTP status and health routes."""

import asyncio
import time
from copy import deepcopy
from threading import Event, get_ident
from unittest.mock import Mock

import httpx
import pytest

from backend.app.models.printer import Printer
from backend.app.services.printer_manager import printer_manager, read_all_printer_statuses, read_printer_status
from backend.app.services.printer_providers.moonraker import MoonrakerPrinterClient
from backend.tests.unit.services.test_moonraker_provider import _moonraker_status_with_snapmaker_u1


def setup_provider(monkeypatch):
    provider = MoonrakerPrinterClient("http://u1.invalid", printer_model="Snapmaker U1")
    provider.state.connected = True
    report = _moonraker_status_with_snapmaker_u1()
    report["print_task_config"]["filament_spool_id"] = [42, 0, 0, 0]
    monkeypatch.setattr(provider, "_query_objects", lambda _: deepcopy(report))
    monkeypatch.setattr(provider, "_available_objects", lambda: [])
    monkeypatch.setattr(provider, "_query_u1_cavity_light", lambda: None)
    monkeypatch.setattr(printer_manager, "_clients", {1: provider})
    return provider


def block_inventory(monkeypatch, provider):
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = Event()
    calls = []

    def inventory(path, body):
        calls.append((get_ident(), path, body))
        loop.call_soon_threadsafe(entered.set)
        if not release.wait(3):
            raise AssertionError("slow request was never released")
        return {"id": 42, "remaining_weight": 25.6, "initial_weight": 1000}

    monkeypatch.setattr(provider, "_post", inventory)
    return entered, release, calls


@pytest.mark.asyncio
async def test_slow_u1_inventory_keeps_http_health_responsive_and_shares_refresh(async_client, db_session, monkeypatch):
    db_session.add(
        Printer(
            id=1,
            name="Test U1",
            serial_number="ASYNCU1",
            ip_address="localhost",
            access_code="test",
            provider="klipper",
            model="Snapmaker U1",
        )
    )
    await db_session.commit()
    provider = setup_provider(monkeypatch)
    entered, release, calls = block_inventory(monkeypatch, provider)
    loop_thread = get_ident()
    callback_threads = []
    provider.on_state_change = lambda _: callback_threads.append(get_ident())
    original_state = provider.state
    first = asyncio.create_task(async_client.get("/api/v1/printers/1/status"))
    follower = None
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        assert not first.done()
        assert provider.state is original_state
        assert "ams" not in original_state.raw_data
        health = await asyncio.wait_for(async_client.get("/health"), timeout=1)
        assert health.json() == {"status": "healthy"}
        abandoned = asyncio.create_task(read_printer_status(printer_manager, 1))
        await asyncio.sleep(0)
        abandoned.cancel()
        with pytest.raises(asyncio.CancelledError):
            await abandoned
        follower = asyncio.create_task(read_all_printer_statuses(printer_manager))
        await asyncio.sleep(0)
        assert len(calls) == 1
        assert not follower.done()
    finally:
        release.set()
    response = await first
    assert response.status_code == 200
    assert response.json()["ams"][0]["tray"][0]["remaining_weight"] == 25.6
    assert follower is not None
    assert (await follower)[1] is provider.state
    assert len(calls) == 1
    assert calls[0][1:] == ("server/spoolman/proxy", {"request_method": "GET", "path": "/v1/spool/42"})
    assert calls[0][0] != loop_thread
    assert callback_threads == [loop_thread]


@pytest.mark.asyncio
async def test_disconnect_discards_inflight_moonraker_result(monkeypatch):
    provider = setup_provider(monkeypatch)
    entered, release, _ = block_inventory(monkeypatch, provider)
    provider.on_state_change = Mock()
    replacement = MoonrakerPrinterClient("http://replacement.invalid")
    replacement.state.connected = True
    monkeypatch.setattr(replacement, "connect", Mock())
    monkeypatch.setattr(
        "backend.app.services.printer_manager.create_printer_client", lambda *args, **kwargs: replacement
    )
    monkeypatch.setattr(printer_manager, "_models", {})
    monkeypatch.setattr(printer_manager, "_printer_info", {})
    config = Printer(id=1, name="Test U1", serial_number="RECONNECT", provider="klipper", model="Snapmaker U1")

    reader = asyncio.create_task(read_printer_status(printer_manager, 1))
    reconnect = None
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        printer_manager.disconnect_printer(1)
        reconnect = asyncio.create_task(printer_manager.connect_printer(config))
        await asyncio.sleep(0)
        replacement.connect.assert_not_called()
    finally:
        release.set()
    assert await reader is None
    assert reconnect is not None and await reconnect
    replacement.connect.assert_called_once()
    assert printer_manager.get_client(1) is replacement
    assert not provider.state.connected
    assert "ams" not in provider.state.raw_data
    provider.on_state_change.assert_not_called()


@pytest.mark.asyncio
async def test_confirmation_waits_for_sample_started_after_command(monkeypatch):
    provider = setup_provider(monkeypatch)
    entered, release, _ = block_inventory(monkeypatch, provider)
    query = Mock(wraps=provider._query_objects)
    monkeypatch.setattr(provider, "_query_objects", query)
    first = asyncio.create_task(provider.request_status_update_async())
    confirmation = None
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        confirmation = asyncio.create_task(provider.request_status_update_async(after=time.monotonic()))
        await asyncio.sleep(0)
        assert query.call_count == 1
    finally:
        release.set()
    assert await first
    assert confirmation is not None and await confirmation
    assert query.call_count == 2


@pytest.mark.asyncio
async def test_failed_refresh_marks_cached_sample_disconnected(monkeypatch):
    provider = setup_provider(monkeypatch)
    provider.state.status_sample_at = time.monotonic()
    monkeypatch.setattr(provider, "_query_objects", Mock(side_effect=httpx.ReadTimeout("test timeout")))
    state = await read_printer_status(printer_manager, 1)
    assert state is not None and not state.connected
    assert printer_manager.get_location_sync_status(1, cached_only=True) is None
