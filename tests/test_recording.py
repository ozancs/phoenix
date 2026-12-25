"""While a print runs, recording degrades but never ends or loses checkpoints."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from klippy.extras.phoenix import Phoenix
import klippy.extras.phoenix_core as core
from klippy.extras.phoenix_recovery import RECORDED_WARNINGS
import test_adapter
from test_adapter import Command


class RecordingTests(unittest.TestCase):
    setUp = test_adapter.AdapterTests.setUp

    def printing(self):
        sd = self.printer.sd
        sd.path.write_bytes(b"G1 X1\n" * 500)
        sd.from_sd = True
        self.phoenix.cmd_START(Command())
        sd.from_sd, sd.active, sd.file_position = False, True, 0
        self.printer.stats["state"] = "printing"
        return self.phoenix

    def sample(self, expected=None):
        """One timer tick, two seconds and one G-code line after the last one."""
        self.printer.sd.file_position += 6
        self.clock = getattr(self, "clock", 1000.) + 2.
        with patch("klippy.extras.phoenix.time.time", return_value=self.clock):
            delay = self.phoenix._sample(100.) - 100.
        self.phoenix.writer.drain()
        if expected is not None:
            self.assertEqual(delay, expected)

    def saved(self):
        return core.Journal(self.root / "state").load()

    def warning(self):
        return self.phoenix.get_status(100.)["recording_warning"]

    def warning_codes(self):
        return self.phoenix.get_status(100.)["recording_warning_codes"]

    def test_failing_samples_keep_earlier_checkpoints_and_recording(self):
        p = self.printing()
        self.sample(p.interval)
        self.sample(p.interval)
        with patch.object(p, "_snapshot", side_effect=RuntimeError("capture failed")), \
             patch.object(p, "event", side_effect=RuntimeError("event failed")), \
             patch.object(self.printer.gcode, "respond_info", side_effect=RuntimeError("console failed")), \
             self.assertLogs(level="ERROR") as logs:
            for delay in (p.interval, 1., 2., 4., 8., 10., 10.):
                self.sample(delay)
            self.assertIn("capture failed", self.warning())
            self.assertEqual(self.warning_codes(), ["sample_skipped"])
        self.assertEqual(len(logs.records), 1)
        self.assertTrue(p.active)
        self.assertEqual(len(self.saved()["checkpoints"]), 2)
        self.sample(p.interval)
        self.assertIsNone(self.warning())
        self.assertEqual(len(self.saved()["checkpoints"]), 3)

    def test_object_definitions_are_saved_with_the_first_checkpoint(self):
        status = {"objects": [{"name": "PART_A", "center": [1., 2.]}]}
        self.printer.objects["exclude_object"] = SimpleNamespace(get_status=lambda t: status)
        self.printing()
        self.sample()
        self.assertEqual(self.saved()["objects"], status["objects"])
        status["objects"] = status["objects"] + [{"name": "PART_B"}]
        self.sample()
        self.assertEqual([obj["name"] for obj in self.saved()["objects"]], ["PART_A", "PART_B"])

    def test_failing_print_command_does_not_touch_the_recording(self):
        p = self.printing()
        self.sample()
        with patch.object(p, "_warn_optional", side_effect=[RuntimeError("broken"), None]) as warn:
            self.printer.gcode.handlers["PHOENIX_LAYER"](Command(Z="bad"))
        self.assertEqual(warn.call_count, 2)
        self.assertTrue(p.active)
        self.assertEqual(len(self.saved()["checkpoints"]), 1)

    def test_storage_error_is_shown_and_retried(self):
        p = self.printing()
        self.sample()
        with patch.object(core.os, "fsync", side_effect=OSError("disk full")):
            self.sample(p.interval)
            self.assertIn("disk full", self.warning())
            self.assertEqual(self.warning_codes(), ["storage_failed"])
        self.printer.stats["state"] = "paused"  # No new checkpoint: the retry alone must save it.
        self.sample()
        self.assertIsNone(self.warning())
        self.assertEqual(len(self.saved()["checkpoints"]), 2)

    def test_finished_print_is_closed_once_the_disk_works_again(self):
        p = self.printing()
        self.sample()
        with patch.object(core.os, "fsync", side_effect=OSError("disk full")), self.assertLogs(level="ERROR"):
            p.cmd_END(Command())
            self.printer.stats["state"] = "complete"
            self.sample()
        self.assertTrue(p.active)
        self.sample()
        self.assertFalse(p.active)
        self.assertEqual(p.phase, "idle")
        self.assertEqual(self.saved()["phase"], "complete")

    def test_file_changed_without_a_start_hook_ends_the_job_quietly(self):
        p = self.printing()
        self.sample()
        self.printer.sd.current_file = object()
        lines = len(self.printer.gcode.lines)
        self.sample()
        self.assertEqual((p.phase, p.error, p.active), ("idle", None, False))
        self.assertEqual(self.saved()["phase"], "file_changed")
        self.assertEqual(len(self.printer.gcode.lines), lines)

    def test_skew_factors_are_recorded_with_each_checkpoint(self):
        skew = SimpleNamespace(xy_factor=.01, xz_factor=0., yz_factor=-.002, _update_skew=lambda *a: None)
        self.printer.objects["skew_correction"] = skew
        p = self.printing()
        self.sample()
        skew.xy_factor = 0.
        self.sample()
        self.assertEqual([point["corrections"]["skew"] for point in self.saved()["checkpoints"]],
                         [{"xy": .01, "xz": 0., "yz": -.002}, {"xy": 0., "xz": 0., "yz": -.002}])
        self.assertIsNone(self.warning())
        del skew._update_skew  # Recovery could not set the factors again.
        self.sample()
        self.assertEqual(p.job["warnings"], ["skew"])

    def test_other_corrections_are_recorded_with_a_warning(self):
        thermal = SimpleNamespace(adjust_enable=True, temp_coeff=.01, ref_temperature=22.,
                                  z_adjust_mm=.05, last_z_adjust_mm=.05)
        tilt = SimpleNamespace(x_adjust=.001, y_adjust=0., z_adjust=0.)
        mesh = SimpleNamespace(tool_offset=.2, get_status=lambda t: {}, z_mesh=SimpleNamespace(
            mesh_offsets=[1., 0.], probed_matrix=[[0.]], mesh_matrix=[[0.]], get_mesh_params=dict))

        def broken(eventtime):
            raise RuntimeError("offline")
        for code, name, obj, value in (
                ("thermal_z", "z_thermal_adjust", thermal,
                 {"z_thermal_adjust": {"adjust_enable": True, "temp_coeff": .01, "ref_temperature": 22.,
                                       "z_adjust_mm": .05}}),
                ("bed_tilt", "bed_tilt", tilt, None),
                ("mesh_offset", "bed_mesh", mesh, None),
                ("accessory_unreadable", "fan_generic case", SimpleNamespace(get_status=broken), None)):
            with self.subTest(code=code):
                self.printer.sd.current_file = object()
                self.printer.objects[name] = obj
                self.printing()
                self.sample()
                job = self.saved()
                self.assertEqual(job["warnings"], [code])
                self.assertEqual(job["checkpoints"][-1]["corrections"].get(code), value)
                self.assertEqual((self.warning(), self.warning_codes()), (RECORDED_WARNINGS[code], [code]))
                del self.printer.objects[name]
                self.sample()
                self.assertEqual((self.warning(), self.warning_codes()), (None, []))

    def test_inactive_corrections_give_no_warning(self):
        self.printer.objects.update(
            skew_correction=SimpleNamespace(xy_factor=0., xz_factor=0., yz_factor=0.),
            bed_tilt=SimpleNamespace(x_adjust=0., y_adjust=0., z_adjust=0.),
            z_thermal_adjust=SimpleNamespace(adjust_enable=False, temp_coeff=.01, z_adjust_mm=0.,
                                             last_z_adjust_mm=0.))
        self.printing()
        self.sample()
        self.assertEqual(self.saved()["warnings"], [])

    def test_extra_axis_is_left_out_with_a_warning(self):
        p = self.printing()
        self.printer.toolhead.position = [1., 2., 3., 4., 55.]
        self.printer.move.state["last_position"].append(55.)
        self.sample()
        job = self.saved()
        self.assertEqual(job["warnings"], ["extra_axis"])
        point = job["checkpoints"][-1]
        self.assertEqual(point["machine_position"], [1., 2., 3., 4.])
        core.validate_snapshot(point)
        self.assertTrue(p.active)

    def test_retracted_state_is_skipped_without_a_warning(self):
        retraction = SimpleNamespace(is_retracted=True)
        self.printer.objects["firmware_retraction"] = retraction
        p = self.printing()
        self.sample(p.interval)
        self.assertEqual(self.saved()["checkpoints"], [])
        self.assertIsNone(self.warning())
        retraction.is_retracted = False
        self.sample()
        self.assertEqual(len(self.saved()["checkpoints"]), 1)

    def test_save_interval_of_old_installs_loads_but_is_ignored(self):
        self.config.values["save_interval"] = 2.
        with self.assertLogs(level="INFO") as logs:
            self.assertEqual(Phoenix(self.config).interval, .5)
        self.assertIn("ignores save_interval", logs.output[0])
        self.config.values["checkpoint_interval"] = 1.
        self.assertEqual(Phoenix(self.config).interval, 1.)

    def test_short_interval_keeps_older_points_apart(self):
        p = self.printing()
        for step in range(200):
            self.printer.sd.file_position += 6
            with patch("klippy.extras.phoenix.time.time", return_value=1000. + step * .5):
                p._sample(100.)
        times = [point["saved_at"] for point in p.job["checkpoints"]]
        self.assertEqual(times[-1], 1099.5)
        self.assertEqual(len(times), p.history_size)
        self.assertGreater(times[-1] - times[0], 40.)
        p.writer.drain()
        self.assertEqual([point["saved_at"] for point in self.saved()["checkpoints"]][-1], 1099.5)

    def test_power_cut_offers_the_newest_checkpoint(self):
        p = self.printing()
        self.sample()
        self.printer.toolhead.position = [7., 8., 9., 10.]
        self.sample()
        self.printer.restart()
        boot = Phoenix(self.config)
        boot._ready()
        self.addCleanup(boot.writer.flush)
        self.assertEqual(boot.phase, "detected")
        self.assertEqual(boot.job["id"], p.job["id"])
        self.assertEqual(boot.job["checkpoints"][-1]["machine_position"], [7., 8., 9., 10.])


if __name__ == "__main__":
    unittest.main()
