"""Homing X and Y during recovery without ever touching Z.

Copyright (C) 2026 Phoenix for Klipper contributors
SPDX-License-Identifier: GPL-3.0-or-later
"""
import collections
import contextlib
import logging
import re
import shlex

from .phoenix_core import HardStop

# Commands that probe, redefine Z or let go of the axes. A homing routine that
# uses one of them cannot run above a half-printed part.
UNSAFE_COMMANDS = frozenset((
    "BED_MESH_CALIBRATE", "FORCE_MOVE", "M18", "M84", "PROBE", "PROBE_ACCURACY", "PROBE_CALIBRATE",
    "QUAD_GANTRY_LEVEL", "SET_KINEMATIC_POSITION", "SET_STEPPER_ENABLE", "Z_TILT_ADJUST"))
TRADITIONAL = re.compile(r"[A-Z]\d")
Z_TOLERANCE = 0.01  # mm
NOT_HOMED = "X and Y are not homed%s. The saved position is used, so do not move the head."

Coord = collections.namedtuple("Coord", "x y z e")


def set_thermal_correction(printer, thermal, value):
    """Make G-code Z equal machine Z minus this correction of z_thermal_adjust."""
    # Klipper keeps the applied value apart, Kalico has only one.
    names = [name for name in ("z_adjust_mm", "last_z_adjust_mm") if hasattr(thermal, name)]
    for name in names:
        setattr(thermal, name, value)
    printer.lookup_object("gcode_move").reset_last_position()
    # Reading the position already moved the value on to the current temperature.
    for name in names:
        setattr(thermal, name, value)


def parse_command(line):
    """Name, parameters and raw parameters of one line, the way Klipper reads it."""
    line = line.split(";")[0].strip()
    parts = re.split(r"([A-Z_]+|[A-Z*])", line.upper())
    name = "".join(parts[:3]).strip()
    raw = line[len(name):].strip()
    if TRADITIONAL.match(name):
        return name, {parts[i]: parts[i + 1].strip() for i in range(1, len(parts), 2)}, raw
    try:
        words = [word.split("=", 1) for word in shlex.split(raw, comments=True)]
        return name, {word[0].upper(): word[1] for word in words if len(word) == 2}, raw
    except ValueError:
        return name, {}, raw


class RoutineScan:
    """Reads what a homing routine would do, without running any of it.

    Templates are rendered with the state the printer has once the nozzle is
    lifted, and calls into other macros are followed.
    """
    def __init__(self, printer, lifted, absolute):
        self.printer = printer
        self.lifted, self.z = Coord(*lifted), lifted[2]
        self.absolute, self.saved_modes = absolute, {}
        self.macros, self.renamed = {}, {}
        for name, macro in printer.lookup_objects("gcode_macro"):
            if " " in name:
                self.macros[macro.alias] = macro
                if macro.rename_existing:
                    self.renamed[macro.rename_existing.upper()] = macro.alias

    def z_risk(self, script, running=()):
        """Why this script must not run above the part; None when it leaves Z alone."""
        for line in script.splitlines():
            risk = self._command_risk(*parse_command(line), running=running)
            if risk:
                return risk
        return None

    def _command_risk(self, name, params, raw, running):
        if name in self.renamed:
            name = self.renamed[name]
            running += (name,)
        if name in self.macros and name not in running:
            macro = self.macros[name]
            return self.z_risk(self._render(macro.template, params, raw, macro.variables),
                               running + (name,))
        if name in UNSAFE_COMMANDS:
            return "runs " + name
        if name == "G28":
            return self._homing_risk(params, raw, running)
        if name in ("G0", "G1") and "Z" in params:
            self.z = float(params["Z"]) + (0. if self.absolute else self.z)
            return "moves Z down" if self.z < self.lifted.z - Z_TOLERANCE else None
        if name in ("G90", "G91"):
            self.absolute = name == "G90"
        elif name == "SAVE_GCODE_STATE":
            self.saved_modes[params.get("NAME")] = self.absolute
        elif name == "RESTORE_GCODE_STATE":
            self.absolute = self.saved_modes.get(params.get("NAME"), self.absolute)
        return None

    def _homing_risk(self, params, raw, running):
        axes = [axis for axis in "XYZ" if axis in params]
        override = self.printer.lookup_object("homing_override", None)
        if (override is not None and "homing_override" not in running
                and (not axes or any(axis in override.axes for axis in axes))):
            if override.start_pos[2] is not None:
                return "sets the Z position"
            return self.z_risk(self._render(override.template, params, raw),
                               running + ("homing_override",))
        return "also homes Z" if not axes or "Z" in axes else None

    def _render(self, template, params, raw, variables=()):
        context = dict(variables)
        context.update(template.create_template_context())
        # Everything else in a template only reads. An action_raise_error means
        # that the routine refuses to run, so it may end the rendering.
        for name in context:
            if name.startswith("action_") and name != "action_raise_error":
                context[name] = lambda *args, **kwargs: ""
        status = context["printer"]
        for name, changes in (
                ("toolhead", {"homed_axes": "xyz", "position": self.lifted}),
                ("gcode_move", {"position": self.lifted, "gcode_position": self.lifted})):
            status.cache[name] = dict(status[name], **changes)
        context.update(params=params, rawparams=raw)
        return template.render(context)


class XYHoming:
    """Chooses how X and Y are homed on this printer, and homes them."""
    def __init__(self, printer, settings, enabled, template):
        self.printer, self.settings = printer, settings
        self.enabled = enabled
        self.template = template  # home_xy_gcode, None for G28 X Y
        self.declined = False  # PHOENIX_HOME_XY MODE=OFF

    @property
    def mode(self):
        """What status.home_xy shows while no recovery is waiting."""
        if self.declined or not self.enabled:
            return "off"
        return "macro" if self.template else "g28"

    def choose(self, lifted):
        """(route, why not). Routes: "routine" is G28 X Y or home_xy_gcode the way the
        user set it up, "direct" is Klipper's own homing past that routine, None is
        no homing."""
        if not self.enabled:
            return None, NOT_HOMED % " (home_xy: False)"
        if self.declined:
            return None, NOT_HOMED % ", as chosen with PHOENIX_HOME_XY"
        risk = self._routine_risk(lifted)
        if risk is None:
            return "routine", None
        if self._has_endstop_switches():
            return "direct", None
        return None, NOT_HOMED % (", because your homing macro %s and X/Y are sensorless" % risk)

    def _routine_risk(self, lifted):
        try:
            absolute = self.printer.lookup_object("gcode_move").get_status()["absolute_coordinates"]
            script = self.template.render() if self.template else "G28 X Y"
            return RoutineScan(self.printer, lifted, absolute).z_risk(script)
        except Exception as exc:
            # A Kalico python macro has no text to read; other macros can fail.
            logging.info("Phoenix cannot read the homing routine: %s", exc)
            return "cannot be read"

    def _has_endstop_switches(self):
        return all("virtual_endstop" not in self.settings().get("stepper_" + axis, {}).get(
            "endstop_pin", "virtual_endstop") for axis in "xy")

    def home(self, route, lift_z):
        """Home X and Y and return Z; a HardStop when the Z coordinate no longer holds."""
        gcode = self.printer.lookup_object("gcode")
        before = self.z_frame()
        with self._thermal_adjust_paused():
            if route == "direct":
                self.printer.lookup_object("homing").cmd_G28(
                    gcode.create_gcode_command("G28", "G28 X Y", {"X": "0", "Y": "0"}))
            elif self.template:
                self.template.run_gcode_from_command()
            else:
                gcode.run_script_from_command("G28 X Y")
            return self._checked_z(before, lift_z)

    @contextlib.contextmanager
    def _thermal_adjust_paused(self):
        """After a restart the reference temperature is unknown, so the first G1 of a
        homing macro would shift Z by the whole correction."""
        thermal = self.printer.lookup_object("z_thermal_adjust", None)
        if thermal is None:
            yield
            return
        coefficient = thermal.temp_coeff
        thermal.temp_coeff = 0.
        set_thermal_correction(self.printer, thermal, 0.)
        try:
            yield
        finally:
            thermal.temp_coeff = coefficient

    def z_frame(self):
        """Logical Z and each Z stepper's commanded travel, after queued moves."""
        toolhead = self.printer.lookup_object("toolhead")
        toolhead.wait_moves()
        flush = getattr(toolhead, "flush_step_generation", None)
        if flush is not None:
            # Steps exist once moves ran; flushing makes that explicit (as
            # Klipper's own set_position does) and holds in batch mode too.
            flush()
        try:
            steppers = [s for s in toolhead.get_kinematics().get_steppers()
                        if s.get_name().startswith("stepper_z")]
            travel = [s.get_mcu_position() * s.get_step_dist() for s in steppers]
        except Exception:
            travel = []
        return toolhead.get_position()[2], travel

    def check_z_frame(self, before):
        """Z and the stepper travel now. A HardStop when Z changed without the motor.

        homing_override set_position_z rewrites Z on every G28 without moving
        it; only the Z stepper travel shows whether the coordinate still holds.
        """
        z, travel = self.z_frame()
        z0, travel0 = before
        if len(travel) == len(travel0) and any(
                abs((t1 - t0) - (z - z0)) > 0.02 for t0, t1 in zip(travel0, travel)):
            raise HardStop("z_changed", "Homing X and Y rewrote the Z position (homing_override "
                                        "set_position_z?).")
        return z, travel

    def _checked_z(self, before, lift_z):
        """Z after an XY homing routine. Refuse a lost, lowered or rewritten Z."""
        toolhead = self.printer.lookup_object("toolhead")
        homed = toolhead.get_status(self.printer.get_reactor().monotonic())["homed_axes"]
        if "z" not in homed:
            raise HardStop("z_changed", "XY homing cleared the Z position.")
        z, travel = self.check_z_frame(before)
        if (not travel or len(travel) != len(before[1])) and abs(z - lift_z) > Z_TOLERANCE:
            raise HardStop("z_changed", "XY homing changed Z.")
        if z < lift_z - Z_TOLERANCE:
            raise HardStop("z_changed", "XY homing lowered Z.")
        return z
