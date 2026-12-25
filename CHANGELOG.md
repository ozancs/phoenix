# Changelog

## 0.5.0 - 2026-12-25

Recovery

- One button per step. Recovery starts with a choice: Guided or Auto pilot. Guided shows only the next button: lift and home, heat, prime, start printing. You no longer press Lift and park twice, type G28 or wonder who heats the nozzle.
- Auto pilot does the whole recovery after one confirmation, without priming. When the temperatures have settled it counts down 10 seconds, so that you can pick off ooze with tweezers. Cancel hands over to Guided at the step it had reached. It never starts by itself.
- A cold nozzle is warmed to 150 °C before the lift, so that it comes free of the part.
- Two checks instead of six: the part is stuck to the bed, and nothing is in the way.
- Recovery no longer refuses for unrelated reasons. Changed printer settings, a mesh that cannot be rebuilt exactly, unknown G-code state, a removed fan or heater and an object that cannot be excluded again are shown as warnings, and recovery goes on. It stops only when there is no recovery point, the file is missing or different, the printer is not supported, the saved position cannot be reached or is unknown, X/Y homing touched Z, or another print is running.
- Phoenix finds out by itself how to home X and Y. It reads a `homing_override` or G28 macro without running it, and goes past it when it would home Z, lower the nozzle or change the Z origin. A routine that still tries to go down is stopped before it moves. The question about G28 X Y is gone.
- While the nozzle hangs above the part, G28 with Z and probing are refused before anything moves, also with a Z probe on current Klipper.
- When Klipper shuts down in the middle of a lift, Phoenix no longer takes the height that the nozzle did not reach.
- After a Klipper restart or with the motors switched off in the middle of a recovery, the recovery is offered again instead of being blocked.
- Skew correction and thermal Z adjustment are restored, also several named sections on Kalico.
- A recovery that 0.4.x left unfinished is refused when X and Y cannot be homed, because the head may already have been parked.
- An unchanged G-code file is read only once, so the hot nozzle does not wait on the part for a large file.
- Waiting for temperatures no longer blocks the console. Cancel, Discard and the heater controls work meanwhile.
- A park point is no longer required.
- A print that stopped with an error and goes on with M24 is recorded again.

Recording

- A checkpoint about every 0.5 seconds, also in dense prints, with far less load on the printer and far less disk writing. New option `checkpoint_interval`; `save_interval` in existing configs is ignored, because older installers set it to 2 seconds.
- Recording no longer stops for the rest of a print because of skew correction, thermal Z adjustment, bed tilt, a mesh offset, an extra axis, a failed sample or a disk error.
- `[force_move]` is no longer needed.
- A damaged old record no longer blocks new prints.
- A print on an unsupported configuration no longer erases a waiting recovery.

For interfaces

- New commands `PHOENIX_RECOVER`, `PHOENIX_LIFT` and `PHOENIX_CANCEL`, new status objects `recovery` and `recording_warning`. Existing commands and status fields still work. `PHOENIX_PREPARE`, `PHOENIX_HEAT` and `PHOENIX_RESUME` now return at once, so watch `phase`. `PHOENIX_PREPARE` and `PHOENIX_CHECK` with a name of 0.4.x also print the recovery warnings to the console.
- `recovery.can` says what Phoenix accepts now. Nothing can be cancelled during a movement.

Going back to 0.4.x: it cannot read recovery records of 0.5. Finish or discard a waiting recovery first.

## 0.4.19 - 2026-12-22

- The empty-bed demo now offers Home X/Y after you confirm G28 X Y for recovery on a printer with a homing override. Keep remains available to skip homing.

## 0.4.18 - 2026-12-22

- Fix Lift and Park silently skipping XY homing when an older config contains an empty `home_xy_gcode` option. The saved G28 choice now runs `G28 X Y` after lifting. Explicit Off and custom routines are preserved.

## 0.4.17 - 2026-12-22

- Independent manual stepper moves keep recovery recording. Extra toolhead axes still disable recovery.
- Skip unavailable auxiliary fan and heater readings, removed accessories, invalid layer hints and failed UI queries without losing checkpoints.
- Allow inactive bed tilt and thermal Z correction with no residual offset. Recheck motion compatibility before returning from park.

## 0.4.16 - 2026-12-11

- Changing the printer configuration after a power loss no longer blocks recovery. Macros, heaters, fans, sensors, pressure advance and other modules may change. Recovery stops only when kinematics or stepper geometry (rotation distance, microsteps, gear ratio, step/dir pins, travel limits) changed, and the message names the changed section.
- Recovery homes X and Y after the lift and before parking (G28 X Y). A head moved by hand or a motor that skipped steps while the power was off no longer makes the print continue shifted. Z is still never homed. Printers with `homing_override` or a G28 macro answer once in the recovery pop-up (or `PHOENIX_HOME_XY MODE=G28|OFF CONFIRM=1`): G28 X Y homes only X and Y, or do not home X and Y. The answer is saved with the park point; no config edit or restart. `home_xy_gcode` and `home_xy: False` in `[phoenix]` still work. A bed mesh cleared by the homing macro is restored.
- A Klipper restart could shut the printer down with "'Phoenix' object has no attribute 'configfile'" when Moonraker asked for the status before Klipper was ready.
- Status: `home_xy` (g28, macro, off, needs_choice), `config_review_needed`, and phase `starting` before Klipper is ready.
- Records saved by 0.4.15 or older cannot show what changed. For them the recovery prompt offers "Config reviewed, prepare recovery" (`PHOENIX_PREPARE ACCEPT_CONFIG=1`).

## 0.4.15 - 2026-12-09

- An object excluded before the power loss is no longer partly printed after recovery. Klipper used to let its first five extrusion moves through after the restart. Objects excluded while paused, or after the last recovery point, are also excluded again.
- Recovery defines the print's objects again, so Mainsail, Fluidd and Voyager can still exclude objects after resuming.
- With `home_xy_gcode` and a `safe_z_home` Z hop higher than the recovery lift, recovery no longer stops with "XY homing macro changed Z". The head travels at the higher Z and lowers only above the park point. A homing macro that lowers Z, loses the Z position or rewrites it without moving Z (`homing_override` with `set_position_z`) still stops recovery; Phoenix checks the Z motor's own travel for this. The demo follows the same rule.
- Kalico `limited_corexy` and `limited_cartesian` printers are supported.
- A disabled idle timeout (Kalico `timeout: 0`) stays disabled during recovery.
- Clearer "recovery off" messages.
- Tested with simulated power cuts on real Klipper and Kalico in batch mode: Cartesian, CoreXY, Z endstop at max, probe homing, Z tilt, quad gantry level, adaptive meshes, chamber heater, firmware retraction, Mainsail pause macros, XY homing during recovery, a cut in the middle of an object, a print near the Z limit, a pause followed by a power cut, a second power cut after recovery, and file names with spaces.

## 0.4.14 - 2026-11-25

- Invalid layer-hook parameters disable recovery without interrupting the print.
- Phoenix setup, demo and recovery controls are ignored during a running print.
- Secondary notification and cleanup errors cannot escape the recording error handler. Auxiliary command observers preserve the original command and its safety errors.
- Print-end disk writes run outside the motion reactor and no longer wait for queued motion.
- Starting a new print retires an old parked recovery before startup homing. Actual recovery still forbids Z homing.
- Checkpoint capture reads G-code state directly without dispatching a G-code command.

## 0.4.13 - 2026-11-25

- An unused auxiliary manual stepper no longer prevents printing or recovery recording.
- A configured skew section is allowed while its correction factors are zero.
- Using a manual stepper during the print, registering a GCODE_AXIS, or activating skew correction disables recovery for that print with a clear message.
- Phoenix startup and recording failures no longer cancel the print. Previous recovery records are retired when a new print cannot be recorded.

## 0.4.12 - 2026-11-16

- Store the bed mesh once per print instead of in every recovery point. Large scan meshes no longer grow the recovery file to several MB every two seconds.
- Keep the printer's idle timeout from switching motors and heaters off while you clean and prime at the park point (up to `recovery_idle_timeout`, 60 min by default). The original timeout returns when recovery resumes, is discarded or stops.
- Earlier recovery points can only be chosen on the current layer, so the nozzle never descends into plastic printed later.
- A power loss while the print was paused now starts from the paused head position.
- Axes that are still homed when recovery is prepared use their real position instead of the saved estimate.
- The lift clears the tallest point printed so far (sequential prints). Near the top of the Z travel the clearance is reduced, down to 1 mm, instead of refusing.
- New `PHOENIX_HEAT` heats bed, chamber and nozzle to the saved temperatures without moving. New `PHOENIX_PRIME LENGTH=10` extrudes or retracts at the park point.
- Resuming heats the bed first, then the nozzle, so it does not ooze after cleaning. Chamber heaters are restored. Optional `bed_soak` waits after the bed reaches temperature.
- Objects excluded during the print are excluded again after recovery instead of stopping recording.
- A resume refused at the park point (for example after a jog) keeps the recovery available.
- The console recovery screen (Mainsail, Fluidd, KlipperScreen) shows the file, resume point and temperatures, offers heating, priming, same-layer point selection and Discard, and reopens with the error when a step fails.
- Errors name the Phoenix version. A startup macro that homes or probes is reported as a warning.
- Try the empty-bed demo and a supervised test print after updating.

## 0.4.11 - 2026-11-16

- Restore adaptive and unsaved bed meshes from complete recovery records without probing.
- Explain when an older record lacks the mesh needed after a restart.
- Install print hooks into the effective macro body when configuration files override the same macro.

## 0.4.10 - 2026-11-16

- Share the saved nozzle and bed temperatures with recovery interfaces so they
  can use the selected print record without asking you to enter temperatures again.
- Heating remains an explicit action; opening recovery does not enable heaters.

## 0.4.9 - 2026-11-15

- Discord announcements now include the release notes for the published version.
- Only new version tags send announcements; ordinary pushes stay quiet.
- No changes to printer behavior.

## 0.4.8 - 2026-11-15

- Send explicit Discord messages for version tags and main pushes, and verify
  that Discord returns a created message ID before reporting success.
- No changes to printer behavior.

## 0.4.7 - 2026-11-15

- Add Discord feed notifications for main-branch and version-tag pushes.
- No changes to printer behavior.

## 0.4.6 - 2026-11-15

- Simplify documentation to setup, compatibility, demo and recovery guides.
- Remove private-repository instructions and internal development documentation.
- No changes to printer behavior.

## 0.4.5 — 2026-11-10

- Introduce the Phoenix logo, a visual recovery overview and a shorter README.
  Add concise compatibility and recovery guides; refresh setup instructions.
- Remove internal handoff notes, Turkish documents and generated research output
  from the published tree. Simulation tools and tests remain available.
- When a print errors before the first checkpoint, show that no recovery point
  exists instead of offering an empty recovery flow. A fresh print can still
  replace the failed job automatically. Added a lifecycle regression test.

## 0.4.4 — 2026-11-04

- Park approval now tracks only effective XYZ minimum/maximum limits and kinematics.
  Speed, acceleration, stepper tuning and homing configuration edits no longer
  require repeated park approval. Full interrupted-print validation is unchanged.
- Adopt reviewed schema 1/2 profiles after checksum and current park/clearance
  bounds validation, without requiring another confirmation. Their old hashes
  cannot establish historical limits; schema 3 tracks future envelope changes.
  Unreviewed, corrupt and out-of-bounds profiles remain unapproved.

## 0.4.3 — 2026-11-03

- Park approval uses a separate geometry fingerprint (printer, steppers, travel
  limits, homing configuration, skew and thermal Z settings). PID tuning, saved
  meshes, print macros and unrelated plugin settings no longer invalidate it.
  Interrupted-print recovery continues to validate the complete configuration.
- Valid saved coordinates remain visible when a configuration change requires
  renewed approval, instead of silently falling back to phoenix.cfg defaults.
- Setup profiles use schema 2. An unchanged legacy profile migrates automatically;
  a legacy profile whose full configuration already changed needs one final review
  because it contains no separate geometry fingerprint. Corrupt or out-of-bounds
  profiles still cannot enable recovery. No printer movement is performed.

## 0.4.2 — 2026-11-02

- PHOENIX_START offloads G-code hashing, writer drain, replacement tombstones,
  journal fsync/replace and fence clearing to a disk worker. Klipper waits using
  reactor completion instead of blocking its event loop on disk operations.
- Pause the checkpoint producer while starting; publish recording only after both
  generations are durable. Preserve automatic replacement and duplicate-hook rules.
- Reject activation after shutdown or source-file replacement during the wait.
  I/O failures remain visible and do not falsely enable recovery recording.
- Log per-stage startup times and expose status.startup_timing. These are wall
  durations, not reactor-stall measurements or proof of a specific TTC cause.
- Added threading/lifecycle regression tests with blocked disk work. No printer
  settings were changed and no hardware Timer too close reproduction was performed.

## 0.4.1 — 2026-11-02

- A fresh virtual-SD print automatically supersedes pending/prepared/blocked
  recovery instead of failing at the end of PRINT_START after the prime line.
- Reopening the same filename counts as a new print; duplicate hooks in the same
  open file remain idempotent. Console-only START cannot discard an old recovery.
- Validate the new file/config first, replace journal generations and clear old
  selection/checklist/plan/fence state before recording the new job.
- Close the fallback recovery prompt and publish the new recording state.
- Regression tests cover pending/blocked recovery, invalid replacement, console
  commands and same-open-file error states. No hardware commands were executed.

## 0.4.0 — 2026-10-31

- Adds bounded read-only trapq evidence capture, session identity and explicit
  unavailable/pruned metadata; updates evidence at unchanged SD offsets.
- Adds acceleration-aware trajectory envelopes, multiple segment candidates,
  strict offline linear G-code indexing and evidence-based confidence classes.
- PHOENIX_ANALYZE and status.analysis expose uncertainty and validation failures;
  unknown physical position/bounds remain null. Real recovery motion is unchanged.
- Adds pinned upstream lookahead simulation (6,600 interruptions), inverse-homing
  sensitivity experiments (2,800), actual competitor matcher comparison and CI.
- Adds fault-injection/regression tests, source provenance, research report and
  separate hardware validation checklist. No physical/virtual-MCU success claim.
- Existing journals, two-module install/update paths and custom-homing demo retained.

## 0.3.2 — 2026-10-30

- Custom homing no longer leaves the demo without a Continue action. KEEP uses
  the existing valid home position; no homing macros are executed or bypassed.
- Standard homing retains the explicit XY option. Legacy demo commands choose
  KEEP automatically when custom homing is detected.
- UI status exposes available/chosen home modes and a keeping-position message.
  Completion explains that KEEP does not test real power-loss re-homing.
- Homing/position/checklist guards remain enforced; real recovery is unchanged.

## 0.3.1 — 2026-10-30

- Demo uses the reviewed park XY, validates it against travel limits, and labels
  the generated example park when setup is unfinished.
- Confirmed demo recovery lifts, homes XY, parks and returns; Z is never homed.
  Custom G28/homing overrides require review instead of being run or bypassed.
- Live action-prompt progress and native `demo.message` describe each movement,
  simulated warm-up, fan signal and return. Failures replace the progress screen.
- Part-fan signals now run at full power for two seconds each, with one second off.
  Previous speed is restored; absent standard fans produce a visible notice.
- Setup status uses the subscription timestamp for homing state. Regression tests
  verify unhomed → homed → current-XY save; [Voyager](https://github.com/ozancs/voyager-ui)'s mode toggle alone does not save.
- Native [Voyager](https://github.com/ozancs/voyager-ui) UI follow-up is documented separately; no [Voyager](https://github.com/ozancs/voyager-ui) files changed.
- Host tests pass; printer motion and native UI validation remain pending.

## 0.3.0 — 2026-10-30

- Setup now checks homing before offering park selection; explicit empty-bed home,
  bounded 1/10 mm XY jog and Save park and finish replace the raw setup report.
- Routine console JSON/events removed; DETAILS=1 remains for diagnostics.
- Human-readable action errors replace internal phase names. Normal printing needs
  no manual Phoenix commands; low-level hooks remain compatible.
- Adds PHOENIX_DEMO: bounded empty-bed movements, simulated interruption/checklist,
  park, pretend heat, three part-fan pulses, fan restoration and return to the same
  XYZ. No heaters, extrusion, real recovery journal or file-resume operations.
- Exposes setup affordances and separate demo state for native [Voyager](https://github.com/ozancs/voyager-ui) integration.
- Host tests cover unhomed controls, setup jog limits, no-motion menu opening,
  complete demo, fan failure restoration and 200 varied machine-limit examples.
  Real printer validation of this version remains pending.

## 0.2.0 — 2026-10-30

- Guided installer scans includes and previews changes, then backs up edited files.
- Automatically merges force_move, installs the include and connects unambiguous
  start/end macros. Missing or ambiguous macros remain explicit setup actions.
- Adds Moonraker Update Manager integration and printer-side read-only deploy-key
  support for the private repository. Access is verified before config writes.
- Adds PHOENIX_SETUP / PHOENIX_SETUP_GUIDE and an idle-only reviewed park profile.
  Profile persistence requires neither config editing nor SAVE_CONFIG/restart.
- Exposes structured setup progress for [Voyager](https://github.com/ozancs/voyager-ui) integrations.
- Handles duplicate start hooks without resetting a job; new files get new jobs.
- Local validation: 56 Python tests, 6 JavaScript tests and shell syntax checks.
  Real printer, Moonraker service and GitHub deploy-key authentication validation
  still require installation on a printer. No claim of hardware-tested recovery.

## 0.1.0 — 2026-10-30

- Initial experimental checkpoint journal, user-controlled recovery and [Voyager](https://github.com/ozancs/voyager-ui) contract.
