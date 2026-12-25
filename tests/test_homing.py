"""How Phoenix homes X and Y without ever touching Z."""
import unittest
from types import SimpleNamespace

import klippy.extras.phoenix_homing as homing
import test_adapter
from test_adapter import Command

try:
    import jinja2
except ImportError:
    jinja2 = None

SWITCHES = {"stepper_x": {"endstop_pin": "^PE5"}, "stepper_y": {"endstop_pin": "^PJ1"}}
SENSORLESS = {"stepper_x": {"endstop_pin": "tmc2209_stepper_x:virtual_endstop"},
              "stepper_y": {"endstop_pin": "tmc2209_stepper_y:virtual_endstop"}}
LIFTED = [130., 100., 25.6, 0.]

# Shaped like a common sensorless override: it asks which axes are homed and
# which ones were requested, and sets motor currents on the way.
SENSORLESS_OVERRIDE = """
{% set homed = printer.toolhead.homed_axes %}
{% set all = 'X' not in params and 'Y' not in params and 'Z' not in params %}
{% if 'z' not in homed %}
  SET_KINEMATIC_POSITION Z=0
  G0 Z5 F600
{% elif printer.toolhead.position.z < 10 %}
  G0 Z10 F600
{% endif %}
{% if all or 'X' in params %}
  _HOME_AXIS AXIS=X
{% endif %}
{% if all or 'Y' in params %}
  _HOME_AXIS AXIS=Y
{% endif %}
{% if all or 'Z' in params %}
  G28 Z
{% endif %}
"""
HOME_AXIS = """
SAVE_GCODE_STATE NAME=HOME
SET_TMC_CURRENT STEPPER=stepper_{params.AXIS|lower} CURRENT={current}
G28 {params.AXIS}
G91
G1 {params.AXIS}-10 F1200
RESTORE_GCODE_STATE NAME=HOME
"""


class ParseTests(unittest.TestCase):
    def test_lines_are_split_like_klipper_does(self):
        for line, name, params in (
                ("G28 X Y ; both", "G28", {"G": "28", "X": "", "Y": ""}),
                ("g28x0y0", "G28", {"G": "28", "X": "0", "Y": "0"}),
                ("G28.1 Z", "G28.1", {"G": "28.1", "Z": ""}),
                ("G1 Z-1.5 F600", "G1", {"G": "1", "Z": "-1.5", "F": "600"}),
                ('_HOME AXIS=x NAME="a b" # why', "_HOME", {"AXIS": "x", "NAME": "a b"}),
                ("  ; nothing", "", {})):
            with self.subTest(line=line):
                self.assertEqual(homing.parse_command(line)[:2], (name, params))


@unittest.skipIf(jinja2 is None, "Klipper renders macros with jinja2")
class ChooseTests(unittest.TestCase):
    """The three branches: run the routine, go past it, or do not home."""
    setUp = test_adapter.AdapterTests.setUp

    def template(self, script):
        def context():
            values = {"toolhead": self.printer.toolhead.get_status(),
                      "gcode_move": self.printer.move.get_status()}
            return {"printer": StatusWrapper(values), "action_raise_error": self.refuse,
                    "action_respond_info": self.fail, "action_emergency_stop": self.fail}
        source = jinja2.Environment("{%", "%}", "{", "}").from_string(script)
        return SimpleNamespace(create_template_context=context, render=source.render)

    @staticmethod
    def refuse(message):
        raise ValueError(message)

    def override(self, script, axes="XYZ", z=None):
        self.printer.objects["homing_override"] = SimpleNamespace(
            axes=axes, start_pos=[None, None, z], template=self.template(script))

    def macro(self, name, script, rename=None, **variables):
        self.printer.objects["gcode_macro " + name] = SimpleNamespace(
            alias=name.upper(), template=self.template(script), rename_existing=rename, variables=variables)

    def choose(self, settings=SENSORLESS):
        self.printer.settings.update(settings)
        return self.phoenix.homing.choose(LIFTED)

    def test_plain_g28_is_used_as_it_is(self):
        self.assertEqual(self.choose(), ("routine", None))

    def test_override_that_honours_the_axes_is_used(self):
        self.override(SENSORLESS_OVERRIDE)
        self.macro("_HOME_AXIS", HOME_AXIS, current=.5)
        # Nothing is homed at the offer yet, but the lift will have set the position.
        self.printer.toolhead.homed_axes = ""
        self.assertEqual(self.choose(), ("routine", None))
        self.printer.toolhead.homed_axes = "xyz"
        self.printer.toolhead.position = list(LIFTED)
        self.assertEqual(self.choose(), ("routine", None))
        self.assertEqual(self.printer.gcode.commands, [])  # Rendered, never run.

    def test_override_for_z_only_does_not_matter(self):
        self.override("G28 Z", axes="z", z=0.)
        self.assertEqual(self.choose(), ("routine", None))

    def test_unusable_routines(self):
        cases = {
            "names no axis": ("G28", "also homes Z"),
            "homes z": ("G28 X\nG28 Z0", "also homes Z"),
            "nested": ("_ALL", "also homes Z"),
            "probes": ("G28 X Y\nQUAD_GANTRY_LEVEL", "runs QUAD_GANTRY_LEVEL"),
            "drives down": ("G90\nG1 Z10 F600\nG28 X Y", "moves Z down"),
            "drives down relative": ("G91\nG1 Z5\nG1 Z-6\nG28 X Y", "moves Z down"),
            "refuses": ("{action_raise_error('no')}", "cannot be read"),
        }
        self.macro("_ALL", "{% if params.NEVER is not defined %}\nG28\n{% endif %}")
        for name, (script, why) in cases.items():
            with self.subTest(name=name):
                self.override(script)
                self.assertEqual(self.choose(SWITCHES), ("direct", None))
                route, reason = self.choose(SENSORLESS)
                self.assertIsNone(route)
                self.assertIn("because your homing macro %s and X/Y are sensorless" % why, reason)

    def test_hidden_ways_down_are_not_vouched_for(self):
        self.macro("_DOWN", "G1 Z{height}", height=60.)
        self.macro("_READS", "G1 Z{printer['gcode_macro _DOWN'].height}")
        self.printer.move.get_status = lambda *args: {
            "gcode_position": LIFTED, "position": LIFTED, "absolute_coordinates": True}
        cases = {
            "variable": ("SET_GCODE_VARIABLE MACRO=_DOWN VARIABLE=height VALUE=3\n_DOWN", "moves Z down"),
            "variable read from status": (
                "SET_GCODE_VARIABLE MACRO=_DOWN VARIABLE=height VALUE=3\n_READS", "moves Z down"),
            "offset": ("SET_GCODE_OFFSET Z=-20 MOVE=1", "moves Z with SET_GCODE_OFFSET"),
            "adjusted offset": ("SET_GCODE_OFFSET Z_ADJUST=-20 MOVE=1", "moves Z with SET_GCODE_OFFSET"),
            "offset, then a move": ("SET_GCODE_OFFSET Z=-20\nG1 Z30", "from an origin that it changed"),
            "G92 Z": ("G92 Z100\nG1 Z90", "from an origin that it changed"),
            "G92 alone": ("G92\nG1 Z0", "from an origin that it changed"),
            "restore with a move": ("SAVE_GCODE_STATE NAME=a\nRESTORE_GCODE_STATE NAME=a MOVE=1",
                                    "moves Z with RESTORE_GCODE_STATE"),
            "origin from elsewhere": ("RESTORE_GCODE_STATE NAME=other\nG1 Z30", "from an origin that it changed"),
        }
        for name, (script, why) in cases.items():
            with self.subTest(name=name):
                self.override(script + "\nG28 X Y")
                self.assertEqual(self.choose(SWITCHES), ("direct", None))
                route, reason = self.choose(SENSORLESS)
                self.assertIsNone(route)
                self.assertIn(why, reason)

    def test_the_same_commands_without_a_way_down_are_fine(self):
        self.macro("_UP", "G1 Z{height}", height=3.)
        for script in ("SET_GCODE_VARIABLE MACRO=_UP VARIABLE=height VALUE=60\n_UP",
                       "SET_GCODE_OFFSET X=1 MOVE=1\nG1 Z30", "G92 E0\nG1 Z30", "G92 Z0\nG91\nG1 Z5",
                       "SAVE_GCODE_STATE NAME=a\nG92 Z0\nRESTORE_GCODE_STATE NAME=a MOVE=0\nG1 Z30"):
            with self.subTest(script=script):
                self.override(script + "\nG28 X Y")
                self.assertEqual(self.choose(), ("routine", None))

    def test_override_that_sets_z_is_never_run(self):
        self.override("G28 X Y", z=0.)
        self.assertEqual(self.choose(SWITCHES), ("direct", None))
        self.assertIn("sets the Z position", self.choose(SENSORLESS)[1])

    def test_relative_hop_inside_a_saved_state_is_fine(self):
        self.override("SAVE_GCODE_STATE NAME=a\nG91\nG1 Z5\nRESTORE_GCODE_STATE NAME=a\nG1 Z30.6\nG28 X Y")
        self.assertEqual(self.choose(), ("routine", None))

    def test_g28_macro_is_followed_into_the_renamed_command(self):
        self.macro("G28", "G28.1 {rawparams}", rename="G28.1")
        self.assertEqual(self.choose(), ("routine", None))
        self.override("{% if params.Y is defined %}G28 Z{% endif %}")
        self.assertIsNone(self.choose()[0])
        self.macro("G28", "G28.1", rename="G28.1")
        del self.printer.objects["homing_override"]
        self.assertIn("also homes Z", self.choose()[1])

    def test_python_macro_without_text_is_not_trusted(self):
        self.printer.objects["homing_override"] = SimpleNamespace(
            axes="XYZ", start_pos=[None] * 3, template=SimpleNamespace())
        self.assertEqual(self.choose(SWITCHES)[0], "direct")
        self.assertIn("cannot be read", self.choose(SENSORLESS)[1])

    def test_one_sensorless_axis_is_enough_to_need_the_macro(self):
        self.override("G28")
        self.assertIsNone(self.choose(dict(SWITCHES, stepper_y=SENSORLESS["stepper_y"]))[0])

    def test_kalico_can_home_without_a_switch_on_an_ordinary_pin(self):
        self.override("G28")
        sensorless = {"stepper_y": dict(SWITCHES["stepper_y"], use_sensorless_homing=True)}
        self.assertIsNone(self.choose(dict(SWITCHES, **sensorless))[0])
        sensorless["stepper_y"]["use_sensorless_homing"] = False
        self.assertEqual(self.choose(dict(SWITCHES, **sensorless))[0], "direct")

    def test_custom_routine_is_checked_like_the_override(self):
        self.config.values["home_xy_gcode"] = "_HOME"
        self.macro("_HOME", "G28 X\nG28 Y")
        self.phoenix = self.boot()
        self.assertEqual(self.phoenix.homing.mode, "macro")
        self.assertEqual(self.choose()[0], "routine")
        self.macro("_HOME", "G28")
        self.assertIsNone(self.choose()[0])

    boot = test_adapter.AdapterTests.boot


class StatusWrapper:
    """Klipper's GetStatusWrapper: templates read printer objects through its cache."""
    def __init__(self, values):
        self.cache = values

    def __getitem__(self, name):
        return self.cache[name]


class SettingTests(unittest.TestCase):
    setUp = test_adapter.AdapterTests.setUp
    boot = test_adapter.AdapterTests.boot

    def test_config_switch_and_saved_choice_turn_homing_off(self):
        p = self.phoenix
        with self.assertRaises(ValueError):
            p.cmd_HOME_XY(Command(MODE="OFF"))
        p.cmd_HOME_XY(Command(MODE="OFF", CONFIRM=1))
        p = self.boot()
        self.assertEqual(p.get_status(0)["home_xy"], "off")
        self.assertIn("PHOENIX_HOME_XY", p.homing.choose(LIFTED)[1])
        p.cmd_HOME_XY(Command(MODE="G28", CONFIRM=1))
        p = self.boot()
        self.assertEqual(p.get_status(0)["home_xy"], "g28")
        self.config.values["home_xy"] = False
        p = self.boot()
        self.assertEqual(p.get_status(0)["home_xy"], "off")
        self.assertIn("home_xy: False", p.homing.choose(LIFTED)[1])

    def test_direct_route_calls_klippers_own_homing(self):
        homed, routine = [], len(self.printer.gcode.commands)
        self.printer.objects["homing"] = SimpleNamespace(cmd_G28=lambda gcmd: homed.append(gcmd.params))
        self.printer.toolhead.position = list(LIFTED)
        self.assertEqual(self.phoenix.homing.home("direct", LIFTED[2], LIFTED[2]), LIFTED[2])
        self.assertEqual(homed, [{"X": "0", "Y": "0"}])
        self.assertEqual(len(self.printer.gcode.commands), routine)

    def test_empty_template_of_older_installs_means_none(self):
        self.config.values["home_xy_gcode"] = ""
        self.assertEqual(self.boot().get_status(0)["home_xy"], "g28")


if __name__ == "__main__":
    unittest.main()
