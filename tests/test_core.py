import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import klippy.extras.phoenix_core as core
from klippy.extras.phoenix_core import (HardStop, Journal, JournalWriter, canonical, digest, file_identity,
                                       recovery_plan, verify_file)


def snapshot(z=20., x=100., y=100., offset=12):
    return {"id": "point-%d" % offset, "saved_at": 1000., "offset": offset,
            "machine_position": [x, y, z, 50.], "gcode_position": [x, y, z, 50.],
            "layer_z": 20., "z_above_layer": z - 20.,
            "gcode_state": {"absolute_coord": True, "allow_absolute_extrude": True,
                            "base_position": [0., 0., 0., 0.],
                            "last_position": [x, y, z, 50.],
                            "homing_position": [0., 0., 0., 0.],
                            "speed": 100., "speed_factor": 1./60., "extrude_factor": 1.},
            "mesh": {"profile_name": None, "mesh_min": None, "mesh_max": None,
                     "probed_matrix": None, "mesh_matrix": None},
            "extruder_target": 210., "bed_target": 60., "fans": {"fan": 0.4},
            "pressure_advance": 0.035, "smooth_time": 0.04,
            "motion_limits": {"max_velocity": 200., "max_accel": 3000.}}


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_roundtrip_and_newest_generation(self):
        store = Journal(self.root)
        store.save({"phase": "recording", "checkpoints": [snapshot()]})
        store.save({"phase": "recording", "checkpoints": [snapshot(21.)]})
        self.assertEqual(Journal(self.root).load()["checkpoints"][0]["machine_position"][2], 21.)

    def test_torn_newest_falls_back_with_flag(self):
        store = Journal(self.root)
        store.save({"point": 1})
        store.save({"point": 2})
        (self.root / "journal-0.json").write_text('{"broken":')
        reopened = Journal(self.root)
        self.assertEqual(reopened.load(), {"point": 1})
        self.assertTrue(reopened.fallback)

    def test_checksum_rejects_modified_payload(self):
        store = Journal(self.root)
        store.save({"point": 1})
        path = self.root / "journal-1.json"
        envelope = json.loads(path.read_text())
        envelope["body"]["payload"]["point"] = 99
        path.write_text(json.dumps(envelope))
        with self.assertRaisesRegex(ValueError, "No valid"):
            Journal(self.root)

    def test_completed_job_cannot_reappear_from_backup(self):
        store = Journal(self.root)
        store.save({"phase": "recording"})
        store.terminal("complete")
        (self.root / ("journal-%d.json" % (store.sequence % 2))).write_text("bad")
        self.assertEqual(Journal(self.root).load()["phase"], "complete")

    def test_writer_copies_and_flushes_latest(self):
        store = Journal(self.root)
        writer = JournalWriter(store)
        value = {"point": 1}
        writer.submit(value)
        value["point"] = 2
        writer.flush()
        self.assertEqual(store.load(), {"point": 1})

    def test_failed_disk_write_preserves_previous(self):
        store = Journal(self.root)
        store.save({"point": 1})
        with patch("klippy.extras.phoenix_core.os.replace", side_effect=OSError("disk error")):
            with self.assertRaises(OSError):
                store.save({"point": 2})
        self.assertEqual(Journal(self.root).load(), {"point": 1})

    def test_failed_write_is_forgotten_after_a_good_one(self):
        writer = JournalWriter(Journal(self.root))
        with patch("klippy.extras.phoenix_core.os.replace", side_effect=OSError("disk error")):
            writer.submit({"point": 1})
            with self.assertRaisesRegex(ValueError, "disk error"):
                writer.flush()
        writer.submit({"point": 2})
        writer.flush()
        self.assertEqual(Journal(self.root).load(), {"point": 2})

    def test_utf8_crlf_offsets_and_changed_file(self):
        path = self.root / "parça.gcode"
        prefix = "; Türkçe\r\nG90\r\n".encode()
        path.write_bytes(prefix + b"G1 X10\r\n")
        identity = file_identity(path, self.root)
        self.assertEqual(verify_file(identity, self.root, len(prefix)), path)
        with self.assertRaisesRegex(ValueError, "start of a line"):
            verify_file(identity, self.root, len(prefix)-2)
        path.write_bytes(prefix + b"G1 X11\r\n")
        with self.assertRaises(HardStop) as stop:
            verify_file(identity, self.root, len(prefix))
        self.assertEqual(stop.exception.code, "file_changed")
        path.unlink()
        with self.assertRaises(HardStop) as stop:
            verify_file(identity, self.root, len(prefix))
        self.assertEqual(stop.exception.code, "file_missing")

    def test_path_escape_and_eof_are_rejected(self):
        with tempfile.TemporaryDirectory() as other:
            path = Path(other) / "outside.gcode"
            path.write_text("G90\n")
            with self.assertRaises(ValueError):
                file_identity(path, self.root)
        path = self.root / "test.gcode"
        path.write_bytes(b"G90\n")
        with self.assertRaisesRegex(ValueError, "outside"):
            verify_file(file_identity(path, self.root), self.root, 4)


class JournalLogTests(unittest.TestCase):
    """Checkpoints after the first full write are appended, one line each."""
    MESH = {"raw_mesh_matrix": [[.1, .2], [.3, .4]]}

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Journal(self.root)
        self.job = {"id": "job", "phase": "recording", "file": {"size": 99}, "checkpoints": []}
        self.store.save(self.job)
        self.store.save(self.job)

    def add(self, offset, **changes):
        self.job = dict(self.job, checkpoints=(self.job["checkpoints"] + [snapshot(offset=offset)])[-3:],
                        **changes)
        self.store.record(self.job)

    def offsets(self):
        return [point["offset"] for point in Journal(self.root).load()["checkpoints"]]

    def files(self):
        return {path.name: path.read_bytes() for path in self.root.iterdir()}

    def test_checkpoint_appends_one_line_and_rewrites_nothing(self):
        self.add(1)
        before = self.files()
        self.add(2, max_z=5.)
        after = self.files()
        log = "points-0.log"
        self.assertTrue(after[log].startswith(before[log]))
        self.assertEqual(after[log].count(b"\n"), 2)
        self.assertEqual({k: v for k, v in before.items() if k != log},
                         {k: v for k, v in after.items() if k != log})
        self.assertEqual(Journal(self.root).load(), self.job)

    def test_job_changed_in_place_after_a_save_is_still_compared(self):
        self.job["objects"] = [{"name": "PART_A"}]
        self.store.record(self.job)
        self.assertEqual(Journal(self.root).load()["objects"], [{"name": "PART_A"}])

    def test_history_limit_and_replaced_point_survive_reopen(self):
        for offset in range(5):
            self.add(offset)
        self.job["checkpoints"] = self.job["checkpoints"][:-1] + [snapshot(offset=50)]
        self.store.record(self.job)
        self.assertEqual(self.offsets(), [2, 3, 50])

    def test_power_cut_at_any_byte_of_the_last_line_keeps_the_others(self):
        self.add(1)
        self.add(2)
        log = self.root / "points-0.log"
        data = log.read_bytes()
        start = data.index(b"\n") + 1
        for end in range(start, len(data) - 1, 97):
            for tail in (b"", b"\0" * 40):
                log.write_bytes(data[:end] + tail)
                self.assertEqual(self.offsets(), [1])
        self.assertFalse(Journal(self.root).fallback)

    def test_unreadable_line_in_the_middle_costs_one_checkpoint(self):
        self.add(1)
        self.add(2)
        self.add(3, max_z=7.)
        log = self.root / "points-0.log"
        lines = log.read_bytes().splitlines()
        log.write_bytes(b"\n".join([lines[0], b"x" + lines[1], lines[2]]) + b"\n")
        self.assertEqual(self.offsets(), [1, 3])
        self.assertEqual(Journal(self.root).load()["max_z"], 7.)

    def test_full_log_starts_a_new_generation_in_the_other_slot(self):
        with patch.object(core, "LOG_LIMIT", 2):
            for offset in range(1, 7):
                self.add(offset, max_z=float(offset))
                self.assertEqual(Journal(self.root).load(), self.job)
        self.assertLessEqual((self.root / "points-1.log").read_bytes().count(b"\n"), 2)

    def test_damaged_newest_generation_still_reaches_the_newest_checkpoint(self):
        with patch.object(core, "LOG_LIMIT", 2):
            for offset in range(1, 5):
                self.add(offset, max_z=float(offset))
        # Generation 1 was written with checkpoint 3; checkpoint 4 is in its log.
        (self.root / "journal-1.json").write_text("{torn")
        reopened = Journal(self.root)
        self.assertTrue(reopened.fallback)
        job = reopened.load()
        self.assertEqual([p["offset"] for p in job["checkpoints"]], [2, 4])
        self.assertEqual(job["max_z"], 4.)

    def test_power_cut_between_generation_and_its_log_ignores_the_old_log(self):
        with patch.object(core, "LOG_LIMIT", 1):
            for offset in range(1, 4):
                self.add(offset)
            # Slot 0 is next and still has the log of its earlier generation.
            self.store.save(self.job)
        self.assertEqual(Journal(self.root).load(), self.job)

    def test_failed_append_is_followed_by_a_whole_job(self):
        self.add(1)
        with patch.object(core.os, "fsync", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.add(2)
        self.assertEqual(self.store.base, None)
        self.add(3)
        self.assertEqual(self.offsets(), [1, 2, 3])
        self.assertTrue((self.root / "journal-1.json").stat().st_size > 500)

    def test_log_of_another_job_is_never_applied(self):
        self.add(1)
        log = (self.root / "points-0.log").read_bytes()
        for path in self.root.iterdir():
            path.unlink()
        fresh = Journal(self.root)
        fresh.save({"id": "other", "phase": "recording", "checkpoints": []})
        (self.root / "points-0.log").write_bytes(log)
        self.assertEqual(Journal(self.root).load()["checkpoints"], [])

    def test_mesh_is_written_once_and_loaded_with_the_job(self):
        self.add(1, meshes={"m1": self.MESH})
        with patch.object(core, "atomic_write", side_effect=AssertionError("rewritten")):
            self.add(2)
        self.assertNotIn(b"raw_mesh_matrix", (self.root / "points-0.log").read_bytes())
        self.assertEqual(Journal(self.root).load()["meshes"], {"m1": self.MESH})
        self.add(3, meshes={"m1": self.MESH, "m2": self.MESH})
        self.assertEqual(set(Journal(self.root).load()["meshes"]), {"m1", "m2"})

    def test_damaged_mesh_is_missing_but_the_job_loads(self):
        self.add(1, meshes={"m1": self.MESH})
        (self.root / "mesh-m1.json").write_bytes(b"torn")
        job = Journal(self.root).load()
        self.assertEqual(job["meshes"], {})
        self.assertEqual(len(job["checkpoints"]), 1)

    def test_closed_job_leaves_only_tombstones(self):
        self.add(1, meshes={"m1": self.MESH})
        self.store.terminal("complete")
        self.assertEqual(sorted(self.files()), ["journal-0.json", "journal-1.json"])
        self.assertEqual(Journal(self.root).load()["phase"], "complete")

    def test_record_of_an_older_version_loads_and_continues(self):
        for path in self.root.iterdir():
            path.unlink()
        old = {"id": "old", "phase": "recording", "meshes": {"m1": self.MESH},
               "checkpoints": [dict(snapshot(), mesh_id="m1")]}
        body = {"schema": 1, "sequence": 41, "payload": old}
        (self.root / "journal-1.json").write_bytes(canonical({"body": body, "sha256": digest(body)}))
        store = Journal(self.root)
        self.assertEqual(store.load(), old)
        store.record(old)
        store.record(dict(old, max_z=3.))
        self.assertEqual(Journal(self.root).load(), dict(old, max_z=3.))


class PlanTests(unittest.TestCase):
    LIMITS = ([0., 0., 0.], [250., 250., 250.])

    def plan(self, current=(130., 100., 20.6), selected=None, print_top=20.6, park=(10., 10.)):
        return recovery_plan(current, selected or snapshot(), 5., park, self.LIMITS, print_top)

    def test_older_selection_does_not_change_assumed_position(self):
        plan = self.plan()
        self.assertEqual(plan["assumed"], [130., 100., 20.6])
        self.assertEqual(plan["target"], [100., 100., 20.])
        self.assertEqual(plan["above_target"], [100., 100., 25.6])

    def test_no_diagonal_descent(self):
        plan = self.plan()
        self.assertEqual(plan["above_target"][:2], plan["target"][:2])
        self.assertEqual(plan["park"][2], plan["above_target"][2])

    def test_sequential_print_lifts_above_tallest_object(self):
        plan = self.plan(print_top=80.)
        self.assertEqual(plan["lift"][2], 85.)
        self.assertEqual(plan["above_target"][2], 85.)

    def test_without_a_park_point_the_head_stays_above_the_print(self):
        self.assertEqual(self.plan(park=None)["park"], [130., 100., 25.6])

    def test_headroom_near_z_max_shrinks_the_clearance(self):
        plan = self.plan((0., 0., 247.), snapshot(247.), 247.)
        self.assertEqual(plan["lift"][2], 250.)
        self.assertEqual((plan["clearance"], plan["clearance_reduced"]), (3., True))

    def test_a_head_that_is_already_up_needs_no_room_to_lift_again(self):
        # Klipper restarted while the head was parked at the Z limit.
        plan = self.plan((10., 10., 250.), snapshot(247.), 247.)
        self.assertEqual(plan["lift"][2], 250.)
        self.assertEqual(plan["clearance"], 3.)

    def stop(self, *args):
        with self.assertRaises(HardStop) as stop:
            self.plan(*args)
        return stop.exception.code

    def test_physical_limits_are_hard_stops(self):
        self.assertEqual(self.stop((0., 0., 249.5), snapshot(249.5), 249.5), "no_room")
        self.assertEqual(self.stop((0., 0., 20.), snapshot(x=250.5)), "out_of_range")

    def test_nonfinite_or_invalid_state_rejected(self):
        for value in (float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                self.plan((0., 0., value))
        bad = snapshot()
        bad["gcode_state"]["extrude_factor"] = 0
        with self.assertRaises(ValueError):
            self.plan(selected=bad)

    def test_plan_does_not_mutate_snapshot(self):
        point = snapshot()
        before = copy.deepcopy(point)
        self.plan(selected=point)
        self.assertEqual(point, before)


if __name__ == "__main__":
    unittest.main()
