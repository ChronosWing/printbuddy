# Phase 6 hardware validation

All stages pending. Record date, revision, software and firmware versions, anonymized
device class, expected and actual observations, pass/fail/blocked and sanitized evidence.
Keep raw logs, backups, identifiers and access details private. Stop on unexpected
writes, ambiguous ownership or unsafe state. Obtain authorization before live actions.

## A. Establish isolation

Read installed version and image digest, Git revision and firmware capabilities.
Inspect any test container's image, mounts, database, credentials, network access,
restart policy, background workers, printer subscriptions and sync flags without
printing secrets. A separate port cannot prevent duplicate deductions or location writes.

Start with offline fixtures, disposable database and isolated Spoolman data with
production access blocked. Rehearse recovery from backups of configuration and database
before authorized changes. For live testing reserve an idle device and test spool.
Verify exactly one writer for assignment, location and consumption across all instances,
including firmware. If isolation requires production changes, stop for separate approval.
Agree on rollback and authorize the specific deployment and actions before proceeding.

## B. Firmware-driven location change (priority)

With sync enabled, record old and new IDs and locations. Change via firmware Filament
Manager. Compare complete Moonraker report, PrintBuddy status, native mirror and actual
Spoolman location. Verify old location clears only when managed and no longer bound.
Test explicit removal separately with approval for possible RFID effects. Simulate
partial reports, duplicates, conflicting bindings and user edits offline. Check startup,
disconnect and reconnect preserve valid data and converge after a complete report.

## C. Scanner and labels

Print built-in Spoolman labels and inspect decoded text locally. Match physical IDs
and inventory details via HID plus Enter and manual entry. Repeat scans, change focus,
test ordinary typing and closing/reopening. Reject filament and location codes,
malformed data and unsupported URLs without navigation. Check archived and missing spools.

## D. Native U1 assignment

Use a supported idle lane and authorized spool. Scan, choose printer and lane, physically
load and confirm. Compare firmware UI, fresh Moonraker report, native mirror and location.
Require no local competing mapping. Test acknowledged replacement, reset on refresh or
destination change, same-ID no-op and stale preview. Simulate timeout and location failure
offline first. Require no blind retry or rollback of confirmed firmware state.

## E. Bambu assignment

Exercise both P1S AMS and A1 AMS Lite with discovered slots. Verify empty, replacement,
physical acknowledgment, no-op and persistence. Compare MQTT transmission with observed
device metadata and location independently. Simulate partial failures and blocked printing,
paused, disconnected and incomplete states without commanding active printers.

## F. Touch and desktop

On a Raspberry Pi touchscreen at 1024 × 600 check six positions, then check two at
800 × 480. Vary printer count and pagination. Check long names, both themes, legibility,
touch targets, thumbnails, progress, temperatures and known versus unknown active filament.
Exercise detail, alerts, projects and activity overlays, scrolling, Close, scan focus,
replacement confirmation and fixed footer. Compare desktop Command Center and large TV mode.

## G. Release review

Run ./test_backend.sh and ./test_frontend.sh from the root. Include backend/tests
integration/test_confirmed_spool_assignment.py, services/test_spoolman_location_sync.py
and unit/services/test_u1_spoolman_inventory.py. Include frontend scanner, monitor,
printer and description tests. Check Ruff lint and format, TypeScript, ESLint, Vitest,
frontend npm run build and git diff --check. Review .github/workflows/ci.yml and
docker-publish-fork.yml before release. Verify database compatibility on a copy,
Bambu regressions, single deductions including interrupted prints, and location guards.
Record warnings, hardware evidence and limitations. Prepare release notes and rollback
to the previous image and compatible backup. Obtain explicit approval before merge,
tag, publication or deployment.

## Return to Inventory

Validate with an authorized idle printer and isolated test spool. Record the
firmware build, channel ID, Spoolman reusable RFID link, current location,
remaining weight and consumption history before and after. On U1, first unload
and physically remove the spool and confirm that the firmware assignment
remains. Verify the return command clears only the selected lane and that a
complete post-command report precedes mirror and location changes. Check both
a lane where the firmware still reports a UID and one where it reports no UID.
On Bambu, verify standard AMS, AMS Lite and external holders with a retained
stored mapping. Check an opted-in managed location and a manually edited
location. Validate physical acknowledgment and all three UI entry points.
