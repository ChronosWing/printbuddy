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

## Phase 6 candidate lost health after startup

On 2026-12-19, the 7ef039ea preview passed an isolated startup against a
restored database with networking disabled. In production it reached the end
of initialization and sent WebSocket status for three printers. The health
probe later timed out and Docker marked the container unhealthy. Rollback
restored v0.2.5.3-u1.2 and its database. The restored build took about 68
seconds to finish startup. The candidate's final Docker probe output and
watchdog stack were unavailable after container removal.

**Confirmed source defect.** The candidate's U1 status callback called native
synchronization before status deduplication. The service read status through
Moonraker's synchronous polling path, which emitted another callback. This
could repeat even when assignments were unchanged. The failed deployment's
retained database confirmed U1 location sync was enabled and native rows had
been mirrored. Reconciliation could also poll Moonraker while examining
firmware-owned bindings.

**Runtime attribution remains provisional.** The feedback loop can block the
event loop and is consistent with the observed health timeout. The exact
stalled call was not captured. Both images logged a Spoolman read error before
successful auto-connect. Those requests use async I/O and reconciliation
catches the error. The errors alone do not establish the cause of the stall.
The isolated rehearsal could not exercise the live callback path.

**Correction.** Native synchronization uses the delivered sample and cached
status. Missing, disconnected, stale or superseded Moonraker samples cannot
replace the mirror. A per-printer lock covers mirror commit and reconciliation.
An unchanged binding avoids reconciliation. A background startup pass picks up
fresh U1 samples received before Spoolman connected. Existing completeness,
ownership, location-clear and native deduction safeguards remain in place.

Before a future authorized cutover, retain timestamped health output, Docker
stderr and any watchdog stacks before cleanup. Separate a bounded startup
window from a post-start stability check and allow rollback readiness to
cover the observed startup time.

## Shared Moonraker status I/O blocks the event loop

The corrected preview c08e2970 served initial WebSocket status and passed
a Docker readiness probe in 8.02 seconds. A separate five-second HTTP probe
timed out while Docker still reported healthy, triggering rollback. The
short candidate run captured no recurring native feedback, Spoolman read
error or watchdog stack. The call behind that timeout remains unconfirmed.

The restored stable watchdog captured AMS location reconciliation calling
get_status, then check_staleness, Moonraker status refresh and the synchronous
Spoolman proxy read. The cache-only correction removes the reconciliation
trigger. The underlying HTTP calls also run on ordinary REST and WebSocket
status reads in both revisions. Those readers can therefore delay unrelated
requests to the same FastAPI event loop.

The targeted correction offloads those Moonraker reads and shares a refresh
among concurrent readers. A detached snapshot is published on the event loop
only if no disconnect or newer synchronous state update superseded it. Native
assignment confirmation requires a refresh started after the command. Legacy
synchronous command flows retain their existing confirmation semantics.

The five-minute stable baseline recorded six HTTP 200 responses, all with
Docker healthy. Total latency ranged from 0.003 to 4.883 seconds. No
correlated watchdog or Spoolman errors appeared in that window. See
[project status](PROJECT_STATUS.md) for the revised deployment probe policy.
A healthy baseline does not exclude longer stalls during reconnect or live
inventory activity.

## Scanner omitted retained U1 assignments

Physical validation on production 6eac7906 showed an unloaded toolhead and
a loaded toolhead with valid physical spool IDs in Farm Monitor. Both IDs
were present in the native mirror. The scanner displayed “No known
assignment” because the single-spool response had no binding data and the
separate assignment list covers PrintBuddy-managed rows only.

The correction adds stored assignment details to the single-spool response
and keeps the existing assignment-list endpoint unchanged. A firmware mirror
entry reports a retained assignment even when no filament is loaded. It
does not establish current physical presence. Preview and confirmation
continue to use live occupancy. Confirmation now rejects reuse on another
toolhead of the same U1 using its complete firmware report, even when the
mirror has not caught up. Cross-printer protection and same-slot no-op
behavior remain intact. The correction is pending live validation.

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

## Return to Inventory hardware validation pending

The reviewed U1 Extended Firmware implementation clears the lane with
`SET_SPOOL_ID LANE=E<n> SPOOL_ID=0`. When the firmware sees a usable
`CARD_UID`, it also schedules removal of that UID from matching Spoolman spool
records. With no usable UID, the reviewed code skips reusable RFID unlinking.
That code changes Spoolman metadata and leaves the physical RFID tag and spool
record intact. The confirmation warns that a later scan may need relinking.
The installed firmware revision, its UID retention after physical removal and
the asynchronous unlink outcome still require physical verification.
[Firmware change #804](https://github.com/paxx12-snapmaker-u1/SnapmakerU1-Extended-Firmware/pull/804)

A missing, disconnected or incomplete post-command report leaves the outcome
unverified. Confirm the current printer assignment before taking another action.
A separately failed or deferred location update leaves the verified assignment
removal in place. Check Spoolman if its reported location needs attention.

Bambu automatic AMS synchronization can already remove a mapping after an empty
report. If that happens first, Return to Inventory reports the changed binding
and declines to operate on it. For external holders that report no occupancy
sensor value, physical removal depends on explicit operator confirmation.

## Filament changes blocked after completed prints

Production a6c952ba rejected assignment and Return to Inventory with "Printer
is FINISH" for an unloaded U1 toolhead with a retained spool. Only IDLE was
eligible. The correction allows IDLE and FINISH and keeps every other state
blocked. It is pending live validation.

For Bambu printers a finished state is visible before usage reporting runs, so
the provider now holds slot bindings from before that state is published until
reporting finishes. Held requests return "Finalizing the previous print's
filament usage". The hold covers confirmed assignment and return, direct assign
and unassign, manual and automatic AMS sync, and tag link and unlink. It has no
timeout. It is kept in memory in one process.

The hold does not cover these cases.

- U1 native consumption is firmware-owned and takes no hold.
- PrusaLink, Elegoo and Moonraker loaded-spool accounting takes no hold.
- Switching inventory mode, cleanup of a binding to a deleted spool, general
  spool edits, archive or delete, edits made directly in Spoolman and the
  internal (non-Spoolman) inventory are not held.
- A request already writing when a print both starts and finishes within that
  write completes before usage is resolved and can affect which spool is used.
- A completion that hangs keeps bindings blocked until PrintBuddy restarts.
  A restart loses the unreported usage.
- Tag link and unlink and sync-all are rejected while any printer's usage is
  being reported, because a tag change can affect any printer.
- The completion WebSocket broadcast has no application timeout. A stalled
  client can delay usage reporting and keep the hold.
- If MQTT message processing fails before completion is dispatched, the previous
  state is restored and the hold released. That print's usage is not reported
  unless a later report dispatches it.

## Existing consumption tracking defects

Found by source review while adding the completion hold. None is changed by it.

- `report_usage` deletes and commits the `ActivePrintSpoolman` row before it
  resolves spools and writes to Spoolman. A failure after the commit loses the
  deduction. A missing row does not show that a deduction succeeded.
- A failed Spoolman deduction is not retried.
- Rows for prints whose completion never fires, such as after a restart once the
  print has ended, are never reported or removed. No recovery sweep exists.
- Usage reporting resolves some spools from current slot bindings, not from the
  spool bound when the print started. Changes made during a print affect it.

## Synchronous Moonraker reads and native verification

- Failure detection and native U1 verification now read status through the
  shared off-loop refresh. This does not keep the event loop responsive on its
  own. A synchronous reader arriving while that refresh runs waits for its lock
  on the event loop, blocking everything until the refresh ends, and then does
  its own read there.
- Synchronous readers remain: callers of `get_status`, `is_connected` and
  `get_all_statuses`, including the print scheduler, dispatch, usage tracking
  and location sync. Such a read also discards any refresh in flight.
- Verification makes up to six attempts and waits at most 20 seconds, then
  reports unverified. That does not mean the command failed. The deadline
  cannot fire while a synchronous caller blocks the event loop.
- The reads before a command have no deadline. A request can hold its binding
  locks while a slow or trickling response continues.
- The cause of the production verification failure was not logged. A discarded
  refresh reproduces it locally, but that is not proof.

### Future Moonraker async cleanup

- The synchronous status readers listed above.
- Print-start and print-end handling requests file metadata synchronously on
  the event loop.
- The U1 assignment command and the firmware support check before it are sent
  synchronously on the event loop.
