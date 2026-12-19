# Known issues

## Confirmed production symptoms reported by the operator

**U1 empty-slot display — open, first investigation after migration.** Following
physical unload, E0 showed Empty alongside black PLA, 25.6 g and a remaining bar.
Other loaded lanes showed In extruder. The installed build and underlying physical
spool ID were not captured here. No development reproduction or root cause established.

Start read-only. Compare sanitized Moonraker presence, loaded flags and
print_task_config.filament_spool_id against normalized trays, cached metadata,
native mirror, inventory lookup and rendered output at the same time. Compare
PrintersPage and FilamentHoverCard, Farm Monitor cards and detail, and SpoolmanScanDialog.
Check the scope of 5d6e74d3 independently. Build fixtures for three distinct cases.

| Observation | Expected behavior |
| --- | --- |
| Unloaded, complete explicit unassignment | No stale color, material, weight, percentage or bar |
| Unloaded, valid retained physical ID | Show unloaded state separately from inventory assignment |
| Missing or malformed report | Preserve assignment and location, communicate uncertainty |

Retained firmware assignment, cached data, normalization and UI fallback are hypotheses.
Never clear inventory based on the sensor. Report reproduction, evidence, cause or
remaining uncertainty, proposed files and regression coverage before implementing.

## Fix on development, deployment unconfirmed

**U1 Filament Manager changes left location unchanged.** Production reportedly updated
filament details without moving the Spoolman location. The previous AMS event path missed
U1 status updates. Commit 5d6e74d3 adds connected-status synchronization and complete
snapshot checks and distinguishes physical IDs from synthetic tray IDs. This commit
is absent from the last reported production tag. Verify the installed version and
run [stage B](HARDWARE_TEST_PLAN.md) before classifying recurrence as a regression.

## Development reproduction and open questions

No new application bug was reproduced during migration. The following require validation.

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
