#!/usr/bin/env python3
"""Run KILN_CUT_CALIBRATE (klipper/ad5x/ad5x.cfg, the cut depth
calibration of issue #120) and ifs.cfg's cut_gcode through Klipper's own
gcode_macro and gcode_move, with a stand-in cutter lever, and check:

- the sensor reading: _KILN_CUT_CAL's coefficients are Klipper's Generic
  3950 at the default pullup, and the "temperature" turned back into the
  raw ADC value matches the ADC within 1e-4 over 0.01-0.999;
- the stand-in lever gives the readings measured on a printer (issue
  #120), and the calibration finds that printer's cut (X -1.5 works there,
  X -2.4 skipped), also at other gains and turned round;
- the head never goes deeper than unit.cfg's cut nor than the standard
  one (X -2.5), and no such X is saved; every move in the lever's row is
  X only, at F300 (in) or F600 (out); the run ends at Y 10 with X homed
  again and the limits and the G-code state back, whatever happened;
- what is not a lever's curve is refused with the head backed off and
  nothing saved: no sensor, one at the end of its range or unsteady, a
  lever blocked half way, a jump, a slip, a lever that stays down;
- an error in the middle of the run: _KILN_CUT_CAL_GUARD's macro takes the
  head off the lever;
- MEASURE=1 and SAVE=0 save nothing, MEASURE=1 prints every reading;
- a few hundred printers drawn at random (Simulation);
- refused before any move: filament in the toolhead, a print or a pause,
  the IFS busy, bad settings; homes first when not homed;
- SHOW=1 and RESET=1; cut_gcode cuts at the calibrated X when one is
  saved and at unit.cfg's cut_x_offset - 2.5 otherwise (also after RESET);
- cut_gcode's fallback is the stock move, the full rendered G-code
  unchanged (no variables file, an empty one, None, a result measured
  against another cut_x_offset or without one, out of its limits, not a
  number), and the calibrated X is sent as %.3f (never an exponent).

usage: test_cut_calibrate.py <path to klipper/klippy>
       test_cut_calibrate.py <path to klipper/klippy> --simulate N [SEED]
         N random printers near the two measured ones, N far from them and
         N/4 broken ones, and the numbers

The toolhead only records moves; M400, G4, RESPOND (recorded), M106,
SET_FILAMENT_SENSOR and M83/G1 E are as Klipper's or no-ops;
SET_VELOCITY_LIMIT sets the limits printer.toolhead reports; SAVE_VARIABLE
parses its value as Klipper's save_variables does (without a file). The
lever's shape is known from two printers, from one down to X 2.7, from the
other down to X -1.15, where the sensor's range ends; past that it is drawn
on, and where the lever really stops nobody has seen. The other printers
are made up.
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


def fitted(n, x0, k):
    """The rise of the reading over the head's X, fitted to issue #120's
    readings (X 12 to 2.7): k / (x - x0)^n, 0 where the lever is touched"""
    return lambda x: k * (max(x - x0, 0.05) ** -n - (12. - x0) ** -n)


# Fits to those readings (rms 0.0002 to 0.0005): they agree up to X 2.7 and
# reach the end of the sensor's range between X -0.1 and -1.7
CURVES = {n: fitted(n, x0, k) for n, x0, k in (
    (1.2, -1.35, 0.663), (1.6, -2.60, 1.69), (2.0, -3.85, 4.84),
    (2.8, -6.35, 51.5), (3.2, -7.60, 186.), (4.0, -10.15, 2.85e3),
    (4.8, -12.75, 5.26e4))}

# A second printer, measured with MEASURE=1 on 2027-01-01 (X, reading; rest
# 0.4851). Its cut is at X -2.0 and works; the scan ended at the end of the
# sensor's range. Both printers' readings fit the same shape (n 4.4); the
# second's, used down to X 2.7 only, give that end within 0.05 mm
SECOND_REST = 0.4851
SECOND = [tuple(map(float, p.split())) for p in """
    14.00 0.4855  13.50 0.4854  13.00 0.4852  12.50 0.4853  12.00 0.4854
    11.50 0.4866  11.00 0.4882  10.50 0.4893  10.00 0.4914  9.50 0.4936
    9.00 0.4956  8.50 0.4978  8.00 0.5013  7.50 0.5042  7.00 0.5081
    6.50 0.5131  6.00 0.5182  5.50 0.5240  5.00 0.5317  4.50 0.5403
    4.00 0.5510  3.80 0.5553  3.60 0.5603  3.40 0.5655  3.20 0.5715
    3.00 0.5775  2.80 0.5847  2.60 0.5918  2.40 0.6001  2.20 0.6085
    2.00 0.6184  1.90 0.6227  1.80 0.6285  1.70 0.6340  1.60 0.6398
    1.50 0.6454  1.40 0.6517  1.30 0.6583  1.20 0.6653  1.10 0.6721
    1.00 0.6789  0.90 0.6878  0.85 0.6914  0.80 0.6958  0.75 0.6996
    0.70 0.7039  0.65 0.7078  0.60 0.7125  0.55 0.7173  0.50 0.7223
    0.45 0.7275  0.40 0.7326  0.35 0.7377  0.30 0.7428  0.25 0.7477
    0.20 0.7532  0.15 0.7594  0.10 0.7653  0.05 0.7714  0.00 0.7775
    -0.05 0.7837  -0.10 0.7897  -0.15 0.7960  -0.20 0.8026  -0.25 0.8097
    -0.30 0.8174  -0.35 0.8244  -0.40 0.8322  -0.45 0.8399  -0.50 0.8476
    -0.55 0.8550  -0.60 0.8632  -0.65 0.8722  -0.70 0.8814  -0.75 0.8902
    -0.80 0.8994  -0.85 0.9088  -0.90 0.9181  -0.95 0.9271  -1.00 0.9367
    -1.05 0.9483  -1.10 0.9593  -1.15 0.9703
""".strip().replace("\n", "  ").split("  ") if p.strip()]


def second(x):
    """The second printer's rise over X: its readings, on past the last one
    as the fit goes (b 0.4742, x0 -10.85)"""
    def fit(x):
        return 1.09e4 * max(x + 10.85, 0.05) ** -4.4
    if x >= SECOND[0][0]:
        return 0.
    for (x1, v1), (x2, v2) in zip(SECOND, SECOND[1:]):
        if x >= x2:
            return v1 + (v2 - v1) * (x1 - x) / (x1 - x2) - SECOND_REST
    x2, v2 = SECOND[-1]
    return v2 - SECOND_REST + fit(x) - fit(x2)


CURVES[4.4] = fitted(4.4, -11.45, 1.202e4)
CURVES["second"] = second


class Lever:
    """The cutter lever as the Hall sensor sees it: `base` until the head
    touches it, then the measured curve, moved by `shift` mm and times
    `gain`, until the lever's stop at `bottom` (it gives by `soft` of what
    the head pushes on) or the end of the sensor's range. fault: what is
    broken, from X `at` on."""
    def __init__(self, n=3.2, shift=0., gain=1., base=0.4947, bottom=-1.5,
                 top=0.9985, low=0.0015, soft=0.02, noise=0.0002, drift=0.,
                 back=0., fault=None, at=0., size=0., seed=1):
        self.curve = CURVES[n]
        self.shift, self.gain, self.base = shift, gain, base
        self.bottom, self.top, self.low = bottom, top, low
        self.soft, self.noise, self.drift = soft, noise, drift
        self.back = back
        self.fault, self.at, self.size = fault, at, size
        self.rng = random.Random(seed)
        self.deepest = 99.
        self.last = None
        self.hit = False
        self.samples = 0

    def clean(self, x):
        """The reading at X without noise, drift and faults"""
        if x < self.bottom:
            x = self.bottom - self.soft * (self.bottom - x)
        v = self.base + self.gain * max(0., self.curve(x - self.shift))
        return min(max(v, self.low), self.top)

    def visible_end(self, rail=0.03):
        """Where the reading can show the lever's end: its stop, or the
        sensor within `rail` of its range's end before that"""
        x = 14.
        while x > self.bottom:
            if not (max(rail, self.low) < self.clean(x)
                    < min(1. - rail, self.top)):
                return x
            x -= 0.005
        return self.bottom

    def adc(self, x):
        self.deepest = min(self.deepest, x)
        self.samples += 1
        fault, v = self.fault, None
        if x <= self.at:
            first, self.hit = not self.hit, True
            if fault == "glitch" and first:
                v = self.clean(x) + self.size
            elif fault == "block":
                x = self.at
            elif fault == "jump":
                v = self.top
        if self.hit and fault == "slip":
            # The head lost `size` mm against the lever
            x += self.size
        if self.hit and fault == "freeze":
            v = self.last
        if self.hit and fault == "down":
            x = min(x, self.at)
        if fault == "missing":
            v = self.base
        elif fault == "railed":
            v = self.top
        elif fault == "floating":
            v = self.rng.uniform(0.3, 0.7)
        if v is None:
            # `back`: play that the lever takes up late
            v = self.clean(x + self.back) + self.drift * self.samples / 90.
            if self.noise and fault != "missing":
                v += self.rng.gauss(0., self.noise)
        self.last = v = min(max(v, 0.0005), 0.9995)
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
        self.unit_x = unit_x - 2.5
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
                      ("UPDATE_DELAYED_GCODE", self.arm),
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
        self.guard = p.objects["gcode_macro"].load_template(
            wrap("delayed_gcode _KILN_CUT_CAL_GUARD"), "gcode")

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

    def arm(self, gcmd):
        assert gcmd.get("ID") == "_KILN_CUT_CAL_GUARD"
        self.armed = gcmd.get_float("DURATION") > 0.

    def run(self, script):
        """A console command, then the delayed_gcode it set (klippy renders
        that one while the command still runs: it may only name a macro)"""
        mark = len(self.toolhead.moves)
        self.armed = False
        try:
            self.gcode.run_script_from_command(script)
        finally:
            if self.armed:
                self.gcode.run_script_from_command(self.guard.render())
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
        for adc in [i / 100. for i in range(1, 100)] + [0.998, 0.999]:
            m = Machine(lever=Lever(fault="missing", base=adc))
            m.macros["_KILN_CUT_CAL"].variables["state"] = "base"
            m.run("_KILN_CUT_CAL_READ")
            v = m.macros["_KILN_CUT_CAL"].variables["v"]
            self.assertAlmostEqual(v, adc, delta=1.1e-4, msg="adc %s" % adc)


STD_X = -2.5        # the standard cut


def lever_moves(test, m):
    """Every move in the lever's row (Y < 10) left of X 20 is X only, in at
    F300 (F600 to the scan's start) and out at F600, never past the limit;
    every move within _KILN_BOX_MOTION's 5000 mm/s^2 (the print's 10000
    before); the run ends at Y 10 with X homed again and the limits back"""
    limit = max(m.unit_x, STD_X)
    for start, end, speed, accel in m.toolhead.moves:
        test.assertLessEqual(accel, 5000.)
        if min(start[1], end[1]) < 10.:
            test.assertGreaterEqual(end[0], limit - 1e-6)
            if min(start[0], end[0]) < 20.:
                test.assertEqual(start[1:], end[1:])
                out = end[0] > start[0] or start[0] == 20.
                test.assertAlmostEqual(speed, 10. if out else 5.)
    # Off the lever to X 20, out to Y 10, then X homed again (220)
    test.assertEqual(m.homed_axes[-1], "X")
    test.assertEqual(round(m.toolhead.pos[0], 6), 220.)
    test.assertEqual(round(m.toolhead.pos[1], 6), 10.)
    test.assertEqual(m.toolhead.limits, PRINT_LIMITS)
    test.assertEqual(m.macros["_KILN_CUT_CAL"].variables["state"], "idle")
    # Every X sent is a plain number (an exponent would read as E)
    test.assertEqual(m.toolhead.pos[3], 0.)


class Calibrate(unittest.TestCase):
    # Issue #120's printer: the head's X and the raw reading
    MEASURED = ((15.0, 0.49463), (12.0, 0.49506), (10.0, 0.50037),
                (7.8, 0.5105), (7.0, 0.5163), (6.0, 0.52488), (5.6, 0.5293),
                (4.0, 0.55421), (3.0, 0.57854), (2.7, 0.58758))

    def found(self, lever, margin=0.2, **kw):
        m = Machine(lever=lever, **kw)
        m.run("KILN_CUT_CALIBRATE")
        cal = m.saved()
        self.assertIsNotNone(cal, m.responds())
        self.assertAlmostEqual(cal["bottom"], lever.visible_end(), delta=0.1)
        self.assertAlmostEqual(
            cal["x"], max(min(cal["bottom"] - margin, -1.5 if cal["end"]
                              == "range" else 0.), m.unit_x, STD_X), places=3)
        # Measured against unit.cfg's cut X
        self.assertAlmostEqual(cal["unit_x"], m.unit_x, places=6)
        self.assertGreaterEqual(lever.deepest, lever.visible_end() - 0.25)
        lever_moves(self, m)
        # The swap's cut now pushes to the calibrated X
        self.assertEqual(m.cut_x(), round(cal["x"], 6))
        return m, cal

    def nothing(self, text, lever, **kw):
        """The scan ends without a result, and that is no failure"""
        m = Machine(lever=lever, **kw)
        m.run("KILN_CUT_CALIBRATE")
        self.assertEqual(m.saves, [])
        self.assertIn(text, m.responds()[-1])
        lever_moves(self, m)
        return m

    def test_stand_in_is_the_measured_curve(self):
        for n in [n for n in CURVES if n != "second"]:
            lever = Lever(n=n)
            for x, v in self.MEASURED:
                self.assertAlmostEqual(lever.clean(x), v, delta=0.002,
                                       msg="n %s X %s" % (n, x))

    def test_the_printer_of_issue_120(self):
        # X -1.5 works there, X -2.4 skipped. Whichever fit goes on right
        # past X 2.7, and with offset 0.1 (its unit.cfg then) or 1.0
        for n in (2.8, 3.2, 4.0, 4.4, 4.8):
            m, cal = self.found(Lever(n=n, bottom=-1.8), unit_x=0.1)
            self.assertTrue(-2.0 < cal["x"] <= -1.5, (n, cal))
            self.assertEqual(cal["end"], "range")
        self.assertIn("end of its range", m.responds()[-1])
        self.assertIn("saved. It was at X -2.40", m.responds()[-1])
        # Offset 1.0: no deeper than X -1.5
        m, cal = self.found(Lever(n=2.8, bottom=-1.8), unit_x=1.0)
        self.assertEqual(cal["x"], -1.5)

    def test_the_second_printer(self):
        lever = Lever(n="second", base=SECOND_REST, bottom=-2.2)
        for x, v in SECOND:
            self.assertAlmostEqual(lever.clean(x), v, delta=0.0006)
        m, cal = self.found(lever, unit_x=0.5)
        # As on the printer: the same end, the same cut
        self.assertAlmostEqual(cal["bottom"], -1.15, delta=0.051)
        self.assertEqual((cal["end"], cal["x"]), ("range", -1.5))

    def test_stop_before_the_sensors_end(self):
        for kw in ({"gain": 0.4}, {"gain": -0.4}, {"gain": 0.6, "top": 0.89},
                   {"bottom": -1.1, "gain": 0.8}, {"gain": 0.5, "shift": 0.3},
                   {"gain": 0.5, "noise": 0.0006}):
            m, cal = self.found(Lever(**dict({"bottom": -1.6}, **kw)))
            self.assertEqual(cal["end"], "stop")
            self.assertIn("the lever stops at X", m.responds()[-1])

    def test_end_near_the_limit(self):
        # The X saved is not deeper than unit.cfg's cut or the standard one
        m, cal = self.found(Lever(gain=0.5, bottom=-2.3))
        self.assertEqual(cal["x"], -2.5)
        m, cal = self.found(Lever(gain=0.5, bottom=-2.3), unit_x=-1.0)
        self.assertEqual(cal["x"], -2.5)
        m, cal = self.found(Lever(gain=0.5, bottom=-1.8), unit_x=0.5)
        self.assertEqual(cal["x"], -2.0)

    def test_still_moving_at_the_cut(self):
        m = self.nothing("still moves at X -2.50",
                         Lever(gain=0.3, bottom=-4.0))
        self.assertIn("the cut stays at X -2.50", m.responds()[-1])
        self.nothing("still moves at X -2.00", Lever(gain=0.3, bottom=-4.0),
                     unit_x=0.5)
        m = self.nothing("still moves at X -2.50",
                         Lever(gain=0.3, bottom=-4.0), unit_x=-1.0)
        self.assertIn("the cut stays at X -3.50", m.responds()[-1])
        # A calibration saved before stays, and is the one named
        cal = {"x": -2.35, "bottom": -2.15, "unit_x": -2.5}
        m = self.nothing("the cut stays at X -2.35",
                         Lever(gain=0.3, bottom=-4.0),
                         variables={"cut_calibration": dict(cal)})
        self.assertEqual(m.saved(), cal)

    def test_measure(self):
        for how in ("MEASURE=1", "MEASURE=1 SAVE=1", "SAVE=0 VERBOSE=1"):
            m = Machine(lever=Lever())
            m.run("KILN_CUT_CALIBRATE " + how)
            self.assertEqual(m.saves, [])
            self.assertIn("Only measured: Nothing was saved",
                          m.responds()[-1])
            table = [r for r in m.responds() if r.startswith("X ")]
            cells = [c for r in table for c in r[2:].split(" | ")]
            trace = m.macros["_KILN_CUT_CAL"].variables["trace"]
            self.assertEqual(cells, ["%.2f %.4f" % tuple(t) for t in trace])
            self.assertEqual(trace[0][0], 14.0)
            self.assertLess(len(table), 15)
            lever_moves(self, m)
            self.assertEqual(m.cut_x(), -2.5)
        # About a minute: 0.6 s and a short move for each reading
        m = Machine(lever=Lever(gain=0.3, bottom=-4.0))
        m.run("KILN_CUT_CALIBRATE MEASURE=1")
        self.assertLessEqual(len(m.macros["_KILN_CUT_CAL"]
                                 .variables["trace"]), 100)

    def test_margin(self):
        m, cal = self.found(Lever(), margin=0.2)
        m = Machine(lever=Lever())
        m.run("KILN_CUT_CALIBRATE MARGIN=0.05")
        self.assertAlmostEqual(m.saved()["x"], min(
            m.saved()["bottom"] - 0.05, -1.5), places=3)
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
        for pos in ((-2.0, UNIT_Y - 7.5, 50., 0.), (2.0, 5.0, 50., 0.)):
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

    def test_old_settings_in_local_cfg(self):
        # Names of v1.3.1's scan (issue #120's printer has start_x 8)
        self.found(Lever(), settings={"start_x": 8.0, "past": 1.5,
                                      "coarse": 0.2, "step": 0.1,
                                      "flat_steps": 2, "flat_min": 0.001})


class Failures(unittest.TestCase):
    def fails(self, text, lever, deepest=None, **kw):
        m = Machine(lever=lever, **kw)
        with self.assertRaises(gcode.CommandError) as e:
            m.run("KILN_CUT_CALIBRATE")
        self.assertIn(text, str(e.exception))
        self.assertIn("Nothing was saved, the cut stays at X",
                      str(e.exception))
        self.assertEqual(m.saves, [])
        lever_moves(self, m)
        self.assertEqual(m.homed_axes, ["X"])       # the guard did nothing
        if deepest is not None:
            self.assertGreaterEqual(lever.deepest, deepest - 1e-6)
        return m

    def test_no_sensor(self):
        # Never near the lever's end, or not near the lever at all
        self.fails("does not see the lever", Lever(fault="missing"), 2.0)
        self.fails("the lever is down or the sensor is not connected",
                   Lever(fault="railed"), 20.)
        self.fails("unsteady", Lever(fault="floating"), 20.)

    def test_weak_sensor(self):
        self.fails("too little", Lever(gain=0.1, noise=0.0008, bottom=-4.0))

    def test_touching_at_start(self):
        self.fails("already differs", Lever(fault="jump", at=15.), 14.0)

    def test_blocked_lever(self):
        self.fails("something may block it", Lever(fault="block", at=3.0), 2.0)
        self.fails("may not go through", Lever(fault="block", at=0.8), 0.5)

    def test_jump(self):
        self.fails("jumped", Lever(fault="jump", at=0.5), 0.3)
        self.fails("jumped", Lever(fault="glitch", at=0.5, size=0.4), 0.3)

    def test_slip(self):
        self.fails("slipped", Lever(fault="slip", at=-1.0, size=0.8), -1.1)

    def test_frozen_sensor(self):
        self.fails("did not go back", Lever(fault="freeze", at=-1.2), -1.5)

    def test_lever_stays_down(self):
        self.fails("stuck down", Lever(fault="down", at=-1.2))

    def test_table_with_a_failure(self):
        m = Machine(lever=Lever(fault="slip", at=-1.0, size=0.8))
        with self.assertRaises(gcode.CommandError):
            m.run("KILN_CUT_CALIBRATE MEASURE=1")
        self.assertTrue(any("ended by slip" in r for r in m.responds()))

    def test_out_of_steps(self):
        # The scan cut short (3 steps): the run still backs off
        self.fails("used all its steps", Lever(), patch=[(
            "gcode_macro KILN_CUT_CALIBRATE", "range(steps)", "range(3)")])

    def test_error_in_the_lever(self):
        # A command fails in the middle of the scan: klippy drops the rest
        # of the run, the guard takes the head out
        m = Machine(lever=Lever(), patch=[(
            "gcode_macro _KILN_CUT_CAL_LEAVE", "G90", "NO_SUCH\n"
            "{action_raise_error('broken')}\nG90")])
        m.run("M220 S150")
        with self.assertRaises(gcode.CommandError) as e:
            m.run("KILN_CUT_CALIBRATE")
        self.assertIn("broken", str(e.exception))
        self.assertLess(m.lever.deepest, -1.)
        self.assertEqual(m.saves, [])
        self.assertIn("the head is off the cutter lever", m.responds()[-1])
        lever_moves(self, m)
        self.assertAlmostEqual(m.gm.get_status(0.)["speed_factor"], 1.5)

    def test_guard_only_names_a_macro(self):
        # Rendered while the run still goes on: no state may be read there
        m = Machine()
        self.assertEqual(m.guard.render().split(), ["_KILN_CUT_CAL_RESCUE"])
        self.assertEqual(m.run("_KILN_CUT_CAL_RESCUE"), [])


def draw_near(rng):
    """A printer like the two measured ones. They differ by 0.3 mm or 5 %
    in the reading; drawn here: up to 0.5 mm and 15 %. Guessed: the lever's
    stop, up to 0.9 mm past the end of the sensor's range (the first
    printer skips 0.9 mm past it, the second cuts well 0.85 mm past it;
    nobody has seen the stop itself)"""
    lever = Lever(n=rng.choice((4.4, "second")), shift=rng.uniform(-0.5, 0.5),
                  gain=rng.uniform(0.85, 1.15), base=rng.uniform(0.475, 0.505),
                  bottom=-9., top=rng.uniform(0.985, 0.9985),
                  soft=rng.uniform(0., 0.1), noise=10 ** rng.uniform(-4., -3.4),
                  drift=rng.uniform(-0.002, 0.002), back=rng.uniform(0., 0.1),
                  seed=rng.random())
    lever.low = 1. - lever.top
    lever.bottom = lever.visible_end() - rng.uniform(0., 0.9)
    return lever, rng.choice((0., 0., 0., 0.5))


def draw(rng, fault=None):
    """A printer far from the two measured: the curve moved, scaled and
    drawn on in other ways; the lever's stop anywhere around the cut;
    noise, drift, play"""
    base = rng.uniform(0.44, 0.55)
    kw = dict(n=rng.choice(sorted(CURVES, key=str)),
              shift=rng.uniform(-1.0, 1.0),
              gain=rng.uniform(0.35, 1.6) * rng.choice((1, 1, 1, -1)),
              base=base, bottom=rng.uniform(-3.0, -0.8),
              top=rng.uniform(0.93, 0.9985), soft=rng.uniform(0., 0.1),
              noise=10 ** rng.uniform(-4.3, -3.2),
              drift=rng.uniform(-0.006, 0.006), back=rng.uniform(0., 0.1),
              fault=fault, seed=rng.random())
    kw["low"] = 1. - kw["top"]
    if fault:
        kw["at"] = rng.uniform(-1.5, 8.0)
        kw["size"] = {"glitch": rng.choice((-1, 1)) * rng.uniform(0.01, 0.4),
                      "slip": rng.choice((0.4, 0.8, 1.6))}.get(fault, 0.)
    return Lever(**kw), rng.choice((0., 0., 0., 0.5, 1.0, -0.5))


FAULTS = ("missing", "railed", "floating", "freeze", "down", "jump",
          "glitch", "slip", "block")


def one(rng, machines, fault=None, near=False):
    """One printer calibrated: what came out, as a dict"""
    lever, unit_x = draw_near(rng) if near else draw(rng, fault)
    m = machines.get(unit_x)
    if m is None:
        m = machines[unit_x] = Machine(unit_x=unit_x)
    m.lever = m.printer.objects["temperature_sensor cutValue"].lever = lever
    m.toolhead.moves, m.calls, m.saves, m.homed_axes = [], [], [], []
    m.sv.status["variables"] = {}
    m.toolhead.pos = [110., 110., 50., 0.]
    m.gm.reset_last_position()
    error = ""
    try:
        m.run("KILN_CUT_CALIBRATE")
    except gcode.CommandError as e:
        error = str(e)
    lever_moves(unittest.TestCase(), m)
    # In the head's X: the lever takes up its play first
    end, cal = lever.visible_end() - lever.back, m.saved()
    limit = max(m.unit_x, STD_X)
    return dict(lever=lever, unit_x=m.unit_x, limit=limit, end=end,
                deepest=lever.deepest, cal=cal, error=error, fault=fault,
                readings=len(m.macros["_KILN_CUT_CAL"].variables["trace"]),
                why=m.macros["_KILN_CUT_CAL"].variables["fail"],
                over=end - lever.deepest)


def wrong(r):
    """What must never happen, as text ("" none). One wrong reading that
    looks just like the curve can't be told from it, so a broken printer's
    result is only held to the limits; a healthy one's also to the end"""
    if r["deepest"] < r["limit"] - 1e-6:
        return "pushed past the limit"
    if r["cal"] and r["cal"]["x"] < r["limit"] - 1e-6:
        return "saved a cut past the limit"
    if r["cal"] and r["cal"]["x"] > max(r["unit_x"], STD_X + 1.5) + 1e-6:
        return "saved a cut too far out"
    # (a lever that stays hardly pressed, under 0.03, can't be seen; `hit`:
    # the scan went as far as the fault)
    lever = r["lever"]
    if r["cal"] and (r["fault"] in ("missing", "railed", "floating")
                     or r["fault"] == "freeze" and lever.hit
                     or r["fault"] == "down" and lever.hit and
                     abs(lever.clean(lever.at) - lever.base) > 0.03):
        return "saved with a broken sensor"
    if r["fault"] is None and r["over"] > 0.3:
        return "pushed %.2f mm past the end" % r["over"]
    if r["fault"] is None and r["cal"] and \
            abs(r["cal"]["bottom"] - r["end"]) > 0.2:
        return "end found %.2f mm off" % (r["cal"]["bottom"] - r["end"])
    return ""


class Simulation(unittest.TestCase):
    def test_random_printers(self):
        rng, machines, saved = random.Random(120), {}, 0
        for i in range(80):
            r = one(rng, machines, near=i % 2 == 0)
            self.assertEqual(wrong(r), "", vars(r["lever"]))
            saved += r["cal"] is not None
        self.assertGreater(saved, 30)
        for fault in FAULTS:
            for _ in range(3):
                r = one(rng, machines, fault)
                self.assertEqual(wrong(r), "", vars(r["lever"]))


def simulate(count, seed=1):
    """N random printers and the numbers; 1 if a rule was broken"""
    def stats(name, values):
        v = sorted(values)
        if v:
            print("  %-34s %+.3f / %+.3f / %+.3f / %+.3f / %+.3f" % (
                (name,) + tuple(v[min(len(v) - 1, int(len(v) * q))]
                                for q in (0., .05, .5, .95, 1.))))
    rng, machines, bad = random.Random(seed), {}, 0
    for kind in ("near the two measured", "far from them", "broken"):
        runs = [one(rng, machines, FAULTS[i % len(FAULTS)]
                    if kind == "broken" else None, kind.startswith("near"))
                for i in range(count // 4 if kind == "broken" else count)]
        print("%d printers, %s" % (len(runs), kind))
        ends = {}
        for r in runs:
            k = (r["fault"] or "", "saved " + r["cal"]["end"] if r["cal"]
                 else r["why"] if r["why"] not in ("stop", "range")
                 else "refused after " + r["why"])
            ends[k] = ends.get(k, 0) + 1
            text = wrong(r)
            if text:
                bad += 1
                print("WRONG: %s: %s" % (text, {
                    k: v for k, v in dict(vars(r["lever"]), **r).items()
                    if k not in ("lever", "curve", "rng")}))
        for k, n in sorted(ends.items()):
            print("  %-9s %-22s %d" % (k + (n,)))
        cals = [r for r in runs if r["cal"]]
        print("  mm: least / 5 % / middle / 95 % / most")
        stats("end found - end the sensor shows",
              [r["cal"]["bottom"] - r["end"] for r in cals])
        for end in ("stop", "range"):
            stats("cut saved - lever's stop (%s)" % end,
                  [r["cal"]["x"] - r["lever"].bottom + r["lever"].back
                   for r in cals
                   if r["cal"]["end"] == end])
        stats("cut saved", [r["cal"]["x"] for r in cals])
        stats("pushed past that end", [r["over"] for r in runs])
        stats("deepest X - limit", [r["deepest"] - r["limit"] for r in runs])
        stats("readings", [r["readings"] for r in runs])
    print("%d broke a rule" % bad)
    return 1 if bad else 0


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
        for settings, text in (({"from_x": 4.0}, "from_x"),
                               ({"from_x": 30.0}, "from_x"),
                               ({"shallow": 2.5}, "shallow"),
                               ({"window": -1}, "window"),
                               ({"change": 0}, "change"),
                               ({"min_rise": 0}, "min_rise"),
                               ({"flat": 1.0}, "flat"),
                               ({"rail": 0}, "rail"),
                               ({"steep": 0}, "steep"),
                               ({"settle": 0}, "settle")):
            self.refused(text, Machine(settings=settings))

    def test_no_save_variables(self):
        m = Machine()
        del m.printer.objects["save_variables"]
        self.refused("needs [save_variables]", m)
        m.run("KILN_CUT_CALIBRATE MEASURE=1")       # saves nothing

    def test_cut_far_out(self):
        self.refused("too far out", Machine(unit_x=4.0))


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
        ("1.6 mm too shallow", {"cut_calibration": {"x": 1.6, "unit_x": "U"}},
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
    if len(sys.argv) > 2 and sys.argv[1] == "--simulate":
        sys.exit(simulate(int(sys.argv[2]), *map(int, sys.argv[3:4])))
    unittest.main()
