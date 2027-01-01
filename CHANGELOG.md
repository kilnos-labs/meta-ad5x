# Flashforge Adventurer 5X (AD5X)

## Unreleased

- **A longer retract at the end of a print** (AD5X; suggested by goldfinv on Discord, thanks!). `variable_length` under `[gcode_macro _KILN_END_RETRACT]` in `local.cfg`: 2 mm as before, up to 10. The next print's start pushes the rest back in at the purge box, so it doesn't start with an empty nozzle. Not tried on a printer yet.

- **The console says who purges, and how much** (AD5X; suggested by goldfinv on Discord, thanks!). A print with color changes says at its start whether the printer or the slicer purges, and every purge at the box says its length and rounds, for example "IFS: purge 360 mm for slot 1 to 3, 2 rounds".
