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

**Hold release.** Phase 6 stages A–G are pending. Migration documentation approved.
Next, perform the [empty-slot investigation](KNOWN_ISSUES.md) read-only and report before
implementing. Establish isolation before prioritizing firmware-driven location tests,
then scanner, native and Bambu writes, touch testing and [release checks](HARDWARE_TEST_PLAN.md).
Record revision, observed results, remaining risks and next action after each phase.
