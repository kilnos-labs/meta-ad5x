# IFS troubleshooting

The IFS (4-colour filament system) talks to the printer over a serial link.
If the link drops, for example from a loose cable or after a replug, the
printer keeps trying to reconnect on its own, every 10 seconds, so no restart
is needed for a brief drop.

The IFS is shown as **not available** (`printer.ifs.error` and the IFS panel
show the reason) until it answers again.

## If the IFS does not come back in line

1. Check the cable between the IFS and the printer. Make sure it is seated at
   both ends.
2. Wait about 30 seconds after reseating the cable. The printer retries on its
   own.
3. If it still does not come back, reboot the printer.
4. If it is still not connected after a reboot, check the error text in the
   IFS panel. It gives the port and the reason. Report it with the Klipper log
   (`klippy.log`).

## The light on the IFS

With the IFS on Klipper firmware, the light shows what the IFS does:
green when it is ready, blinking green while it works, red after a
problem. Red stays until the next load or unload works, or until
`IFS_RESET`. Off means Klipper is still starting, the touch screen is
asleep and no print runs, or the light was switched off with
`IFS_LED ENABLE=0` (`IFS_LED ENABLE=1` turns it on again). See
`docs/ad5x/mcu-flashing.md`, "Status light".

## Cut

Before each colour change the toolhead pushes the cutter lever on the
left (at about X -2.5, Y -7.5) and the blade cuts the filament. Each
printer's lever sits a little differently. Stock keeps a per-printer
correction (`CutXOffset`/`CutYOffset`), which Kiln reads once into
`unit.cfg` (`cut_x_offset`, `cut_y_offset`; the cut is at X
`cut_x_offset` - 2.5).

**The head jerks back at the cut, or the lever stays down after it**
(issue #120): the head pushes past the lever's end, and the X motors
skip. Let the printer find where the lever ends. Only do this if your
printer shows one of these: if it cuts well, leave the cut as it is. On a
printer whose cut works at X -2.0 the calibration proposed X -1.5, and
nobody has tried whether that still cuts through there.

1. Unload the filament from the toolhead (the blade would cut it), with
   no print running. Check that the nozzle is empty: the toolhead sensor
   is not always right.
2. Run `KILN_CUT_CALIBRATE MEASURE=1`. It only measures. The printer homes
   if needed, goes to X 20 by the lever, reads the cutter sensor there,
   then steps into the lever from X 14 and reads after each step: 0.5 mm
   at a time at first, 0.05 mm where the lever gets close to its end. That
   takes about two and a half minutes with homing. It ends at Y 10 and homes X again. A clunk or a
   jerk means the motors skipped: don't go on, report it.
3. Look at the last lines in the console: every X with its reading, and
   what came out.
   - "the lever stops at X ..." or "the sensor reaches the end of its
     range at X ...": go on with step 4.
   - "the lever still moves at X ...": your cut does not push past the
     lever's end. There is nothing to correct.
   - an error: see below.
4. `KILN_CUT_CALIBRATE` measures again and saves the cut 0.2 mm past the
   lever's end (`MARGIN=` 0 to 0.5 changes that), as `cut_calibration` in
   `variables.cfg`. The result should be within 0.1 mm of step 2's. Every
   cut uses it from then on. It stays through updates and isn't reset by
   the setup wizard. If you change `cut_x_offset` in `unit.cfg` later, the
   cut goes back to that one until you calibrate again.
5. Load a slot and change colour once outside a print: the filament should
   be cut through and the head should not jerk. If not,
   `KILN_CUT_CALIBRATE RESET=1` goes back to `unit.cfg`'s cut.

`KILN_CUT_CALIBRATE SHOW=1` shows the cut X in use (normally -2.50).

What the sensor can and can't tell: a magnet in the lever comes closer to
it, so the reading rises slowly at first and ever faster towards the end
(on the printer of issue #120 from 0.495 at rest to 0.998 with the lever
held down by hand). On both printers measured so far the sensor reaches
the end of its range near the lever's end, and can't tell how far the
lever goes after that. The cut is then put 0.2 mm past that point, at most
1 mm before the standard one (X -1.5), and the message says that the lever
may go further. So step 5 matters: a cut that is too shallow doesn't go
through. Then use `RESET=1`, or set the cut by hand with `cut_x_offset`
(0.5 puts it at X -2.0, 1.0 at X -1.5).

The head never goes deeper than the cut in `unit.cfg`, nor deeper than the
standard X -2.5, and no deeper cut is saved. It stops, backs off the lever
and saves nothing when:

- the sensor is at the end of its range or unsteady before the head is
  near the lever (lever down, sensor not connected);
- no change is seen by X 2, or too little to tell where the lever ends;
- the reading falls back or jumps (the lever or the motors slipped);
- the lever stops far too early (something blocks it), or so early that
  the cut would be more than 1.5 mm before the standard one or
  `unit.cfg`'s;
- the reading has not gone back after the head left the lever (the lever
  may be stuck down: check it by hand).

An error in the middle of the run also takes the head off the lever. For a
report, `MEASURE=1` prints the readings in every case.

It is refused with filament in the toolhead, during a print or a pause,
while the IFS is busy, and when a `_KILN_CUT_CAL` setting in `local.cfg`
is out of range. `RESET=1` is refused during a print or a pause. The X
and Y motor currents are not changed, and the speed factor is 100 % for
the run (yours comes back after it).
The settings (first X, margin, limits, thresholds) are the variables of
`[gcode_macro _KILN_CUT_CAL]` in `ad5x.cfg`; `local.cfg` can change them.
The old ones (`start_x`, `coarse`, `step`, `past`, `flat_min`,
`flat_steps`) no longer do anything.
