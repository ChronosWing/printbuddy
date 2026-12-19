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

**Hold release and cutover.** Review the corrected preview and preserve diagnostics
before any future authorized deployment. Follow the [hardware plan](HARDWARE_TEST_PLAN.md)
for Phase 6. The candidate's exact runtime stall frame is still unknown.
