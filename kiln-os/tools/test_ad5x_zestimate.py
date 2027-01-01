#!/usr/bin/env python3
"""Z_OFFSET_ESTIMATE (klipper/ad5x/extras/ad5x_zestimate.py) on a simulated
printer.

usage: test_ad5x_zestimate.py

The simulated bed: the probe fires at toolhead Z = TRIGGER, the nozzle first
touches CONTACT_ABOVE higher, and the force then rises at STIFFNESS g/mm
(measured on a printer, hot, 2026-11-25: 0.24 mm, about 2100 g/mm). G1 moves
go through a bed mesh and a G-code Z offset, as on a printer after a print
(its adaptive mesh stays loaded); the probe result and manual moves don't.
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
# klippy/extras on the printer: Kiln's shared modules and the AD5X's
for _layer in ("common", "ad5x"):
    sys.path.insert(0, os.path.join(os.path.dirname(HERE), "klipper", _layer,
                                    "extras"))
import ad5x_zestimate  # noqa: E402

Z_OFFSET = -0.25          # ad5x.cfg [probe] z_offset
TRIGGER = -3.74           # toolhead Z where the probe fires
CONTACT_ABOVE = 0.24
STIFFNESS = 2100.         # g/mm
CPG = 56.                 # counts per gram
FAILS = []


def check(name, cond, detail=""):
    print("%s %s %s" % ("ok  " if cond else "FAIL", name, detail))
    if not cond:
        FAILS.append(name)


class CommandError(Exception):
    pass


class Reactor:
    def __init__(self):
        self.t = 100.

    def monotonic(self):
        return self.t

    def pause(self, until):
        self.t = max(self.t, until)


class Coord(tuple):
    @property
    def z(self):
        return self[2]


class Toolhead:
    def __init__(self, sim):
        self.sim = sim
        self.pos = [107.5, 107.5, 20.]

    def manual_move(self, coord, speed):
        for i, v in enumerate(coord[:3]):
            if v is not None:
                self.pos[i] = v
        self.sim.moved()

    def wait_moves(self):
        pass

    def get_status(self, eventtime):
        return {'homed_axes': 'xyz'}


class Probe:
    def __init__(self):
        self.last = Coord((0., 0., 0.))

    def get_status(self, eventtime):
        return {'last_probe_position': self.last}


class Weight:
    counts_per_gram = CPG

    def __init__(self, sim):
        self.sim = sim
        self.base = 8709000

    def _run(self, func, *args):
        return func(*args)

    def _tare(self):
        self.base = self.sim.raw()

    def _request(self, cmd):
        raw = self.sim.raw()
        return "command %s ok. %d %d g" % (cmd, raw,
                                          round((raw - self.base) / CPG))


class Gcode:
    error = CommandError

    def __init__(self, sim):
        self.sim = sim
        self.commands = {}

    def register_command(self, name, func, desc=None):
        self.commands[name] = func

    def run_script_from_command(self, script):
        for line in script.splitlines():
            self.sim.gcode_line(line.strip())


class Sim:
    """mesh: what the loaded bed mesh adds to G1 Z at the bed centre;
    offset: the G-code Z offset."""
    def __init__(self, mesh=0., offset=0.):
        self.mesh, self.offset = mesh, offset
        self.reactor = Reactor()
        self.toolhead = Toolhead(self)
        self.probe = Probe()
        self.weight = Weight(self)
        self.gcode = Gcode(self)
        # lowest toolhead Z and highest force of the moves after the first
        # probe, the probes' own press left out
        self.lowest = None
        self.probes = 0
        self.max_force = 0.

    def force(self):
        return max(0., TRIGGER + CONTACT_ABOVE - self.toolhead.pos[2]) \
            * STIFFNESS

    def raw(self):
        return int(8709000 + self.force() * CPG)

    def moved(self):
        if self.probes:
            z = self.toolhead.pos[2]
            self.lowest = z if self.lowest is None else min(self.lowest, z)
            self.max_force = max(self.max_force, self.force())

    def gcode_line(self, line):
        words = line.split()
        if not words or words[0] in ("G90", "M400", "WEIGHT_TARE"):
            return
        if words[0] == "G1":
            for w in words[1:]:
                axis, val = w[0], float(w[1:])
                if axis in "XY":
                    self.toolhead.pos["XY".index(axis)] = val
                elif axis == "Z":
                    self.toolhead.pos[2] = val + self.mesh + self.offset
            self.moved()
        elif words[0] == "PROBE":
            # The probe stops at the trigger; the result is the bed height
            # in toolhead coordinates (trigger - z_offset)
            self.probes += 1
            self.toolhead.pos[2] = TRIGGER
            self.probe.last = Coord((self.toolhead.pos[0],
                                     self.toolhead.pos[1],
                                     TRIGGER - Z_OFFSET))
        elif words[0] == "SET_GCODE_OFFSET":
            self.offset = float(words[1].split("=")[1])
        else:
            raise AssertionError("unexpected G-code %r" % (line,))


class Printer:
    def __init__(self, sim):
        self.sim = sim
        self.command_error = CommandError

    def get_reactor(self):
        return self.sim.reactor

    def lookup_object(self, name, default=None):
        sim = self.sim
        return {'gcode': sim.gcode, 'toolhead': sim.toolhead,
                'probe': sim.probe, 'ad5x_weight': sim.weight,
                'configfile': ConfigFile(),
                'print_stats': PrintStats(getattr(sim, 'state', 'standby')),
                'save_variables': SaveVariables(),
                'ad5x_soak': getattr(sim, 'soak', None)}.get(name, default)


class Soak:
    """A bed soak calibration running the estimate (ESTIMATE=1), stopped
    after some checks."""
    running = True

    def __init__(self, after):
        self.left = after

    def check_stop(self):
        self.left -= 1
        if self.left < 0:
            raise CommandError("Bed soak calibration stopped")


class ConfigFile:
    def get_status(self, eventtime):
        return {'settings': {'probe': {'z_offset': Z_OFFSET}}}


class PrintStats:
    """Like Klipper's print_stats: during a print get_status works out the
    durations from the eventtime it is given (None would fail there)."""
    def __init__(self, state='standby'):
        self.state = state
        self.start = 100. if state in ('printing', 'paused') else None

    def get_status(self, eventtime):
        if self.start is not None:
            eventtime - self.start
        return {'state': self.state}


class SaveVariables:
    allVariables = {'zoffset': {'z': -0.06}}


class Config:
    def __init__(self, printer):
        self.printer = printer

    def get_printer(self):
        return self.printer

    def getfloatlist(self, name, default=None, **kw):
        return default

    def getfloat(self, name, default=None, **kw):
        return default

    def getint(self, name, default=None, **kw):
        return default


class GCmd:
    def __init__(self, **params):
        self.params = params
        self.info = []

    def get_float(self, name, default=None, **kw):
        return float(self.params.get(name, default))

    def get_int(self, name, default=None, **kw):
        return int(self.params.get(name, default))

    def respond_info(self, msg):
        self.info.append(msg)

    def error(self, msg):
        return CommandError(msg)


def run(mesh, offset, state='standby', soak=None, **params):
    sim = Sim(mesh, offset)
    sim.soak = soak
    sim.state = state
    zest = ad5x_zestimate.AD5XZEstimate(Config(Printer(sim)))
    gcmd = GCmd(**params)
    try:
        zest.cmd_Z_OFFSET_ESTIMATE(gcmd)
    except CommandError as e:
        gcmd.info.append("error: %s" % (e,))
        zest.last = {'estimate': float('nan'), 'first_touch': None}
    return sim, zest.last, gcmd.info


def main():
    # fit_contact on readings from the printer (hot, centre, 2026-11-25)
    pts = [(.26, 21.), (.24, 28.2), (.22, 45.1), (.2, 84.), (.18, 127.7),
           (.16, 154.8), (.14, 198.5), (.12, 247.9), (.1, 300.3)]
    fit = ad5x_zestimate.fit_contact(pts, 75.)
    check("fit on printer readings", fit and abs(fit[0] - .237) < .01,
          "contact %+.3f, %.0f g/mm" % fit[:2])
    check("fit needs rising force",
          ad5x_zestimate.fit_contact([(.3, 50.), (.2, 40.), (.1, 30.)], 1.)
          is None)

    want = round(CONTACT_ABOVE + Z_OFFSET, 3)
    for name, mesh, offset in (("no mesh, no offset", 0., 0.),
                               ("mesh -3.85, offset -0.06", -3.85, -.06),
                               ("mesh +2.0, offset +0.3", 2., .3)):
        for clean in (0, 1):
            sim, last, info = run(mesh, offset, CLEAN=clean)
            tag = "%s, CLEAN=%d" % (name, clean)
            check("estimate: " + tag, abs(last['estimate'] - want) < .015,
                  "%.3f (want %.3f) %s" % (last['estimate'], want,
                                           info[-1][:70] if info else ""))
            # never lower, so never harder, than the probe pressed
            check("never below the trigger: " + tag,
                  sim.lowest is not None and sim.lowest >= TRIGGER - 1e-6,
                  "lowest %+.3f above the trigger"
                  % (sim.lowest - TRIGGER))
            check("no harder than probing: " + tag,
                  sim.max_force <= CONTACT_ABOVE * STIFFNESS + 1.,
                  "%.0f g" % (sim.max_force,))
            check("starts clear of the bed: " + tag,
                  last['first_touch'] is not None
                  and last['first_touch'] < 1.2,
                  "first force at %+.2f" % (last['first_touch'] or 0))

    sim, last, info = run(-3.85, -.06, CLEAN=0)
    check("reply names the estimate",
          any("Z offset estimate" in m for m in info), info[-1][:60])

    sim, last, info = run(0., 0., soak=Soak(20), CLEAN=0)
    check("a calibration's Stop ends it, the nozzle lifted",
          "calibration stopped" in info[-1]
          and sim.toolhead.pos[2] >= TRIGGER + 1.2 - 1e-6, info[-1][:60])

    for state in ('printing', 'paused'):
        try:
            sim, last, info = run(-3.85, -.06, state=state, CLEAN=0)
            check("refused while %s" % state,
                  any("Not during a print" in m for m in info),
                  info[-1][:60] if info else "")
        except Exception as e:
            # Klipper would shut down ("Internal error on command")
            check("refused while %s" % state, False, "%s: %s" % (
                type(e).__name__, e))

    if FAILS:
        print("%d failed" % len(FAILS))
        sys.exit(1)
    print("all passed")


if __name__ == "__main__":
    main()
