#!/usr/bin/env python3
"""Run the pause park (klipper/ad5x/ad5x.cfg PAUSE, RESUME, _KILN_PAUSE,
_KILN_PAUSE_PARK, _KILN_RESUME and their helpers, Discord report #9)
through Klipper's own gcode_macro, gcode_move, pause_resume and
delayed_gcode, and check:

- PAUSE in a print: retract, bed down by lift (capped at the bottom
  switch, at least Z5), into the purge box the safe way (out of the box
  column along Y first, X only at Y <= 220, into the box along Y; never a
  diagonal into the chute lever), the print's G-code state kept;
- a second PAUSE does nothing more; not homed, not in a print, the park
  switched off or the bed at the bottom: no move, RESUME as Klipper's;
- standby: the delayed_gcode after standby_wait minutes sets standby_temp
  only when lower than the target, never with 0, not after RESUME or
  CANCEL_PRINT, again in 30 s while the IFS is busy;
- RESUME: back into the box if moved, M109 to the print's temperature
  when cooled, the retract back plus prime, the brush (_NOZZLE_BRUSH with
  material_passes), out along Y, Y then X over the print still lifted,
  then Klipper's RESUME lowers Z and the G-code state is the print's;
- the runout pause with the IFS auto-refill (runout_gcode: PAUSE then
  IFS_RUNOUT, which swaps with ifs.cfg's templates and runs RESUME): the
  swap starts and ends at the park, RESUME returns to the print;
- a pause after a power-loss resume (SET_KINEMATIC_POSITION homed, offset
  set); CANCEL_PRINT from a parked pause leaves the box along Y first;
- zmod-compat on: PAUSE parks, M600 parks then lifts to its 50 mm, its
  RESUME goes back through the park's way;
- the limits (layer shifts after colour changes and auto-refill, issue
  #117 thread): every X/Y move of the park, the brush, the IFS swap at the
  box and the way back runs at _KILN_BOX_MOTION's 5000 mm/s^2 at most
  (the print's 10000 here) and corner speed 5, and the print's limits are
  back exactly after PAUSE, RESUME and the whole auto-refill;
- an auto-refill whose swap brushed (swap_brush 1): one brush in all, the
  RESUME after it doesn't brush again; a normal pause, a swap by hand in a
  pause and a refill without swap brush still brush at RESUME.

usage: test_pause_park.py <path to klipper/klippy>

The config is ad5x.cfg, ifs.cfg (ad5x.cfg includes it) and
macros/print_start.cfg and macros/quick_actions.cfg, with
plugins/zmod-compat/ad5x.cfg (its AD5X part) after them when asked, merged as
Klipper merges sections. The toolhead only records moves; heaters are a
stand-in (M104 sets the target, M109 the target and the temperature,
TURN_OFF_HEATERS both to 0). M400, RESPOND, M117, M106, SET_VELOCITY_LIMIT,
SET_FILAMENT_SENSOR, M84 and IFS_MAP_TOOL are recorded and do nothing else;
SET_VELOCITY_LIMIT sets the limits printer.toolhead reports, and each move
records the acceleration and corner speed it was queued with. IFS_SWAP runs
ifs.cfg's before_gcode, purge_start_gcode, purge_gcode and after_gcode as
ifs.py does for an empty toolhead (no cut), with printer.ifs busy meanwhile
(operation refill from IFS_RUNOUT, else swap).
"""
import contextlib
import os
import sys
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
KLIPPY = sys.argv.pop(1) if len(sys.argv) > 1 else None
if not KLIPPY or not os.path.isfile(os.path.join(KLIPPY, "gcode.py")):
    sys.exit("usage: test_pause_park.py <path to klipper/klippy>")
sys.path.insert(0, KLIPPY)
sys.path.insert(0, os.path.join(KLIPPY, "extras"))
sys.dont_write_bytecode = True
import configfile     # noqa: E402  (Klipper)
import delayed_gcode  # noqa: E402
import gcode          # noqa: E402
import gcode_macro    # noqa: E402
import gcode_move     # noqa: E402
import pause_resume   # noqa: E402
# klippy/extras on the printer: Kiln's shared modules and the AD5X's, as
# one package (ifs.py imports kiln_materials relatively, PR #125)
extras = types.ModuleType("extras")
extras.__path__ = [os.path.join(REPO, "klipper", _layer, "extras")
                   for _layer in ("ad5x", "common")]
sys.modules["extras"] = extras
from extras import ifs  # noqa: E402  (its RESUME check, issue #133)

AD5X_CFG = os.path.join(REPO, "klipper", "ad5x", "ad5x.cfg")
KILN_PRINT_CFG = os.path.join(REPO, "klipper", "common", "kiln-print.cfg")
IFS_CFG = os.path.join(REPO, "klipper", "ad5x", "ifs.cfg")
MACROS = os.path.join(REPO, "klipper", "ad5x", "macros")
PRINT_START_CFG = os.path.join(MACROS, "print_start.cfg")
QUICK_CFG = os.path.join(MACROS, "quick_actions.cfg")
ZMOD_CFG = os.path.join(REPO, "klipper", "plugins", "zmod-compat",
                        "ad5x.cfg")  # its AD5X part (zmod-compat 1.7.0)
BOX = (52.5, 229.0)
OUT_Y = 220.0
Z_BOTTOM = 220.0
Z_MAX = 220.0
LIFT = 5.0
RETRACT = 1.0
PRIME = 1.0
PRINT_T = 240.0
NOT_MACROS = ("PRINT_START",)
NOOPS = ("M400", "RESPOND", "M117", "M106", "M140",
         "SET_FILAMENT_SENSOR", "M84", "IFS_MAP_TOOL", "_RESTORE_Z_OFFSET",
         "_KILN_START_DONE", "G4")


def merged_config(zmod):
    reader = configfile.ConfigFileReader()
    fc = reader._create_fileconfig()
    # KILN_PRINT_CFG: ad5x.cfg's "[include kiln-print.cfg]" (PR #123)
    paths = (AD5X_CFG, KILN_PRINT_CFG, IFS_CFG, PRINT_START_CFG,
             QUICK_CFG) + (
        (ZMOD_CFG,) if zmod else ())
    for path in paths:
        reader.append_fileconfig(fc, reader.read_config_file(path), path)
    return fc


# The print's limits (a slicer's acceleration above the cap, recommend's
# corner speed); the cap of _KILN_BOX_MOTION
PRINT_LIMITS = {"max_velocity": 300., "max_accel": 10000.,
                "square_corner_velocity": 9., "minimum_cruise_ratio": .5}
BOX_ACCEL = 5000.
BOX_SCV = 5.


class Toolhead:
    def __init__(self, pos):
        self.pos = list(pos)
        self.moves = []
        self.homed = "xyz"
        self.limits = dict(PRINT_LIMITS)
        self.accels = []    # (from, to, accel, scv) of each move
    def move(self, newpos, speed):
        newpos = list(newpos)
        if newpos[:4] != self.pos[:4]:
            self.moves.append((tuple(newpos[:4]), speed))
            self.accels.append((tuple(self.pos[:4]), tuple(newpos[:4]),
                                self.limits["max_accel"],
                                self.limits["square_corner_velocity"]))
        self.pos = newpos
    def get_position(self):
        return list(self.pos)
    def get_status(self, eventtime):
        return {"homed_axes": self.homed,
                "position": gcode.Coord(self.pos),
                "axis_minimum": {"x": 0., "y": 0., "z": -10.},
                "axis_maximum": {"x": 220., "y": 220., "z": Z_MAX},
                **self.limits}


class Reactor:
    NEVER = 9999999999999999.
    def __init__(self):
        self.timers = []
        self.now = 0.
    def mutex(self):
        return contextlib.nullcontext()
    def monotonic(self):
        return self.now
    def register_timer(self, cb, waketime):
        t = [cb, waketime]
        self.timers.append(t)
        return t
    def update_timer(self, t, waketime):
        t[1] = waketime
    def advance(self, secs):
        """Time passes: due timers fire (as the reactor would)"""
        self.now += secs
        for t in self.timers:
            if t[1] <= self.now:
                t[1] = t[0](t[1])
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
    """A printer object whose status the test sets"""
    def __init__(self, **status):
        self.status = status
    def get_status(self, eventtime):
        return dict(self.status)


class Extruder(Status):
    def get_status(self, eventtime):
        st = dict(self.status)
        st["can_extrude"] = st["temperature"] >= 170.
        return st


class Configfile:
    def get_status(self, eventtime):
        return {"settings": {
            "stepper_z": {"position_endstop": Z_BOTTOM,
                          "position_max": Z_MAX},
            "extruder": {"min_extrude_temp": 170., "max_temp": 300.},
            "printer": {"max_velocity": 600., "max_accel": 20000.,
                        "square_corner_velocity": 9.,
                        "minimum_cruise_ratio": .5}}}


class IfsResumeCheck:
    """ifs.py's _IFS_RESUME_CHECK with its own code: resume_needs, the slot
    a swap that failed in the print was loading; channel, the slot in the
    toolhead; empty, the toolhead sensor sees no filament; cut_source, the
    slot's unload failed after the cut."""
    _resume_clear = ifs.IFS._resume_clear
    cmd_RESUME_CHECK = ifs.IFS.cmd_RESUME_CHECK
    _resume_check_head = ifs.IFS._resume_check_head
    _print_holds_printer = ifs.IFS._print_holds_printer
    _homed = ifs.IFS._homed
    _trust_strand = ifs.IFS._trust_strand

    def __init__(self, printer):
        self.printer, self.reactor = printer, printer.reactor
        self.resume_needs, self.channel = 0, 1
        self.refill_busy = self.empty = self.end_loose = False
        self.cut_source = ""

    def _head_empty(self):
        return self.empty

    def _drop_strand_move(self):
        pass


class Machine:
    def __init__(self, zmod=False, start=(120., 80., 0.2, 50.), ifs=False,
                 settings=None, mesh=None):
        self.printer = p = Printer()
        self.reactor = p.reactor
        self.gcode = gcode.GCodeDispatch(p)
        p.objects["gcode"] = self.gcode
        p.objects["webhooks"] = Webhooks()
        self.toolhead = Toolhead(start)
        p.objects["toolhead"] = self.toolhead
        p.objects["configfile"] = Configfile()
        self.ext = Extruder(target=PRINT_T, temperature=PRINT_T)
        p.objects["extruder"] = self.ext
        self.ps = Status(state="printing", total_duration=100.)
        p.objects["print_stats"] = self.ps
        p.objects["fan_generic fanM106"] = Status(speed=0.5)
        p.objects["filament_switch_sensor toolhead"] = Status(
            enabled=True, filament_detected=True)
        if mesh is not None:
            p.objects["bed_mesh"] = Status(mesh_matrix=mesh)
        self.ifs = None
        if ifs:
            self.ifs = Status(busy=False, tool_map={"0": 1}, operation="")
            p.objects["ifs"] = self.ifs
            p.objects["ifs_materials"] = Status(
                loaded={"type": "PETG"}, slots={})
            self.check = IfsResumeCheck(p)
            self.gcode.register_command("_IFS_RESUME_CHECK",
                                        self.check.cmd_RESUME_CHECK)
        fc = merged_config(zmod)
        if settings:
            for k, v in settings.items():
                fc.set("gcode_macro _KILN_PAUSE_PARK", "variable_" + k, v)
        self.fc = fc
        def wrap(section):
            return configfile.ConfigWrapper(p, fc, {}, section)
        self.gm = gcode_move.GCodeMove(wrap("gcode_move"))
        p.objects["gcode_move"] = self.gm
        self.pr = pause_resume.PauseResume(wrap("pause_resume"))
        p.objects["pause_resume"] = self.pr
        self.calls = []
        for c in NOOPS:
            self.gcode.register_command(c, self.record)
        for c, fn in (("M104", self.m104), ("M109", self.m109),
                      ("SET_VELOCITY_LIMIT", self.limits),
                      ("TURN_OFF_HEATERS", self.heaters_off),
                      ("IFS_SWAP", self.ifs_swap),
                      ("IFS_RUNOUT", self.ifs_runout)):
            self.gcode.register_command(c, fn)
        p.objects["gcode_macro"] = gcode_macro.load_config(wrap("gcode_macro"))
        self.macros = {}
        for sec in fc.sections():
            if sec.startswith("gcode_macro "):
                name = sec.split(None, 1)[1]
                if name in NOT_MACROS or name in NOOPS:
                    continue
                # A Klipper command a macro renames that this test has
                # no module for (SET_PRINT_STATS_INFO, M190, ...): recorded
                if fc.has_option(sec, "rename_existing") and \
                        name not in self.gcode.ready_gcode_handlers:
                    self.gcode.register_command(name, self.record)
                m = gcode_macro.load_config_prefix(wrap(sec))
                p.objects[sec] = m
                self.macros[name] = m
        self.standby = delayed_gcode.load_config_prefix(
            wrap("delayed_gcode _KILN_PAUSE_STANDBY"))
        # _KILN_PRINT_TOP's sample (Discord report #15)
        self.top_poll = delayed_gcode.load_config_prefix(
            wrap("delayed_gcode _KILN_PRINT_TOP_POLL"))
        p.send_event("klippy:connect")
        p.send_event("klippy:ready")
        self.gm._handle_ready()
        self.gcode._handle_ready()
        self.tmpl = {}
        gm = p.objects["gcode_macro"]
        for name in ("before_gcode", "purge_start_gcode", "purge_gcode",
                     "after_gcode"):
            self.tmpl[name] = gm.load_template(wrap("ifs"), name)
        self.swaps = []
        self.refilling = False
    # stand-ins
    def limits(self, gcmd):
        """Klipper's SET_VELOCITY_LIMIT (the four this config sends)"""
        self.record(gcmd)
        lim = self.toolhead.limits
        for key, name in (("VELOCITY", "max_velocity"),
                          ("ACCEL", "max_accel"),
                          ("SQUARE_CORNER_VELOCITY",
                           "square_corner_velocity"),
                          ("MINIMUM_CRUISE_RATIO", "minimum_cruise_ratio")):
            v = gcmd.get_float(key, None, above=0.)
            if v is not None:
                lim[name] = v
    def record(self, gcmd):
        self.calls.append((gcmd.get_command(),
                           dict(gcmd.get_command_parameters())))
    def m104(self, gcmd):
        self.record(gcmd)
        self.ext.status["target"] = gcmd.get_float("S", 0.)
    def m109(self, gcmd):
        self.record(gcmd)
        t = gcmd.get_float("S", 0.)
        self.ext.status["target"] = t
        self.ext.status["temperature"] = t
    def heaters_off(self, gcmd):
        self.record(gcmd)
        self.ext.status["target"] = 0.
    def ifs_swap(self, gcmd):
        """ifs.py's _swap for an empty toolhead: no cut, one purge round"""
        self.record(gcmd)
        self.swaps.append(list(self.gm.get_status()["gcode_position"]))
        new = gcmd.get_int("CHANNEL")
        gm = self.printer.objects["gcode_macro"]
        self.ifs.status["busy"] = True
        self.ifs.status["operation"] = "refill" if self.refilling else "swap"
        try:
            for name, params in (
                    ("before_gcode", {"OLD": 0, "NEW": new}),
                    ("purge_start_gcode", {"OLD": 0, "NEW": new,
                                           "ROUND": 1, "ROUNDS": 1}),
                    ("purge_gcode", {"OLD": 0, "NEW": new, "ROUND": 1,
                                     "ROUNDS": 1, "FLUSH": 90,
                                     "FLUSH_SPEED": 300}),
                    ("after_gcode", {"OLD": 0, "NEW": new})):
                ctx = gm.create_template_context()
                ctx["params"] = params
                self.tmpl[name].run_gcode_from_command(ctx)
        finally:
            self.ifs.status["busy"] = False
            self.ifs.status["operation"] = ""
    def ifs_runout(self, gcmd):
        """ifs.py's IFS_RUNOUT with a refill armed (slot 1 -> 2): the swap,
        the tool map, then RESUME (_refill_swap; printer.ifs operation
        refill while its swap runs)"""
        self.record(gcmd)
        self.refilling = True
        try:
            self.gcode.run_script_from_command(
                "IFS_SWAP CHANNEL=2\nIFS_MAP_TOOL TOOL=0 SLOT=2\nRESUME")
        finally:
            self.refilling = False
    # helpers
    def run(self, script):
        mark = len(self.toolhead.moves)
        self.gcode.run_script_from_command(script)
        return self.toolhead.moves[mark:]
    def sent(self, script, *names):
        mark = len(self.calls)
        moves = self.run(script)
        return moves, [c for c in self.calls[mark:] if c[0] in names]
    def var(self, macro, name):
        return self.macros[macro].variables[name]
    def runout(self):
        """[adc_filament_sensor toolhead] pause_on_runout: the pause command
        first, then "PAUSE" and its runout_gcode (IFS_RUNOUT)"""
        self.pr.send_pause_command()
        return self.run("PAUSE\nIFS_RUNOUT")
    def state(self):
        """The G-code state the print sees: modes, offsets, X/Y/Z, the
        G-code E (the extruder moved more physically: the prime, a purge)"""
        g = self.gm
        return dict(absolute_coord=g.absolute_coord,
                    allow_absolute_extrude=g.allow_absolute_extrude,
                    base_position=[round(v, 9) for v in g.base_position[:3]],
                    last_position=[round(v, 9) for v in g.last_position[:3]],
                    gcode_e=round(g.last_position[3] - g.base_position[3],
                                  9),
                    homing_position=list(g.homing_position),
                    speed=g.speed, speed_factor=g.speed_factor,
                    extrude_factor=g.extrude_factor,
                    is_paused=self.pr.is_paused)


def print_setup(m, z=0.2, x=120., y=80.):
    """A print mid-layer: Z offset, absolute extrusion, M220/M221, a G92."""
    m.run("SET_GCODE_OFFSET Z=0.05\nG90\nM82\nM220 S80\nM221 S95\n"
          "G92 E10\nG1 X%s Y%s Z%s F7200\nG1 E11.5 F1800\nG1 X%s F4800"
          % (x, y, z, x + 1.))


def xyz(moves):
    return [tuple(round(v, 6) for v in mv[0][:3]) for mv in moves]


def e_of(moves):
    return [round(mv[0][3], 6) for mv in moves]


BRUSH_X = (65., 78.)


def check_safe_path(test, start, moves):
    """No diagonal X/Y move at all, and no move with X changing while Y is
    past Y 220 (the box column and the chute lever beside it), except the
    brush strokes between X65 and X78 at the box (_NOZZLE_BRUSH, stock's)."""
    prev = start
    for mv in moves:
        cur = mv[0]
        dx = abs(cur[0] - prev[0]) > 1e-9
        dy = abs(cur[1] - prev[1]) > 1e-9
        test.assertFalse(dx and dy, "diagonal %s -> %s" % (prev, cur))
        if dx and max(prev[1], cur[1]) > OUT_Y + 1e-9:
            brush = all(BRUSH_X[0] - 1e-9 <= v <= BRUSH_X[1] + 1e-9
                        for v in (prev[0], cur[0]))
            test.assertTrue(brush, "X move inside the box column: %s -> %s"
                            % (prev, cur))
        prev = cur


def strokes(moves):
    """The brush's points at the box (X65-78, Y229)"""
    return [p for p in xyz(moves) if p[1] == BOX[1] and p[0] >= BRUSH_X[0]]


class Pause(unittest.TestCase):
    def test_parks_via_safe_path(self):
        m = Machine()
        print_setup(m)
        sx, sy, sz, se = m.gm.last_position
        before = m.state()
        start = tuple(m.toolhead.pos)
        moves = m.run("PAUSE")
        self.assertTrue(m.pr.is_paused)
        gz = sz - 0.05            # G-code Z
        lz = gz + LIFT
        # 1. retract only (E down by RETRACT at 100 % flow)
        self.assertEqual(xyz(moves[:1]), [(sx, sy, sz)])
        self.assertAlmostEqual(moves[0][0][3], se - RETRACT)
        # 2. Z only, lift (toolhead Z = G-code Z + offset)
        self.assertEqual(xyz(moves[1:2]), [(sx, sy, round(lz + 0.05, 6))])
        # 3. X at the print's Y, then Y 220, then into the box along Y
        self.assertEqual(xyz(moves[2:]),
                         [(BOX[0], sy, round(lz + 0.05, 6)),
                          (BOX[0], OUT_Y, round(lz + 0.05, 6)),
                          (BOX[0], BOX[1], round(lz + 0.05, 6))])
        check_safe_path(self, start, moves)
        # 100 % speed: the box move at F3000 = 50 mm/s, not 80 %
        self.assertAlmostEqual(moves[-1][1], 50.)
        st = m.macros["_KILN_PAUSE_STATE"].variables
        self.assertEqual(st["parked"], 1)
        self.assertAlmostEqual(st["pos"]["z"], gz)
        self.assertAlmostEqual(st["lz"], round(lz, 3))
        self.assertAlmostEqual(st["retracted"], RETRACT)
        self.assertAlmostEqual(st["target"], PRINT_T)
        # The print's modes, speed and flow kept (only E/XYZ moved)
        after = m.state()
        for k in ("absolute_coord", "allow_absolute_extrude", "speed",
                  "speed_factor", "extrude_factor"):
            self.assertEqual(after[k], before[k], k)

    def test_from_box_column_leaves_along_y(self):
        # A pause with the head past Y 220 away from the box X (a purge
        # tower at the back): out along Y first, then X
        m = Machine(start=(150., 225., 5., 0.))
        m.run("G90\nG1 X150 Y225 Z5 F6000")
        start = tuple(m.toolhead.pos)
        moves = m.run("PAUSE")
        travel = [mv for mv in moves if mv[0][:2] != start[:2]]
        self.assertEqual(xyz(travel)[0][:2], (150., OUT_Y))
        check_safe_path(self, start, moves)
        self.assertEqual(xyz(moves)[-1][:2], BOX)

    def test_idempotent(self):
        m = Machine()
        print_setup(m)
        m.run("PAUSE")
        st = dict(m.macros["_KILN_PAUSE_STATE"].variables)
        self.assertEqual(m.run("PAUSE"), [])
        self.assertEqual(m.run("PAUSE"), [])
        self.assertEqual(dict(m.macros["_KILN_PAUSE_STATE"].variables), st)

    def test_not_homed_no_move(self):
        m = Machine()
        print_setup(m)
        m.toolhead.homed = ""
        self.assertEqual(m.run("PAUSE"), [])
        self.assertTrue(m.pr.is_paused)
        self.assertEqual(m.var("_KILN_PAUSE_STATE", "parked"), 0)
        # RESUME is Klipper's: nothing moved, nothing to move back
        before = m.state()
        self.assertEqual(m.run("RESUME"), [])
        self.assertFalse(m.pr.is_paused)
        self.assertEqual({k: v for k, v in m.state().items()
                          if k != "is_paused"},
                         {k: v for k, v in before.items()
                          if k != "is_paused"})

    def test_not_in_print_no_move(self):
        m = Machine()
        print_setup(m)
        m.ps.status["state"] = "standby"
        self.assertEqual(m.run("PAUSE"), [])
        self.assertEqual(m.var("_KILN_PAUSE_STATE", "parked"), 0)

    def test_switched_off_as_before(self):
        m = Machine(settings={"enable": "False"})
        print_setup(m)
        sx, sy, sz = m.gm.last_position[:3]
        self.assertEqual(m.run("PAUSE"), [])
        m.run("G90\nG1 X60 Y200 Z5 F6000")
        moves = m.run("RESUME")
        # Klipper's single move back
        self.assertEqual(len(moves), 1)
        self.assertEqual(xyz(moves)[0], (sx + 0., sy, sz))

    def test_lift_capped_at_bottom_switch(self):
        m = Machine()
        print_setup(m, z=217.)
        moves = m.run("PAUSE")
        self.assertTrue(all(mv[0][2] <= Z_BOTTOM + 1e-9 for mv in moves))
        self.assertEqual(xyz(moves)[-1][:2], BOX)
        # The mesh's highest point lowers the cap further
        m2 = Machine(mesh=[[0.0, 0.3], [0.1, 0.2]])
        print_setup(m2, z=217.)
        moves = m2.run("PAUSE")
        cap = Z_BOTTOM - 0.05 - 0.3 - 0.1        # G-code Z
        self.assertAlmostEqual(m2.var("_KILN_PAUSE_STATE", "lz"),
                               round(cap, 3))

    def test_bed_at_bottom_no_move(self):
        m = Machine()
        print_setup(m, z=219.95)
        self.assertEqual(m.run("PAUSE"), [])
        self.assertEqual(m.var("_KILN_PAUSE_STATE", "parked"), 0)

    def test_first_layer_at_least_z5(self):
        m = Machine(settings={"lift": "1.0"})
        print_setup(m, z=0.2)
        moves = m.run("PAUSE")
        self.assertAlmostEqual(m.var("_KILN_PAUSE_STATE", "lz"), 5.0)
        self.assertAlmostEqual(moves[-1][0][2], 5.05)

    def test_cold_no_retract(self):
        m = Machine()
        print_setup(m)
        m.ext.status["temperature"] = 100.
        se = m.gm.last_position[3]
        moves = m.run("PAUSE")
        self.assertEqual(set(e_of(moves)), {round(se, 6)})
        self.assertEqual(m.var("_KILN_PAUSE_STATE", "retracted"), 0.)


class Standby(unittest.TestCase):
    def test_default_keeps_print_temperature(self):
        m = Machine()
        print_setup(m)
        _, sent = m.sent("PAUSE", "M104")
        m.reactor.advance(3600)
        self.assertEqual(m.ext.status["target"], PRINT_T)
        self.assertFalse([c for c in m.calls if c[0] == "M104"])

    def test_standby_after_wait(self):
        m = Machine(settings={"standby_temp": "180", "standby_wait": "5"})
        print_setup(m)
        m.run("PAUSE")
        m.reactor.advance(299)
        self.assertEqual(m.ext.status["target"], PRINT_T)
        m.reactor.advance(2)
        self.assertEqual(m.ext.status["target"], 180.)
        self.assertEqual(m.var("_KILN_PAUSE_STATE", "standby"), 1)
        self.assertAlmostEqual(m.var("_KILN_PAUSE_STATE", "target"),
                               PRINT_T)

    def test_standby_not_above_target(self):
        m = Machine(settings={"standby_temp": "250", "standby_wait": "1"})
        print_setup(m)
        m.run("PAUSE")
        m.reactor.advance(120)
        self.assertEqual(m.ext.status["target"], PRINT_T)

    def test_wait_zero_never(self):
        m = Machine(settings={"standby_temp": "180", "standby_wait": "0"})
        print_setup(m)
        m.run("PAUSE")
        m.reactor.advance(36000)
        self.assertEqual(m.ext.status["target"], PRINT_T)

    def test_resume_cancels_timer(self):
        m = Machine(settings={"standby_temp": "180", "standby_wait": "5"})
        print_setup(m)
        m.run("PAUSE")
        m.reactor.advance(60)
        self.assertLess(m.standby.timer_handler[1], m.reactor.NEVER)
        m.run("RESUME")
        self.assertEqual(m.standby.timer_handler[1], m.reactor.NEVER)
        m.reactor.advance(600)
        self.assertEqual(m.ext.status["target"], PRINT_T)

    def test_cancel_cancels_timer(self):
        m = Machine(settings={"standby_temp": "180", "standby_wait": "5"})
        print_setup(m)
        m.run("PAUSE")
        m.run("CANCEL_PRINT")
        self.assertEqual(m.standby.timer_handler[1], m.reactor.NEVER)
        m.ext.status["target"] = 200.   # a new heat-up after the cancel
        m.reactor.advance(600)
        self.assertEqual(m.ext.status["target"], 200.)

    def test_ifs_busy_waits(self):
        m = Machine(ifs=True, settings={"standby_temp": "180",
                                        "standby_wait": "1"})
        print_setup(m)
        m.run("PAUSE")
        m.ifs.status["busy"] = True
        m.reactor.advance(61)
        self.assertEqual(m.ext.status["target"], PRINT_T)
        m.ifs.status["busy"] = False
        m.reactor.advance(31)
        self.assertEqual(m.ext.status["target"], 180.)


class Resume(unittest.TestCase):
    def resume_check(self, m, moves, sx, sy, sz, lz_tool):
        """Brush at the box, then out, Y, X at the park height, Z down"""
        start = (BOX[0], BOX[1], lz_tool, 0.)
        check_safe_path(self, start, moves)
        pts = xyz(moves)
        # The brush strokes at Y229 between X65 and X78
        self.assertIn((78., BOX[1], round(lz_tool, 6)), pts)
        self.assertIn((65., BOX[1], round(lz_tool, 6)), pts)
        # The last three: Y to the print's Y, X to its X (lifted), then Z
        self.assertEqual(pts[-3:], [(78., sy, round(lz_tool, 6)),
                                    (sx, sy, round(lz_tool, 6)),
                                    (sx, sy, sz)])

    def test_baby_step_in_the_pause_stays(self):
        """Klipper's RESUME puts the offset from before the pause back"""
        for step in (0.1, -0.02):
            m = Machine(ifs=True)
            print_setup(m)
            before = m.state()
            z = m.gm.last_position[2]
            m.run("PAUSE")
            # (Klipper's own: the wrapper calls it, and saves the step)
            m.run("_SET_GCODE_OFFSET Z_ADJUST=%s MOVE=1" % step)
            m.run("RESUME")
            after = m.state()
            self.assertAlmostEqual(m.gm.homing_position[2], 0.05 + step)
            self.assertAlmostEqual(m.gm.last_position[2], z + step)
            self.assertAlmostEqual(m.gm.get_status()["gcode_position"][2],
                                   0.2)
            for k in ("base_position", "last_position", "homing_position"):
                before.pop(k), after.pop(k)
            self.assertEqual(before, after)
            # and a second pause: not once more
            m.run("PAUSE")
            m.run("RESUME")
            self.assertAlmostEqual(m.gm.homing_position[2], 0.05 + step)
            self.assertAlmostEqual(m.gm.last_position[2], z + step)

    def test_resume_reheats_primes_wipes_returns(self):
        m = Machine(ifs=True, settings={"standby_temp": "180",
                                        "standby_wait": "5"})
        print_setup(m)
        sx, sy, sz, se = m.gm.last_position
        ref = Machine(settings={"enable": "False"})
        print_setup(ref)
        ref.run("PAUSE")
        ref.run("RESUME")
        m.run("PAUSE")
        m.reactor.advance(400)
        self.assertEqual(m.ext.status["target"], 180.)
        m.ext.status["temperature"] = 180.
        moves, sent = m.sent("RESUME", "M109")
        self.assertFalse(m.pr.is_paused)
        self.assertEqual([c[1]["S"] for c in sent], ["240.0"])
        # The first move: the prime, retract back + prime, E only, at the
        # box; no other E move after it
        first = moves[0]
        self.assertEqual(tuple(first[0][:2]), BOX)
        self.assertAlmostEqual(first[0][3] - (se - RETRACT),
                               RETRACT + PRIME)
        self.assertEqual({mv[0][3] for mv in moves}, {first[0][3]})
        lz_tool = sz + LIFT
        self.resume_check(m, moves, sx, sy, sz, lz_tool)
        # PETG with material_passes {'PETG': 2}: two passes, 12 strokes
        # (this run: default material_passes {}, so one pass of 6)
        self.assertEqual(len(strokes(moves)), 1 + 6)
        # Ends in exactly the print's G-code state (as without the park)
        self.assertEqual(m.state(), ref.state())
        self.assertEqual(m.var("_KILN_PAUSE_STATE", "parked"), 0)
        self.assertEqual(m.var("_KILN_PAUSE_STATE", "retracted"), 0.)

    def test_material_passes(self):
        m = Machine(ifs=True)
        m.fc.set("gcode_macro _NOZZLE_BRUSH", "variable_material_passes",
                 "{'PETG': 2}")
        m.macros["_NOZZLE_BRUSH"].variables["material_passes"] = {
            "PETG": 2}
        print_setup(m)
        m.run("PAUSE")
        moves = m.run("RESUME")
        self.assertEqual(len(strokes(moves)), 1 + 12)

    def test_no_wipe(self):
        m = Machine(settings={"wipe": "False"})
        print_setup(m)
        sx, sy, sz = m.gm.last_position[:3]
        m.run("PAUSE")
        moves = m.run("RESUME")
        pts = xyz(moves)
        lz_tool = sz + LIFT
        self.assertEqual(pts[1:], [(BOX[0], OUT_Y, round(lz_tool, 6)),
                                   (BOX[0], sy, round(lz_tool, 6)),
                                   (sx, sy, round(lz_tool, 6)),
                                   (sx, sy, sz)])

    def test_hot_no_heat(self):
        m = Machine()
        print_setup(m)
        m.run("PAUSE")
        _, sent = m.sent("RESUME", "M109")
        self.assertEqual(sent, [])

    def test_heater_off_in_pause_reheats(self):
        m = Machine()
        print_setup(m)
        m.run("PAUSE")
        m.run("M104 S0")
        m.ext.status["temperature"] = 60.
        _, sent = m.sent("RESUME", "M109")
        self.assertEqual([c[1]["S"] for c in sent], ["240.0"])

    def test_moved_in_pause_back_to_box_first(self):
        m = Machine()
        print_setup(m)
        sx, sy, sz = m.gm.last_position[:3]
        m.run("PAUSE")
        m.run("G90\nG1 Y215 F6000\nG1 X150 Z3 F6000")
        start = tuple(m.toolhead.pos)
        moves = m.run("RESUME")
        check_safe_path(self, start, moves)
        pts = xyz(moves)
        lz_tool = sz + LIFT
        # Up to the park height first, then X, then into the box
        self.assertEqual(pts[0], (150., 215., round(lz_tool, 6)))
        self.assertEqual(pts[1:4], [(BOX[0], 215., round(lz_tool, 6)),
                                    (BOX[0], OUT_Y, round(lz_tool, 6)),
                                    (BOX[0], BOX[1], round(lz_tool, 6))])
        self.assertEqual(pts[-1], (sx, sy, sz))

    def test_resume_twice(self):
        m = Machine()
        print_setup(m)
        m.run("PAUSE")
        m.run("RESUME")
        self.assertEqual(m.run("RESUME"), [])

    def test_failed_heat_stays_paused(self):
        m = Machine()
        print_setup(m)
        m.run("PAUSE")
        m.run("M104 S0")
        m.ext.status["temperature"] = 60.
        def boom(gcmd):
            raise gcmd.error("heater fault")
        m.gcode.register_command("M109", None)
        m.gcode.register_command("M109", boom)
        with self.assertRaises(gcode.CommandError):
            m.run("RESUME")
        self.assertTrue(m.pr.is_paused)
        self.assertEqual(m.var("_KILN_PAUSE_STATE", "parked"), 1)


class FailedSwap(unittest.TestCase):
    """Issue #133: after an IFS colour change that failed in the print,
    RESUME is refused, before anything moves, until the slot it was
    loading is in the toolhead; FORCE=1 resumes anyway. The same through
    zmod-compat's RESUME and AFC's AFC_RESUME (which calls the RESUME it
    renamed)."""

    def failed(self, zmod=False):
        m = Machine(zmod=zmod, ifs=True)
        print_setup(m)
        m.start = tuple(m.gm.last_position[:3])
        m.run("PAUSE")
        m.check.resume_needs, m.check.channel = 3, 4
        return m

    def refused(self, m, script="RESUME"):
        mark = len(m.toolhead.moves)
        with self.assertRaises(gcode.CommandError) as cm:
            m.run(script)
        self.assertIn("RESUME refused: the colour change to slot 3 failed",
                      str(cm.exception))
        self.assertIn("RESUME FORCE=1", str(cm.exception))
        self.assertEqual(m.toolhead.moves[mark:], [])
        self.assertTrue(m.pr.is_paused)
        self.assertEqual(m.var("_KILN_PAUSE_STATE", "parked"), 1)

    def test_refused_then_loaded(self):
        for zmod in (False, True):
            m = self.failed(zmod)
            sx, sy, sz = m.start
            self.refused(m)
            self.refused(m)
            m.check.channel = 3         # slot 3 loaded (ifs.py clears it)
            moves = m.run("RESUME")
            self.assertFalse(m.pr.is_paused, zmod)
            self.assertEqual(xyz(moves)[-1], (sx, sy, round(sz, 6)), zmod)
            self.assertEqual(m.check.resume_needs, 0)

    def test_force(self):
        for zmod in (False, True):
            m = self.failed(zmod)
            sx, sy, sz = m.start
            moves = m.run("RESUME FORCE=1")
            self.assertFalse(m.pr.is_paused, zmod)
            self.assertEqual(xyz(moves)[-1], (sx, sy, round(sz, 6)), zmod)
            self.assertEqual(m.check.resume_needs, 0)

    def test_no_filament_in_the_toolhead(self):
        # A runout: refused before anything moves or heats, also after an
        # M600 without the park, whose RESUME goes back itself
        for zmod, script, settings in (
                (False, "PAUSE", None), (True, "PAUSE", None),
                (True, "M600", {"enable": "False"})):
            with self.subTest(zmod=zmod, script=script):
                m = Machine(zmod=zmod, ifs=True, settings=settings)
                print_setup(m)
                sx, sy, sz = m.gm.last_position[:3]
                m.run(script)
                m.ps.status["state"] = "paused"
                m.check.empty = True
                at, target = len(m.toolhead.moves), m.ext.status["target"]
                for _ in range(2):
                    with self.assertRaises(gcode.CommandError) as cm:
                        m.run("RESUME")
                    self.assertIn("RESUME refused: the toolhead has no "
                                  "filament. Load slot 1", str(cm.exception))
                self.assertEqual(m.toolhead.moves[at:], [])
                self.assertEqual(m.ext.status["target"], target)
                self.assertTrue(m.pr.is_paused)
                m.check.empty = script == "M600"
                moves = m.run("RESUME" + " FORCE=1" * m.check.empty)
                self.assertFalse(m.pr.is_paused)
                self.assertEqual(xyz(moves)[-1], (sx, sy, round(sz, 6)))

    def test_slot_maybe_cut(self):
        # An unload in the pause failed after its cut: refused before
        # anything moves or heats, until the slot is loaded or FORCE=1
        for force in (False, True):
            with self.subTest(force=force):
                m = Machine(ifs=True)
                print_setup(m)
                m.run("PAUSE")
                m.ps.status["state"] = "paused"
                m.check.cut_source = "kiln"
                at, target = len(m.toolhead.moves), m.ext.status["target"]
                with self.assertRaises(gcode.CommandError) as cm:
                    m.run("RESUME")
                self.assertIn("RESUME refused: the unload of slot 1 failed",
                              str(cm.exception))
                self.assertEqual(m.toolhead.moves[at:], [])
                self.assertEqual(m.ext.status["target"], target)
                self.assertTrue(m.pr.is_paused)
                if not force:
                    m.check.cut_source = ""
                m.run("RESUME" + " FORCE=1" * force)
                self.assertFalse(m.pr.is_paused)
                self.assertEqual(m.check.cut_source, "")

    def test_through_afc_resume(self):
        # AFC renames RESUME to _AFC_RENAMED_RESUME_ and its RESUME
        # (AFC_RESUME) calls that with the raw parameters, then clears its
        # error state only after it returned
        m = self.failed()
        afc = {"error_state": True}
        renamed = m.gcode.register_command("RESUME", None)
        m.gcode.register_command("_AFC_RENAMED_RESUME_", renamed)
        def afc_resume(gcmd):
            m.gcode.run_script_from_command(
                "_AFC_RENAMED_RESUME_ " + gcmd.get_raw_command_parameters())
            afc["error_state"] = False
        m.gcode.register_command("RESUME", afc_resume)
        self.refused(m)
        self.assertTrue(afc["error_state"])
        m.run("RESUME FORCE=1")
        self.assertFalse(m.pr.is_paused)
        self.assertFalse(afc["error_state"])

    def test_no_failed_swap_as_before(self):
        m = Machine(ifs=True)
        print_setup(m)
        sx, sy, sz = m.gm.last_position[:3]
        m.run("PAUSE")
        moves = m.run("RESUME")
        self.assertFalse(m.pr.is_paused)
        self.assertEqual(xyz(moves)[-1], (sx, sy, round(sz, 6)))


class InBoxColumn(unittest.TestCase):
    """A print that stopped inside the box column (past Y 220: a pause
    during a slicer purge at the box, zMod's _GOTO_TRASH)"""
    def test_pause_resume_in_box(self):
        for zmod in (False, True):
            for enable in ("True", "False"):
                m = Machine(zmod=zmod, settings={"enable": enable})
                print_setup(m, z=3.0, x=52.5, y=229.)
                sx, sy, sz = m.gm.last_position[:3]
                start = tuple(m.toolhead.pos)
                moves = m.run("PAUSE")
                check_safe_path(self, start, moves)
                start = tuple(m.toolhead.pos)
                moves = m.run("RESUME")
                check_safe_path(self, start, moves)
                self.assertEqual(tuple(round(v, 6) for v in
                                       m.toolhead.pos[:3]),
                                 (round(sx, 6), sy, round(sz, 6)),
                                 (zmod, enable))
                if enable == "True":
                    # X at Y 220, then Y back into the box column, then Z
                    self.assertEqual(xyz(moves)[-3:],
                                     [(sx, OUT_Y, round(sz + LIFT, 6)),
                                      (sx, sy, round(sz + LIFT, 6)),
                                      (sx, sy, round(sz, 6))])

    def test_m600_in_box_park_off(self):
        # zmod-compat's own way back (park off) from a print stopped in
        # the box column: X at Y 220, then Y
        m = Machine(zmod=True, settings={"enable": "False"})
        print_setup(m, z=3.0, x=60., y=229.)
        sx, sy, sz = m.gm.last_position[:3]
        start = tuple(m.toolhead.pos)
        moves = m.run("M600")
        check_safe_path(self, start, moves)
        start = tuple(m.toolhead.pos)
        moves = m.run("RESUME")
        check_safe_path(self, start, moves)
        self.assertEqual(xyz(moves)[-1], (sx, sy, round(sz, 6)))


class Runout(unittest.TestCase):
    def test_runout_refill_swap_resume(self):
        m = Machine(ifs=True)
        print_setup(m)
        sx, sy, sz = m.gm.last_position[:3]
        ref = Machine(settings={"enable": "False"})
        print_setup(ref)
        ref.run("PAUSE")
        ref.run("RESUME")
        start = tuple(m.toolhead.pos)
        moves = m.runout()
        self.assertFalse(m.pr.is_paused)
        # The swap started at the park (G-code position in the box)
        self.assertEqual(len(m.swaps), 1)
        sw = m.swaps[0]
        self.assertAlmostEqual(sw[0], BOX[0])
        self.assertAlmostEqual(sw[1], BOX[1])
        check_safe_path(self, start, moves)
        # Back over the print lifted, then Z down onto it
        pts = xyz(moves)
        self.assertEqual(pts[-2:], [(sx, sy, round(sz + LIFT, 6)),
                                    (sx, sy, sz)])
        self.assertEqual(m.state(), ref.state())
        self.assertEqual([c for c in m.calls if c[0] == "IFS_MAP_TOOL"],
                         [("IFS_MAP_TOOL", {"TOOL": "0", "SLOT": "2"})])

    def test_runout_no_refill_stays_parked(self):
        m = Machine(ifs=True)
        print_setup(m)
        m.gcode.register_command("IFS_RUNOUT", None)
        m.gcode.register_command("IFS_RUNOUT", m.record)
        m.runout()
        self.assertTrue(m.pr.is_paused)
        self.assertEqual(xyz([(m.toolhead.pos, 0)])[0][:2], BOX)
        # Then a swap by hand in the pause: starts and ends at the park
        moves = m.run("IFS_SWAP CHANNEL=3")
        self.assertEqual(tuple(round(v, 6) for v in m.toolhead.pos[:2]),
                         BOX)
        self.assertTrue(moves)


class PowerLoss(unittest.TestCase):
    def test_pause_after_power_loss_resume(self):
        # ad5x_resume's script: SET_KINEMATIC_POSITION (homed xyz), the
        # print's offset, M83/M82, M220 etc.; then the file runs and the
        # user pauses
        m = Machine(start=(0., 0., 0., 0.))
        m.toolhead.homed = ""
        m.toolhead.pos = [100., 100., 12.3, 0.]
        m.toolhead.homed = "xyz"
        m.run("SET_GCODE_OFFSET Z=0.02\nG90\nG1 X100 Y100 Z12.5 F600\n"
              "M83\nG1 E2 F300\nG1 Z12.3 F600\nM82\nG92 E500\nM220 S100")
        sx, sy, sz = m.gm.last_position[:3]
        moves = m.run("PAUSE")
        self.assertEqual(xyz(moves)[-1][:2], BOX)
        moves = m.run("RESUME")
        self.assertEqual(xyz(moves)[-1], (sx, sy, sz))


class Cancel(unittest.TestCase):
    def test_cancel_from_parked_pause(self):
        m = Machine()
        print_setup(m)
        m.run("PAUSE")
        start = tuple(m.toolhead.pos)
        moves = m.run("CANCEL_PRINT")
        self.assertFalse(m.pr.is_paused)
        self.assertEqual(m.var("_KILN_PAUSE_STATE", "parked"), 0)
        # _PARK_END: bed down, out of the box along Y, then the park spot
        pts = xyz(moves)
        xy = [p for p in pts if p[:2] != start[:2]]
        self.assertEqual(xy[0][:2], (BOX[0], OUT_Y))
        self.assertEqual(xy[-1][:2], (107.5, 215.))
        # X changes only from Y 220 or less (the box left along Y first)
        prev = start
        for mv in moves:
            if abs(mv[0][0] - prev[0]) > 1e-9:
                self.assertLessEqual(max(prev[1], mv[0][1]), OUT_Y + 1e-9)
            prev = mv[0]
        # A RESUME after it does nothing
        self.assertEqual(m.run("RESUME"), [])


class LoadFilament(unittest.TestCase):
    """LOAD_FILAMENT and PURGE_FILAMENT in a pause (Discord report #19):
    parked at the box the whole purge with its drop, never out over the
    print, and RESUME ends as without it; not at the box, 30 mm in place."""

    def parked(self, cmd, pause="PAUSE", zmod=False, **kw):
        """(machine, moves of CMD, calls of CMD, moves of RESUME); the
        state after RESUME checked against a pause without CMD"""
        m, ref = Machine(zmod=zmod, **kw), Machine(zmod=zmod, **kw)
        for x in (m, ref):
            print_setup(x)
            x.run(pause)
            x.ps.status["state"] = "paused"   # as print_stats has it
        ref_state = ref.state()
        z = m.toolhead.pos[2]
        mark = len(m.calls)
        moves = m.run(cmd)
        calls = m.calls[mark:]
        self.assertTrue(m.pr.is_paused)
        # X stays at the box, Y between the box and its front, Z as parked
        for x, y, mz in xyz(moves):
            self.assertEqual(x, BOX[0])
            self.assertTrue(OUT_Y <= y <= BOX[1], y)
            self.assertAlmostEqual(mz, z)
        self.assertEqual(xyz(moves)[-1][:2], BOX)
        self.assertEqual(m.state(), ref_state)
        start = tuple(m.toolhead.pos)
        back = m.run("RESUME")
        check_safe_path(self, start, back)
        ref.run("RESUME")
        self.assertFalse(m.pr.is_paused)
        self.assertEqual(m.state(), ref.state())
        self.assertEqual(xyz(back)[-1], tuple(
            round(v, 6) for v in ref.toolhead.pos[:3]))
        return m, moves, calls, back

    def check_order(self, moves, calls, cool):
        # E: 30 out, 3 back, 2 forward (1 stays back, as the park's), the
        # pull before the first Y move
        e = e_of(moves)
        self.assertEqual([round(b - a, 6) for a, b in zip(e, e[1:])
                          if a != b], [-3., 2.])
        first_y = next(i for i, v in enumerate(xyz(moves)) if v[1] != BOX[1])
        self.assertEqual(len(set(e[:first_y])), 2)
        self.assertEqual([c[1]["P"] for c in calls if c[0] == "G4"],
                         [str(cool), "1000"])
        # The fan the pause had and the print's temperature back
        self.assertEqual([c[1]["S"] for c in calls if c[0] == "M106"],
                         ["0", "125", "128"])
        self.assertEqual([c[1]["S"] for c in calls if c[0] == "M104"][-1],
                         "240.0")

    def test_parked_pause(self):
        for cmd in ("LOAD_FILAMENT", "PURGE_FILAMENT"):
            with self.subTest(cmd=cmd):
                _, moves, calls, _ = self.parked(cmd)
                self.check_order(moves, calls, 5000)

    def test_by_the_loaded_slots_material(self):
        _, moves, calls, _ = self.parked("LOAD_FILAMENT", ifs=True)
        self.check_order(moves, calls, 7000)     # PETG

    def test_m600(self):
        _, moves, calls, _ = self.parked("LOAD_FILAMENT", "M600", zmod=True)
        self.check_order(moves, calls, 5000)

    def test_m600_park_off(self):
        # M600 goes to the box itself
        _, moves, calls, _ = self.parked(
            "LOAD_FILAMENT", "M600", zmod=True,
            settings={"enable": "False"})
        self.check_order(moves, calls, 5000)

    def test_higher_temp_is_not_kept(self):
        m, _, calls, _ = self.parked("PURGE_FILAMENT TEMP=260")
        self.assertEqual([c[1]["S"] for c in calls if c[0] == "M109"],
                         ["260.0"])
        self.assertEqual(m.ext.status["target"], PRINT_T)

    def test_not_at_the_box_stays(self):
        for kw, homed in (({"settings": {"enable": "False"}}, "xyz"),
                          ({}, "")):
            with self.subTest(homed=homed):
                m = Machine(**kw)
                print_setup(m)
                m.toolhead.homed = homed
                m.run("PAUSE")
                m.ps.status["state"] = "paused"
                at = [round(v, 6) for v in m.toolhead.pos[:3]]
                state = m.state()
                moves = m.run("LOAD_FILAMENT")
                self.assertEqual(xyz(moves), [tuple(at)])   # E only
                self.assertEqual(m.state(), state)
                with self.assertRaises(gcode.CommandError):
                    m.run("PURGE_FILAMENT")

    def test_state_limits_and_speed_come_back(self):
        # Idle, G91, half speed and flow: 30 mm all the same, the last way
        # into the box within the box moves' limits, all of it back after
        m = Machine(start=(100., 100., 20., 0.))
        m.ps.status["state"] = "standby"
        m.run("M82\nM220 S50\nM221 S50\nG1 F1234\nG91")
        before = m.state()
        moves = m.run("PURGE_FILAMENT")
        after = m.state()
        for k in ("absolute_coord", "allow_absolute_extrude", "speed",
                  "speed_factor", "extrude_factor"):
            self.assertEqual(after[k], before[k], k)
        self.assertEqual(e_of(moves)[-1], 29.)
        a = [x for x in m.toolhead.accels if x[1][:2] == BOX
             and x[0][:2] != BOX]
        self.assertGreater(len(a), 2)
        self.assertEqual({x[2:] for x in a}, {(BOX_ACCEL, BOX_SCV)})
        self.assertEqual(m.toolhead.limits, PRINT_LIMITS)

    def test_idle_goes_to_the_box(self):
        for y in (80., 229.):
            m = Machine(start=(120. if y < 220 else 78., y, 3., 0.))
            m.ps.status["state"] = "standby"
            start = tuple(m.toolhead.pos)
            moves = m.run("LOAD_FILAMENT")
            check_safe_path(self, start, moves)
            self.assertEqual(xyz(moves)[-1], BOX + (5.,))
            # over the box before the first E move
            e0 = next(i for i, v in enumerate(e_of(moves)) if v)
            self.assertEqual(xyz(moves)[e0][:2], BOX)
            self.assertEqual(e_of(moves)[-1], 29.)

    def test_refused_while_printing(self):
        m = Machine()
        print_setup(m)
        for cmd in ("LOAD_FILAMENT", "PURGE_FILAMENT"):
            with self.assertRaises(gcode.CommandError):
                m.run(cmd)


class ZmodCompat(unittest.TestCase):
    def test_pause_parks(self):
        m = Machine(zmod=True)
        print_setup(m)
        moves = m.run("PAUSE")
        self.assertEqual(xyz(moves)[-1][:2], BOX)
        self.assertEqual(m.var("_KILN_PAUSE_STATE", "parked"), 1)
        self.assertIsNone(m.var("M600", "resume_pos"))
        self.assertEqual(m.run("PAUSE"), [])

    def test_m600_park_then_lift_then_resume(self):
        m = Machine(zmod=True)
        print_setup(m)
        sx, sy, sz = m.gm.last_position[:3]
        ref = Machine(zmod=True, settings={"enable": "False"})
        print_setup(ref)
        ref.run("M600")
        ref.run("RESUME")
        start = tuple(m.toolhead.pos)
        moves = m.run("M600")
        check_safe_path(self, start, moves)
        # Parked, then M600's own lift at the box to print Z + 50
        self.assertEqual(xyz(moves)[-1], (BOX[0], BOX[1],
                                          round(sz + 50., 6)))
        start = tuple(m.toolhead.pos)
        moves = m.run("RESUME")
        check_safe_path(self, start, moves)
        pts = xyz(moves)
        # Brush and travel at M600's height, then Z down
        self.assertEqual(pts[-3:], [(78., sy, round(sz + 50., 6)),
                                    (sx, sy, round(sz + 50., 6)),
                                    (sx, sy, sz)])
        self.assertEqual(m.state(), ref.state())
        self.assertIsNone(m.var("M600", "resume_pos"))
        self.assertEqual(m.var("_KILN_PAUSE_STATE", "parked"), 0)

    def test_m600_near_bottom_never_raises_bed(self):
        # Print Z 212: the park lowers the bed to the cap (the switch minus
        # the offset, the mesh top, 0.1); M600's own cap (5 mm under the
        # switch) is lower: its lift must not move the bed back up
        m = Machine(zmod=True, mesh=[[0.0, 0.3], [0.2, 0.4]])
        print_setup(m, z=212.)
        sx, sy, sz = m.gm.last_position[:3]
        moves = m.run("M600")
        zs = [mv[0][2] for mv in moves]
        self.assertEqual(zs, sorted(zs), "Z went down (bed up): %s" % zs)
        self.assertLessEqual(max(zs), Z_BOTTOM + 1e-9)
        self.assertEqual(xyz(moves)[-1][:2], BOX)
        moves = m.run("RESUME")
        self.assertEqual(xyz(moves)[-1], (sx, sy, round(sz, 6)))

    def test_m600_park_off_as_before(self):
        m = Machine(zmod=True, settings={"enable": "False"})
        print_setup(m)
        sx, sy, sz = m.gm.last_position[:3]
        moves = m.run("M600")
        self.assertEqual(xyz(moves)[0], (sx, sy, round(sz + 50., 6)))
        moves = m.run("RESUME")
        self.assertEqual(xyz(moves), [(BOX[0], sy, round(sz + 50., 6)),
                                      (sx, sy, round(sz + 50., 6)),
                                      (sx, sy, sz)])

    def test_runout_refill_with_zmod(self):
        m = Machine(zmod=True, ifs=True)
        print_setup(m)
        sx, sy, sz = m.gm.last_position[:3]
        moves = m.runout()
        self.assertFalse(m.pr.is_paused)
        self.assertEqual(xyz(moves)[-1], (sx, sy, sz))



def xy_box_moves(m, mark=0):
    """(from, to, accel, scv) of the X/Y moves in or into the box column
    (Y past 220), the brush's run to X78 at Y 220 and the travel out of
    the box (E-only and Z-only moves don't use the toolhead's
    acceleration)"""
    return [a for a in m.toolhead.accels[mark:]
            if a[0][:2] != a[1][:2]
            and (max(a[0][1], a[1][1]) > OUT_Y + 1e-9
                 or BRUSH_X[0] <= a[1][0] <= BRUSH_X[1])]


def brush_runs(moves):
    """How many brush passes: the X65 points at the box"""
    return sum(1 for p in xyz(moves) if p[1] == BOX[1] and p[0] == 65.) // 3


class Limits(unittest.TestCase):
    """Layer shifts after colour changes and auto-refill on v1.2.2-rc1/rc2
    (Discord reports, issue #117 thread): the moves at the box ran at the
    config's 20000 mm/s^2 next to the end of Y's travel."""

    def check(self, m, mark, n_min=1):
        box = xy_box_moves(m, mark)
        self.assertGreaterEqual(len(box), n_min)
        for a in box:
            self.assertLessEqual(a[2], BOX_ACCEL, a)
            self.assertLessEqual(a[3], BOX_SCV, a)
        self.assertEqual(m.toolhead.limits, PRINT_LIMITS)
        return box

    def test_pause_resume_capped_and_restored(self):
        m = Machine(ifs=True)
        print_setup(m)
        mark = len(m.toolhead.accels)
        m.run("PAUSE")
        # The whole park travel (X at the print's Y, Y to the box)
        travel = [a for a in m.toolhead.accels[mark:]
                  if a[0][:2] != a[1][:2]]
        self.assertEqual(len(travel), 3)
        self.assertEqual({a[2] for a in travel}, {BOX_ACCEL})
        self.assertEqual(m.toolhead.limits, PRINT_LIMITS)
        mark = len(m.toolhead.accels)
        moves = m.run("RESUME")
        self.check(m, mark, 10)
        # The way back over the print too; Z down at the print's
        back = [a for a in m.toolhead.accels[mark:]
                if a[0][:2] != a[1][:2]][-2:]
        self.assertEqual({a[2] for a in back}, {BOX_ACCEL})
        self.assertEqual(brush_runs(moves), 1)

    def test_print_below_cap_kept(self):
        # A pause on the first layer (ACCEL=500): the park stays at 500;
        # the brush runs from the config's (5000)
        m = Machine()
        m.toolhead.limits.update(max_accel=500.)
        print_setup(m)
        mark = len(m.toolhead.accels)
        m.run("PAUSE")
        travel = [a for a in m.toolhead.accels[mark:]
                  if a[0][:2] != a[1][:2]]
        self.assertEqual({a[2] for a in travel}, {500.})
        m.run("RESUME")
        self.assertEqual(m.toolhead.limits["max_accel"], 500.)

    def test_refill_capped_and_restored(self):
        for brush in (0, 1):
            m = Machine(ifs=True)
            m.macros["_KILN_IFS_SWAP_WIPE"].variables["swap_brush"] = brush
            print_setup(m)
            mark = len(m.toolhead.accels)
            m.runout()
            self.assertFalse(m.pr.is_paused)
            self.check(m, mark, 20)


class RefillBrush(unittest.TestCase):
    """After an auto-refill whose swap brushed, RESUME doesn't brush a
    second time; every other resume brushes as before."""

    def test_refill_swap_brush_once(self):
        m = Machine(ifs=True)
        m.macros["_KILN_IFS_SWAP_WIPE"].variables["swap_brush"] = 1
        print_setup(m)
        sx, sy, sz = m.gm.last_position[:3]
        start = tuple(m.toolhead.pos)
        mark = len(m.calls)
        moves = m.runout()
        self.assertFalse(m.pr.is_paused)
        self.assertEqual(brush_runs(moves), 1)
        # Never X along the box column (the swap brush ends at X78; the
        # swap's way back into the park used to cross the box at Y 229)
        check_safe_path(self, start, moves)
        self.assertEqual(xyz(moves)[-1], (sx, sy, sz))
        notes = [c for c in m.calls[mark:] if c[0] == "RESPOND"
                 and "no second brush" in c[1].get("MSG", "")]
        self.assertEqual(len(notes), 1)
        self.assertEqual(m.var("_KILN_PAUSE_STATE", "brushed"), 0)
        # The next pause brushes at its RESUME again
        m.ps.status["state"] = "printing"
        m.run("PAUSE")
        self.assertEqual(brush_runs(m.run("RESUME")), 1)

    def test_refill_without_swap_brush_brushes_at_resume(self):
        m = Machine(ifs=True)
        print_setup(m)
        moves = m.runout()
        self.assertEqual(brush_runs(moves), 1)
        self.assertEqual(m.var("_KILN_PAUSE_STATE", "brushed"), 0)

    def test_swap_by_hand_in_pause_still_brushes(self):
        m = Machine(ifs=True)
        m.macros["_KILN_IFS_SWAP_WIPE"].variables["swap_brush"] = 1
        print_setup(m)
        m.run("PAUSE")
        moves = m.run("IFS_SWAP CHANNEL=3")
        self.assertEqual(brush_runs(moves), 1)
        self.assertEqual(m.var("_KILN_PAUSE_STATE", "brushed"), 0)
        self.assertEqual(brush_runs(m.run("RESUME")), 1)

    def test_new_pause_forgets_flag(self):
        # A refill whose RESUME failed leaves brushed; a new pause clears it
        m = Machine(ifs=True)
        print_setup(m)
        m.run("PAUSE")
        m.run("SET_GCODE_VARIABLE MACRO=_KILN_PAUSE_STATE VARIABLE=brushed "
              "VALUE=1")
        m.run("RESUME")
        self.assertEqual(m.var("_KILN_PAUSE_STATE", "brushed"), 0)
        m.run("SET_GCODE_VARIABLE MACRO=_KILN_PAUSE_STATE VARIABLE=brushed "
              "VALUE=1")
        m.run("PAUSE")
        self.assertEqual(m.var("_KILN_PAUSE_STATE", "brushed"), 0)


TREE = (110., 180.)     # the tall part, at the back, printed first
STAR = (110., 40.)      # the short part, in front, printed last
CLEAR = 10.


def layers(m, xy, top, n=40):
    """One part printed layer by layer up to Z top, a second a layer (the
    sample of _KILN_PRINT_TOP runs once a second)"""
    for i in range(1, n + 1):
        m.run("G1 X%s Y%s Z%.3f F6000\nG1 X%s F3000"
              % (xy[0], xy[1], top * i / n, xy[0] + 5.))
        m.reactor.advance(1.)


def by_object(m, tall=120., short=30.):
    """OrcaSlicer's print by object (Discord report #15): the tall tree at
    the back, then up to its top plus the Z hop, over to the star in
    front, down, and the star up to short."""
    m.run("G90\nM83")
    m.run("_KILN_PRINT_TOP START=1")
    layers(m, TREE, tall)
    m.run("G1 Z%.3f F600\nG1 X%s Y%s F12000\nG1 Z0.2 F600"
          % (tall + .4, STAR[0], STAR[1]))
    layers(m, STAR, short)


class PrintByObject(unittest.TestCase):
    """_KILN_PRINT_TOP (Discord report #15): the park at the end, the
    cancel and the pause go below the print's tallest part before they
    cross the plate; a print of one part is as before."""
    def check_clear(self, moves, start, top):
        """Every X/Y move away from start at top + CLEAR or more (toolhead
        Z = G-code Z, no offset here), and Z up before X/Y moves"""
        xy = [mv for mv in moves
              if (abs(mv[0][0] - start[0]) > 1e-6
                  or abs(mv[0][1] - start[1]) > 1e-6)]
        self.assertTrue(xy)
        for mv in xy:
            self.assertGreaterEqual(mv[0][2], top + CLEAR - 1e-6, mv)

    def test_tracks_the_tallest_part(self):
        m = Machine()
        by_object(m)
        self.assertAlmostEqual(m.var("_KILN_PRINT_TOP", "z"), 120.)
        self.assertEqual(m.var("_KILN_PRINT_TOP", "on"), 1)

    def test_print_end_clears_the_tall_part(self):
        # The report: the park went 10 mm down from the star (Z40) and
        # straight back to Y215, through the tree
        m = Machine()
        by_object(m)
        start = tuple(m.toolhead.pos)
        moves = m.run("PRINT_END")
        self.check_clear(moves, start, 120.)
        self.assertEqual(xyz(moves)[-1], (107.5, 215., 130.))
        # Forgotten after the end, the sample stopped
        self.assertEqual(m.var("_KILN_PRINT_TOP", "z"), -1.)
        self.assertEqual(m.var("_KILN_PRINT_TOP", "on"), 0)
        self.assertGreaterEqual(m.top_poll.timer_handler[1],
                                m.reactor.NEVER)
        # last: for a macro that crosses the plate after the print; a second
        # end keeps it, a new start forgets it
        for script, last in (("", 120.), ("_KILN_PRINT_TOP STOP=1", 120.),
                             ("_KILN_PRINT_TOP START=1", -1.)):
            m.run(script)
            self.assertAlmostEqual(m.var("_KILN_PRINT_TOP", "last"), last)

    def test_print_end_one_part_as_before(self):
        # The last part is the tallest: 10 mm down, as before
        m = Machine()
        m.run("G90\nM83\n_KILN_PRINT_TOP START=1")
        layers(m, STAR, 30.)
        start = tuple(m.toolhead.pos)
        moves = m.run("PRINT_END")
        self.assertIn(start[:2] + (40.,), xyz(moves))
        self.assertEqual(xyz(moves)[-1], (107.5, 215., 40.))

    def test_cancel_clears_the_tall_part(self):
        m = Machine()
        by_object(m)
        start = tuple(m.toolhead.pos)
        moves = m.run("CANCEL_PRINT")
        self.check_clear(moves, start, 120.)
        self.assertEqual(m.var("_KILN_PRINT_TOP", "z"), -1.)

    def test_max_z_from_the_slicer(self):
        # OrcaSlicer's PRINT_END MAX_Z=[max_layer_z], higher than sampled
        m = Machine()
        by_object(m)
        moves = m.run("PRINT_END MAX_Z=150.4")
        self.assertEqual(xyz(moves)[-1], (107.5, 215., 160.4))

    def test_max_z_unexpanded_ignored(self):
        m = Machine()
        by_object(m)
        mark = len(m.calls)
        moves = m.run("PRINT_END MAX_Z=[max_layer_z]")
        self.assertTrue(any(c[0] == "RESPOND" and "not a height"
                            in c[1].get("MSG", "") for c in m.calls[mark:]))
        self.assertEqual(xyz(moves)[-1], (107.5, 215., 130.))

    def test_too_tall_to_clear_stays(self):
        # A part the bed can't go 2 mm below (the switch at 220, 0.1 mm
        # short of it): down as far as it goes, no move across
        m = Machine()
        by_object(m, tall=218.5, short=30.)
        start = tuple(m.toolhead.pos)
        moves = m.run("PRINT_END")
        self.assertTrue(all(p[:2] == start[:2] for p in xyz(moves)))

    def test_pause_parks_over_the_tall_part(self):
        m = Machine()
        by_object(m)
        start = tuple(m.toolhead.pos)
        moves = m.run("PAUSE")
        self.check_clear(moves, start, 120.)
        self.assertAlmostEqual(m.var("_KILN_PAUSE_STATE", "lz"), 130.)
        # RESUME travels back at that height, then down to the star
        back = m.run("RESUME")
        self.check_clear([mv for mv in back if mv[0][2] > 30.5],
                         BOX, 120.)
        self.assertAlmostEqual(m.toolhead.pos[2], 30.)

    def test_pause_lift_not_counted(self):
        # Samples only while printing: the pause park's 5 mm isn't the print
        m = Machine()
        m.run("G90\nM83\n_KILN_PRINT_TOP START=1")
        layers(m, STAR, 30.)
        m.run("PAUSE")
        m.ps.status["state"] = "paused"
        m.reactor.advance(1.)
        m.reactor.advance(1.)
        self.assertAlmostEqual(m.var("_KILN_PRINT_TOP", "z"), 30.)
        self.assertEqual(m.var("_KILN_PRINT_TOP", "on"), 1)

    def test_print_over_without_end_forgets(self):
        # An error or a file without PRINT_END: the next sample forgets it
        m = Machine()
        by_object(m)
        m.ps.status["state"] = "error"
        m.reactor.advance(1.)
        self.assertEqual(m.var("_KILN_PRINT_TOP", "z"), -1.)
        self.assertAlmostEqual(m.var("_KILN_PRINT_TOP", "last"), 120.)
        self.assertEqual(m.var("_KILN_PRINT_TOP", "on"), 0)
        self.assertGreaterEqual(m.top_poll.timer_handler[1],
                                m.reactor.NEVER)

    def test_no_print_top_as_before(self):
        # Never started (a file without PRINT_START): 10 mm, as before
        m = Machine()
        m.run("G90\nG1 X110 Y40 Z30 F6000")
        moves = m.run("PRINT_END")
        self.assertEqual(xyz(moves)[-1], (107.5, 215., 40.))

    def test_zmod_goto_trash_clears_the_tall_part(self):
        # zMod files: T<n> then _GOTO_TRASH, at the print's Z after the swap
        m = Machine(zmod=True)
        by_object(m)
        start = tuple(m.toolhead.pos)
        moves = m.run("_GOTO_TRASH")
        self.assertEqual(xyz(moves)[0], start[:2] + (130.,))
        self.check_clear(moves, start, 120.)
        self.assertEqual(xyz(moves)[-1][:2], BOX)

    def test_zmod_sbros_trash_back_down_over_the_print(self):
        # The lift isn't the slicer's: after the wipe, back over the print
        # still lifted, then down to the print's Z where it stopped
        m = Machine(zmod=True)
        by_object(m)
        start = tuple(m.toolhead.pos)
        moves = m.run("_GOTO_TRASH\nG1 E5 F300\n_SBROS_TRASH")
        self.check_clear(moves[:-1], start, 120.)
        self.assertEqual(xyz(moves)[-2], start[:2] + (130.,))
        self.assertEqual(xyz(moves)[-1], start[:3])
        self.assertEqual([round(v, 6) for v in m.gm.last_position[:3]],
                         [round(v, 6) for v in start[:3]])
        self.assertIsNone(m.var("_GOTO_TRASH", "back"))

    def test_zmod_flush_in_rounds(self):
        # zMod's flush_length_2..4: _GOTO_TRASH and _SBROS_TRASH again
        m = Machine(zmod=True)
        by_object(m)
        start = tuple(m.toolhead.pos)
        moves = m.run("_GOTO_TRASH\n_SBROS_TRASH\n_GOTO_TRASH\n_SBROS_TRASH")
        away = [mv for mv in moves if abs(mv[0][2] - start[2]) > 1e-6]
        self.check_clear(away, start, 120.)
        self.assertEqual(xyz(moves)[-1], start[:3])

    def test_zmod_sbros_trash_one_part_as_before(self):
        # No lift: the wipe only, the head stays at the box (zMod's)
        m = Machine(zmod=True)
        m.run("G90\nM83\n_KILN_PRINT_TOP START=1")
        layers(m, STAR, 30.)
        moves = m.run("_GOTO_TRASH\n_SBROS_TRASH")
        self.assertEqual(xyz(moves)[-1], (BOX[0], OUT_Y, 30.))
        self.assertIsNone(m.var("_GOTO_TRASH", "back"))

    def test_zmod_sbros_trash_y_off_the_box(self):
        # X at the box but Y not: into the box first (before: X only)
        m = Machine(zmod=True)
        m.run("G90\nG1 X%s Y100 Z30 F6000" % BOX[0])
        moves = m.run("_SBROS_TRASH")
        self.assertIn((BOX[0], BOX[1], 30.), xyz(moves)[:3])

    def test_zmod_goto_trash_too_tall_says_so(self):
        m = Machine(zmod=True)
        by_object(m, tall=218.5, short=30.)
        mark = len(m.calls)
        m.run("_GOTO_TRASH")
        self.assertTrue(any(c[0] == "RESPOND" and "2 mm" in
                            c[1].get("MSG", "") for c in m.calls[mark:]))

    def test_zmod_m600_over_the_tall_part(self):
        # M600's travel height: its 50 mm, or the tall part + clearance
        m = Machine(zmod=True)
        by_object(m, tall=120., short=30.)
        start = tuple(m.toolhead.pos)
        moves = m.run("M600")
        self.assertAlmostEqual(m.var("M600", "resume_pos")["lz"], 130.)
        self.check_clear(moves, start, 120.)
        m.ext.status["temperature"] = PRINT_T
        back = m.run("RESUME")
        self.check_clear([mv for mv in back if mv[0][2] > 30.5], BOX, 120.)
        self.assertAlmostEqual(m.toolhead.pos[2], 30.)

    def test_zmod_m600_lift_50_when_higher(self):
        m = Machine(zmod=True)
        by_object(m, tall=60., short=30.)
        m.run("M600")
        self.assertAlmostEqual(m.var("M600", "resume_pos")["lz"], 80.)

    def test_zmod_goto_trash_one_part_as_before(self):
        m = Machine(zmod=True)
        m.run("G90\nM83\n_KILN_PRINT_TOP START=1")
        layers(m, STAR, 30.)
        moves = m.run("_GOTO_TRASH")
        self.assertTrue(all(abs(p[2] - 30.) < 1e-6 for p in xyz(moves)))

if __name__ == "__main__":
    unittest.main()
