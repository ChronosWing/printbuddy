"""Confirmed scanner assignments never issue commands to real printers."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import AsyncClient

from backend.app.models.printer import Printer


def u1_state(spool_id=None, *, connected=True, complete=True, status="IDLE"):
    return SimpleNamespace(
        connected=connected,
        state=status,
        raw_data={
            "ams": [
                {
                    "id": 0,
                    "module_type": "snapmaker_u1",
                    "native_spoolman_snapshot_complete": complete,
                    "tray": [
                        {"id": index, "spoolman_spool_id": spool_id if index == 0 else None, "native_spoolman": bool(spool_id) if index == 0 else False, "u1_presence": "absent", "u1_assignment_known": complete}
                        for index in range(4)
                    ],
                }
            ]
        },
    )


@pytest.fixture
async def setup_u1(db_session):
    from backend.app.models.settings import Settings

    printer = Printer(name="Test U1", serial_number="CONFIRMEDU1", ip_address="localhost", access_code="x", provider="klipper")
    db_session.add_all([printer, Settings(key="spoolman_enabled", value="true"), Settings(key="spoolman_url", value="http://localhost:7912")])
    await db_session.commit()
    await db_session.refresh(printer)
    return printer


@pytest.fixture
def mock_u1():
    spoolman = MagicMock()
    spoolman.get_spool = AsyncMock(return_value={"id": 42, "archived": False, "location": None})
    spoolman.health_check = AsyncMock(return_value=True)
    firmware = MagicMock()
    firmware.supports_u1_spool_assignment.return_value = True
    firmware.assign_u1_spool.return_value = True
    with (
        patch("backend.app.api.routes.spoolman_inventory._get_client", AsyncMock(return_value=spoolman)),
        patch("backend.app.api.routes.spoolman_inventory.printer_manager.get_client", return_value=firmware),
    ):
        yield spoolman, firmware


def request(printer_id, *, expected=None, acknowledged=False):
    return {"printer_id": printer_id, "ams_id": 0, "tray_id": 0, "spoolman_spool_id": 42, "expected_spool_id": expected, "expected_slot_fingerprint": json.dumps([json.dumps([None, None, None, None, None, expected, None]), "absent", True]), "replacement_acknowledged": acknowledged}


@pytest.mark.asyncio
async def test_u1_preview_and_verified_empty_assignment(async_client: AsyncClient, setup_u1, mock_u1):
    state = u1_state()
    _, firmware = mock_u1
    firmware.assign_u1_spool.side_effect = lambda *_: state.raw_data["ams"][0]["tray"][0].update({"spoolman_spool_id": 42, "native_spoolman": True})
    with (
        patch("backend.app.api.routes.spoolman_inventory.printer_manager.get_status", return_value=state),
        patch("backend.app.services.spoolman_location_sync.printer_manager.get_location_sync_status", return_value=state),
    ):
        preview = (await async_client.get("/api/v1/spoolman/inventory/confirmed-assignments/preview")).json()
        assert preview["printers"][0]["slots"][0]["available"] is True
        response = await async_client.post("/api/v1/spoolman/inventory/confirmed-assignments", json=request(setup_u1.id))
        assert response.status_code == 200
        assert response.json()["printer_side"] == "verified"
        firmware.assign_u1_spool.assert_called_once_with(0, 42)


@pytest.mark.asyncio
async def test_u1_replacement_requires_acknowledgment_and_fresh_preview(async_client: AsyncClient, setup_u1, mock_u1):
    state = u1_state(17)
    with patch("backend.app.api.routes.spoolman_inventory.printer_manager.get_status", return_value=state):
        assert (await async_client.post("/api/v1/spoolman/inventory/confirmed-assignments", json=request(setup_u1.id, expected=17))).status_code == 409
        assert (await async_client.post("/api/v1/spoolman/inventory/confirmed-assignments", json=request(setup_u1.id))).status_code == 409
        state.raw_data["ams"][0]["tray"][0]["spoolman_spool_id"] = 42
        same = await async_client.post("/api/v1/spoolman/inventory/confirmed-assignments", json=request(setup_u1.id, expected=42))
        assert same.json()["outcome"] == "no_op"
    mock_u1[1].assign_u1_spool.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [u1_state(connected=False), u1_state(complete=False), u1_state(status="RUNNING"), u1_state(status="PAUSE")])
async def test_unsafe_u1_state_rejected(async_client: AsyncClient, setup_u1, mock_u1, state):
    with patch("backend.app.api.routes.spoolman_inventory.printer_manager.get_status", return_value=state):
        response = await async_client.post("/api/v1/spoolman/inventory/confirmed-assignments", json=request(setup_u1.id))
    assert response.status_code == 409
    mock_u1[1].assign_u1_spool.assert_not_called()


@pytest.mark.asyncio
async def test_u1_unsupported_command_is_unavailable(async_client: AsyncClient, setup_u1, mock_u1):
    mock_u1[1].supports_u1_spool_assignment.return_value = False
    with patch("backend.app.api.routes.spoolman_inventory.printer_manager.get_status", return_value=u1_state()):
        preview = (await async_client.get("/api/v1/spoolman/inventory/confirmed-assignments/preview")).json()
    assert preview["printers"][0]["slots"][0]["available"] is False


@pytest.mark.asyncio
async def test_u1_command_error_is_not_reported_as_success(async_client: AsyncClient, setup_u1, mock_u1):
    mock_u1[1].assign_u1_spool.side_effect = TimeoutError("response lost")
    with patch("backend.app.api.routes.spoolman_inventory.printer_manager.get_status", return_value=u1_state()):
        response = await async_client.post("/api/v1/spoolman/inventory/confirmed-assignments", json=request(setup_u1.id))
    assert response.json()["outcome"] == "unverified"


@pytest.mark.asyncio
async def test_u1_timeout_with_eventual_report_is_verified(async_client: AsyncClient, setup_u1, mock_u1):
    state = u1_state()
    def timeout_after_effect(*_):
        state.raw_data["ams"][0]["tray"][0].update({"spoolman_spool_id": 42, "native_spoolman": True})
        raise TimeoutError("response lost")
    mock_u1[1].assign_u1_spool.side_effect = timeout_after_effect
    with patch("backend.app.api.routes.spoolman_inventory.printer_manager.get_status", return_value=state):
        response = await async_client.post("/api/v1/spoolman/inventory/confirmed-assignments", json=request(setup_u1.id))
    assert response.json()["printer_side"] == "verified"
    mock_u1[1].assign_u1_spool.assert_called_once()


@pytest.mark.asyncio
async def test_u1_stale_fingerprint_rejected(async_client: AsyncClient, setup_u1, mock_u1):
    state = u1_state()
    state.raw_data["ams"][0]["tray"][0]["tray_color"] = "FF0000"
    with patch("backend.app.api.routes.spoolman_inventory.printer_manager.get_status", return_value=state):
        response = await async_client.post("/api/v1/spoolman/inventory/confirmed-assignments", json=request(setup_u1.id))
    assert response.status_code == 409
    mock_u1[1].assign_u1_spool.assert_not_called()


@pytest.mark.asyncio
async def test_loaded_u1_filament_without_physical_id_is_not_empty(async_client: AsyncClient, setup_u1, mock_u1):
    state = u1_state()
    state.raw_data["ams"][0]["tray"][0]["u1_presence"] = "loaded"
    with patch("backend.app.api.routes.spoolman_inventory.printer_manager.get_status", return_value=state):
        preview = (await async_client.get("/api/v1/spoolman/inventory/confirmed-assignments/preview")).json()
        response = await async_client.post("/api/v1/spoolman/inventory/confirmed-assignments", json=request(setup_u1.id))
    assert preview["printers"][0]["slots"][0]["available"] is False
    assert response.status_code == 409
    mock_u1[1].assign_u1_spool.assert_not_called()


@pytest.mark.asyncio
async def test_concurrent_u1_requests_do_not_both_write(async_client: AsyncClient, setup_u1, mock_u1):
    state = u1_state()
    entered = asyncio.Event()
    release = asyncio.Event()
    def assign(*_):
        state.raw_data["ams"][0]["tray"][0].update({"spoolman_spool_id": 42, "native_spoolman": True})
    async def mirror(*_):
        entered.set()
        await release.wait()
    mock_u1[1].assign_u1_spool.side_effect = assign
    with (
        patch("backend.app.api.routes.spoolman_inventory.printer_manager.get_status", return_value=state),
        patch("backend.app.services.spoolman_location_sync.sync_native_spool_slots", side_effect=mirror),
    ):
        first = asyncio.create_task(async_client.post("/api/v1/spoolman/inventory/confirmed-assignments", json=request(setup_u1.id)))
        await entered.wait()
        second = asyncio.create_task(async_client.post("/api/v1/spoolman/inventory/confirmed-assignments", json=request(setup_u1.id)))
        release.set()
        responses = await asyncio.gather(first, second)
    assert sorted(response.status_code for response in responses) == [200, 409]
    mock_u1[1].assign_u1_spool.assert_called_once()


@pytest.mark.asyncio
async def test_verified_u1_reports_location_failure_separately(async_client: AsyncClient, db_session, setup_u1, mock_u1):
    setup_u1.spoolman_location_sync_enabled = True
    setup_u1.spoolman_location = "U1"
    await db_session.commit()
    state = u1_state()
    mock_u1[1].assign_u1_spool.side_effect = lambda *_: state.raw_data["ams"][0]["tray"][0].update({"spoolman_spool_id": 42, "native_spoolman": True})
    with (
        patch("backend.app.api.routes.spoolman_inventory.printer_manager.get_status", return_value=state),
        patch("backend.app.services.spoolman_location_sync.sync_native_spool_slots", new_callable=AsyncMock),
        patch("backend.app.api.routes.spoolman_inventory.reconcile_spool_locations", new_callable=AsyncMock),
    ):
        response = await async_client.post("/api/v1/spoolman/inventory/confirmed-assignments", json=request(setup_u1.id))
    assert response.json() == {"outcome": "partial_success", "printer_side": "verified", "printbuddy": "saved", "location": "failed"}


@pytest.mark.asyncio
async def test_bambu_local_assignment_reports_unverified_printer_side(async_client: AsyncClient, db_session, mock_u1):
    printer = Printer(name="Bambu", serial_number="CONFIRMEDAMS", ip_address="localhost", access_code="x", provider="bambu")
    db_session.add(printer)
    await db_session.commit()
    await db_session.refresh(printer)
    state = SimpleNamespace(connected=True, state="IDLE", raw_data={"ams": [{"id": 0, "tray": [{"id": 0, "state": 9}]}]})
    with (
        patch("backend.app.api.routes.spoolman_inventory.printer_manager.get_status", return_value=state),
        patch("backend.app.api.routes.spoolman_inventory._assign_spoolman_slot_impl", new_callable=AsyncMock) as legacy,
    ):
        legacy.return_value = {"printer_side": "failed"}
        payload = request(printer.id)
        payload["expected_slot_fingerprint"] = json.dumps([9, None, None, None, None, None, None])
        response = await async_client.post("/api/v1/spoolman/inventory/confirmed-assignments", json=payload)
    assert response.json()["outcome"] == "partial_success"
    assert response.json()["printer_side"] == "failed"
    legacy.assert_awaited_once()


@pytest.mark.asyncio
async def test_bambu_external_slot_uses_reported_shape(async_client: AsyncClient, db_session, mock_u1):
    printer = Printer(name="Bambu external", serial_number="CONFIRMEDVIRTUAL", ip_address="localhost", access_code="x", provider="bambu")
    db_session.add(printer)
    await db_session.commit()
    state = SimpleNamespace(connected=True, state="IDLE", raw_data={"ams": [], "vt_tray": {"id": 254, "state": 9}})
    with patch("backend.app.api.routes.spoolman_inventory.printer_manager.get_status", return_value=state):
        preview = (await async_client.get("/api/v1/spoolman/inventory/confirmed-assignments/preview")).json()
    assert [(slot["ams_id"], slot["tray_id"], slot["available"]) for slot in preview["printers"][0]["slots"]] == [(255, 0, True)]


@pytest.mark.asyncio
@pytest.mark.parametrize("presence", [None, "unknown", "changing", "loaded"])
async def test_u1_rechecks_occupancy_before_confirmation(async_client, setup_u1, mock_u1, presence):
    state = u1_state()
    tray = state.raw_data["ams"][0]["tray"][0]
    endpoint = "/api/v1/spoolman/inventory/confirmed-assignments"
    with patch("backend.app.api.routes.spoolman_inventory.printer_manager.get_status", return_value=state):
        preview = (await async_client.get(f"{endpoint}/preview")).json()["printers"][0]["slots"][0]
        assert preview["available"]
        tray["u1_presence"] = presence
        changed = (await async_client.get(f"{endpoint}/preview")).json()["printers"][0]["slots"][0]
        assert not changed["available"]
        payload = {**request(setup_u1.id), "expected_slot_fingerprint": preview["fingerprint"]}
        response = await async_client.post(endpoint, json=payload)
        assert response.status_code == 409
    mock_u1[1].assign_u1_spool.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("presence", ["absent", "loaded"])
async def test_u1_cannot_duplicate_spool_on_another_toolhead(async_client, setup_u1, mock_u1, presence):
    state = u1_state(42)
    state.raw_data["ams"][0]["tray"][0]["u1_presence"] = presence
    endpoint = "/api/v1/spoolman/inventory/confirmed-assignments"
    with patch("backend.app.api.routes.spoolman_inventory.printer_manager.get_status", return_value=state):
        preview = (await async_client.get(f"{endpoint}/preview")).json()["printers"][0]["slots"]
        duplicate = {
            **request(setup_u1.id),
            "tray_id": 2,
            "expected_slot_fingerprint": preview[2]["fingerprint"],
        }
        response = await async_client.post(endpoint, json=duplicate)
        assert response.status_code == 409
        assert "another toolhead" in response.json()["detail"]
        same_slot = {
            **request(setup_u1.id, expected=42),
            "expected_slot_fingerprint": preview[0]["fingerprint"],
        }
        response = await async_client.post(endpoint, json=same_slot)
        assert response.status_code == 200
        assert response.json()["outcome"] == "no_op"
    assert state.raw_data["ams"][0]["tray"][0]["spoolman_spool_id"] == 42
    mock_u1[1].assign_u1_spool.assert_not_called()


@pytest.mark.asyncio
async def test_u1_rejects_spool_bound_to_a_different_printer(async_client, db_session, setup_u1, mock_u1):
    from backend.app.models.spoolman_location import SpoolmanNativeSlot

    other = Printer(name="Other U1", serial_number="OTHERU1", ip_address="localhost", access_code="x", provider="klipper")
    db_session.add(other)
    await db_session.flush()
    db_session.add(SpoolmanNativeSlot(printer_id=other.id, ams_id=0, tray_id=0, spool_id=42))
    await db_session.commit()
    with patch("backend.app.api.routes.spoolman_inventory.printer_manager.get_status", return_value=u1_state()):
        response = await async_client.post("/api/v1/spoolman/inventory/confirmed-assignments", json=request(setup_u1.id))
    assert response.status_code == 409
    assert "another printer" in response.json()["detail"]
    mock_u1[1].assign_u1_spool.assert_not_called()


_RETURN = "/api/v1/spoolman/inventory/confirmed-returns"


async def _return_body(client, printer_id, *, ams_id=0, tray_id=0):
    binding = {"printer_id": printer_id, "ams_id": ams_id, "tray_id": tray_id, "spoolman_spool_id": 42}
    response = await client.get(f"{_RETURN}/preview", params=binding)
    assert response.status_code == 200
    preview = response.json()
    return preview, {**binding, "expected_slot_fingerprint": preview["fingerprint"], "removal_acknowledged": True}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "location", "expected_location"),
    [
        ("removed", "Printer shelf", "cleared"),
        ("removed", "Manual shelf", "preserved"),
        ("patch_failed", "Printer shelf", "failed"),
        ("timeout_then_verified", "Printer shelf", "cleared"),
        ("unknown", "Printer shelf", "unchanged"),
        ("incomplete", "Printer shelf", "unchanged"),
    ],
)
async def test_native_return_observes_once_and_preserves_inventory(
    async_client, db_session, setup_u1, mock_u1, outcome, location, expected_location
):
    from backend.app.models.spoolman_location import SpoolmanLocationOwnership, SpoolmanNativeSlot

    spoolman, firmware = mock_u1
    setup_u1.spoolman_location_sync_enabled = True
    db_session.add_all([
        SpoolmanLocationOwnership(spool_id=42, printer_id=setup_u1.id, location="Printer shelf"),
        SpoolmanNativeSlot(printer_id=setup_u1.id, ams_id=0, tray_id=0, spool_id=42),
        SpoolmanNativeSlot(printer_id=setup_u1.id, ams_id=0, tray_id=2, spool_id=91),
    ])
    await db_session.commit()
    before = u1_state(42)
    after = u1_state(complete=outcome != "incomplete")
    after.raw_data["ams"][0]["tray"][2].update(spoolman_spool_id=91, native_spoolman=True)
    if outcome == "unknown":
        del after.raw_data["ams"][0]["tray"][0]["spoolman_spool_id"]
    current = before
    command_finished_at = None
    observed = []

    async def clear(channel):
        import time

        nonlocal current, command_finished_at
        assert channel == 0
        current = after
        command_finished_at = time.monotonic()
        if outcome in {"unknown", "timeout_then_verified"}:
            raise TimeoutError("command response lost")

    async def status(_, printer_id, *, after):
        assert printer_id == setup_u1.id
        assert after is not None
        if command_finished_at is not None:
            assert after >= command_finished_at
            observed.append(current)
        return current

    firmware.clear_u1_spool = AsyncMock(side_effect=clear)
    spoolman.get_spool.return_value = {"id": 42, "location": location, "remaining_weight": 256}
    spoolman.set_spool_location = AsyncMock(side_effect=TimeoutError() if outcome == "patch_failed" else None)
    with (
        patch("backend.app.api.routes.spoolman_inventory.read_printer_status", side_effect=status),
        patch("backend.app.api.routes.spoolman_inventory.asyncio.sleep", new_callable=AsyncMock),
        patch("backend.app.services.spoolman_location_sync.printer_manager.get_location_sync_status", side_effect=lambda *_, **__: current),
    ):
        preview, body = await _return_body(async_client, setup_u1.id)
        assert preview["available"] and preview["firmware_rfid_warning"]
        result = await async_client.post(_RETURN, json=body)

    assert result.status_code == 200
    verified = outcome not in {"unknown", "incomplete"}
    assert result.json() == {
        "assignment": "removed" if verified else "unverified",
        "mirror": "saved" if verified else "unchanged",
        "location": expected_location,
    }
    firmware.clear_u1_spool.assert_awaited_once_with(0)
    assert observed
    if expected_location in {"cleared", "failed"}:
        spoolman.set_spool_location.assert_awaited_once_with(42, None)
    else:
        spoolman.set_spool_location.assert_not_called()
    spoolman.update_spool.assert_not_called()
    spoolman.delete_spool.assert_not_called()
    await db_session.rollback()
    assert (await db_session.get(SpoolmanNativeSlot, (setup_u1.id, 0, 0)) is None) == verified
    assert (await db_session.get(SpoolmanNativeSlot, (setup_u1.id, 0, 2))).spool_id == 91


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["no_ack", "printing", "paused", "transitional", "disconnected", "loaded", "uncertain", "changed", "stale"])
async def test_native_return_rejects_unsafe_confirmation(async_client, setup_u1, mock_u1, change):
    _, firmware = mock_u1
    firmware.clear_u1_spool = AsyncMock()
    state = u1_state(42)
    with patch("backend.app.api.routes.spoolman_inventory.read_printer_status", return_value=state):
        preview, body = await _return_body(async_client, setup_u1.id)
        assert preview["available"]
        tray = state.raw_data["ams"][0]["tray"][0]
        if change == "no_ack":
            body["removal_acknowledged"] = False
        elif change in {"printing", "paused", "transitional"}:
            state.state = {"printing": "RUNNING", "paused": "PAUSE", "transitional": "PREPARE"}[change]
        elif change == "disconnected":
            state.connected = False
        elif change in {"loaded", "uncertain"}:
            tray["u1_presence"] = change if change == "loaded" else "unknown"
        elif change == "changed":
            tray["spoolman_spool_id"] = 43
        else:
            tray["tray_uuid"] = "new report"
        result = await async_client.post(_RETURN, json=body)
    assert result.status_code == 409
    firmware.clear_u1_spool.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(("ams_id", "tray_state"), [(0, 9), (1, 9), (255, None), (0, 10)])
async def test_bambu_removes_only_exact_reported_slot(async_client, db_session, setup_u1, mock_u1, ams_id, tray_state):
    from sqlalchemy import select

    from backend.app.models.spoolman_slot_assignment import SpoolmanSlotAssignment

    setup_u1.provider = "bambu"
    db_session.add_all([
        SpoolmanSlotAssignment(printer_id=setup_u1.id, ams_id=ams_id, tray_id=0, spoolman_spool_id=42),
        SpoolmanSlotAssignment(printer_id=setup_u1.id, ams_id=ams_id, tray_id=1, spoolman_spool_id=42),
    ])
    await db_session.commit()
    raw = {"vt_tray": [{"id": 254, "state": tray_state}]} if ams_id == 255 else {
        "ams": [{"id": ams_id, "tray": [{"id": 0, "state": tray_state}]}],
    }
    state = SimpleNamespace(connected=True, state="IDLE", raw_data=raw)
    with patch("backend.app.api.routes.spoolman_inventory.read_printer_status", return_value=state):
        preview, body = await _return_body(async_client, setup_u1.id, ams_id=ams_id)
        assert preview["available"] is (tray_state != 10)
        assert not preview["firmware_rfid_warning"]
        result = await async_client.post(_RETURN, json=body)
    if tray_state == 10:
        assert result.status_code == 409
    else:
        assert result.status_code == 200
        assert result.json() == {"assignment": "removed", "mirror": "not_applicable", "location": "disabled"}
    remaining = (await db_session.scalars(select(SpoolmanSlotAssignment.tray_id).order_by(SpoolmanSlotAssignment.tray_id))).all()
    assert remaining == ([0, 1] if tray_state == 10 else [1])
    mock_u1[1].ams_set_filament_setting.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("other_slot_bound", [True, False])
async def test_external_return_clears_only_when_no_other_binding(
    async_client, db_session, setup_u1, mock_u1, other_slot_bound
):
    from backend.app.models.spoolman_location import SpoolmanLocationOwnership
    from backend.app.models.spoolman_slot_assignment import SpoolmanSlotAssignment

    spoolman, _ = mock_u1
    setup_u1.provider = "bambu"
    setup_u1.spoolman_location_sync_enabled = True
    db_session.add_all([
        SpoolmanLocationOwnership(spool_id=42, printer_id=setup_u1.id, location="Printer shelf"),
        SpoolmanSlotAssignment(printer_id=setup_u1.id, ams_id=255, tray_id=0, spoolman_spool_id=42),
    ])
    if other_slot_bound:
        db_session.add(SpoolmanSlotAssignment(printer_id=setup_u1.id, ams_id=255, tray_id=1, spoolman_spool_id=42))
    await db_session.commit()
    spoolman.get_spool.return_value = {"id": 42, "location": "Printer shelf"}
    spoolman.set_spool_location = AsyncMock()
    state = SimpleNamespace(connected=True, state="IDLE", raw_data={"vt_tray": [{"id": 254}]})
    with (
        patch("backend.app.api.routes.spoolman_inventory.read_printer_status", return_value=state),
        patch("backend.app.services.spoolman_location_sync.printer_manager.get_location_sync_status", return_value=state),
    ):
        _, body = await _return_body(async_client, setup_u1.id, ams_id=255)
        result = await async_client.post(_RETURN, json=body)
    assert result.status_code == 200
    assert result.json()["location"] == ("preserved" if other_slot_bound else "cleared")
    if other_slot_bound:
        spoolman.set_spool_location.assert_not_called()
    else:
        spoolman.set_spool_location.assert_awaited_once_with(42, None)


@pytest.mark.asyncio
async def test_return_serializes_with_assignment_on_same_printer_even_for_different_spools():
    from backend.app.api.routes.spoolman_inventory import _binding_write_lock

    entered = asyncio.Event()

    async def assignment():
        async with _binding_write_lock(912, 889, 0, 1):
            entered.set()

    async with _binding_write_lock(911, 889, 0, 0):
        pending = asyncio.create_task(assignment())
        await asyncio.sleep(0)
        assert not entered.is_set()
    await pending
    assert entered.is_set()
