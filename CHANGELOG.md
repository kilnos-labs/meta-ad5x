# Flashforge Adventurer 5X (AD5X)

## Unreleased

- **A slot keeps a special type such as PETG-HF** (AD5X; reported by goldfinv on Discord, thanks!). Changing such a slot on the touch screen, or picking a spool with such a type, turned it into PLA, and ASA into ABS. The type now stays as it is. A new spool or type also brings its own temperature, and a cleared slot keeps none; before, the old spool's could stay. Not tried on a printer yet.
- **The slot you pick before a print is used** (AD5X; reported by goldfinv on Discord, thanks!). When the printer matches the file's colors to the loaded slots (`IFS_MAP_MODE MODE=loaded`, or a file made for zMod), it replaced a slot you had picked on the screen's print page or with `IFS_MAP_TOOL` in the console. Now your pick stays for that print, and only the tools you didn't pick are matched. The console says it at the print's start.

- **The cutter calibration finds the cut by itself** (AD5X; issue #120, thanks to StevenM1080 for the measurements!). `KILN_CUT_CALIBRATE` expected the head to touch the cutter lever much later than it does, so it gave up on a healthy lever. Rebuilt around a real printer's readings, it starts well before the lever, takes small steps and stops as soon as the lever or its sensor reaches the end. It never pushes deeper than the standard cut, nor deeper than the one in `unit.cfg`. In plain words it says what it found, and saves nothing when the readings don't make sense. New: `KILN_CUT_CALIBRATE MEASURE=1` only measures and prints the readings. A cut position you saved or set before stays, and nothing changes until you run it. Built from the readings of one printer and tested with simulated levers, not on a printer yet: after a calibration, try one filament change outside a print and check that the filament is cut through. `RESET=1` goes back.

- **Set the filament load and unload speeds** (AD5X; asked for by goldfinv on Discord, thanks!). Type `IFS_SPEED TUBE=1800` in the console for the way through the tube, `NOZZLE=` for the push into the nozzle and `UNLOAD=` for the way out of the toolhead, in mm/min. They count from the next load on, stay after an update and win over the tuning; `IFS_SPEED` alone shows them, `RESET=1` goes back. Every load and unload now says its speeds in the console, and whether they are standard, tuned or set by you. Without a setting or tuning nothing changes. Not tried on a printer yet.

- **A new spool feeds in at the tuned speed** (AD5X; reported by goldfinv on Discord, thanks!). After the IFS tuning, only slots whose distance was measured loaded at the tuned speed. Feeding in a new spool, and a slot that was empty during the tuning, stayed at the standard speed. If a new spool, an eject or the way back after an unload stalls at the tuned speed, it goes on at the standard one. A new spool put in while another slot is in the toolhead feeds in at the standard speed. With Klipper firmware on the IFS, which can't notice a stall, only a speed you set with `IFS_SPEED` counts for these. Not tried on a printer yet.

- **`IFS_FEED LENGTH=` feeds no more than it says** (AD5X). On a tuned slot with a measured distance the fast part came on top of the length: `IFS_FEED CHANNEL=1 LENGTH=200` could feed up to twice that. Loads and filament changes are as before.

- **A longer retract at the end of a print** (AD5X; suggested by goldfinv on Discord, thanks!). `variable_length` under `[gcode_macro _KILN_END_RETRACT]` in `local.cfg`: 2 mm as before, up to 10. The next print's start pushes the rest back in at the purge box, so it doesn't start with an empty nozzle. Not tried on a printer yet.

- **The console says who purges, and how much** (AD5X; suggested by goldfinv on Discord, thanks!). A print with color changes says at its start whether the printer or the slicer purges, and every purge at the box says its length and rounds, for example "IFS: purge 360 mm for slot 1 to 3, 2 rounds".

- **Unload works for every slot behind a splitter board** (AD5X; PR #171 by jolting, thanks!). `UNLOAD_FILAMENT SLOT=` only took slots 1 to 4, now it takes as many as the IFS has.

- **The rescue kit's repair guide is where its README says** (AD5X; PR #171 by jolting, thanks!): `docs/ad5x/emmc-repair.md`. It was one folder up.
