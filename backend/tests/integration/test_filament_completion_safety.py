"""Filament changes after a print: eligible states and the completion hold."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from backend.app.models.printer import Printer
from backend.app.models.spoolman_slot_assignment import SpoolmanSlotAssignment
from backend.app.services.bambu_mqtt import BambuMQTTClient
from backend.app.services.completion_guard import FINALIZING_MESSAGE, completion_guard
from backend.tests.integration.test_confirmed_spool_assignment import (  # noqa: F401
    _RETURN,
    _return_body,
    mock_u1,
    request,
    setup_u1,
    u1_state,
)

_ASSIGN = "/api/v1/spoolman/inventory/confirmed-assignments"
_ROUTES = "backend.app.api.routes.spoolman_inventory"
_BLOCKED = ["RUNNING", "PAUSE", "PREPARE", "SLICING", "FAILED", "unknown", "OFFLINE", "", None]


def bambu_state(status="FINISH", tray_state=9, connected=True):
    return SimpleNamespace(
        connected=connected,
        state=status,
        nozzles=[],
        ams_extruder_map={},
        kprofiles=[],
        raw_data={"ams": [{"id": 0, "tray": [{"id": 0, "state": tray_state}, {"id": 1, "state": 9}]}]},
    )


@pytest.fixture
def held():
    holds = []

    def take(printer_id):
        holds.append(completion_guard.hold(printer_id))
        return holds[-1]

    yield take
    for hold in holds:
        hold.release()


@pytest.fixture
async def bambu(db_session, setup_u1, mock_u1):  # noqa: F811
    mock_u1[0].get_spools = AsyncMock(return_value=[])
    setup_u1.provider = "bambu"
    await db_session.commit()
    return setup_u1


async def bindings(db_session):
    db_session.expire_all()
    rows = await db_session.scalars(select(SpoolmanSlotAssignment).order_by(SpoolmanSlotAssignment.tray_id))
    return [(row.tray_id, row.spoolman_spool_id) for row in rows]


async def bind(db_session, printer_id, tray_id=0, spool_id=42):
    db_session.add(SpoolmanSlotAssignment(printer_id=printer_id, ams_id=0, tray_id=tray_id, spoolman_spool_id=spool_id))
    await db_session.commit()


async def assign_preview(client, tray_id=0):
    slots = (await client.get(f"{_ASSIGN}/preview")).json()["printers"][0]["slots"]
    return next(slot for slot in slots if slot["tray_id"] == tray_id)


async def assign_body(client, printer_id, tray_id=0):
    slot = await assign_preview(client, tray_id)
    return {
        "printer_id": printer_id,
        "ams_id": 0,
        "tray_id": tray_id,
        "spoolman_spool_id": 42,
        "expected_spool_id": slot["current_spool_id"],
        "expected_slot_fingerprint": slot["fingerprint"],
        "replacement_acknowledged": False,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["IDLE", "FINISH"])
async def test_bambu_assignment_and_return_allowed(async_client, db_session, bambu, mock_u1, status):  # noqa: F811
    with patch(f"{_ROUTES}.read_printer_status", return_value=bambu_state(status)):
        assert (await assign_preview(async_client))["available"]
        response = await async_client.post(_ASSIGN, json=await assign_body(async_client, bambu.id))
        assert response.status_code == 200, response.text
        preview, body = await _return_body(async_client, bambu.id)
        assert preview["available"]
        assert (await async_client.post(_RETURN, json=body)).status_code == 200
    assert await bindings(db_session) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["IDLE", "FINISH"])
async def test_native_u1_assignment_and_return_allowed(async_client, setup_u1, mock_u1, held, status):  # noqa: F811
    _, firmware = mock_u1
    held(setup_u1.id + 1)  # Another printer finalizing must not affect this one.
    state = u1_state(status=status)
    firmware.assign_u1_spool.side_effect = lambda *_: state.raw_data["ams"][0]["tray"][0].update(
        spoolman_spool_id=42, native_spoolman=True
    )
    firmware.clear_u1_spool = AsyncMock(
        side_effect=lambda *_: state.raw_data["ams"][0]["tray"][0].update(spoolman_spool_id=None, native_spoolman=False)
    )
    with (
        patch(f"{_ROUTES}.read_printer_status", return_value=state),
        patch(
            "backend.app.services.spoolman_location_sync.printer_manager.get_location_sync_status", return_value=state
        ),
    ):
        response = await async_client.post(_ASSIGN, json=request(setup_u1.id))
        assert response.json()["printer_side"] == "verified"
        preview, body = await _return_body(async_client, setup_u1.id)
        assert preview["available"]
        assert (await async_client.post(_RETURN, json=body)).json()["assignment"] == "removed"


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "connected"), [*((s, True) for s in _BLOCKED), ("FINISH", False), ("IDLE", False)])
async def test_blocked_states_reject_assignment_and_return(
    async_client,
    db_session,
    bambu,
    mock_u1,
    status,
    connected,  # noqa: F811
):
    await bind(db_session, bambu.id)
    state = bambu_state("IDLE")
    with patch(f"{_ROUTES}.read_printer_status", return_value=state):
        assign = await assign_body(async_client, bambu.id, tray_id=1)
        _, ret = await _return_body(async_client, bambu.id)
        state.state, state.connected = status, connected
        for preview in (await assign_preview(async_client, 1), (await _return_body(async_client, bambu.id))[0]):
            assert not preview["available"]
            if connected and status:
                assert status not in preview["reason"].split()
            assert not preview["reason"].startswith("Printer is " + str(status))
        assert (await async_client.post(_ASSIGN, json=assign)).status_code == 409
        assert (await async_client.post(_RETURN, json=ret)).status_code == 409
    assert await bindings(db_session) == [(0, 42)]


@pytest.mark.asyncio
async def test_finish_blocked_while_usage_is_pending(async_client, db_session, bambu, mock_u1, held):  # noqa: F811
    await bind(db_session, bambu.id)
    with patch(f"{_ROUTES}.read_printer_status", return_value=bambu_state("FINISH")):
        assign = await assign_body(async_client, bambu.id, tray_id=1)
        _, ret = await _return_body(async_client, bambu.id)
        hold = held(bambu.id)

        assert (await assign_preview(async_client, 1))["reason"] == FINALIZING_MESSAGE
        assert (await _return_body(async_client, bambu.id))[0]["reason"] == FINALIZING_MESSAGE
        legacy = {"spoolman_spool_id": 42, "printer_id": bambu.id, "ams_id": 0, "tray_id": 1}
        responses = [
            await async_client.post(_ASSIGN, json=assign),
            await async_client.post(_RETURN, json=ret),
            await async_client.post("/api/v1/spoolman/inventory/slot-assignments", json=legacy),
            await async_client.delete("/api/v1/spoolman/inventory/slot-assignments/42"),
            await async_client.post(f"/api/v1/spoolman/sync/{bambu.id}"),
            await async_client.post("/api/v1/spoolman/sync-all"),
            await async_client.post("/api/v1/spoolman/spools/42/unlink"),
            await async_client.patch("/api/v1/spoolman/inventory/spools/42/tag", json={"tag_uid": "AABBCCDD"}),
        ]
        assert [(r.status_code, r.json()["detail"]) for r in responses] == [(409, FINALIZING_MESSAGE)] * 8
        assert await bindings(db_session) == [(0, 42)]

        hold.release()
        assert (await async_client.post(_RETURN, json=ret)).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["assign", "return"])
@pytest.mark.parametrize("finished", [False, True])
async def test_completion_during_a_request_rejects_the_write(
    async_client,
    db_session,
    bambu,
    mock_u1,
    held,
    action,
    finished,  # noqa: F811
):
    """The request read an eligible state, then a completion began before its write."""
    spoolman, _ = mock_u1
    await bind(db_session, bambu.id)
    state = bambu_state("FINISH")
    with patch(f"{_ROUTES}.read_printer_status", return_value=state):
        assign = await assign_body(async_client, bambu.id, tray_id=1)
        _, ret = await _return_body(async_client, bambu.id)

    def complete():
        hold = held(bambu.id)
        if finished:
            hold.release()

    async def status_then_complete(*_, **__):
        complete()
        return state

    async def spool_then_complete(*_):
        # Runs inside the assignment after its eligibility check.
        if spoolman.get_spool.await_count > 1:
            complete()
        return {"id": 42, "archived": False, "location": None}

    spoolman.get_spool.reset_mock()
    if action == "assign":
        spoolman.get_spool.side_effect = spool_then_complete
        with patch(f"{_ROUTES}.read_printer_status", return_value=state):
            response = await async_client.post(_ASSIGN, json=assign)
    else:
        with patch(f"{_ROUTES}.read_printer_status", side_effect=status_then_complete):
            response = await async_client.post(_RETURN, json=ret)

    assert (response.status_code, response.json()["detail"]) == (409, FINALIZING_MESSAGE)
    assert await bindings(db_session) == [(0, 42)]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["assign", "return"])
async def test_finish_read_before_a_rollback_cannot_change_bindings(
    async_client,
    db_session,
    bambu,
    mock_u1,
    action,  # noqa: F811
):
    """The hold predates the request and is gone by the time the request checks it."""
    await bind(db_session, bambu.id)
    mqtt = BambuMQTTClient(ip_address="192.0.2.1", serial_number="ROLLBACK", access_code="x")

    class RollingBack(SimpleNamespace):
        armed = False

        @property
        def state(self):
            if not self.armed:
                return "FINISH"
            self.armed = False
            mqtt._abort_completion_hold("RUNNING")
            return "FINISH"  # What this request observed before the rollback.

    values = vars(bambu_state()).copy()
    del values["state"]
    state = RollingBack(**values)
    with patch(f"{_ROUTES}.read_printer_status", return_value=state):
        assign = await assign_body(async_client, bambu.id, tray_id=1)
        _, ret = await _return_body(async_client, bambu.id)
        mqtt._completion_hold = completion_guard.hold(bambu.id)
        state.armed = True
        url, body = (_ASSIGN, assign) if action == "assign" else (_RETURN, ret)
        response = await async_client.post(url, json=body)

    assert not state.armed
    assert not completion_guard.is_active(bambu.id)
    assert (response.status_code, response.json()["detail"]) == (409, FINALIZING_MESSAGE)
    assert await bindings(db_session) == [(0, 42)]


@pytest.mark.asyncio
async def test_finish_keeps_occupancy_fingerprint_and_acknowledgment_checks(
    async_client,
    db_session,
    bambu,
    mock_u1,  # noqa: F811
):
    await bind(db_session, bambu.id, spool_id=17)
    state = bambu_state("FINISH")
    with patch(f"{_ROUTES}.read_printer_status", return_value=state):
        assign = await assign_body(async_client, bambu.id)
        response = await async_client.post(_ASSIGN, json=assign)
        assert "physically removed" in response.json()["detail"]
        stale = {**assign, "replacement_acknowledged": True, "expected_slot_fingerprint": "[]"}
        assert (await async_client.post(_ASSIGN, json=stale)).status_code == 409

    await bind(db_session, bambu.id, tray_id=1)
    state = bambu_state("FINISH")
    occupied = state.raw_data["ams"][0]["tray"][1]
    occupied["state"] = 10
    with patch(f"{_ROUTES}.read_printer_status", return_value=state):
        preview, body = await _return_body(async_client, bambu.id, tray_id=1)
        assert not preview["available"]
        assert (await async_client.post(_RETURN, json=body)).status_code == 409
        occupied["state"] = 9
        _, body = await _return_body(async_client, bambu.id, tray_id=1)
        body["removal_acknowledged"] = False
        assert (await async_client.post(_RETURN, json=body)).status_code == 409
    assert await bindings(db_session) == [(0, 17), (1, 42)]


@pytest.mark.asyncio
@pytest.mark.parametrize("unsafe", ["loaded", "incomplete", "unverified"])
async def test_finish_keeps_u1_safeguards(async_client, setup_u1, mock_u1, unsafe):  # noqa: F811
    _, firmware = mock_u1
    state = u1_state(status="FINISH", complete=unsafe != "incomplete")
    if unsafe == "loaded":
        state.raw_data["ams"][0]["tray"][0]["u1_presence"] = "loaded"

    async def status(*_, **kwargs):
        # No newer firmware report arrives after the command.
        return None if unsafe == "unverified" and firmware.assign_u1_spool.called else state

    with (
        patch(f"{_ROUTES}.read_printer_status", side_effect=status),
        patch(f"{_ROUTES}.asyncio.sleep", new_callable=AsyncMock),
    ):
        response = await async_client.post(_ASSIGN, json=request(setup_u1.id))

    if unsafe == "unverified":
        assert response.json()["outcome"] == "unverified"
    else:
        assert response.status_code == 409
        firmware.assign_u1_spool.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
async def test_print_completion_releases_hold_after_usage_reporting(
    async_client,
    db_session,
    bambu,
    held,
    fails,  # noqa: F811
):
    from backend.app import main
    from backend.app.models.archive import PrintArchive

    archive = PrintArchive(printer_id=bambu.id, filename="job.3mf", file_path="job.3mf", file_size=1, status="printing")
    db_session.add(archive)
    await db_session.commit()
    main._active_prints[(bambu.id, "job.3mf")] = archive.id
    hold = held(bambu.id)
    during = []

    async def report(*_):
        during.append(completion_guard.is_active(bambu.id))
        if fails:
            raise RuntimeError("Spoolman unavailable")

    data = {"status": "completed", "filename": "job.3mf", "subtask_name": "job", "completion_hold": hold}
    with (
        patch.object(main, "_report_spoolman_usage", side_effect=report),
        patch(
            "backend.app.services.direct_print_tracking.report_spoolman_usage", new_callable=AsyncMock, return_value=[]
        ),
    ):
        await main.on_print_complete(bambu.id, data)

    assert during == [True]
    assert not completion_guard.is_active(bambu.id)


@pytest.mark.asyncio
async def test_usage_reporting_waits_for_accepted_writes_and_sync_waits_for_usage(held):
    writer = completion_guard.writing(7001)
    writer.__enter__()
    hold = held(7001)
    drain = asyncio.create_task(completion_guard.wait_for_writers(7001))
    await asyncio.sleep(0.1)
    assert not drain.done()
    writer.__exit__(None, None, None)
    await asyncio.wait_for(drain, 1)

    wrote = []

    async def automatic_sync():
        async with completion_guard.writing_when_idle(7001):
            wrote.append(True)

    sync = asyncio.create_task(automatic_sync())
    await asyncio.sleep(0.1)
    assert not wrote
    hold.release()
    hold.release()  # Idempotent.
    await asyncio.wait_for(sync, 1)
    assert wrote
