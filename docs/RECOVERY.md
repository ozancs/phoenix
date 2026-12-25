# Recover an interrupted print

After an interruption, open the recovery screen in [Voyager](https://github.com/ozancs/voyager-ui), or run **PHOENIX_RECOVERY** in Mainsail, Fluidd or KlipperScreen. Opening it does not move or heat the printer. Every step is a button; you do not have to type G-code or close the window in between.

First choose how to recover:

- **Guided** shows one button per step. You decide when the next step starts.
- **Auto pilot** does all steps by itself after one confirmation and does not prime. Stay with the printer.

## Guided

1. **Check the printer.** The part is still stuck to the bed, and nothing is in the way of the toolhead.
2. **Lift and home.** Phoenix switches the bed on. A cold nozzle is first warmed to 150 °C (`release_temp`) so that it comes free of the plastic. Then the nozzle goes up, X and Y are homed and the head moves to the park point. Z is never homed; it keeps the saved height.
3. **Heat.** Bed and chamber heat first and the nozzle last, so that it does not ooze meanwhile. The step is done when bed and nozzle are within 2 °C of the saved temperatures. A chamber that is not warm after 10 minutes is not waited for any longer.
4. **Prime.** Push out filament until it runs clean, as often as you like.
5. **Nozzle is clean, start printing.** Phoenix returns to the saved point and continues the file.

**Cancel** ends a wait and keeps the heaters as they are. **Discard** forgets the interrupted print without moving the printer or changing heater targets. Starting another print also replaces the waiting recovery.

## Auto pilot

After heating, Phoenix waits 15 seconds (`autopilot_settle`) for the temperatures to settle and then counts down 10 seconds (`autopilot_countdown`). Use that time to pick off any ooze with tweezers. **Cancel** stops Auto pilot and leaves you in Guided at the step it had reached. A movement that has started cannot be cancelled; the printer's emergency stop still works.

Auto pilot never starts by itself. It is not offered when the position is uncertain, for example when X and Y cannot be homed.

## Warnings

Phoenix shows what it could not restore and goes on. Changed printer settings, a bed mesh that cannot be rebuilt exactly, a removed fan or heater, or an object that cannot be excluded again do not stop a recovery. Warnings about the position deserve a look at the printer before you continue.

## When a print cannot be continued

- No recovery point was saved before the print stopped.
- The G-code file is missing or is not the same file. Put the original file back; Phoenix notices it within seconds.
- The printer is not supported, or the saved position is outside its travel limits.
- There is no room above the print to lift the nozzle.
- Homing X and Y changed the Z coordinate, or tried to home Z.
- Phoenix 0.4.x was updated in the middle of a recovery, and X and Y cannot be homed. The head may stand at the park point, so its position is unknown. Allow homing, or discard the recovery.
- Another print is running.

## How X and Y are homed

Phoenix finds this out by itself; there is no question to answer. A `homing_override` or a G28 macro is read, not run: when it leaves Z alone for `G28 X Y`, Phoenix uses it. When it also homes Z, moves the nozzle down or changes the Z origin first, Phoenix goes past it and uses Klipper's own homing, provided X and Y have endstop switches. When X and Y are sensorless as well, they are not homed: the saved position is used, so the head must not have been moved.

While the nozzle hangs above the part, Phoenix refuses G28 with Z and probing, also when you send them yourself. A homing routine that tries to go below the lift height is stopped before it moves, and the next attempt goes past it.

`PHOENIX_HOME_XY MODE=OFF CONFIRM=1` or `home_xy: False` keeps Phoenix from homing X and Y at all.

## If something interrupts the recovery

Phoenix writes every step to disk. After a Klipper restart, or when the motors were switched off, the recovery is offered again from the height it had reached. If that happened while the nozzle was moving up or down, the print can continue too high. If the motors were off while the nozzle was above the print, check that the gantry or the bed has not sunk.

While a recovery is running, the printer's idle timeout is extended (60 minutes by default) so that motors and heaters stay on.

## Commands

| Command | What it does |
|---|---|
| `PHOENIX_RECOVERY` | Open the recovery pop-up |
| `PHOENIX_RECOVER MODE=GUIDED` | Start Guided |
| `PHOENIX_RECOVER MODE=AUTO CONFIRM=1` | Start Auto pilot; confirms that the part is stuck and the way is clear |
| `PHOENIX_CHECK ITEM=part_attached VALUE=1` | Confirm a check (`part_attached`, `path_clear`) |
| `PHOENIX_SELECT INDEX=1` | Continue from an earlier point on the same layer |
| `PHOENIX_LIFT` | Lift, home X and Y, park |
| `PHOENIX_HEAT` | Heat to the saved temperatures |
| `PHOENIX_PRIME LENGTH=10` | Extrude; a negative length retracts |
| `PHOENIX_RESUME` | Return and continue the print; heats first when needed |
| `PHOENIX_CANCEL` | Stop Auto pilot or the current wait |
| `PHOENIX_DISCARD CONFIRM=1` | Forget the interrupted print |

Every command takes `REFRESH=1` to show the pop-up of the next step. `PHOENIX_PREPARE` is the old name of `PHOENIX_LIFT`.

After setup you need no command during normal printing. **PHOENIX_SETUP_GUIDE** changes the park point, **PHOENIX_DEMO** demonstrates the movements on an empty bed, **PHOENIX_STATUS** shows a short status message (`DETAILS=1` for everything), and **PHOENIX_ANALYZE** shows where a recovery would start.

[Back to Phoenix](../README.md) · [Compatibility](COMPATIBILITY.md)
