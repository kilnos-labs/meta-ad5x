#!/usr/bin/env python3
"""Run the IFS swap templates of klipper/ad5x/ifs.cfg (and
macros/ifs_templates.cfg)
through Klipper's own G-code dispatch and gcode_move, and check the way back
after the purge: still lifted, Y first, then X, then Z down at the print
position (stock order), ending in exactly the
G-code state the single RESTORE_GCODE_STATE MOVE=1 gave before.

usage: test_ifs_templates.py <path to klipper/klippy>

The templates are read with Klipper's config reader and rendered with
Klipper's Jinja delimiters, one template at a time with a fresh printer
status (as ifs.py runs them). G1, G90/G91, M82/M83, G92, M220/M221,
SET_GCODE_OFFSET and SAVE/RESTORE_GCODE_STATE are Klipper's; the toolhead
only records moves. M106, M400, G4 and the filament sensor are no-ops.
purge_gcode's wipe macro (_KILN_IFS_SWAP_WIPE, plugin API 1.19) and its
pause (_KILN_IFS_PURGE) run from
ifs.cfg as Klipper's gcode_macro would; _NOZZLE_BRUSH is only recorded.
SET_VELOCITY_LIMIT sets the limits printer.toolhead reports, each move
records the acceleration it was queued with, and _KILN_BOX_MOTION runs
from ad5x.cfg: the moves at the purge box run at its cap (5000 mm/s^2,
square_corner_velocity 5) and every template puts the print's back
(layer shifts after colour changes, issue #117 thread).
"""
import ast
import json
import os
import sys
import unittest

import jinja2

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
KLIPPY = sys.argv.pop(1) if len(sys.argv) > 1 else None
if not KLIPPY or not os.path.isfile(os.path.join(KLIPPY, "gcode.py")):
    sys.exit("usage: test_ifs_templates.py <path to klipper/klippy>")
sys.path.insert(0, KLIPPY)
sys.path.insert(0, os.path.join(KLIPPY, "extras"))
import configfile   # noqa: E402  (Klipper)
import gcode        # noqa: E402
import gcode_move   # noqa: E402

IFS_CFG = os.path.join(REPO, "klipper", "ad5x", "ifs.cfg")
AD5X_CFG = os.path.join(REPO, "klipper", "ad5x", "ad5x.cfg")
TEMPLATES_CFG = os.path.join(REPO, "klipper", "ad5x", "macros", "ifs_templates.cfg")  # noqa: E501
BOX = (52.5, 229.0)
LIFT = 5.0
Z_MAX = 220.0      # ad5x.cfg [stepper_z] position_max (the bottom switch)


def read_cfg(path):
    reader = configfile.ConfigFileReader()
    with open(path) as f:
        return reader.build_fileconfig(f.read(), path)


CFG = read_cfg(IFS_CFG)
TCFG = read_cfg(TEMPLATES_CFG)
ACFG = read_cfg(AD5X_CFG)
# The print's limits (a slicer's travel acceleration above the cap) and
# the config's (ad5x.cfg [printer], recommend's square_corner_velocity)
PRINT_LIMITS = {"max_velocity": 300., "max_accel": 12000.,
                "square_corner_velocity": 9., "minimum_cruise_ratio": .5}
CONFIG_LIMITS = {"max_velocity": 600., "max_accel": 20000.,
                 "square_corner_velocity": 9., "minimum_cruise_ratio": .75}
BOX_ACCEL = 5000.
BOX_SCV = 5.


def template(name):
    for c in (TCFG, CFG):    # macros/ifs_templates.cfg comes later
        if c.has_option("ifs", name):
            return c.get("ifs", name)
    raise KeyError(name)


def macro_vars(name, cfg=CFG):
    sec = "gcode_macro " + name
    return {o[9:]: ast.literal_eval(cfg.get(sec, o))
            for o in cfg.options(sec) if o.startswith("variable_")}


class Toolhead:
    def __init__(self, pos):
        self.pos = list(pos)
        self.moves = []
        self.limits = dict(PRINT_LIMITS)
        self.accels = []        # (position, accel, scv) of each move
    def move(self, newpos, speed):
        newpos = list(newpos)
        if newpos[:4] != self.pos[:4]:
            self.moves.append((tuple(newpos[:4]), speed))
            self.accels.append((tuple(newpos[:4]), self.limits["max_accel"],
                                self.limits["square_corner_velocity"]))
        self.pos = newpos
    def get_position(self):
        return list(self.pos)


class Reactor:
    def mutex(self):
        return None


class Printer:
    config_error = Exception
    def __init__(self):
        self.objects = {}
    def get_start_args(self):
        return {}
    def register_event_handler(self, event, cb):
        pass
    def get_reactor(self):
        return Reactor()
    def lookup_object(self, name, default=None):
        return self.objects.get(name, default)


class Config:
    def __init__(self, printer):
        self.printer = printer
    def get_printer(self):
        return self.printer


class Machine:
    """Klipper's G-code handling for the move and state commands, a
    recording toolhead, and the macro variables the templates use."""
    def __init__(self, start=(120., 80., 0.2, 50.)):
        self.printer = p = Printer()
        self.gcode = gcode.GCodeDispatch(p)
        p.objects["gcode"] = self.gcode
        self.toolhead = Toolhead(start)
        p.objects["toolhead"] = self.toolhead
        self.gm = gcode_move.GCodeMove(Config(p))
        p.objects["gcode_move"] = self.gm
        self.gm._handle_ready()
        self.lines = []
        for cmd in ("M400", "SET_FILAMENT_SENSOR"):
            self.gcode.register_command(cmd, self._noop)
        self.fan_log = []       # M106 and G4 lines, E moves between them
        for cmd in ("M106", "G4"):
            self.gcode.register_command(cmd, self._fan)
        self.gcode.register_command("_KILN_IFS_PURGE", self._purge_pause)
        self.nozzle = {"temperature": 219., "target": 220.}
        self.gcode.register_command("SET_GCODE_VARIABLE", self._set_var)
        self.gcode.register_command("_KILN_IFS_SWAP_WIPE", self._swap_wipe)
        self.gcode.register_command("_NOZZLE_BRUSH", self._brush)
        self.gcode.register_command("SET_VELOCITY_LIMIT", self._limits)
        self.gcode.register_command("_KILN_BOX_MOTION", self._box_motion)
        self.brushes = 0
        self.extra = {}         # more printer objects (pause_resume, ifs)
        self.gcode._handle_ready()
        self.vars = {
            "_IFS_STATE": macro_vars("_IFS_STATE"),
            "_KILN_IFS_SWAP_WIPE": macro_vars("_KILN_IFS_SWAP_WIPE"),
            "_KILN_IFS_PURGE": macro_vars("_KILN_IFS_PURGE"),
            "_KILN_BOX_MOTION": macro_vars("_KILN_BOX_MOTION", ACFG),
            "_KILN_PAUSE_STATE": macro_vars("_KILN_PAUSE_STATE", ACFG),
            "_PURGE_BOX_POS": {"dx": 0., "dy": 0., "x": BOX[0], "y": BOX[1]},
            "_AD5X_UNIT": {"cut_x_offset": 0.5, "cut_y_offset": -0.2},
        }
        self.env = jinja2.Environment('{%', '%}', '{', '}')
    def _noop(self, gcmd):
        pass
    def _fan(self, gcmd):
        self.fan_log.append(gcmd.get_commandline())
    def _purge_pause(self, gcmd):
        ctx = dict(self.vars["_KILN_IFS_PURGE"])
        ctx.update({"printer": self.status(), "params": {}})
        self.gcode.run_script_from_command(self.env.from_string(
            CFG.get("gcode_macro _KILN_IFS_PURGE", "gcode")).render(ctx))
    def _swap_wipe(self, gcmd):
        # As gcode_macro: its variables, then the call's parameters
        params = gcmd.get_command_parameters()
        ctx = dict(self.vars["_KILN_IFS_SWAP_WIPE"])
        ctx.update({"printer": self.status(), "params": params})
        out = self.env.from_string(
            CFG.get("gcode_macro _KILN_IFS_SWAP_WIPE", "gcode")).render(ctx)
        self.lines.extend(l.strip() for l in out.split("\n") if l.strip())
        self.gcode.run_script_from_command(out)
    def _brush(self, gcmd):
        self.brushes += 1
    def _limits(self, gcmd):
        # Klipper's SET_VELOCITY_LIMIT (the four this config sends)
        self.lines.append(gcmd.get_commandline())
        lim = self.toolhead.limits
        for key, name in (("VELOCITY", "max_velocity"),
                          ("ACCEL", "max_accel"),
                          ("SQUARE_CORNER_VELOCITY",
                           "square_corner_velocity"),
                          ("MINIMUM_CRUISE_RATIO", "minimum_cruise_ratio")):
            v = gcmd.get_float(key, None, minval=0.)
            if v is not None:
                lim[name] = v
    def _box_motion(self, gcmd):
        # ad5x.cfg's macro, as gcode_macro runs it
        ctx = dict(self.vars["_KILN_BOX_MOTION"])
        ctx.update({"printer": self.status(),
                    "params": gcmd.get_command_parameters()})
        out = self.env.from_string(
            ACFG.get("gcode_macro _KILN_BOX_MOTION", "gcode")).render(ctx)
        self.gcode.run_script_from_command(out)
    def _set_var(self, gcmd):
        # As Klipper's gcode_macro: the variable must exist, VALUE a literal
        macro = self.vars[gcmd.get("MACRO")]
        var = gcmd.get("VARIABLE")
        assert var in macro, var
        value = ast.literal_eval(gcmd.get("VALUE"))
        json.dumps(value, separators=(',', ':'))
        macro[var] = value
    def status(self):
        pos = self.toolhead.pos
        st = {"gcode_move": self.gm.get_status(),
              "toolhead": dict(self.toolhead.limits,
                               position=dict(zip("xyze", pos)),
                               axis_maximum={"x": 225., "y": 232.,
                                             "z": Z_MAX}),
              "configfile": {"settings": {"printer": dict(CONFIG_LIMITS)}},
              "fan_generic fanM106": {"speed": 0.6},
              "extruder": dict(self.nozzle),
              "filament_switch_sensor toolhead": {"enabled": True}}
        st.update(self.extra)
        for name, v in self.vars.items():
            st["gcode_macro " + name] = v
        return st
    def run(self, text, **params):
        out = self.env.from_string(text).render(
            {"printer": self.status(), "params": params})
        self.lines.extend(l.strip() for l in out.split("\n") if l.strip())
        self.gcode.run_script_from_command(out)
    def tpl(self, name, **params):
        mark = len(self.toolhead.moves)
        self.run(template(name), **params)
        return self.toolhead.moves[mark:]
    def state(self):
        g = self.gm
        return dict(absolute_coord=g.absolute_coord,
                    allow_absolute_extrude=g.allow_absolute_extrude,
                    base_position=list(g.base_position),
                    last_position=list(g.last_position),
                    homing_position=list(g.homing_position),
                    speed=g.speed, speed_factor=g.speed_factor,
                    extrude_factor=g.extrude_factor)


def print_setup(m):
    """A print mid-layer: Z offset, relative extrusion, M220/M221, a G92."""
    m.run("SET_GCODE_OFFSET Z=0.05\nG90\nM83\nM220 S80\nM221 S95\n"
          "G92 E0\nG1 X120 Y80 Z0.2 F7200\nG1 E1.5 F1800\nG1 X121 F4800")


def swap(m, kind="purge", fallback=False):
    """Run one swap's templates as ifs.py does; returns (saved state,
    after_gcode's moves)."""
    saved = m.state()
    m.tpl("before_gcode", OLD=1, NEW=2)
    if kind == "at_print":
        m.tpl("cut_gcode", OLD=1, NEW=2, AT_PRINT=1)
    elif kind != "load":
        m.tpl("cut_gcode", OLD=1, NEW=2)
    if kind != "load":
        m.tpl("unload_gcode", OLD=1, NEW=2, LENGTH=60, SPEED=600, RETRACT=1)
    if kind in ("purge", "load"):
        for rnd in (1, 2):
            m.tpl("purge_start_gcode", OLD=1, NEW=2, ROUND=rnd, ROUNDS=2)
            m.tpl("purge_gcode", OLD=1, NEW=2, ROUND=rnd, ROUNDS=2,
                  FLUSH=90., FLUSH_SPEED=300.)
    elif kind == "prime":
        m.tpl("purge_start_gcode", OLD=1, NEW=2, ROUND=1, ROUNDS=1)
        m.tpl("prime_gcode", OLD=1, NEW=2)
    elif kind == "at_print":
        m.tpl("prime_at_print_gcode", OLD=1, NEW=2)
    if fallback:
        m.vars["_IFS_STATE"]["pos"] = None
    return saved, m.tpl("after_gcode", OLD=1, NEW=2)


def reference(kind):
    """The same swap with the single RESTORE_GCODE_STATE MOVE=1 of before
    (after_gcode's fallback): the state it leaves."""
    m = Machine()
    print_setup(m)
    saved, moves = swap(m, kind, fallback=True)
    return m.state(), moves


class HeatAtBox(unittest.TestCase):
    """Discord report #24: a slot picked on the screen heated the nozzle
    where the head stood, over the bed, and it dripped there."""
    def start(self, state="standby", temp=30., at=(120., 80., 0.2, 50.)):
        m = Machine(at)
        m.nozzle = {"temperature": temp, "target": 220.}
        m.extra["print_stats"] = {"state": state}
        return m

    def test_cold_waits_at_box(self):
        for state in ("standby", "complete", "paused"):
            m = self.start(state)
            moves = [mv[0][:3] for mv in m.tpl("before_gcode", OLD=1, NEW=2)]
            z = 0.2 + LIFT
            # Up, X at the old Y, then into the box along Y only
            self.assertEqual(moves, [(120., 80., z), (BOX[0], 80., z),
                                     (BOX[0], BOX[1], z)])
            self.assertEqual(m.toolhead.accels[-1][1], 5000.)
            self.assertEqual(m.toolhead.limits, PRINT_LIMITS)

    def test_wiped_before_the_cutter(self):
        m = self.start()
        m.tpl("before_gcode", OLD=1, NEW=2)
        moves = [mv[0][:2] for mv in m.tpl("cut_gcode", OLD=1, NEW=2)]
        self.assertEqual(moves[:4], [(BOX[0], 220.), BOX, (BOX[0], 220.),
                                     (BOX[0], 10.)])

    def test_same_box_x_from_inside(self):
        # Already in the box column's Y but beside it: out along Y first
        m = self.start(at=(78., 229., 5., 0.))
        moves = [mv[0][:2] for mv in m.tpl("before_gcode", OLD=1, NEW=2)]
        self.assertEqual(moves[1:], [(78., 220.), (BOX[0], 220.), BOX])

    def test_print_and_hot_nozzle_unchanged(self):
        for state, temp in (("printing", 30.), ("standby", 219.)):
            m = self.start(state, temp)
            moves = m.tpl("before_gcode", OLD=1, NEW=2)
            self.assertEqual(len(moves), 1, moves)      # the lift
            cut = m.tpl("cut_gcode", OLD=1, NEW=2)
            self.assertEqual(cut[0][0][:2], (120., 10.))

    def test_back_where_it_was(self):
        m = self.start()
        _saved, moves = swap(m)
        self.assertEqual(moves[-1][0][:3], (120., 80., 0.2))
        self.assertEqual(m.toolhead.limits, PRINT_LIMITS)


class AfterPurge(unittest.TestCase):
    def check_return(self, kind):
        m = Machine()
        print_setup(m)
        before = list(m.gm.last_position)
        saved, moves = swap(m, kind)
        sx, sy, sz = saved["last_position"][:3]
        lifted = sz + LIFT
        self.assertEqual(len(moves), 3, moves)
        (y1, ys), (x1, xs), (z1, zs) = moves
        # 1. Y only, at the lifted Z, from the box column
        self.assertEqual((y1[0], y1[2]), (BOX[0], lifted))
        self.assertEqual(y1[1], sy)
        # 2. X only, still lifted
        self.assertEqual(x1[:3], (sx, sy, lifted))
        # 3. Z only, down to the print Z (stock F800)
        self.assertEqual(z1[:3], (sx, sy, sz))
        self.assertAlmostEqual(zs, 800 / 60., places=2)
        # No extrusion on the way back
        self.assertEqual(len({mv[0][3] for mv in moves}), 1)
        # 200 mm/s at M220 S80, as the other template moves
        self.assertAlmostEqual(ys, 12000 * 0.8 / 60.)
        self.assertAlmostEqual(xs, 12000 * 0.8 / 60.)
        # Ends where the print stopped, in the state the old single
        # RESTORE_GCODE_STATE gave (modes, speed, offsets, E)
        self.assertEqual(m.gm.last_position[:3], before[:3])
        ref_state, ref_moves = reference(kind)
        self.assertEqual(m.state(), ref_state)
        self.assertEqual(len(ref_moves), 1)     # the old diagonal
        self.assertIsNone(m.vars["_IFS_STATE"]["pos"])
        return m

    def test_swap_with_purge(self):
        m = self.check_return("purge")
        # The wipe ends as stock's, at Y220 outside the box
        wipes = [l for l in m.lines if l.startswith("G1 Y")]
        self.assertEqual(wipes[-1], "G1 Y80.0 F12000")
        self.assertEqual(wipes[-2], "G1 Y220 F12000")

    def test_first_load_empty_toolhead(self):
        # PRINT_START's first load: no cut, purge rounds at the box
        self.check_return("load")

    def test_prime_only_swap(self):
        # nopoop / _NOPOOP / IFS_SWAP PURGE=0: prime_gcode at the box
        self.check_return("prime")

    def test_lift_held_until_over_print(self):
        # Every move from the last box move until the final Z move stays
        # at the lifted height
        m = Machine()
        print_setup(m)
        saved, moves = swap(m, "purge")
        sz = saved["last_position"][2]
        self.assertTrue(all(mv[0][2] == sz + LIFT for mv in moves[:-1]))

    def test_prime_at_print_no_travel(self):
        # cut_gcode AT_PRINT=1 already went back to the print at print Z:
        # after_gcode doesn't move, the state is the old one
        m = Machine()
        print_setup(m)
        saved, moves = swap(m, "at_print")
        self.assertEqual(moves, [])
        ref_state, _ = reference("at_print")
        self.assertEqual(m.state(), ref_state)

    def test_never_travels_below_print_z(self):
        # A replaced template left the head below the print Z: up first
        m = Machine()
        print_setup(m)
        sz = m.gm.last_position[2]
        m.tpl("before_gcode", OLD=1, NEW=2)
        m.run("G90\nG1 X52.5 Y220 F12000\nG1 Z0.1 F800")
        moves = m.tpl("after_gcode", OLD=1, NEW=2)
        self.assertEqual(moves[0][0][:3], (52.5, 220.0, sz))
        self.assertEqual(moves[-1][0][2], sz)

    def test_replaced_before_gcode_falls_back(self):
        # A before_gcode replaced in local.cfg (no position): the single
        # move of before
        m = Machine()
        print_setup(m)
        _, moves = swap(m, "purge", fallback=True)
        self.assertEqual(len(moves), 1)
        self.assertIn("RESTORE_GCODE_STATE NAME=ifs_swap MOVE=1 "
                      "MOVE_SPEED=200", m.lines)

    def test_abort_clears_position(self):
        m = Machine()
        print_setup(m)
        m.tpl("before_gcode", OLD=1, NEW=2)
        self.assertIsNotNone(m.vars["_IFS_STATE"]["pos"])
        moves = m.tpl("abort_gcode", OLD=1, NEW=2)
        self.assertEqual(moves, [])
        self.assertIsNone(m.vars["_IFS_STATE"]["pos"])



class SwapWipe(unittest.TestCase):
    """purge_gcode's wipe at the end of each round, through
    _KILN_IFS_SWAP_WIPE (plugin API 1.19, Discord idea #12): by default
    exactly the moves of before (stock's two strokes); more per material of
    the new slot; the brush only when asked, after the last round."""

    # One round's purge_gcode before 1.19 (v1.2.2-rc1's ifs.cfg) at M220
    # S80: wipe in and out twice, into the box, flush, wipe twice, out
    BEFORE = [((52.5, 220.0, 5.25), 160.0), ((52.5, 229.0, 5.25), 40.0),
              ((52.5, 220.0, 5.25), 160.0), ((52.5, 229.0, 5.25), 40.0),
              ((52.5, 220.0, 5.25), 160.0), ((52.5, 229.0, 5.25), 40.0),
              ((52.5, 229.0, 5.25), 4.0), ((52.5, 229.0, 5.25), 4.0),
              ((52.5, 220.0, 5.25), 160.0), ((52.5, 229.0, 5.25), 40.0),
              ((52.5, 220.0, 5.25), 160.0), ((52.5, 229.0, 5.25), 40.0),
              ((52.5, 220.0, 5.25), 160.0)]

    def purge(self, wipe_vars=None, materials=None, rounds=1, new=2):
        m = Machine()
        m.vars["_KILN_IFS_SWAP_WIPE"].update(wipe_vars or {})
        if materials is not None:
            status = m.status
            m.status = lambda: dict(status(), ifs_materials=materials)
        print_setup(m)
        m.tpl("before_gcode", OLD=1, NEW=new)
        m.tpl("cut_gcode", OLD=1, NEW=new)
        moves, brushed = [], []
        for rnd in range(1, rounds + 1):
            m.tpl("purge_start_gcode", OLD=1, NEW=new, ROUND=rnd,
                  ROUNDS=rounds)
            b = m.brushes
            moves.append([(p[:3], round(s, 3)) for p, s in m.tpl(
                "purge_gcode", OLD=1, NEW=new, ROUND=rnd, ROUNDS=rounds,
                FLUSH=90., FLUSH_SPEED=300.)])
            brushed.append(m.brushes - b)
        return m, moves, brushed

    def mats(self, new_type, loaded_type=None):
        slot = {"type": new_type, "color": None, "temp": None}
        return {"slots": {"1": {"type": loaded_type}, "2": slot},
                "loaded": {"type": loaded_type} if loaded_type else None}

    def test_default_unchanged(self):
        m, moves, brushed = self.purge()
        self.assertEqual(moves[0], self.BEFORE)
        self.assertEqual(brushed, [0])
        self.assertEqual(m.vars["_KILN_IFS_SWAP_WIPE"]["swap_wipes"], 2)
        self.assertEqual(m.vars["_KILN_IFS_SWAP_WIPE"]["swap_brush"], 0)

    def test_other_material_unchanged(self):
        _, moves, _ = self.purge(
            {"material_swap_wipes": {"PETG": 4}}, self.mats("PLA", "PETG"))
        self.assertEqual(moves[0], self.BEFORE)

    def test_material_more_wipes(self):
        # Keys and types either case; the new slot's type, not the old one
        for key, typ in (("PETG", "PETG"), ("petg", "PETG"),
                         ("PETG", "petg")):
            _, moves, _ = self.purge(
                {"material_swap_wipes": {key: 4}}, self.mats(typ, "PLA"))
            extra = [((52.5, 229.0, 5.25), 40.0),
                     ((52.5, 220.0, 5.25), 160.0)] * 2
            self.assertEqual(moves[0], self.BEFORE + extra, (key, typ))

    def test_wipes_all_and_none(self):
        _, moves, _ = self.purge({"swap_wipes": 1})
        self.assertEqual(moves[0], self.BEFORE[:-2])
        # 0: straight out of the box to Y220, no stroke
        _, moves, _ = self.purge({"swap_wipes": 0})
        self.assertEqual(moves[0], self.BEFORE[:-4])
        self.assertEqual(moves[0][-1][0][1], 220.0)
        # At most 5
        _, moves, _ = self.purge({"swap_wipes": 9})
        self.assertEqual(len(moves[0]), len(self.BEFORE) + 6)

    def test_brush_after_last_round_only(self):
        m, moves, brushed = self.purge({"swap_brush": 1}, rounds=2)
        self.assertEqual(brushed, [0, 1])
        # The brush comes after the wipe, which ends outside the box
        self.assertEqual(moves[1][-1][0][1], 220.0)
        _, _, brushed = self.purge(
            {"material_swap_brush": {"PETG": 1}}, self.mats("PETG"))
        self.assertEqual(brushed, [1])
        _, _, brushed = self.purge(
            {"material_swap_brush": {"PETG": 1}}, self.mats("PLA"))
        self.assertEqual(brushed, [0])
        # A material's 0 wins over swap_brush 1
        _, _, brushed = self.purge(
            {"swap_brush": 1, "material_swap_brush": {"PLA": 0}},
            self.mats("PLA"))
        self.assertEqual(brushed, [0])

    def test_unknown_new_slot_type_uses_defaults(self):
        _, moves, _ = self.purge(
            {"material_swap_wipes": {"PETG": 4}}, self.mats(None, "PETG"))
        self.assertEqual(moves[0], self.BEFORE)


class PurgePauses(unittest.TestCase):
    """The pauses of a purge round (_KILN_IFS_PURGE): stock's 3 s unless
    set; the one before the flush never shorter while the nozzle is cold."""

    def fans(self, flush=90., nozzle=None, **settings):
        m = Machine()
        m.vars["_KILN_IFS_PURGE"].update(settings)
        m.nozzle.update(nozzle or {})
        print_setup(m)
        m.tpl("before_gcode", OLD=1, NEW=2)
        m.tpl("cut_gcode", OLD=1, NEW=2)
        m.tpl("purge_start_gcode", OLD=1, NEW=2, ROUND=1, ROUNDS=1)
        m.fan_log = []
        e = m.toolhead.pos[3]
        moves = m.tpl("purge_gcode", OLD=1, NEW=2, ROUND=1, ROUNDS=1,
                      FLUSH=flush, FLUSH_SPEED=300.)
        self.assertEqual(moves[-1][0][1], 220.0)
        # M221 S95 of print_setup
        self.assertAlmostEqual(m.toolhead.pos[3] - e, (flush - 3.) * .95)
        return m.fan_log, moves

    def test_default_is_stock(self):
        self.assertEqual(self.fans()[0], [
            "M106 S125", "G4 P3000", "M106 S0", "G4 P3000",
            "M106 S125", "G4 P3000"])

    def test_shorter(self):
        self.assertEqual(self.fans(cool_time=1.5, heat_time=1)[0], [
            "M106 S125", "G4 P1500", "M106 S0", "G4 P1000",
            "M106 S125", "G4 P1500"])

    def test_cold_nozzle_keeps_the_pause(self):
        cold = {"temperature": 216.5}
        self.assertEqual(self.fans(nozzle=cold, heat_time=0)[0][3],
                         "G4 P3000")
        self.assertEqual(self.fans(nozzle=cold, heat_time=5)[0][3],
                         "G4 P5000")
        self.assertEqual(self.fans(
            nozzle={"temperature": 25., "target": 0.}, heat_time=0)[0][3],
            "G4 P0")

    def test_limits(self):
        self.assertEqual(self.fans(cool_time=-1, heat_time=60)[0], [
            "M106 S125", "G4 P0", "M106 S0", "G4 P10000",
            "M106 S125", "G4 P0"])

    def test_no_flush(self):
        # FLUSH=0: one pause with the fan, retract in the box, wipe
        fans, moves = self.fans(flush=0.)
        self.assertEqual(fans, ["M106 S125", "G4 P3000"])
        self.assertEqual(moves[0][0][:2], (52.5, 229.0))
        self.assertEqual([p[1] for p, _ in moves],
                         [229.0, 220.0, 229.0, 220.0, 229.0, 220.0])


class BoxLimits(unittest.TestCase):
    """The moves at the purge box run within _KILN_BOX_MOTION's limits
    (5000 mm/s^2, square_corner_velocity 5; never above the print's) and
    every template puts the print's limits back exactly (layer shifts after
    colour changes and auto-refill, Discord reports, issue #117 thread)."""

    def box_moves(self, m, mark=0):
        """(position, accel, scv) of the X/Y moves in or into the box
        column (Y past 220) and the wipe strokes back out to Y220 (E-only
        and Z-only moves don't use the toolhead's acceleration)"""
        out, prev = [], None
        for pos, acc, scv in m.toolhead.accels[mark:]:
            if prev is not None and (pos[1] > 220. or prev[1] > 220.) \
                    and pos[:2] != prev[:2]:
                out.append((pos, acc, scv))
            prev = pos
        return out

    def check_capped(self, m, cap=BOX_ACCEL, scv=BOX_SCV):
        box = self.box_moves(m)
        self.assertTrue(box)
        for pos, acc, sc in box:
            self.assertLessEqual(acc, cap, pos)
            self.assertLessEqual(sc, scv, pos)
        self.assertIn(cap, {a for _, a, _ in box})
        # The print's limits back, exactly
        self.assertEqual(m.toolhead.limits, PRINT_LIMITS)
        self.assertIsNone(m.vars["_IFS_STATE"]["limits"])

    def test_purge_swap_capped_and_restored(self):
        for kind in ("purge", "load", "prime"):
            m = Machine()
            print_setup(m)
            mark = len(m.toolhead.accels)
            _, moves = swap(m, kind)
            self.check_capped(m)
            # The way back over the print: the print's acceleration
            back = m.toolhead.accels[-len(moves):]
            self.assertEqual({a for _, a, _ in back},
                             {PRINT_LIMITS["max_accel"]}, kind)
            # The cut at the front of the bed is unchanged: the print's
            # (from there to the box: capped)
            cut = [a for p, a, _ in m.toolhead.accels[mark:]
                   if p[1] < 20. and p[0] < 50.]
            if kind != "load":
                self.assertEqual(set(cut), {PRINT_LIMITS["max_accel"]})

    def test_print_lower_than_cap_kept(self):
        # A first layer's ACCEL=500: the box moves stay at 500, not 5000
        m = Machine()
        m.toolhead.limits.update(max_accel=500., square_corner_velocity=4.)
        print_setup(m)
        swap(m, "purge")
        for pos, acc, sc in self.box_moves(m):
            self.assertEqual((acc, sc), (500., 4.), pos)
        self.assertEqual(m.toolhead.limits["max_accel"], 500.)
        self.assertEqual(m.toolhead.limits["square_corner_velocity"], 4.)

    def test_abort_puts_limits_back(self):
        # A purge that failed half way (the extruder too cold for the
        # flush): abort_gcode puts the print's limits back
        m = Machine()
        print_setup(m)
        m.tpl("before_gcode", OLD=1, NEW=2)
        m.run("_KILN_BOX_MOTION")
        self.assertEqual(m.toolhead.limits["max_accel"], BOX_ACCEL)
        m.tpl("abort_gcode", OLD=1, NEW=2)
        self.assertEqual(m.toolhead.limits, PRINT_LIMITS)
        self.assertIsNone(m.vars["_IFS_STATE"]["limits"])

    def test_box_motion_settings(self):
        m = Machine()
        # CONFIG=1: the config's velocity and cruise ratio, accel capped
        m.run("_KILN_BOX_MOTION CONFIG=1")
        self.assertEqual(m.toolhead.limits, {
            "max_velocity": 600., "max_accel": BOX_ACCEL,
            "square_corner_velocity": BOX_SCV,
            "minimum_cruise_ratio": .75})
        # 0: no cap (the config's, or the print's)
        m.vars["_KILN_BOX_MOTION"].update(accel=0,
                                          square_corner_velocity=0)
        m.run("_KILN_BOX_MOTION CONFIG=1")
        self.assertEqual(m.toolhead.limits, CONFIG_LIMITS)
        m.toolhead.limits = dict(PRINT_LIMITS)
        m.run("_KILN_BOX_MOTION")
        self.assertEqual(m.toolhead.limits, PRINT_LIMITS)
        # A lower setting (local.cfg)
        m.vars["_KILN_BOX_MOTION"].update(accel=3000,
                                          square_corner_velocity=5.)
        m.run("_KILN_BOX_MOTION")
        self.assertEqual(m.toolhead.limits["max_accel"], 3000.)
        self.assertEqual(m.toolhead.limits["max_velocity"], 300.)

    def test_back_into_parked_box_not_along_box_column(self):
        # A swap in a pause parked in the box (the auto-refill): the swap
        # brush leaves the head at X78 Y220; the way back to the park goes
        # X at Y 220, then into the box along Y, never X along the box
        # column (the chute lever, Discord report #7)
        for end in ((78., 220.), (78., 229.), (52.5, 220.)):
            m = Machine(start=(52.5, 229., 5.2, 0.))
            m.run("G90\nM83")
            m.tpl("before_gcode", OLD=0, NEW=2)
            m.run("G90\nG1 Y220 F3000\nG1 X%s F12000\nG1 Y%s F3000"
                  % end)
            mark = len(m.toolhead.accels)
            moves = m.tpl("after_gcode", OLD=0, NEW=2)
            prev = m.toolhead.accels[mark - 1][0]
            for pos, acc, _ in m.toolhead.accels[mark:]:
                if pos[0] != prev[0]:
                    self.assertLessEqual(max(pos[1], prev[1]), 220., end)
                    self.assertEqual(pos[1], prev[1], end)
                if (pos[1] > 220. or prev[1] > 220.) and \
                        pos[:2] != prev[:2]:
                    self.assertEqual(acc, BOX_ACCEL, end)
                prev = pos
            self.assertEqual(moves[-1][0][:3], (52.5, 229., 5.2), end)
            self.assertEqual(m.toolhead.limits, PRINT_LIMITS)


class RefillBrush(unittest.TestCase):
    """A swap brush in an auto-refill (printer.ifs.operation refill, the
    print paused) is noted in _KILN_PAUSE_STATE brushed, so the RESUME
    after it doesn't brush again; any other swap notes nothing."""

    def run_wipe(self, paused, operation, brush=1):
        m = Machine()
        m.vars["_KILN_IFS_SWAP_WIPE"]["swap_brush"] = brush
        m.extra = {"pause_resume": {"is_paused": paused},
                   "ifs": {"operation": operation}}
        print_setup(m)
        m.tpl("before_gcode", OLD=0, NEW=2)
        m.tpl("purge_start_gcode", OLD=0, NEW=2, ROUND=1, ROUNDS=1)
        m.tpl("purge_gcode", OLD=0, NEW=2, ROUND=1, ROUNDS=1, FLUSH=90.,
              FLUSH_SPEED=300.)
        return m

    def test_refill_brush_noted(self):
        m = self.run_wipe(True, "refill")
        self.assertEqual(m.brushes, 1)
        self.assertEqual(m.vars["_KILN_PAUSE_STATE"]["brushed"], 1)

    def test_other_swaps_not_noted(self):
        for paused, op, brush in ((True, "swap", 1), (False, "refill", 1),
                                  (False, "swap", 1), (True, "refill", 0)):
            m = self.run_wipe(paused, op, brush)
            self.assertEqual(m.brushes, brush)
            self.assertEqual(m.vars["_KILN_PAUSE_STATE"]["brushed"], 0,
                             (paused, op, brush))


class SwapLift(unittest.TestCase):
    """before_gcode's 5 mm lift stops under the top of Z (the bottom
    switch, position_max 220 since v1.1.1): after G28 the nozzle is at Z
    215 plus the G-code Z offset, so a positive offset made 215.2 + 5 out
    of range. The cap leaves the bed mesh's highest point and 0.1 mm under
    it, as _KILN_PAUSE_PARK's (issue #131: the cut's G1 Y10 after a lift to
    1 um under the top went past it with the mesh)."""

    def machine(self, z, offset=0., mesh=None):
        m = Machine(start=(100., 100., z, 0.))
        m.run("SET_GCODE_OFFSET Z=%s\nG90" % (offset,))
        if mesh is not None:
            m.extra["bed_mesh"] = {"mesh_matrix": mesh}
        return m

    def lift_to(self, z, offset=0., mesh=None):
        m = self.machine(z, offset, mesh)
        moves = m.tpl("before_gcode", OLD=1, NEW=2)
        return [mv[0][2] for mv in moves]

    def test_mid_print_full_lift(self):
        self.assertEqual(self.lift_to(0.2), [5.2])

    def test_after_homing_stops_short_of_the_switch(self):
        zs = self.lift_to(215.)
        self.assertEqual(len(zs), 1)
        self.assertAlmostEqual(zs[0], Z_MAX - .1, delta=1e-6)

    def test_positive_offset_capped(self):
        zs = self.lift_to(215.2, offset=0.2)
        self.assertEqual(len(zs), 1)
        self.assertAlmostEqual(zs[0], Z_MAX - .1, delta=1e-6)

    def test_at_the_switch_no_move(self):
        self.assertEqual(self.lift_to(220.), [])

    def test_mesh_highest_point_left_under_the_top(self):
        # The toolhead here gets G-code Z plus the offset; Klipper's bed
        # mesh adds its value at X/Y on top. At the mesh's highest point
        # the swap's later moves at the lift height (the cut's G1 Y10)
        # stay under Z max (issue #131: 220.022)
        mesh = [[0.02, -0.05, 0.08], [0.11, 0.0, -0.1], [0.05, 0.3, 0.01]]
        for z, offset in ((215., 0.), (215.2, 0.2), (215.5, -0.1)):
            zs = self.lift_to(z, offset, mesh)
            self.assertEqual(len(zs), 1, (z, offset))
            self.assertLessEqual(zs[0] + max(map(max, mesh)), Z_MAX - .1
                                 + 1e-9, (z, offset))
            self.assertGreater(zs[0] + max(map(max, mesh)), Z_MAX - .1001,
                               (z, offset))
        # Lower down the full 5 mm
        self.assertEqual(self.lift_to(210., -0.1, mesh), [215.])

    def test_mesh_below_zero_full_lift(self):
        # A mesh wholly below 0 (the probe fires low): the 5 mm still fit
        mesh = [[-3.5, -3.6], [-3.8, -3.7]]
        self.assertEqual(self.lift_to(214., mesh=mesh), [219.])

    def test_no_mesh_rows(self):
        # bed_mesh with no mesh loaded ([[]] or []): as without one
        for mesh in ([[]], []):
            zs = self.lift_to(215., mesh=mesh)
            self.assertAlmostEqual(zs[0], Z_MAX - .1, delta=1e-6)


class PurgeTest(unittest.TestCase):
    """IFS_PURGE_TEST checks its parameters and runs _IFS_PURGE_TEST_RUN
    through the IFS module's _IFS_HEAT_GUARD (heaters off when it fails,
    issue #131). The run goes from the swap height (the bottom switch
    right after its G28) down to the dots: the bed up at 10 mm/s, not 20;
    the mesh loaded before the homing; over the dots at Z16 to the next
    row and at the end."""

    def render(self, homed="xyz", **params):
        def error(msg):
            raise AssertionError(msg)
        printer = {
            "ifs": {"channel": 1},
            "configfile": {"settings": {
                "ifs": {"flush_speed": 300.},
                "stepper_x": {"position_max": 225.}}},
            "toolhead": {"homed_axes": homed,
                         "axis_maximum": {"x": 220., "y": 220.,
                                          "z": Z_MAX}},
            "gcode_macro IFS_PURGE_TEST": {"step": 10.}}
        env = jinja2.Environment('{%', '%}', '{', '}')
        out = env.from_string(CFG.get("gcode_macro IFS_PURGE_TEST",
                                      "gcode")).render(
            printer=printer, params=dict({"FROM": "1", "TO": "2"}, **params),
            action_raise_error=error)
        guard = [l.strip() for l in out.splitlines()
                 if l.strip().startswith("_IFS_HEAT_GUARD")]
        self.assertEqual(len(guard), 1, out)
        words = dict(w.split("=", 1) for w in guard[0].split()[1:])
        self.assertEqual(words.pop("MACRO"), "_IFS_PURGE_TEST_RUN")
        run = env.from_string(CFG.get("gcode_macro _IFS_PURGE_TEST_RUN",
                                      "gcode")).render(
            printer=printer, params=words, action_raise_error=error)
        return out, [l.strip() for l in run.splitlines() if l.strip()]

    def test_everything_inside_the_guard(self):
        out, run = self.render()
        lines = [l.strip() for l in out.splitlines() if l.strip()
                 and not l.strip().startswith("#")]
        # Only the step saved before it: the heaters, the homing and the
        # swaps all run inside the guard
        self.assertEqual([l.split()[0] for l in lines],
                         ["SET_GCODE_VARIABLE", "_IFS_HEAT_GUARD"])
        for word in ("M104", "M140", "G28", "IFS_SWAP"):
            self.assertFalse(any(l.startswith(word) for l in lines), word)

    def test_mesh_before_homing(self):
        out, run = self.render(homed="")
        self.assertLess(run.index("BED_MESH_PROFILE LOAD=default"),
                        run.index("G28"))
        self.assertLess(run.index("G28"), run.index("M140 S60.0"))

    def test_bed_up_at_print_start_speed(self):
        out, run = self.render()
        after = run[run.index("IFS_SWAP CHANNEL=2 FLUSH=0 ROUNDS=1"):]
        z = [l for l in after if l.startswith("G1 Z")]
        self.assertEqual(z[0], "G1 Z5 F600")

    def test_rows_from_config_range(self):
        # The dots' rows fill the bed to [stepper_x] position_max - 5
        # (15 a row), not toolhead.axis_maximum, which is the smaller jog
        # area of [ad5x_envelope] since v1.2.2 (14 a row there)
        out, run = self.render(COUNT="16")
        dots = [l for l in run if l.startswith("G1 X") and "Y" in l
                and "F12000" in l]
        self.assertIn("(15 a row)", run[-1])
        # X20 .. X216 in the first row, the 16th dot at X20 Y34
        self.assertIn("G1 X216 Y20 F12000", dots)
        self.assertIn("G1 X20 Y34 F12000", dots)

    def test_over_the_dots_at_z16(self):
        out, run = self.render(COUNT="31")
        travels = [i for i, l in enumerate(run)
                   if l.startswith("G1 X") and "F12000" in l]
        rows = []
        for i in travels:
            prev = [l for l in run[:i] if l.startswith("G1 Z")][-1]
            rows.append((run[i], prev))
        # Along a row: from Z6 (to the right, away from the dots done)
        self.assertIn(("G1 X34 Y20 F12000", "G1 Z6 F600"), rows)
        # The next row and the end: at Z16
        self.assertIn(("G1 X20 Y34 F12000", "G1 Z16 F600"), rows)
        self.assertIn(("G1 X20 Y48 F12000", "G1 Z16 F600"), rows)
        self.assertEqual(rows[-1], ("G1 X110 Y200 F12000", "G1 Z16 F600"))
        self.assertEqual(sum(1 for t in rows if t[1] == "G1 Z16 F600"), 3)
        # Heaters off at the end, as before
        self.assertLess(run.index("G1 X110 Y200 F12000"),
                        run.index("M104 S0"))
        self.assertIn("M140 S0", run)


class TallerPartPrinted(unittest.TestCase):
    """A colour change on a short part with a taller one printed earlier (a
    print by object, Discord report #15): before_gcode lifts to that part's
    top plus _KILN_PRINT_TOP's clearance, so the way to the cutter, the box
    and back clears it; the way back comes down only over the print. With
    the part itself the tallest: the 5 mm of before."""
    OFF = 0.05      # the G-code Z offset print_setup's sets

    def machine(self, top, z=30.):
        m = Machine()
        m.run("SET_GCODE_OFFSET Z=%s\nG90\nM83\nG92 E0\n"
              "G1 X110 Y40 Z%s F7200" % (self.OFF, z))
        m.vars["_KILN_PRINT_TOP"] = {"z": top, "on": 1, "interval": 1.,
                                     "clearance": 10.}
        return m

    def check(self, m, kind, top):
        start = tuple(m.toolhead.pos)
        mark = len(m.toolhead.moves)
        saved, _ = swap(m, kind)
        moves = m.toolhead.moves[mark:]
        # Away from the print (prime_at_print_gcode's 1.5 mm wiggle over
        # it is at print Z, as before)
        for mv in moves:
            if abs(mv[0][0] - start[0]) > 5. or \
                    abs(mv[0][1] - start[1]) > 5.:
                self.assertGreaterEqual(mv[0][2], top + 10. + self.OFF
                                        - 1e-6, (kind, mv))
        # Back where the print stopped, at its Z
        self.assertEqual([round(v, 6) for v in m.toolhead.pos[:3]],
                         [round(v, 6) for v in start[:3]])
        self.assertEqual(m.state()["last_position"][:3],
                         saved["last_position"][:3])

    def test_purge_at_the_box(self):
        self.check(self.machine(120.), "purge", 120.)

    def test_prime_at_the_box(self):
        self.check(self.machine(120.), "prime", 120.)

    def test_unload_at_the_end(self):
        # zmod-compat's END_PRINT with unload_filament 1: IFS_UNLOAD
        # (before_gcode, cut_gcode, after_gcode) before PRINT_END
        self.check(self.machine(120.), "unload", 120.)

    def test_prime_at_print(self):
        # cut_gcode AT_PRINT=1: over the print still lifted, then down
        self.check(self.machine(120.), "at_print", 120.)

    def test_tallest_part_itself_lifts_5(self):
        # Z hop above the part (0.4): not a taller part, 5 mm as before
        for top in (-1., 30., 30.4):
            m = self.machine(top)
            moves = m.tpl("before_gcode", OLD=1, NEW=2)
            self.assertEqual([round(mv[0][2], 6) for mv in moves],
                             [round(35. + self.OFF, 6)], top)

    def test_lift_capped_at_the_top_of_z(self):
        m = self.machine(215.)
        moves = m.tpl("before_gcode", OLD=1, NEW=2)
        self.assertLessEqual(moves[-1][0][2], Z_MAX)


if __name__ == "__main__":
    sys.exit(not unittest.main(exit=False, verbosity=1).result.wasSuccessful())
