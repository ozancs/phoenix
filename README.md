<p align="center"><img src="docs/images/phoenix-logo.svg" width="112" alt="Phoenix logo"></p>
<h1 align="center">Phoenix for Klipper</h1>
<p align="center"><strong>Give your print a second chance.</strong></p>

Phoenix helps you continue an interrupted Klipper print after a power cut or restart. It saves progress about twice a second while you print. Afterwards one button per step brings the print back, or Auto pilot does it all after one confirmation. No UPS or extra hardware required.

Use the guided recovery screens in [Voyager](https://github.com/ozancs/voyager-ui), or follow the prompts in Mainsail and Fluidd. After a one-time setup, Phoenix records automatically. You decide whether an interrupted print is worth recovering—and when to continue.

![How Phoenix works: record, interrupt, choose Guided or Auto pilot, lift and home, then heat and continue](docs/images/recovery-flow.svg)

In Guided you confirm that the part is still attached, then press one button each to lift and home, heat, prime and continue. Auto pilot does the same steps by itself, without priming, and counts down before it prints. Phoenix never homes Z during recovery and never starts moving or heating just because the printer has restarted.

## Recovery screens

**Voyager** opens a guided recovery window when an interrupted print is found:

![Voyager print recovery window: choose Guided or Auto pilot, two checks, lift and home, heat, prime, start printing](docs/images/voyager-recovery.gif)

<sub>Voyager demo with example data. This window is part of Voyager; other interfaces do not show it.</sub>

**Mainsail, Fluidd and KlipperScreen** use Phoenix through console commands. Run `PHOENIX_RECOVERY` and Phoenix opens a pop-up with the same steps and buttons. Each step is also a command:

| Step | Command |
|---|---|
| Open recovery | `PHOENIX_RECOVERY` |
| Do everything after one confirmation | `PHOENIX_RECOVER MODE=AUTO CONFIRM=1` |
| Or step by step: confirm the checks | `PHOENIX_CHECK ITEM=part_attached VALUE=1`, `PHOENIX_CHECK ITEM=path_clear VALUE=1` |
| Lift, home X and Y, park | `PHOENIX_LIFT` |
| Heat bed, chamber and nozzle to the saved temperatures | `PHOENIX_HEAT` |
| Prime or retract at the park point | `PHOENIX_PRIME LENGTH=10` / `PHOENIX_PRIME LENGTH=-2` |
| Return and continue the print | `PHOENIX_RESUME` |
| Stop Auto pilot or a wait | `PHOENIX_CANCEL` |
| Forget the interrupted print | `PHOENIX_DISCARD CONFIRM=1` |

Want to see the flow first? Run **PHOENIX_DEMO** on an empty bed. It moves through a practice recovery without heating or extruding, using the part fan to signal the simulated warm-up. [Try the demo →](docs/DEMO.md)

Phoenix is **experimental**. It cannot measure the exact stopping position: queued moves, Z-hop and movement while unpowered can affect alignment. Recovery may leave a seam or fail, so start with a small supervised test. Currently for single-extruder Cartesian and CoreXY printers; [check compatibility before installing](docs/COMPATIBILITY.md).

## Get started

SSH into your printer while it is idle, then run:

```sh
cd ~
git clone https://github.com/ozancs/phoenix.git phoenix-for-klipper
cd ~/phoenix-for-klipper
bash scripts/install.sh
```

The installer previews its changes, backs up your configuration and connects the print hooks and updater. After reconnecting, open **PHOENIX_SETUP_GUIDE** to choose your park point. Then print normally.

### Uninstall

```sh
cd ~/phoenix-for-klipper
bash scripts/uninstall.sh
```

It removes the Phoenix module links from Klipper and keeps your configuration and recovery records. Then remove the `phoenix.cfg` include and the Phoenix slicer commands, and restart Klipper.

## Troubleshooting

**`Section 'phoenix' is not a valid config section` after an update.** Klipper cannot load the Phoenix module. Check the repository:

```sh
cd ~/phoenix-for-klipper && git log --oneline -1
```

If this shows `object file ... is empty` or `bad object HEAD`, the local copy was damaged while being written (full disk, power cut right after the update, or a failing SD card). Free disk space if needed (`df -h ~`), then download a fresh copy. Your settings and recovery records are stored separately and are kept:

```sh
cd ~
mv phoenix-for-klipper phoenix-for-klipper.broken
git clone https://github.com/ozancs/phoenix.git phoenix-for-klipper
sudo systemctl restart moonraker klipper
```

If `git log` works, run `bash scripts/install.sh` again: it restores the module links in Klipper (for example after Klipper was reinstalled) without changing your settings.

[Setup & updates](docs/SETUP.md) · [Recovery guide](docs/RECOVERY.md) · [Release notes](CHANGELOG.md)

<sub>Licensed under <a href="LICENSE">GPL-3.0-or-later</a>.</sub>
