// Phoenix API v1 helpers. No network connection, Vue state or printer credentials.
// Voyager supplies its existing Moonraker transport and printer-scoped store.
// The six checks of 0.4.x; 0.5 accepts them and needs only bed_attached and path_clear.
export const CHECKS = Object.freeze([
  'bed_attached', 'axes_unmoved', 'plate_unmoved', 'nozzle_free',
  'path_clear', 'uncertainty_accepted',
]);
export const RECOVERY_CHECKS = Object.freeze(['part_attached', 'path_clear']);

export function parsePhoenixEvent(line) {
  const prefix = '// phoenix:event ';
  if (typeof line !== 'string' || !line.startsWith(prefix) || line.length > 4096) return null;
  try {
    const event = JSON.parse(line.slice(prefix.length));
    return event?.api_version === 1 && typeof event.event === 'string'
      && typeof event.phase === 'string' ? event : null;
  } catch {
    return null;
  }
}

export function checkCommand(item, checked) {
  if (![...CHECKS, ...RECOVERY_CHECKS].includes(item) || typeof checked !== 'boolean') throw new Error('Invalid checklist input');
  return `PHOENIX_CHECK ITEM=${item} VALUE=${checked ? 1 : 0}`;
}

export function selectCommand(index) {
  if (!Number.isSafeInteger(index) || index < 0) throw new Error('Invalid checkpoint index');
  return `PHOENIX_SELECT INDEX=${index}`;
}

export function canPrepare(status) {
  return status?.api_version === 1 && status.phase === 'detected' && !status.busy
    && status.profile_ready && CHECKS.every((key) => status.checks?.[key] === true);
}

export function canResume(status, cleaned, pathClear) {
  return status?.api_version === 1 && status.phase === 'prepared' && !status.busy
    && cleaned === true && pathClear === true;
}

export function prepareCommand(status) {
  if (!canPrepare(status)) throw new Error('Recovery preparation is not ready');
  return 'PHOENIX_PREPARE';
}

export function resumeCommand(status, cleaned, pathClear) {
  if (!canResume(status, cleaned, pathClear)) throw new Error('Recovery resume is not ready');
  return 'PHOENIX_RESUME CLEANED=1 PATH_CLEAR=1';
}

// Phoenix 0.5: status.recovery.can says what the printer accepts now.
function allow(status, action) {
  if (status?.api_version !== 1 || status.recovery?.can?.[action] !== true) {
    throw new Error('Recovery does not accept this step now');
  }
}

// Auto pilot moves and heats by itself: confirmed means that a person said the
// part is stuck to the bed and nothing is in the way.
export function recoverCommand(status, mode, confirmed = false) {
  allow(status, 'recover');
  if (mode === 'guided') return 'PHOENIX_RECOVER MODE=GUIDED';
  if (mode !== 'auto' || confirmed !== true || status.recovery.autopilot_available !== true) {
    throw new Error('Auto pilot is not available or not confirmed');
  }
  return 'PHOENIX_RECOVER MODE=AUTO CONFIRM=1';
}

const STAGE_COMMANDS = Object.freeze({
  lift: 'PHOENIX_LIFT', heat: 'PHOENIX_HEAT', resume: 'PHOENIX_RESUME', cancel: 'PHOENIX_CANCEL',
});

export function stageCommand(status, action) {
  if (!Object.hasOwn(STAGE_COMMANDS, action)) throw new Error('Invalid recovery step');
  allow(status, action);
  return STAGE_COMMANDS[action];
}

export function primeCommand(status, length) {
  allow(status, 'prime');
  if (!Number.isFinite(length) || length === 0 || Math.abs(length) > 50) throw new Error('Invalid prime length');
  return `PHOENIX_PRIME LENGTH=${length}`;
}

export function setupProfileCommand(status, { x, y, clearance, useCurrent = false, confirmed = false }) {
  if (status?.api_version !== 1 || status.phase !== 'idle' || status.busy || confirmed !== true
    || status.setup?.can_edit === false) {
    throw new Error('Setup requires idle state and explicit profile confirmation');
  }
  if (useCurrent && status.setup?.can_use_current === false) throw new Error('Home before selecting the current park point');
  const values = useCurrent ? [] : [x, y];
  if (values.some((value) => !Number.isFinite(value))) throw new Error('Invalid park coordinates');
  if (!Number.isFinite(clearance) || clearance <= 0) throw new Error('Invalid clearance');
  return `PHOENIX_SETUP_PROFILE ${useCurrent ? 'USE_CURRENT=1' : `X=${x} Y=${y}`} CLEARANCE=${clearance} CONFIRM=1`;
}

export function createAlertObserver(onAlert) {
  const seen = new Set();
  return (printerKey, status) => {
    if (!printerKey || status?.api_version !== 1) return;
    if (!['detected', 'blocked'].includes(status.phase)) return;
    const key = JSON.stringify([printerKey, status.job_id, status.phase, status.error]);
    if (seen.has(key)) return;
    seen.add(key);
    onAlert({
      key, printerKey, jobId: status.job_id, phase: status.phase,
      title: status.phase === 'blocked' ? 'Recovery needs attention' : 'Interrupted print detected',
      hint: status.error || 'Possible power loss or restart. Review the print before recovery.',
      // The caller opens its wizard. A notification must NEVER run a printer command.
      action: 'open_phoenix',
    });
  };
}
