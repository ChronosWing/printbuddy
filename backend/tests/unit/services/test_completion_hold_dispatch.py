"""The Bambu client holds slot bindings before a finished state is visible."""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from backend.app.services.bambu_mqtt import BambuMQTTClient
from backend.app.services.completion_guard import CompletionInProgress, completion_guard
from backend.app.services.printer_manager import PrinterManager

PRINTER_ID = 7100


@pytest.fixture
def client():
    seen = SimpleNamespace(states_at_hold=[], completions=[], holds=[])

    def begin():
        seen.states_at_hold.append(mqtt.state.state)
        seen.holds.append(completion_guard.hold(PRINTER_ID))
        return seen.holds[-1]

    mqtt = BambuMQTTClient(
        ip_address="192.0.2.1",
        serial_number="HOLDTEST",
        access_code="x",
        begin_completion=begin,
        on_print_complete=seen.completions.append,
    )
    yield mqtt, seen
    for hold in seen.holds:
        hold.release()


def push(mqtt, gcode_state, **extra):
    mqtt._process_message({"print": {"gcode_state": gcode_state, "gcode_file": "job.3mf", **extra}})


@pytest.mark.parametrize(
    "states", [["RUNNING", "FINISH"], ["RUNNING", "PAUSE", "FINISH"], ["RUNNING", "IDLE"], ["PREPARE", "FAILED"]]
)
def test_hold_precedes_visible_state_and_passes_to_completion(client, states):
    mqtt, seen = client
    for gcode_state in states:
        push(mqtt, gcode_state)

    assert seen.states_at_hold == [states[-2]]  # Taken before the new state was stored.
    assert seen.completions[0]["completion_hold"] is seen.holds[0]
    assert completion_guard.is_active(PRINTER_ID)
    push(mqtt, states[-1])
    assert len(seen.holds) == 1


@pytest.mark.parametrize("states", [["FINISH"], ["IDLE", "FINISH"], ["PREPARE", "IDLE"]])
def test_no_lingering_hold_without_a_completion(client, states):
    """Includes a backend restart after the print ended."""
    mqtt, seen = client
    for gcode_state in states:
        push(mqtt, gcode_state)

    assert not seen.completions
    assert not completion_guard.is_active(PRINTER_ID)


@pytest.mark.parametrize("failure", ["before_state_write", "after_state_write"])
def test_processing_error_restores_state_and_releases_hold(client, failure):
    """No later message is guaranteed, so nothing may be left held."""
    mqtt, seen = client
    push(mqtt, "RUNNING")
    since = completion_guard.mark()

    def fail_on_transition(message, *_):
        if " -> FINISH" in message:
            raise RuntimeError("processing failed")

    broken = (
        patch.object(mqtt, "_parse_xcam_data", side_effect=RuntimeError("processing failed"))
        if failure == "before_state_write"
        else patch("backend.app.services.bambu_mqtt.logger.debug", side_effect=fail_on_transition)
    )
    with broken, pytest.raises(RuntimeError, match="processing failed"):
        push(mqtt, "FINISH", xcam={})

    assert mqtt.state.state == "RUNNING"
    assert not completion_guard.is_active(PRINTER_ID)
    assert not seen.completions
    with pytest.raises(CompletionInProgress), completion_guard.writing(PRINTER_ID, since=since):
        pass

    push(mqtt, "FINISH")  # A later report is held before it is visible again.
    assert seen.states_at_hold == ["RUNNING", "RUNNING"]
    assert seen.completions[0]["completion_hold"] is seen.holds[-1]
    assert completion_guard.is_active(PRINTER_ID)


def test_processing_error_after_dispatch_leaves_the_callback_hold(client):
    mqtt, seen = client
    push(mqtt, "RUNNING")
    mqtt.on_state_change = lambda _: (_ for _ in ()).throw(RuntimeError("after dispatch"))
    with pytest.raises(RuntimeError, match="after dispatch"):
        push(mqtt, "FINISH")

    assert seen.completions
    assert mqtt.state.state == "FINISH"
    assert completion_guard.is_active(PRINTER_ID)


@pytest.mark.parametrize("in_flight", ["dispatches", "undispatched"])
def test_disconnect_cleans_up_only_after_the_network_thread_stops(client, in_flight):
    mqtt, seen = client
    push(mqtt, "RUNNING")
    held_at_stop = []

    def stop_thread():
        # The network thread finishes its current work while being joined.
        if in_flight == "dispatches":
            push(mqtt, "FINISH")
        else:
            mqtt._hold_for_completion({"gcode_state": "FINISH"})
        held_at_stop.append(completion_guard.is_active(PRINTER_ID))

    mqtt._client = MagicMock()
    mqtt._client.disconnect.side_effect = lambda: mqtt._disconnection_event.set()
    mqtt._client.loop_stop.side_effect = stop_thread
    mqtt.disconnect()

    assert held_at_stop == [True]
    # Only the hold handed to a completion callback survives.
    assert completion_guard.is_active(PRINTER_ID) is (in_flight == "dispatches")
    assert len(seen.completions) == (in_flight == "dispatches")


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "error", "no_callback", "no_loop"])
async def test_manager_releases_hold_on_every_outcome(outcome):
    manager = PrinterManager()
    if outcome != "no_loop":
        manager.set_event_loop(asyncio.get_running_loop())

    async def complete(printer_id, data):
        await asyncio.sleep(0)
        if outcome == "error":
            raise RuntimeError("completion failed")

    if outcome != "no_callback":
        manager.set_print_complete_callback(complete)

    printer = SimpleNamespace(
        id=PRINTER_ID,
        name="P",
        provider="bambu",
        ip_address="192.0.2.1",
        serial_number="S",
        access_code="x",
        model=None,
    )
    captured = {}

    class FakeClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)
            self.state = SimpleNamespace(connected=True)

        def connect(self, *_):
            pass

    with (
        patch("backend.app.services.printer_manager.BambuMQTTClient", FakeClient),
        patch("backend.app.services.printer_manager.asyncio.sleep", return_value=asyncio.sleep(0)),
    ):
        await manager.connect_printer(printer)

    hold = captured["begin_completion"]()
    if outcome == "no_loop":
        # Nothing can run the callback, so build no coroutine for it either.
        manager._on_print_complete = lambda *_: None
    captured["on_print_complete"]({"completion_hold": hold})
    for _ in range(10):
        await asyncio.sleep(0.01)

    assert not completion_guard.is_active(PRINTER_ID)
