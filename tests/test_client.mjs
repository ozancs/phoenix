import test from 'node:test';
import assert from 'node:assert/strict';
import { CHECKS, parsePhoenixEvent, checkCommand, selectCommand, createAlertObserver,
  canPrepare, prepareCommand, recoverCommand, stageCommand, primeCommand, resumeCommand,
  setupProfileCommand } from '../integrations/voyager/phoenix-client.mjs';

test('malformed/unrelated/future-version events are ignored', () => {
  for (const line of [null, 'hello', '// phoenix:event {', '// phoenix:event {"api_version":2}']) {
    assert.equal(parsePhoenixEvent(line), null);
  }
  assert.equal(parsePhoenixEvent('// phoenix:event {"api_version":1,"event":"ready","phase":"detected"}').phase, 'detected');
});
test('command builders refuse injected strings and invalid indexes', () => {
  assert.throws(() => checkCommand('bed_attached\nG28', true));
  assert.throws(() => checkCommand('bed_attached', 'yes'));
  for (const index of [-1, 1.5, NaN, '0\nG28']) assert.throws(() => selectCommand(index));
  assert.equal(selectCommand(2), 'PHOENIX_SELECT INDEX=2');
});
test('all checklist conditions and reviewed profile required', () => {
  const status = { api_version: 1, phase: 'detected', profile_ready: true, busy: false,
    checks: Object.fromEntries(CHECKS.map((key) => [key, true])) };
  assert.equal(prepareCommand(status), 'PHOENIX_PREPARE');
  for (const key of CHECKS) assert.equal(canPrepare({ ...status, checks: { ...status.checks, [key]: false } }), false);
  assert.equal(canPrepare({ ...status, busy: true }), false);
  assert.equal(canPrepare({ ...status, profile_ready: false }), false);
});
test('recovery steps are built only while the printer accepts them', () => {
  const status = (can, recovery = {}) => ({ api_version: 1, recovery: { can, ...recovery } });
  assert.equal(checkCommand('part_attached', true), 'PHOENIX_CHECK ITEM=part_attached VALUE=1');
  assert.equal(recoverCommand(status({ recover: true }), 'guided'), 'PHOENIX_RECOVER MODE=GUIDED');
  const auto = status({ recover: true }, { autopilot_available: true });
  assert.equal(recoverCommand(auto, 'auto', true), 'PHOENIX_RECOVER MODE=AUTO CONFIRM=1');
  assert.throws(() => recoverCommand(auto, 'auto'));
  assert.throws(() => recoverCommand(status({ recover: true }), 'auto', true));
  assert.throws(() => recoverCommand(status({ recover: false }), 'guided'));
  assert.throws(() => recoverCommand(auto, 'AUTO CONFIRM=1', true));
  for (const [action, command] of Object.entries({
    lift: 'PHOENIX_LIFT', heat: 'PHOENIX_HEAT', resume: 'PHOENIX_RESUME', cancel: 'PHOENIX_CANCEL' })) {
    assert.equal(stageCommand(status({ [action]: true }), action), command);
    assert.throws(() => stageCommand(status({}), action));
    assert.throws(() => stageCommand({ api_version: 1 }, action));
  }
  assert.throws(() => stageCommand(status({ constructor: true }), 'constructor'));
  assert.equal(primeCommand(status({ prime: true }), -2), 'PHOENIX_PRIME LENGTH=-2');
  for (const length of [0, 51, NaN, '10\nG28']) assert.throws(() => primeCommand(status({ prime: true }), length));
});
test('resume is a separate explicit action', () => {
  assert.throws(() => resumeCommand({ api_version: 1, phase: 'prepared' }, false, true));
  assert.throws(() => resumeCommand({ api_version: 1, phase: 'detected' }, true, true));
  assert.equal(resumeCommand({ api_version: 1, phase: 'prepared' }, true, true),
    'PHOENIX_RESUME CLEANED=1 PATH_CLEAR=1');
});
test('reconnect does not spam, printer and job changes still notify', () => {
  const alerts = [], observe = createAlertObserver((event) => alerts.push(event));
  const status = { api_version: 1, phase: 'detected', job_id: 'a' };
  observe('printer-1', status);
  observe('printer-1', status);
  observe('printer-2', status);
  observe('printer-1', { ...status, job_id: 'b' });
  observe('printer-1', { ...status, phase: 'recording' });
  assert.equal(alerts.length, 3);
  assert.equal(alerts[0].action, 'open_phoenix');
  assert.equal(alerts[0].title, 'Interrupted print detected');
});
test('setup profile requires explicit idle confirmation and finite coordinates', () => {
  const status = { api_version: 1, phase: 'idle', busy: false };
  const options = { x: 10, y: 20, clearance: 5, confirmed: true };
  assert.equal(setupProfileCommand(status, options), 'PHOENIX_SETUP_PROFILE X=10 Y=20 CLEARANCE=5 CONFIRM=1');
  for (const x of [NaN, Infinity, '10\nG28']) assert.throws(() => setupProfileCommand(status, { ...options, x }));
  assert.throws(() => setupProfileCommand({ ...status, phase: 'detected' }, options));
  assert.throws(() => setupProfileCommand(status, { ...options, confirmed: false }));
  assert.throws(() => setupProfileCommand({ ...status, setup: { can_edit: false } }, options));
  assert.throws(() => setupProfileCommand({ ...status, setup: { can_use_current: false } }, { ...options, useCurrent: true }));
  assert.equal(setupProfileCommand(status, { ...options, useCurrent: true }),
    'PHOENIX_SETUP_PROFILE USE_CURRENT=1 CLEARANCE=5 CONFIRM=1');
});
