"""The recovery pop-up of Mainsail, Fluidd and KlipperScreen (action:prompt).

Copyright (C) 2026 Phoenix for Klipper contributors
SPDX-License-Identifier: GPL-3.0-or-later

One screen per recovery stage. What can be pressed comes from Recovery.allowed(),
the same source the status has, and the next step is the only primary button.
"""
import time

CHECK_TEXT = {"part_attached": "The part is still stuck to the bed",
              "path_clear": "Nothing is in the way of the toolhead"}
STAGE_TEXT = {
    "checks": "Look at the printer and confirm both points.",
    "ready": "Next: lift the nozzle off the part, home X and Y and move to the park point. Z is not homed.",
    "warming": "Warming the nozzle to %(release).0f C so that it comes free of the part.",
    "lifting": "Lifting the nozzle off the part.",
    "homing": "Homing X and Y.",
    "parking": "Moving to the park point.",
    "parked": "Parked. Next: heat to the temperatures of the print.",
    "heating": "Heating. The nozzle comes last, so that it does not ooze meanwhile.",
    "heated": "The printer is hot. Prime until the plastic runs clean.",
    "primed": "Clean the nozzle, then start printing. You can also prime again.",
    "countdown": "Pick off any ooze with tweezers. Printing starts in %(countdown)s s.",
    "returning": "Returning to the print.",
}
NO_HOMING_LABEL = "Lift and park"
NO_HOMING_TEXT = "Next: lift the nozzle off the part and move to the park point. X and Y are not homed."
AUTO_HEATED_TEXT = "The printer is hot. Phoenix waits a moment, then counts down."
# Action, label, command. The order is the order of the steps.
ACTIONS = (("lift", "Lift and home", "PHOENIX_LIFT"),
           ("heat", "Heat", "PHOENIX_HEAT"),
           ("prime", "Prime 10 mm", "PHOENIX_PRIME LENGTH=10"),
           ("prime", "Retract 2 mm", "PHOENIX_PRIME LENGTH=-2"),
           ("resume", "Nozzle is clean, start printing", "PHOENIX_RESUME"),
           ("cancel", "Cancel", "PHOENIX_CANCEL"))
NEXT_COMMAND = {"ready": "PHOENIX_LIFT", "parked": "PHOENIX_HEAT",
                "heated": "PHOENIX_PRIME LENGTH=10", "primed": "PHOENIX_RESUME"}
MAX_POINTS = 4


def text(line):
    return "text " + line


def button(label, command, style="secondary"):
    return "button %s|%s|%s" % (label, command, style)


def recovery_screen(recovery, view, notice, selectable):
    """Prompt lines for the current stage, or for a side view that was asked for."""
    can = recovery.allowed()
    if view == "discard":
        return [text("Forget this interrupted print? The printer does not move and heater targets "
                     "are not changed."),
                button("Yes, discard it", "PHOENIX_DISCARD CONFIRM=1", "error"),
                button("Back", "PHOENIX_PROMPT")]
    if view == "auto" and can["recover"]:
        return [text("Auto pilot lifts, homes, parks, heats and starts the print by itself. It does "
                     "not prime. Stay with the printer."),
                button("The part is stuck and nothing is in the way: start",
                       "PHOENIX_RECOVER MODE=AUTO CONFIRM=1 REFRESH=1", "primary"),
                button("Back", "PHOENIX_PROMPT")]
    if view == "points" and can["recover"]:
        return _points(recovery, selectable)
    error = notice or recovery.error
    lines = [text("Error: " + error)] if error else []
    if recovery.blocker:
        lines += [text("This print cannot be continued."), text(recovery.blocker["text"])]
    elif recovery.stage == "offer":
        lines += _offer(recovery)
    else:
        lines += _stage(recovery, can)
    if not recovery.busy:
        lines.append(button("Discard...", "PHOENIX_PROMPT VIEW=DISCARD", "error"))
    return lines


def _offer(recovery):
    point = recovery.point
    lines = [text("An interrupted print was found. Recover it?"),
             text(recovery.job.get("file", {}).get("relative_path", "unknown file"))]
    if point is not None:
        lines.append(text("Height reached: %.2f mm. Last record: %s." % (
            point["machine_position"][2] if point["layer_z"] is None else point["layer_z"],
            time.strftime("%Y-%m-%d %H:%M", time.localtime(point["saved_at"])))))
    lines += [text(warning) for warning in recovery.warnings.values()]
    lines.append(button("Guided: one button per step", "PHOENIX_RECOVER MODE=GUIDED REFRESH=1", "primary"))
    if recovery.autopilot_refusal() == (None, None):
        lines.append(button("Auto pilot: everything by itself", "PHOENIX_PROMPT VIEW=AUTO"))
    lines.append(button("Other resume points", "PHOENIX_PROMPT VIEW=POINTS"))
    return lines


def _points(recovery, selectable):
    points = recovery.points
    lines = [text("Continue from (same layer only):")]
    choices = [index for index in range(len(points)) if selectable(points[-1], points[-1 - index])]
    for index in choices[:MAX_POINTS]:
        age = points[-1]["saved_at"] - points[-1 - index]["saved_at"]
        lines.append(button(("[x] " if index == recovery.selected else "[ ] ")
                            + ("Latest" if index == 0 else "%.0f s earlier" % age),
                            "PHOENIX_SELECT INDEX=%d REFRESH=1" % index))
    return lines + [button("Back", "PHOENIX_PROMPT", "primary")]


def _stage(recovery, can):
    stage = recovery.stage
    values = {"release": recovery.release_temp(), "countdown": recovery.countdown}
    line, labels = STAGE_TEXT[stage] % values, {}
    if recovery.mode == "auto" and stage == "heated":
        line = AUTO_HEATED_TEXT
    elif stage == "ready" and recovery.home_mode == "off":
        line, labels = NO_HOMING_TEXT, {"lift": NO_HOMING_LABEL}
    lines = [text(line)]
    lines += [text(warning) for warning in recovery.position_warnings()]
    if stage in ("checks", "ready"):
        lines += [button(("[OK] " if checked else "[ ] ") + CHECK_TEXT[name],
                         "PHOENIX_CHECK ITEM=%s VALUE=%d REFRESH=1" % (name, not checked),
                         "success" if checked else "secondary")
                  for name, checked in recovery.checks.items()]
    lines += [button(labels.get(action, label), command + " REFRESH=1",
                     "primary" if NEXT_COMMAND.get(stage) == command else "secondary")
              for action, label, command in ACTIONS if can[action]]
    return lines
