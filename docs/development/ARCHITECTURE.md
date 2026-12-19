# Printer and filament data flow

Paths below are relative to backend/app or frontend/src. See [status](PROJECT_STATUS.md) for the reviewed revision.

## Providers and inventory

FastAPI uses SQLAlchemy persistence. services/printer_manager.py manages connections and
status via services/printer_providers/factory.py and the provider interface in base.py.
bambu.py constructs services/bambu_mqtt.py's BambuMQTTClient for reports and commands.
moonraker.py polls Moonraker objects and normalizes U1 toolheads into AMS-shaped trays.
This shared representation does not transfer assignment ownership.

| State | Authority | Local representation |
| --- | --- | --- |
| Physical spool, weight, archive flag and location | Configured Spoolman via services/spoolman.py | api/routes/spoolman_inventory.py exposes inventory |
| Bambu spool-to-slot mapping | PrintBuddy | spoolman_slot_assignments in models/spoolman_slot_assignment.py |
| U1 mapping | Firmware print_task_config.filament_spool_id | spoolman_native_slots in models/spoolman_location.py mirrors observations |

Keep physical presence, physical spool ID and synthetic tray identity separate.
services/spoolman_tracking.py records active print context and skips native Spoolman
trays for usage. main.py guards against competing updates during prints. Preserve
start/end tracking, interrupted print handling and single deduction per physical print.

## Location reconciliation

main.py handles AMS events and schedules native sync from connected U1 status when
enabled. services/spoolman_location_sync.py validates the complete U1 unit and all
four distinct lanes, including consistent native flags and explicit empty values.
Missing, malformed or disconnected reports cannot establish removal. Unchanged empty
mirrors avoid redundant work. Reconciliation considers local and native bindings across
printers. Preserve duplicate and conflicting location guards, disabled sync, incomplete
snapshots and other assignments. Clear only a previously managed location that still
matches and can safely be released. Respect external edits.

## Farm and scanner

App.tsx separates /farm-command-center (pages/FarmCommandCenterPage.tsx) from
/farm-monitor (pages/PrintFarmMonitorPage.tsx). TV mode switches by viewport.
Compact columns and rows use available width and height, giving six positions at
1024 × 600 and two at 800 × 480. Cards show active filament only when known during
printing or pause. Read-only detail and secondary overlays are separate from scanning.
utils/amsHelpers.ts and utils/filamentDescription.ts combine display fields without
rewriting inventory names. Inventory-wide low-filament alerts retain their scope.

Both pages open components/SpoolmanScanDialog.tsx. Focused keyboard input accepts
Enter. utils/spoolmanScan.ts parses WEB+SPOOLMAN:S-<id> or HTTP(S) with the exact
path /spool/show/<id> and optional trailing slash. Credentials, query and fragment
are rejected. Bare positive safe integers require manual mode. Never visit the scanned
URL. api/client.ts queries GET /spoolman/inventory/spools/{id} on the configured backend.
Use Spoolman's labels. components/FilamentSpoolGraphic.tsx renders comparisons.
The existing components/AssignSpoolModal.tsx is a separate surface.

## Confirmed assignment

Under /spoolman/inventory, GET /confirmed-assignments/preview lists destinations.
POST /confirmed-assignments rechecks availability, expected ID and slot fingerprint
under process-local slot and spool locks. These locks cannot coordinate replicas.
Reject unsafe or uncertain destinations and other-printer conflicts. Same spool is
unchanged. Replacement requires physical acknowledgment, reset on destination change
or preview refresh. Preserve the old mapping until replacement is validated.

- Bambu reuses the local assignment implementation. Report local save, MQTT publish
  and location separately. Publish does not prove device acceptance.
- U1 checks macro support and sends SET_SPOOL_ID LANE=E<n> SPOOL_ID=<id> once through
  POST /printer/gcode/script. Never substitute SET_PRINT_FILAMENT_CONFIG. Treat zero
  as a potentially destructive clear with RFID implications. Stock support is unknown.
  The route checks manager status up to six times for a connected, complete snapshot
  matching lane and ID. An HTTP response alone cannot confirm assignment. Unverified
  outcomes require observation before further action. Mirror observed state only.
  A location failure after verification yields partial success without undoing firmware state.
