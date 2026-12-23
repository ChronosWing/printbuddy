# PrintBuddy fork status

Verified 2026-12-19 against ChronosWing/printbuddy. The application checkpoint before migration was
`feat/spoolman-location-sync` at `5aaef4861b09c1fe9b1b14386e6db984a79f0b28`.
The live branch and clean checkout matched, zero ahead or behind before documentation.
At that checkpoint the branch was five commits ahead of main (`2d1e11ed`, tag `v0.2.5.3-u1.2`).
No later development commits or tag containing this tip were found. The installed
release, firmware and service versions remain unknown. Only origin was configured
in the fresh clone. The upstream project is vmhomelab/printbuddy.

## Completed work

| Phase | Commit | Verified scope |
| --- | --- | --- |
| 1 | No separate commit identified | Architecture audit reported in handoff. See [current architecture](ARCHITECTURE.md). |
| 2 | c851b225 | Responsive TV grid, pagination and touch overlays |
| 3 | bbb6f8b0 | Shared physical spool parser and scan lookup in both farm views |
| Separate fix | 5d6e74d3 | Connected U1 status reconciliation, snapshot validation and physical ID display |
| 4 | bd5b32e9 | Confirmed QR assignment, replacement checks and separate provider outcomes |
| 5 | 5aaef486 | Display-only filament description deduplication |

The [earlier U1 notes](snapmaker-u1.md) record a historical development base and firmware.
Use the revision above for this work. The upstream branching instructions in CONTRIBUTING.md
do not identify this fork's active feature branch.

## Evidence and readiness

Migration checked history, code, test cases, workflows and whitespace. No application suites
or hardware tests were run during migration. Prior handoff reports focused frontend checks
for compact mode, mocked backend and frontend coverage for location sync and assignment,
and 40 focused frontend passes at phase 5. It reports passing TypeScript, build and diff
checks, two existing ESLint warnings with zero errors and a bundle-size warning.
These results have not been independently rerun. CI targets pushes and PRs to main/dev
and manual dispatch. A feature branch push alone does not establish a passing run.

## U1 empty-slot correction

The correction follows migration commit b2f46269 on feat/spoolman-location-sync.
The [investigation and verification](KNOWN_ISSUES.md) cover U1 presence, assignment
validity, dashboard and monitor presentation, and QR occupancy checks. Physical
unloading keeps the firmware assignment and location. Display state has no effect
on inventory deductions. No migration is needed.

Focused validation on 2026-12-19 passed 112 backend tests and 173 frontend tests.
TypeScript, Ruff lint, ESLint, build and diff checks passed. ESLint and the build
reported the existing hook and bundle-size warnings. Browser fixtures covered the
dashboard, retained-assignment popover, compact detail and blocked QR destination
in light and dark themes. Compact captures used 1024 × 600. Visual review approved
the correction with one final adjustment. All four U1 dashboard slot cards now
stretch to the same height while retaining their existing grid and styling.
Seven focused U1 dashboard tests passed after the adjustment.

## Phase 6 cutover findings and U1 synchronization correction

Preview 7ef039ea passed the isolated startup rehearsal. The live candidate
completed startup and sent initial WebSocket status for three printers before
its health requests timed out. Rollback restored v0.2.5.3-u1.2 and passed
health and SQLite integrity checks. Live hardware validation has not begun.

The native status callback could synchronously poll Moonraker via the location
sync service and emit another status callback. The correction consumes fresh
cached samples and serializes native work per printer. It processes the initial
cache after Spoolman startup on a background task. See [known issues](KNOWN_ISSUES.md)
for the confirmed feedback path and the limits of the runtime evidence.

Focused validation passed 114 backend tests across location sync, status
broadcast, confirmed assignment, native inventory and the Moonraker provider.
Ruff lint and diff checks passed. No live validation was performed.

## Shared Moonraker status blocking correction

The c08e2970 candidate reached readiness but rolled back on the first
five-second HTTP probe timeout. Its saved Docker check had succeeded in
8.02 seconds. After rollback, the stable release watchdog captured
synchronous Moonraker spool inventory I/O on the event loop. The
[known-issues entry](KNOWN_ISSUES.md) records the trace and the limits of
the candidate evidence.

The status readers used by async REST and WebSocket handlers now share
one Moonraker worker refresh per printer. The worker collects into a
private snapshot. The event loop publishes completed, still-current results
and dispatches callbacks. Native reconciliation remains cache-only. Tests
held a Moonraker inventory response open while HTTP health responded, joined
concurrent readers to one refresh, and covered cancellation, replacement,
refresh errors and post-command confirmation.

Focused validation passed 277 service and API tests plus 29 selected route
and support checks. Ruff lint and diff checks passed.

The five-minute stable baseline returned HTTP 200 and Docker healthy
at six one-minute samples. Total times were 1.653, 4.883, 0.008, 0.003,
2.146 and 0.004 seconds. No 30-second timeout occurred. For any separately
approved deployment, keep a five-minute readiness window and a separate
five-minute stability window. Probe locally every 30–60 seconds with a
30-second deadline. Save diagnostics at the first miss. Treat responses over
10 seconds as degraded. Fail on two consecutive HTTP failures or Docker
remaining unhealthy across two checks.

## Phase 6 scanner assignment lookup correction

Production 6eac7906 completed its five-minute cutover stability window on
2026-12-23. Physical validation found that the scanner omitted native U1
assignments even when the firmware and the native mirror agreed. The
single-spool inventory response now includes stored native and PrintBuddy
bindings without polling printers. The shared scanner distinguishes binding
source and leaves filament presence to the live printer display.

Confirmation now rejects a spool already assigned to another toolhead in
the same U1's complete status report. Same-slot no-op and cross-printer
protection remain intact. The correction is pending preview and physical
validation. See [known issues](KNOWN_ISSUES.md). Return to Inventory remains
outside this change. Focused validation passed 24 backend and 23 frontend
tests, TypeScript, Ruff, ESLint and diff checks. No production deployment
was made for this correction.
