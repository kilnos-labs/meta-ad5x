#!/usr/bin/env python3
"""Run KILN_CUT_CALIBRATE (klipper/ad5x/ad5x.cfg, the cut depth
calibration of issue #120) and ifs.cfg's cut_gcode through Klipper's own
gcode_macro and gcode_move, with a stand-in cutter lever, and check:

- the sensor reading: _KILN_CUT_CAL's coefficients are Klipper's Generic
  3950 at the default pullup, and the "temperature" turned back into the
  raw ADC value matches the ADC within 1e-4 over 0.01-0.99;
- a lever whose reading moves from first contact to where it bottoms out
  (linear, a switch-like jump, either direction, with noise): the
  bottomed X found within one step, the cut X that much deeper by the
  margin, saved as cut_calibration with its readings; never deeper than
  two steps past the bottom, every move into the lever at F600 in X only;
  the head back at X 20 and the run's limits and G-code state back;
- SAVE=0 measures without saving, MARGIN= is used, out of range refused;
- the failures, each with the head backed off to X 20 and nothing saved:
  a reading that never moves (no deeper than the cut X in use), a lever
  that never bottoms out (no deeper than `past` beyond it), already
  touched at the start, a bottom too far from the cut X in use, a lever
  still down at X 20;
- refused before any move: filament in the toolhead, a print or a pause,
  the IFS busy; homes first when not homed;
- SHOW=1 and RESET=1; cut_gcode cuts at the calibrated X when one is
  saved and at unit.cfg's cut_x_offset - 2.5 otherwise (also after RESET);
- cut_gcode's fallback is the stock move, the full rendered G-code
  unchanged (no variables file, an empty one, None, a result measured
  against another cut_x_offset or without one, out of its limits, not a
  number), and the calibrated X is sent as %.3f (never an exponent);
- a result more than `shallow` (0.5) mm shallower than the cut X in use
  is refused; the speed factor is 100 % for the run and put back; a head
  starting by the lever leaves it along X first; the run ends at Y 10
  with X homed again; a scan that runs out of steps fails cleanly; bad
  _KILN_CUT_CAL settings and RESET=1 in a print are refused.

usage: test_cut_calibrate.py <path to klipper/klippy>

The toolhead only records moves; M400, G4, RESPOND (recorded), M106,
SET_FILAMENT_SENSOR and M83/G1 E are as Klipper's or no-ops;
SET_VELOCITY_LIMIT sets the limits printer.toolhead reports; SAVE_VARIABLE
parses its value as Klipper's save_variables does (without a file).
"""
import ast
import logging
import contextlib
import os
import random
import subprocess
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
KLIPPY = sys.argv.pop(1) if len(sys.argv) > 1 else None
if not KLIPPY or not os.path.isfile(os.path.join(KLIPPY, "gcode.py")):
    sys.exit("usage: test_cut_calibrate.py <path to klipper/klippy>")
sys.path.insert(0, KLIPPY)
sys.dont_write_bytecode = True
logging.disable(logging.CRITICAL)   # the expected errors, already checked
import configfile           # noqa: E402  (Klipper)
import gcode                # noqa: E402
from extras import gcode_macro, gcode_move, thermistor  # noqa: E402

AD5X_CFG = os.path.join(REPO, "klipper", "ad5x", "ad5x.cfg")
KILN_PRINT_CFG = os.path.join(REPO, "klipper", "common", "kiln-print.cfg")
IFS_CFG = os.path.join(REPO, "klipper", "ad5x", "ifs.cfg")
NOOPS = ("M400", "G4", "M106", "SET_FILAMENT_SENSOR", "M117")
PRINT_LIMITS = {"max_velocity": 300., "max_accel": 10000.,
                "square_corner_velocity": 9., "minimum_cruise_ratio": .5}
UNIT_X = 0.0          # unit.cfg cut_x_offset (cut at X -2.5)
UNIT_Y = -0.2

TH = thermistor.Thermistor(4700., 0.)
TH.setup_coefficients(25., 100000., 150., 1770., 250., 230.)


def merged_config(unit_x, ifs_cfg=None):
    reader = configfile.ConfigFileReader()
    fc = reader._create_fileconfig()
    for path in (AD5X_CFG, KILN_PRINT_CFG, ifs_cfg or IFS_CFG):
        reader.append_fileconfig(fc, reader.read_config_file(path), path)
    sec = "gcode_macro _AD5X_UNIT"
    fc.add_section(sec)
    for k, v in (("z_offset", 0.), ("cut_x_offset", unit_x),
                 ("cut_y_offset", UNIT_Y), ("x_offset", 0.),
                 ("y_offset", 0.)):
        fc.set(sec, "variable_" + k, repr(v))
    fc.set(sec, "gcode", "")
    return fc


class Lever:
    """The cutter lever as the Hall sensor sees it: `base` until the head
    reaches `touch`, then towards `full` until `bottom` (linear, or a jump
    at `bottom` when switch=True), flat beyond. stuck: stays at `full`
    once pressed. moving=False: the reading never moves."""
    def __init__(self, touch=0.5, bottom=-2.0, base=0.62, full=0.25,
                 switch=False, noise=0., stuck=False, moving=True,
                 seed=1):
        self.touch, self.bottom = touch, bottom
        self.base, self.full = base, full
        self.switch, self.noise = switch, noise
        self.stuck, self.moving = stuck, moving
        self.pressed = False
        self.rng = random.Random(seed)
        self.deepest = 99.

    def adc(self, x):
        self.deepest = min(self.deepest, x)
        if not self.moving:
            v = self.base
        elif self.stuck and self.pressed:
            v = self.full
        elif x >= self.touch:
            v = self.base
        elif x <= self.bottom:
            self.pressed = True
            v = self.full
        elif self.switch:
            v = self.base
        else:
            f = (self.touch - x) / (self.touch - self.bottom)
            v = self.base + f * (self.full - self.base)
        if self.noise:
            v += self.rng.uniform(-self.noise / 2, self.noise / 2)
        return v


class Sensor:
    def __init__(self, toolhead, lever):
        self.toolhead, self.lever = toolhead, lever

    def get_status(self, eventtime):
        adc = self.lever.adc(self.toolhead.pos[0])
        return {"temperature": round(TH.calc_temp(adc), 2)}


class Toolhead:
    def __init__(self, pos):
        self.pos = list(pos)
        self.moves = []
        self.homed = "xyz"
        self.limits = dict(PRINT_LIMITS)

    def move(self, newpos, speed):
        newpos = list(newpos)
        if newpos[:3] != self.pos[:3]:
            self.moves.append((tuple(self.pos[:3]), tuple(newpos[:3]),
                               speed, self.limits["max_accel"]))
        self.pos = newpos

    def get_position(self):
        return list(self.pos)

    def get_status(self, eventtime):
        return {"homed_axes": self.homed,
                "position": gcode.Coord(self.pos),
                "axis_minimum": {"x": 0., "y": 0., "z": -10.},
                "axis_maximum": {"x": 220., "y": 220., "z": 220.},
                **self.limits}


class Reactor:
    def mutex(self):
        return contextlib.nullcontext()

    def monotonic(self):
        return 0.

    @contextlib.contextmanager
    def assert_no_pause(self):
        yield


class Webhooks:
    def register_endpoint(self, path, cb):
        pass


class Printer:
    config_error = Exception
    command_error = gcode.CommandError

    def __init__(self):
        self.objects = {}
        self.handlers = {}
        self.reactor = Reactor()

    def get_start_args(self):
        return {}

    def register_event_handler(self, event, cb):
        self.handlers.setdefault(event, []).append(cb)

    def send_event(self, event):
        for cb in self.handlers.get(event, []):
            cb()

    def get_reactor(self):
        return self.reactor

    def lookup_object(self, name, default=None):
        return self.objects.get(name, default)

    def lookup_objects(self, module=None):
        return list(self.objects.items())

    def load_object(self, config, name):
        if name not in self.objects:
            self.objects[name] = gcode_macro.load_config(config)
        return self.objects[name]


class Status:
    def __init__(self, **status):
        self.status = status

    def get_status(self, eventtime):
        return dict(self.status)


class Configfile:
    def get_status(self, eventtime):
        return {"settings": {
            "stepper_z": {"position_endstop": 220., "position_max": 220.},
            "printer": {"max_velocity": 600., "max_accel": 20000.,
                        "square_corner_velocity": 9.,
                        "minimum_cruise_ratio": .75}}}


class Machine:
    def __init__(self, lever=None, unit_x=UNIT_X, variables=None,
                 pos=(110., 110., 50., 0.), settings=None, patch=None,
                 ifs_cfg=None):
        self.printer = p = Printer()
        self.gcode = gcode.GCodeDispatch(p)
        p.objects["gcode"] = self.gcode
        p.objects["webhooks"] = Webhooks()
        self.toolhead = Toolhead(pos)
        p.objects["toolhead"] = self.toolhead
        p.objects["configfile"] = Configfile()
        self.lever = lever or Lever()
        p.objects["temperature_sensor cutValue"] = Sensor(self.toolhead,
                                                          self.lever)
        self.ps = Status(state="standby")
        p.objects["print_stats"] = self.ps
        self.head = Status(enabled=True, filament_detected=False)
        p.objects["filament_switch_sensor toolhead"] = self.head
        self.ifs = Status(busy=False)
        p.objects["ifs"] = self.ifs
        self.sv = Status(variables=dict(variables or {}))
        p.objects["save_variables"] = self.sv
        self.box = Status(x=52.5, y=229., dx=0., dy=0.)
        fc = merged_config(unit_x, ifs_cfg)
        for k, v in (settings or {}).items():
            fc.set("gcode_macro _KILN_CUT_CAL", "variable_" + k, repr(v))
        for sec, old, new in (patch or ()):
            text = fc.get(sec, "gcode")
            assert old in text, old
            fc.set(sec, "gcode", text.replace(old, new))

        def wrap(section):
            return configfile.ConfigWrapper(p, fc, {}, section)
        self.gm = gcode_move.GCodeMove(wrap("gcode_move"))
        p.objects["gcode_move"] = self.gm
        self.calls = []
        self.saves = []
        self.homes = 0
        self.homed_axes = []
        for c in NOOPS:
            self.gcode.register_command(c, self.record)
        for c, fn in (("RESPOND", self.record),
                      ("SET_VELOCITY_LIMIT", self.limits),
                      ("SAVE_VARIABLE", self.save_variable),
                      ("G28", self.g28)):
            self.gcode.register_command(c, fn)
        p.objects["gcode_macro"] = gcode_macro.load_config(wrap("gcode_macro"))
        self.macros = {}
        for sec in fc.sections():
            if not sec.startswith("gcode_macro "):
                continue
            name = sec.split(None, 1)[1]
            if name in NOOPS or name in ("RESPOND",):
                continue
            if fc.has_option(sec, "rename_existing") and \
                    name not in self.gcode.ready_gcode_handlers:
                self.gcode.register_command(name, self.record)
            m = gcode_macro.load_config_prefix(wrap(sec))
            p.objects[sec] = m
            self.macros[name] = m
        # _PURGE_BOX_POS's values as its delayed_gcode sets them
        self.macros["_PURGE_BOX_POS"].variables.update(x=52.5, y=229.)
        p.send_event("klippy:connect")
        p.send_event("klippy:ready")
        self.gm._handle_ready()
        self.gcode._handle_ready()
        self.cut = p.objects["gcode_macro"].load_template(wrap("ifs"),
                                                          "cut_gcode")

    def record(self, gcmd):
        self.calls.append((gcmd.get_command(),
                           dict(gcmd.get_command_parameters())))

    def limits(self, gcmd):
        self.record(gcmd)
        for key, name in (("VELOCITY", "max_velocity"),
                          ("ACCEL", "max_accel"),
                          ("SQUARE_CORNER_VELOCITY",
                           "square_corner_velocity"),
                          ("MINIMUM_CRUISE_RATIO", "minimum_cruise_ratio")):
            v = gcmd.get_float(key, None, above=0.)
            if v is not None:
                self.toolhead.limits[name] = v

    def save_variable(self, gcmd):
        name = gcmd.get("VARIABLE")
        value = ast.literal_eval(gcmd.get("VALUE"))
        self.saves.append((name, value))
        self.sv.status["variables"][name] = value

    def g28(self, gcmd):
        axes = [a for a in "XYZ" if a in gcmd.get_command_parameters()]
        self.homes += 1
        self.homed_axes.append("".join(axes) or "XYZ")
        home = {"X": 220., "Y": 220., "Z": 215.}
        for i, a in enumerate("XYZ"):
            if not axes or a in axes:
                self.toolhead.pos[i] = home[a]
                if a.lower() not in self.toolhead.homed:
                    self.toolhead.homed += a.lower()
        self.gm.reset_last_position()

    def run(self, script):
        mark = len(self.toolhead.moves)
        self.gcode.run_script_from_command(script)
        return self.toolhead.moves[mark:]

    def responds(self):
        return [c[1].get("MSG", "") for c in self.calls if c[0] == "RESPOND"]

    def saved(self):
        return self.sv.status["variables"].get("cut_calibration")

    def cut_text(self):
        """cut_gcode as rendered, every line"""
        ctx = self.printer.objects["gcode_macro"].create_template_context()
        ctx["params"] = {"OLD": 1, "NEW": 2}
        return self.cut.render(ctx)

    def cut_x(self):
        """The X of cut_gcode's push into the lever (its F600 move)"""
        mark = len(self.toolhead.moves)
        ctx = self.printer.objects["gcode_macro"].create_template_context()
        ctx["params"] = {"OLD": 1, "NEW": 2}
        self.cut.run_gcode_from_command(ctx)
        pushes = [mv for mv in self.toolhead.moves[mark:]
                  if mv[2] == 10. and mv[1][0] < 5.]
        return round(pushes[0][1][0], 6)


class Reading(unittest.TestCase):
    def test_coefficients_are_klippers(self):
        m = Machine()
        c = m.macros["_KILN_CUT_CAL"].variables
        for k in ("c1", "c2", "c3"):
            self.assertAlmostEqual(c[k], getattr(TH, k), delta=1e-15 +
                                   abs(getattr(TH, k)) * 1e-12)
        self.assertEqual(c["pullup"], 4700.)

    def test_temperature_back_to_adc(self):
        for i in range(1, 100):
            adc = i / 100.
            m = Machine(lever=Lever(moving=False, base=adc))
            m.macros["_KILN_CUT_CAL"].variables["state"] = "base"
            m.run("_KILN_CUT_CAL_READ")
            v = m.macros["_KILN_CUT_CAL"].variables["v"]
            self.assertAlmostEqual(v, adc, delta=1e-4, msg="adc %s" % adc)


def lever_moves(test, m):
    """Every move into the lever area (X < 5, Y < 10) is X only at F600,
    every move of the run within _KILN_BOX_MOTION's 5000 mm/s^2 (the
    print's 10000 before), no Y move in the lever's row left of X 20, and
    the run ends at Y 10 with X homed again and the limits back"""
    for start, end, speed, accel in m.toolhead.moves:
        if min(start[0], end[0]) < 5. and min(start[1], end[1]) < 10.:
            test.assertEqual((start[1], start[2]), (end[1], end[2]))
            test.assertEqual(speed, 10.)
        test.assertLessEqual(accel, 5000.)
    # Never along the lever's row (Y below 10) left of X 20
    for start, end, _speed, _accel in m.toolhead.moves:
        if start[1] != end[1] and min(start[1], end[1]) < 10.:
            test.assertGreaterEqual(min(start[0], end[0]), 20.)
    # Off the lever to X 20, out to Y 10, then X homed again (220)
    test.assertEqual(m.homed_axes[-1], "X")
    test.assertEqual(round(m.toolhead.pos[0], 6), 220.)
    test.assertEqual(round(m.toolhead.pos[1], 6), 10.)
    test.assertEqual(m.toolhead.limits, PRINT_LIMITS)


class Calibrate(unittest.TestCase):
    def found(self, lever, margin=0.2, **kw):
        m = Machine(lever=lever, **kw)
        m.run("KILN_CUT_CALIBRATE")
        cal = m.saved()
        self.assertIsNotNone(cal, m.responds())
        # The bottomed X found within one step of the real one
        self.assertLessEqual(cal["bottom"], lever.bottom + 1e-6)
        self.assertGreaterEqual(cal["bottom"], lever.bottom - 0.1 - 1e-6)
        self.assertAlmostEqual(cal["x"], cal["bottom"] - margin, places=3)
        # Measured against unit.cfg's cut X
        self.assertAlmostEqual(cal["unit_x"], kw.get("unit_x", UNIT_X) - 2.5,
                               places=6)
        # Never more than flat_steps steps past the bottomed point
        self.assertGreaterEqual(lever.deepest, cal["bottom"] - 0.2 - 1e-6)
        lever_moves(self, m)
        # Every X sent is a plain number (an exponent would read as E)
        self.assertEqual(m.toolhead.pos[3], 0.)
        return m, cal

    def test_linear_lever(self):
        m, cal = self.found(Lever())
        # First X where the reading moved by `change` (0.03): 0.2
        self.assertAlmostEqual(cal["touch"], 0.2, places=3)
        self.assertAlmostEqual(cal["base"], 0.62, places=3)
        self.assertAlmostEqual(cal["full"], 0.25, places=3)
        self.assertEqual(cal["margin"], 0.2)
        self.assertTrue(any("bottomed at X -2.00" in r and "saved" in r
                            for r in m.responds()), m.responds())
        # The swap's cut now pushes to the calibrated X
        self.assertEqual(m.cut_x(), round(cal["x"], 6))

    def test_rising_reading_and_switch(self):
        self.found(Lever(base=0.2, full=0.7))
        self.found(Lever(switch=True, bottom=-1.7))

    def test_noise(self):
        self.found(Lever(noise=0.002, bottom=-2.3, seed=7))

    def test_short_and_long_lever(self):
        # Bottom at the unit's cut X - 1.0 and + 0.6 (the cut X 0.4 mm
        # shallower than the one in use, within `shallow`)
        self.found(Lever(touch=-1.0, bottom=-3.5))
        self.found(Lever(touch=2.0, bottom=-1.9))

    def test_scan_only(self):
        m = Machine(lever=Lever())
        m.run("KILN_CUT_CALIBRATE SAVE=0")
        self.assertIsNone(m.saved())
        self.assertEqual(m.saves, [])
        self.assertTrue(any("not saved (SAVE=0)" in r for r in m.responds()))
        self.assertEqual(m.cut_x(), -2.5)

    def test_margin(self):
        m = Machine(lever=Lever())
        m.run("KILN_CUT_CALIBRATE MARGIN=0.05")
        self.assertAlmostEqual(m.saved()["x"], m.saved()["bottom"] - 0.05,
                               places=3)
        m = Machine(lever=Lever())
        with self.assertRaises(gcode.CommandError):
            m.run("KILN_CUT_CALIBRATE MARGIN=0.8")
        self.assertEqual(m.toolhead.moves, [])

    def test_homes_first(self):
        m = Machine(lever=Lever())
        m.toolhead.homed = ""
        m.run("KILN_CUT_CALIBRATE")
        # All axes first, X again at the end
        self.assertEqual(m.homed_axes, ["XYZ", "X"])
        self.assertIsNotNone(m.saved())
        # No trip down to Z 10 after the homing (the bed stays at 215)
        self.assertEqual(round(m.toolhead.pos[2], 6), 215.)

    def test_speed_factor(self):
        # A print left M220 S200: the run is at 100 %, then 200 % again
        m = Machine(lever=Lever())
        m.run("M220 S200")
        m.run("KILN_CUT_CALIBRATE")
        self.assertIsNotNone(m.saved())
        lever_moves(self, m)
        self.assertAlmostEqual(m.gm.get_status(0.)["speed_factor"], 2.0)

    def test_start_by_the_lever(self):
        # In the lever's row left of X 20 (a run stopped by an error):
        # out along X at F600 first, then the usual way in
        for pos in ((-3.0, UNIT_Y - 7.5, 50., 0.), (2.0, 5.0, 50., 0.)):
            m = Machine(lever=Lever(), pos=pos)
            m.run("KILN_CUT_CALIBRATE")
            first = m.toolhead.moves[0]
            self.assertEqual(first[1][:2], (20., pos[1]))
            self.assertEqual(first[2], 10.)
            self.assertIsNotNone(m.saved())
            lever_moves(self, m)
        # Elsewhere: Y 10, X 20, then the lever's row
        m = Machine(lever=Lever(), pos=(2.0, 100., 50., 0.))
        m.run("KILN_CUT_CALIBRATE")
        row = round(UNIT_Y - 7.5, 6)
        self.assertEqual([mv[1][:2] for mv in m.toolhead.moves[:3]],
                         [(2., 10.), (20., 10.), (20., row)])
        lever_moves(self, m)


class Failures(unittest.TestCase):
    def fails(self, text, lever, deepest=None, **kw):
        m = Machine(lever=lever, **kw)
        with self.assertRaises(gcode.CommandError) as e:
            m.run("KILN_CUT_CALIBRATE")
        self.assertIn(text, str(e.exception))
        self.assertIn("Nothing was saved", str(e.exception))
        self.assertIsNone(m.saved())
        lever_moves(self, m)
        if deepest is not None:
            self.assertGreaterEqual(lever.deepest, deepest - 1e-6)
        return m

    def test_never_moves(self):
        # No deeper than the cut X the printer already uses
        self.fails("did not change", Lever(moving=False), deepest=-2.5)
        self.fails("did not change", Lever(moving=False), deepest=-2.0,
                   unit_x=0.5)

    def test_never_bottoms(self):
        # The lever moves all the way: no deeper than past (1.5) beyond
        self.fails("without bottoming out", Lever(bottom=-9.), deepest=-4.0)

    def test_touching_at_start(self):
        self.fails("already differs", Lever(touch=6.0), deepest=4.0)

    def test_too_far(self):
        # 2.0 mm deeper than the cut X in use (past raised to reach it)
        self.fails("more than 1.5 mm deeper", Lever(touch=-1.0, bottom=-4.3),
                   settings={"past": 3.0})

    def test_too_shallow(self):
        # The sensor levels off 1.1 and 2.5 mm before the cut X in use: a
        # cut there may not go through
        for bottom in (-1.2, 0.2):
            self.fails("more than 0.5 mm shallower",
                       Lever(touch=3.5, bottom=bottom))
        # Just within: cut X 0.5 mm shallower
        m = Machine(lever=Lever(touch=2.0, bottom=-1.8))
        m.run("KILN_CUT_CALIBRATE")
        self.assertAlmostEqual(m.saved()["x"], -2.0, places=3)

    def test_out_of_steps(self):
        # The scan cut short (3 steps): the run still backs off, nothing saved
        self.fails("used all its steps", Lever(), patch=[(
            "gcode_macro KILN_CUT_CALIBRATE", "range(steps)", "range(3)")])

    def test_lever_stays_down(self):
        self.fails("stuck down", Lever(stuck=True))


class Refused(unittest.TestCase):
    def refused(self, text, m):
        with self.assertRaises(gcode.CommandError) as e:
            m.run("KILN_CUT_CALIBRATE")
        self.assertIn(text, str(e.exception))
        self.assertEqual(m.toolhead.moves, [])
        self.assertEqual(m.saves, [])

    def test_filament(self):
        m = Machine()
        m.head.status["filament_detected"] = True
        self.refused("filament in the toolhead", m)

    def test_print_and_pause(self):
        for state in ("printing", "paused"):
            m = Machine()
            m.ps.status["state"] = state
            self.refused("not during a print", m)

    def test_ifs_busy(self):
        m = Machine()
        m.ifs.status["busy"] = True
        self.refused("IFS is busy", m)

    def test_bad_settings(self):
        for settings, text in (({"coarse": 0}, "coarse"),
                               ({"coarse": 0.2, "step": 0.5}, "step"),
                               ({"step": -0.1}, "step"),
                               ({"past": 9.0}, "past"),
                               ({"shallow": 2.0}, "shallow"),
                               ({"flat_steps": 0}, "flat_steps"),
                               ({"settle": 0}, "settle"),
                               ({"start_x": 30.0}, "start_x")):
            self.refused(text, Machine(settings=settings))

    def test_no_save_variables(self):
        m = Machine()
        del m.printer.objects["save_variables"]
        self.refused("needs [save_variables]", m)


class ShowReset(unittest.TestCase):
    def test_show_reset_and_cut(self):
        m = Machine(unit_x=0.5)
        self.assertEqual(m.cut_x(), -2.0)
        m.run("KILN_CUT_CALIBRATE SHOW=1")
        self.assertIn("not calibrated, cut at X -2.00", m.responds()[-1])
        # Saved without unit_x (the first rc8 build): not used
        m = Machine(unit_x=0.5, variables={"cut_calibration": {
            "x": -2.35, "bottom": -2.15, "margin": 0.2}})
        self.assertEqual(m.cut_x(), -2.0)
        m.run("KILN_CUT_CALIBRATE SHOW=1")
        self.assertIn("is not used", m.responds()[-1])
        m = Machine(unit_x=0.5, variables={"cut_calibration": {
            "x": -2.35, "bottom": -2.15, "touch": 0.4, "base": 0.6,
            "full": 0.3, "margin": 0.2, "unit_x": -2.0}})
        self.assertEqual(m.cut_x(), -2.35)
        m.run("KILN_CUT_CALIBRATE SHOW=1")
        self.assertIn("cut at X -2.35", m.responds()[-1])
        self.assertIn("unit.cfg's would be X -2.00", m.responds()[-1])
        m.run("KILN_CUT_CALIBRATE RESET=1")
        self.assertEqual(m.saves, [("cut_calibration", None)])
        self.assertEqual(m.cut_x(), -2.0)

    def test_cut_without_save_variables(self):
        m = Machine()
        del m.printer.objects["save_variables"]
        self.assertEqual(m.cut_x(), -2.5)

    def test_reset_refused_in_a_print(self):
        cal = {"x": -2.6, "unit_x": -2.5}
        for state in ("printing", "paused"):
            m = Machine(variables={"cut_calibration": dict(cal)})
            m.ps.status["state"] = state
            with self.assertRaises(gcode.CommandError):
                m.run("KILN_CUT_CALIBRATE RESET=1")
            self.assertEqual(m.saves, [])
            self.assertEqual(m.cut_x(), -2.6)


# The cut before issue #120's change (5c808744^), for the byte-for-byte check
STOCK_REV = "5c808744^"


def stock_ifs_cfg():
    """ifs.cfg before issue #120 from git, or None (no history here)"""
    try:
        text = subprocess.run(
            ["git", "-C", REPO, "show", STOCK_REV + ":klipper/ad5x/ifs.cfg"],
            capture_output=True, text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    path = os.path.join(os.environ.get("TMPDIR", "/tmp"),
                        "test_cut_calibrate_ifs_%d.cfg" % os.getpid())
    with open(path, "w") as f:
        f.write(text)
    return path


class Fallback(unittest.TestCase):
    """No usable calibration: cut_gcode renders exactly the stock cut"""
    CASES = (
        ("no variables file", None, True),
        ("empty file", {}, False),
        ("None (after RESET=1)", {"cut_calibration": None}, False),
        ("no unit_x (first rc8 build)", {"cut_calibration": {"x": -2.6}},
         False),
        ("stale unit_x", {"cut_calibration": {"x": -2.6, "unit_x": -9.0}},
         False),
        ("1.6 mm too deep", {"cut_calibration": {"x": -1.6, "unit_x": "U"}},
         False),
        ("0.6 mm too shallow", {"cut_calibration": {"x": 0.6, "unit_x": "U"}},
         False),
        ("not a number", {"cut_calibration": {"x": "-2.6", "unit_x": "U"}},
         False),
        ("not a dict", {"cut_calibration": -2.6}, False),
    )

    def render(self, unit_x, variables, drop, ifs_cfg=None):
        if variables:
            # "U": measured against this cut X, x relative to it
            variables = {k: (dict(v, unit_x=unit_x - 2.5,
                                  x=unit_x - 2.5 + v["x"])
                             if isinstance(v, dict) and v.get("unit_x") == "U"
                             and not isinstance(v["x"], str) else
                             dict(v, unit_x=unit_x - 2.5)
                             if isinstance(v, dict) and v.get("unit_x") == "U"
                             else v) for k, v in variables.items()}
        m = Machine(unit_x=unit_x, variables=variables, ifs_cfg=ifs_cfg)
        if drop:
            del m.printer.objects["save_variables"]
        return m.cut_text(), m

    def test_same_as_without_calibration(self):
        stock = stock_ifs_cfg()
        try:
            for unit_x in (0.0, 0.5, -1.25, 1, 0.3):
                ref, _ = self.render(unit_x, None, True)
                self.assertIn("G1 X%s F600" % (unit_x - 2.5,), ref)
                for name, variables, drop in self.CASES:
                    text, m = self.render(unit_x, variables, drop)
                    self.assertEqual(text, ref, "%s, unit_x %s"
                                     % (name, unit_x))
                    if stock:
                        old, _ = self.render(unit_x, variables, drop, stock)
                        self.assertEqual(text, old, "%s vs %s, unit_x %s"
                                         % (name, STOCK_REV, unit_x))
        finally:
            if stock:
                os.unlink(stock)

    def test_limits_follow_settings(self):
        # A wider window in local.cfg lets a deeper result through
        cal = {"cut_calibration": {"x": -4.1, "unit_x": -2.5}}
        m = Machine(variables=cal, settings={"window": 2.0})
        self.assertEqual(m.cut_x(), -4.1)

    def test_calibrated_x_format(self):
        # 1e-05 would be sent as "X1e-05" (X1, E-05): always %.3f
        m = Machine(unit_x=2.5, variables={"cut_calibration": {
            "x": 1e-05, "unit_x": 0.0}})
        self.assertIn("G1 X0.000 F600", m.cut_text())
        self.assertEqual(m.cut_x(), 0.0)
        m = Machine(variables={"cut_calibration": {
            "x": -2.7, "unit_x": -2.5}})
        self.assertIn("G1 X-2.700 F600", m.cut_text())


if __name__ == "__main__":
    unittest.main()
