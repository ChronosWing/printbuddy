# Known issues

## Confirmed production symptoms reported by the operator

**U1 E0 displayed Empty alongside black PLA, 25.6 g and a fill bar after unload.**
The display conflict is reproducible offline. The installed build, actual firmware
assignment and source of the observed weight remain unverified.

## Development reproduction — 2026-12-19

An in-memory harness exercised the extracted Moonraker normalization and inventory
methods with a fake proxy, dashboard label and fill expressions, and development QR
preview logic. Eight synthetic cases per revision were compared on v0.2.5.3-u1.2
and b2f46269. These are logic checks without a browser, real database or printer.
The two revisions gave the same dashboard decisions. Fixtures used black PLA in
task configuration and 25.6 g of 1000 g when weight was supplied.

| E0 report | Current dashboard decision | Required presentation |
| --- | --- | --- |
| Load finished, positive ID | In extruder, PLA, 25.6 g, 3% | Loaded with assigned spool |
| Load finished, zero ID | In extruder, PLA | Loaded without assignment |
| No detection, retained positive ID | Empty, PLA, 25.6 g, 3% | Unloaded, assigned spool and inventory separately |
| No detection, zero ID, residual task data | Empty, black PLA, no grams or fill | Empty, suppress stale fields |
| Same with residual feeder weight | Empty, black PLA, 25.6 g, 3% | Empty, suppress stale fields |
| No detection, zero ID, cleared metadata | Empty, no material, grams or fill | Empty |
| Missing ID value | Empty, black PLA, incomplete snapshot | Assignment unknown |
| Missing detection, four valid zero IDs | Empty, black PLA, QR destination available | Presence unknown, block unsafe confirmation |

### Cause and scope

- services/printer_providers/moonraker.py under backend/app normalizes detection
  independently of load_finish, preserves task material/color and feeder estimates,
  and can overlay auxiliary spool data. Missing detection becomes false. A positive
  filament_spool_id replaces feeder weights with Moonraker-proxied inventory even
  when unloaded. Successful lookups cache for 60 seconds, failures for 15. A zero
  ID bypasses that lookup. Neither the native SQL mirror nor a stale cache is needed
  to reproduce the conflict. Task material alone cannot explain the grams.
- main.py calls location sync independently of display. 5d6e74d3 protects the mirror
  and corrects physical ID labels but leaves the display conflict intact.
  services/printer_manager.py (WebSocket) and api/routes/printers.py (REST) pass
  load and metadata fields separately without the unit completeness flag. The
  broadcast comparison includes state and rounded fill but omits exact grams,
  physical ID and channel flags. Changes to only those fields can be delayed.
- Under frontend/src, pages/PrintersPage.tsx uses snapmakerU1LoadState for the
  badge but uses tray_type for visual occupancy, remaining_weight for grams and
  effectiveFill for the bar. FilamentHoverCard receives the same profile and fill.
  utils/amsHelpers.ts can select a populated fallback for full TV. Compact cards
  check active tool and print state, but tool selection alone cannot prove loading.
  PrintFarmMonitorPage detail lists inventory or tray data without a presence gate.
  Farm Command Center stock alerts are inventory-wide and should stay that way.
- api/routes/spoolman_inventory.py checks snapshot completeness and detection for
  unassigned U1 slots. Missing detection can pass as empty even with complete IDs.
  components/SpoolmanScanDialog.tsx displays material independently of occupancy.
  Retained IDs must keep replacement safeguards. No assignment was attempted.

### Correction implemented and approved

U1 REST and WebSocket trays carry nullable sensor detection, classified presence and
per-slot assignment validity. Legacy status fields remain available. Status broadcast
deduplication includes the U1 presence, assignment ID and exact weight fields.
QR preview and confirmation check occupancy independently of the four-ID snapshot and
retain the fingerprint and replacement acknowledgment checks. A confirmed same-ID
request can return a no-op without a printer write when its preview is still valid.

The dashboard, popover, both monitor layouts, compact detail and QR slots share
the U1 presentation rules. An explicitly empty lane suppresses color, material,
weight and fill. An unloaded assigned lane shows the retained ID with inventory
details available separately. Unloaded, preloaded and uncertain lanes cannot
supply the active-filament fallback. Native reconciliation and deduction ownership
are preserved. Focused regressions passed, including existing Bambu, location-sync
and native deduction cases. See [project status](PROJECT_STATUS.md) for counts.

For hardware validation compare synchronized, sanitized before/after firmware UI,
feeder detection, channel state, task ID/type/color/existence, feeder grams, proxy
result and REST/WebSocket tray values. Check which ID and metadata persist and
whether firmware sends conflicting or missing signals during unload. The fixture
tests cannot establish the cause of the original production weight or the firmware
state vocabulary for every supported version.

## Fix on development, deployment unconfirmed

**U1 Filament Manager changes left location unchanged.** Production reportedly updated
filament details without moving the Spoolman location. The previous AMS event path missed
U1 status updates. Commit 5d6e74d3 adds connected-status synchronization and complete
snapshot checks and distinguishes physical IDs from synthetic tray IDs. This commit
is absent from the last reported production tag. Verify the installed version and
run [stage B](HARDWARE_TEST_PLAN.md) before classifying recurrence as a regression.

## Development reproduction and open questions

The following independent checks remain pending.

- The dialog registers a window keydown handler while mounted. It skips input and
  textarea targets for scan buffering. Test ordinary keyboard use on buttons, selects
  and other editable surfaces alongside rapid HID scans. Verify actual label paths.
- Confirmation reads printer_manager.get_status, which checks staleness and returns
  client.state. The route does not require a newer sample timestamp. Compare report
  timing with a fresh independent observation before relying on post-command freshness.
- Verify installed Extended Firmware capabilities, retained IDs after unload, RFID
  effects of clearing and recovery after reconnect. Stock command support is unknown.
  Scanner timing, touch layout, both Bambu variants and native writes remain unverified.
- QR parsing requires the exact /spool/show/<id> path with optional trailing slash.
  Check actual labels for prefixes, query strings or fragments before assuming support.
- CI push triggers cover main and dev. Verify checks separately for the feature branch.
- This checkout has origin only. Verify the upstream repository before comparing
  against upstream changes. No upstream Git remote was added during migration.
