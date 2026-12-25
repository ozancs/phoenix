"""Recording details that a recovery depends on."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import test_adapter


class RecoveryHardeningTests(unittest.TestCase):
    def setUp(self):
        self.base = test_adapter.AdapterTests()
        self.base.setUp()
        self.addCleanup(self.base.doCleanups)
        self.printer = self.base.printer
        self.phoenix = self.base.phoenix

    def test_journal_keeps_one_mesh_for_many_checkpoints(self):
        p = self.base.printing()
        for number, (offset, x) in enumerate(((12, 90.), (20, 95.), (24, 99.))):
            self.printer.sd.file_position = offset
            self.printer.toolhead.position = [x, 80., 20.4, 55.]
            with patch("klippy.extras.phoenix.time.time", return_value=2000. + 2. * number):
                p._sample(100.)
        p.writer.flush()
        saved = p.journal.load()
        new = [point for point in saved["checkpoints"] if "mesh_id" in point]
        self.assertEqual(len(new), 3)
        self.assertTrue(all("mesh" not in point for point in new))
        self.assertEqual(len(saved["meshes"]), 1)

    def test_pause_position_cleared_when_printing_resumes(self):
        p = self.base.printing()
        self.printer.stats["state"] = "paused"
        self.printer.sd.active = False
        self.printer.toolhead.position = [240., 240., 40.6, 50.]
        p._sample(100.)
        self.printer.stats["state"] = "printing"
        self.printer.sd.active = True
        p._sample(101.)
        self.assertIsNone(p.job["paused_position"])

    def test_pause_cleared_even_when_next_snapshot_is_skipped(self):
        exclude = {"excluded_objects": ["PART_B"], "current_object": "PART_B"}
        self.printer.objects["exclude_object"] = SimpleNamespace(get_status=lambda t: exclude)
        p = self.base.printing()
        self.printer.stats["state"] = "paused"
        self.printer.sd.active = False
        self.printer.toolhead.position = [240., 240., 40.6, 50.]
        p._sample(100.)
        self.printer.stats["state"] = "printing"
        self.printer.sd.active = True
        p._sample(101.)  # Inside an excluded object: no checkpoint taken.
        p.writer.flush()
        self.assertIsNone(p.journal.load()["paused_position"])
        self.assertNotEqual(p.job.get("max_z"), 40.6)  # A pause lift is not printed height.

    def test_startup_homing_is_warned(self):
        self.printer.settings["delayed_gcode autohome"] = {"initial_duration": "1", "gcode": "G28"}
        self.printer.settings["delayed_gcode leds"] = {"initial_duration": "1", "gcode": "SET_LED"}
        risks = self.phoenix._startup_risks()
        self.assertEqual(len(risks), 1)
        self.assertIn("autohome", risks[0])
