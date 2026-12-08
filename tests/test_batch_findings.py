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
