#!/usr/bin/env python3
"""Test klipper/ad5x/extras/ad5x_envelope.py (the manual-move safe area,
SAFE_AREA, Discord report #6).

usage: test_ad5x_envelope.py [<path to klippy/>]

Without an argument every Klipper object is a stand-in. With a Klipper
checkout's klippy/ (the commit in buildroot/package/klipper/klipper.mk)
the same cases run a second time on Klipper's own code: the G-code
dispatch, gcode_move (G0/G1, G90/G91), gcode_arcs (G2/G3), webhooks'
"gcode/script" endpoint, toolhead.Move and the CoreXY kinematics'
check_move and get_status, so a Klipper update that changes one of the
hook points fails here. That pass needs greenlet, cffi and pyserial.

Cases: the box edges, macros and print files not limited, "further out"
refused from the purge box and the cut spot, Z-only moves, the Z floor's
sources and fallback, homing and probing, a module's own manual_move,
TESTZ, SAFE_AREA, a narrower local.cfg range, a script stopping at its
first error, the error text, another greenlet's move during a hand move,
TESTZ's way up from below the floor (0.5 mm past and back), the status
right after a PROBE, [bed_mesh] zero_reference_position,
and missing hook points (off with a warning, Klipper not stopped).
"""
import logging
import math
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
# klippy/extras on the printer: Kiln's shared modules and the AD5X's
for _layer in ("common", "ad5x"):
    sys.path.insert(0, os.path.join(REPO, "klipper", _layer,
                                    "extras"))
import ad5x_envelope as E  # noqa: E402

failures = 0


def check(name, cond, detail=""):
    global failures
    print("%-66s %s" % (name, "PASS" if cond else "FAIL %s" % (detail,)))
    if not cond:
        failures += 1


# Stand-ins -----------------------------------------------------------

class CommandError(Exception):
    pass


class Coord(tuple):
    """gcode.Coord: x, y, z, e (padded to 4)."""
    def __new__(cls, t):
        t = tuple(t)
        return tuple.__new__(cls, t + (0.,) * (4 - len(t)))


class Mutex:
    def __init__(self):
        self.held = 0

    def __enter__(self):
        self.held += 1

    def __exit__(self, *a):
        self.held -= 1


class Reactor:
    def __init__(self):
        self.callbacks = []

    def monotonic(self):
        return 100.

    def mutex(self):
        return Mutex()

    def register_callback(self, cb):
        self.callbacks.append(cb)


class FakeMove:
    """toolhead.Move as check_move sees it."""
    def __init__(self, toolhead, start_pos, end_pos, speed):
        self.toolhead = toolhead
        self.start_pos = tuple(start_pos)
        self.end_pos = tuple(end_pos)
        self.axes_d = [e - s for s, e in zip(start_pos, end_pos)]
        self.move_d = math.sqrt(sum(d * d for d in self.axes_d[:3]))
        self.is_kinematic_move = self.move_d > 1e-9

    def limit_speed(self, speed, accel):
        pass

    def move_error(self, msg="Move out of range"):
        ep = self.end_pos
        return self.toolhead.printer.command_error(
            "%s: %.3f %.3f %.3f [%.3f]" % (msg, ep[0], ep[1], ep[2], ep[3]))


class FakeKin:
    """corexy's checks: the end point against the homed limits."""
    def __init__(self, lo, hi):
        self.axes_min, self.axes_max = Coord(lo), Coord(hi)
        self.limits = [(1., -1.)] * 3

    def check_move(self, move):
        for i in (0, 1, 2):
            if move.axes_d[i] and not (
                    self.limits[i][0] <= move.end_pos[i] <= self.limits[i][1]):
                raise move.move_error()

    def get_status(self, eventtime):
        return {"homed_axes": "xyz", "axis_minimum": self.axes_min,
                "axis_maximum": self.axes_max}


def real_kin(klippy_mods, lo, hi):
    """Klipper's CoreXYKinematics without its rails (check_move and
    get_status only read limits, axes_min/max and the Z limits)."""
    corexy = klippy_mods["corexy"]
    kin = corexy.CoreXYKinematics.__new__(corexy.CoreXYKinematics)
    kin.axes_min = Coord(lo)
    kin.axes_max = Coord(hi)
    kin.limits = [(1., -1.)] * 3
    kin.max_z_velocity, kin.max_z_accel = 25., 500.
    return kin


class Toolhead:
    max_accel = 20000.
    max_velocity = 500.
    junction_deviation = .02
    mcr_pseudo_accel = 5000.

    def __init__(self, printer, kin, move_cls):
        self.printer = printer
        self.kin = kin
        self.move_cls = move_cls
        self.pos = [110., 110., 10., 0.]
        self.moves = []

    def get_kinematics(self):
        return self.kin

    def get_position(self):
        return list(self.pos)

    def set_position(self, newpos, homing_axes=""):
        self.pos[:3] = newpos[:3]
        for i, a in enumerate("xyz"):
            if a in homing_axes:
                self.kin.limits[i] = (self.kin.axes_min[i],
                                      self.kin.axes_max[i])

    def move(self, newpos, speed):
        move = self.move_cls(self, self.pos, newpos, speed)
        if not move.move_d:
            return
        if move.is_kinematic_move:
            self.kin.check_move(move)
        self.pos[:] = move.end_pos
        self.moves.append(tuple(move.end_pos[:3]))

    def manual_move(self, coord, speed):
        pos = list(self.pos)
        for i, v in enumerate(coord):
            if v is not None:
                pos[i] = v
        self.move(pos, speed)

    def drip_move(self, newpos, speed, completion=None):
        newpos = list(newpos[:3]) + self.pos[3:]
        move = self.move_cls(self, self.pos, newpos, speed)
        if move.move_d:
            self.kin.check_move(move)
        self.pos[:] = move.end_pos

    def get_status(self, eventtime):
        st = dict(self.kin.get_status(eventtime))
        st["position"] = Coord(self.pos)
        return st


class FakeGCmd:
    error = CommandError

    def __init__(self, gcode, cmd, line, params):
        self.gcode, self.cmd, self.line, self.params = gcode, cmd, line, params

    def get_command_parameters(self):
        return self.params

    def get_int(self, name, default=None, minval=None, maxval=None):
        if name not in self.params:
            return default
        v = int(self.params[name])
        if (minval is not None and v < minval) or \
                (maxval is not None and v > maxval):
            raise self.error("bad %s" % (name,))
        return v

    def get_float(self, name, default=None):
        return float(self.params.get(name, default))

    def respond_info(self, msg, log=True):
        self.gcode.respond_info(msg)


class FakeGCode:
    """Klipper's dispatch, simplified: one handler per line, an error ends
    the script (need_ack=False). No args_r: the module uses its own."""
    error = CommandError

    def __init__(self, printer):
        self.printer = printer
        self.mutex = printer.get_reactor().mutex()
        self.handlers = {}
        self.out = []

    def register_command(self, cmd, func, when_not_ready=False, desc=None):
        old = self.handlers.get(cmd)
        if func is None:
            self.handlers.pop(cmd, None)
        else:
            self.handlers[cmd] = func
        return old

    def get_mutex(self):
        return self.mutex

    def register_output_handler(self, cb):
        self.out = cb.__self__

    def respond_info(self, msg, log=True):
        self.out.append("// " + msg)

    def respond_raw(self, msg):
        self.out.append(msg)

    def run_script_from_command(self, script):
        for line in script.split("\n"):
            cmd = E.command_name(line)
            if not cmd:
                continue
            words = line.split(";")[0].upper().split()
            while words and words[0] != cmd.split()[0]:
                words.pop(0)
            params = dict((m.group(1), m.group(2)) for m in re.finditer(
                r"([A-Z_]+)=?(\S*)", " ".join(words[1:])))
            handler = self.handlers.get(cmd)
            if handler is None:
                raise self.error("Unknown command:\"%s\"" % (cmd,))
            handler(FakeGCmd(self, cmd, line, params))

    def run_script(self, script):
        with self.mutex:
            self.run_script_from_command(script)


class FakeGCodeMove:
    """G0/G1 with G90/G91 on the toolhead (gcode_move without offsets)."""
    def __init__(self, gcode, toolhead):
        self.toolhead = toolhead
        self.absolute = True
        for c in ("G0", "G1"):
            gcode.register_command(c, self.cmd_G1)
        gcode.register_command("G90", lambda g: setattr(self, "absolute",
                                                        True))
        gcode.register_command("G91", lambda g: setattr(self, "absolute",
                                                        False))

    def cmd_G1(self, gcmd):
        pos = self.toolhead.get_position()
        for i, a in enumerate("XYZ"):
            if a in gcmd.params:
                v = float(gcmd.params[a])
                pos[i] = v if self.absolute else pos[i] + v
        self.toolhead.move(pos, 100.)


class FakeArcs:
    """G2/G3 as two segments through G1's path (the end point only)."""
    def __init__(self, gcode, toolhead):
        self.toolhead = toolhead
        gcode.register_command("G2", self.cmd_G2)
        gcode.register_command("G3", self.cmd_G2)

    def cmd_G2(self, gcmd):
        pos = self.toolhead.get_position()
        end = list(pos)
        for i, a in enumerate("XY"):
            if a in gcmd.params:
                end[i] = float(gcmd.params[a])
        mid = [(p + e) / 2. for p, e in zip(pos, end)]
        self.toolhead.move(mid, 100.)
        self.toolhead.move(end, 100.)


class FakeWebHooks:
    def __init__(self, gcode):
        self.gcode = gcode
        self._endpoints = {"gcode/script": self._handle_script}

    def _handle_script(self, web_request):
        self.gcode.run_script(web_request.get_str("script"))


class WebRequest:
    def __init__(self, script):
        self.script = script

    def get_str(self, name):
        assert name == "script"
        return self.script


class SaveVariables:
    def __init__(self, variables):
        self.variables = variables

    def get_status(self, eventtime):
        return {"variables": self.variables}


class BedMesh:
    def __init__(self, points):
        self.profiles = {"default": {"points": points}} if points else {}

    def get_status(self, eventtime=None):
        return {"profiles": self.profiles}


class Probe:
    """[probe]: last_probe_position is the bed Z (the trigger minus
    z_offset); a PROBE replaces the object."""
    def __init__(self, z_offset=-.25):
        self.z_offset = z_offset
        self.last = Coord((0., 0., 0.))

    def get_offsets(self, gcmd=None):
        return 0., 0., self.z_offset

    def get_status(self, eventtime):
        return {"last_probe_position": self.last}

    def probe_at(self, trigger_z):
        self.last = Coord((110., 110., trigger_z - self.z_offset))


class ConfigFile:
    def __init__(self, settings=None):
        self.warnings = []
        self.settings = settings or {}

    def get_status(self, eventtime):
        return {"settings": self.settings}

    def runtime_warning(self, msg):
        self.warnings.append(msg)


class Printer:
    def __init__(self):
        self.reactor = Reactor()
        self.objects = {}
        self.handlers = {}
        self.command_error = CommandError

    def get_reactor(self):
        return self.reactor

    def get_start_args(self):
        return {}

    def lookup_object(self, name, default=None):
        return self.objects.get(name, default)

    def add_object(self, name, obj):
        self.objects[name] = obj

    def load_object(self, config, name, default=None):
        return self.objects.get(name, default)

    def register_event_handler(self, event, cb):
        self.handlers.setdefault(event, []).append(cb)

    def send_event(self, event, *args):
        for cb in self.handlers.get(event, []):
            cb(*args)


class Config:
    error = Exception

    def __init__(self, printer, options=None):
        self.printer = printer
        self.options = options or {}

    def get_printer(self):
        return self.printer

    def get(self, name, default=None):
        return self.options.get(name, default)

    def getfloat(self, name, default=None, minval=None, maxval=None,
                 above=None, below=None):
        v = float(self.options.get(name, default))
        if minval is not None and v < minval:
            raise self.error("%s below %s" % (name, minval))
        return v

    def getboolean(self, name, default=None):
        return bool(self.options.get(name, default))

    def getsection(self, name):
        return self


# The machine ---------------------------------------------------------

AD5X_MIN = (-20., -20., -10.)
AD5X_MAX = (225., 232., 220.)


class Machine:
    """A homed AD5X: G-code, gcode_move, arcs, webhooks, toolhead and
    kinematics (stand-ins or Klipper's), the envelope module, and the
    commands a test needs (a macro, a module command, homing, TESTZ,
    PROBE)."""
    def __init__(self, k=None, lo=AD5X_MIN, hi=AD5X_MAX, options=None,
                 center_z=None, mesh=None, probe=True, break_hook=None,
                 settings=None):
        self.k = k
        self.printer = p = Printer()
        if k:
            p.command_error = k["gcode"].CommandError
            self.gcode = k["gcode"].GCodeDispatch(p)
            self.error = k["gcode"].CommandError
        else:
            self.gcode = FakeGCode(p)
            self.error = CommandError
        # Console output (respond_info, respond_raw)
        self.out = []
        self.gcode.register_output_handler(self.out.append)
        p.add_object("gcode", self.gcode)
        self.configfile = ConfigFile(settings)
        p.add_object("configfile", self.configfile)
        kin = real_kin(k, lo, hi) if k else FakeKin(lo, hi)
        self.toolhead = Toolhead(p, kin, k["toolhead"].Move if k
                                 else FakeMove)
        p.add_object("toolhead", self.toolhead)
        if k:
            gm = k["gcode_move"].GCodeMove(Config(p))
            p.add_object("gcode_move", gm)
            p.add_object("gcode_arcs", k["gcode_arcs"].ArcSupport(Config(p)))
            p.add_object("webhooks", k["webhooks"].WebHooks(p))
            k["webhooks"].GCodeHelper(p)
        else:
            FakeGCodeMove(self.gcode, self.toolhead)
            FakeArcs(self.gcode, self.toolhead)
            p.add_object("webhooks", FakeWebHooks(self.gcode))
        p.add_object("save_variables", SaveVariables(
            {} if center_z is None else {"ad5x_center_z": center_z}))
        p.add_object("bed_mesh", BedMesh(mesh))
        self.probe = Probe() if probe else None
        if probe:
            p.add_object("probe", self.probe)
        reg = self.gcode.register_command
        reg("_PURGE_BOX", lambda g: self.gcode.run_script_from_command(
            "G90\nG1 X52.5 Y231 F6000"))
        reg("_CUT", lambda g: self.gcode.run_script_from_command(
            "G90\nG1 Y-7.7\nG1 X-2"))
        reg("ZEST_LIKE", self._zest)
        reg("G28", self._home)
        reg("TESTZ", self._testz)
        reg("PROBE", self._probe)
        self.side_job = None
        if break_hook:
            break_hook(self)
        self.env = E.load_config(Config(p, options or {}))
        p.add_object("ad5x_envelope", self.env)
        p.send_event("klippy:connect")
        p.send_event("klippy:ready")
        for cb in p.reactor.callbacks:
            cb(100.)
        # Homed at X110 Y110 Z10
        self.toolhead.set_position([110., 110., 10.], "xyz")
        if k:
            p.lookup_object("gcode_move").reset_last_position()

    def _zest(self, gcmd):
        # ad5x_zestimate's _clean: its own G1, then manual_move along Y-3
        self.gcode.run_script_from_command("G1 X60 Y-3 F30000")
        for x in (130., 150., 170.):
            self.toolhead.manual_move([x, None, None], 20.)

    def _home(self, gcmd):
        # Homing: forcepos 1.5 x the range past the endstop, drip moves
        th = self.toolhead
        th.set_position([220. - 1.5 * 240., th.pos[1], th.pos[2]], "x")
        th.drip_move([220., th.pos[1], th.pos[2]], 50.)
        th.set_position([th.pos[0], 220. - 1.5 * 240., th.pos[2]], "y")
        th.drip_move([th.pos[0], 220., th.pos[2]], 50.)

    def _testz(self, gcmd):
        # manual_probe's TESTZ Z=<step> (ManualProbeHelper._move_z): on
        # the way up first Z_BOB_MINIMUM (0.5 mm) above the target, then
        # down to it
        if self.side_job is not None:
            import greenlet
            greenlet.greenlet(self.side_job).switch()
        cur = self.toolhead.get_position()[2]
        z = cur + gcmd.get_float("Z", 0.)
        if cur < z + .5:
            self.toolhead.manual_move([None, None, z + .5], 5.)
        self.toolhead.manual_move([None, None, z], 5.)

    def _probe(self, gcmd):
        # A probing move to position_min (allowed), then the result
        th = self.toolhead
        th.drip_move([th.pos[0], th.pos[1], AD5X_MIN[2]], 5.)
        th.set_position([th.pos[0], th.pos[1], self.probe_trigger])
        self.probe.probe_at(self.probe_trigger)

    def api(self, script):
        """Run a script as Moonraker's printer.gcode.script does; the
        error text or None."""
        cb = self.printer.lookup_object("webhooks")._endpoints[
            "gcode/script"]
        try:
            if cb is None:
                # a hook test removed the endpoint: run it as Klipper does
                self.gcode.run_script(script)
            else:
                cb(WebRequest(script))
        except self.error as e:
            return str(e)
        return None

    def file(self, script):
        """Lines from a print file (virtual_sdcard: not the endpoint)."""
        try:
            self.gcode.run_script(script)
        except self.error as e:
            return str(e)
        return None

    def at(self, x, y, z=None):
        z = self.toolhead.pos[2] if z is None else z
        self.toolhead.pos[:3] = [x, y, z]
        if self.k:
            self.printer.lookup_object("gcode_move").reset_last_position()

    def xyz(self):
        return tuple(round(v, 3) for v in self.toolhead.pos[:3])

    def status(self):
        return self.env.get_status(100.)

    def axes(self):
        st = self.toolhead.get_status(100.)
        return (tuple(round(v, 3) for v in st["axis_minimum"][:3]),
                tuple(round(v, 3) for v in st["axis_maximum"][:3]))


MESH = [[-3.5275, -3.531667, -3.563333], [-3.716667, -3.865833, -3.7975],
        [-3.825833, -3.7975, -3.800833]]


def run(k, tag):
    def t(name, cond, detail=""):
        check("%s: %s" % (tag, name), cond, detail)

    # 1. Box edges at +-0.01 (13. the message)
    m = Machine(k)
    for axis, edge, past in (("X", 220, 220.01), ("X", 0, -0.01),
                             ("Y", 220, 220.01), ("Y", 0, -0.01)):
        m.at(110., 110.)
        t("%s%g allowed" % (axis, edge), m.api("G1 %s%g" % (axis, edge))
          is None)
        m.at(110., 110.)
        err = m.api("G1 %s%g" % (axis, past))
        t("%s%g refused" % (axis, past), err is not None, err)
        t("  ... toolhead stays", m.xyz()[:2] == (110., 110.), m.xyz())
    m.at(110., 110.)
    err = m.api("G1 Y231")
    t("13. 'Move out of range' first, the safe area named",
      err is not None and err.startswith(
          "Move out of range (safe area X0-220 Y0-220 Z>=-10.00; "
          "SAFE_AREA): 110.000 231.000"), err)
    t("lower case and an N line number still limited",
      m.api("n10 g1 y231 ; jog") is not None)
    t("relative jog limited", m.api("G91\nG1 X200\nG90") is not None)
    m.api("G90")

    # 2. Macros through the API and print files are not limited
    m.at(110., 110.)
    t("2. _PURGE_BOX through the API allowed", m.api("_PURGE_BOX") is None)
    t("   ... at the box", m.xyz()[:2] == (52.5, 231.), m.xyz())
    m.at(110., 110.)
    t("   _CUT through the API allowed", m.api("_CUT") is None)
    t("   ... at the cutter", m.xyz()[:2] == (-2., -7.7), m.xyz())
    m.at(110., 110.)
    t("   print-file G1 Y231 allowed", m.file("G1 Y231") is None)

    # 3. Further out refused from the purge box and from the cut spot
    m.at(52.5, 231.)
    t("3. box: X sweep refused", m.api("G1 X100") is not None)
    t("   box: Y further out refused", m.api("G1 Y232") is not None)
    t("   box: Y- allowed (closer)", m.api("G1 Y225") is None)
    t("   box: X sweep after it still refused", m.api("G1 X60") is not None)
    t("   box: back inside allowed", m.api("G1 X100 Y200") is None)
    m.at(-2., -7.7)
    t("   cut: Y further out refused", m.api("G1 Y-8") is not None)
    t("   cut: X further out refused", m.api("G1 X-3") is not None)
    t("   cut: diagonal with X further out refused",
      m.api("G1 X-2.5 Y0") is not None)
    t("   cut: Y+ allowed (X stays out)", m.api("G1 Y-5") is None)
    t("   cut: X+ allowed", m.api("G1 X10") is None)
    m.at(110., 110.)
    t("   arc G2 out of the box refused (G2 limited)",
      m.api("G90\nG2 X110 Y240 I0 J65") is not None)
    t("   ... stopped before the edge", m.xyz()[1] <= 220., m.xyz())
    m.at(110., 110.)
    t("   arc G2 inside allowed", m.api("G2 X110 Y200 I0 J45") is None)

    # 3b. Issue #132: homing leaves X (or Y) a little past 220; a jog of
    # another axis is not refused for the axis it leaves alone
    m.at(220.037, 170., 66.967)
    t("3b. X220.037: Y jog allowed", m.api("G1 Y100") is None)
    t("    ... Y moved, X as it was", m.xyz() == (220.037, 100., 66.967),
      m.xyz())
    t("    X220.037: relative Y jog allowed",
      m.api("G91\nG1 Y-10\nG90") is None)
    t("    X220.037: Z jog allowed", m.api("G1 Z60") is None)
    t("    X220.037: X further out refused", m.api("G1 X220.5") is not None)
    t("    X220.037: X+Y with X further out refused",
      m.api("G1 X220.5 Y80") is not None)
    t("    X220.037: back inside along X allowed", m.api("G1 X200") is None)
    m.at(100., 220.05)
    t("    Y220.05: X jog allowed (not the box column)",
      m.api("G1 X150") is None)
    t("    Y220.05: Y further out refused", m.api("G1 Y221") is not None)
    m.at(52.5, 222.)
    t("    Y222 (box column): X sweep refused", m.api("G1 X60") is not None)

    # 4. Z-only moves at box X/Y
    m.at(52.5, 231., 5.)
    t("4. Z up in the purge box allowed", m.api("G1 Z10") is None)
    t("   Z down in the purge box allowed (above floor)",
      m.api("G1 Z2") is None)

    # 5. Floor sources and the lowest one; non-finite ignored
    m = Machine(k, center_z=-4.08416, mesh=MESH)
    st = m.status()
    want = round(-3.865833 - .25 - .5, 4)
    t("5. floor = lowest mesh trigger - 0.5", round(st["z_floor"], 4) ==
      want and st["z_floor_source"] == "bed_mesh", st)
    t("   toolhead axis_minimum.z is the floor", m.axes()[0][2] ==
      round(want, 3), m.axes())
    m.at(110., 110., 0.)
    t("   Z jog to the floor allowed", m.api("G1 Z%.4f" % (want + .001,))
      is None)
    t("   Z jog below it refused", m.api("G1 Z%.4f" % (want - .01,))
      is not None)
    m.at(110., 110., -8.)
    t("   up from below the floor allowed", m.api("G1 Z-7") is None)
    t("   down while below the floor refused", m.api("G1 Z-7.5")
      is not None)
    m = Machine(k, center_z=-4.5, mesh=MESH)
    st = m.status()
    t("   saved centre lower than the mesh wins", st["z_floor_source"] ==
      "saved_center" and abs(st["z_floor"] + 5.) < 1e-9, st)
    m = Machine(k, center_z=float("nan"), mesh=[[float("inf"), -50.,
                                                 "x", None]])
    st = m.status()
    t("   NaN, inf, out of range and junk ignored -> position_min",
      st["z_floor_source"] == "position_min" and st["z_floor"] == -10.,
      st)
    m = Machine(k, center_z=-2.)
    m.probe_trigger = -3.
    st = m.status()
    t("   before it: the saved centre", st["z_floor_source"] ==
      "saved_center" and m.axes()[0][2] == -2.5, (st, m.axes()))
    t("   PROBE through the API (probing to -10) allowed",
      m.api("PROBE") is None)
    st = m.status()
    t("   this session's PROBE counts at once (status and axis_minimum)",
      st["z_floor_source"] == "probe" and abs(st["z_floor"] + 3.5) < 1e-9
      and m.axes()[0][2] == -3.5, (st, m.axes()))
    m.at(110., 110., 0.)
    t("   ... and the move check agrees", m.api("G1 Z-3.5") is None and
      m.api("G1 Z-3.6") is not None)
    zref = {"bed_mesh": {"zero_reference_position": [110., 110.]}}
    m = Machine(k, center_z=-2., mesh=MESH, settings=zref)
    st = m.status()
    t("   [bed_mesh] zero_reference_position: the mesh left out",
      st["z_floor_source"] == "saved_center" and st["z_floor"] == -2.5,
      st)
    m = Machine(k, mesh=MESH, settings=zref)
    t("   ... and nothing else known: position_min",
      m.status()["z_floor_source"] == "position_min", m.status())
    m = Machine(k, mesh=MESH, settings={"bed_mesh": {"probe_count":
                                                      [3, 3]}})
    t("   ... without it the mesh counts", m.status()["z_floor_source"]
      == "bed_mesh", m.status())
    m = Machine(k, center_z=-9.8)
    st = m.status()
    t("   floor never below position_min", st["z_floor"] == -10. and
      st["z_floor_source"] == "saved_center", st)

    # 6. Fallback
    m = Machine(k)
    st = m.status()
    t("6. nothing known: position_min, source position_min",
      st["z_floor"] == -10. and st["z_floor_source"] == "position_min", st)
    t("   the probe's start value (0,0,0) is not a result",
      m.env.triggers(100.) == [], m.env.triggers(100.))
    m = Machine(k, probe=False, center_z=-3.)
    t("   no [probe]: the saved centre still counts",
      m.status()["z_floor_source"] == "saved_center", m.status())

    # 7. Homing and probing at forcepos -140 / Z -10 (G28 through the API)
    m = Machine(k)
    m.at(110., 110., 10.)
    t("7. G28 through the API (forcepos -140) allowed", m.api("G28")
      is None)
    t("   ... homed at 220/220", m.xyz()[:2] == (220., 220.), m.xyz())

    # 8. A module command's own manual_move
    m = Machine(k)
    t("8. Z_OFFSET_ESTIMATE-like command along Y-3 allowed",
      m.api("ZEST_LIKE") is None)
    t("   ... at X170 Y-3", m.xyz()[:2] == (170., -3.), m.xyz())

    # 9. TESTZ limited
    m = Machine(k, center_z=-2.)
    m.at(110., 110., -2.)
    t("9. TESTZ down to the floor allowed", m.api("TESTZ Z=-.5") is None)
    t("   TESTZ below the floor refused", m.api("TESTZ Z=-.1")
      is not None)
    t("   TESTZ up allowed", m.api("TESTZ Z=1") is None)
    # below the floor (a manual probe started lower): TESTZ's way up
    # goes 0.5 mm past the target and back down; only a net move down
    # is refused
    m.at(110., 110., -5.)
    m.toolhead.moves[:] = []
    t("   below the floor: TESTZ Z=1 allowed (up, back down 0.5)",
      m.api("TESTZ Z=1") is None and m.xyz()[2] == -4. and
      [round(v[2], 3) for v in m.toolhead.moves] == [-3.5, -4.],
      (m.xyz(), m.toolhead.moves))
    t("   below the floor: TESTZ Z=.3 allowed", m.api("TESTZ Z=.3") is None
      and m.xyz()[2] == -3.7, m.xyz())
    err = m.api("TESTZ Z=-.5")
    t("   below the floor: TESTZ Z=-.5 refused (net down)",
      err is not None and "Z>=-2.50" in err and m.xyz()[2] == -3.7,
      (err, m.xyz()))
    m.at(110., 110., -1.)
    t("   TESTZ Z=-2 from above to below the floor refused",
      m.api("TESTZ Z=-2") is not None and m.xyz()[2] == -1., m.xyz())
    m.at(110., 110., -5.)
    t("   below the floor: G1 Z-4.5 allowed, G1 Z-4.6 refused",
      m.api("G1 Z-4.5") is None and m.api("G1 Z-4.6") is not None)

    # 10. SAFE_AREA
    m = Machine(k, center_z=-2.)
    t("10. SAFE_AREA shows the area", m.api("SAFE_AREA") is None)
    out = "\n".join(m.out)
    t("    ... X 0 to 220, the floor and its source",
      "X 0 to 220, Y 0 to 220" in out and "-2.50" in out and
      "saved with the default mesh" in out, out)
    m.at(110., 110.)
    t("    ENABLE=0", m.api("SAFE_AREA ENABLE=0") is None)
    t("    ... off: G1 Y231 allowed", m.api("G1 Y231") is None)
    t("    ... off: axis_* are the machine range", m.axes() ==
      (AD5X_MIN, AD5X_MAX) and m.status()["enabled"] is False, m.axes())
    m.at(110., 110.)
    t("    ENABLE=1 back on", m.api("SAFE_AREA ENABLE=1") is None and
      m.api("G1 Y231") is not None and m.status()["enabled"] is True)
    t("    ENABLE=2 refused", m.api("SAFE_AREA ENABLE=2") is not None)
    m = Machine(k, options={"enable": False})
    t("    enable: False: no hooks, Y231 allowed, ENABLE=1 refused",
      m.api("G1 Y231") is None and m.api("SAFE_AREA ENABLE=1")
      is not None and m.status()["enabled"] is False and
      m.axes() == (AD5X_MIN, AD5X_MAX) and not m.configfile.warnings)

    # 11. A narrower local.cfg range, and the options
    m = Machine(k, lo=(5., -20., -10.), hi=(210., 232., 220.))
    st = m.status()
    t("11. local.cfg X 5..210: safe area intersected", m.axes() ==
      ((5., 0., -10.), (210., 220., 220.)) and st["x_min"] == 5. and
      st["x_max"] == 210., (m.axes(), st))
    t("    machine range in the status", list(st["machine_minimum"]) ==
      [5., -20., -10.] and list(st["machine_maximum"]) ==
      [210., 232., 220.], st)
    m.at(100., 100.)
    t("    X209.9 allowed, X210.5 refused", m.api("G1 X209.9") is None and
      m.api("G1 X210.5") is not None)
    m = Machine(k, options={"x_min": 2., "y_max": 215.,
                            "z_floor_margin": 1.}, center_z=-2.)
    t("    options x_min, y_max, z_floor_margin", m.axes() ==
      ((2., 0., -3.), (220., 215., 220.)), m.axes())

    # 12. A script stops at the first error
    m = Machine(k)
    m.at(110., 110.)
    err = m.api("G1 X10\nG1 X300\nG1 X20")
    t("12. multi-line script: error, stops there", err is not None and
      m.xyz()[0] == 10., (err, m.xyz()))
    t("    the lock is free and no hand line left over",
      not m.env.hand_lines and (k or m.gcode.mutex.held == 0))
    m.at(110., 110.)
    t("    a macro after a refused line not limited",
      m.api("_PURGE_BOX") is None)

    # Another greenlet's move during a hand line (a print, a timer)
    if k:
        m = Machine(k)
        m.at(110., 110., 5.)
        seen = []

        def side():
            try:
                m.toolhead.move([110., 231., 5., 0.], 100.)
                seen.append("moved")
            except m.error as e:
                seen.append(str(e))
            m.toolhead.move([110., 110., 5., 0.], 100.)
        m.side_job = side
        m.api("TESTZ Z=1")
        t("another greenlet's move during TESTZ not limited",
          seen == ["moved"], seen)

    # 14. Missing hook points: off, a warning, Klipper not stopped
    def no_endpoint(mm):
        mm.printer.lookup_object("webhooks")._endpoints.pop("gcode/script")
        mm.printer.lookup_object("webhooks")._endpoints[
            "gcode/script"] = None

    def no_kin_status(mm):
        mm.toolhead.kin.get_status = None

    def no_mutex(mm):
        mm.gcode.get_mutex = None

    for name, hook in (("no gcode/script endpoint", no_endpoint),
                       ("kinematics without get_status", no_kin_status),
                       ("gcode without get_mutex", no_mutex)):
        try:
            m = Machine(k, break_hook=hook)
            crashed = None
        except Exception as e:
            crashed = e
        t("14. %s: no exception" % (name,), crashed is None, crashed)
        if crashed is not None:
            continue
        st = m.status()
        warn = m.configfile.warnings
        t("    ... off, Klipper warning names it", st["enabled"] is False
          and len(warn) == 1 and "safe area is off" in warn[0], warn)
        t("    ... status area fields null", st["x_min"] is None and
          st["z_floor"] is None and st["z_floor_source"] is None, st)
        t("    ... console line", any(
            r.startswith("!! ") and "safe area is off" in r
            for r in m.out), m.out)
        t("    ... SAFE_AREA ENABLE=1 refused, kinematics untouched",
          m.api("SAFE_AREA ENABLE=1") is not None and m.env.kin is None
          and "check_move" not in m.toolhead.kin.__dict__)


def load_klippy(path):
    sys.path.insert(0, path)
    sys.path.insert(0, os.path.join(path, "extras"))
    import importlib
    mods = {}
    for name in ("gcode", "webhooks", "toolhead", "gcode_move",
                 "gcode_arcs"):
        mods[name] = importlib.import_module(name)
    mods["corexy"] = importlib.import_module("kinematics.corexy")
    return mods


def main():
    # The module logs its hook failures with a traceback: expected here
    logging.disable(logging.CRITICAL)
    if len(sys.argv) > 2 or (len(sys.argv) == 2 and not os.path.isfile(
            os.path.join(sys.argv[1], "gcode.py"))):
        sys.exit(__doc__)
    # The pure helpers
    check("command_name: N line number, comment, case",
          E.command_name("n5 g1 x10 ; c") == "G1" and
          E.command_name("TESTZ Z=-.1") == "TESTZ" and
          E.command_name("SET_KINEMATIC_POSITION Z=1") ==
          "SET_KINEMATIC_POSITION" and E.command_name("  ") == "")
    box = ((0., 220.), (0., 220.))
    check("xy_allowed: inside, closer, further, sideways",
          E.xy_allowed((300, 300), (220, 220), box) and
          E.xy_allowed((52.5, 231), (52.5, 225), box) and
          not E.xy_allowed((52.5, 231), (100, 231), box) and
          not E.xy_allowed((52.5, 225), (52.5, 226), box) and
          E.xy_allowed((-2, -7.7), (-2, -5), box))
    check("xy_allowed: an axis the move leaves alone is not checked (#132)",
          E.xy_allowed((220.037, 170), (220.037, 100), box) and
          E.xy_allowed((100, 220.05), (150, 220.05), box) and
          E.xy_allowed((-2, 100), (-2, 50), box) and
          not E.xy_allowed((220.037, 170), (220.04, 100), box) and
          not E.xy_allowed((52.5, 222), (60, 222), box) and
          E.xy_allowed((52.5, 231), (100, 200), box))
    run(None, "stand-ins")
    if len(sys.argv) == 2:
        run(load_klippy(sys.argv[1]), "klippy")
    print("test_ad5x_envelope: %s" % ("ok" if not failures else
                                      "%d FAILED" % (failures,)))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
