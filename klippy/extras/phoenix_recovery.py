"""Recovery of one interrupted print, from the offer to the running print.

Copyright (C) 2026 Phoenix for Klipper contributors
SPDX-License-Identifier: GPL-3.0-or-later

One stage machine serves the buttons of Guided and Auto pilot. Commands check
that they are allowed, set the stage and return. The reactor timer does the
rest: it watches the waits without holding the G-code lock and takes the lock
only for the two motion blocks.
"""
import copy
import inspect
import logging
import math

from .phoenix_core import HardStop, motion_settings, recovery_plan, run_disk_task, verify_file
from .phoenix_restore import EXCLUSION_SKIPPED, PrintState

BEFORE_LIFT = ("offer", "checks", "ready")
PARKED = ("parked", "heated", "primed")
MOVING = ("lifting", "homing", "parking", "returning")
WAITING = ("warming", "heating", "countdown")
PHASES = {"offer": "detected", "checks": "detected", "ready": "detected",
          "warming": "preparing", "lifting": "preparing", "homing": "preparing",
          "parking": "preparing", "parked": "prepared", "heating": "heating",
          "heated": "prepared", "primed": "prepared", "countdown": "prepared",
          "returning": "returning"}
CHECKS = ("part_attached", "path_clear")
# The six checks of 0.4.x. The interfaces of that time still send all of them.
LEGACY_CHECKS = {"bed_attached": "part_attached", "path_clear": "path_clear",
                 "axes_unmoved": None, "plate_unmoved": None, "nozzle_free": None,
                 "uncertainty_accepted": None}
# These say that the print may continue in the wrong place; a person has to look.
POSITION_WARNINGS = ("xy_not_homed", "xy_uncertain", "lift_interrupted", "z_unheld")
# Codes that recording stores with a checkpoint.
RECORDED_WARNINGS = {
    "skew": "This print uses skew correction, which cannot be restored on this Klipper.",
    "thermal_z": "This print uses thermal Z adjustment. It is restored, but after the printer cooled "
                 "down the print can still sit slightly off.",
    "bed_tilt": "This print uses bed tilt correction. A calibration that was not saved is lost after "
                "a restart.",
    "mesh_offset": "This print shifts the bed mesh with BED_MESH_OFFSET. The shift is not restored.",
    "extra_axis": "This print moves an extra axis (GCODE_AXIS). Its position is not restored.",
    "accessory_unreadable": "A fan or an extra heater could not be read. Its setting is not restored.",
}

STEP = 0.25  # Seconds between two looks at a wait.
WARM_ENOUGH = 2.  # A heater this close below its goal (degrees C) counts as reached.
EXTRA_HEATER_LIMIT = 600.  # A chamber may never get there; do not wait forever.
RECHECK_FILE = 10.  # Seconds between looks at a file that is missing or changed.
PRIME_LIMIT = 50.  # mm
POSITION_LOST = ("An older Phoenix version was moving the head when Klipper stopped, so its X and Y position is "
                 "unknown, and X and Y cannot be homed. If X/Y homing was switched off, allow it (home_xy: True "
                 "in [phoenix], or PHOENIX_HOME_XY MODE=G28 CONFIRM=1). Otherwise discard this recovery.")


class Recovery:
    def __init__(self, phoenix, job):
        self.phoenix, self.job = phoenix, job
        self.printer, self.reactor, self.gcode = phoenix.printer, phoenix.reactor, phoenix.gcode
        self.toolhead, self.move, self.vsd = phoenix.toolhead, phoenix.move, phoenix.vsd
        self.selected = 0
        self.stop = None  # HardStop that ended this recovery
        if job.get("blocker"):
            self.stop = HardStop(job["blocker"]["code"], job["blocker"]["text"])
        self.warnings = {}  # code -> text
        self.saved = PrintState(phoenix, job, self._warn)
        self.plan = self.mesh = self.route = self.z_frame = None
        self.inspected = False
        self.inspect_at = 0.
        self.unsaved = False  # The disk did not take the stage before the lift.
        self.has_lock = False  # A motion block runs; until then Cancel and Discard win.
        self._start_over()
        self.timer = self.reactor.register_timer(self._tick)

    def _start_over(self):
        self.stage, self.mode, self.error = "offer", None, None
        self.checks = dict.fromkeys(CHECKS, False)
        self.heated = self.primed = self.priming = False
        self.announced = set()  # Codes of the warnings that the console has shown.
        self.resume_when_heated = False
        self.countdown = self.deadline = None
        self.holding = {}  # Targets that the current wait relies on.
        self.slow = set()  # Extra heaters that ran into EXTRA_HEATER_LIMIT.
        self.soak_until = None

    def _warn(self, code, text):
        self.warnings[code] = text

    def close(self):
        """This recovery is over: discarded, or replaced by a new print."""
        self.halt()
        self.reactor.unregister_timer(self.timer)
        self.phoenix.restore_idle_timeout()

    # ---- state for interfaces ----

    @property
    def points(self):
        return self.job["checkpoints"]

    @property
    def point(self):
        """The checkpoint where the print continues."""
        return self.points[-1 - self.selected] if self.points else None

    @property
    def phase(self):
        return "blocked" if self.blocker else PHASES[self.stage]

    @property
    def busy(self):
        return self.has_lock and self.stage in MOVING or self.priming

    @property
    def off_the_print(self):
        """The nozzle has left the print, or is leaving it now."""
        return self.stage not in BEFORE_LIFT + ("warming",) and (self.stage != "lifting" or self.has_lock)

    @property
    def blocker(self):
        if self.stop is not None:
            return {"code": self.stop.code, "text": self.stop.text}
        if self.stage != "resumed" and self.phoenix.print_in_progress():
            return {"code": "print_running", "text": "Another print is running. This one can be "
                                                     "recovered only while nothing else prints."}
        return None

    @property
    def home_mode(self):
        """status.home_xy: how this recovery homes X and Y."""
        return "off" if self.inspected and self.route is None else self.phoenix.homing.mode

    def legacy_checks(self):
        return {name: check is None or self.checks[check] for name, check in LEGACY_CHECKS.items()}

    def autopilot_refusal(self):
        """Code and text of why Auto pilot is not offered; None twice when it is."""
        if self.blocker:
            return "blocked", self.blocker["text"]
        if not self.inspected:
            return "checking", "Phoenix is still checking the saved print."
        return next(((code, self.warnings[code]) for code in POSITION_WARNINGS if code in self.warnings),
                    (None, None))

    def new_warnings(self):
        """Texts of the warnings that this recovery has not announced yet."""
        codes = [code for code in self.warnings if code not in self.announced]
        self.announced.update(codes)
        return [self.warnings[code] for code in codes]

    def position_warnings(self):
        return [self.warnings[code] for code in POSITION_WARNINGS if code in self.warnings]

    def allowed(self):
        """What a person can press now."""
        guided, free = self.mode != "auto", self.blocker is None and not self.busy
        hot = guided and self.stage in ("heated", "primed")
        actions = {"recover": self.stage in BEFORE_LIFT, "lift": self.stage == "ready",
                   "heat": guided and self.stage == "parked", "prime": hot, "resume": hot,
                   "cancel": self._waiting() or self.stage in MOVING}
        return {name: free and value for name, value in actions.items()}

    def status(self):
        reason_code, reason = self.autopilot_refusal()
        return {"mode": self.mode, "stage": self.stage,
                "checklist": [{"id": name, "checked": self.checks[name]} for name in CHECKS],
                "warnings": [{"code": code, "text": text, "position": code in POSITION_WARNINGS}
                             for code, text in self.warnings.items()],
                "blocker": self.blocker,
                "autopilot_available": reason is None, "autopilot_reason": reason,
                "autopilot_reason_code": reason_code,
                "temps": self._temperatures(), "release_temp": self.release_temp(),
                "heated": self.heated, "primed": self.primed, "countdown": self.countdown,
                "autopilot_countdown": self.phoenix.autopilot_countdown,
                "can": self.allowed()}

    def _temperatures(self):
        saved = dict(self._heaters())

        def read(name):
            status = self.phoenix.object_status(name)
            return {"current": status.get("temperature", 0.), "target": status.get("target", 0.),
                    "saved": saved.get(name, 0.)}
        return {"nozzle": read("extruder"), "bed": read("heater_bed"),
                "extras": [dict(read(name), name=name) for name in saved
                           if name not in ("extruder", "heater_bed")]}

    # ---- commands; each returns at once or raises ValueError ----

    def _need(self, *stages):
        if self.blocker:
            raise ValueError(self.blocker["text"])
        if self.mode == "auto" and self.stage not in BEFORE_LIFT:
            raise ValueError("Auto pilot is running. Stop it first with PHOENIX_CANCEL.")
        if self.stage in stages:
            return
        if self.stage in ("offer", "checks") and "ready" in stages:
            raise ValueError("Confirm the two checks first: the part is stuck to the bed and "
                             "nothing is in the way.")
        if self.stage in BEFORE_LIFT:
            raise ValueError("Lift and park the nozzle first.")
        raise ValueError("This step is not available now (stage: %s)." % self.stage)

    def recover(self, mode, confirmed):
        self._need(*BEFORE_LIFT)
        if mode == "GUIDED":
            self.mode = "guided"
            self._enter(self._checklist_stage())
        elif mode != "AUTO":
            raise ValueError("Choose MODE=GUIDED or MODE=AUTO.")
        elif not confirmed:
            raise ValueError("Auto pilot moves and heats by itself. Confirm with CONFIRM=1 that the "
                             "part is stuck to the bed and nothing is in the way.")
        else:
            self._inspect_or_refuse()
            reason = self.autopilot_refusal()[1]
            if reason:
                raise ValueError("Auto pilot is not available: " + reason)
            self.checks = dict.fromkeys(CHECKS, True)
            self.mode = "auto"
            self._start_lift()

    def check(self, item, value):
        self._need(*BEFORE_LIFT)
        name = item.lower()
        if name not in CHECKS and name not in LEGACY_CHECKS:
            raise ValueError("Unknown checklist item")
        name = LEGACY_CHECKS.get(name, name)
        if name is not None:
            self.checks[name] = value
        self.mode = "guided"
        self._enter(self._checklist_stage())

    def _checklist_stage(self):
        return "ready" if all(self.checks.values()) else "checks"

    def select(self, index):
        self._need(*BEFORE_LIFT)
        if index >= len(self.points):
            raise ValueError("Checkpoint index out of range")
        if not self.phoenix.selectable(self.points[-1], self.points[-1 - index]):
            raise ValueError("That point is on a lower layer. Returning there would lower the nozzle "
                             "into plastic printed later; choose a point on the current layer.")
        self.selected = index
        self.checks = dict.fromkeys(CHECKS, False)
        self.inspect_soon()
        self._enter("offer" if self.stage == "offer" else "checks")

    def lift(self):
        self._need("ready")
        self._inspect_or_refuse()
        self._start_lift()

    def heat(self):
        self._need(*PARKED)
        self._start_heating()

    def prime(self, length):
        self._need(*PARKED)
        if not math.isfinite(length) or length == 0 or abs(length) > PRIME_LIMIT:
            raise ValueError("Choose LENGTH between -50 and 50 mm (negative retracts)")
        self.priming = True
        try:
            self.gcode.run_script_from_command("SAVE_GCODE_STATE NAME=__PHOENIX_PRIME")
            try:
                self.gcode.run_script_from_command("M83\nG1 E%.3f F240" % length)
            finally:
                self.gcode.run_script_from_command("RESTORE_GCODE_STATE NAME=__PHOENIX_PRIME")
            self.toolhead.wait_moves()
        finally:
            self.priming = False
        self.primed = self.primed or length > 0
        if self.stage in PARKED:  # Motors can have been switched off meanwhile.
            self._enter(self._parked_stage())

    def resume(self):
        """Heats first when needed, so that one command is enough for older interfaces."""
        self._need(*PARKED)
        saved = dict(self._heaters())
        hot = [name for name in ("extruder", "heater_bed") if name in saved]
        if self.heated and all(self._reached(name, saved[name]) for name in hot):
            for name in hot:
                self._heat_to(name, saved[name])  # It may have been switched off just now.
            self._enter("returning")
        else:
            self.resume_when_heated = True
            self._start_heating()

    def cancel(self):
        """End Auto pilot, the current wait or a movement that has not started."""
        if not self.allowed()["cancel"]:
            raise ValueError("There is nothing to cancel.")
        self.halt()
        self._enter(self.stage)

    def halt(self):
        """Fall back to the last resting stage in Guided; heater targets stay."""
        self.mode, self.resume_when_heated, self.countdown = "guided", False, None
        if self.stage in ("warming", "lifting"):
            self.stage = "ready"
        elif self.stage in WAITING + MOVING:
            self.stage = self._parked_stage()

    def _parked_stage(self):
        if not self.heated:
            return "parked"
        return "primed" if self.primed else "heated"

    def _enter(self, stage):
        self.stage, self.error = stage, None
        self.phoenix.stage_changed(stage)
        self.reactor.update_timer(self.timer, self.reactor.NOW)

    # ---- inspection: hard stops and warnings, without moving or heating ----

    def inspect_soon(self):
        self.inspected, self.inspect_at = False, 0.

    def _inspect_or_refuse(self):
        self.inspect()
        if self.stop is not None:
            raise ValueError(self.stop.text)

    def inspect(self):
        if self.job.get("blocker"):
            return
        point, stop = self.point, None
        try:
            if point is None:
                raise HardStop("no_checkpoint", "The print stopped before Phoenix saved a recovery point.")
            self.phoenix.check_supported()
            mesh, exact = run_disk_task(self.reactor, lambda: self._read_disk(point))
            plan = self._make_plan()
            warnings = self._find_position_warnings(plan)
            warnings.update(self._find_other_warnings(point, plan, exact))
        except HardStop as exc:
            stop = exc
        except OSError as exc:
            stop = HardStop("file_missing", "The G-code file cannot be read: %s." % exc)
        except (ValueError, KeyError, TypeError) as exc:
            stop = HardStop("record_invalid", "The saved record cannot be used: %s." % exc)
        if self.stage in MOVING or self.point is not point or self.job.get("blocker"):
            return  # Overtaken by a command while the file was read.
        changed = (stop and stop.code) != (self.stop and self.stop.code)
        self._set_stop(stop)
        self.inspected = True
        if stop is None and self.stage in BEFORE_LIFT:
            changed = changed or warnings != self.warnings
            self.mesh, self.plan, self.warnings = mesh, plan, warnings
        if changed:
            self.phoenix.stage_changed(self.stage)

    def _set_stop(self, stop):
        """The file can come back, so that kind of stop is looked at again."""
        self.stop = stop
        again = stop is not None and stop.code in ("file_missing", "file_changed")
        self.inspect_at = self.reactor.monotonic() + RECHECK_FILE if again else None

    def watch(self, eventtime):
        """Called by Phoenix's own timer while this recovery waits for a person."""
        if self.stage in MOVING or self.phoenix.print_in_progress():
            return
        if self.inspect_at is not None and eventtime >= self.inspect_at:
            self.inspect()
        if self.phoenix.recovery is not self:
            return  # Discarded, or replaced by a new print, while the file was read.
        homed = self.toolhead.get_status(eventtime).get("homed_axes", "")
        if (homed == "xyz" and self.stage not in MOVING and not self.unsaved
                and self.phoenix.head_at_rest(eventtime)):
            # A restart from here must know where the head was left.
            self.phoenix.note_head_position(list(self.toolhead.get_position())[:4])

    def _read_disk(self, point):
        """Check the file and rebuild the mesh. Runs on a worker: no Klipper calls."""
        verify_file(self.job["file"], self.vsd.sdcard_dirname, point["offset"])
        return self.saved.rebuild_mesh(point)

    def _make_plan(self):
        """Waypoints from where the head is now. Position and limits can still change
        until the lift starts, so the lift makes its own plan."""
        current, source = self.assumed_position()
        limits = self.toolhead.get_status(self.reactor.monotonic())
        heights = [point["machine_position"][2] for point in self.points]
        if self.job.get("max_z") is not None:
            heights.append(self.job["max_z"])
        plan = recovery_plan(current, self.point, self.phoenix.clearance,
                             self.phoenix.park if self.phoenix.profile_ready else None,
                             (limits["axis_minimum"], limits["axis_maximum"]), max(heights))
        return dict(plan, position_source=source)

    def assumed_position(self):
        """Machine position of the head and its source per axis: "live" while the axis
        is still homed, "paused" where the head was left after the last checkpoint
        (a pause, or a recovery that was interrupted), else "recorded"."""
        left_at = self.job.get("paused_position")
        position = list(left_at or self.points[-1]["machine_position"])[:3]
        source = dict.fromkeys("xyz", "paused" if left_at else "recorded")
        homed = self.toolhead.get_status(self.reactor.monotonic()).get("homed_axes", "")
        live = self.toolhead.get_position()
        for index, axis in enumerate("xyz"):
            if axis in homed:
                position[index], source[axis] = live[index], "live"
        return position, source

    def _find_other_warnings(self, point, plan, mesh_exact):
        """What cannot be restored, and what has changed since the print."""
        found = {}
        saved, now = self.job.get("motion_config"), motion_settings(self.phoenix.settings())
        if saved is None:
            found["config_changed"] = ("This record is from an old Phoenix version and cannot show "
                                       "whether the printer settings changed since the print.")
        elif saved != now:
            changed = sorted(key for key in set(saved) | set(now) if saved.get(key) != now.get(key))
            found["config_changed"] = "Changed since the saved print: %s." % ", ".join(
                "[%s]" % ("printer" if key == "kinematics" else key) for key in changed)
        if not mesh_exact:
            found["mesh_not_exact"] = ("The bed mesh of this print cannot be restored exactly. The "
                                       "closest one is used.")
        if set(point["gcode_state"]) != set(self.phoenix.save_gcode_state()):
            found["state_partial"] = ("Some saved G-code settings are unknown to this Klipper version. "
                                      "The known ones are restored.")
        missing = self.saved.missing_accessories(point)
        if missing:
            found["accessory_missing"] = ("No longer on this printer, so not restored: %s."
                                          % ", ".join(missing))
        lost = [name for name in self.saved.excluded_objects(point) if not self.saved.can_exclude(name)]
        if lost:
            found["exclusion_skipped"] = EXCLUSION_SKIPPED % ", ".join(lost)
        if not self.phoenix.profile_ready:
            found["no_park_point"] = ("No park point is saved. The head stays where it is after the "
                                      "lift; heat and clean the nozzle there.")
        if plan["clearance_reduced"]:
            found["clearance_reduced"] = ("Close to the top of the Z travel: the nozzle passes only "
                                          "%.1f mm above the print." % plan["clearance"])
        found.update((code, RECORDED_WARNINGS[code]) for code in point.get("warnings", ())
                     if code in RECORDED_WARNINGS)
        return found

    def _find_position_warnings(self, plan):
        found = {}
        source, left_in = plan["position_source"], (self.job.get("recovery") or {}).get("stage")
        reason = self._choose_homing(plan["lift"] + [0.])
        if self.route is None:
            found["xy_not_homed"] = reason
            if left_in in ("lifted", "homed", "returning") and source["x"] != "live":
                found["xy_uncertain"] = ("Klipper restarted while the head was moving sideways, and X "
                                         "and Y cannot be homed. The print may continue in the wrong "
                                         "place.")
        if source["z"] != "live" and left_in in ("lifting", "returning"):
            found["lift_interrupted"] = ("Klipper restarted while the nozzle was moving up or down. The "
                                         "print may continue up to %.1f mm too high."
                                         % (plan["lift"][2] - plan["assumed"][2]))
        elif source["z"] == "paused":
            found["z_unheld"] = ("The motors were off while the nozzle was above the print. If the "
                                 "gantry or the bed sank meanwhile, the print continues too low or too "
                                 "high.")
        return found

    def _choose_homing(self, lifted):
        """Decide how X and Y are homed. Returns the reason when they are not."""
        self.route, reason = self.phoenix.homing.choose(lifted)
        if self.route is None and self.job.get("xy_lost"):
            raise HardStop("position_lost", POSITION_LOST)
        return reason

    # ---- the timer ----

    def _tick(self, eventtime):
        if self.phoenix.shutdown_seen:
            return self.reactor.NEVER  # Klipper has to restart; the journal knows the stage.
        try:
            if self._waiting():
                self._advance()
            motion = {"lifting": self._lift_home_park, "returning": self._return_and_resume}
            if self.stage in motion:
                with self.gcode.get_mutex():
                    # A command, a new print or a shutdown may have come first.
                    if self.stage in motion and not self.phoenix.shutdown_seen:
                        self._run_motion(motion[self.stage])
        except Exception as exc:
            self._step_failed(exc)
        return self.reactor.monotonic() + STEP if self._waiting() else self.reactor.NEVER

    def _run_motion(self, block):
        self.has_lock = True
        try:
            self.phoenix.stage_changed(self.stage)  # It can no longer be cancelled.
            block()
        finally:
            self.has_lock = False

    def _waiting(self):
        return self.stage in WAITING or (self.mode == "auto" and self.stage == "heated")

    def _advance(self):
        """Look at the wait of the current stage and move on when it is over."""
        if self.blocker:
            raise ValueError(self.blocker["text"])
        for name, target in self.holding.items():
            if self.phoenix.object_status(name).get("target", 0.) < target - 0.5:
                self.heated = False
                raise ValueError("The target of %s was lowered, so Phoenix stopped waiting." % name)
        now = self.reactor.monotonic()
        if self.stage == "warming":
            if self._reached("extruder", self.release_temp()):
                self._enter("lifting")
        elif self.stage == "heating":
            self._watch_heating(now)
        elif self.stage == "heated":
            if now >= self.deadline:
                self.deadline = now + self.phoenix.autopilot_countdown
                self.countdown = math.ceil(self.phoenix.autopilot_countdown)
                self._enter("countdown")
        elif now >= self.deadline:
            self.countdown = None
            self._enter("returning")
        else:
            left = math.ceil(self.deadline - now)
            if left != self.countdown:
                self.countdown = left
                self.phoenix.event("countdown")

    def _step_failed(self, exc):
        """Every error of the timer ends here, in a stage from which a person can go on."""
        if self.phoenix.shutdown_seen:
            return
        logging.exception("Phoenix recovery stopped at %s", self.stage)
        if isinstance(exc, HardStop):
            self._block(exc)
        if self.stage in MOVING and self.stage != "returning":
            self._offer_again()
        elif self.stage in PHASES and self.stage not in BEFORE_LIFT:
            self.halt()
        self.error = str(exc)
        self.gcode.respond_raw("!! Phoenix: " + self.error)
        self.phoenix.stage_changed(self.stage)

    def _block(self, stop):
        self._set_stop(stop)
        if stop.code in ("z_changed", "z_homing"):
            # Z is not where the journal says any more; a restart must not offer it again.
            self.job["blocker"] = {"code": stop.code, "text": stop.text}
            self.phoenix.writer.submit(self.job)

    def _offer_again(self):
        self._start_over()
        self.phoenix.restore_idle_timeout()
        self.inspect_soon()

    # ---- events from Klipper ----

    def motors_off(self):
        """The axes are free. Before the lift nothing is lost, afterwards the recovery
        starts over from the height in the journal."""
        if not self.off_the_print or self.stop is not None:
            return
        if not self.busy:
            self.phoenix.note_head_position(list(self.toolhead.get_position())[:4])
        self._offer_again()
        self.error = "The motors were switched off. Start the recovery again."
        self.phoenix.stage_changed(self.stage)

    def homing_begins(self, axes):
        """Stop a Z homing before it moves; the part is below the nozzle."""
        if 2 not in axes or not self.off_the_print:
            return
        text = "Z homing is not allowed during Phoenix recovery."
        if self.busy:
            self._block(HardStop("z_homing", text + " The homing routine of this printer tried it."))
        raise self.gcode.error(text)

    # ---- heating ----

    def _heaters(self):
        return self.saved.heaters(self.point)

    def release_temp(self):
        """Warm enough that the nozzle comes free of the part, never above the print."""
        return min(self.phoenix.release_temp, dict(self._heaters()).get("extruder", 0.))

    def _reached(self, name, goal):
        return self.phoenix.object_status(name).get("temperature", 0.) >= goal - WARM_ENOUGH

    def _heat_to(self, name, goal):
        """Raise a target; a higher one set by the user stays."""
        if self.phoenix.object_status(name).get("target", 0.) < goal:
            heaters = self.printer.lookup_object("heaters")
            heaters.set_temperature(heaters.lookup_heater(name.split()[-1]), goal)
        self.holding[name] = goal

    def _start_lift(self):
        """Bed on, because a warm bed holds the part. The nozzle is warmed only when it
        is too cold to come free."""
        self.phoenix.extend_idle_timeout()
        self.holding = {}
        saved = dict(self._heaters())
        if "heater_bed" in saved:
            self._heat_to("heater_bed", saved["heater_bed"])
        if self._reached("extruder", self.release_temp()):
            self._enter("lifting")
        else:
            self._heat_to("extruder", self.release_temp())
            self._enter("warming")

    def _start_heating(self):
        """Bed and chamber first: the nozzle would ooze at the park point meanwhile."""
        self.phoenix.extend_idle_timeout()
        self.holding, self.soak_until, self.heated = {}, None, False
        for name, goal in self._heaters():
            if name != "extruder":
                self._heat_to(name, goal)
        self.deadline = self.reactor.monotonic() + EXTRA_HEATER_LIMIT
        self._enter("heating")

    def _watch_heating(self, now):
        saved = dict(self._heaters())
        nozzle = saved.pop("extruder", 0.)
        if self.soak_until is None:
            waiting = [name for name, goal in saved.items()
                       if name not in self.slow and not self._reached(name, goal)]
            if now >= self.deadline:
                self._give_up_waiting([name for name in waiting if name != "heater_bed"], saved)
                waiting = [name for name in waiting if name == "heater_bed"]
            if waiting:
                return
            self.soak_until = now + (self.phoenix.bed_soak if "heater_bed" in saved else 0.)
        if now < self.soak_until:
            return
        if nozzle:
            self._heat_to("extruder", nozzle)
            if not self._reached("extruder", nozzle):
                return
        self.heated = True
        if self.resume_when_heated:
            self.resume_when_heated = False
            self._enter("returning")
        else:
            self.deadline = now + self.phoenix.autopilot_settle
            self._enter(self._parked_stage())

    def _give_up_waiting(self, names, saved):
        for name in names:
            self.slow.add(name)
            self.warnings["heater_slow"] = ("%s did not reach %.0f C in %d minutes. The print continues "
                                            "without waiting for it." % (
                                                name, saved[name], EXTRA_HEATER_LIMIT // 60))

    # ---- motion; runs in the timer and holds the G-code lock ----

    def _save_stage(self, stage, position=None):
        """Write the stage to disk before anything else moves, never after a shutdown.

        When the disk refuses the very first one, nothing more is written: the record
        then says that the nozzle is still on the print, which is the safe mistake.
        Later only the way down has to be saved, because the disk then says that
        the nozzle is up.
        """
        self.phoenix.check_running()
        self.job["recovery"] = {"stage": stage}
        if position is not None:
            self.job["paused_position"] = list(position)
        self.unsaved = self.unsaved and stage != "lifting"
        if self.unsaved:
            return
        writer = self.phoenix.writer
        writer.submit(self.job)
        try:
            run_disk_task(self.reactor, writer.flush)
        except Exception as exc:
            logging.exception("Phoenix could not save the recovery stage")
            if stage == "returning":
                raise ValueError("The recovery state cannot be saved: %s. Free some disk space and try "
                                 "again." % exc)
            self.unsaved = stage == "lifting"
            self.warnings["storage_failed"] = ("The recovery state cannot be saved to disk. After a "
                                               "restart Phoenix would not know how far it got.")
        self.phoenix.check_running()  # The disk took a while.

    def _travel(self, xyz, speed):
        self.phoenix.move_to(xyz, speed)
        self._still_moving()

    def _raise_to(self, z):
        self._travel(self.toolhead.get_position()[:2] + [z], self.phoenix.z_speed)

    def _still_moving(self):
        """Motors off, a forbidden homing or a shutdown came behind our back."""
        self.phoenix.check_running()
        if self.stop is not None:
            raise self.stop
        if self.stage not in MOVING:
            raise ValueError(self.error)

    def _set_position(self, xyz):
        """What SET_KINEMATIC_POSITION does, without needing [force_move]. Nothing moves."""
        self.toolhead.get_last_move_time()
        position = list(xyz) + list(self.toolhead.get_position())[3:]
        axes = inspect.signature(self.toolhead.set_position).parameters["homing_axes"].default
        # Klipper before 2025 names the axes by number.
        self.toolhead.set_position(position, homing_axes="xyz" if isinstance(axes, str) else (0, 1, 2))

    def _lift_home_park(self):
        phoenix = self.phoenix
        if self.blocker:
            raise ValueError(self.blocker["text"])
        self.plan = self._make_plan()
        mesh = self.printer.lookup_object("bed_mesh", None)
        if mesh is not None:
            mesh.set_mesh(None)  # Homing macros move in G-code coordinates.
        self._save_stage("lifting")
        self._set_position(self.plan["assumed"])
        self._travel(self.plan["lift"], phoenix.z_speed)
        self._save_stage("lifted", self.toolhead.get_position()[:4])
        reason = self._choose_homing(self.toolhead.get_position()[:4])
        self.warnings.pop("xy_not_homed", None)
        if self.route is None:
            self.warnings["xy_not_homed"] = reason
        else:
            self._enter("homing")
            lift_z = self.plan["lift"][2]
            phoenix.homing.home(self.route, lift_z, lift_z)
            self._still_moving()
            self.job["xy_lost"] = False
            self._save_stage("homed", self.toolhead.get_position()[:4])
        self._enter("parking")
        if phoenix.profile_ready:
            self._travel(self.plan["park"][:2] + [self.toolhead.get_position()[2]], phoenix.travel_speed)
        self._save_stage("parked", self.toolhead.get_position()[:4])
        self.z_frame = phoenix.homing.z_frame()
        self._enter("parked")
        self.gcode.respond_info("Phoenix: parked. Z was not homed; it keeps the saved height.")
        if self.mode == "auto" and self.autopilot_refusal() == (None, None):
            self._start_heating()
        else:
            self.mode = "guided"

    def _return_and_resume(self):
        phoenix, point, plan = self.phoenix, self.point, self.plan
        if self.blocker:
            raise ValueError(self.blocker["text"])
        run_disk_task(self.reactor, lambda: verify_file(
            self.job["file"], self.vsd.sdcard_dirname, point["offset"]))
        self._still_moving()
        # The user may have moved the head or homed X and Y meanwhile. That is fine
        # as long as the Z coordinate still means the same height.
        phoenix.homing.check_z_frame(self.z_frame)
        self.saved.restore_process(point)
        self.saved.restore_mesh(point, self.mesh)
        # From here the nozzle can be anywhere down to the print.
        self._save_stage("returning", plan["target"])
        safe_z = max(self.toolhead.get_position()[2], plan["above_target"][2])
        try:
            self._raise_to(safe_z)
            self._travel(plan["target"][:2] + [safe_z], phoenix.travel_speed)
            self._travel(plan["target"], phoenix.z_speed)
            self._continue_file(point)
        except Exception:
            # A hot nozzle must not rest on the part.
            if self.stage in MOVING and self.stop is None and not phoenix.shutdown_seen:
                self._raise_to(safe_z)
                self._save_stage("parked", self.toolhead.get_position()[:4])
            raise

    def _continue_file(self, point):
        """The nozzle is back on the print: load the file there and start it."""
        # Use the virtual-SD loader, but never run PRINT_START or the file prefix.
        # Private API is isolated here and exercised by adapter tests.
        gcmd = self.gcode.create_gcode_command("PHOENIX_RESUME", "PHOENIX_RESUME", {})
        self.vsd._reset_file()
        self.vsd._load_file(gcmd, self.job["file"]["relative_path"], check_subdirs=True)
        self.vsd.file_position = self.vsd.next_file_position = point["offset"]
        self.saved.restore_objects(point)
        if self.printer.lookup_object("pause_resume", None):
            self.gcode.run_script_from_command("CLEAR_PAUSE")
        self.saved.restore_corrections(point)
        state = self.phoenix.save_gcode_state()
        state.update((key, copy.deepcopy(value)) for key, value in point["gcode_state"].items()
                     if key in state)
        self.move.saved_states["__PHOENIX_RESUME"] = state
        self.gcode.run_script_from_command("RESTORE_GCODE_STATE NAME=__PHOENIX_RESUME MOVE=0")
        # Keep only the selected and earlier points: a second recovery must not jump
        # forward to the abandoned ones.
        self.job.update(checkpoints=self.points[:len(self.points) - self.selected],
                        recovery=None, paused_position=None)
        self.selected = 0
        self.vsd.do_resume()
        self.stage = "resumed"
        self.phoenix.recording_resumed()
