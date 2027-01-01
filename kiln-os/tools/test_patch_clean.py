#!/usr/bin/env python3
"""The setup wizard's nozzle cleaning between Z offset test patches on the
AD5X: setup.cfg's patch_clean_gcode with ad5x.cfg's _KILN_PATCH_* macros,
rendered and run on a small stand-in of Klipper's G-code state.

usage: test_patch_clean.py

Checks the way into and out of the purge box (lifted first, never in X
while in the box column, no patch crossed at print height), the filament
pushed and pulled, and that the G-code offset, modes, speed factors and
velocity limits are the same after it.
"""
import ast
import os
import sys
import unittest

from jinja2.sandbox import SandboxedEnvironment

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_print_temps import (
    ActionError, KLIPPER, load_section, raise_error)

BASE = os.path.join(KLIPPER, "ad5x", "ad5x.cfg")
QUICK = os.path.join(KLIPPER, "ad5x", "macros", "quick_actions.cfg")
SETUP = os.path.join(KLIPPER, "ad5x", "setup.cfg")
MACROS = ("_KILN_PATCH_BOX", "_KILN_PATCH_PURGE", "_KILN_PATCH_COOL",
          "_KILN_PATCH_WIPE", "_KILN_LEAVE_BOX", "_KILN_PAUSE_TO_BOX",
          "_KILN_BOX_MOTION", "_PURGE_WIPE", "_NOZZLE_BRUSH")
LIMITS = {"max_velocity": 600., "max_accel": 20000.,
          "square_corner_velocity": 8., "minimum_cruise_ratio": .5}


class Pos:
    def __init__(self, xyz):
        self.x, self.y, self.z = xyz


class Printer:
    """Parked behind a patch as the wizard leaves the head: Z10.2, 1 mm
    pulled back, G90 M83, the live Z offset 0.07."""

    def __init__(self, material="PETG", z=10.2, target=240., temp=240.,
                 filament=True, y=215.):
        self.pos, self.offset = [107.5, y, z], .07
        self.e, self.e_moves, self.path = -1., [], []
        self.rel, self.rel_e, self.speed, self.flow = False, True, .9, 1.1
        self.limits, self.accels = dict(LIMITS), []
        self.material, self.target, self.temp = material, target, temp
        self.filament, self.fan, self.dwell = filament, .2, 0.
        self.saved, self.lines, self.vars = {}, [], {}
        for name in MACROS:
            sec = load_section(BASE, "gcode_macro " + name)
            self.vars[name] = {k[9:]: ast.literal_eval(v)
                               for k, v in sec.items()
                               if k.startswith("variable_")}
        self.purge = {k[9:]: ast.literal_eval(v) for k, v in load_section(
            QUICK, "gcode_macro PURGE_FILAMENT").items()
            if k.startswith("variable_")}

    def modes(self):
        return (self.offset, self.rel, self.rel_e, self.speed, self.flow,
                self.limits, self.fan, self.target)

    def status(self):
        printer = {
            "toolhead": dict(self.limits, position=Pos(self.pos),
                             homed_axes="xyz"),
            "gcode_move": {"gcode_position": Pos(self.pos)},
            "extruder": {"target": self.target, "temperature": self.temp},
            "configfile": {"settings": {
                "printer": LIMITS, "extruder": {"min_extrude_temp": 170}}},
            "filament_switch_sensor toolhead": {
                "enabled": True, "filament_detected": self.filament},
            "fan_generic fanM106": {"speed": self.fan},
            "ad5x_setup": {"zoffset_plan": {"material": self.material}},
            "gcode_macro _PURGE_BOX_POS": {"x": 52.5, "y": 229., "dx": 0.,
                                           "dy": 0.},
            "gcode_macro PURGE_FILAMENT": self.purge}
        for name, v in self.vars.items():
            printer["gcode_macro " + name] = v
        return printer

    def run(self, script):
        for line in script.splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                self.line(line)

    def line(self, line):
        name, _, rest = line.partition(" ")
        if name in MACROS:
            sec = load_section(BASE, "gcode_macro " + name)
            env = SandboxedEnvironment('{%', '%}', '{', '}')
            self.run(env.from_string(sec["gcode"]).render(
                params=dict(w.split("=", 1) for w in rest.split()),
                printer=self.status(), action_raise_error=raise_error,
                **self.vars[name]))
            return
        self.lines.append(line)
        arg = dict(w.split("=", 1) for w in rest.split() if "=" in w)
        if name == "G1":
            self.move({w[0]: float(w[1:]) for w in rest.split()})
        elif name in ("G90", "G91"):
            self.rel = name == "G91"
        elif name in ("M82", "M83"):
            self.rel_e = name == "M83"
        elif name in ("M220", "M221"):
            setattr(self, "speed" if name == "M220" else "flow",
                    float(rest[1:]) / 100.)
        elif name == "M106":
            self.fan = float(rest[1:]) / 255.
        elif name == "G4":
            self.dwell += float(rest[1:]) / 1000.
        elif name == "M109":
            self.temp = self.target = float(rest[1:])
        elif name == "SET_VELOCITY_LIMIT":
            self.limits = {
                "max_velocity": float(arg["VELOCITY"]),
                "max_accel": float(arg["ACCEL"]),
                "square_corner_velocity": float(
                    arg["SQUARE_CORNER_VELOCITY"]),
                "minimum_cruise_ratio": float(arg["MINIMUM_CRUISE_RATIO"])}
        elif name == "SET_GCODE_VARIABLE":
            self.vars[arg["MACRO"]][arg["VARIABLE"]] = ast.literal_eval(
                arg["VALUE"])
        elif name == "SAVE_GCODE_STATE":
            self.saved[arg["NAME"]] = (self.offset, self.rel, self.rel_e,
                                       self.speed, self.flow)
        elif name == "RESTORE_GCODE_STATE":
            (self.offset, self.rel, self.rel_e, self.speed,
             self.flow) = self.saved[arg["NAME"]]
        elif name not in ("M400", "RESPOND"):
            raise AssertionError("unexpected G-code %r" % (line,))

    def move(self, words):
        assert not self.rel
        if "E" in words:
            assert self.rel_e
            self.e += words["E"] * self.flow
            self.e_moves.append((words["E"], tuple(self.pos)))
        start = list(self.pos)
        for i, axis in enumerate("XYZ"):
            if axis in words:
                self.pos[i] = words[axis]
        if self.pos != start:
            self.path.append((start, list(self.pos)))
            if self.pos[1] > 215 or start[1] > 215:
                self.accels.append(self.limits["max_accel"])


def clean(printer):
    for line in load_section(SETUP, "ad5x_setup").get(
            "patch_clean_gcode", "").strip().splitlines():
        printer.line(line.strip())
    return printer


class PatchClean(unittest.TestCase):
    def test_purge_cool_pull_in_the_box(self):
        p = clean(Printer())
        self.assertEqual([e for e, _ in p.e_moves], [12., -3., 2.])
        for _, pos in p.e_moves:
            self.assertEqual(pos[:2], (52.5, 229.))
        self.assertAlmostEqual(p.dwell, 7. + 1., places=2)

    def test_cooling_time_by_material(self):
        for material, secs in (("PLA", 5.), ("PETG-CF", 7.), ("TPU", 9.)):
            p = clean(Printer(material))
            self.assertAlmostEqual(p.dwell, secs + 1., places=2)

    def test_state_is_the_same_after(self):
        p = Printer()
        before = p.modes()
        clean(p)
        self.assertEqual(p.modes()[:6], before[:6])
        self.assertAlmostEqual(p.modes()[6], before[6], places=2)
        self.assertEqual(p.modes()[7], before[7])
        self.assertFalse([l for l in p.lines if "OFFSET" in l
                          or l.startswith("G92")])

    def test_the_way(self):
        for z in (10.2, .2):
            p = clean(Printer(z=z))
            if z < 10:      # up alone, before anything moves sideways
                self.assertEqual(p.path[0][1], [107.5, 215., 10.])
                p.path.pop(0)
            for a, b in p.path:
                self.assertGreaterEqual(min(a[2], b[2]), 10.)
                if a[0] != b[0]:
                    # X at the box only between the brush's own ends
                    self.assertTrue(max(a[1], b[1]) <= 220.
                                    or min(a[0], b[0]) >= 65., (a, b))
                    self.assertEqual(a[1], b[1])
            self.assertLessEqual(p.pos[1], 220.)
            self.assertLessEqual(max(p.accels), 5000.)

    def test_heater_off_stops_before_moving(self):
        p = Printer(target=0.)
        with self.assertRaisesRegex(ActionError, "heater is off"):
            clean(p)
        self.assertEqual(p.path, [])

    def test_cooled_nozzle_is_heated_before_the_purge(self):
        p = clean(Printer(temp=150.))
        heat = [i for i, l in enumerate(p.lines) if l.startswith("M109")]
        push = [i for i, l in enumerate(p.lines) if l.startswith("G1 E12")]
        self.assertTrue(heat and heat[0] < push[0])

    def test_no_filament_no_purge(self):
        p = clean(Printer(filament=False))
        self.assertEqual([e for e, _ in p.e_moves], [-3., 2.])
        self.assertTrue(any("no filament" in l for l in p.lines))


if __name__ == "__main__":
    unittest.main()
