import type { AMSTray } from '../api/client';

export type U1Presence = 'loaded' | 'preloaded' | 'detected' | 'absent' | 'changing' | 'unknown';

type U1FilamentReport = Partial<Pick<AMSTray, 'u1_presence' | 'u1_assignment_known' |
  'spoolman_spool_id' | 'filament_detected' | 'loaded_to_extruder' | 'loaded_to_feeder'>>;

export function classifyU1Filament(report?: U1FilamentReport, connected = true) {
  const id = report?.spoolman_spool_id;
  const spoolId = typeof id === 'number' && Number.isSafeInteger(id) && id > 0 ? id : null;
  const assignmentKnown = report?.u1_assignment_known ?? (spoolId !== null);
  // Older status responses can establish positive presence, but their false
  // detection flag may also represent a missing sensor.
  const legacyPresence = report?.filament_detected === true
    ? report.loaded_to_extruder ? 'loaded' : report.loaded_to_feeder ? 'preloaded' : 'detected'
    : 'unknown';
  const presence = connected ? report?.u1_presence ?? legacyPresence : 'unknown';
  const present = presence === 'loaded' || presence === 'preloaded' || presence === 'detected';
  const empty = presence === 'absent' && assignmentKnown && spoolId === null;
  const retained = presence === 'absent' && assignmentKnown && spoolId !== null;
  const label = {
    loaded: 'In extruder', preloaded: 'Preloaded', detected: 'Detected',
    absent: empty ? 'Empty' : retained ? 'Unloaded' : 'Status uncertain',
    changing: 'Filament moving', unknown: 'Status uncertain',
  }[presence];
  const assignmentLabel = assignmentKnown && spoolId !== null ? `Assigned spool #${spoolId}`
    : spoolId !== null ? `Reported spool #${spoolId}`
    : assignmentKnown ? present ? 'No Spoolman assignment' : null
    : 'Assignment unknown';

  return { presence, present, empty, retained, label, assignmentLabel, spoolId, assignmentKnown };
}
