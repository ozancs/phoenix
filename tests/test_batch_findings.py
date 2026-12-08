"""Findings from real Klipper/Kalico batch-mode power-loss runs (0.4.15)."""
import unittest
from types import SimpleNamespace

from klippy.extras.phoenix import CHECKS
import test_adapter
from test_adapter import Command


class ExcludeObject:
    """Klipper exclude_object as Phoenix sees it after a virtual-SD reset."""

    def __init__(self):
        self.objects = []
        self.excluded_objects = []
        self.current_object = None
        self.next_transform = None
        self.initial_extrusion_moves = 5

    def get_status(self, eventtime=None):
        return {"objects": self.objects, "excluded_objects": self.excluded_objects,
                "current_object": self.current_object}


class ZStepper:
    """Commanded Z travel; a coordinate rewrite changes only the offset."""

    def __init__(self, toolhead):
        self.toolhead, self.offset = toolhead, 0.

    def get_name(self):
        return "stepper_z"

    def get_step_dist(self):
        return 0.0025

    def get_mcu_position(self):
        return int(round((self.toolhead.position[2] + self.offset) / 0.0025))


class BatchFindingTests(unittest.TestCase):
    def setUp(self):
        self.base = test_adapter.AdapterTests()
        self.base.setUp()
        self.addCleanup(self.base.doCleanups)
        self.printer = self.base.printer

    def printing(self):
        p = self.base.interrupted()
        p.active = True
        self.printer.sd.active = True
        self.printer.stats["state"] = "printing"
        return p

    def recover(self, p):
        p.active, p.phase = False, "detected"
        self.printer.sd.active = False
        self.printer.stats["state"] = "standby"
        self.printer.toolhead.homed_axes = ""
        p.checks = {key: True for key in CHECKS}
        p.cmd_PREPARE(Command())
        p.cmd_RESUME(Command(CLEANED=1, PATH_CLEAR=1))

    def test_resumed_exclusion_applies_from_the_first_move(self):
        exclude = ExcludeObject()
        exclude.objects = [{"name": "PART_A", "center": [70., 70.],
                            "polygon": [[60., 60.], [80., 60.], [80., 80.]]},
                           {"name": "PART_B", "center": [130., 130.]}]
        exclude.excluded_objects = ["PART_B"]
        exclude.current_object = "PART_A"
        self.printer.objects["exclude_object"] = exclude
        original = self.printer.gcode.run_script_from_command

        def run(script):
            original(script)
            if script.startswith("EXCLUDE_OBJECT"):
                # Klipper loads its move transform with a fresh 5-move grace.
                exclude.next_transform = object()
                exclude.initial_extrusion_moves = 5
        self.printer.gcode.run_script_from_command = run
        p = self.printing()
        self.printer.sd.file_position = 20
        p._sample(100.)
        self.assertEqual([o["name"] for o in p.job["objects"]], ["PART_A", "PART_B"])
        self.recover(p)
        commands = self.printer.gcode.commands
        self.assertIn("EXCLUDE_OBJECT_DEFINE NAME=PART_A CENTER=70.0,70.0 "
                      "POLYGON=[[60.0,60.0],[80.0,60.0],[80.0,80.0]]", commands)
        self.assertIn("EXCLUDE_OBJECT_DEFINE NAME=PART_B CENTER=130.0,130.0", commands)
        self.assertGreater(commands.index("EXCLUDE_OBJECT NAME=PART_B"),
                           commands.index("EXCLUDE_OBJECT_DEFINE NAME=PART_B CENTER=130.0,130.0"))
        # Otherwise the first moves of the excluded object are printed again.
        self.assertEqual(exclude.initial_extrusion_moves, 0)

    def test_unsafe_object_definitions_are_not_replayed(self):
        p = self.base.interrupted()
        p.job["objects"] = [{"name": "BAD NAME"}, {"name": "X", "center": [1., float("nan")]},
                            {"name": "OK_1", "polygon": [[1., 2.], [3., 4.]]}]
        self.assertEqual(p._object_definitions(), ["NAME=OK_1 POLYGON=[[1.0,2.0],[3.0,4.0]]"])

    def test_bad_object_definitions_never_stop_recording(self):
        exclude = ExcludeObject()
        exclude.objects = [{"name": "PART_A", "center": [70., float("inf")]}]
        exclude.current_object = "PART_A"
        self.printer.objects["exclude_object"] = exclude
        p = self.printing()
        self.printer.sd.file_position = 20
        p._sample(100.)  # canonical JSON refuses inf: definitions are skipped.
        self.assertTrue(p.active)
        self.assertIsNone(p.error)
        self.assertEqual(p.job["checkpoints"][-1]["offset"], 20)

    def test_object_definition_error_does_not_block_resume(self):
        exclude = ExcludeObject()
        exclude.excluded_objects = ["PART_B"]
        self.printer.objects["exclude_object"] = exclude
        original = self.printer.gcode.run_script_from_command

        def run(script):
            if script.startswith("EXCLUDE_OBJECT_DEFINE"):
                raise ValueError("bad definition")
            original(script)
        self.printer.gcode.run_script_from_command = run
        p = self.base.interrupted()
        p.job["objects"] = [{"name": "PART_A"}]
        p.job["checkpoints"][-1]["excluded_objects"] = ["PART_B"]
        p.cmd_PREPARE(Command())
        p.cmd_RESUME(Command(CLEANED=1, PATH_CLEAR=1))
        self.assertEqual(p.phase, "recording")
        self.assertIn("EXCLUDE_OBJECT NAME=PART_B", self.printer.gcode.commands)

    def test_exclusion_error_still_blocks_resume(self):
        self.printer.objects["exclude_object"] = ExcludeObject()
        original = self.printer.gcode.run_script_from_command

        def run(script):
            if script.startswith("EXCLUDE_OBJECT NAME"):
                raise ValueError("exclusion failed")
            original(script)
        self.printer.gcode.run_script_from_command = run
        p = self.base.interrupted()
        p.job["checkpoints"][-1]["excluded_objects"] = ["PART_B"]
        p.cmd_PREPARE(Command())
        with self.assertRaisesRegex(ValueError, "exclusion failed"):
            p.cmd_RESUME(Command(CLEANED=1, PATH_CLEAR=1))
        self.assertEqual(p.phase, "blocked")

    def z_stepper(self):
        stepper = ZStepper(self.printer.toolhead)
        self.printer.toolhead.get_kinematics = lambda: SimpleNamespace(get_steppers=lambda: [stepper])
        return stepper

    def test_xy_homing_z_hop_above_lift_is_accepted(self):
        # safe_z_home z_hop larger than the lift: G28 X Y raises Z further.
        self.z_stepper()
        p = self.base.interrupted()

        def home_xy():
            self.printer.toolhead.position = [0., 0., p.plan["lift"][2] + 5., 0.]
        p.home_xy = SimpleNamespace(run_gcode_from_command=home_xy)
        p.cmd_PREPARE(Command())
        self.assertEqual(p.phase, "prepared")
        moves = [m[0][:3] for m in self.printer.toolhead.moves]
        park = p.plan["park"]
        # Travel at the hop height first, then lower only above the park point.
        self.assertEqual(moves[-2], [park[0], park[1], park[2] + 5.])
        self.assertEqual(moves[-1], park)

    def refused_xy_homing(self, position, homed, message, rewrite=0.):
        stepper = self.z_stepper()
        p = self.base.interrupted()

        def home_xy():
            if position:
                self.printer.toolhead.position = list(position)
            if rewrite:
                # homing_override set_position_z: coordinate moves, motor does not.
                self.printer.toolhead.position[2] += rewrite
                stepper.offset -= rewrite
            self.printer.toolhead.homed_axes = homed
        p.home_xy = SimpleNamespace(run_gcode_from_command=home_xy)
        with self.assertRaisesRegex(ValueError, message):
            p.cmd_PREPARE(Command())
        self.assertEqual(p.phase, "blocked")

    def test_xy_homing_that_lowers_z_is_refused(self):
        self.refused_xy_homing([0., 0., 1., 0.], "xyz", "lowered Z")

    def test_xy_homing_that_rewrites_z_upward_is_refused(self):
        self.refused_xy_homing(None, "xyz", "rewrote the Z position", rewrite=4.4)

    def test_xy_homing_without_stepper_data_must_keep_z(self):
        p = self.base.interrupted()

        def home_xy():
            self.printer.toolhead.position[2] += 5.
        p.home_xy = SimpleNamespace(run_gcode_from_command=home_xy)
        with self.assertRaisesRegex(ValueError, "XY homing changed Z"):
            p.cmd_PREPARE(Command())

    def test_xy_homing_that_unhomes_z_is_refused(self):
        self.refused_xy_homing(None, "xy", "cleared the Z position")

    def test_exclusion_made_without_a_new_checkpoint_is_restored(self):
        # Excluded while paused (no checkpoint is taken while paused).
        exclude = ExcludeObject()
        self.printer.objects["exclude_object"] = exclude
        p = self.printing()
        self.printer.stats["state"] = "paused"
        exclude.excluded_objects = ["PART_B"]
        p._sample(100.)
        p.writer.flush()
        self.assertEqual(p.journal.load()["excluded_latest"], ["PART_B"])
        self.assertEqual(p.job["checkpoints"][-1].get("excluded_objects", []), [])
        self.recover(p)
        self.assertIn("EXCLUDE_OBJECT NAME=PART_B", self.printer.gcode.commands)

    def test_demo_xy_homing_with_higher_z_hop_continues(self):
        self.printer.objects["extruder"] = SimpleNamespace(get_status=lambda t: {"target": 0.})
        self.z_stepper()
        p = self.base.phoenix
        p.cmd_DEMO(Command())
        p.cmd_DEMO_START(Command(BED_CLEAR=1, CONFIRM=1))
        for item in ("position_ok", "path_clear"):
            p.cmd_DEMO_CHECK(Command(ITEM=item, VALUE=1))
        origin = list(self.printer.toolhead.position)
        hop = {}

        def on_command(line):
            if line == "G28 X Y":
                hop["z"] = self.printer.toolhead.position[2] + 4.
                self.printer.toolhead.position = [0., 0., hop["z"], 0.]
        self.printer.gcode.on_command = on_command
        p.cmd_DEMO_RECOVER(Command(CONFIRM=1, HOME_MODE="XY"))
        self.assertEqual(p.demo["phase"], "complete")
        moves = [m[0][:3] for m in self.printer.toolhead.moves]
        park = p._demo_plan()["park"]
        self.assertIn([park[0], park[1], hop["z"]], moves)
        self.assertEqual(self.printer.toolhead.position, origin)

    def test_kalico_limited_kinematics_are_supported(self):
        for kinematics in ("limited_corexy", "limited_cartesian"):
            self.printer.settings["printer"]["kinematics"] = kinematics
            self.base.phoenix._compatible()
        self.printer.settings["printer"]["kinematics"] = "limited_corexz"
        with self.assertRaisesRegex(ValueError, "Cartesian and CoreXY"):
            self.base.phoenix._compatible()

    def test_disabled_idle_timeout_stays_disabled(self):
        # Kalico accepts timeout: 0 to disable the idle timeout.
        idle = SimpleNamespace(idle_timeout=0.)
        self.printer.objects["idle_timeout"] = idle
        p = self.base.interrupted()
        p.cmd_PREPARE(Command())
        self.assertEqual(idle.idle_timeout, 0.)
        p.cmd_RESUME(Command(CLEANED=1, PATH_CLEAR=1))
        self.assertEqual(idle.idle_timeout, 0.)

    def test_recovery_off_message_is_punctuated(self):
        p = self.printing()
        p._disable_recording("Unsupported recovery configuration: extruder1")
        self.assertIn("extruder1. Phoenix has not cancelled", self.printer.gcode.lines[-1])


if __name__ == "__main__":
    unittest.main()
