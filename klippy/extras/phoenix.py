"""Phoenix for Klipper: best-effort recovery of interrupted prints.

Copyright (C) 2026 Phoenix for Klipper contributors
SPDX-License-Identifier: GPL-3.0-or-later
"""
import copy
import json
import logging
import math
from pathlib import Path
import re
import sys
import time
import uuid

# The installer links only phoenix.py and phoenix_core.py into Klipper, and an
# update from Moonraker does not run it again. The other modules are found
# where this link points.
sys.modules[__package__].__path__.append(str(Path(__file__).resolve().parent))

from .phoenix_core import (HardStop, Journal, JournalWriter, atomic_write, canonical, digest, demo_plan,  # noqa: E402
                           initialize_recording, run_disk_task)
from .phoenix_homing import XYHoming  # noqa: E402
from .phoenix_prompt import recovery_screen  # noqa: E402
from .phoenix_recovery import BEFORE_LIFT, CHECKS, LEGACY_CHECKS, RECORDED_WARNINGS, Recovery  # noqa: E402
from .phoenix_restore import SAFE_NAME  # noqa: E402

VERSION = "0.5.0"
STARTUP_MOTION = re.compile(r"\b(G28|BED_MESH_CALIBRATE|QUAD_GANTRY_LEVEL|Z_TILT_ADJUST|PROBE)\b", re.I)
SELECTION_TOLERANCE = 0.001
# Timer delay while no command boundary is available, and the longest delay
# between attempts while samples keep failing (seconds).
BOUNDARY_RETRY = 0.1
FAILURE_RETRY = 10.
# Queued motion (seconds) that must be left before the file reader is held up.
MIN_MOTION_BUFFER = 0.75
# Older checkpoints are kept about this far apart (seconds), so that a short
# checkpoint_interval does not shorten the choice of earlier resume points.
HISTORY_SPACING = 1.5
# Command names without PHOENIX_, and their help texts.
COMMANDS = {
    "START": "Automatic print-start hook; not a manual action",
    "END": "Automatic print-end hook; not a manual action",
    "LAYER": None,
    "STATUS": "Show Phoenix recording and recovery status",
    "ANALYZE": "Show what a recovery would start from, without moving",
    "SETUP": "Set up Phoenix or change the park point",
    "SETUP_PROFILE": None,
    "SETUP_SLICER": None,
    "HOME_XY": "MODE=OFF keeps recovery from homing X and Y, MODE=G28 allows it again",
    "DEMO": "Try recovery on an empty bed, without heating or extrusion",
}
RECOVERY_COMMANDS = {
    "PROMPT": "Open the recovery pop-up",
    "RECOVER": "Start recovery: MODE=GUIDED, or MODE=AUTO CONFIRM=1",
    "CHECK": "Confirm a recovery check: ITEM=part_attached or path_clear, VALUE=1",
    "SELECT": "Continue from an earlier checkpoint: INDEX=n",
    "LIFT": "Lift the nozzle off the part, home X and Y, park",
    "PREPARE": "Same as PHOENIX_LIFT, for older interfaces",
    "HEAT": "Heat bed, chamber and nozzle to the saved print temperatures",
    "PRIME": "Extrude (or retract) at the recovery park point",
    "RESUME": "Return to the print and continue it",
    "CANCEL": "Stop Auto pilot or the current wait; recovery stays available",
    "DISCARD": "Forget the interrupted print: CONFIRM=1",
}
# The rest does nothing while a print runs.
DURING_A_PRINT = ("START", "END", "LAYER", "STATUS", "ANALYZE", "CLOSE_PROMPT")


class Phoenix:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        self.gcode = self.printer.lookup_object("gcode")
        self.interval = config.getfloat("checkpoint_interval", 0.5, minval=0.5)
        # The installer of 0.4.x wrote this option with 2 seconds into every
        # config. It must still load, but it no longer slows recording down.
        if config.getfloat("save_interval", None) is not None:
            logging.info("Phoenix ignores save_interval; checkpoint_interval replaces it (now %.1f s)",
                         self.interval)
        self.history_size = config.getint("history_size", 30, minval=2, maxval=120)
        self.profile_ready = config.getboolean("profile_ready", False)
        self.profile_error = None
        self.slicer_confirmed = False
        self.park = [config.getfloat("park_x", 0.), config.getfloat("park_y", 0.)]
        self.clearance = config.getfloat("clearance", 5., above=0.)
        self.travel_speed = config.getfloat("travel_speed", 40., above=0., maxval=100.)
        self.z_speed = config.getfloat("z_speed", 3., above=0., maxval=20.)
        # Kept for existing installs; older points must also stay on the same layer.
        self.max_selection_z_delta = config.getfloat("max_selection_z_delta", 2., minval=0.)
        self.recovery_idle_timeout = config.getfloat("recovery_idle_timeout", 3600., minval=60., maxval=21600.)
        self.release_temp = config.getfloat("release_temp", 150., minval=0., maxval=300.)
        self.bed_soak = config.getfloat("bed_soak", 0., minval=0., maxval=1800.)
        self.autopilot_settle = config.getfloat("autopilot_settle", 15., minval=0., maxval=600.)
        self.autopilot_countdown = config.getfloat("autopilot_countdown", 10., minval=1., maxval=600.)
        macro = self.printer.load_object(config, "gcode_macro")
        # Older installs have an empty home_xy_gcode, which means none.
        template = (macro.load_template(config, "home_xy_gcode")
                    if config.get("home_xy_gcode", "").strip() else None)
        self.homing = XYHoming(self.printer, self.settings, config.getboolean("home_xy", True), template)
        self.directory = config.get("state_path", "~/printer_data/phoenix")
        self.vsd = self.printer.load_object(config, "virtual_sdcard")
        self.move = self.printer.load_object(config, "gcode_move")
        self.idle_saved = None
        self.mesh_cache = None
        self.active = False
        self.active_file = None
        self.unsupported_file = None  # print on a printer that recovery does not support
        self.start_file = None  # print whose recording could not be opened yet
        self.sample_error = None
        self.retry_delay = 0.
        self.objects_seen = None
        self.optional_warnings = set()
        self.state = "idle"  # what Phoenix does apart from a recovery
        self.recovery = None
        self.reason = ""
        self.job = None
        self.error = None
        self.layer_z = None
        self.revision = 0
        self.busy = False
        self.demo = {"phase": "off"}
        self.prompt_open = False
        self.ready = False
        self.startup_timing = None
        self.shutdown_seen = False
        self.closing = False  # The record is being closed on disk; nothing may write it again.
        self.journal = self.writer = None
        for name, description in COMMANDS.items():
            self._register("PHOENIX_" + name, getattr(self, "cmd_" + name), description)
        for name, description in RECOVERY_COMMANDS.items():
            self._register("PHOENIX_" + name, self._recovery_command(getattr(self, "cmd_" + name)), description)
        self._register("PHOENIX_CLOSE_PROMPT", self.cmd_CLOSE_PROMPT)
        for name in ("SETUP_HOME", "SETUP_JOG", "DEMO_START", "DEMO_CHECK", "DEMO_RECOVER", "DEMO_EXIT"):
            self._register("_PHOENIX_" + name, getattr(self, "cmd_" + name))
        self.printer.register_event_handler("klippy:ready", self._ready)
        self.printer.register_event_handler("klippy:shutdown", self._shutdown)
        self.printer.register_event_handler("stepper_enable:motor_off", self._motor_off)
        self.printer.register_event_handler("homing:homing_move_begin", self._homing_move_begin)

    @property
    def phase(self):
        """The public phase: a waiting or running recovery comes before everything else."""
        if self.unsupported_file is not None:
            return "blocked"
        if self._recovering():
            return self.recovery.phase
        return self.state

    def _recovering(self):
        return self.recovery is not None and self.recovery.stage != "resumed"

    def _safe_notice(self, message):
        try:
            self.gcode.respond_info(message)
        except Exception:
            logging.exception("Phoenix notification failed")

    def print_in_progress(self):
        # An unavailable status provider must not turn a Phoenix UI command
        # into an unguarded heater or movement command.
        try:
            return (self.active or self.vsd.is_active() or self.vsd.is_cmd_from_sd()
                    or self.object_status("print_stats").get("state") in ("printing", "paused"))
        except Exception:
            return True

    def _register(self, name, handler, description=None):
        short = name.split("PHOENIX_", 1)[1]

        def dispatch(gcmd):
            printing = self.print_in_progress()
            if printing and short not in DURING_A_PRINT:
                self._safe_notice("Phoenix: %s is unavailable during a print. Printing is unchanged." % short)
                return
            try:
                handler(gcmd)
            except Exception as exc:
                if printing:
                    self._warn_optional(name, exc)
                elif isinstance(exc, self.printer.command_error):
                    raise
                else:  # Klipper shuts down on any other kind of exception.
                    logging.exception("%s failed", name)
                    raise gcmd.error("Phoenix: %s" % exc)
        self.gcode.register_command(name, dispatch, desc=description)

    def _recovery_command(self, handler):
        """Every recovery command takes REFRESH=1 and shows the pop-up of the new stage."""
        def run(gcmd):
            notice = None
            try:
                handler(gcmd)
            except Exception as exc:
                notice = str(exc)
                raise gcmd.error("Phoenix %s: %s" % (VERSION, exc))
            finally:
                if gcmd.get_int("REFRESH", 0):
                    self._show_recovery_prompt(notice)
        return run

    def _ready(self):
        self.toolhead = self.printer.lookup_object("toolhead")
        self.configfile = self.printer.lookup_object("configfile")
        self.ready = True
        self._load_setup_profile()
        self._guard_homing()
        try:
            self.journal = Journal(self.directory)
            job = self.journal.load()
            self.writer = JournalWriter(self.journal)
            # "blocked" was written by 0.4.x when a recovery went wrong after the lift.
            if job and job.get("phase") in ("recording", "blocked"):
                self.job = job
                if job["phase"] == "blocked" or self.journal.fence.exists():
                    # Whether it had lifted the nozzle and parked the head is unknown.
                    job.update(phase="recording", recovery={"stage": "lifting"}, xy_lost=True)
                    self.journal.save(job)
                    self.journal.clear_fence()
                self._offer_recovery("unclean_shutdown")
            self.event("ready")
        except Exception as exc:
            self.state, self.error = "blocked", str(exc)
            logging.exception("Phoenix journal initialization")
            self.gcode.respond_info("Phoenix unavailable: " + str(exc))
        if not self._setup_status()["complete"]:
            self.gcode.respond_info("Phoenix setup needs attention. Open PHOENIX_SETUP_GUIDE or run PHOENIX_SETUP.")
        for warning in self._startup_risks():
            self.gcode.respond_info("Phoenix warning: " + warning)
        self.reactor.register_timer(self._sample, self.reactor.monotonic() + self.interval)

    def _offer_recovery(self, reason):
        self.active, self.reason = False, reason
        self._drop_recovery()  # The one that brought this print back earlier.
        self.recovery = Recovery(self, self.job)
        self.event("interrupted")
        self._safe_notice("Phoenix: interrupted print detected. Nothing moves by itself. "
                          "Open PHOENIX_RECOVERY to continue it.")

    def _shutdown(self):
        self.active = False
        self.shutdown_seen = True

    def _normal_print_event(self):
        # A newly submitted file may home before reaching PHOENIX_START. Old
        # recovery/demo guards must not reject that normal startup homing.
        try:
            if not self.vsd.is_cmd_from_sd():
                return False
            if self._recovering() and self.unsupported_file is None:
                self._finish("discarded")
            if self.demo["phase"] != "off":
                self.demo = {"phase": "off"}
            return True
        except Exception as exc:
            self._warn_optional("closing the previous recovery", exc)
            return True

    def _motor_off(self, *args):
        if self._normal_print_event():
            return
        if self.demo["phase"] not in ("off", "ready", "complete"):
            self.demo.update(phase="blocked", error="Motors were disabled. Exit the demo and home again.")
        if self._recovering():
            self.recovery.motors_off()

    def _guard_homing(self):
        """See every homing before anything moves.

        Klipper announces the homing of a Z probe only after it has rewritten the
        Z position, so the kinematics are watched. G28 is as well: an error from
        there would switch the motors off, and a gantry could sink onto the part.
        """
        kinematics = self.toolhead.get_kinematics()
        home, g28 = kinematics.home, self.gcode.register_command("G28", None)

        def guarded_home(homing_state):
            self._homing_begin(homing_state.get_axes())
            home(homing_state)

        def guarded_g28(gcmd):
            axes = [axis for axis in "XYZ" if gcmd.get(axis, None) is not None]
            if self._recovering() and not self.recovery.busy and (not axes or "Z" in axes):
                self._homing_begin([2])
            g28(gcmd)
        kinematics.home = guarded_home
        if g28 is not None:
            self.gcode.register_command("G28", guarded_g28)

    def _homing_move_begin(self, homing_move):
        """Probing lowers the nozzle like homing does."""
        if any(stepper.get_name().startswith("stepper_z")
               for endstop in homing_move.get_mcu_endstops() for stepper in endstop.get_steppers()):
            self._homing_begin([2])

    def _homing_begin(self, axes):
        if self._normal_print_event():
            return
        if self.demo["phase"] == "homing":
            if 2 in axes:
                self.demo.update(phase="blocked", error="Demo recovery must not home Z.")
                raise self.gcode.error(self.demo["error"])
        elif self.demo["phase"] not in ("off", "ready", "complete"):
            self.demo.update(phase="blocked", error="Homing changed the demo position. Exit and start again.")
        if self._recovering():
            self.recovery.homing_begins(axes)

    def _startup_risks(self):
        risks = []
        for name, options in self.settings().items():
            if not name.startswith("delayed_gcode "):
                continue
            try:
                delay = float(options.get("initial_duration", 0) or 0)
            except (TypeError, ValueError):
                delay = 0.
            if delay > 0 and STARTUP_MOTION.search(options.get("gcode", "")):
                risks.append("[%s] homes, probes or levels at startup. After a power loss this can "
                             "drive the nozzle into the print before recovery opens." % name)
        return risks

    def extend_idle_timeout(self):
        # Klipper's idle_timeout (default 10 min) runs M84 and blocks recovery.
        idle = self.printer.lookup_object("idle_timeout", None)
        current = getattr(idle, "idle_timeout", None)
        # Kalico allows 0 (timeout disabled); never turn a disabled timeout on.
        if self.idle_saved is not None or not isinstance(current, (int, float)) or current <= 0:
            return
        if current < self.recovery_idle_timeout:
            self.idle_saved = current
            idle.idle_timeout = self.recovery_idle_timeout

    def restore_idle_timeout(self):
        if self.idle_saved is None:
            return
        idle = self.printer.lookup_object("idle_timeout", None)
        if idle is not None and hasattr(idle, "idle_timeout"):
            idle.idle_timeout = self.idle_saved
        self.idle_saved = None

    def event(self, name):
        self.revision += 1
        # Moonraker object subscriptions carry state/revision. Console is for people.
        logging.debug("Phoenix event=%s phase=%s revision=%s", name, self.phase, self.revision)

    def stage_changed(self, stage):
        """The recovery reached another stage: tell the interfaces."""
        self.event(stage)
        if self.prompt_open:
            self._show_recovery_prompt()

    def settings(self):
        return self.configfile.get_status(self.reactor.monotonic())["settings"]

    def _profile_path(self):
        return Path(self.directory).expanduser() / "setup-profile.json"

    def _park_config_hash(self):
        # Approval tracks the usable machine envelope only.
        status = self.toolhead.get_status(self.reactor.monotonic())
        return digest({"kinematics": self.settings().get("printer", {}).get("kinematics"),
                       "minimum": list(status["axis_minimum"][:3]),
                       "maximum": list(status["axis_maximum"][:3])})

    def _load_setup_profile(self):
        path = self._profile_path()
        if not path.exists():
            return
        try:
            envelope = json.loads(path.read_text(encoding="utf-8"))
            profile = envelope["profile"]
            if digest(profile) != envelope["sha256"] or profile["schema"] not in (1, 2, 3):
                raise ValueError("Setup profile is corrupt; review the park point again")
            self.homing.declined = profile.get("home_xy") == "off"
            self._validate_park(profile["park"], profile["clearance"])
            self.park, self.clearance = profile["park"], profile["clearance"]
            # Old schemas contain only a broad, irreversible hash. Adopt their
            # reviewed point after current bounds validation; do not claim that
            # historical limits were compared. Schema 3 detects future changes.
            if profile["schema"] == 3 and profile["config_hash"] != self._park_config_hash():
                raise ValueError("Travel limits or kinematics changed; saved park point retained. "
                                 "Review it again")
            self.profile_ready = bool(profile["reviewed"])
            self.slicer_confirmed = bool(profile.get("slicer_confirmed", False))
            self.profile_error = None
            if profile["schema"] != 3:
                self._persist_setup_profile()
        except (OSError, ValueError, KeyError, TypeError) as exc:
            self.profile_ready = False
            self.profile_error = str(exc)

    def _validate_park(self, park, clearance):
        status = self.toolhead.get_status(self.reactor.monotonic())
        if len(park) != 2 or not all(math.isfinite(v) for v in park):
            raise ValueError("Invalid park coordinates")
        for axis, value in enumerate(park):
            if not status["axis_minimum"][axis] <= value <= status["axis_maximum"][axis]:
                raise ValueError("Park point exceeds travel limits")
        if not math.isfinite(clearance) or not 0 < clearance <= status["axis_maximum"][2] - status["axis_minimum"][2]:
            raise ValueError("Invalid Z clearance")

    def _persist_setup_profile(self):
        profile = {"schema": 3, "config_hash": self._park_config_hash(), "park": self.park,
                   "clearance": self.clearance, "reviewed": self.profile_ready,
                   "slicer_confirmed": self.slicer_confirmed}
        if self.homing.declined:
            profile["home_xy"] = "off"
        atomic_write(self._profile_path(), canonical({"profile": profile, "sha256": digest(profile)}))

    def _setup_status(self, eventtime=None):
        if eventtime is None:
            eventtime = self.reactor.monotonic()
        settings = self.settings()
        compatible_error = None
        try:
            self.check_supported()
        except ValueError as exc:
            compatible_error = str(exc)
        hooks = {"start": [], "end": []}
        for name, options in settings.items():
            if name.startswith("gcode_macro "):
                for kind, command in (("start", "PHOENIX_START"), ("end", "PHOENIX_END")):
                    if re.search(r"^\s*" + command + r"(?:\s|$)", options.get("gcode", ""), re.M):
                        hooks[kind].append(name[12:])
        connected = all(hooks.values()) or self.slicer_confirmed
        homed = self.toolhead.get_status(eventtime).get("homed_axes", "")
        editable = (self.phase == "idle" and not self.busy and not self.vsd.is_active()
                    and self.demo["phase"] == "off"
                    and self.object_status("print_stats").get("state") not in ("printing", "paused"))
        return {"complete": self.profile_ready and connected and not self.profile_error and not compatible_error,
                "profile_ready": self.profile_ready, "profile_error": self.profile_error,
                "park": list(self.park), "clearance": self.clearance,
                "hooks": hooks, "slicer_confirmed": self.slicer_confirmed,
                "homed_axes": homed, "can_edit": editable,
                "can_use_current": editable and all(axis in homed for axis in "xy"),
                "can_jog": editable and all(axis in homed for axis in "xyz"),
                "current_position": list(self.toolhead.get_position())[:3],
                "steps": [
                    {"id": "module", "state": "ok", "message": "Phoenix module loaded"},
                    {"id": "printer", "state": "blocked" if compatible_error else "ok",
                     "message": compatible_error or "Printer configuration supported"},
                    {"id": "hooks", "state": "ok" if connected else "needs_action",
                     "message": "Print hooks found/confirmed" if connected else
                     "Rerun setup to connect macros, or add PHOENIX_START/PHOENIX_END in your slicer"},
                    {"id": "park", "state": "ok" if self.profile_ready else "needs_action",
                     "message": self.profile_error or ("Park point saved" if self.profile_ready else
                     "Choose a clear park point on an empty bed")},
                    {"id": "test", "state": "manual", "message": "Verify recording on a small supervised test print"}]}

    def cmd_SETUP(self, gcmd):
        status = self._setup_status()
        if gcmd.get_int("DETAILS", 0):
            gcmd.respond_info(json.dumps(status, indent=2))
        if not gcmd.get_int("PROMPT", 1):
            if not gcmd.get_int("DETAILS", 0):
                gcmd.respond_info("Phoenix setup is ready." if status["complete"] else
                                  "Phoenix setup is not finished. Open PHOENIX_SETUP_GUIDE.")
            return
        send = lambda line: self.gcode.respond_raw("// action:prompt_" + line)
        send("begin Phoenix %s setup" % VERSION)
        for warning in self._startup_risks():
            send("text Warning: " + warning)
        if not status["can_edit"]:
            send("text Finish the current print or close the interrupted-print recovery before changing setup.")
        elif any(step["state"] == "blocked" for step in status["steps"]):
            for step in status["steps"]:
                if step["state"] == "blocked":
                    send("text " + step["message"])
        elif not all(status["hooks"].values()) and not self.slicer_confirmed:
            send("text Connect Phoenix to your prints. Run the installer again to add the print hooks.")
            send("text If you use slicer-only code: add PHOENIX_START after initialization and PHOENIX_END before end/park actions, then reslice.")
            send("button I added both slicer commands|PHOENIX_SETUP_SLICER CONFIRM=1 REFRESH=1|primary")
        elif self.profile_ready and not gcmd.get_int("EDIT", 0):
            send("text Setup complete. Phoenix records automatically during your normal prints.")
            send("text Saved park: X=%.1f Y=%.1f. Clearance: %.1f mm." % (self.park[0], self.park[1], self.clearance))
            send("button Change park point|PHOENIX_SETUP EDIT=1|secondary")
            send("footer_button Finish|PHOENIX_CLOSE_PROMPT|primary")
            send("show")
            return
        elif not status["can_jog"]:
            send("text First, home the printer so its position is known. Remove all prints from the bed.")
            send("text This setup-only action runs your normal homing routine; all axes may move. Recovery never homes Z.")
            send("button Bed is empty - home printer|_PHOENIX_SETUP_HOME BED_CLEAR=1 CONFIRM=1|primary")
            send("button I homed using printer controls - continue|PHOENIX_SETUP EDIT=1|secondary")
        else:
            send("text Choose the park position. Keep the bed empty and the travel path clear.")
            current = status["current_position"]
            send("text Current X=%.1f Y=%.1f. Jog buttons first lift to at least %.1f mm above Z minimum." % (current[0], current[1], self.clearance))
            for distance in (1, 10):
                send("button_group_start")
                limits = self.toolhead.get_status(self.reactor.monotonic())
                for axis, sign in (("X", -1), ("X", 1), ("Y", -1), ("Y", 1)):
                    index = "XY".index(axis)
                    if limits["axis_minimum"][index] <= current[index] + sign * distance <= limits["axis_maximum"][index]:
                        send("button %s%+d mm|_PHOENIX_SETUP_JOG AXIS=%s DISTANCE=%d CONFIRM=1|secondary" %
                             (axis, sign * distance, axis, sign * distance))
                send("button_group_end")
            send("text Save only after checking that this park point and its approach will be clear during recovery.")
            send("footer_button Save park and finish|PHOENIX_SETUP_PROFILE USE_CURRENT=1 CONFIRM=1 FINISH=1|primary")
        send("footer_button Close|PHOENIX_CLOSE_PROMPT|secondary")
        send("show")

    def cmd_SETUP_HOME(self, gcmd):
        self._setup_edit_allowed(gcmd)
        if gcmd.get_int("BED_CLEAR", 0) != 1:
            raise gcmd.error("Remove prints from the bed before homing for setup.")
        self.busy = True
        try:
            self.gcode.run_script_from_command("G28")
            self.toolhead.wait_moves()
        finally:
            self.busy = False
        # Re-open park selection, including when changing an already saved point.
        followup = self.gcode.create_gcode_command("PHOENIX_SETUP", "PHOENIX_SETUP EDIT=1", {"EDIT": "1"})
        self.cmd_SETUP(followup)

    def cmd_SETUP_JOG(self, gcmd):
        self._setup_edit_allowed(gcmd)
        if not self._setup_status()["can_jog"]:
            raise gcmd.error("Home the printer on an empty bed before choosing a park point.")
        axis = gcmd.get("AXIS", "").upper()
        distance = gcmd.get_float("DISTANCE")
        if axis not in ("X", "Y") or not math.isfinite(distance) or not 0 < abs(distance) <= 10:
            raise gcmd.error("Choose an X or Y jog between 0 and 10 mm.")
        self.toolhead.wait_moves()
        limits = self.toolhead.get_status(self.reactor.monotonic())
        lift = list(self.toolhead.get_position())[:3]
        lift[2] = max(lift[2], limits["axis_minimum"][2] + self.clearance)
        target = list(lift)
        target["XY".index(axis)] += distance
        for index, value in enumerate(target):
            if not limits["axis_minimum"][index] <= value <= limits["axis_maximum"][index]:
                raise gcmd.error("That move would exceed the printer's travel limits.")
        self.busy = True
        try:
            self.move_to(lift, self.z_speed)
            self.move_to(target, min(self.travel_speed, 20.))
        finally:
            self.busy = False
        followup = self.gcode.create_gcode_command("PHOENIX_SETUP", "PHOENIX_SETUP EDIT=1", {"EDIT": "1"})
        self.cmd_SETUP(followup)

    def _demo_heaters_off(self):
        if any(self.object_status(name).get("target", 0) > 0 for name in ("extruder", "heater_bed")):
            return False
        return not any(heater.get_status(self.reactor.monotonic()).get("target", 0) > 0
                       for _, heater in self.printer.lookup_objects("heater_generic"))

    def _demo_plan(self):
        limits = self.toolhead.get_status(self.reactor.monotonic())
        plan = demo_plan(self.toolhead.get_position(),
                         (limits["axis_minimum"], limits["axis_maximum"]), self.clearance)
        if self.profile_ready:
            for i, value in enumerate(self.park):
                if not math.isfinite(value) or not limits["axis_minimum"][i] <= value <= limits["axis_maximum"][i]:
                    raise ValueError("Saved park point is outside travel limits. Update Phoenix setup first.")
            plan["park"][:2] = self.park
        return plan

    def _demo_progress(self, phase, message):
        if self.demo["phase"] == "blocked":
            raise ValueError(self.demo["error"])
        self.demo.update(phase=phase, message=message)
        self.revision += 1
        for line in ("begin Phoenix demo - no real print", "text " + message, "show"):
            self.gcode.respond_raw("// action:prompt_" + line)

    def cmd_HOME_XY(self, gcmd):
        """Saved in the setup profile: no config edit and no restart. Never moves."""
        self._require_free(gcmd)
        if not (self.phase == "idle" or self._recovering() and self.recovery.stage in BEFORE_LIFT):
            raise gcmd.error("How X and Y are homed can be chosen only before the lift.")
        mode = gcmd.get("MODE", "").lower()
        if mode not in ("g28", "off") or gcmd.get_int("CONFIRM", 0) != 1:
            raise gcmd.error("Use PHOENIX_HOME_XY MODE=OFF CONFIRM=1 (recovery keeps the assumed X/Y position) "
                             "or PHOENIX_HOME_XY MODE=G28 CONFIRM=1 (recovery homes X and Y when it can)")
        old, self.homing.declined = self.homing.declined, mode == "off"
        try:
            self._persist_setup_profile()
        except OSError as exc:
            self.homing.declined = old
            raise gcmd.error(str(exc))
        if self.recovery:
            self.recovery.inspect_soon()
        self.event("setup_changed")
        gcmd.respond_info("Phoenix: recovery %s." % ("homes X and Y" if mode == "g28"
                                                     else "keeps the assumed X/Y position"))

    def _demo_guard(self, gcmd, homed=False, cold=True):
        if self.busy:
            raise gcmd.error("Wait for the current demo movement to finish. Emergency stop remains available.")
        if self.phase != "idle" or self.vsd.is_active() or self.object_status("print_stats").get("state") in ("printing", "paused"):
            raise gcmd.error("Demo requires an idle printer with no interrupted print waiting for recovery.")
        try:
            self.check_supported()
        except ValueError as exc:
            raise gcmd.error(str(exc))
        if homed and not all(axis in self.toolhead.get_status(self.reactor.monotonic())["homed_axes"] for axis in "xyz"):
            raise gcmd.error("Home the printer using its normal controls, then reopen PHOENIX_DEMO.")
        if cold and not self._demo_heaters_off():
            raise gcmd.error("Turn off all heater targets before starting the demo.")

    def cmd_DEMO(self, gcmd):
        self._demo_guard(gcmd, cold=False)
        homed = all(axis in self.toolhead.get_status(self.reactor.monotonic())["homed_axes"] for axis in "xyz")
        # Without a position there is no route yet, and the limits need not hold.
        plan = self._demo_plan() if homed and self.demo["phase"] in ("off", "ready") else None
        if self.demo["phase"] == "off":
            self.demo = {"phase": "ready", "checks": {"position_ok": False, "path_clear": False}, "error": None}
        if plan:
            self.demo["home_route"] = self._demo_home_route(plan)
        send = lambda line: self.gcode.respond_raw("// action:prompt_" + line)
        send("begin Phoenix demo - no real print")
        stage = self.demo["phase"]
        if stage == "ready":
            send("text Remove all prints from the bed. This demo moves XYZ but never heats, extrudes or resumes a file.")
            if not self._demo_heaters_off():
                send("text Turn off heater targets using the printer controls. The demo never changes your heater settings.")
                send("button Heater targets are off - recheck|PHOENIX_DEMO|primary")
            elif not homed:
                send("text First home with the printer's normal controls, then turn any heater targets off and recheck here.")
                send("text Demo does not run your homing macros because they may enable heaters.")
                send("button I homed the printer - recheck|PHOENIX_DEMO|primary")
            else:
                send("text Example interruption point: X=%.1f Y=%.1f Z=%.1f" % tuple(plan["origin"]))
                send("text %s park: X=%.1f Y=%.1f" % (
                    "Saved" if self.profile_ready else "Example (finish setup to use your own)", *plan["park"][:2]))
                send("button Bed and travel path are empty - start demo|_PHOENIX_DEMO_START BED_CLEAR=1 CONFIRM=1|primary")
        elif stage == "interrupted":
            send("text Pretend power was lost here. The actual printer is still powered and its position is known.")
            send("text Saved demo point: X=%.1f Y=%.1f Z=%.1f" % tuple(self.demo["plan"]["origin"]))
            send("text Next: lift, park, simulate warm-up, signal with the fan, then return. Z is not homed.")
            if self.demo["home_route"]:
                send("text Choose Home X/Y and continue to test homing after the lift.")
            else:
                send("text XY homing is unavailable with the current recovery settings. This demo keeps the existing home position.")
            for key, label in (("position_ok", "The nozzle is at the shown point; nothing moved"),
                               ("path_clear", "The bed and parking/return path are clear")):
                checked = self.demo["checks"][key]
                send("button %s%s|_PHOENIX_DEMO_CHECK ITEM=%s VALUE=%d|%s" %
                     ("[OK] " if checked else "[ ] ", label, key, not checked, "success" if checked else "secondary"))
            if all(self.demo["checks"].values()):
                if self.demo["home_route"]:
                    send("button Home X/Y and continue|_PHOENIX_DEMO_RECOVER CONFIRM=1 HOME_MODE=XY|primary")
                send("footer_button Continue using current home position|_PHOENIX_DEMO_RECOVER CONFIRM=1 HOME_MODE=KEEP|primary")
        elif stage == "complete":
            send("text Demo complete. Returned to the same XYZ point. No heat, extrusion or file resume was performed.")
            if self.demo.get("home_mode") == "keep":
                send("text Existing home position was used; no homing command was sent. This demo did not test re-homing after a real power loss.")
            if self.demo.get("fan_warning"):
                send("text " + self.demo["fan_warning"])
        elif stage == "blocked":
            send("text " + self.demo.get("error", "Exit the demo and check the printer."))
        send("footer_button Finish demo|_PHOENIX_DEMO_EXIT|secondary")
        send("show")

    def cmd_DEMO_START(self, gcmd):
        self._demo_guard(gcmd, homed=True)
        if self.demo["phase"] != "ready":
            raise gcmd.error("Open PHOENIX_DEMO to start a new demonstration.")
        if gcmd.get_int("BED_CLEAR", 0) != 1 or gcmd.get_int("CONFIRM", 0) != 1:
            raise gcmd.error("Confirm the bed and travel path are empty before starting the demo.")
        self.toolhead.wait_moves()
        plan = self._demo_plan()
        self.demo.update(phase="positioning", plan=plan, home_route=self._demo_home_route(plan))
        self.busy = True
        try:
            self._demo_progress("positioning", "Moving to the example interruption point. Heaters remain off.")
            self._demo_move(plan["initial_lift"], self.z_speed)
            self._demo_move(plan["initial_above"], min(self.travel_speed, 30.))
            self._demo_move(plan["origin"], self.z_speed)
            self.demo["phase"] = "interrupted"
        except Exception as exc:
            self._demo_stopped(exc)
            raise gcmd.error(str(exc))
        finally:
            self.busy = False
        self.cmd_DEMO(gcmd)

    def _demo_move(self, position, speed):
        if self.demo["phase"] == "blocked":
            raise ValueError(self.demo["error"])
        self.move_to(position, speed)
        if self.demo["phase"] == "blocked":
            raise ValueError(self.demo["error"])

    def _demo_home_route(self, plan):
        return self.homing.choose(plan["lift"] + [0.])[0]

    def _demo_stopped(self, exc):
        self.demo.update(phase="blocked", error=str(exc))
        for line in ("begin Phoenix demo stopped", "text " + str(exc),
                     "footer_button Finish demo|_PHOENIX_DEMO_EXIT|secondary", "show"):
            self.gcode.respond_raw("// action:prompt_" + line)

    def cmd_DEMO_CHECK(self, gcmd):
        self._demo_guard(gcmd, homed=True)
        if self.demo["phase"] != "interrupted":
            raise gcmd.error("Start the demo before confirming its recovery checks.")
        item = gcmd.get("ITEM", "")
        if item not in self.demo["checks"]:
            raise gcmd.error("Choose a check from the demo screen.")
        self.demo["checks"][item] = bool(gcmd.get_int("VALUE", minval=0, maxval=1))
        self.cmd_DEMO(gcmd)

    def cmd_DEMO_RECOVER(self, gcmd):
        self._demo_guard(gcmd, homed=True)
        if self.demo["phase"] != "interrupted" or not all(self.demo["checks"].values()) or gcmd.get_int("CONFIRM", 0) != 1:
            raise gcmd.error("Complete the demo checks before simulating recovery.")
        plan = self.demo["plan"]
        # Legacy/native clients without HOME_MODE must also have a usable route.
        mode = gcmd.get("HOME_MODE", "XY" if self.demo["home_route"] else "KEEP").upper()
        if mode not in ("KEEP", "XY"):
            raise gcmd.error("Choose KEEP (existing home position) or XY (home X/Y).")
        if mode == "XY" and not self.demo["home_route"]:
            raise gcmd.error("Use HOME_MODE=KEEP for this demo. X and Y cannot be homed here without touching Z.")
        if any(abs(self.toolhead.get_position()[i] - plan["origin"][i]) > .01 for i in range(3)):
            raise gcmd.error("The demo position changed. Exit the demo and start again.")
        fan = self.printer.lookup_object("fan", None)
        driver = getattr(fan, "fan", None)
        previous_fan = self.object_status("fan").get("speed", 0.)
        fan_changed = False
        self.demo["home_mode"] = mode.lower()
        self.busy = True
        try:
            self._demo_progress("lifting", "Lifting for clearance.")
            self._demo_move(plan["lift"], self.z_speed)
            if mode == "XY":
                self._demo_progress("homing", "Homing X and Y. Z is not homed.")
                try:
                    # The bed mesh is still on, so a level move can dip a little.
                    z = self.homing.home(self.demo["home_route"], plan["lift"][2], plan["origin"][2])
                except HardStop as exc:
                    raise ValueError("%s Exit the demo and check the homing configuration." % exc)
                if not self._demo_heaters_off():
                    raise ValueError("Homing enabled a heater. Stop the demo and review the homing configuration.")
                if z > plan["lift"][2] + .01:
                    self._demo_move(list(plan["park"][:2]) + [z], min(self.travel_speed, 30.))
            else:
                self._demo_progress("keeping_position", "Using the existing home position. No homing command is sent in this demo path.")
                self.toolhead.dwell(1.)
                self.toolhead.wait_moves()
            self._demo_progress("parking", "Moving to park X=%.1f Y=%.1f." % tuple(plan["park"][:2]))
            self._demo_move(plan["park"], min(self.travel_speed, 30.))
            self._demo_progress("simulating_heat", "Simulating warm-up. No heaters are being turned on.")
            gcmd.respond_info("Demo: pretending to heat. Heaters stay off; the part fan will signal readiness.")
            self.toolhead.dwell(2.)
            self.toolhead.wait_moves()
            if driver and hasattr(driver, "set_speed_from_command"):
                self._demo_progress("signaling", "Simulated warm-up complete. Part fan: three full-power signals, two seconds each.")
                for _ in range(3):
                    for value in (1., 0.):
                        if self.demo["phase"] == "blocked":
                            raise ValueError(self.demo["error"])
                        fan_changed = True
                        driver.set_speed_from_command(value)
                        self.toolhead.dwell(2. if value else 1.)
                        self.toolhead.wait_moves()
                driver.set_speed_from_command(previous_fan)
                self.toolhead.wait_moves()
                fan_changed = False
            else:
                gcmd.respond_info("Demo warm-up complete. No standard part fan is configured for the signal.")
                self.demo["fan_warning"] = "No standard [fan] found; no fan signal was sent."
            self._demo_progress("returning", "Returning to the saved interruption point. No extrusion or real print will start.")
            self._demo_move(plan["above_origin"], min(self.travel_speed, 30.))
            self._demo_move(plan["origin"], self.z_speed)
            self.demo.update(phase="complete", message="Demo complete. Returned to the same XYZ; printing would resume here.")
        except Exception as exc:
            self._demo_stopped(exc)
            raise gcmd.error(str(exc))
        finally:
            if fan_changed:
                try:
                    driver.set_speed_from_command(previous_fan)
                except Exception:
                    logging.exception("Phoenix demo fan restore failed")
            self.busy = False
        self.cmd_DEMO(gcmd)

    def cmd_DEMO_EXIT(self, gcmd):
        if self.busy:
            raise gcmd.error("Wait for this demo step to finish, or use the printer emergency stop.")
        self.demo = {"phase": "off"}
        self.gcode.respond_raw("// action:prompt_end")

    def _setup_edit_allowed(self, gcmd):
        self._require_free(gcmd)
        if self.phase != "idle":
            raise gcmd.error("Finish or discard the interrupted-print recovery before changing setup.")
        if self.vsd.is_active() or self.object_status("print_stats").get("state") in ("printing", "paused"):
            raise gcmd.error("Finish the print before editing setup")
        if gcmd.get_int("CONFIRM", 0) != 1:
            raise gcmd.error("Review the setup and explicitly confirm with CONFIRM=1")

    def cmd_SETUP_PROFILE(self, gcmd):
        self._setup_edit_allowed(gcmd)
        if gcmd.get_int("USE_CURRENT", 0):
            homed = self.toolhead.get_status(self.reactor.monotonic())["homed_axes"]
            if not all(axis in homed for axis in "xy"):
                raise gcmd.error("XY is not homed. Position it using normal controls on an empty bed first.")
            self.toolhead.wait_moves()
            park = list(self.toolhead.get_position())[:2]
        else:
            park = [gcmd.get_float("X"), gcmd.get_float("Y")]
        clearance = gcmd.get_float("CLEARANCE", self.clearance, above=0.)
        old = self.park, self.clearance, self.profile_ready, self.profile_error
        try:
            self._validate_park(park, clearance)
            self.park, self.clearance, self.profile_ready, self.profile_error = park, clearance, True, None
            self._persist_setup_profile()
        except (OSError, ValueError) as exc:
            self.park, self.clearance, self.profile_ready, self.profile_error = old
            raise gcmd.error(str(exc))
        self.event("setup_changed")
        gcmd.respond_info("Park position saved. Phoenix will record automatically during your prints.")
        if gcmd.get_int("FINISH", 0):
            self.gcode.respond_raw("// action:prompt_end")
        elif gcmd.get_int("REFRESH", 0):
            self.cmd_SETUP(gcmd)

    def cmd_SETUP_SLICER(self, gcmd):
        self._setup_edit_allowed(gcmd)
        old = self.slicer_confirmed
        self.slicer_confirmed = True
        try:
            self._persist_setup_profile()
        except OSError as exc:
            self.slicer_confirmed = old
            raise gcmd.error(str(exc))
        self.event("setup_changed")
        if gcmd.get_int("REFRESH", 0):
            self.cmd_SETUP(gcmd)

    def object_status(self, name):
        obj = self.printer.lookup_object(name, None)
        return obj.get_status(self.reactor.monotonic()) if obj else {}

    def _mesh_record(self):
        """Id and data of the active mesh; checkpoints keep only the id.

        Klipper replaces z_mesh on every load or calibration and never edits an
        installed one, so object identity is a cheap change detector and the
        journal writer may read the grids while the print goes on.
        """
        z_mesh = getattr(self.printer.lookup_object("bed_mesh", None), "z_mesh", None)
        if self.mesh_cache is None or self.mesh_cache[0] is not z_mesh:
            status = self.object_status("bed_mesh")
            record = {key: status.get(key) for key in ("profile_name", "mesh_min", "mesh_max")}
            if z_mesh is None:
                record.update((key, status.get(key)) for key in ("probed_matrix", "mesh_matrix"))
            else:
                # Rounded status matrices are derived again during recovery.
                record.update(mesh_params=z_mesh.get_mesh_params(), raw_probed_matrix=z_mesh.probed_matrix,
                              raw_mesh_matrix=z_mesh.mesh_matrix)
            self.mesh_cache = (z_mesh, uuid.uuid4().hex[:16], record)
        return self.mesh_cache[1:]

    def save_gcode_state(self):
        # Capture directly, avoiding G-code dispatch and its command-error events.
        command = self.gcode.create_gcode_command(
            "SAVE_GCODE_STATE", "SAVE_GCODE_STATE NAME=__PHOENIX_CAPTURE",
            {"NAME": "__PHOENIX_CAPTURE"})
        self.move.cmd_SAVE_GCODE_STATE(command)
        state = copy.deepcopy(self.move.saved_states["__PHOENIX_CAPTURE"])
        # Coordinates of an extra GCODE_AXIS follow after XYZE and are not restored.
        return {key: value[:4] if isinstance(value, list) else value for key, value in state.items()}

    def _corrections(self):
        """Corrections between G-code and machine position that a restart forgets.

        Returns their values for the checkpoint, and warning codes for those
        that recovery may not reproduce.
        """
        values, warnings = {}, []
        skew = self.printer.lookup_object("skew_correction", None)
        if skew is not None:
            values["skew"] = {axis: getattr(skew, axis + "_factor", 0.) for axis in ("xy", "xz", "yz")}
            if any(values["skew"].values()) and not hasattr(skew, "_update_skew"):
                warnings.append("skew")
        thermals = self.printer.lookup_objects("z_thermal_adjust")
        if thermals:
            values["thermal_z"] = {name: {key: getattr(thermal, key, None) for key in
                                          ("adjust_enable", "temp_coeff", "ref_temperature", "z_adjust_mm")}
                                   for name, thermal in thermals}
        if any(getattr(thermal, "z_adjust_mm", 0.) or getattr(thermal, "last_z_adjust_mm", 0.)
               or (getattr(thermal, "adjust_enable", True) and getattr(thermal, "temp_coeff", 0.))
               for _, thermal in thermals):
            warnings.append("thermal_z")
        tilt = self.printer.lookup_object("bed_tilt", None)
        if any(getattr(tilt, axis + "_adjust", 0.) for axis in "xyz"):
            warnings.append("bed_tilt")
        mesh = self.printer.lookup_object("bed_mesh", None)
        if (any(getattr(getattr(mesh, "z_mesh", None), "mesh_offsets", ()))
                or getattr(mesh, "tool_offset", 0.)):
            warnings.append("mesh_offset")
        return values, warnings

    def _snapshot(self):
        """The state of the print between two commands; None where it cannot resume."""
        objects = self.object_status("exclude_object")
        exclusions = list(objects.get("excluded_objects", []) or [])
        if objects.get("current_object") and objects.get("current_object") in exclusions:
            # Inside an excluded object the G-code position is virtual; resuming
            # here would print the excluded object. Earlier checkpoints stay usable.
            return None
        retract = self.printer.lookup_object("firmware_retraction", None)
        if retract and getattr(retract, "is_retracted", False):
            # Do not record a hidden retract state; existing checkpoints remain usable.
            return None
        corrections, warnings = self._corrections()
        machine = list(self.toolhead.get_position())
        if len(machine) > 4:
            warnings.append("extra_axis")
        fans, fans_read = self._accessory_values("fan_generic", "speed")
        heaters, heaters_read = self._accessory_values("heater_generic", "target")
        try:
            speed = float(self.object_status("fan").get("speed", 0.))
            if not math.isfinite(speed) or not 0 <= speed <= 1:
                raise ValueError("invalid fan speed")
            fans["fan"] = speed
        except Exception as exc:
            self._warn_optional("fan", exc)
            fans_read = False
        if not (fans_read and heaters_read):
            warnings.append("accessory_unreadable")
        extruder = self.object_status("extruder")
        limits = self.toolhead.get_status(self.reactor.monotonic())
        gcode_position = list(self.move.get_status()["gcode_position"])[:4]
        return {
            "id": uuid.uuid4().hex[:12], "saved_at": time.time(),
            "offset": self.vsd.file_position, "machine_position": machine[:4],
            "gcode_position": gcode_position,
            "gcode_state": self.save_gcode_state(), "layer_z": self.layer_z,
            "z_above_layer": None if self.layer_z is None else gcode_position[2] - self.layer_z,
            "mesh_id": self._mesh_record()[0],
            "corrections": corrections, "warnings": warnings,
            "extruder_target": extruder.get("target", 0.),
            "bed_target": self.object_status("heater_bed").get("target", 0.),
            "heaters": heaters,
            "excluded_objects": exclusions,
            "fans": fans,
            "pressure_advance": extruder.get("pressure_advance", 0.),
            "smooth_time": extruder.get("smooth_time", 0.04),
            "motion_limits": {key: limits[key] for key in
                              ("max_velocity", "max_accel", "square_corner_velocity",
                               "minimum_cruise_ratio", "max_accel_to_decel") if key in limits},
        }

    def _sample(self, eventtime):
        try:
            delay = self._record()
        except Exception as exc:
            delay = self._recording_failed(exc)
        return eventtime + delay

    def _recording_failed(self, exc):
        """Keep the job and its checkpoints; return the delay before the next try."""
        self.sample_error = str(exc)
        if self.sample_error not in self.optional_warnings:
            self.optional_warnings.add(self.sample_error)
            logging.exception("Phoenix checkpoint skipped")
        self.retry_delay = min(max(self.interval, 2. * self.retry_delay), FAILURE_RETRY)
        return self.retry_delay

    def _record(self):
        """One timer tick: follow the print and take a checkpoint when it can resume there.

        Returns the delay before the next tick.
        """
        if self.shutdown_seen or self.closing:
            return self.interval
        current = getattr(self.vsd, "current_file", None)
        if self.unsupported_file is not None and current is not self.unsupported_file:
            self._unsupported_print_ended()
        if self.start_file is not None and not self.busy:
            self._retry_start()
        if self._recovering():
            if self.reason != "print_error" or current is not self.active_file or not self.vsd.is_active():
                self.recovery.watch(self.reactor.monotonic())
                return self.interval
            self._record_again()
        if not self.active:
            return self.interval
        if self.writer.error:
            self.writer.submit(self.job)
        state = self.object_status("print_stats").get("state")
        if state in ("complete", "cancelled"):
            self._finish(state)
            return self.interval
        if state == "error":
            self._offer_recovery("print_error")
            return self.interval
        if self._file_replaced():
            self._finish("file_changed")
            return self.interval
        # Exclusions made while paused or inside an excluded object get no
        # checkpoint; keep the newest list on the job so recovery has it.
        excluded = list(self.object_status("exclude_object").get("excluded_objects") or [])
        if excluded != self.job.get("excluded_latest", []):
            self.job["excluded_latest"] = excluded
            self.writer.submit(self.job)
        if state == "paused":
            # The pause macro parks the head away from the last checkpoint.
            # A power loss now must start from the paused position.
            if not self.gcode.get_mutex().test() and self.head_at_rest(self.reactor.monotonic()):
                self.note_head_position(list(self.toolhead.get_position())[:4])
            return self.interval
        # Printing again: the head is back at the print. Clear at once, not only
        # on the next successful checkpoint.
        self.note_head_position(None)
        if not self.vsd.is_active() or not self._boundary_reachable():
            return BOUNDARY_RETRY
        with self.gcode.get_mutex():
            # The print may have paused, ended or changed while this waited.
            if (not self.active or not self.vsd.is_active() or self.vsd.is_cmd_from_sd()
                    or self._file_replaced()):
                return BOUNDARY_RETRY
            self._store(self._snapshot())
        self.sample_error, self.retry_delay = None, 0.
        return self.interval

    def _boundary_reachable(self):
        """Whether to queue for the gap between two commands of the file now.

        A checkpoint is only valid between complete commands, never while a
        macro has yielded halfway. In a dense print that gap is open for an
        instant, so Phoenix waits for the G-code lock like a console command
        and gets it when the running command ends. The file reader then rests
        for 50 ms, which is harmless only while enough motion is queued.
        """
        if not self.vsd.is_cmd_from_sd() and not self.gcode.get_mutex().test():
            return True
        status = self.toolhead.get_status(self.reactor.monotonic())
        return (status.get("print_time", 0.) - status.get("estimated_print_time", 0.)) >= MIN_MOTION_BUFFER

    def _file_replaced(self):
        current = getattr(self.vsd, "current_file", None)
        return (self.active_file is not None and current is not None
                and current is not self.active_file)

    def _record_again(self):
        """The file goes on after an error (M24): it is the running print again."""
        self._drop_recovery()
        self.job["recovery"] = None
        self.active, self.state, self.reason = True, "recording", ""
        self.event("recording_started")

    def head_at_rest(self, eventtime):
        """While moves are queued, get_position() is where the head will be."""
        print_time, estimated_print_time, lookahead_empty = self.toolhead.check_busy(eventtime)
        return lookahead_empty and print_time <= estimated_print_time

    def note_head_position(self, position):
        if not self.shutdown_seen and self.job.get("paused_position") != position:
            self.job["paused_position"] = position
            self.writer.submit(self.job)

    def _store(self, snapshot):
        """Add a checkpoint to the job. Entries are replaced, never edited: the
        journal writer may still be reading them."""
        job = self.job
        if snapshot is None or snapshot["offset"] >= job["file"]["size"]:
            return
        self._note_max_z(snapshot["machine_position"][2])
        job["warnings"] = snapshot["warnings"]
        self._note_objects()
        points = job["checkpoints"]
        # A stationary SD offset does not mean stationary MCU time.
        if points and (points[-1]["offset"] == snapshot["offset"] or len(points) > 1 and abs(
                points[-1]["saved_at"] - points[-2]["saved_at"]) < HISTORY_SPACING):
            points = points[:-1]
        job["checkpoints"] = (points + [snapshot])[-self.history_size:]
        used = {point.get("mesh_id") for point in job["checkpoints"]}
        meshes = dict(job.get("meshes", {}), **{snapshot["mesh_id"]: self._mesh_record()[1]})
        job["meshes"] = {key: value for key, value in meshes.items() if key in used}
        self.writer.submit(job)

    def _note_objects(self):
        """Object definitions, once per job, so recovery can list objects again.

        Klipper builds a new list for every change. A bad definition is optional
        data and must not cost the checkpoint.
        """
        definitions = self.object_status("exclude_object").get("objects")
        if not definitions or definitions is self.objects_seen:
            return
        self.objects_seen = definitions
        try:
            self.job["objects"] = json.loads(canonical(definitions).decode("ascii"))
        except Exception:
            logging.exception("Phoenix could not record object definitions")

    def _note_max_z(self, z):
        # Highest commanded Z in this job: a finished sequential object may
        # stand taller than the layer being printed when power failed.
        if math.isfinite(z) and (self.job.get("max_z") is None or z > self.job["max_z"]):
            self.job["max_z"] = z

    def _finish(self, phase):
        recording, self.active, self.closing = self.active, False, True
        if self.recovery:
            self.recovery.halt()

        def close_record():
            self.writer.drain()
            self.journal.terminal(phase)
            self.journal.clear_fence()
        try:
            run_disk_task(self.reactor, close_record)
        except Exception:
            # Not closed on disk: while recording, the next sample tries again.
            self.active = recording
            raise
        finally:
            self.closing = False
        self._drop_recovery()
        self.state, self.job = "idle", None
        self.event(phase)

    def _drop_recovery(self):
        if self.recovery:
            self.recovery.close()
            self.recovery = None
            if self.prompt_open:
                self._close_prompt()

    def _require_free(self, gcmd):
        if self.demo["phase"] != "off":
            raise gcmd.error("Finish the Phoenix demo before using setup, recovery or starting a print.")
        if self.busy or self.recovery and self.recovery.busy:
            raise gcmd.error("Phoenix is still working. Wait for the current step to finish.")
        if not self.writer:
            raise gcmd.error(self.error or "Phoenix is not ready")

    def _recovery_for(self, gcmd):
        """The recovery that a command is meant for."""
        self._require_free(gcmd)
        if self._recovering():
            return self.recovery
        if self.phase == "blocked":
            raise gcmd.error("Recovery needs attention. " + (self.error or ""))
        raise gcmd.error("There is no interrupted print to recover. Phoenix records automatically when you print.")

    def _disable_recording(self, message):
        """This printer is not supported: say so once and leave the print alone.

        An interrupted print that waits for recovery stays on disk and returns
        after this one.
        """
        self.unsupported_file = getattr(self.vsd, "current_file", None)
        self.error = "Phoenix: recovery off for this print. %s." % message
        self.event("recovery_disabled")
        self._safe_notice(self.error + " Phoenix has not cancelled the print.")

    def _unsupported_print_ended(self):
        self.unsupported_file, self.error = None, None
        self.event("complete")

    def _warn_optional(self, key, exc):
        if key not in self.optional_warnings:
            self.optional_warnings.add(key)
            logging.warning("Phoenix skipped %s: %s", key, exc)

    def _accessory_values(self, prefix, field):
        """Readable values by name, and whether every accessory could be read."""
        values, complete = {}, True
        try:
            devices = self.printer.lookup_objects(prefix)
        except Exception as exc:
            self._warn_optional(prefix, exc)
            return values, False
        for name, obj in devices:
            try:
                short = name.split(" ", 1)[1]
                if not SAFE_NAME.fullmatch(short):
                    raise ValueError("unsupported accessory name")
                value = float(obj.get_status(self.reactor.monotonic())[field])
                if not math.isfinite(value) or value < 0 or (field == "speed" and value > 1):
                    raise ValueError("invalid accessory reading")
                values[short if prefix == "heater_generic" else name] = value
            except Exception as exc:
                self._warn_optional(name, exc)
                complete = False
        return values, complete

    def check_supported(self):
        """The only reasons for never recording: recovery could not move this printer."""
        settings = self.settings()
        # Kalico's limited_* variants only cap per-axis acceleration.
        if settings.get("printer", {}).get("kinematics") not in (
                "cartesian", "corexy", "limited_cartesian", "limited_corexy"):
            raise HardStop("unsupported_printer", "Phoenix supports Cartesian and CoreXY printers")
        for section in settings:
            if section.split(" ")[0] in ("dual_carriage", "extruder1"):
                raise HardStop("unsupported_printer", "Unsupported recovery configuration: " + section)

    def cmd_START(self, gcmd):
        if not self.vsd.is_cmd_from_sd() or not self.vsd.file_path():
            raise gcmd.error("PHOENIX_START must run inside a virtual-SD print")
        current = getattr(self.vsd, "current_file", None)
        # A second hook in the same open print is not a new print, even when
        # the slicer and PRINT_START both contain PHOENIX_START.
        if current is not None and (current in (self.unsupported_file, self.start_file)
                                    or self.active and current is self.active_file):
            return
        try:
            self.check_supported()
        except ValueError as exc:
            self._disable_recording(str(exc))
            return
        try:
            self._start_recording()
        except Exception as exc:
            self._recording_failed(exc)

    def _start_recording(self):
        """Open a new job on disk. While start_file is set, the timer tries again."""
        current = self.start_file = getattr(self.vsd, "current_file", None)
        replace_recovery = self.job is not None
        # Copy all Klipper-owned state before yielding. The worker sees no APIs.
        path, root = self.vsd.file_path(), self.vsd.sdcard_dirname
        settings = copy.deepcopy(self.settings())
        metadata = {"id": uuid.uuid4().hex, "phase": "recording", "checkpoints": [],
                    "version": VERSION}
        self.active, self.busy, self.state = False, True, "starting"
        self._drop_recovery()
        self.demo = {"phase": "off"}
        self.event("recording_initializing")
        timings = {"replaced_recovery": replace_recovery}
        started = time.monotonic()
        logging.info("Phoenix startup begin: version=%s replace=%s", VERSION, replace_recovery)

        def open_job():
            self._open_journal()
            return initialize_recording(self.writer, self.journal, path, root, metadata,
                                        settings, replace_recovery, timings)
        try:
            self.job = run_disk_task(self.reactor, open_job)
        except Exception as exc:
            timings["error"] = str(exc)
            raise
        finally:
            self.busy = False
            timings["total_ms"] = round((time.monotonic()-started)*1000., 3)
            self.startup_timing = dict(timings)
            logging.info("Phoenix startup timing: %s", json.dumps(timings, sort_keys=True))
        self.start_file, self.error = None, None
        self._reset_recording_state()
        if self.shutdown_seen or getattr(self.vsd, "current_file", None) is not current:
            # This print is over before anything was recorded.
            self._finish("not_started")
            return
        self.active, self.state, self.layer_z = True, "recording", None
        self.active_file = current
        self.event("recording_started")
        if replace_recovery:
            self._safe_notice("New print started. Previous Phoenix recovery was discarded automatically.")

    def _open_journal(self):
        """Nothing readable was left at startup: set it aside so that recording works."""
        if self.writer is None:
            self.journal = Journal.replace_damaged(self.directory)
            self.writer = JournalWriter(self.journal)

    def _reset_recording_state(self):
        self.optional_warnings.clear()
        self.sample_error, self.retry_delay, self.objects_seen, self.reason = None, 0., None, ""

    def _retry_start(self):
        if (getattr(self.vsd, "current_file", None) is self.start_file
                and self.object_status("print_stats").get("state") in ("printing", "paused")):
            self._start_recording()
        else:
            self._abandon_start()

    def _abandon_start(self):
        self.start_file = None
        self.state, self.job = "idle", None
        self.event("not_started")

    def cmd_END(self, gcmd):
        if self.unsupported_file is not None:
            self._unsupported_print_ended()
        elif self.start_file is not None:
            self._abandon_start()
        elif self.active:
            try:
                self._finish("complete")
            except Exception as exc:
                self._recording_failed(exc)

    def cmd_LAYER(self, gcmd):
        try:
            z = gcmd.get_float("Z", minval=0.)
            if not math.isfinite(z) or z < 0.:
                raise ValueError("Layer Z must be a finite non-negative number")
            self.layer_z = z
        except Exception as exc:
            self.layer_z = None
            self._warn_optional("PHOENIX_LAYER", exc)

    def get_status(self, eventtime):
        """An exception here would shut the printer down, also in the middle of a print."""
        status = {"api_version": 1, "version": VERSION, "phase": "starting", "busy": True,
                  "recovery_available": False, "recovery": None, "error": None}
        # Moonraker may ask while Klipper still connects to its MCUs.
        if self.ready:
            try:
                status = self._status(eventtime)
            except Exception as exc:
                self._warn_optional("status", exc)
                status.update(phase="blocked", error="Phoenix status failed: %s" % exc)
        return status

    def _status(self, eventtime):
        points = self.job.get("checkpoints", []) if self.job else []
        summary = [{"id": p["id"], "index": index, "saved_at": p["saved_at"],
                    "offset": p["offset"], "machine_position": p["machine_position"][:3],
                    "gcode_position": p["gcode_position"][:3], "layer_z": p["layer_z"],
                    "z_above_layer": p["z_above_layer"],
                    "extruder_target": p.get("extruder_target"),
                    "bed_target": p.get("bed_target"),
                    "selectable": self.selectable(points[-1], p)}
                   for index, p in enumerate(reversed(points))]
        demo = copy.deepcopy(self.demo)
        demo["home_xy_available"] = bool(demo.pop("home_route", self.homing.mode != "off"))
        demo["home_modes"] = ["keep", "xy"] if demo["home_xy_available"] else ["keep"]
        demo["park_source"] = "saved_profile" if self.profile_ready else "example"
        demo["homed_axes"] = self.toolhead.get_status(eventtime).get("homed_axes", "")
        try:
            demo["heaters_off"] = self._demo_heaters_off()
        except Exception as exc:
            self._warn_optional("demo heater check", exc)
            demo["heaters_off"] = False
        demo["can_start"] = (demo["phase"] == "ready" and self.phase == "idle" and not self.busy
                             and not self.vsd.is_active() and demo["heaters_off"]
                             and all(axis in demo["homed_axes"] for axis in "xyz")
                             and self.object_status("print_stats").get("state") not in ("printing", "paused"))
        recovering = self._recovering()
        warning_codes, recording_warning = self._recording_warning()
        return {"api_version": 1, "version": VERSION, "phase": self.phase,
                "revision": self.revision, "busy": self.busy or recovering and self.recovery.busy,
                "recovery_available": self.phase == "detected",
                "recovery": self.recovery.status() if self.recovery else None,
                "config_review_needed": False,
                "home_xy": self.recovery.home_mode if recovering else self.homing.mode,
                "job_id": self.job.get("id") if self.job else None,
                "filename": self.job.get("file", {}).get("relative_path") if self.job else None,
                "file_size": self.job.get("file", {}).get("size") if self.job else None,
                "reason": self.reason, "error": self._shown_error(),
                "profile_ready": self.profile_ready,
                "checks": self.recovery.legacy_checks() if recovering else dict.fromkeys(LEGACY_CHECKS, False),
                "setup": self._setup_status(eventtime),
                "demo": demo,
                "analysis": self._analysis(),
                "startup_timing": copy.deepcopy(self.startup_timing),
                "selected_index": self.recovery.selected if recovering else 0, "checkpoints": summary,
                "assumed_position": self._assumed_position()[0],
                "plan": (copy.deepcopy(self.recovery.plan)
                         if recovering and self.recovery.stage not in BEFORE_LIFT else None),
                "recording_warning": recording_warning, "recording_warning_codes": warning_codes,
                "storage_error": self.writer.error if self.writer else self.error,
                "journal_fallback": self.journal.fallback if self.journal else False,
                "uncertainties": ["axes_assumed_unchanged", "queued_motion", "z_hop", "sample_gap"],
                "capabilities": {"z_homing": False, "z_hop": True,
                                 "checkpoint_selection": True, "arbitrary_line_selection": False,
                                 "automatic_resume": True}}

    def _shown_error(self):
        if self.unsupported_file is None and self._recovering():
            blocker = self.recovery.blocker
            return blocker["text"] if blocker else self.recovery.error
        return self.error

    def _assumed_position(self):
        """Where the head is taken to be, and per axis how that is known."""
        points = self.job.get("checkpoints") if self.job else None
        if not points:
            return None, None
        if self._recovering():
            return self.recovery.assumed_position()
        return list(points[-1]["machine_position"][:3]), dict.fromkeys("xyz", "recorded")

    def _recording_warning(self):
        """Codes and text of what a user should know about the recording of the running print."""
        if self.start_file is not None and self.sample_error:
            return ["not_started"], ("Recording has not started yet: %s. Phoenix keeps trying."
                                     % self.sample_error)
        if not self.active:
            return [], None
        if self.writer.error:
            return ["storage_failed"], ("Checkpoints cannot be saved: %s. Phoenix keeps trying."
                                        % self.writer.error)
        if self.sample_error:
            return ["sample_skipped"], ("The last checkpoint was skipped: %s. Phoenix keeps trying."
                                        % self.sample_error)
        codes = list(self.job.get("warnings", []))
        return codes, " ".join(RECORDED_WARNINGS[code] for code in codes) or None

    def _analysis(self):
        """What a recovery starts from. Everything here is commanded, nothing is measured."""
        points = self.job.get("checkpoints", []) if self.job else []
        latest = points[-1] if points else None
        position, source = self._assumed_position()
        return {"schema": 2, "applicable": bool(points),
                "last_checkpoint": ({"id": latest["id"], "saved_at": latest["saved_at"],
                                     "offset": latest["offset"]} if latest else None),
                "assumed_position": position, "position_source": source,
                "candidate_resume_offset": (self.recovery.point["offset"]
                                            if latest and self._recovering() else None)}

    def cmd_ANALYZE(self, gcmd):
        analysis = self._analysis()
        if gcmd.get_int("DETAILS", 0):
            gcmd.respond_info(json.dumps(analysis, indent=2))
            return
        if not analysis["applicable"]:
            gcmd.respond_info("Phoenix: no saved print.")
            return
        lines = ["Phoenix: head assumed at X=%.2f Y=%.2f Z=%.2f (commanded, not measured)."
                 % tuple(analysis["assumed_position"])]
        if self._recovering():
            lines += [self.recovery.blocker["text"]] if self.recovery.blocker else []
            lines += self.recovery.warnings.values()
        gcmd.respond_info("\n".join(lines))

    def cmd_STATUS(self, gcmd):
        if gcmd.get_int("DETAILS", 0):
            gcmd.respond_info(json.dumps(self.get_status(self.reactor.monotonic()), indent=2))
            return
        if self.demo["phase"] != "off":
            gcmd.respond_info("A demonstration is open; no real print is being recovered. Continue or finish in PHOENIX_DEMO.")
            return
        messages = {"idle": "No interrupted print. Recording starts automatically with your print.",
                    "starting": "Initializing recovery recording. Disk work is running in the background.",
                    "recording": "Recording the current print. No manual action needed.",
                    "detected": "An interrupted print is available. Open PHOENIX_RECOVERY.",
                    "prepared": "The nozzle is parked. Continue in PHOENIX_RECOVERY.",
                    "blocked": "Recovery needs attention: " + (self._shown_error() or "Open PHOENIX_RECOVERY."),
                    "preparing": "Preparing the printer for recovery.", "heating": "Waiting for printing temperatures.",
                    "returning": "Returning to the selected print position."}
        gcmd.respond_info(messages.get(self.phase, "Open PHOENIX_RECOVERY to check progress."))

    def selectable(self, latest, point):
        """Older points must stay on the latest layer (G-code Z, mesh-free)."""
        if point is latest:
            return True
        if abs(latest["machine_position"][2] - point["machine_position"][2]) > self.max_selection_z_delta:
            return False
        if latest.get("layer_z") is not None and point.get("layer_z") is not None:
            return abs(latest["layer_z"] - point["layer_z"]) <= SELECTION_TOLERANCE
        return point["gcode_position"][2] >= latest["gcode_position"][2] - SELECTION_TOLERANCE

    def move_to(self, xyz, speed):
        """Move in machine coordinates and return when the head is there."""
        self.toolhead.move(list(xyz) + list(self.toolhead.get_position())[3:], speed)
        self.toolhead.wait_moves()
        self.check_running()
        self.move.reset_last_position()

    def check_running(self):
        """After a shutdown wait_moves() returns at once and get_position() is the end of
        a move that stopped on its way."""
        if self.shutdown_seen:
            raise self.gcode.error("Klipper has shut down. Restart it to recover the print.")

    def recording_resumed(self):
        """The recovered print runs: record it like any other."""
        self.active, self.state = True, "recording"
        self.active_file = getattr(self.vsd, "current_file", None)
        self.writer.submit(self.job)
        self.restore_idle_timeout()
        self.event("resumed")
        if self.prompt_open:
            self._close_prompt()
        self._safe_notice("Phoenix: print resumed.")

    # Recovery commands. Recovery decides whether a step is possible now.

    def cmd_RECOVER(self, gcmd):
        self._recovery_for(gcmd).recover(gcmd.get("MODE", "GUIDED").upper(), bool(gcmd.get_int("CONFIRM", 0)))

    def cmd_CHECK(self, gcmd):
        recovery, item = self._recovery_for(gcmd), gcmd.get("ITEM")
        recovery.check(item, bool(gcmd.get_int("VALUE", minval=0, maxval=1)))
        if item.lower() not in CHECKS:
            self._announce_warnings(gcmd)

    def cmd_SELECT(self, gcmd):
        self._recovery_for(gcmd).select(gcmd.get_int("INDEX", minval=0))

    def cmd_LIFT(self, gcmd):
        self._recovery_for(gcmd).lift()

    def cmd_PREPARE(self, gcmd):
        self.cmd_LIFT(gcmd)
        self._announce_warnings(gcmd)

    def _announce_warnings(self, gcmd):
        """Interfaces of the 0.4.x time do not know status.recovery and its warnings."""
        for text in self.recovery.new_warnings():
            gcmd.respond_info("Phoenix warning: " + text)

    def cmd_HEAT(self, gcmd):
        self._recovery_for(gcmd).heat()

    def cmd_PRIME(self, gcmd):
        self._recovery_for(gcmd).prime(gcmd.get_float("LENGTH", 10.))

    def cmd_RESUME(self, gcmd):
        self._recovery_for(gcmd).resume()

    def cmd_CANCEL(self, gcmd):
        self._recovery_for(gcmd).cancel()

    def cmd_DISCARD(self, gcmd):
        self._open_journal()
        self._require_free(gcmd)
        if gcmd.get_int("CONFIRM", 0) != 1:
            raise gcmd.error("Use PHOENIX_DISCARD CONFIRM=1 to forget this recovery")
        self._finish("discarded")
        self.error = None

    def cmd_PROMPT(self, gcmd):
        self._show_recovery_prompt(view=gcmd.get("VIEW", "").lower())

    def cmd_CLOSE_PROMPT(self, gcmd):
        self._close_prompt()

    def _close_prompt(self):
        self.prompt_open = False
        self.gcode.respond_raw("// action:prompt_end")

    def _show_recovery_prompt(self, notice=None, view=""):
        """Also called from timers and after errors, where an exception would end in a shutdown."""
        try:
            self._send_recovery_prompt(notice, view)
        except Exception:
            logging.exception("Phoenix pop-up failed")

    def _send_recovery_prompt(self, notice, view):
        # Standard action:prompt protocol; no separate web server or UI dependency.
        self.prompt_open = self._recovering()
        if self.prompt_open:
            lines = recovery_screen(self.recovery, view, notice, self.selectable)
        else:
            lines = ["text " + (notice or self.error or {
                "idle": "No interrupted print to recover. Recording starts automatically when you print.",
                "recording": "Your print is being recorded. No manual action is needed."}.get(
                    self.state, "Phoenix is starting to record."))]
        for line in ["begin Phoenix %s - print recovery" % VERSION] + lines + [
                "footer_button Close|PHOENIX_CLOSE_PROMPT|secondary", "show"]:
            self.gcode.respond_raw("// action:prompt_" + line)


def load_config(config):
    return Phoenix(config)
