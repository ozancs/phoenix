"""Findings from real Klipper/Kalico batch-mode power-loss runs (0.4.15)."""
import unittest
from types import SimpleNamespace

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

    def recover(self):
        """Klipper restarts, and Guided goes through without priming."""
        self.base.boot()
        self.base.lift()
        self.base.run_recovery("HEAT", "RESUME")
        self.assertEqual(self.base.phoenix.phase, "recording")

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
        p = self.base.printing()
        self.printer.sd.file_position = 20
        p._sample(100.)
        self.assertEqual([o["name"] for o in p.job["objects"]], ["PART_A", "PART_B"])
        self.recover()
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
        self.assertEqual(p.recovery.saved.object_definitions(), ["NAME=OK_1 POLYGON=[[1.0,2.0],[3.0,4.0]]"])

    def test_bad_object_definitions_never_stop_recording(self):
        exclude = ExcludeObject()
        exclude.objects = [{"name": "PART_A", "center": [70., float("inf")]}]
        exclude.current_object = "PART_A"
        self.printer.objects["exclude_object"] = exclude
        p = self.base.printing()
        self.printer.sd.file_position = 20
        p._sample(100.)  # canonical JSON refuses inf: definitions are skipped.
        self.assertTrue(p.active)
        self.assertIsNone(p.error)
        self.assertEqual(p.job["checkpoints"][-1]["offset"], 20)

    def z_stepper(self):
        stepper = ZStepper(self.printer.toolhead)
        self.printer.toolhead.get_kinematics = lambda: SimpleNamespace(get_steppers=lambda: [stepper])
        return stepper

    def test_exclusion_made_without_a_new_checkpoint_is_restored(self):
        # Excluded while paused (no checkpoint is taken while paused).
        exclude = ExcludeObject()
        self.printer.objects["exclude_object"] = exclude
        p = self.base.printing()
        self.printer.stats["state"] = "paused"
        exclude.excluded_objects = ["PART_B"]
        p._sample(100.)
        p.writer.flush()
        self.assertEqual(p.journal.load()["excluded_latest"], ["PART_B"])
        self.assertEqual(p.job["checkpoints"][-1].get("excluded_objects", []), [])
        self.recover()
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
            self.base.phoenix.check_supported()
        self.printer.settings["printer"]["kinematics"] = "limited_corexz"
        with self.assertRaisesRegex(ValueError, "Cartesian and CoreXY"):
            self.base.phoenix.check_supported()

if __name__ == "__main__":
    unittest.main()
