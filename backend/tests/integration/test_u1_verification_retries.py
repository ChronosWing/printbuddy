"""Failure detection and native U1 verification share off-loop status refreshes."""

import asyncio
import time
from copy import deepcopy
from threading import Event, Timer, get_ident
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from backend.app.api.routes import spoolman_inventory as routes
from backend.app.services import spoolman_location_sync as location_sync
from backend.app.services.obico_detection import ObicoDetectionService
from backend.app.services.printer_manager import printer_manager, read_printer_status
from backend.app.services.printer_providers.moonraker import MoonrakerPrinterClient
from backend.tests.integration.test_confirmed_spool_assignment import (  # noqa: F401 - fixtures
    _RETURN,
    _return_body,
    mock_u1,
    request,
    setup_u1,
    u1_state,
)
from backend.tests.unit.services.test_moonraker_provider import _moonraker_status_with_snapmaker_u1

_DETECT_ALL = {"enabled_printers": None}


class Firmware:
    """A real Moonraker client whose transport reports are controlled by the test."""

    def __init__(self, monkeypatch, spool_ids=(0, 0, 0, 0), print_state="standby"):
        self.report = _moonraker_status_with_snapmaker_u1()
        self.report["print_task_config"]["filament_spool_id"] = list(spool_ids)
        self.report["print_stats"]["state"] = print_state
        self.samples = 0
        self.threads = set()
        self.entered = Event()
        self.release = Event()
        self.release.set()
        self.client = MoonrakerPrinterClient("http://u1.invalid", printer_model="Snapmaker U1")
        self.client.state.connected = True
        monkeypatch.setattr(self.client, "_query_objects", self.query)
        monkeypatch.setattr(self.client, "_available_objects", lambda: [])
        monkeypatch.setattr(self.client, "_query_u1_cavity_light", lambda: None)
        monkeypatch.setattr(
            self.client, "_post", lambda *_: {"id": 42, "remaining_weight": 25.0, "initial_weight": 1000}
        )
        monkeypatch.setattr(printer_manager, "_clients", {1: self.client})

    def query(self, names):
        # The first query of each sample; optional U1 objects are asked for later.
        if "print_stats" in names:
            self.samples += 1
        self.threads.add(get_ident())
        reply = deepcopy(self.report)  # What the printer held when asked.
        self.entered.set()
        if not self.release.wait(3):
            raise AssertionError("slow request was never released")
        return reply

    async def wait_until_asked(self):
        assert await asyncio.to_thread(self.entered.wait, 2)


def detector():
    service = ObicoDetectionService()
    service._check_printer = AsyncMock()
    return service


async def verify(expected, tray_id=0):
    with patch.object(routes, "_U1_VERIFY_DELAY", 0):
        return await routes._verify_u1_command(1, tray_id, expected, time.monotonic())


@pytest.mark.asyncio
async def test_blocked_failure_detection_read_does_not_block_the_event_loop(monkeypatch):
    firmware = Firmware(monkeypatch, print_state="printing")
    firmware.release.clear()
    service = detector()
    started = time.monotonic()
    poll = asyncio.create_task(service._poll_once(_DETECT_ALL))
    try:
        await firmware.wait_until_asked()
        await asyncio.sleep(0.01)
        assert not poll.done()
        assert time.monotonic() - started < 2
    finally:
        firmware.release.set()
    await poll

    assert get_ident() not in firmware.threads
    assert firmware.samples == 1
    service._check_printer.assert_awaited_once()
    assert service._check_printer.await_args.args[1].state == "RUNNING"


@pytest.mark.asyncio
async def test_failure_detection_skips_a_printer_that_stops_answering(monkeypatch):
    firmware = Firmware(monkeypatch, print_state="printing")
    monkeypatch.setattr(firmware.client, "_query_objects", lambda _: (_ for _ in ()).throw(httpx.ReadTimeout("t")))
    service = detector()
    service._states[1] = "kept"

    await service._poll_once(_DETECT_ALL)

    service._check_printer.assert_not_awaited()
    assert service._states == {1: "kept"}
    assert not firmware.client.state.connected


@pytest.mark.asyncio
async def test_detection_refresh_started_before_a_command_cannot_confirm_it(monkeypatch):
    firmware = Firmware(monkeypatch, spool_ids=(42, 0, 0, 0))
    firmware.release.clear()
    poll = asyncio.create_task(detector()._poll_once(_DETECT_ALL))
    await firmware.wait_until_asked()

    firmware.report["print_task_config"]["filament_spool_id"] = [0, 0, 0, 0]  # The command lands.
    confirmation = asyncio.create_task(verify(None))
    await asyncio.sleep(0.01)
    assert firmware.samples == 1 and not confirmation.done()
    firmware.release.set()

    await poll
    assert (await confirmation)[0]["tray"][0]["spoolman_spool_id"] is None
    assert firmware.samples == 2


@pytest.mark.asyncio
async def test_superseded_refresh_is_retried(monkeypatch, caplog):
    firmware = Firmware(monkeypatch)
    firmware.release.clear()
    confirmation = asyncio.create_task(verify(None))
    await firmware.wait_until_asked()

    Timer(0.05, firmware.release.set).start()
    with caplog.at_level("INFO", logger=routes.__name__):
        firmware.client.check_staleness()  # A synchronous reader discards the in-flight refresh.
        assert await confirmation is not None

    assert "attempt 1: status refresh was superseded or failed" in caplog.text
    assert "verified spool 0 on attempt 2" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(("spool_ids", "expected"), [((0, 36, 0, 0), None), ((42, 0, 0, 0), 42)])
async def test_explicit_zero_and_positive_id_are_verified(monkeypatch, spool_ids, expected):
    firmware = Firmware(monkeypatch, spool_ids=spool_ids)

    verified = await verify(expected)

    assert verified[0]["tray"][0]["spoolman_spool_id"] == expected
    assert firmware.samples == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "damage",
    ["no_ids", "three_ids", "null_id", "text_id", "missing_feeder", "no_u1_objects", "read_error", "old_value"],
)
async def test_unusable_snapshots_stay_unverified(monkeypatch, caplog, damage):
    firmware = Firmware(monkeypatch)
    config = firmware.report["print_task_config"]
    if damage == "no_ids":
        del config["filament_spool_id"]
    elif damage == "three_ids":
        config["filament_spool_id"] = [0, 0, 0]
    elif damage == "null_id":
        config["filament_spool_id"] = [None, 0, 0, 0]
    elif damage == "text_id":
        config["filament_spool_id"] = [0, "unknown", 0, 0]
    elif damage == "missing_feeder":
        del firmware.report["filament_feed right"]
    elif damage == "no_u1_objects":
        del firmware.report["print_task_config"]
        del firmware.report["filament_feed left"]
        del firmware.report["filament_feed right"]
    elif damage == "read_error":
        monkeypatch.setattr(firmware.client, "_query_objects", lambda _: (_ for _ in ()).throw(httpx.ReadTimeout("t")))
    elif damage == "old_value":
        config["filament_spool_id"] = [42, 0, 0, 0]

    assert await verify(None) is None
    assert "unverified after 6 attempts" in caplog.text


@pytest.mark.asyncio
async def test_contradictory_snapshot_stays_unverified():
    state = u1_state()
    state.raw_data["ams"][0]["tray"][0]["native_spoolman"] = True  # Flag without an ID.
    with (
        patch.object(routes, "read_printer_status", AsyncMock(return_value=state)),
        patch.object(routes.printer_manager, "get_client", return_value=object()),
    ):
        assert await verify(None) is None


@pytest.mark.asyncio
async def test_deadline_abandons_the_wait_and_not_the_shared_refresh(monkeypatch, caplog):
    assert routes._U1_VERIFY_DEADLINE == 20.0
    monkeypatch.setattr(routes, "_U1_VERIFY_DEADLINE", 0.2)
    firmware = Firmware(monkeypatch)
    firmware.release.clear()
    other = asyncio.create_task(read_printer_status(printer_manager, 1))
    await firmware.wait_until_asked()

    assert await verify(None) is None

    shared = firmware.client.pending_status_refresh
    assert shared is not None and not shared.cancelled()
    firmware.release.set()
    assert (await other).connected
    assert await shared
    assert "deadline expired waiting for a status refresh" in caplog.text
    # The verifier first waits for the older refresh, then would start its own.
    assert firmware.samples == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["assign", "return"])
@pytest.mark.parametrize("discarded", [2, 99])
async def test_retries_never_resend_the_firmware_command(
    async_client,
    setup_u1,  # noqa: F811
    mock_u1,  # noqa: F811
    action,
    discarded,
):
    spoolman, firmware = mock_u1
    firmware.clear_u1_spool = AsyncMock()
    spool_before, spool_after = (None, 42) if action == "assign" else (42, None)
    sent = firmware.assign_u1_spool if action == "assign" else firmware.clear_u1_spool
    reads_after_command = 0

    async def status(_, printer_id, *, after=None):
        nonlocal reads_after_command
        if not sent.called:
            return u1_state(spool_before)
        reads_after_command += 1
        return None if reads_after_command <= discarded else u1_state(spool_after)

    with (
        patch.object(routes, "read_printer_status", side_effect=status),
        patch.object(routes, "_U1_VERIFY_DELAY", 0),
        patch(
            "backend.app.services.spoolman_location_sync.printer_manager.get_location_sync_status",
            return_value=None,
        ),
    ):
        if action == "assign":
            response = await async_client.post(
                "/api/v1/spoolman/inventory/confirmed-assignments", json=request(setup_u1.id)
            )
        else:
            _, body = await _return_body(async_client, setup_u1.id)
            response = await async_client.post(_RETURN, json=body)

    assert response.status_code == 200
    assert sent.call_count == 1
    assert reads_after_command == min(discarded + 1, routes._U1_VERIFY_ATTEMPTS)
    result = response.json()
    if discarded == 2:
        assert result.get("printer_side", result.get("assignment")) in {"verified", "removed"}
    else:
        assert result.get("printer_side", result.get("assignment")) == "unverified"
        assert result["location"] == "unchanged"


class Commands(Firmware):
    """Drives the real assign and clear methods; only the transport is replaced."""

    def __init__(self, monkeypatch, printer_id, *, spool_id):
        super().__init__(monkeypatch, spool_ids=(spool_id, 0, 0, 0))
        self.report["filament_feed left"]["extruder0"] = {
            "filament_detected": False,
            "channel_state": "wait_insert",
            "channel_action_state": "none",
        }
        self.sent = []
        self.hang_after_command = False
        monkeypatch.setattr(self.client, "_post", self.post)
        monkeypatch.setattr(self.client, "supports_u1_spool_assignment", lambda: True)
        monkeypatch.setattr(printer_manager, "_clients", {printer_id: self.client})

    def post(self, path, payload):
        if path != "printer/gcode/script":
            return {"id": 42, "remaining_weight": 25.0, "initial_weight": 1000}
        self.sent.append(payload["script"])
        self.report["print_task_config"]["filament_spool_id"][0] = int(payload["script"].rsplit("=", 1)[1])
        if self.hang_after_command:
            self.entered.clear()
            self.release.clear()
        return {}


@pytest.fixture
def inventory():
    spoolman = MagicMock()
    spoolman.get_spool = AsyncMock(return_value={"id": 42, "archived": False, "location": None})
    spoolman.health_check = AsyncMock(return_value=True)
    with patch.object(routes, "_get_client", AsyncMock(return_value=spoolman)):
        yield spoolman


_ASSIGN = "/api/v1/spoolman/inventory/confirmed-assignments"


async def command_request(client, printer_id, action):
    if action == "return":
        return _RETURN, (await _return_body(client, printer_id))[1]
    preview = (await client.get(f"{_ASSIGN}/preview")).json()
    slot = preview["printers"][0]["slots"][0]
    return _ASSIGN, {**request(printer_id), "expected_slot_fingerprint": slot["fingerprint"]}


def assert_locks_released(printer_id):
    for lock in (
        routes._confirmed_spool_locks[42],
        routes._confirmed_printer_locks[printer_id],
        routes._confirmed_slot_locks[(printer_id, 0, 0)],
        location_sync._native_slot_locks.get(printer_id),
    ):
        assert lock is None or not lock.locked()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["assign", "return"])
async def test_manual_retry_after_a_deadline_does_not_resend(
    async_client,
    setup_u1,  # noqa: F811
    inventory,
    monkeypatch,
    action,
):
    firmware = Commands(monkeypatch, setup_u1.id, spool_id=0 if action == "assign" else 42)
    url, body = await command_request(async_client, setup_u1.id, action)
    firmware.hang_after_command = True
    monkeypatch.setattr(routes, "_U1_VERIFY_DEADLINE", 0.2)

    first = await async_client.post(url, json=body)

    result = first.json()
    assert result.get("printer_side", result.get("assignment")) == "unverified"
    assert_locks_released(setup_u1.id)
    shared = firmware.client.pending_status_refresh
    assert shared is not None and not shared.done()
    assert len(firmware.sent) == 1

    # Retried at once, while the abandoned refresh is still running.
    Timer(0.1, firmware.release.set).start()
    retry = await async_client.post(url, json=body)
    assert retry.status_code == 409, retry.text
    assert len(firmware.sent) == 1

    if action == "assign":  # A refreshed preview finds the assignment established.
        url, body = await command_request(async_client, setup_u1.id, action)
        again = await async_client.post(url, json={**body, "expected_spool_id": 42})
        assert again.json()["outcome"] == "no_op", again.text
        assert len(firmware.sent) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["assign", "return"])
async def test_cancelled_request_releases_locks_and_keeps_the_refresh(
    async_client,
    setup_u1,  # noqa: F811
    inventory,
    monkeypatch,
    action,
):
    firmware = Commands(monkeypatch, setup_u1.id, spool_id=0 if action == "assign" else 42)
    url, body = await command_request(async_client, setup_u1.id, action)
    firmware.hang_after_command = True
    pending = asyncio.create_task(async_client.post(url, json=body))
    while not firmware.sent:
        await asyncio.sleep(0.01)
    await firmware.wait_until_asked()

    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending

    assert_locks_released(setup_u1.id)
    shared = firmware.client.pending_status_refresh
    assert shared is not None and not shared.cancelled()
    firmware.release.set()
    assert await shared
    assert len(firmware.sent) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("unavailable", ["superseded", "failed"])
@pytest.mark.parametrize("action", ["assign", "return"])
async def test_command_without_a_fresh_report_sends_nothing(
    async_client,
    setup_u1,  # noqa: F811
    inventory,
    monkeypatch,
    action,
    unavailable,
):
    firmware = Commands(monkeypatch, setup_u1.id, spool_id=0 if action == "assign" else 42)
    url, body = await command_request(async_client, setup_u1.id, action)
    cached = firmware.client.state
    assert cached.connected

    def lose(_):
        if unavailable == "failed":
            raise httpx.ReadTimeout("t")
        firmware.client._status_generation += 1  # Another reader overtakes this one.
        return deepcopy(firmware.report)

    monkeypatch.setattr(firmware.client, "_query_objects", lose)
    response = await async_client.post(url, json=body)

    assert response.status_code == 409
    assert ("current report" if action == "assign" else "not present in the current printer report") in response.json()[
        "detail"
    ]
    assert not firmware.sent
