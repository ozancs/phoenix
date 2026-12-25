"""The recovery flow: Guided, Auto pilot, and every way a step can end."""
import contextlib
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from klippy.extras.phoenix_core import HardStop, Journal
import klippy.extras.phoenix_core as core
import klippy.extras.phoenix_recovery as recovery
import test_adapter
from test_adapter import Command, CommandError, Heater
from test_core import snapshot


class RecoveryCase(unittest.TestCase):
    setUp = test_adapter.AdapterTests.setUp
    saved_job = test_adapter.AdapterTests.saved_job
    interrupted = test_adapter.AdapterTests.interrupted
    printing = test_adapter.AdapterTests.printing
    boot = test_adapter.AdapterTests.boot
    send = test_adapter.AdapterTests.send
    run_recovery = test_adapter.AdapterTests.run_recovery
    lift = test_adapter.AdapterTests.lift

    def add_heaters(self, slow=False):
        """A bed and a chamber, saved as 60 C and 45 C."""
        self.printer.objects["heater_bed"] = Heater()
        self.printer.objects["heater_generic chamber"] = Heater()
        for name in ("extruder", "heater_bed", "heater_generic chamber"):
            self.printer.objects[name].slow = slow

    def offered(self, slow=False, heaters=True):
        """An interrupted print with cold heaters, inspected."""
        if heaters:
            self.add_heaters(slow)
        p = self.interrupted()
        for point in p.job["checkpoints"]:
            point["heaters"] = {"chamber": 45.} if heaters else {}
        p.journal.save(p.job)
        p.recovery.inspect()
        return p

    def warm(self, name, temperature):
        self.printer.objects[name].temperature = temperature

    def tick(self, seconds=.25):
        self.printer.reactor.run(seconds)

    @property
    def r(self):
        return self.phoenix.get_status(0)["recovery"]

    def codes(self):
        return [warning["code"] for warning in self.r["warnings"]]

    def pressable(self):
        return {name for name, value in self.r["can"].items() if value}

    def refused(self, message, name, **params):
        with self.assertRaisesRegex(ValueError, message):
            self.send(name, **params)

    def shut_down_during(self, stage):
        """Klipper shuts down while the head is on its way: wait_moves() returns at once
        and get_position() already is the end of the move."""
        toolhead, move = self.printer.toolhead, self.printer.toolhead.move

        def interrupted(position, speed):
            move(position, speed)
            if self.phoenix.recovery.stage == stage:
                self.phoenix._shutdown()
        toolhead.move = interrupted

    def positions(self):
        return [move[0][:3] for move in self.printer.toolhead.moves]


class GuidedTests(RecoveryCase):
    def test_offer_moves_and_heats_nothing(self):
        p = self.offered()
        self.tick(30.)
        self.assertEqual(p.phase, "detected")
        self.assertEqual(self.r["stage"], "offer")
        self.assertEqual(self.pressable(), {"recover"})
        self.assertEqual(self.r["warnings"], [])
        self.assertTrue(self.r["autopilot_available"])
        self.assertIsNone(self.r["autopilot_reason_code"])
        self.assertEqual(self.r["autopilot_countdown"], 10.)
        p.recovery.inspect_soon()
        self.assertEqual(self.r["autopilot_reason_code"], "checking")
        self.assertEqual(self.printer.toolhead.moves, [])
        self.assertEqual(self.printer.toolhead.set_positions, [])
        self.assertEqual(self.printer.gcode.commands, [])
        self.assertEqual(self.printer.objects["heaters"].log, [])

    def test_whole_flow_with_its_status_at_every_step(self):
        p = self.offered(slow=True)
        saved_state = p.recovery.point["gcode_state"]
        self.assertIsNone(self.r["mode"])
        self.send("RECOVER", MODE="GUIDED")
        self.assertEqual((self.r["mode"], self.r["stage"], self.pressable()), ("guided", "checks", {"recover"}))
        self.refused("two checks", "LIFT")
        self.send("CHECK", ITEM="part_attached", VALUE=1)
        self.assertEqual(self.r["stage"], "checks")
        self.send("CHECK", ITEM="path_clear", VALUE=1)
        self.assertEqual((self.r["stage"], self.pressable()), ("ready", {"recover", "lift"}))
        self.assertEqual(self.r["checklist"], [{"id": "part_attached", "checked": True},
                                               {"id": "path_clear", "checked": True}])

        # Cold nozzle: the command returns at once and the lift waits for it.
        self.send("LIFT")
        self.assertEqual((self.r["stage"], p.phase, self.pressable()), ("warming", "preparing", {"cancel"}))
        self.assertEqual(self.r["temps"]["nozzle"], {"current": 0., "target": 150., "saved": 210.})
        self.assertEqual(self.r["temps"]["bed"]["target"], 60.)
        self.tick(20.)
        self.assertEqual(self.printer.toolhead.moves, [])
        self.assertFalse(p.get_status(0)["busy"])
        self.warm("extruder", 148.)
        self.tick()
        self.assertEqual((self.r["stage"], p.phase, self.pressable()), ("parked", "prepared", {"heat"}))
        self.assertEqual(self.printer.toolhead.set_positions, [[130., 100., 20.6, 0.]])
        self.assertEqual(self.positions(), [[130., 100., 25.6], [10., 10., 25.6]])
        self.assertEqual(self.printer.gcode.commands, ["G28 X Y"])

        # The nozzle heats last, so that it does not ooze while the bed is slow.
        self.send("HEAT")
        self.assertEqual((self.r["stage"], p.phase, self.pressable()), ("heating", "heating", {"cancel"}))
        self.assertEqual(self.r["temps"]["extras"], [
            {"name": "heater_generic chamber", "current": 0., "target": 45., "saved": 45.}])
        self.warm("heater_bed", 58.)
        self.tick(5.)
        self.assertEqual(self.r["temps"]["nozzle"]["target"], 150.)
        self.warm("heater_generic chamber", 43.)
        self.tick()
        self.assertEqual(self.r["temps"]["nozzle"]["target"], 210.)
        self.assertEqual(self.r["stage"], "heating")
        self.warm("extruder", 208.)
        self.tick()
        self.assertEqual((self.r["stage"], p.phase, self.r["heated"]), ("heated", "prepared", True))
        self.assertEqual(self.pressable(), {"prime", "resume"})
        self.tick(60.)  # Guided never goes on by itself.
        self.assertEqual(self.r["stage"], "heated")

        self.send("PRIME", LENGTH=-2)
        self.assertEqual((self.r["stage"], self.r["primed"]), ("heated", False))
        self.send("PRIME", LENGTH=10)
        self.assertEqual((self.r["stage"], self.r["primed"]), ("primed", True))
        self.assertIn("M83\nG1 E10.000 F240", self.printer.gcode.commands)

        self.send("RESUME")
        self.assertEqual((self.r["stage"], p.phase), ("returning", "returning"))
        self.assertFalse(self.printer.sd.active)
        self.assertEqual(self.pressable(), {"cancel"})  # The timer has not started it yet.
        self.tick()
        self.assertEqual((self.r["stage"], p.phase, self.r["blocker"]), ("resumed", "recording", None))
        self.assertIsNone(p.get_status(0)["error"])
        self.assertEqual(self.pressable(), set())
        self.assertEqual(self.positions()[2:], [[10., 10., 25.6], [130., 100., 25.6], [130., 100., 20.6]])
        self.assertEqual(self.printer.sd.file_position, 20)
        self.assertTrue(self.printer.sd.active)
        self.assertEqual(self.printer.move.restored, saved_state)
        # Z is never homed.
        self.assertEqual([c for c in self.printer.gcode.commands if c.startswith("G28")], ["G28 X Y"])

    def test_nozzle_that_is_still_warm_is_lifted_at_once(self):
        self.offered()
        self.warm("extruder", 180.)
        self.lift()
        self.assertEqual(self.printer.objects["heaters"].log, [("heater_bed", 60.)])

    def test_release_temperature_never_exceeds_the_print(self):
        p = self.offered()
        p.job["checkpoints"][-1]["extruder_target"] = 140.
        self.assertEqual(self.r["release_temp"], 140.)

    def test_older_point_changes_the_target_but_not_the_assumed_position(self):
        p = self.offered(heaters=False)
        self.send("SELECT", INDEX=1)
        self.assertEqual(p.get_status(0)["selected_index"], 1)
        self.lift()
        self.run_recovery("HEAT", "RESUME")
        self.assertEqual(self.positions()[0], [130., 100., 25.6])
        self.assertEqual(self.positions()[-1], [100., 100., 20.])
        self.assertEqual(self.printer.sd.file_position, 12)
        # A second recovery must not jump forward to the abandoned point.
        self.assertEqual([point["offset"] for point in p.job["checkpoints"]], [12])

    def test_selection_clears_the_checks_and_refuses_lower_layers(self):
        p = self.offered()
        lower = snapshot(19.8, x=90., offset=12)
        lower["layer_z"] = 19.8
        p.job["checkpoints"].insert(0, lower)
        self.send("CHECK", ITEM="part_attached", VALUE=1)
        self.refused("lower layer", "SELECT", INDEX=2)
        self.assertFalse(p.get_status(0)["checkpoints"][2]["selectable"])
        self.assertTrue(p.get_status(0)["checkpoints"][1]["selectable"])
        self.send("SELECT", INDEX=1)
        self.assertEqual((self.r["stage"], self.r["checklist"][0]["checked"]), ("checks", False))
        self.refused("out of range", "SELECT", INDEX=9)

    def test_layer_marks_are_optional(self):
        p = self.offered()
        for point, z in zip(p.job["checkpoints"], (19.8, 20.)):
            point["layer_z"] = None
            point["gcode_position"][2] = z
        self.refused("lower layer", "SELECT", INDEX=1)

    def test_bed_soak_comes_before_the_nozzle(self):
        self.config.values["bed_soak"] = 30.
        self.offered(slow=False)
        self.boot()
        self.lift()
        self.run_recovery("HEAT")
        self.tick(29.)
        self.assertEqual(self.r["temps"]["nozzle"]["target"], 150.)
        self.tick(1.)
        self.assertEqual(self.r["stage"], "heated")

    def test_jog_while_parked_is_no_reason_to_refuse(self):
        self.offered()
        self.lift()
        self.run_recovery("HEAT")
        self.printer.toolhead.position[:3] = [60., 70., 22.]
        self.run_recovery("RESUME")
        self.assertEqual(self.positions()[-3:], [[60., 70., 25.6], [130., 100., 25.6], [130., 100., 20.6]])

    def test_heater_switched_off_just_before_the_return_is_switched_on_again(self):
        self.offered()
        self.lift()
        self.run_recovery("HEAT")
        self.printer.objects["extruder"].target = 0.
        self.run_recovery("RESUME")
        self.assertEqual((self.phoenix.phase, self.printer.objects["extruder"].target), ("recording", 210.))

    def test_heater_that_cooled_down_is_heated_again_before_the_return(self):
        self.offered(slow=True)
        self.warm("extruder", 210.)
        self.lift()
        self.send("HEAT")
        self.warm("heater_bed", 60.)
        self.warm("heater_generic chamber", 45.)
        self.tick()
        self.assertEqual(self.r["stage"], "heated")
        self.printer.objects["extruder"].target = 0.
        self.warm("extruder", 90.)
        self.run_recovery("RESUME")
        self.assertEqual(self.r["stage"], "heating")
        self.warm("extruder", 209.)
        self.tick()
        self.assertEqual(self.phoenix.phase, "recording")

    def test_without_a_park_point_the_head_stays_where_homing_left_it(self):
        self.config.values["profile_ready"] = False
        self.offered()
        self.boot()
        self.assertIn("no_park_point", self.codes())
        self.assertTrue(self.r["autopilot_available"])
        self.lift()
        self.assertEqual(self.positions(), [[130., 100., 25.6]])
        self.run_recovery("HEAT", "RESUME")
        self.assertEqual(self.phoenix.phase, "recording")


class AutoPilotTests(RecoveryCase):
    def start(self, **heaters):
        p = self.offered(**heaters)
        self.refused("CONFIRM=1", "RECOVER", MODE="AUTO")
        self.send("RECOVER", MODE="AUTO", CONFIRM=1)
        return p

    def heat_up(self):
        for name, value in (("heater_bed", 60.), ("heater_generic chamber", 45.), ("extruder", 210.)):
            self.warm(name, value)

    def test_runs_to_the_print_with_a_settle_time_and_a_countdown(self):
        p = self.start(slow=True)
        self.assertEqual((self.r["mode"], self.r["stage"], self.pressable()), ("auto", "warming", {"cancel"}))
        self.assertTrue(all(item["checked"] for item in self.r["checklist"]))
        self.warm("extruder", 150.)
        self.tick()
        self.assertEqual((self.r["stage"], self.pressable()), ("heating", {"cancel"}))
        self.heat_up()
        self.tick()
        self.assertEqual((self.r["stage"], self.r["countdown"], p.phase), ("heated", None, "prepared"))
        self.assertEqual(self.pressable(), {"cancel"})
        self.tick(14.5)
        self.assertEqual(self.r["stage"], "heated")
        self.tick(.5)
        seconds, before = [], len(self.printer.toolhead.moves)
        while self.r["stage"] == "countdown":
            self.assertEqual(self.pressable(), {"cancel"})
            if self.r["countdown"] not in seconds:
                seconds.append(self.r["countdown"])
            self.assertEqual(len(self.printer.toolhead.moves), before)
            self.tick()
        self.assertEqual(seconds, list(range(10, 0, -1)))
        self.assertEqual(p.phase, "recording")
        self.assertFalse(self.r["primed"])
        self.assertFalse(any("G1 E" in line for line in self.printer.gcode.commands))

    def test_never_starts_by_itself(self):
        self.offered()
        self.boot()
        self.tick(300.)
        self.assertEqual((self.r["stage"], self.printer.toolhead.moves), ("offer", []))

    def test_cancel_hands_over_to_guided_at_every_wait(self):
        waits = {"warming": ("ready", {"recover", "lift"}), "heating": ("parked", {"heat"}),
                 "heated": ("heated", {"prime", "resume"}), "countdown": ("heated", {"prime", "resume"})}
        for wait, (stage, pressable) in waits.items():
            with self.subTest(wait=wait):
                self.setUp()
                self.start(slow=True)
                if wait != "warming":
                    self.warm("extruder", 150.)
                    self.tick()
                if wait in ("heated", "countdown"):
                    self.heat_up()
                    self.tick()
                if wait == "countdown":
                    self.tick(16.)
                self.assertEqual(self.r["stage"], wait)
                targets = [self.printer.objects[name].target for name in ("extruder", "heater_bed")]
                moves = len(self.printer.toolhead.moves)
                self.send("CANCEL")
                self.tick(60.)
                self.assertEqual((self.r["mode"], self.r["stage"], self.r["countdown"]), ("guided", stage, None))
                self.assertEqual(self.pressable(), pressable)
                self.assertEqual(len(self.printer.toolhead.moves), moves)
                self.assertEqual([self.printer.objects[name].target for name in ("extruder", "heater_bed")], targets)
                self.refused("nothing to cancel", "CANCEL")

    def test_guided_buttons_wait_for_auto_pilot(self):
        self.start(slow=True)
        self.warm("extruder", 150.)
        self.tick()
        for name in ("HEAT", "RESUME", "PRIME", "LIFT", "RECOVER"):
            self.refused("Auto pilot is running", name)

    def test_nothing_can_be_pressed_during_a_movement(self):
        p = self.offered()
        toolhead, move, seen = self.printer.toolhead, self.printer.toolhead.move, []

        def moving(position, speed):
            seen.append(self.r["stage"])
            self.assertEqual((self.r["mode"], self.pressable()), ("auto", set()))
            self.assertTrue(p.get_status(0)["busy"])
            self.refused("still working", "CANCEL")
            move(position, speed)
        toolhead.move = moving
        self.send("RECOVER", MODE="AUTO", CONFIRM=1)
        self.tick(60.)
        self.assertEqual(seen, ["lifting", "parking"] + ["returning"] * 3)
        self.assertEqual((self.r["mode"], self.r["stage"], self.pressable()), ("auto", "resumed", set()))

    def test_cancel_and_discard_win_until_the_movement_has_started(self):
        """The timer waits for the G-code lock while the command that holds it runs."""
        for wait, first, command, stage in (
                ("countdown", "RECOVER", "CANCEL", "heated"), ("countdown", "RECOVER", "DISCARD", None),
                ("heated", "RESUME", "CANCEL", "heated"), ("warming", "RECOVER", "CANCEL", "ready"),
                ("warming", "RECOVER", "DISCARD", None)):
            with self.subTest(wait=wait, first=first, command=command):
                self.setUp()
                self.offered(slow=wait == "warming")
                if first == "RESUME":
                    self.lift()
                    self.run_recovery("HEAT")
                    self.send("RESUME")
                else:
                    self.send("RECOVER", MODE="AUTO", CONFIRM=1)
                    while self.r["stage"] != wait:
                        self.tick()
                self.warm("extruder", 210.)
                moves = len(self.printer.toolhead.moves)
                mutex, pressed = self.printer.gcode.mutex, []
                mutex.locked = True

                def press():
                    self.assertIn(self.r["stage"], ("lifting", "returning"))
                    self.assertEqual((self.pressable(), self.phoenix.get_status(0)["busy"]), ({"cancel"}, False))
                    pressed.append(command)
                    self.send(command, CONFIRM=1)
                mutex.on_wait = press
                self.tick(30.)
                self.assertEqual(pressed, [command])
                self.assertEqual(len(self.printer.toolhead.moves), moves)
                self.assertEqual(self.r and self.r["stage"], stage)
                self.assertFalse(self.printer.sd.active)

    def test_switching_from_guided_before_the_lift(self):
        self.offered()
        self.send("RECOVER", MODE="GUIDED")
        self.send("RECOVER", MODE="AUTO", CONFIRM=1)
        self.tick(60.)
        self.assertEqual(self.phoenix.phase, "recording")

    def test_not_offered_with_a_position_warning(self):
        self.config.values["home_xy"] = False
        self.offered()
        self.boot()
        self.assertEqual(self.codes(), ["xy_not_homed"])
        self.assertTrue(self.r["warnings"][0]["position"])
        self.assertFalse(self.r["autopilot_available"])
        self.assertIn("X and Y are not homed", self.r["autopilot_reason"])
        self.assertEqual(self.r["autopilot_reason_code"], "xy_not_homed")
        self.refused("Auto pilot is not available", "RECOVER", MODE="AUTO", CONFIRM=1)
        self.lift()
        self.run_recovery("HEAT", "RESUME")
        self.assertEqual(self.phoenix.phase, "recording")
        self.assertNotIn("G28 X Y", self.printer.gcode.commands)

    def test_homing_that_turns_out_impossible_after_the_lift_ends_in_guided(self):
        p = self.offered()
        choose = p.homing.choose
        p.homing.choose = lambda lifted: (None, "no") if self.printer.toolhead.moves else choose(lifted)
        self.send("RECOVER", MODE="AUTO", CONFIRM=1)
        self.tick(60.)
        self.assertEqual((self.r["mode"], self.r["stage"], self.codes()), ("guided", "parked", ["xy_not_homed"]))


class WaitTests(RecoveryCase):
    """What ends a wait, besides reaching its goal or being cancelled."""

    def heating(self):
        p = self.offered(slow=True)
        self.warm("extruder", 150.)
        self.lift()
        self.send("HEAT")
        self.tick()
        self.assertEqual(self.r["stage"], "heating")
        return p

    def test_discard_ends_every_wait_first(self):
        for wait in ("warming", "heating"):
            with self.subTest(wait=wait):
                self.setUp()
                if wait == "heating":
                    p = self.heating()
                else:
                    p = self.offered(slow=True)
                    self.send("RECOVER", MODE="AUTO", CONFIRM=1)
                moves = len(self.printer.toolhead.moves)
                self.refused("CONFIRM=1", "DISCARD")
                # The wait must not end in a movement while the disk still works.
                self.printer.reactor.on_wait = lambda: (
                    self.warm("extruder", 210.), self.warm("heater_bed", 60.), self.tick())
                self.send("DISCARD", CONFIRM=1)
                self.printer.reactor.on_wait = None
                self.tick(60.)
                self.assertEqual((p.phase, self.r), ("idle", None))
                self.assertEqual(len(self.printer.toolhead.moves), moves)
                self.assertEqual(Journal(self.root / "state").load()["phase"], "discarded")

    def test_discard_is_refused_during_movement(self):
        self.offered()
        move = self.printer.toolhead.move

        def moving(position, speed):
            self.refused("still working", "DISCARD", CONFIRM=1)
            move(position, speed)
        self.printer.toolhead.move = moving
        self.lift()

    def test_lowered_target_stops_the_wait_with_a_message(self):
        self.heating()
        self.printer.objects["heater_bed"].target = 0.
        self.tick()
        self.assertEqual(self.r["stage"], "parked")
        self.assertIn("target of heater_bed was lowered", self.phoenix.get_status(0)["error"])
        self.assertEqual(self.pressable(), {"heat"})

    def test_heater_switched_off_in_the_countdown_does_not_print_cold(self):
        self.offered()
        self.send("RECOVER", MODE="AUTO", CONFIRM=1)
        self.tick(17.)
        self.assertEqual(self.r["stage"], "countdown")
        self.printer.objects["extruder"].target = 0.
        self.tick(30.)
        self.assertEqual((self.r["mode"], self.r["stage"], self.r["heated"]), ("guided", "parked", False))
        self.assertFalse(self.printer.sd.active)

    def test_chamber_that_never_gets_warm_is_not_waited_for_forever(self):
        self.heating()
        self.warm("heater_bed", 60.)
        self.tick(599.)
        self.assertEqual(self.r["stage"], "heating")
        self.tick(1.)
        self.assertEqual(self.r["temps"]["nozzle"]["target"], 210.)
        self.assertEqual(self.codes(), ["heater_slow"])
        self.warm("extruder", 210.)
        self.tick()
        self.assertEqual(self.r["stage"], "heated")
        # It is not waited for a second time either.
        self.warm("extruder", 200.)
        self.run_recovery("RESUME")
        self.warm("extruder", 210.)
        self.tick()
        self.assertEqual(self.phoenix.phase, "recording")

    def test_bed_is_waited_for_without_a_limit(self):
        self.heating()
        self.warm("heater_generic chamber", 45.)
        self.tick(1800.)
        self.assertEqual(self.r["stage"], "heating")

    def test_target_out_of_range_keeps_the_recovery(self):
        self.offered()
        self.lift()
        heaters = self.printer.objects["heaters"]
        heaters.set_temperature = lambda name, value: (_ for _ in ()).throw(ValueError("out of range"))
        self.refused("out of range", "HEAT")
        self.assertEqual((self.r["stage"], self.pressable()), ("parked", {"heat"}))

    def test_print_started_meanwhile_stops_the_wait(self):
        p = self.offered()
        self.send("RECOVER", MODE="AUTO", CONFIRM=1)
        self.tick(10.)
        moves = len(self.printer.toolhead.moves)
        self.printer.sd.active = True
        self.tick(60.)
        self.assertEqual(len(self.printer.toolhead.moves), moves)
        self.assertEqual((self.r["blocker"]["code"], p.phase, self.pressable()), ("print_running", "blocked", set()))
        self.printer.sd.active = False
        self.assertEqual((self.r["blocker"], self.r["stage"], self.r["mode"]), (None, "heated", "guided"))

    def test_shutdown_freezes_and_a_restart_offers_again(self):
        self.heating()
        self.phoenix._shutdown()
        for name, value in (("heater_bed", 60.), ("heater_generic chamber", 45.), ("extruder", 210.)):
            self.warm(name, value)
        moves = len(self.printer.toolhead.moves)
        self.tick(60.)
        self.assertEqual(len(self.printer.toolhead.moves), moves)
        self.boot()
        self.assertEqual((self.phoenix.phase, self.r["stage"]), ("detected", "offer"))

    def test_idle_timeout_is_extended_while_recovering(self):
        for end in ("resume", "discard", "motors off", "new print"):
            with self.subTest(end=end):
                self.setUp()
                idle = self.printer.objects["idle_timeout"] = SimpleNamespace(idle_timeout=600.)
                self.offered()
                self.assertEqual(idle.idle_timeout, 600.)
                self.lift()
                self.assertEqual(idle.idle_timeout, 3600.)
                if end == "resume":
                    self.run_recovery("HEAT", "RESUME")
                elif end == "discard":
                    self.send("DISCARD", CONFIRM=1)
                elif end == "motors off":
                    self.phoenix._motor_off()
                else:
                    self.printer.sd.from_sd = True
                    self.phoenix.cmd_START(Command())
                self.assertEqual(idle.idle_timeout, 600.)

    def test_disabled_idle_timeout_stays_disabled(self):
        # Kalico accepts timeout: 0 to disable the idle timeout.
        idle = self.printer.objects["idle_timeout"] = SimpleNamespace(idle_timeout=0.)
        self.offered()
        self.lift()
        self.assertEqual(idle.idle_timeout, 0.)


class HardStopTests(RecoveryCase):
    def blocked(self, code, p=None):
        p = p or self.offered()
        status = p.get_status(0)
        self.assertEqual((status["phase"], status["recovery"]["blocker"]["code"]), ("blocked", code))
        self.assertEqual(status["error"], status["recovery"]["blocker"]["text"])
        self.assertFalse(status["recovery"]["autopilot_available"])
        self.assertEqual(status["recovery"]["autopilot_reason_code"], "blocked")
        self.assertEqual(self.pressable(), set())
        for name, params in (("RECOVER", {}), ("CHECK", {"ITEM": "path_clear", "VALUE": 1}),
                             ("LIFT", {}), ("HEAT", {}), ("RESUME", {})):
            with self.assertRaises(ValueError):
                self.send(name, **params)

    def test_no_checkpoint(self):
        p = self.printing()
        p.job["checkpoints"] = []
        self.printer.stats["state"] = "error"
        p._sample(100.)
        self.printer.sd.active = False
        p._sample(100.5)
        self.blocked("no_checkpoint", p)
        # The next print replaces it, a restart does not lose the reason.
        self.blocked("no_checkpoint", self.boot())
        self.printer.sd.from_sd = True
        self.phoenix.cmd_START(Command())
        self.assertEqual(self.phoenix.phase, "recording")

    def test_file_that_comes_back_lifts_the_stop(self):
        path = self.printer.sd.path
        original = path.read_bytes()
        p = self.offered()
        for data, code in ((None, "file_missing"), (original.replace(b"X100", b"X900"), "file_changed")):
            with self.subTest(code=code):
                path.unlink()
                if data:
                    path.write_bytes(data)
                    # Written within one clock tick of the original, a file of the same
                    # size can keep the time and the inode; an edit by hand never does.
                    later = path.stat().st_mtime_ns + 10**9
                    os.utime(path, ns=(later, later))
                p.recovery.inspect()
                self.blocked(code, p)
                path.write_bytes(original)
                self.tick(9.)
                self.assertEqual(p.phase, "blocked")
                self.tick(2.)
                self.assertEqual((p.phase, self.r["stage"]), ("detected", "offer"))
        self.assertEqual(self.printer.toolhead.moves, [])

    def test_unchanged_file_is_read_only_once(self):
        p = self.printing()
        with patch.object(core.hashlib, "sha256", wraps=core.hashlib.sha256) as sha:
            def whole_file_hashes():
                return sum(not call.args for call in sha.call_args_list)
            self.printer.restart()
            core._file_sha256.cache_clear()
            p._offer_recovery("unclean_shutdown")
            p.recovery.inspect()
            self.assertEqual(whole_file_hashes(), 1)
            self.lift()
            self.run_recovery("HEAT", "RESUME")
            self.assertEqual((p.phase, whole_file_hashes()), ("recording", 1))

    def test_changed_file_is_read_once_and_then_only_looked_at(self):
        p = self.offered()
        original = self.printer.sd.path.read_bytes()
        self.printer.sd.path.write_bytes(original.replace(b"X100", b"X900"))
        with patch.object(core.hashlib, "sha256", wraps=core.hashlib.sha256) as sha:
            p.recovery.inspect()
            self.tick(60.)
            self.blocked("file_changed", p)
            self.assertEqual(sum(not call.args for call in sha.call_args_list), 1)

    def test_slow_inspection_does_not_clear_a_broken_z(self):
        for code in ("z_changed", "z_homing"):
            with self.subTest(code=code):
                self.setUp()
                p = self.offered()
                self.printer.reactor.on_wait = lambda: p.recovery._block(HardStop(code, "Z is lost."))
                p.recovery.inspect()
                self.printer.reactor.on_wait = None
                self.blocked(code, p)

    def test_file_replaced_while_parked_never_reaches_the_print(self):
        p = self.offered()
        self.lift()
        self.run_recovery("HEAT")
        moves = len(self.printer.toolhead.moves)
        original = self.printer.sd.path.read_bytes()
        self.printer.sd.path.write_bytes(b"G1 X999\n")
        self.run_recovery("RESUME")
        self.blocked("file_changed", p)
        self.assertEqual(len(self.printer.toolhead.moves), moves)
        self.printer.sd.path.write_bytes(original)
        self.tick(11.)
        self.assertEqual((self.r["blocker"], self.pressable()), (None, {"prime", "resume"}))

    def test_unsupported_printer(self):
        self.saved_job()
        self.printer.settings["dual_carriage"] = {}
        self.boot()
        self.blocked("unsupported_printer", self.phoenix)

    def test_target_outside_the_travel_and_damaged_record(self):
        p = self.offered()
        p.job["checkpoints"][-1]["machine_position"][0] = 251.
        p.recovery.inspect()
        self.blocked("out_of_range", p)
        p.job["checkpoints"][-1]["machine_position"][0] = float("nan")
        p.recovery.inspect()
        self.blocked("record_invalid", p)

    def test_broken_z_coordinate_stays_a_stop_after_a_restart(self):
        def lowered():
            self.printer.toolhead.position[2] = 3.

        def unhomed():
            self.printer.toolhead.homed_axes = "xy"

        def raised():  # Without stepper data nobody can tell a hop from a rewrite.
            self.printer.toolhead.position[2] += 5.

        def homes_z():
            try:
                self.printer.home([2])
            finally:
                self.phoenix._motor_off()  # What Klipper's G28 does after an error.
        for homing, code, text in ((lowered, "z_changed", "changed Z"), (unhomed, "z_changed", "cleared"),
                                   (raised, "z_changed", "changed Z"), (homes_z, "z_homing", "not allowed")):
            with self.subTest(homing=homing.__name__):
                self.setUp()
                p = self.offered()
                self.printer.gcode.on_command = lambda line: homing() if line == "G28 X Y" else None
                self.send("CHECK", ITEM="part_attached", VALUE=1)
                self.send("CHECK", ITEM="path_clear", VALUE=1)
                self.run_recovery("LIFT")
                self.assertIn(text, self.r["blocker"]["text"])
                self.blocked(code, p)
                self.tick(30.)
                self.boot()
                self.tick(30.)
                self.blocked(code, self.phoenix)
                self.send("DISCARD", CONFIRM=1)
                self.assertEqual(self.phoenix.phase, "idle")

    def z_stepper(self):
        """Commanded Z travel; a rewritten coordinate moves only the offset."""
        toolhead = self.printer.toolhead
        stepper = SimpleNamespace(offset=0., get_name=lambda: "stepper_z", get_step_dist=lambda: .0025)
        stepper.get_mcu_position = lambda: round((toolhead.position[2] + stepper.offset) / .0025)
        toolhead.kinematics.get_steppers = lambda: [stepper]

        def rewrite(z):
            toolhead.position[2] += z
            stepper.offset -= z
        return rewrite

    def test_z_rewritten_while_parked_is_found_before_the_return(self):
        rewrite = self.z_stepper()
        p = self.offered()
        self.lift()
        self.run_recovery("HEAT")
        rewrite(4.)
        moves = len(self.printer.toolhead.moves)
        self.run_recovery("RESUME")
        self.blocked("z_changed", p)
        self.assertEqual(len(self.printer.toolhead.moves), moves)

    def test_homing_routine_that_goes_down_is_stopped_before_it_moves(self):
        p = self.offered()
        self.printer.settings.update({"stepper_x": {"endstop_pin": "^PE5"}, "stepper_y": {"endstop_pin": "^PJ1"}})
        direct = []
        self.printer.objects["homing"] = SimpleNamespace(cmd_G28=lambda gcmd: direct.append(gcmd.params))
        self.printer.gcode.on_command = lambda line: line == "G28 X Y" and self.printer.toolhead.move(
            [0., 0., 25.5, 0.], 10.)
        self.send("CHECK", ITEM="part_attached", VALUE=1)
        self.send("CHECK", ITEM="path_clear", VALUE=1)
        self.run_recovery("LIFT")
        self.assertEqual(self.positions(), [[130., 100., 25.6]])
        self.assertIn("tried to lower the nozzle", p.get_status(0)["error"])
        self.assertEqual((self.r["stage"], self.r["blocker"]), ("offer", None))
        # The next attempt goes past that routine.
        self.tick(1.)
        self.lift()
        self.assertEqual(direct, [{"X": "0", "Y": "0"}])
        # The guard ends with the homing: the way back to the print goes down.
        self.run_recovery("HEAT", "RESUME")
        self.assertEqual(self.positions()[-1], [130., 100., 20.6])

    def test_z_hop_of_the_homing_routine_is_kept(self):
        self.z_stepper()
        self.offered()

        def hop(line):
            if line == "G28 X Y":
                self.printer.toolhead.position[:3] = [0., 0., 35.6]
        self.printer.gcode.on_command = hop
        self.lift()
        self.assertEqual(self.positions()[-1], [10., 10., 35.6])
        self.run_recovery("HEAT", "RESUME")
        self.assertEqual(self.positions()[-2:], [[130., 100., 35.6], [130., 100., 20.6]])


class WarningTests(RecoveryCase):
    """Each of these used to refuse the recovery or could have."""

    def recovers_with(self, *codes):
        self.assertEqual(self.codes(), list(codes))
        self.assertTrue(self.r["autopilot_available"])
        self.lift()
        self.run_recovery("HEAT", "RESUME")
        self.assertEqual(self.phoenix.phase, "recording")

    def test_changed_settings_are_named(self):
        self.saved_job()
        self.printer.settings.update({"gcode_macro PRINT_START": {"gcode": "G28"}, "servo aux": {},
                                      "extruder": {"pid_kp": 23}, "stepper_x": {"rotation_distance": 41.}})
        self.printer.settings["printer"]["kinematics"] = "cartesian"
        self.boot()
        self.assertEqual(self.r["warnings"][0]["text"], "Changed since the saved print: [printer], [stepper_x].")
        self.recovers_with("config_changed")

    def test_unrelated_settings_are_not_mentioned(self):
        self.saved_job()
        self.printer.settings.update({"gcode_macro PRINT_START": {"gcode": "G28"}, "servo aux": {},
                                      "extruder": {"pid_kp": 23}, "stepper_z": {"position_endstop": .4}})
        self.boot()
        self.recovers_with()

    def test_old_record_without_settings(self):
        p = self.offered()
        del p.job["motion_config"]
        p.recovery.inspect()
        self.assertFalse(p.get_status(0)["config_review_needed"])
        self.recovers_with("config_changed")

    def test_unknown_gcode_state_keys_are_left_out(self):
        p = self.offered()
        p.job["checkpoints"][-1]["gcode_state"].update(speed=77., future=1)
        p.recovery.inspect()
        self.recovers_with("state_partial")
        self.assertEqual(self.printer.move.restored, dict(snapshot()["gcode_state"], speed=77.,
                                                          last_position=[130., 100., 20.6, 50.]))

    def test_removed_accessories_are_skipped(self):
        p = self.offered()
        del self.printer.objects["heater_generic chamber"]
        p.job["checkpoints"][-1]["fans"]["fan_generic case"] = .3
        p.recovery.inspect()
        self.assertIn("heater_generic chamber, fan_generic case", self.r["warnings"][0]["text"])
        self.recovers_with("accessory_missing")
        self.assertFalse(any("case" in line for line in self.printer.gcode.commands))

    def test_fan_that_fails_is_skipped(self):
        self.offered()
        self.printer.gcode.fails_on = "M106"
        self.recovers_with()
        self.assertEqual(self.codes(), ["accessory_missing"])

    def test_objects_that_cannot_be_excluded_again(self):
        p = self.offered()
        p.job["excluded_latest"] = ["PART_B"]
        p.recovery.inspect()
        self.assertIn("PART_B", self.r["warnings"][0]["text"])
        self.recovers_with("exclusion_skipped")

    def test_failing_exclusion_and_definition_do_not_stop_the_resume(self):
        self.printer.objects["exclude_object"] = SimpleNamespace(get_status=lambda t: {})
        p = self.offered()
        p.job["objects"] = [{"name": "PART_A"}]
        p.job["excluded_latest"] = ["PART_B"]
        p.recovery.inspect()
        self.printer.gcode.fails_on = "EXCLUDE_OBJECT"
        self.recovers_with()
        self.assertEqual(self.codes(), ["exclusion_skipped"])
        self.assertIn("EXCLUDE_OBJECT_DEFINE NAME=PART_A", self.printer.gcode.commands)

    def test_warnings_of_the_recording_are_shown(self):
        p = self.offered()
        p.job["checkpoints"][-1]["warnings"] = list(recovery.RECORDED_WARNINGS)
        p.recovery.inspect()
        self.recovers_with(*recovery.RECORDED_WARNINGS)

    def test_little_room_above_the_print(self):
        p = self.offered()
        for point in p.job["checkpoints"]:
            point["machine_position"][2] = 247.
        p.recovery.inspect()
        self.recovers_with("clearance_reduced")

    def test_failing_disk_does_not_stop_the_recovery(self):
        self.offered()
        with patch.object(core.os, "fsync", side_effect=OSError("disk full")), self.assertLogs(level="ERROR"):
            self.lift()
            self.assertEqual(self.codes(), ["storage_failed"])
            # The record on disk still has the nozzle on the print: the safe mistake.
            self.assertNotIn("paused_position", Journal(self.root / "state").load())
            self.run_recovery("HEAT", "RESUME")
            self.assertEqual(self.phoenix.phase, "recording")

    def test_disk_that_fails_after_the_lift_was_saved_stops_the_way_down(self):
        self.offered()
        self.lift()
        self.run_recovery("HEAT")
        moves = len(self.printer.toolhead.moves)
        with patch.object(core.os, "fsync", side_effect=OSError("disk full")), self.assertLogs(level="ERROR"):
            self.run_recovery("RESUME")
        self.assertEqual(len(self.printer.toolhead.moves), moves)
        self.assertIn("disk full", self.phoenix.get_status(0)["error"])
        self.run_recovery("RESUME")
        self.assertEqual(self.phoenix.phase, "recording")


class RestartTests(RecoveryCase):
    """Klipper restarts, or the motors go off, somewhere in the recovery."""

    def cut_at(self, stage, move=None):
        """Klipper dies right after a stage is saved, or during the next movement."""
        class PowerCut(BaseException):
            pass
        save, moves = self.phoenix.recovery._save_stage, []

        def saved(name, position=None):
            save(name, position)
            if name == stage:
                raise PowerCut
        with patch.object(self.phoenix.recovery, "_save_stage", saved), self.assertRaises(PowerCut):
            self.lift()
            self.run_recovery("HEAT", "RESUME")
        self.printer.toolhead.moves.clear()
        self.printer.toolhead.set_positions.clear()
        return self.boot(), moves

    def test_every_saved_stage_is_offered_again_and_completes(self):
        cases = {"lifting": ([130., 100., 20.6], ["lift_interrupted"]),
                 "lifted": ([130., 100., 25.6], ["z_unheld"]),
                 "homed": ([130., 100., 25.6], ["z_unheld"]),
                 "parked": ([10., 10., 25.6], ["z_unheld"]),
                 "returning": ([130., 100., 20.6], ["lift_interrupted"])}
        for stage, (assumed, codes) in cases.items():
            with self.subTest(stage=stage):
                self.setUp()
                self.offered()
                p, _ = self.cut_at(stage)
                self.assertEqual((p.phase, self.r["stage"], self.codes()), ("detected", "offer", codes))
                self.assertEqual(p.get_status(0)["assumed_position"], assumed)
                self.assertFalse(self.r["autopilot_available"])
                self.assertEqual(self.r["mode"], None)
                self.lift()
                self.assertEqual(self.printer.toolhead.set_positions[0][:3], assumed)
                self.run_recovery("HEAT", "RESUME")
                self.assertEqual(p.phase, "recording")
                self.assertEqual(self.positions()[-1], [130., 100., 20.6])
                # Nothing of the interrupted recovery is left for the next one.
                self.boot()
                self.assertEqual((self.codes(), self.phoenix.job["recovery"]), ([], None))

    def test_shutdown_in_a_movement_never_records_a_height_that_was_not_reached(self):
        below = [130., 100., 20.6]
        cases = {"lifting": (below, ["lift_interrupted"]),
                 "parking": ([130., 100., 25.6], ["z_unheld"]), "returning": (below, ["lift_interrupted"])}
        for stage, (assumed, codes) in cases.items():
            with self.subTest(stage=stage):
                self.setUp()
                self.offered()
                if stage == "returning":
                    self.lift()
                    self.run_recovery("HEAT")
                    self.shut_down_during(stage)
                    self.send("RESUME")
                else:
                    self.shut_down_during(stage)
                    self.send("RECOVER", MODE="AUTO", CONFIRM=1)
                moves = len(self.printer.toolhead.moves)
                self.tick(60.)
                self.assertTrue(self.phoenix.shutdown_seen)
                self.assertEqual(len(self.printer.toolhead.moves), moves + (2 if stage == "parking" else 1))
                self.assertFalse(self.printer.sd.active)
                self.boot()
                self.assertEqual((self.phoenix.get_status(0)["assumed_position"], self.codes()), (assumed, codes))

    def test_shutdown_while_the_timer_waits_for_the_lock_moves_nothing(self):
        self.offered()
        mutex = self.printer.gcode.mutex
        mutex.locked, mutex.on_wait = True, self.phoenix._shutdown
        self.send("RECOVER", MODE="AUTO", CONFIRM=1)
        self.tick(60.)
        self.assertEqual((self.printer.toolhead.moves, self.printer.toolhead.set_positions), ([], []))

    def test_shutdown_while_the_stage_is_saved_moves_no_further(self):
        self.offered()
        self.printer.reactor.on_wait = lambda: (
            self.phoenix.recovery.stage == "homing" and self.phoenix._shutdown())
        self.send("RECOVER", MODE="AUTO", CONFIRM=1)
        self.tick(60.)
        self.assertEqual(len(self.printer.toolhead.moves), 1)
        self.printer.reactor.on_wait = None
        self.boot()
        self.assertEqual(self.phoenix.get_status(0)["assumed_position"], [130., 100., 25.6])

    def test_head_position_is_noted_only_at_rest_and_never_after_a_shutdown(self):
        self.offered()
        self.lift()
        toolhead = self.printer.toolhead
        toolhead.position[:3], toolhead.queued_motion = [50., 60., 90.], 3.
        self.tick(1.)
        self.assertEqual(self.phoenix.job["paused_position"][:3], [10., 10., 25.6])
        toolhead.queued_motion = 0.
        self.tick(1.)
        self.assertEqual(self.phoenix.job["paused_position"][:3], [50., 60., 90.])
        self.phoenix._shutdown()
        toolhead.position[2] = 120.
        self.tick(1.)
        self.phoenix._motor_off()
        self.assertEqual(self.boot().get_status(0)["assumed_position"], [50., 60., 90.])

    def test_paused_head_is_noted_only_at_rest(self):
        p = self.printing()
        self.printer.stats["state"] = "paused"
        toolhead = self.printer.toolhead
        toolhead.position, toolhead.queued_motion = [240., 240., 40.6, 50.], 2.
        p._sample(100.)
        self.assertIsNone(p.job.get("paused_position"))
        toolhead.queued_motion = 0.
        p._sample(100.5)
        self.assertEqual(p.job["paused_position"], [240., 240., 40.6, 50.])

    def test_sample_during_a_discard_does_not_bring_the_print_back(self):
        p = self.offered()
        self.lift()

        def sampled():
            self.printer.toolhead.position[0] += 1.  # Something new to save.
            p._sample(200.)
        self.printer.reactor.on_wait = sampled
        self.send("DISCARD", CONFIRM=1)
        self.printer.reactor.on_wait = None
        p.writer.drain()
        self.assertEqual(Journal(self.root / "state").load()["phase"], "discarded")

    def test_discard_during_an_inspection_ends_it(self):
        p = self.offered()
        self.printer.toolhead.homed_axes = "xyz"
        p.recovery.inspect_soon()

        def discarded():
            self.printer.reactor.on_wait = None
            self.send("DISCARD", CONFIRM=1)
        self.printer.reactor.on_wait = discarded
        with self.assertNoErrors():
            p._sample(200.)
        p.writer.drain()
        self.assertEqual(Journal(self.root / "state").load()["phase"], "discarded")

    @contextlib.contextmanager
    def assertNoErrors(self):
        with self.assertRaises(AssertionError), self.assertLogs(level="ERROR"):
            yield

    def test_unknown_xy_is_a_warning_when_it_cannot_be_homed(self):
        self.config.values["home_xy"] = False
        self.offered()
        self.boot()
        self.cut_at("lifted")
        self.assertEqual(self.codes(), ["xy_not_homed", "xy_uncertain", "z_unheld"])
        self.setUp()
        self.config.values["home_xy"] = False
        self.offered()
        self.boot()
        self.cut_at("parked")
        self.assertEqual(self.codes(), ["xy_not_homed", "z_unheld"])

    def test_restart_after_a_jog_starts_from_where_the_head_was_left(self):
        self.offered()
        self.lift()
        self.printer.toolhead.position[:3] = [50., 60., 22.]
        self.tick(1.)
        p = self.boot()
        self.assertEqual(p.get_status(0)["assumed_position"], [50., 60., 22.])

    def test_motors_off_while_parked_offers_again(self):
        self.offered()
        self.lift()
        self.printer.toolhead.homed_axes = ""
        self.phoenix._motor_off()
        self.tick(1.)
        status = self.phoenix.get_status(0)
        self.assertEqual((status["phase"], self.r["stage"], self.codes()), ("detected", "offer", ["z_unheld"]))
        self.assertIn("motors were switched off", status["error"])
        self.lift()
        self.assertEqual(self.printer.toolhead.set_positions[-1][:3], [10., 10., 25.6])

    def test_motors_off_before_the_lift_changes_nothing(self):
        self.offered(slow=True)
        self.send("RECOVER", MODE="AUTO", CONFIRM=1)
        self.phoenix._motor_off()
        self.assertEqual((self.r["mode"], self.r["stage"]), ("auto", "warming"))

    def test_homing_that_fails_can_be_tried_again(self):
        self.offered()

        def no_trigger(line):
            if line == "G28 X Y":
                self.printer.toolhead.homed_axes = ""
                self.phoenix._motor_off()
                raise ValueError("No trigger on x after full movement")
        self.printer.gcode.on_command = no_trigger
        self.send("RECOVER", MODE="AUTO", CONFIRM=1)
        self.tick(60.)
        self.assertEqual((self.r["stage"], self.r["blocker"]), ("offer", None))
        self.assertIn("No trigger on x", self.phoenix.get_status(0)["error"])
        self.printer.gcode.on_command = None
        self.lift()

    def test_z_homing_by_the_user_is_stopped_without_ending_the_recovery(self):
        self.offered()
        self.printer.home([2])  # Before the lift: allowed.
        self.lift()
        with self.assertRaisesRegex(ValueError, "Z homing is not allowed"):
            self.printer.home([2])
        self.assertIsNone(self.r["blocker"])

    def test_g28_with_z_is_refused_before_klipper_acts_on_it(self):
        self.offered()
        self.lift()
        g28, homed = self.printer.gcode.handlers["G28"], self.printer.toolhead.kinematics.home
        self.assertIsNotNone(homed)
        real = []
        for params in ({}, {"Z": "0"}, {"X": "0", "Z": "0"}):
            with self.assertRaisesRegex(CommandError, "Z homing is not allowed"):
                g28(Command(**params))
        self.phoenix._homing_begin = real.append  # Only X and Y: Klipper may go on.
        g28(Command(X="0"))
        self.assertEqual((real, self.r["stage"], self.r["blocker"]), ([[0]], "parked", None))

    def test_probing_during_the_recovery_is_refused_before_it_moves(self):
        def probe(stepper):
            endstop = SimpleNamespace(get_steppers=lambda: [SimpleNamespace(get_name=lambda: stepper)])
            self.phoenix._homing_move_begin(SimpleNamespace(get_mcu_endstops=lambda: [endstop]))
        self.offered()
        probe("stepper_z")  # Before the lift: allowed, like Z homing.
        self.lift()
        probe("stepper_x")
        for stepper in ("stepper_z", "stepper_z1"):
            with self.assertRaisesRegex(CommandError, "not allowed"):
                probe(stepper)
        self.assertIsNone(self.r["blocker"])

    def test_error_after_the_way_down_lifts_the_nozzle_off_the_part(self):
        p = self.offered()
        self.lift()
        self.run_recovery("HEAT")
        with patch.object(self.printer.sd, "_load_file", side_effect=ValueError("Unable to open file")):
            self.run_recovery("RESUME")
        self.assertEqual(self.positions()[-1], [130., 100., 25.6])
        self.assertEqual((self.r["stage"], self.r["mode"]), ("heated", "guided"))
        self.assertIn("Unable to open file", p.get_status(0)["error"])
        self.run_recovery("RESUME")
        self.assertEqual(p.phase, "recording")

    def test_paused_print_starts_from_the_paused_head_position(self):
        p = self.printing()
        self.printer.stats["state"] = "paused"
        self.printer.sd.active = False
        self.printer.toolhead.position = [240., 240., 40.6, 50.]
        p._sample(100.)
        p = self.boot()
        self.assertEqual(p._analysis()["position_source"]["z"], "paused")
        self.assertEqual(self.codes(), ["z_unheld"])
        self.lift()
        self.assertEqual(p.recovery.plan["assumed"], [240., 240., 40.6])
        self.assertEqual(self.positions()[0], [240., 240., 45.6])

    def test_axes_that_are_still_homed_use_their_real_position(self):
        p = self.offered()
        self.printer.toolhead.homed_axes = "xy"
        self.printer.toolhead.position = [5., 6., 0., 0.]
        self.assertEqual(p.get_status(0)["assumed_position"], [5., 6., 20.6])
        self.assertEqual(p._analysis()["position_source"], {"x": "live", "y": "live", "z": "recorded"})

    def left_by_04(self, fence):
        p = self.saved_job()
        if fence:
            p.journal.fence.write_text("{}")
        else:
            p.journal.save(dict(p.job, phase="blocked", error="Motors were disabled"))
        self.boot()

    def test_records_of_04_without_homing_are_refused(self):
        """0.4.x may have parked the head: X and Y of the last checkpoint are not where it is."""
        for fence in (False, True):
            with self.subTest(fence=fence):
                self.setUp()
                self.config.values["home_xy"] = False
                self.left_by_04(fence)
                self.assertEqual((self.phoenix.phase, self.r["blocker"]), (
                    "blocked", {"code": "position_lost", "text": recovery.POSITION_LOST}))
                self.refused("position is unknown", "LIFT")
                self.boot()
                self.assertEqual(self.r["blocker"]["code"], "position_lost")
                # Homing that is allowed again brings the recovery back.
                self.config.values["home_xy"] = True
                self.boot()
                self.assertEqual((self.phoenix.phase, self.codes()), ("detected", ["lift_interrupted"]))
                self.assertEqual(self.printer.toolhead.moves, [])

    def test_lost_xy_is_remembered_until_they_are_homed(self):
        self.left_by_04(True)
        choose = self.phoenix.homing.choose
        # Homing turns out impossible after the lift: no sideways move either.
        self.phoenix.homing.choose = lambda lifted: (
            (None, "no") if self.printer.toolhead.moves else choose(lifted))
        self.send("CHECK", ITEM="part_attached", VALUE=1)
        self.send("CHECK", ITEM="path_clear", VALUE=1)
        self.run_recovery("LIFT")
        self.assertEqual((self.r["blocker"]["code"], self.positions()), ("position_lost", [[130., 100., 25.6]]))
        self.assertTrue(self.boot().job["xy_lost"])
        self.lift()
        self.assertFalse(self.phoenix.job["xy_lost"])
        self.config.values["home_xy"] = False
        self.boot()
        self.assertEqual(self.codes(), ["xy_not_homed", "z_unheld"])

    def test_records_that_04_left_blocked_are_offered(self):
        for fence in (False, True):
            with self.subTest(fence=fence):
                self.setUp()
                self.left_by_04(fence)
                self.assertEqual((self.phoenix.phase, self.codes()), ("detected", ["lift_interrupted"]))
                self.lift()
                self.run_recovery("HEAT", "RESUME")
                self.assertEqual(self.phoenix.phase, "recording")
                self.boot()
                self.assertEqual(self.codes(), [])


class ErrorPrintTests(RecoveryCase):
    """A print that stopped with an error while Klipper keeps running."""

    def failed(self):
        p = self.printing()
        self.printer.toolhead.position = [70., 80., 20.6, 1.]
        self.printer.sd.active = False
        self.printer.stats["state"] = "error"
        p._sample(100.)
        return p

    def test_recovers_from_the_real_head_position(self):
        p = self.failed()
        self.assertEqual((p.phase, p.reason), ("detected", "print_error"))
        self.assertEqual(p.get_status(0)["assumed_position"], [70., 80., 20.6])
        self.lift()
        self.run_recovery("HEAT", "RESUME")
        self.assertEqual(p.phase, "recording")

    def test_recovered_print_that_fails_again_is_offered_again(self):
        p = self.failed()
        self.lift()
        self.run_recovery("HEAT", "RESUME")
        self.printer.sd.active = False
        p._sample(200.)
        self.assertEqual((p.phase, self.r["stage"]), ("detected", "offer"))
        self.assertEqual(len(self.printer.reactor.timers), 2)

    def test_print_continued_with_m24_is_recorded_again(self):
        p = self.failed()
        self.printer.sd.active = True
        self.printer.stats["state"] = "printing"
        self.printer.sd.file_position = 26
        p._sample(101.)
        self.assertEqual((p.phase, p.recovery), ("recording", None))
        self.assertEqual(p.job["checkpoints"][-1]["offset"], 26)
        self.assertEqual(len(self.printer.reactor.timers), 1)


class RestoreTests(RecoveryCase):
    def test_skew_and_thermal_corrections_come_back_before_the_gcode_state(self):
        log = []
        skew = SimpleNamespace(_update_skew=lambda *factors: log.append(factors))
        thermal = SimpleNamespace(temp_coeff=.02, z_adjust_mm=0., last_z_adjust_mm=0.)
        p = self.offered()
        self.printer.objects.update(skew_correction=skew, z_thermal_adjust=thermal)
        p.job["checkpoints"][-1]["corrections"] = {
            "skew": {"xy": .01, "xz": 0., "yz": -.002},
            "thermal_z": {"adjust_enable": True, "temp_coeff": .01, "ref_temperature": 22.5, "z_adjust_mm": -.06}}
        self.printer.gcode.on_command = lambda line: log.append(
            (line.split()[0], thermal.temp_coeff, thermal.z_adjust_mm))
        self.lift()
        self.run_recovery("HEAT", "RESUME")
        # A homing macro moves in G-code coordinates: no correction may act there.
        self.assertIn(("G28", 0., 0.), log)
        self.assertEqual(thermal.temp_coeff, .02)
        self.assertLess(log.index((.01, 0., -.002)), log.index(("RESTORE_GCODE_STATE", .02, -.06)))
        self.assertIn("SET_Z_THERMAL_ADJUST ENABLE=1 TEMP_COEFF=0.010000000 REF_TEMP=22.500000",
                      self.printer.gcode.commands)
        self.assertEqual(thermal.last_z_adjust_mm, -.06)

    def test_every_named_thermal_section_of_kalico_comes_back(self):
        def thermal(**values):
            return SimpleNamespace(**dict({"adjust_enable": True, "temp_coeff": .01, "ref_temperature": 22.,
                                           "z_adjust_mm": .03}, **values))
        names = ["z_thermal_adjust frame", "z_thermal_adjust hot end"]
        frame, hot_end = thermal(), thermal(temp_coeff=-.002, z_adjust_mm=-.2)
        self.printer.objects.update(zip(names, (frame, hot_end)))
        p = self.offered()
        corrections, warnings = p._corrections()
        self.assertEqual((sorted(corrections["thermal_z"]), warnings), (names, ["thermal_z"]))
        p.job["checkpoints"][-1]["corrections"] = corrections
        during = []
        self.printer.gcode.on_command = lambda line: line == "G28 X Y" and during.extend(
            (obj.temp_coeff, obj.z_adjust_mm) for obj in (frame, hot_end))
        self.lift()
        self.assertEqual(during, [(0., 0.)] * 2)
        self.run_recovery("HEAT", "RESUME")
        self.assertEqual((frame.z_adjust_mm, hot_end.z_adjust_mm), (.03, -.2))
        for line in ("COMPONENT=frame ENABLE=1 TEMP_COEFF=0.010000000 REF_TEMP=22.000000",
                     "COMPONENT='hot end' ENABLE=1 TEMP_COEFF=-0.002000000 REF_TEMP=22.000000"):
            self.assertIn("SET_Z_THERMAL_ADJUST " + line, self.printer.gcode.commands)

    def test_records_with_fields_that_are_no_longer_written(self):
        p = self.offered()
        p.job["started_at"] = 1000.
        p.job["checkpoints"][-1].update(position_kind="commanded_not_measured", corrections={
            "bed_tilt": {"x": 0., "y": 0., "z": 0.}, "mesh_offset": {"x": 1., "y": 0., "fade": 0.}})
        p.journal.save(p.job)
        self.boot()
        self.assertEqual(self.codes(), [])
        self.lift()
        self.run_recovery("HEAT", "RESUME")
        self.assertEqual(self.phoenix.phase, "recording")

    def test_unknown_thermal_reference_switches_the_adjustment_off(self):
        thermal = SimpleNamespace(temp_coeff=.02, z_adjust_mm=.5)
        self.offered()
        self.printer.objects["z_thermal_adjust"] = thermal
        self.lift()
        self.run_recovery("HEAT", "RESUME")
        self.assertIn("SET_Z_THERMAL_ADJUST ENABLE=0 TEMP_COEFF=0", self.printer.gcode.commands)
        self.assertEqual(thermal.z_adjust_mm, 0.)

    def test_position_is_set_on_klipper_that_numbers_the_axes(self):
        p, axes = self.offered(), []
        toolhead = self.printer.toolhead
        toolhead.set_position = lambda newpos, homing_axes=(): axes.append((newpos, homing_axes))
        toolhead.position = [0., 0., 0., 7.]
        p.recovery._set_position([1., 2., 3.])
        self.assertEqual(axes, [([1., 2., 3., 7.], (0, 1, 2))])

    def test_process_settings_are_restored(self):
        self.offered()
        self.lift()
        self.run_recovery("HEAT", "RESUME")
        for line in ("SET_PRESSURE_ADVANCE ADVANCE=0.035000000 SMOOTH_TIME=0.040000000",
                     "SET_VELOCITY_LIMIT VELOCITY=200.000000000 ACCEL=3000.000000000", "M106 S102.000000"):
            self.assertIn(line, self.printer.gcode.commands)


class LegacyClientTests(RecoveryCase):
    CHECKS = ("bed_attached", "axes_unmoved", "plate_unmoved", "nozzle_free", "path_clear",
              "uncertainty_accepted")

    def wait_for(self, phase):
        for _ in range(4000):
            if self.phoenix.get_status(0)["phase"] == phase:
                return
            self.tick()
        self.fail("%s never came" % phase)

    def test_six_checks_prepare_heat_prime_resume(self):
        """What Voyager 0.38 and the pop-up of 0.4.x send, watching only `phase`."""
        p = self.offered()
        self.assertEqual(set(p.get_status(0)["checks"]), set(self.CHECKS))
        for item in self.CHECKS:
            self.send("CHECK", ITEM=item, VALUE=1)
        status = p.get_status(0)
        self.assertTrue(all(status["checks"].values()))
        self.assertTrue(status["profile_ready"] and not status["busy"])
        self.assertNotEqual(status["home_xy"], "needs_choice")
        self.send("PREPARE")
        self.wait_for("prepared")
        self.send("HEAT")
        self.assertEqual(p.phase, "heating")
        self.wait_for("prepared")
        self.send("PRIME", LENGTH=10)
        self.send("PRIME", LENGTH=-2)
        self.send("RESUME", CLEANED=1, PATH_CLEAR=1)
        self.wait_for("recording")
        self.assertTrue(self.printer.sd.active)

    def test_resume_alone_heats_first(self):
        """Voyager 0.38 heats the nozzle with its own buttons."""
        p = self.offered(slow=True)
        self.warm("extruder", 210.)
        for item in ("bed_attached", "path_clear"):
            self.send("CHECK", ITEM=item, VALUE=1)
        self.send("PREPARE", ACCEPT_CONFIG=1)
        self.wait_for("prepared")
        self.send("RESUME", CLEANED=1, PATH_CLEAR=1)
        self.assertEqual(p.phase, "heating")
        for name, value in (("heater_bed", 60.), ("heater_generic chamber", 45.)):
            self.warm(name, value)
        self.wait_for("recording")

    def test_warnings_are_told_once_on_the_console(self):
        """These interfaces do not read status.recovery."""
        def send(name, **params):
            command = Command(**params)
            self.printer.gcode.handlers["PHOENIX_" + name](command)
            return command.messages
        self.config.values["home_xy"] = False
        self.offered(slow=True)
        p = self.boot()
        p.job["motion_config"] = None
        p.recovery.inspect()
        texts = ["Phoenix warning: " + text for text in p.recovery.warnings.values()]
        self.assertEqual(len(texts), 2)
        self.assertEqual(send("CHECK", ITEM="path_clear", VALUE=1), [])  # Also a name of 0.5.
        self.assertEqual(send("CHECK", ITEM="bed_attached", VALUE=1), texts)
        self.assertEqual(send("CHECK", ITEM="nozzle_free", VALUE=1), [])
        p.recovery.warnings["skew"] = "New since then."
        with patch.object(p.recovery, "inspect"):
            self.assertEqual(send("PREPARE"), ["Phoenix warning: New since then."])
            self.assertEqual(self.r["stage"], "warming")
            send("CANCEL")
            p.recovery.announced.clear()
            self.assertEqual(send("LIFT"), [])

    def test_dropped_checks_read_true_and_unknown_ones_are_refused(self):
        self.offered()
        self.send("CHECK", ITEM="axes_unmoved", VALUE=0)
        checks = self.phoenix.get_status(0)["checks"]
        self.assertEqual([name for name in self.CHECKS if not checks[name]], ["bed_attached", "path_clear"])
        self.refused("Unknown checklist item", "CHECK", ITEM="nope", VALUE=1)

    def test_homing_choice_is_accepted_only_before_the_lift(self):
        self.offered()
        self.send("HOME_XY", MODE="OFF", CONFIRM=1)
        self.tick(.5)
        self.assertEqual((self.phoenix.get_status(0)["home_xy"], self.codes()), ("off", ["xy_not_homed"]))
        self.send("HOME_XY", MODE="G28", CONFIRM=1)
        self.tick(.5)
        self.assertEqual((self.phoenix.get_status(0)["home_xy"], self.codes()), ("g28", []))
        self.lift()
        self.refused("before the lift", "HOME_XY", MODE="OFF", CONFIRM=1)


class PromptTests(RecoveryCase):
    def screen(self):
        """The lines of the last pop-up."""
        lines = [line[len("// action:prompt_"):] for line in self.printer.gcode.lines
                 if line.startswith("// action:prompt_")]
        return lines[max(i for i, line in enumerate(lines) if line.startswith("begin")):]

    def press(self, label):
        line = next(line for line in self.screen() if "button" in line and label in line)
        name, *params = line.split("|")[1].split()
        self.printer.gcode.handlers[name](Command(**dict(part.split("=") for part in params)))
        self.tick()

    def test_guided_flow_with_the_buttons_of_the_pop_up(self):
        p = self.offered()
        self.send("PROMPT")
        for label in ("Guided", "still stuck", "in the way", "Lift and home", "Heat", "Prime 10", "Nozzle is clean"):
            primary = [line for line in self.screen() if line.endswith("|primary")]
            self.assertEqual(len(primary), 0 if label in ("still stuck", "in the way") else 1, self.screen())
            if primary:
                self.assertIn(label, primary[0])
            self.press(label)
        self.assertEqual(p.phase, "recording")
        self.assertEqual(self.printer.gcode.lines[-2:], ["// action:prompt_end", "Phoenix: print resumed."])

    def test_auto_pilot_asks_once_and_the_screens_follow(self):
        p = self.offered()
        self.send("PROMPT")
        self.press("Auto pilot")
        self.press("nothing is in the way: start")
        self.tick(16.)
        self.assertTrue(any("Printing starts in 10 s" in line for line in self.screen()))
        self.press("Cancel")
        self.assertTrue(any("Prime" in line for line in self.screen()))
        self.press("Discard")
        self.press("Yes")
        self.assertEqual(p.phase, "idle")
        self.assertEqual(self.printer.gcode.lines[-1], "// action:prompt_end")

    def test_lift_button_does_not_promise_homing_that_will_not_happen(self):
        p = self.offered()
        p.cmd_HOME_XY(Command(MODE="OFF", CONFIRM=1))
        self.tick(1.)
        self.send("CHECK", ITEM="part_attached", VALUE=1)
        self.send("CHECK", ITEM="path_clear", VALUE=1, REFRESH=1)
        self.assertTrue(any("Lift and park|" in line for line in self.screen()))
        self.assertFalse(any("Lift and home" in line for line in self.screen()))

    def test_other_resume_points(self):
        p = self.offered()
        self.send("PROMPT")
        self.press("Other resume points")
        self.press("[ ]")
        self.assertEqual(p.recovery.selected, 1)

    def test_closed_pop_up_is_not_opened_again(self):
        self.offered()
        self.send("PROMPT")
        self.send("CLOSE_PROMPT")
        before = len(self.screen())
        self.lift()
        self.assertEqual(len(self.screen()), before)
        self.assertEqual(self.printer.gcode.lines[-1], "Phoenix: parked. Z was not homed; it keeps the saved height.")

    def test_errors_are_shown_with_the_version(self):
        self.offered()
        self.refused("Phoenix 0.5.0: Confirm the two checks", "LIFT", REFRESH=1)
        self.assertTrue(any(line.startswith("text Error: Confirm the two checks") for line in self.screen()))

    def test_error_of_a_step_that_ran_by_itself_is_shown(self):
        self.offered(slow=True)
        self.send("PROMPT")
        self.warm("extruder", 150.)
        self.lift()
        self.send("HEAT")
        self.printer.objects["heater_bed"].target = 0.
        self.tick()
        self.assertTrue(any(line.startswith("text Error: The target of heater_bed") for line in self.screen()))
        self.press("Heat")
        self.assertFalse(any("Error" in line for line in self.screen()))

    def test_blocked_and_idle_screens(self):
        p = self.offered()
        p.recovery.stop = HardStop("z_changed", "XY homing lowered Z.")
        self.send("PROMPT")
        self.assertIn("text XY homing lowered Z.", self.screen())
        self.press("Discard")
        self.press("Yes")
        self.send("PROMPT")
        self.assertTrue(any("No interrupted print" in line for line in self.screen()))

    def test_record_without_a_checkpoint_has_a_screen_before_it_is_inspected(self):
        p = self.saved_job()
        p.job["checkpoints"] = []
        p._offer_recovery("unclean_shutdown")
        self.assertFalse(self.r["blocker"])
        self.send("PROMPT")
        self.assertTrue(any("An interrupted print was found" in line for line in self.screen()))
        self.refused("before Phoenix saved a recovery point", "RECOVER", MODE="AUTO", CONFIRM=1, REFRESH=1)
        self.assertTrue(any("cannot be continued" in line for line in self.screen()))

    def test_pop_up_that_fails_is_only_logged(self):
        self.offered()
        with patch("klippy.extras.phoenix.recovery_screen", side_effect=KeyError("layer_z")), \
                self.assertLogs(level="ERROR"):
            self.send("PROMPT")
            self.send("RECOVER", MODE="GUIDED", REFRESH=1)
            with self.assertRaisesRegex(CommandError, "two checks"):
                self.send("LIFT", REFRESH=1)
        self.assertEqual(self.r["stage"], "checks")

    def test_status_is_plain_json_at_every_stage(self):
        p = self.offered()
        json.dumps(p.get_status(0))
        self.lift()
        json.dumps(p.get_status(0))
        self.assertEqual(p.get_status(0)["plan"]["park"], [10., 10., 25.6])


if __name__ == "__main__":
    unittest.main()
