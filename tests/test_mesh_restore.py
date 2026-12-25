"""Exercise recovery against the real Klipper mesh implementation in CI."""
import ast
import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

import test_adapter


class MeshRecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(__file__).resolve().parents[1]
        candidates = [root / "runtime/klipper/klippy/extras/bed_mesh.py",
                      root / "runtime/klipper-reference/bed_mesh.py"]
        source = next((p for p in candidates if p.exists()), None)
        if source is None:
            raise unittest.SkipTest("Klipper checkout required; exercised in simulation CI")
        tree = ast.parse(source.read_text(encoding="utf-8"))
        tree.body = [node for node in tree.body
                     if not isinstance(node, ast.ImportFrom) or not node.level]
        cls.module = ModuleType("klippy.extras.bed_mesh")
        exec(compile(tree, str(source), "exec"), cls.module.__dict__)

    def setUp(self):
        self.adapter = test_adapter.AdapterTests()
        self.adapter.setUp()
        self.addCleanup(self.adapter.doCleanups)
        self.p = self.adapter.phoenix
        self.addCleanup(patch.stopall)
        patch.dict(sys.modules, {"klippy.extras.bed_mesh": self.module}).start()

    def bed(self, zmesh):
        bed = SimpleNamespace(z_mesh=zmesh, tool_offset=0., installed=[])
        def status(_):
            z = bed.z_mesh
            if z is None:
                return {"profiles": {}}
            params = z.get_mesh_params()
            return dict(profile_name=z.get_profile_name(),
                        mesh_min=[params["min_x"], params["min_y"]],
                        mesh_max=[params["max_x"], params["max_y"]],
                        probed_matrix=z.get_probed_matrix(),
                        mesh_matrix=z.get_mesh_matrix(), profiles={})
        def install(z):
            bed.installed.append(z)
            bed.z_mesh = z
        bed.get_status, bed.set_mesh = status, install
        self.adapter.printer.objects["bed_mesh"] = bed
        return bed

    def recorded(self, algo="bicubic"):
        """An interrupted print whose adaptive mesh the restart has lost."""
        params = dict(min_x=20., max_x=180., min_y=30., max_y=190.,
                      x_count=4, y_count=4, mesh_x_pps=2, mesh_y_pps=2,
                      algo=algo, tension=.2)
        if algo == "direct":
            params.update(mesh_x_pps=0, mesh_y_pps=0)
        mesh = self.module.ZMesh(params, "adaptive-test")
        mesh.build_mesh([[.0123456789*x*x - .0087654321*y for x in range(4)]
                         for y in range(4)])
        mesh.set_zero_reference(71.3, 82.7)
        bed = self.bed(mesh)
        p = self.adapter.interrupted()
        p.mesh_cache = None
        mesh_id, record = p._mesh_record()
        self.assertNotIn("mesh_matrix", record)  # Rounded matrices are derived.
        p.job["meshes"] = {mesh_id: json.loads(json.dumps(record))}
        for point in p.job["checkpoints"]:
            point["mesh_id"] = mesh_id
        bed.z_mesh = None
        return bed, mesh, p.job["meshes"][mesh_id]

    def restore(self):
        """Guided recovery up to the running print; returns the warning codes."""
        self.p.recovery.inspect()
        found = set(self.p.recovery.warnings)
        self.adapter.lift()
        self.adapter.run_recovery("HEAT", "RESUME")
        self.assertEqual(self.p.phase, "recording")
        return found

    def test_adaptive_mesh_is_rebuilt_exactly_without_probing(self):
        for algo in ("lagrange", "bicubic", "direct"):
            with self.subTest(algo=algo):
                bed, original, _ = self.recorded(algo)
                self.assertNotIn("mesh_not_exact", self.restore())
                for x, y in ((0, 0), (71.3, 82.7), (115.55, 140.7), (250, 250)):
                    self.assertEqual(original.calc_z(x, y), bed.z_mesh.calc_z(x, y))
                self.assertFalse(any("MESH" in line for line in self.adapter.printer.gcode.commands))
                self.p.cmd_END(test_adapter.Command())
                self.adapter.printer.sd.active = False

    def test_record_without_an_exact_mesh_continues_with_the_closest_one(self):
        def shifted(record):
            record["mesh_matrix"] = [[9.]]  # 0.4.11 also stored the rounded grid.

        def torn(record):
            record["raw_mesh_matrix"][0].pop()

        def old(record):  # Before 0.4.11 only the profile name was usable.
            for key in ("mesh_params", "raw_probed_matrix", "raw_mesh_matrix"):
                record.pop(key)
        for damage in (shifted, torn, old):
            for profiles in ({}, {"adaptive-test": {}}):
                with self.subTest(damage=damage.__name__, profiles=profiles):
                    bed, _, record = self.recorded()
                    damage(record)
                    status = bed.get_status
                    bed.get_status = lambda t: dict(status(t), profiles=profiles)
                    self.adapter.printer.gcode.commands.clear()
                    self.assertIn("mesh_not_exact", self.restore())
                    self.assertIsNone(bed.z_mesh)
                    self.assertEqual("BED_MESH_PROFILE LOAD=adaptive-test"
                                     in self.adapter.printer.gcode.commands, bool(profiles))
                    self.p.cmd_END(test_adapter.Command())
                    self.adapter.printer.sd.active = False

    def test_lost_mesh_file_continues_without_a_mesh(self):
        self.recorded()
        self.p.job["meshes"] = {}
        self.assertIn("mesh_not_exact", self.restore())

    def test_print_without_a_mesh_clears_a_mesh_left_by_a_macro(self):
        bed = self.bed(None)
        p = self.adapter.interrupted()
        p.job["checkpoints"][-1]["mesh"].update(profile_name="", mesh_matrix=[[]], probed_matrix=[[]])
        self.assertNotIn("mesh_not_exact", self.restore())
        self.assertEqual(bed.installed, [None, None])
