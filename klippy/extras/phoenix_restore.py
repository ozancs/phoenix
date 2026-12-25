"""The state of an interrupted print, put back on the printer piece by piece.

Copyright (C) 2026 Phoenix for Klipper contributors
SPDX-License-Identifier: GPL-3.0-or-later

A piece that cannot be restored costs a warning, never the recovery.
"""
import copy
import logging
import math
import re
import shlex

from .phoenix_core import canonical, digest
from .phoenix_homing import set_thermal_corrections

SAFE_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")
OBJECT_NAME = re.compile(r"^[^\s=|;]+$")
RESTORE_FAILED = "The setting of %s could not be restored."
EXCLUSION_SKIPPED = "Excluded objects that cannot be excluded again and will be printed: %s."


class PrintState:
    def __init__(self, phoenix, job, warn):
        self.phoenix, self.job, self.warn = phoenix, job, warn
        self.printer, self.gcode = phoenix.printer, phoenix.gcode

    def _try(self, code, text, script):
        """Run a command whose failure costs a setting, not the print."""
        try:
            self.gcode.run_script_from_command(script)
        except Exception as exc:
            logging.info("Phoenix could not run %s: %s", script, exc)
            self.warn(code, text)

    def _extra_heaters(self, point):
        return {"heater_generic " + name: value for name, value in point.get("heaters", {}).items()}

    def heaters(self, point):
        """(object name, saved temperature) of the heaters that have to be on."""
        if point is None:
            return []
        saved = {"extruder": point.get("extruder_target"), "heater_bed": point.get("bed_target")}
        saved.update(self._extra_heaters(point))
        return [(name, value) for name, value in saved.items()
                if value and self.printer.lookup_object(name, None) is not None]

    def missing_accessories(self, point):
        names = list(self._extra_heaters(point)) + list(point.get("fans", ()))
        return [name for name in names if self.printer.lookup_object(name, None) is None]

    def restore_process(self, point):
        self._try("state_partial", RESTORE_FAILED % "pressure advance",
                  "SET_PRESSURE_ADVANCE ADVANCE=%.9f SMOOTH_TIME=%.9f" % (
                      point.get("pressure_advance", 0.), point.get("smooth_time", 0.04)))
        options = {"max_velocity": "VELOCITY", "max_accel": "ACCEL",
                   "square_corner_velocity": "SQUARE_CORNER_VELOCITY",
                   "minimum_cruise_ratio": "MINIMUM_CRUISE_RATIO",
                   "max_accel_to_decel": "ACCEL_TO_DECEL"}
        limits = " ".join("%s=%.9f" % (options[key], value)
                          for key, value in point.get("motion_limits", {}).items())
        if limits:
            self._try("state_partial", RESTORE_FAILED % "velocity limits", "SET_VELOCITY_LIMIT " + limits)
        for name, value in point.get("fans", {}).items():
            if self.printer.lookup_object(name, None) is None:
                continue
            script = ("M106 S%.6f" % (value * 255.) if name == "fan"
                      else "SET_FAN_SPEED FAN=%s SPEED=%.9f" % (name.split(" ", 1)[1], value))
            self._try("accessory_missing", RESTORE_FAILED % name, script)

    def _mesh(self, point):
        """The recorded mesh; None when its file was lost."""
        if "mesh_id" in point:
            return self.job.get("meshes", {}).get(point["mesh_id"])
        return point.get("mesh")

    def rebuild_mesh(self, point):
        """The recorded mesh ready to install, None when there is none, and whether that
        is exact. Plain Python, so it can run on a worker."""
        saved = self._mesh(point)
        if saved is None or not saved.get("mesh_params"):
            # Klipper reports a mesh that is not there as [[]].
            has_mesh = saved is None or saved.get("profile_name") or any(saved.get("mesh_matrix") or ())
            return None, not has_mesh
        try:
            return self._rebuild(saved), True
        except Exception as exc:
            logging.info("Phoenix cannot rebuild the bed mesh: %s", exc)
            return None, False

    @staticmethod
    def _rebuild(saved):
        """The recorded grid as a new Klipper mesh. Never probes and saves nothing."""
        from .bed_mesh import ZMesh
        params = saved["mesh_params"]
        mesh = ZMesh(copy.deepcopy(params), saved.get("profile_name"))
        points, grid = saved["raw_probed_matrix"], saved["raw_mesh_matrix"]
        for matrix, rows, columns in ((points, params["y_count"], params["x_count"]),
                                      (grid, mesh.mesh_y_count, mesh.mesh_x_count)):
            if (len(matrix) != rows or any(len(row) != columns for row in matrix)
                    or any(not math.isfinite(v) for row in matrix for v in row)):
                raise ValueError("the grid is damaged")
        mesh.build_mesh(copy.deepcopy(points))
        # Keep the zero-reference shift and the full precision of the record.
        mesh.mesh_matrix = copy.deepcopy(grid)
        # Records of 0.4.11 also carry the rounded matrices that Klipper reports.
        rebuilt = {"mesh_params": mesh.get_mesh_params(), "probed_matrix": mesh.get_probed_matrix(),
                   "mesh_matrix": mesh.get_mesh_matrix()}
        for key, value in rebuilt.items():
            if key in saved and digest(value) != digest(saved[key]):
                raise ValueError("%s differs from the record" % key)
        return mesh

    def restore_mesh(self, point, rebuilt):
        mesh = self.printer.lookup_object("bed_mesh", None)
        if mesh is None:
            return
        # Without the recorded grid the saved profile of that name is the closest.
        profile = (self._mesh(point) or {}).get("profile_name")
        mesh.set_mesh(rebuilt)
        if (rebuilt is None and profile and SAFE_NAME.fullmatch(profile)
                and profile in self.phoenix.object_status("bed_mesh").get("profiles", {})):
            self._try("mesh_not_exact", RESTORE_FAILED % "the bed mesh", "BED_MESH_PROFILE LOAD=" + profile)

    def restore_corrections(self, point):
        """Corrections between G-code and machine position, before G-code positions are
        read again. The machine position of the record already contains them."""
        saved = point.get("corrections", {})
        skew = self.printer.lookup_object("skew_correction", None)
        if skew is not None and hasattr(skew, "_update_skew"):
            factors = saved.get("skew", {})
            skew._update_skew(*(factors.get(plane, 0.) for plane in ("xy", "xz", "yz")))
        recorded = saved.get("thermal_z", {})
        if "adjust_enable" in recorded:  # 0.4.x knew only the section without a name.
            recorded = {"z_thermal_adjust": recorded}
        corrections = [(thermal, self._restore_thermal(name, recorded.get(name, {})))
                       for name, thermal in self.printer.lookup_objects("z_thermal_adjust")]
        if corrections:
            set_thermal_corrections(self.printer, corrections)

    def _restore_thermal(self, section, values):
        """Settings of one z_thermal_adjust section; returns its correction in mm."""
        command = "SET_Z_THERMAL_ADJUST"
        if " " in section:  # Kalico allows several, each with a name.
            command += " COMPONENT=" + shlex.quote(section.split(None, 1)[1])
        if any(values.get(key) is None for key in
               ("adjust_enable", "temp_coeff", "ref_temperature", "z_adjust_mm")):
            # Unknown reference: correcting from it would move Z by the whole temperature.
            self.gcode.run_script_from_command(command + " ENABLE=0 TEMP_COEFF=0")
            return 0.
        # With the reference of the interrupted print the correction goes on as if
        # the print had never stopped, also when the frame is colder by now.
        self.gcode.run_script_from_command(
            command + " ENABLE=%d TEMP_COEFF=%.9f REF_TEMP=%.6f" % (
                values["adjust_enable"], values["temp_coeff"], values["ref_temperature"]))
        return values["z_adjust_mm"]

    def object_definitions(self):
        """Recorded EXCLUDE_OBJECT_DEFINE data that can be replayed safely."""
        result = []
        for obj in self.job.get("objects") or []:
            try:
                name = obj["name"]
                if not isinstance(name, str) or not OBJECT_NAME.fullmatch(name):
                    continue
                words = ["NAME=" + name]
                if obj.get("center") is not None:
                    center = [float(v) for v in obj["center"]]
                    if len(center) != 2 or not all(math.isfinite(v) for v in center):
                        continue
                    words.append("CENTER=%r,%r" % tuple(center))
                if obj.get("polygon") is not None:
                    polygon = [[float(v) for v in corner] for corner in obj["polygon"]]
                    if any(len(corner) != 2 for corner in polygon):
                        continue
                    words.append("POLYGON=" + canonical(polygon).decode("ascii"))
                result.append(" ".join(words))
            except (KeyError, TypeError, ValueError):
                continue
        return result

    def excluded_objects(self, point):
        # An excluded object stays excluded, also when an older point is chosen.
        names = list(point.get("excluded_objects", []))
        return names + [name for name in self.job.get("excluded_latest") or [] if name not in names]

    def can_exclude(self, name):
        return (self.printer.lookup_object("exclude_object", None) is not None
                and OBJECT_NAME.fullmatch(name) is not None)

    def restore_objects(self, point):
        """_reset_file cleared the objects. Define them again so that interfaces can
        still exclude some, then exclude the recorded ones."""
        exclude = self.printer.lookup_object("exclude_object", None)
        if exclude is None:
            return
        for definition in self.object_definitions():
            self._try("state_partial", RESTORE_FAILED % "the object list",
                      "EXCLUDE_OBJECT_DEFINE " + definition)
        for name in self.excluded_objects(point):
            if self.can_exclude(name):
                self._try("exclusion_skipped", EXCLUSION_SKIPPED % name, "EXCLUDE_OBJECT NAME=" + name)
        if (getattr(exclude, "next_transform", None) is not None
                and hasattr(exclude, "initial_extrusion_moves")):
            # Klipper never skips the first 5 extrusion moves after its transform
            # loads (start-of-print priming). Mid-print, that would print part of
            # an excluded object, so the exclusion must apply immediately.
            exclude.initial_extrusion_moves = 0
