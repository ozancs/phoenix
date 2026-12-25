"""Contract tests with Klipper-shaped fakes, not a hardware simulation."""
import copy
import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

from klippy.extras.phoenix import Phoenix
from klippy.extras.phoenix_core import digest, file_identity, motion_settings
from test_core import snapshot


class CommandError(ValueError):
    """The only exception that Klipper takes from a command without shutting down."""


class Command:
    def __init__(self, **params):
        self.params, self.messages = params, []

    def get(self, key, default=None):
        return self.params.get(key, default)

    def get_int(self, key, default=None, minval=None, maxval=None):
        value = int(self.params.get(key, default))
        if minval is not None and value < minval or maxval is not None and value > maxval:
            raise ValueError("Parameter out of range")
        return value

    def get_float(self, key, default=None, **kwargs):
        return float(self.params.get(key, default))

    error = CommandError

    def respond_info(self, message):
        self.messages.append(message)


class Mutex:
    locked = False
    on_wait = None

    def test(self):
        return self.locked

    def __enter__(self):
        if self.locked:
            self.on_wait()  # The running command ends and hands the lock over.
        self.locked = True

    def __exit__(self, *args):
        self.locked = False


class GCode:
    def __init__(self, printer):
        self.printer = printer
        self.commands, self.lines, self.handlers = [], [], {}
        self.mutex = Mutex()
        self.on_command = self.fails_on = None

    def register_command(self, name, handler, **kwargs):
        if handler is None:
            return self.handlers.pop(name, None)
        self.handlers[name] = handler

    def create_gcode_command(self, name, line, params):
        return Command(**params)

    def respond_raw(self, message):
        self.lines.append(message)

    respond_info = respond_raw

    error = CommandError

    def get_mutex(self):
        return self.mutex

    def run_script_from_command(self, script):
        self.commands.append(script)
        command = script.split()[0]
        if command == self.fails_on:
            raise ValueError(command + " failed")
        params = dict(part.split("=", 1) for part in script.split()[1:] if "=" in part)
        if command == "SAVE_GCODE_STATE":
            self.printer.move.saved_states[params["NAME"]] = copy.deepcopy(self.printer.move.state)
        elif command == "RESTORE_GCODE_STATE":
            self.printer.move.restored = copy.deepcopy(self.printer.move.saved_states[params["NAME"]])
        if self.on_command:
            self.on_command(script)


class Move:
    def __init__(self):
        self.saved_states = {}
        self.state = snapshot()["gcode_state"]
        self.restored = None

    def cmd_SAVE_GCODE_STATE(self, gcmd):
        self.saved_states[gcmd.get("NAME", "default")] = copy.deepcopy(self.state)

    def get_status(self, *args):
        position = self.state["last_position"]
        return {"gcode_position": position, "position": position, "absolute_coordinates": True}

    def reset_last_position(self):
        pass


class Kinematics:
    def __init__(self):
        self.homed = []

    def home(self, homing_state):
        self.homed.append(homing_state.get_axes())

    def check_move(self, move):
        pass

    def get_steppers(self):
        return []


class Toolhead:
    def __init__(self):
        self.kinematics = Kinematics()
        self.position = [0., 0., 0., 0.]
        self.moves, self.set_positions = [], []
        self.homed_axes = "xyz"
        self.queued_motion = 0.

    def get_position(self):
        return list(self.position)

    def get_last_move_time(self):
        return 0.

    def set_position(self, newpos, homing_axes=""):
        self.position[:3] = newpos[:3]
        self.homed_axes = homing_axes
        self.set_positions.append(list(newpos))

    def get_status(self, *args):
        return {"axis_minimum": [0., 0., 0.], "axis_maximum": [250., 250., 250.],
                "homed_axes": self.homed_axes, "max_velocity": 200., "max_accel": 3000.,
                "print_time": self.queued_motion, "estimated_print_time": 0.}

    def get_kinematics(self):
        return self.kinematics

    def check_busy(self, eventtime):
        return self.queued_motion, 0., not self.queued_motion

    def move(self, position, speed):
        self.kinematics.check_move(SimpleNamespace(end_pos=position, move_error=CommandError))
        self.position = list(position)
        self.moves.append((list(position), speed))

    def wait_moves(self):
        pass

    def dwell(self, seconds):
        pass


class SD:
    def __init__(self, root):
        self.sdcard_dirname = str(root)
        self.path = root / "example.gcode"
        self.path.write_bytes(b"G90\nG1 X100\nG1 X120\nPHOENIX_END\n")
        self.file_position = 12
        self.next_file_position = 12
        self.active = self.from_sd = False
        self.loaded = None
        self.current_file = object()

    def get_status(self, *args):
        return {}

    def file_path(self):
        return str(self.path)

    def is_active(self):
        return self.active

    def is_cmd_from_sd(self):
        return self.from_sd

    def _reset_file(self):
        self.file_position = 0

    def _load_file(self, gcmd, filename, check_subdirs=False):
        self.loaded = filename
        self.current_file = object()

    def do_resume(self):
        self.active = True


class TestCompletion:
    """Host fake: pump an optional callback while disk work completes.

    Real Klipper uses a greenlet reactor, not this threading.Event implementation.
    """
    def __init__(self, reactor):
        self.reactor = reactor
        self.ready = threading.Event()
        self.result = None

    def wait(self):
        while True:  # Other work gets a turn also when the disk is fast.
            if self.reactor.on_wait:
                self.reactor.on_wait()
            if self.ready.wait(.001):
                break
        return self.result


class TestReactor:
    NOW, NEVER = 0., 9999999999999999.

    def __init__(self):
        self.on_wait = None
        self.clock = 100.
        self.timers = []

    def monotonic(self):
        return self.clock

    def register_timer(self, callback, waketime=NEVER):
        timer = SimpleNamespace(callback=callback, waketime=waketime)
        self.timers.append(timer)
        return timer

    def update_timer(self, timer, waketime):
        timer.waketime = waketime

    def unregister_timer(self, timer):
        self.timers.remove(timer)

    def completion(self):
        return TestCompletion(self)

    def async_complete(self, completion, result):
        completion.result = result
        completion.ready.set()

    def run(self, seconds=0.):
        """Fire due timers while the clock advances."""
        end = self.clock + seconds
        while True:
            for timer in list(self.timers):
                if timer.waketime <= self.clock:
                    timer.waketime = self.NEVER
                    timer.waketime = timer.callback(self.clock)
            if self.clock >= end:
                return
            self.clock = min(end, self.clock + .25)


class Heater:
    """Reports what it is told; a target is reached at once unless slow."""
    slow = False

    def __init__(self, temperature=0., target=0.):
        self.temperature, self.target = temperature, target

    def get_status(self, eventtime):
        return {"temperature": self.temperature, "target": self.target}


class Heaters:
    def __init__(self, printer):
        self.printer, self.log = printer, []

    def lookup_heater(self, name):
        return name

    def set_temperature(self, name, target):
        self.log.append((name, target))
        heater = self.printer.objects.get(name) or self.printer.objects["heater_generic " + name]
        heater.target = target
        if not heater.slow:
            heater.temperature = target


class Printer:
    command_error = CommandError

    def __init__(self, root):
        self.reactor = TestReactor()
        self.move, self.toolhead, self.sd = Move(), Toolhead(), SD(root)
        self.gcode = GCode(self)
        self.settings = {"printer": {"kinematics": "corexy"}}
        self.stats = {"state": "standby"}
        self.objects = {
            "gcode": self.gcode, "gcode_move": self.move, "toolhead": self.toolhead,
            "virtual_sdcard": self.sd,
            "configfile": SimpleNamespace(get_status=lambda t: {"settings": self.settings}),
            "print_stats": SimpleNamespace(get_status=lambda t: self.stats),
            "extruder": Heater(210., 210.), "heaters": Heaters(self),
            "fan": SimpleNamespace(get_status=lambda t: {"speed": .4}),
            "gcode_macro": SimpleNamespace(load_template=self.load_template),
        }
        self.forget_guards()

    def forget_guards(self):
        """Phoenix wraps these when it starts; a new Klipper process has new ones."""
        self.toolhead.kinematics = Kinematics()
        self.gcode.handlers["G28"] = lambda gcmd: self.home([
            index for index, axis in enumerate("XYZ") if axis in gcmd.params] or [0, 1, 2])

    def home(self, axes):
        self.toolhead.kinematics.home(SimpleNamespace(get_axes=lambda: axes))

    def get_reactor(self):
        return self.reactor

    def restart(self):
        """What Klipper forgets: the open file, homing and heater targets."""
        self.sd.active = self.sd.from_sd = False
        self.stats["state"] = "standby"
        self.toolhead.homed_axes = ""
        for heater in self.objects.values():
            if isinstance(heater, Heater):
                heater.target = heater.temperature = 0.

    def lookup_object(self, name, default=None):
        return self.objects.get(name, default)

    def load_template(self, config, name, default=""):
        def run():
            text = config.get(name, default)
            if text:
                self.gcode.run_script_from_command(text)
        return SimpleNamespace(run_gcode_from_command=run, render=lambda: config.get(name, default))

    def load_object(self, config, name):
        return self.objects[name]

    def lookup_objects(self, prefix):
        return [(name, obj) for name, obj in self.objects.items()
                if name == prefix or name.startswith(prefix + " ")]

    def register_event_handler(self, *args):
        pass


class Config:
    def __init__(self, printer, directory):
        self.printer = printer
        self.values = {"state_path": str(directory), "profile_ready": True,
                       "park_x": 10., "park_y": 10.}

    def get_printer(self):
        return self.printer

    def get(self, key, default=None, **kwargs):
        return self.values.get(key, default)

    getfloat = getint = getboolean = get


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.printer = Printer(self.root)
        self.config = Config(self.printer, self.root / "state")
        self.phoenix = Phoenix(self.config)
        self.phoenix._ready()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.phoenix.writer.flush)

    def saved_job(self):
        """A print with two checkpoints, on disk."""
        p = self.phoenix
        p.job = {"id": "job1", "phase": "recording", "version": "0.1.0",
                 "file": file_identity(self.printer.sd.path, self.root),
                 "motion_config": motion_settings(p.settings()),
                 "checkpoints": [snapshot(20., x=100., offset=12),
                                 snapshot(20.6, x=130., offset=20)]}
        p.journal.save(p.job)
        return p

    def interrupted(self):
        """The saved print, found after a restart of Klipper."""
        p = self.saved_job()
        self.printer.restart()
        p._offer_recovery("unclean_shutdown")
        return p

    def printing(self):
        """The saved print while it still runs."""
        p = self.saved_job()
        p.active, p.state, p.active_file = True, "recording", self.printer.sd.current_file
        self.printer.sd.active = True
        self.printer.stats["state"] = "printing"
        return p

    def boot(self):
        """Klipper restarts and finds what is on disk."""
        self.phoenix.writer.drain()
        self.printer.restart()
        self.printer.forget_guards()
        self.printer.reactor.timers.clear()
        self.phoenix = Phoenix(self.config)
        self.phoenix._ready()
        self.addCleanup(self.phoenix.writer.drain)
        self.printer.reactor.run(.5)
        return self.phoenix

    def send(self, name, **params):
        self.printer.gcode.handlers["PHOENIX_" + name](Command(**params))

    def run_recovery(self, *steps):
        """Send commands and let each one finish."""
        for step in steps:
            self.send(*step) if isinstance(step, tuple) else self.send(step)
            self.printer.reactor.run()

    def lift(self):
        self.send("CHECK", ITEM="part_attached", VALUE=1)
        self.send("CHECK", ITEM="path_clear", VALUE=1)
        self.run_recovery("LIFT")
        self.assertEqual(self.phoenix.recovery.stage, "parked")

    def test_status_before_ready_does_not_raise(self):
        boot = Phoenix(self.config)
        status = boot.get_status(0)
        self.assertEqual(status["phase"], "starting")
        boot._ready()
        self.assertNotEqual(boot.get_status(0)["phase"], "starting")
        boot.job = {"checkpoints": [{"broken": True}]}
        with self.assertLogs(level="WARNING"):
            self.assertIn("status failed", boot.get_status(0)["error"])

    def test_sampling_waits_for_the_running_command_to_end(self):
        p = self.printing()
        sd, mutex, toolhead = self.printer.sd, self.printer.gcode.mutex, self.printer.toolhead
        sd.from_sd = mutex.locked = True
        # Holding the file reader up is only harmless while enough motion is queued.
        toolhead.queued_motion = 0.2
        self.assertEqual(p._sample(100.), 100.1)
        self.assertEqual(p.job["checkpoints"][-1]["offset"], 20)
        toolhead.queued_motion = 1.

        def command_ends():
            sd.from_sd, sd.file_position = False, 26
        mutex.on_wait = command_ends
        self.assertEqual(p._sample(101.), 101. + p.interval)
        self.assertEqual(p.job["checkpoints"][-1]["offset"], 26)
        self.assertFalse(mutex.locked)

    def test_print_that_ends_while_a_sample_waits_gets_no_checkpoint(self):
        p = self.printing()
        sd, mutex = self.printer.sd, self.printer.gcode.mutex
        sd.from_sd = mutex.locked = True
        self.printer.toolhead.queued_motion = 1.
        before = list(p.job["checkpoints"])

        def print_pauses():
            sd.active = sd.from_sd = False
        mutex.on_wait = print_pauses
        p._sample(100.)
        self.assertEqual(p.job["checkpoints"], before)

    def test_boundary_sample_pairs_offset_and_state(self):
        p = self.printing()
        self.printer.sd.file_position = 12
        self.printer.toolhead.position = [90., 80., 20.4, 55.]
        p._sample(100.)
        p.writer.flush()
        saved = p.journal.load()["checkpoints"][-1]
        self.assertEqual(saved["offset"], 12)
        self.assertEqual(saved["machine_position"], [90., 80., 20.4, 55.])

    def test_status_supports_reconnect_and_no_sensor_claim(self):
        p = self.interrupted()
        status = p.get_status(100.)
        self.assertTrue(status["recovery_available"])
        self.assertEqual(status["api_version"], 1)
        self.assertFalse(status["capabilities"]["z_homing"])
        self.assertTrue(status["capabilities"]["z_hop"])
        self.assertEqual(status["assumed_position"], [130., 100., 20.6])

    def test_setup_profile_persists_without_movement_or_restart(self):
        p = self.phoenix
        p.cmd_SETUP_PROFILE(Command(X=15, Y=25, CLEARANCE=7, CONFIRM=1))
        self.assertEqual(self.printer.toolhead.moves, [])
        boot = Phoenix(self.config)
        boot._ready()
        self.assertEqual(boot.park, [15., 25.])
        self.assertEqual(boot.clearance, 7.)
        self.assertTrue(boot.profile_ready)
        self.assertFalse(any(line in ("RESTART", "SAVE_CONFIG") for line in self.printer.gcode.commands))

    def test_setup_profile_config_change_requires_review(self):
        self.phoenix.cmd_SETUP_PROFILE(Command(X=15, Y=25, CONFIRM=1))
        original_status = self.printer.toolhead.get_status
        self.printer.toolhead.get_status = lambda t: dict(
            original_status(t), axis_maximum=[250., 250., 260.])
        boot = Phoenix(self.config)
        boot._ready()
        self.assertFalse(boot.profile_ready)
        self.assertIn("Travel limits", boot.profile_error)
        self.assertEqual(boot.park, [15., 25.])

    def test_park_approval_ignores_unrelated_config(self):
        p = self.phoenix
        p.cmd_SETUP_PROFILE(Command(X=15, Y=25, CONFIRM=1))
        self.printer.settings.update({"extruder": {"pid_kp": 23},
                                      "bed_mesh saved": {"points": "1,2,3"},
                                      "gcode_macro PRINT_START": {"gcode": "G28"},
                                      "phoenix": {"checkpoint_interval": 3},
                                      "printer": {"kinematics": "corexy", "max_accel": 5000},
                                      "stepper_z": {"homing_speed": 10},
                                      "homing_override": {"gcode": "G28 X Y"}})
        boot = Phoenix(self.config)
        boot._ready()
        self.assertTrue(boot.profile_ready)
        self.assertEqual(boot.park, [15., 25.])

    def test_legacy_profile_upgrade_and_changed_config_preserve_point(self):
        p = self.phoenix
        p.cmd_SETUP_PROFILE(Command(X=15, Y=25, CONFIRM=1))
        envelope = json.loads(p._profile_path().read_text())
        profile = envelope["profile"]
        profile.update(schema=1, config_hash=digest(p.settings()))
        envelope["sha256"] = digest(profile)
        legacy = json.dumps(envelope)
        p._profile_path().write_text(legacy)
        boot = Phoenix(self.config)
        boot._ready()
        self.assertTrue(boot.profile_ready)
        self.assertEqual(json.loads(p._profile_path().read_text())["profile"]["schema"], 3)
        p._profile_path().write_text(legacy)
        self.printer.settings["extruder"] = {"pid_kp": 23}
        boot = Phoenix(self.config)
        boot._ready()
        self.assertTrue(boot.profile_ready)
        self.assertEqual(boot.park, [15., 25.])
        self.assertIsNone(boot.profile_error)

    def test_setup_is_blocked_during_recovery_and_active_print(self):
        p = self.interrupted()
        with self.assertRaises(ValueError):
            p.cmd_SETUP_PROFILE(Command(X=15, Y=25, CONFIRM=1))
        p._drop_recovery()
        self.printer.sd.active = True
        with self.assertRaises(ValueError):
            p.cmd_SETUP_SLICER(Command(CONFIRM=1))

    def test_park_kinematics_change_requires_review(self):
        self.phoenix.cmd_SETUP_PROFILE(Command(X=15, Y=25, CONFIRM=1))
        self.printer.settings["printer"]["kinematics"] = "cartesian"
        boot = Phoenix(self.config)
        boot._ready()
        self.assertFalse(boot.profile_ready)
        self.assertIn("kinematics changed", boot.profile_error)

    def test_legacy_schema_two_still_rejects_out_of_bounds(self):
        p = self.phoenix
        p.cmd_SETUP_PROFILE(Command(X=15, Y=25, CONFIRM=1))
        envelope = json.loads(p._profile_path().read_text())
        envelope["profile"].update(schema=2, park=[999., 25.])
        envelope["sha256"] = digest(envelope["profile"])
        p._profile_path().write_text(json.dumps(envelope))
        boot = Phoenix(self.config)
        boot._ready()
        self.assertFalse(boot.profile_ready)
        self.assertIn("exceeds travel limits", boot.profile_error)

    def test_setup_detects_hooks_but_not_comment_examples(self):
        self.printer.settings["gcode_macro PRINT_START"] = {"gcode": "# PHOENIX_START\nG28"}
        self.assertFalse(self.phoenix._setup_status()["hooks"]["start"])
        self.printer.settings["gcode_macro PRINT_START"]["gcode"] += "\nPHOENIX_START"
        self.assertEqual(self.phoenix._setup_status()["hooks"]["start"], ["PRINT_START"])

    def test_setup_out_of_range_never_enables_profile(self):
        p = self.phoenix
        p.profile_ready = False
        with self.assertRaises(ValueError):
            p.cmd_SETUP_PROFILE(Command(X=999, Y=25, CONFIRM=1))
        self.assertFalse(p.profile_ready)
        self.assertFalse(p._profile_path().exists())

    def test_duplicate_start_hook_keeps_existing_job(self):
        self.printer.sd.from_sd = True
        p = self.phoenix
        p.cmd_START(Command())
        job_id = p.job["id"]
        p.cmd_START(Command())
        self.assertEqual(p.job["id"], job_id)

    def test_new_virtual_sd_file_does_not_inherit_old_job(self):
        self.printer.sd.from_sd = True
        p = self.phoenix
        p.cmd_START(Command())
        previous = p.job["id"]
        self.printer.sd.current_file = object()
        p.cmd_START(Command())
        self.assertNotEqual(p.job["id"], previous)

    def setup_hooks(self):
        self.printer.settings["gcode_macro PRINT_START"] = {"gcode": "PHOENIX_START"}
        self.printer.settings["gcode_macro PRINT_END"] = {"gcode": "PHOENIX_END"}

    def test_new_print_replaces_pending_recovery_without_motion(self):
        p = self.interrupted()
        p.recovery.select(1)
        p.cmd_PROMPT(Command())
        self.printer.sd.from_sd = True
        p.cmd_START(Command())
        self.assertEqual(p.phase, "recording")
        self.assertNotEqual(p.job["id"], "job1")
        self.assertIsNone(p.recovery)
        self.assertEqual(len(self.printer.reactor.timers), 1)
        self.assertEqual(p.journal.load()["id"], p.job["id"])
        self.assertEqual(self.printer.toolhead.moves, [])
        self.assertEqual(self.printer.gcode.commands, [])
        self.assertIn("// action:prompt_end", self.printer.gcode.lines)

    def test_console_start_cannot_discard_pending_recovery(self):
        p = self.interrupted()
        with self.assertRaisesRegex(ValueError, "virtual-SD"):
            p.cmd_START(Command())
        self.assertEqual(p.job["id"], "job1")
        self.assertEqual(p.journal.load()["id"], "job1")

    def test_start_hook_in_a_restarted_file_records_again(self):
        p = self.interrupted()
        p.active_file = self.printer.sd.current_file
        self.printer.sd.from_sd = True
        p.cmd_START(Command())
        self.assertTrue(p.active)
        self.assertNotEqual(p.job["id"], "job1")

    def test_unsupported_print_keeps_the_waiting_recovery(self):
        p = self.interrupted()
        kinematics = self.printer.settings["printer"]
        for section, value in ((kinematics, "delta"), (self.printer.settings, None)):
            with self.subTest(value=value):
                if value:
                    section["kinematics"] = value
                else:
                    kinematics["kinematics"] = "corexy"
                    section["extruder1"] = {}
                self.printer.sd.current_file = object()
                self.start_sd()
                self.assertFalse(p.active)
                self.assertEqual(p.phase, "blocked")
                self.assertIn("recovery off for this print", p.error)
                self.printer.home([0, 1, 2])
                self.assertEqual(p.journal.load()["id"], "job1")
                if value:
                    p.cmd_END(Command())
                else:  # Cancelled: no end hook, only the file is closed.
                    p._sample(100.)
                    self.assertEqual(p.phase, "blocked")
                    self.printer.sd.current_file = None
                    self.printer.stats["state"] = "standby"
                    del self.printer.settings["extruder1"]
                    p._sample(101.)
                self.printer.sd.from_sd = False
                self.assertEqual((p.phase, p.recovery.blocker), ("detected", None))

    def start_sd(self):
        self.printer.sd.from_sd = True
        self.phoenix.cmd_START(Command())
        return self.phoenix

    def test_unused_manual_stepper_allows_recording(self):
        self.printer.settings["manual_stepper aux_stepper"] = {}
        self.printer.objects["manual_stepper aux_stepper"] = SimpleNamespace(axis_gcode_id=None)
        self.assertTrue(self.start_sd().active)

    def test_skew_section_and_saved_profile_without_correction_are_allowed(self):
        self.printer.settings["skew_correction"] = {}
        self.printer.settings["skew_correction saved"] = {"xy_skew": .01}
        self.printer.objects["skew_correction"] = SimpleNamespace(
            xy_factor=0., xz_factor=0., yz_factor=0., current_profile_name="saved")
        self.assertTrue(self.start_sd().active)

    def test_unhomed_setup_shows_home_before_any_save_or_jog(self):
        self.setup_hooks()
        p = self.phoenix
        p.profile_ready = False
        self.printer.toolhead.homed_axes = ""
        self.printer.gcode.lines.clear()
        command = Command()
        p.cmd_SETUP(command)
        output = "\n".join(self.printer.gcode.lines)
        self.assertIn("home printer", output)
        self.assertNotIn("Save park", output)
        self.assertNotIn("SETUP_JOG AXIS", output)
        self.assertEqual(command.messages, [])
        self.assertFalse(p._setup_status()["can_use_current"])

    def test_ready_setup_has_simple_finish_screen(self):
        self.setup_hooks()
        self.printer.gcode.lines.clear()
        self.phoenix.cmd_SETUP(Command())
        output = "\n".join(self.printer.gcode.lines)
        self.assertIn("Setup complete", output)
        self.assertIn("Finish|PHOENIX_CLOSE_PROMPT", output)
        self.assertNotIn("SETUP_JOG AXIS", output)

    def test_jog_lifts_then_moves_xy_without_saving(self):
        p = self.phoenix
        self.setup_hooks()
        self.printer.toolhead.position = [20., 20., 0., 0.]
        p.cmd_SETUP_JOG(Command(AXIS="X", DISTANCE=10, CONFIRM=1))
        self.assertEqual(self.printer.toolhead.moves[0][0][:3], [20., 20., 5.])
        self.assertEqual(self.printer.toolhead.moves[1][0][:3], [30., 20., 5.])
        self.assertFalse(p._profile_path().exists())

    def test_out_of_range_jog_causes_no_lift_or_move(self):
        self.printer.toolhead.position = [249., 20., 0., 0.]
        with self.assertRaisesRegex(ValueError, "travel limits"):
            self.phoenix.cmd_SETUP_JOG(Command(AXIS="X", DISTANCE=10, CONFIRM=1))
        self.assertEqual(self.printer.toolhead.moves, [])

    def test_home_requires_empty_bed_confirmation_and_idle(self):
        p = self.phoenix
        with self.assertRaisesRegex(ValueError, "Remove prints"):
            p.cmd_SETUP_HOME(Command(CONFIRM=1))
        self.assertNotIn("G28", self.printer.gcode.commands)
        p = self.interrupted()
        with self.assertRaisesRegex(ValueError, "recovery"):
            p.cmd_SETUP_HOME(Command(CONFIRM=1, BED_CLEAR=1))
        self.assertNotIn("G28", self.printer.gcode.commands)

    def test_home_is_explicit_setup_only_action(self):
        self.setup_hooks()
        p = self.phoenix
        p.cmd_SETUP_HOME(Command(CONFIRM=1, BED_CLEAR=1))
        self.assertIn("G28", self.printer.gcode.commands)
        self.assertFalse(p.busy)
        self.assertTrue(any("Save park and finish" in line for line in self.printer.gcode.lines))

    def test_save_and_finish_closes_prompt_without_json(self):
        self.setup_hooks()
        command = Command(USE_CURRENT=1, CONFIRM=1, FINISH=1)
        self.phoenix.cmd_SETUP_PROFILE(command)
        self.assertEqual(self.printer.gcode.lines[-1], "// action:prompt_end")
        self.assertEqual(len(command.messages), 1)
        self.assertNotIn("{", command.messages[0])

    def test_idle_check_explains_no_interrupted_print(self):
        with self.assertRaisesRegex(ValueError, "no interrupted print"):
            self.phoenix.cmd_CHECK(Command())

    def test_status_is_human_readable_unless_details_requested(self):
        command = Command()
        self.phoenix.cmd_STATUS(command)
        self.assertNotIn("{", command.messages[0])
        details = Command(DETAILS=1)
        self.phoenix.cmd_STATUS(details)
        self.assertIn('"api_version"', details.messages[0])


if __name__ == "__main__":
    unittest.main()
