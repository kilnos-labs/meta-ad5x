#!/usr/bin/env python3
"""Run klipper/ad5x/extras/ifs.py on Klipper's real reactor against
tools/fake_ifs.py.

usage: test_ifs.py <path to klipper/klippy>

Needs greenlet and cffi (Klipper's reactor builds its C helper on first use).
Printer, G-code, toolhead and config objects are minimal stubs.
"""
import ast
import configparser
import io
import json
import math
import os
import tempfile
import shlex
import subprocess
import sys
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, sys.argv[1])
# klippy/extras on the printer: Kiln's shared modules and the AD5X's, as
# one package (ifs.py imports kiln_materials relatively, PR #125)
extras = types.ModuleType("extras")
extras.__path__ = [os.path.join(REPO, "klipper", _layer, "extras")
                   for _layer in ("ad5x", "common")]
sys.modules["extras"] = extras
import reactor  # noqa: E402  (Klipper)
from extras import ifs  # noqa: E402

# _used_tools reads the module's tools: one IFS, T0-T3
class FOUR_TOOLS:
    tools = (0, 1, 2, 3)

class CommandError(Exception):
    pass

class ConfigError(Exception):
    pass

class Template:
    def __init__(self, name, log):
        self.name, self.log = name, log
    def run_gcode_from_command(self, context=None):
        self.log.append(("template", self.name, dict(context["params"])))

class GCodeMacro:
    def __init__(self, log):
        self.log = log
    def load_template(self, config, option, default=None):
        return Template(option, self.log)
    def create_template_context(self, eventtime=None):
        return {}

class Mutex:
    """What gcode.get_mutex() returns: a reactor mutex, held by the caller."""
    def test(self):
        return False
    def __enter__(self):
        return self
    def __exit__(self, *exc):
        return False

class GCode:
    error = CommandError
    def __init__(self, log):
        self.commands, self.log = {}, log
        self.handler = None     # MCU-mode tests: runs MANUAL_STEPPER lines
        self.reactor = None
    def _check_save(self, script):
        # Klipper's SAVE_VARIABLE waits for its file write (aio_executor)
        if self.reactor is not None and script.startswith("SAVE_VARIABLE"):
            self.reactor.verify_can_pause()
        if script.startswith("SAVE_VARIABLE"):
            # Every save as Klipper's save_variables takes it (file too)
            try:
                save_variable(script)
            except Exception as e:
                self.log.append(("save_error", script, repr(e)))
    def register_command(self, name, func, desc=None):
        # As Klipper's: None removes (returns the old one), a name taken
        # is a config error
        if func is None:
            return self.commands.pop(name, None)
        if name in self.commands:
            raise ConfigError("gcode command %s already registered" % name)
        self.commands[name] = func
    def get_mutex(self):
        return Mutex()
    def run_script_from_command(self, script):
        self._check_save(script)
        self.log.append(("gcode", script))
        if self.handler is not None:
            self.handler(script)
    def run_script(self, script):
        self._check_save(script)
        self.log.append(("script", script))
        if self.handler is not None:
            self.handler(script)
    def respond_info(self, msg):
        self.log.append(("info", msg))

class Toolhead:
    homed = "xyz"
    def wait_moves(self):
        pass
    def get_status(self, eventtime):
        return {"homed_axes": self.homed}

class SaveVariables:
    def __init__(self, variables=None):
        self.allVariables = dict(variables or {})

class Heater:
    min_extrude_temp = 170.
    def __init__(self, target):
        self.target = target
    def get_status(self, eventtime):
        return {"target": self.target, "temperature": self.target}

class Extruder:
    def __init__(self, target):
        self.heater = Heater(target)
    def get_heater(self):
        return self.heater

def save_variable(script):
    """Parse a SAVE_VARIABLE line the way Klipper does (G-code comment cut
    at ";", shlex for the extended parameters, ast.literal_eval for VALUE),
    then write and read it back as save_variables.py does (a plain
    configparser.ConfigParser, interpolation on: a "%" breaks it)."""
    line = script.split(";", 1)[0]
    s = shlex.shlex(line.split(None, 1)[1], posix=True)
    s.whitespace_split = True
    s.commenters = '#;'
    params = dict(a.split('=', 1) for a in s)
    name, value = params["VARIABLE"], ast.literal_eval(params["VALUE"])
    out = configparser.ConfigParser()
    out.add_section('Variables')
    out.set('Variables', name, repr(value))
    f = io.StringIO()
    out.write(f)
    back = configparser.ConfigParser()
    back.read_string(f.getvalue())
    return name, ast.literal_eval(dict(back.items('Variables'))[name])

class Printer:
    command_error = CommandError
    config_error = ConfigError
    def __init__(self, react, log):
        self.reactor, self.log = react, log
        self.objects = {"gcode": GCode(log), "toolhead": Toolhead()}
        self.objects["gcode"].reactor = react
        self.handlers = {}
    def get_reactor(self):
        return self.reactor
    def lookup_object(self, name, default=None):
        return self.objects.get(name, default)
    def load_object(self, config, name):
        return GCodeMacro(self.log)
    def add_object(self, name, obj):
        self.objects[name] = obj
    def register_event_handler(self, event, cb):
        self.handlers[event] = cb
    def send_event(self, event, *params):
        self.log.append(("event", event) + params)
    def is_shutdown(self):
        return False

class IdleTimeout:
    def __init__(self, state):
        self.state = state
    def get_status(self, eventtime):
        return {"state": self.state}

class Config:
    error = Exception
    def __init__(self, printer, opts):
        self.printer, self.opts = printer, opts
    def get_printer(self):
        return self.printer
    def get_name(self):
        return "ifs"
    def get(self, name, default=None):
        return self.opts.get(name, default)
    def getint(self, name, default=None, **kw):
        return int(self.opts.get(name, default))
    def getfloat(self, name, default=None, **kw):
        return float(self.opts.get(name, default))
    def getboolean(self, name, default=None):
        return bool(self.opts.get(name, default))
    def getchoice(self, name, choices, default=None):
        return choices[self.opts.get(name, default)]
    def get_prefix_options(self, prefix):
        return [o for o in self.opts if o.startswith(prefix)]

class HeadAdc:
    """Toolhead sensor stub. With an int: reads 0.5 (empty, inside the stock
    0.30-0.72 band) until that many reads, then 0.9 (present). With a list:
    one value per read, the last one repeating."""
    def __init__(self, after):
        self.after, self.reads = after, 0
    def get_last_value(self):
        self.reads += 1
        if isinstance(self.after, list):
            return 1., self.after[min(self.reads, len(self.after)) - 1]
        return 1., (.9 if self.after is not None and self.reads > self.after
                    else .5)

class PhysicsAdc:
    """Toolhead sensor of fake_ifs.py --physics: present when a lane's tip
    is at the sensor (read from the fake's state file)."""
    def __init__(self, path):
        self.path = path
    def get_last_value(self):
        try:
            with open(self.path) as f:
                return 1., (.9 if json.load(f)["sensor"] else .5)
        except (OSError, ValueError):
            return 1., .5

class QueryAdc:
    def __init__(self, after):
        adc = PhysicsAdc(after[1]) if isinstance(after, tuple) \
            else HeadAdc(after)
        self.adc = {"temperature_sensor filamentValue": adc}

class PrintStats:
    """printer.print_stats state, for the in-print purge mode; layer: the
    info.current_layer SET_PRINT_STATS_INFO sets (None: not set)."""
    def __init__(self, state, layer=None):
        self.state, self.layer = state, layer
    def get_status(self, eventtime):
        return {"state": self.state,
                "info": {"total_layer": None if self.layer is None else 100,
                         "current_layer": self.layer}}

class PauseResume:
    """printer.pause_resume: paused or not, and the pause a runout sends."""
    def __init__(self, paused=False):
        self.paused, self.sent = paused, 0
    def get_status(self, eventtime):
        return {"is_paused": self.paused}
    def send_pause_command(self):
        self.sent += 1

class GCodeMove:
    """printer.gcode_move: the print position (G-code coordinates)."""
    def __init__(self, x, y, z=1.):
        self.pos = (x, y, z, 0.)
    def get_status(self, eventtime):
        return {"gcode_position": self.pos}

class ExcludeObject:
    """printer.exclude_object: the slicer's object labels."""
    def __init__(self, objects, current=None):
        self.objects, self.current = objects, current
    def get_status(self, eventtime):
        return {"objects": self.objects, "excluded_objects": [],
                "current_object": self.current}

class ConfigFile:
    """printer.configfile settings, for the nozzle diameter and (more) the
    T0 macro."""
    def __init__(self, nozzle, more=None):
        self.settings = dict({"extruder": {"nozzle_diameter": nozzle}},
                             **(more or {}))
    def get_status(self, eventtime):
        return {"settings": self.settings}

class GCmd:
    error = CommandError
    def __init__(self, log, **params):
        self.params, self.log = params, log
    def get(self, name, default=None):
        return self.params.get(name, default)
    def get_int(self, name, default=None, minval=None, maxval=None):
        v = self.params.get(name, default)
        if v is None:
            return None
        v = int(v)
        if (minval is not None and v < minval) or (
                maxval is not None and v > maxval):
            raise CommandError("%s out of range" % name)
        return v
    def get_float(self, name, default=None, **kw):
        v = self.params.get(name, default)
        return None if v is None else float(v)
    def get_command_parameters(self):
        return {k.upper(): str(v) for k, v in self.params.items()}
    def respond_info(self, msg):
        self.log.append(("info", msg))

# MCU mode (the IFS on Klipper firmware): the feeder and selector are fake
# manual_steppers in reactor time, with no serial link.

class FakeStepper:
    """A manual_stepper. Moves queue back to back at SPEED mm/s, as in
    Klipper. ENABLE=0 stops nothing that is still queued: as in Klipper
    (stepper_enable), the next queued step enables the motor again, so the
    queued moves run to their end. endstop: the
    position a STOP_ON_ENDSTOP=home move stops at, None when it never fires."""
    def __init__(self, react, name, endstop=None):
        self.react, self.name, self.endstop = react, name, endstop
        self.enabled = False
        self.base = 0.      # position where the queue starts
        self.moves = []     # (t0, t1, p0, p1)
        self.queue_end = 0.
        self.sync_end = 0.  # end of the last SYNC=1 move
        self.offset = 0.    # position lost to SET_POSITION, for travel()

    def travel(self, t):
        """Position not reset by SET_POSITION: what the filament moved."""
        return self.position(t) + self.offset

    def position(self, t):
        p = self.base
        for t0, t1, p0, p1 in self.moves:
            if t < t0:
                break
            if t >= t1:
                p = p1
                continue
            return p0 + (p1 - p0) * (t - t0) / (t1 - t0)
        return p

    def stop(self, now):
        # The disable comes after the last SYNC=1 move (the toolhead waits
        # for it); a SYNC=0 move queued past that enables the motor again
        # (Klipper's add_active_callback): it stays on and runs
        if self.queue_end > max(now, self.sync_end) and self.moves:
            return
        self.enabled = False

    def apply(self, kv, now):
        if "ENABLE" in kv:
            if kv["ENABLE"] == "1":
                self.enabled = True
            else:
                self.stop(now)
        if "SET_POSITION" in kv:
            # travel() keeps counting across it
            self.offset += self.position(now) - float(kv["SET_POSITION"])
            self.base = float(kv["SET_POSITION"])
            self.moves = []
            self.queue_end = now
        if "MOVE" not in kv and kv.get("SYNC") == "1":
            # A bare SYNC=1: the toolhead waits for the queued moves
            self.sync_end = self.queue_end
        if "MOVE" in kv:
            if not self.enabled:
                return
            target = float(kv["MOVE"])     # absolute, as in Klipper
            speed = float(kv.get("SPEED", "10"))
            start = max(self.queue_end, now)
            p0 = self.moves[-1][3] if self.moves else self.base
            p1 = target
            homing = kv.get("STOP_ON_ENDSTOP", "")
            if "home" in homing and "try" not in homing:
                if self.endstop is None or not (
                        min(p0, p1) <= self.endstop <= max(p0, p1)):
                    raise CommandError(
                        "No trigger on %s after full movement" % (self.name,))
                p1 = self.endstop
            t1 = start + abs(p1 - p0) / speed
            self.moves.append((start, t1, p0, p1))
            self.queue_end = t1
            if kv.get("SYNC", "1") != "0":
                self.sync_end = t1

class FakeToolhead(Toolhead):
    def __init__(self, react, steppers):
        self.react, self.steppers = react, steppers
    def get_last_move_time(self):
        return max([s.queue_end for s in self.steppers] + [0.])
    def wait_moves(self):
        end = self.get_last_move_time()
        if end > self.react.monotonic():
            self.react.pause(end)

class FakeMcu:
    def estimated_print_time(self, eventtime):
        return eventtime

class FakeAdc:
    """A query_adc channel for the head sensor: filament (0.9) once the
    feeder is past head_at mm, else 0.5 (between the sensor's bands)."""
    def __init__(self, react, feeder, head_at):
        self.react, self.feeder, self.head_at = react, feeder, head_at
    def get_last_value(self):
        now = self.react.monotonic()
        seen = (self.head_at is not None
                and self.feeder.position(now) >= self.head_at)
        return (now, 0.9 if seen else 0.5)

class FakeSdcard:
    def __init__(self, path):
        self.path = path
    def file_path(self):
        return self.path

class FakeQueryAdc:
    def __init__(self, adc):
        self.adc = adc

class Lanes:
    """MCU mode: the lanes and the toolhead sensor, as a query_adc channel.
    The feeder moves the tip of the lane the selector points at
    (printer.ifs.selected); the sensor sees filament (0.9) while a tip is at or
    past sensor mm. install() puts it in place of FakeAdc and keeps the
    tips up to date at every MANUAL_STEPPER line. gears: the extruder
    gears' position; a tip past them moves with every G1 E (a retract stops
    where it leaves them), as in fake_ifs.py --gears."""
    def __init__(self, tips, sensor, gears=None):
        self.tips, self.sensor, self.gears = dict(tips), sensor, gears
        self.last, self.lane, self.mod = 0., 0, None
    def install(self, mod):
        self.mod, self.feeder = mod, mod.fake_steppers["ifs_feeder"]
        mod.printer.objects["query_adc"].adc[
            "temperature_sensor filamentValue"] = self
        inner = mod.gcode.handler
        def handler(script):
            if "MANUAL_STEPPER" in script:
                self.update()
            if self.gears is not None:
                for e in extruder_moves(script):
                    for lane, t in self.tips.items():
                        if t > self.gears:
                            self.tips[lane] = max(t + e, self.gears)
            inner(script)
        mod.gcode.handler = handler
    def update(self):
        pos = self.feeder.travel(self.mod.reactor.monotonic())
        if self.lane in self.tips:
            self.tips[self.lane] += pos - self.last
        self.last = pos
        self.lane = self.mod.get_status(self.mod.reactor.monotonic())[
            "selected"]
    def get_last_value(self):
        self.update()
        seen = any(t >= self.sensor for t in self.tips.values())
        return (self.mod.reactor.monotonic(), 0.9 if seen else 0.5)

class Inlet:
    """temperature_sensor ifs_spoolN_inlet: raw counts, a spool in below
    900 (or above 3100), empty in between."""
    def __init__(self, temp=2048.):
        self.temp = temp
    def get_status(self, eventtime):
        return {"temperature": self.temp}

def inlets(mod, loaded=()):
    """Inlet sensors for the four slots, those in loaded with a spool."""
    found = {}
    for c in (1, 2, 3, 4):
        found[c] = Inlet(500. if c in loaded else 2048.)
        mod.printer.objects["temperature_sensor ifs_spool%d_inlet" % c] = \
            found[c]
    return found

def snapshots(mod, out):
    """Record printer.ifs progress fields at every G-code line and template
    the module runs: (operation, phase, activity, activity_channel,
    target_channel)."""
    def snap():
        s = mod.get_status(mod.reactor.monotonic())
        out.append((s["operation"], s["phase"], s["activity"],
                    s["activity_channel"], s["target_channel"]))
    inner = mod.gcode.handler
    def handler(script):
        snap()
        if inner is not None:
            inner(script)
    mod.gcode.handler = handler
    run = mod._run_template
    def template(tmpl, **params):
        snap()
        run(tmpl, **params)
    mod._run_template = template

def dispatch_manual(script, steppers, react):
    now = react.monotonic()
    for line in script.split("\n"):
        if not line.startswith("MANUAL_STEPPER "):
            continue
        kv = {}
        for token in line.split()[1:]:
            k, _, v = token.partition("=")
            kv[k] = v
        steppers[kv["STEPPER"]].apply(kv, now)

def run_mcu(steps, opts=None, head_at=None, endstop=0., objects=None):
    """Run G-code steps against the module in MCU mode. head_at: feeder
    position (mm) where the toolhead sensor sees filament, None: never.
    endstop: the selector endstop position (0: where the home move ends),
    None: it never fires.
    Returns (log, module, feeder, selector)."""
    log, result = [], {}
    react = reactor.Reactor()
    printer = Printer(react, log)
    feeder = FakeStepper(react, "ifs_feeder")
    selector = FakeStepper(react, "ifs_selector", endstop)
    steppers = {"ifs_feeder": feeder, "ifs_selector": selector}
    printer.objects.update({
        "manual_stepper ifs_feeder": feeder,
        "manual_stepper ifs_selector": selector,
        "toolhead": FakeToolhead(react, [feeder, selector]),
        "mcu": FakeMcu(),
        "query_adc": FakeQueryAdc({
            "temperature_sensor filamentValue": FakeAdc(react, feeder, head_at)}),
    })
    printer.objects.update(objects or {})
    gcode = printer.objects["gcode"]
    gcode.handler = lambda script: dispatch_manual(script, steppers, react)
    cfg = {"status_interval": 0, "poll_interval": .05,
           "load_timeout": 120, "unload_timeout": 120,
           "select_timeout": 1.5, "release_timeout": 1.5}
    cfg.update(opts or {})
    mod = ifs.IFS(Config(printer, cfg))
    mod.fake_steppers = steppers        # the cases read positions through it

    def body(eventtime):
        try:
            printer.handlers["klippy:connect"]()
            for step in steps:
                if callable(step):
                    step(mod)
                    continue
                cmd, params = step
                try:
                    gcode.commands[cmd](GCmd(log, **params))
                    log.append(("ok", cmd))
                except CommandError as e:
                    log.append(("error", cmd, str(e)))
                except ifs.IfsError as e:
                    log.append(("ifs-error", cmd, str(e)))
            result["status"] = mod.get_status(react.monotonic())
        finally:
            printer.handlers["klippy:disconnect"]()
            react.end()
    react.register_callback(body)
    react.run()
    return log, mod, feeder, selector, result.get("status")

def stop_after(seconds, mod):
    """Set the module's stop flag from a reactor timer, as IFS_STOP would."""
    def fire(eventtime):
        mod.stop_requested = True
        return mod.reactor.NEVER
    mod.reactor.register_timer(fire, mod.reactor.monotonic() + seconds)

def extruder_moves(script):
    """The extruder mm of each G1 E line of a G-code script."""
    out = []
    for line in script.split("\n"):
        line = line.strip()
        if line.startswith("G1 E"):
            out.append(float(line.split()[1][1:]))
    return out

def run_case(klippy_log, fake_args, steps, opts=None, head_after=None,
             objects=None, physics=None, gears=None):
    """Start a fake IFS, run G-code steps on the reactor, return the log.
    A step may be a callable, called with the module. objects: extra
    printer objects (save_variables, extruder, ...). physics: extra
    fake_ifs.py arguments for its lane model; the head sensor then follows
    the model."""
    link = os.path.join(tempfile.gettempdir(), "fake-ifs-%d" % os.getpid())
    trace = link + ".trace"
    if os.path.exists(trace):
        os.unlink(trace)
    if physics is not None:
        state = link + ".state"
        if os.path.exists(state):
            os.unlink(state)
        fake_args = fake_args + ["--physics", state] + physics
        if gears is not None:
            # The extruder in the lane model: its moves go to the fake
            ext = link + ".ext"
            open(ext, "w").close()
            fake_args = fake_args + ["--gears", str(gears), "--extruder",
                                     ext]
        head_after = ("physics", state)
        opts = dict(opts or {})
        opts.setdefault("head_sensor", "temperature_sensor filamentValue")
    proc = subprocess.Popen([sys.executable, os.path.join(HERE, "fake_ifs.py"),
                             "--link", link, "--log", trace] + fake_args,
                            stdout=subprocess.PIPE, text=True)
    proc.stdout.readline()
    log, result = [], {}
    react = reactor.Reactor()
    printer = Printer(react, log)
    if opts and "head_sensor" in opts:
        printer.objects["query_adc"] = QueryAdc(head_after)
    printer.objects.update(objects or {})
    cfg = {"serial": link, "status_interval": 0, "poll_interval": .05,
           "load_timeout": 1.5, "unload_timeout": 1.5, "select_timeout": 1.5,
           "release_timeout": 1.5}
    cfg.update(opts or {})
    mod = ifs.IFS(Config(printer, cfg))
    gcode = printer.objects["gcode"]
    if physics is not None and gears is not None:
        def to_fake(moves):
            if moves:
                with open(ext, "a") as f:
                    f.write("".join("%g\n" % (m,) for m in moves))
        gcode.handler = lambda script: to_fake(extruder_moves(script))
        run_template = mod._run_template
        def template(tmpl, **params):
            # What the image's templates do with the extruder
            if tmpl.name == "cut_gcode":
                to_fake([-5.])
            elif tmpl.name == "unload_gcode" and params.get("RETRACT", 1):
                to_fake([-float(params.get("LENGTH", 60))])
            run_template(tmpl, **params)
        mod._run_template = template

    def body(eventtime):
        try:
            printer.handlers["klippy:connect"]()
            for step in steps:
                if callable(step):
                    step(mod)
                    continue
                cmd, params = step
                if cmd == "@ready":
                    # What klippy:ready schedules: status, then pre-feed
                    mod._ready_prefeed(react.monotonic())
                    log.append(("ok", cmd))
                    continue
                if cmd == "@printing":
                    printer.objects["idle_timeout"] = IdleTimeout("Printing")
                    continue
                try:
                    gcode.commands[cmd](GCmd(log, **params))
                    log.append(("ok", cmd))
                except CommandError as e:
                    log.append(("error", cmd, str(e)))
            result["status"] = mod.get_status(react.monotonic())
            result["materials"] = printer.objects[
                "ifs_materials"].get_status(react.monotonic())
            run_case.mod = mod
        finally:
            printer.handlers["klippy:disconnect"]()
            react.end()
    react.register_callback(body)
    react.run()
    proc.terminate()
    proc.wait()
    wire = open(trace).read().splitlines() if os.path.exists(trace) else []
    run_case.materials = result.get("materials")
    return log, result.get("status"), [l.split(" ", 1)[1] for l in wire]

RESULTS = {"PASS": 0, "FAIL": 0}

def check(name, cond):
    print("%-58s %s" % (name, "PASS" if cond else "FAIL"))
    RESULTS["PASS" if cond else "FAIL"] += 1
    return cond

def main():
    ok = True
    t0 = time.time()

    # 1. Identify, status, then a full swap from nothing loaded to channel 2.
    log, st, wire = run_case(None, [], [
        ("IFS_STATUS", {}),
        ("IFS_SWAP", {"CHANNEL": 2}),
    ])
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    ok &= check("connect sends F19, reads version", st and st["version"] == "3.0.7")
    ok &= check("IFS_STATUS succeeds", ("ok", "IFS_STATUS") in log)
    ok &= check("swap from empty: F24, load, 1 round of push + F39",
                [s for s in sent if s.split()[0] in ("F24", "F10", "F39", "F11")]
                == ["F24 C2", "F10 C2 L1000 S1200", "F10 C2 L90 S300", "F39 C2"])
    ok &= check("F112 after the load and after the push",
                sent.count("F112") == 2)
    ok &= check("push extrudes the same length and speed",
                ("gcode", "M83\nG1 E90 F300") in log)
    ok &= check("load uses configured length/speed",
                "F10 C2 L1000 S1200" in sent)
    ok &= check("swap records channel 2", st["channel"] == 2)
    ok &= check("purge template gets OLD=0 NEW=2",
                ("template", "purge_gcode",
                 {"OLD": 0, "NEW": 2, "ROUND": 1, "ROUNDS": 1,
                  "FLUSH": 90., "FLUSH_SPEED": 300.})
                in log)
    ok &= check("no cut when nothing was loaded",
                not any(e[:2] == ("template", "cut_gcode") for e in log))

    # 2. Swap 1 -> 3: cut, unload old, then load new.
    log, st, wire = run_case(None, [], [
        ("IFS_SET_CHANNEL", {"CHANNEL": 1}),
        ("IFS_SWAP", {"CHANNEL": 3}),
    ])
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    moves = [s for s in sent if s.split()[0] in ("F10", "F11", "F24", "F39")]
    ok &= check("swap 1->3: F24 C1, F11 L60 + L70, F24 C3, load, rounds",
                moves == ["F24 C1", "F11 C1 L60 S600", "F11 C1 L70 S1200",
                          "F24 C3", "F10 C3 L1000 S1200",
                          "F10 C3 L90 S300", "F39 C3",
                          "F10 C3 L90 S300", "F39 C3"])
    order = [e[1] for e in log if e[0] == "template"]
    ok &= check("templates: before, cut, unload, 2 purge rounds, after",
                order == ["before_gcode", "cut_gcode", "unload_gcode",
                          "purge_start_gcode", "purge_gcode",
                          "purge_start_gcode", "purge_gcode", "after_gcode"])
    ok &= check("F23 after each purge round",
                [x for x in sent if x.startswith("F23")] == ["F23 C3", "F23 C3"])
    ok &= check("swap records channel 3", st["channel"] == 3)

    # 2b. push_length 0 turns the push off.
    log, st, wire = run_case(None, [], [
        ("IFS_SWAP", {"CHANNEL": 4}),
    ], {"push_length": 0})
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    ok &= check("push_length 0: no push, still released",
                not any(" L0 " in s or s.endswith("L90 S300") for s in sent)
                and "F39 C4" in sent
                and not any(e[0] == "gcode" and "G1 E" in e[1] for e in log))

    # 3. A jammed load is recovered with F15 + back-off + retry.
    log, st, wire = run_case(None, ["--fail-load", "1"], [
        ("IFS_FEED", {"CHANNEL": 4}),
    ], {"load_timeout": .5, "load_retries": 1})
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    ok &= check("jammed load: F15 then F11 C4 L50 then F10 again",
                "F15" in sent and "F11 C4 L50 S600" in sent
                and sent.count("F10 C4 L1000 S1200") == 2)
    ok &= check("jammed load succeeds on retry", ("ok", "IFS_FEED") in log)
    infos = [e[1] for e in log if e[0] == "info"]
    ok &= check("jammed load: the retry is said on the console (Discord #17)",
                any(m.startswith("IFS: loading slot 4 failed (load channel 4"
                                 " faulted") and m.endswith(
                                     "; backing off and trying again (1 of 1)")
                    for m in infos))

    # 4. Two jams with one retry allowed: error, and a reset is sent.
    log, st, wire = run_case(None, ["--fail-load", "2"], [
        ("IFS_FEED", {"CHANNEL": 1}),
    ], {"load_timeout": .5, "load_retries": 1})
    errs = [e for e in log if e[0] == "error"]
    ok &= check("second jam raises a G-code error",
                errs and "load channel 1 faulted" in errs[0][2])
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    i = max(j for j, x in enumerate(sent) if x.startswith("F10 C1"))
    ok &= check("second jam: F15, slot 1 pulled back 60 + 70 (Discord #17)",
                [x for x in sent[i + 1:] if x.split()[0] in ("F15", "F11")]
                == ["F15", "F11 C1 L130 S600", "F15"]
                and errs[0][2].endswith("; slot 1 pulled back"))

    # 4b. No head sensor: F112 after the IFS reports ready.
    log, st, wire = run_case(None, [], [("IFS_FEED", {"CHANNEL": 2})])
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    ok &= check("no head sensor: F112 after the load, then ready",
                ("ok", "IFS_FEED") in log
                and sent.index("F112") > sent.index("F10 C2 L1000 S1200"))

    # 4c. Head sensor sees filament mid-feed: F112 stops the IFS early.
    t = time.time()
    log, st, wire = run_case(None, ["--move-time", "5"], [
        ("IFS_FEED", {"CHANNEL": 3}),
    ], {"head_sensor": "temperature_sensor filamentValue",
        "load_timeout": 10}, head_after=2)
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    ok &= check("head sensor: F112 stops the feed before the move ends",
                ("ok", "IFS_FEED") in log and "F112" in sent
                and time.time() - t < 4)

    # 4c2. IFS firmware 3.0.6 answers F112 with only "F112 ok." (issue
    # #72): loads stopped by F112 still succeed, with and without the
    # head sensor.
    log, st, wire = run_case(None, ["--fw", "3.0.6"],
                             [("IFS_FEED", {"CHANNEL": 2})])
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    ok &= check("3.0.6: F112 'ok.' without 'yes' ends a load (no sensor)",
                ("ok", "IFS_FEED") in log and "F112" in sent
                and not [e for e in log if e[0] == "error"])
    log, st, wire = run_case(None, ["--fw", "3.0.6", "--move-time", "5"], [
        ("IFS_FEED", {"CHANNEL": 3}),
    ], {"head_sensor": "temperature_sensor filamentValue",
        "load_timeout": 10}, head_after=2)
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    ok &= check("3.0.6: head sensor stop with F112 'ok.' succeeds",
                ("ok", "IFS_FEED") in log and "F112" in sent
                and not [e for e in log if e[0] == "error"])

    # 4d. Head sensor never sees filament: the load fails, then retries.
    log, st, wire = run_case(None, [], [
        ("IFS_FEED", {"CHANNEL": 1}),
    ], {"head_sensor": "temperature_sensor filamentValue",
        "load_retries": 1}, head_after=None)
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    errs = [e for e in log if e[0] == "error"]
    ok &= check("head sensor silent: retried, then 'did not reach' error",
                sent.count("F10 C1 L1000 S1200") == 2 and errs
                and "did not reach the toolhead" in errs[0][2])
    ok &= check("head sensor silent: then pulled back 60 + 70 (Discord #17)",
                sent.count("F11 C1 L130 S600") == 1
                and sent.index("F11 C1 L130 S600")
                > max(j for j, x in enumerate(sent) if x.startswith("F10 C1"))
                and errs[0][2].endswith("; slot 1 pulled back"))

    # 4e. Stock retry count: three jams, then success on the fourth load.
    log, st, wire = run_case(None, ["--fail-load", "3"], [
        ("IFS_FEED", {"CHANNEL": 2}),
    ], {"load_timeout": .5})
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    ok &= check("default 3 retries: 3 jams, loaded on the 4th",
                ("ok", "IFS_FEED") in log
                and sent.count("F10 C2 L1000 S1200") == 4)
    ok &= check("default 3 retries: each said on the console",
                [m[-8:] for m in (e[1] for e in log if e[0] == "info")
                 if m.startswith("IFS: loading slot 2 failed")]
                == ["(1 of 3)", "(2 of 3)", "(3 of 3)"])

    # 4f. Toolhead already holds filament: refuse to load.
    log, st, wire = run_case(None, [], [
        ("IFS_FEED", {"CHANNEL": 2}),
    ], {"head_sensor": "temperature_sensor filamentValue"}, head_after=0)
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    errs = [e for e in log if e[0] == "error"]
    ok &= check("toolhead not empty: load refused, nothing fed",
                errs and "still has filament" in errs[0][2]
                and not any(s.startswith("F10") for s in sent))

    # 4g. Sensor says the toolhead is empty: swap skips cut and pull-back.
    log, st, wire = run_case(None, [], [
        ("IFS_SET_CHANNEL", {"CHANNEL": 1}),
        ("IFS_SWAP", {"CHANNEL": 2}),
    ], {"head_sensor": "temperature_sensor filamentValue"}, head_after=2)
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    ok &= check("empty toolhead: no cut, no F11, swap completes",
                ("ok", "IFS_SWAP") in log
                and not any(s.split()[0] == "F11" for s in sent)
                and not any(e[:2] == ("template", "cut_gcode") for e in log)
                and st["channel"] == 2)

    # 4g2. With the sensor, the unload stops (F112) once the toolhead is
    # clear: present at the start, clear during the unload, present again
    # once the new channel arrives.
    log, st, wire = run_case(None, ["--move-time", "3"], [
        ("IFS_SET_CHANNEL", {"CHANNEL": 1}),
        ("IFS_SWAP", {"CHANNEL": 2}),
    ], {"head_sensor": "temperature_sensor filamentValue", "purge_rounds": 1,
        "unload_timeout": 10, "load_timeout": 10, "select_timeout": 10,
        "release_timeout": 10},
        head_after=[.9, .9, .5, .5, .5, .9])
    sent2 = [w[3:] for w in wire if w.startswith("-> ")]
    i11 = sent2.index("F11 C1 L60 S600")
    ok &= check("sensor: unload stopped by F112 when the toolhead clears",
                ("ok", "IFS_SWAP") in log and sent2[i11 + 1:].count("F112") >= 1
                and [x for x in sent2[i11 + 1:] if x.startswith(("F112", "F11"))][:2]
                == ["F112", "F11 C1 L70 S1200"])

    # 4g3. Swap into an empty slot: refused before the cut, nothing moves.
    log, st, wire = run_case(None, ["--silk", "1"], [
        ("IFS_STATUS", {}),
        ("IFS_SET_CHANNEL", {"CHANNEL": 1}),
        ("IFS_SWAP", {"CHANNEL": 3})])
    sent3 = [w[3:] for w in wire if w.startswith("-> ")]
    errs3 = [e for e in log if e[:2] == ("error", "IFS_SWAP")]
    ok &= check("swap into an empty slot: refused, nothing cut or moved",
                errs3 and "slot 3 has no filament" in errs3[0][2]
                and st["channel"] == 1
                and not any(s.split()[0] in ("F10", "F11", "F24", "F39")
                            for s in sent3)
                and not any(e[0] == "template" and e[1] in (
                    "cut_gcode", "unload_gcode", "purge_gcode") for e in log)
                and not any(e[0] == "gcode" and e[1].startswith(("M104", "M109"))
                            for e in log))

    # 4h. F23 after the purge, as stock.
    ok &= check("F23 for the new channel after the purge",
                sent[-1] == "F23 C2")

    # 4i. IFS stuck homing: named error.
    log, st, wire = run_case(None, ["--home-fail"], [
        ("IFS_SELECT", {"CHANNEL": 1}),
    ], {"select_timeout": .5})
    errs = [e for e in log if e[0] == "error"]
    ok &= check("stuck in homing state: E0114 error",
                errs and "homing error (E0114)" in errs[0][2])

    # 5. Refusals and validation.
    log, st, wire = run_case(None, [], [
        ("IFS_FEED", {"CHANNEL": 5}),
        ("IFS_SEND", {"CMD": "M104 S200"}),
        ("IFS_SEND", {"CMD": "F21"}),
        ("IFS_SET_CURRENT", {"MOTOR": "feed", "CURRENT": 20}),
    ])
    errs = [e[1] for e in log if e[0] == "error"]
    ok &= check("channel 5 rejected", "IFS_FEED" in errs)
    ok &= check("IFS_SEND rejects non-F commands", "IFS_SEND" in errs)
    infos = [e[1] for e in log if e[0] == "info"]
    ok &= check("multi-line F21 reply joined",
                any("silk: 1 1 1 1" in i and "stall: 0 0 0 0" in i for i in infos))
    ok &= check("F42 sets feed motor current",
                any("stepper_motor: 1 stepper_motor_irun: 20" in i for i in infos))

    # 5b. Purge rounds from the spool colours.
    def rounds(colors, opts=None, old=1, new=3):
        steps = [("IFS_SET_COLOR", {"CHANNEL": c, "COLOR": v})
                 for c, v in colors.items()]
        steps += [("IFS_SET_CHANNEL", {"CHANNEL": old}),
                  ("IFS_SWAP", {"CHANNEL": new})]
        log, st, wire = run_case(None, [], steps, opts)
        return (len([e for e in log if e[:2] == ("template", "purge_gcode")]),
                log, st)
    ok &= check("flush volume: red->blue 237, black->white 559",
                ifs.flush_volume((255, 0, 0), (0, 0, 255)) == 237
                and ifs.flush_volume((0, 0, 0), (255, 255, 255)) == 559)
    n, log, st = rounds({1: "FF0000", 3: "#0000ff"})
    ok &= check("red->blue: 1 round (volume 237)", n == 1)
    ok &= check("colours in status, normalised",
                st["colors"] == ["#FF0000", None, "#0000FF", None])
    n, log, st = rounds({1: "FF0000", 3: "0000FF"}, {"stock_color_quirk": True})
    ok &= check("stock quirk: red->blue 2 rounds (661, as recorded)", n == 2)
    n, log, st = rounds({1: "000000", 2: "FFFFFF"}, {"stock_color_quirk": True},
                        new=2)
    ok &= check("stock quirk: black->white 1 round (60, as recorded)", n == 1)
    n, log, st = rounds({1: "000000", 2: "FFFFFF"}, new=2)
    ok &= check("black->white: 2 rounds (559)", n == 2)
    n, log, st = rounds({1: "FF0000"})
    ok &= check("unknown colour: 2 rounds", n == 2)
    n, log, st = rounds({1: "FF0000", 3: "0000FF"}, {"purge_rounds": 3})
    ok &= check("purge_rounds set: fixed count", n == 3)
    n, log, st = rounds({1: "red"})
    ok &= check("bad colour rejected",
                any(e[:2] == ("error", "IFS_SET_COLOR") for e in log))

    # 5c. Flush: stock 90 mm at 300 mm/min; the measured ifs_flush gives one
    # round of it; FLUSH=/ROUNDS= per swap (IFS_PURGE_TEST); flush_speed.
    def flushes(steps, opts=None, variables=None):
        objects = {"save_variables": SaveVariables(variables or {})}
        log, st, wire = run_case(None, [], steps, opts, objects=objects)
        return [e[2] for e in log if e[:2] == ("template", "purge_gcode")], log
    bw = [("IFS_SET_COLOR", {"CHANNEL": 1, "COLOR": "000000"}),
          ("IFS_SET_COLOR", {"CHANNEL": 2, "COLOR": "FFFFFF"}),
          ("IFS_SET_CHANNEL", {"CHANNEL": 1})]
    purge, log = flushes(bw + [("IFS_SWAP", {"CHANNEL": 2})])
    ok &= check("flush default: 2 rounds of 90 mm at 300",
                [(p.get("FLUSH"), p.get("FLUSH_SPEED")) for p in purge]
                == [(90., 300.)] * 2)
    purge, log = flushes(bw + [("IFS_SWAP", {"CHANNEL": 2})],
                         {"flush_speed": 480}, {"ifs_flush": 45.})
    ok &= check("measured flush: 1 round of 45 mm at flush_speed 480",
                [(p.get("FLUSH"), p.get("FLUSH_SPEED")) for p in purge]
                == [(45., 480.)])
    purge, log = flushes(bw + [("IFS_SWAP", {"CHANNEL": 2, "FLUSH": "0",
                                             "ROUNDS": "1"})],
                         variables={"ifs_flush": 45.})
    ok &= check("FLUSH=0 ROUNDS=1: one round, no flush",
                [p.get("FLUSH") for p in purge] == [0.])
    purge, log = flushes([("IFS_SET_FLUSH", {"LENGTH": "60"}),
                          ("IFS_SET_CHANNEL", {"CHANNEL": 1}),
                          ("IFS_SWAP", {"CHANNEL": 3})])
    saves = [e[1] for e in log if e[0] == "gcode"
             and e[1].startswith("SAVE_VARIABLE VARIABLE=ifs_flush")]
    ok &= check("IFS_SET_FLUSH: saved, next swap 1 round of 60 mm",
                saves == ['SAVE_VARIABLE VARIABLE=ifs_flush VALUE="60.0"']
                and [p.get("FLUSH") for p in purge] == [60.])

    # 5d. Purge length from the colours (purge_by_color) and speed by
    # material (purge_flow_<type>): (push mm, push speed, flush mm, flush
    # speed) of each round, as sent.
    def sized(old, new, opts=None, variables=None, params=None, layer=5,
              state="printing", start="user", head=None, extra=(),
              purged=True):
        def slot(ch, kind):
            if not kind:
                return []
            mtype, color = kind
            return [("IFS_SET_MATERIAL", dict(
                {"SLOT": ch}, **{k: v for k, v in (
                    ("TYPE", mtype), ("COLOR", color)) if v}))]
        steps = slot(1, old) + slot(3, new)
        if start:
            steps.append(("IFS_SET_CHANNEL", {"CHANNEL": 1}))
        if start == "adopted":
            steps.append(lambda m: setattr(m, "channel_source", "adopted"))
        if start and purged:
            steps.append(lambda m: setattr(m, "nozzle", m._slot_is(1)))
        steps += list(extra)
        steps.append(("IFS_SWAP", dict({"CHANNEL": 3}, **(params or {}))))
        o = {"purge_by_color": True}
        o.update(opts or {})
        cfg = ConfigFile(o.pop("nozzle", .4))
        log, st, wire = run_case(None, [], steps, o, objects={
            "save_variables": SaveVariables(variables or {}),
            "print_stats": PrintStats(state, layer), "configfile": cfg},
            head_after=head)
        pushes = [w[3:].split() for w in wire if w.startswith("-> F10 C3 L")]
        # The load's own feed comes first
        pushes = [(float(p[2][1:]), float(p[3][1:])) for p in pushes[1:]]
        purge = [e[2] for e in log if e[:2] == ("template", "purge_gcode")]
        ok_run = ("ok", "IFS_SWAP") in log and len(pushes) == len(purge)
        return ([(p[0], p[1], q["FLUSH"], q["FLUSH_SPEED"])
                 for p, q in zip(pushes, purge)] if ok_run else None), log
    full1 = [(90., 300., 90., 300.)]
    WHITE, BLACK = ("PLA", "FFFFFF"), ("PLA", "000000")
    RED, BLUE = ("PLA", "FF0000"), ("PLA", "0000FF")
    for name, old, new, want in (
            ("white->black 108 mm", WHITE, BLACK, [(90., 300., 18., 300.)]),
            ("black->white 248 mm", BLACK, WHITE,
             [(90., 300., 90., 300.), (68., 300., 0., 300.)]),
            ("red->blue 154 mm", RED, BLUE, [(90., 300., 64., 300.)]),
            ("same colour 105 mm", RED, RED, [(90., 300., 15., 300.)]),
            ("PETG after PLA: full", BLACK, ("PETG", "000000"), full1),
            ("no material set: full", BLACK, (None, "000000"), full1),
            ("no colour set: full", ("PLA", None), BLACK, full1 * 2)):
        got, log = sized(old, new)
        ok &= check("purge_by_color: %s" % name, got == want)
        got, log = sized(old, new, {"purge_by_color": False})
        ok &= check("purge_by_color off, %s: full rounds" % name,
                    got in (full1, full1 * 2) and [
                        e[1] for e in log
                        if e[0] == "info" and "IFS: purge" in e[1]] == [
                        "IFS: purge %d mm for slot 1 to 3, %s" % (
                            180 * len(got), "1 round" if len(got) == 1
                            else "%d rounds" % len(got))])
    got, log = sized(WHITE, BLACK)
    ok &= check("purge_by_color: the length in the console", any(
        e[0] == "info" and "purge 108 mm for slot 1 to 3 by colour (180 mm"
        in e[1] for e in log))
    got, log = sized(WHITE, ("PETG", "000000"))
    ok &= check("purge_by_color: the reason for the full length", any(
        e[0] == "info" and "180 mm, the full length: PETG after PLA" in e[1]
        for e in log))
    # The print's first load, an adopted slot, an empty toolhead's stub
    # without a record: the full length
    first = [lambda m: setattr(m, "first_swap_pending", True)]
    got, log = sized(WHITE, BLACK, layer=None, extra=first)
    ok &= check("purge_by_color: the print's first load is full", got == full1)
    got, log = sized(WHITE, BLACK, layer=None, extra=first + [
        ("IFS_SWAP", {"CHANNEL": 2}), ("IFS_SWAP", {"CHANNEL": 1})])
    ok &= check("purge_by_color: the change after the first load is sized",
                log and any(e[0] == "info" and "108 mm for slot 1 to 3" in e[1]
                            for e in log))
    got, log = sized(WHITE, BLACK, start="adopted")
    ok &= check("purge_by_color: a slot only adopted is full", got == full1)
    got, log = sized(WHITE, BLACK, start=None)
    ok &= check("purge_by_color: nothing loaded is full", got == full1)
    # Only a purge that went to its end tells what is in the nozzle
    got, log = sized(WHITE, BLACK, purged=False)
    ok &= check("purge_by_color: no purge since the start is full",
                got == full1)
    got, log = sized(WHITE, BLACK, extra=[
        ("IFS_SET_COLOR", {"CHANNEL": 1, "COLOR": "00FF00"})])
    ok &= check("purge_by_color: the loaded slot got another colour: full",
                got == full1)

    def cut_short(m):
        # The second change (3 to 1) stops between its push and its flush
        real = m._run_template

        def stops(template, **params):
            if template is m.purge_template and params["NEW"] == 1:
                m._run_template = real
                raise m.printer.command_error("stopped")
            real(template, **params)
        m._run_template = stops
    def then_3(steps):
        got, log = sized(WHITE, BLACK, extra=[
            ("IFS_SWAP", {"CHANNEL": 3})] + steps)
        return [e[1] for e in log if e[0] == "info"
                and "IFS: purge" in e[1]], log
    said, log = then_3([("IFS_SWAP", {"CHANNEL": 1})])
    ok &= check("purge_by_color: three changes, all by colour", [
        "by colour" in s for s in said] == [True] * 3)
    said, log = then_3([cut_short, ("IFS_SWAP", {"CHANNEL": 1})])
    ok &= check("purge_by_color: after a purge that stopped, in full", [
        "by colour" in s for s in said] == [True, True, False]
        and any(e[0] == "error" and "stopped" in str(e) for e in log))
    # The toolhead empty, the slot that was in it known (an auto-refill)
    got, log = sized(RED, RED, {
        "head_sensor": "temperature_sensor filamentValue"}, head=2)
    ok &= check("purge_by_color: a refill with the same colour 105 mm",
                got == [(90., 300., 15., 300.)])
    # Never more than without it: the measured flush, a big multiplier
    got, log = sized(BLACK, WHITE, variables={"ifs_flush": 45.})
    ok &= check("purge_by_color: the measured flush is the most",
                got == [(90., 300., 45., 300.)])
    got, log = sized(BLACK, WHITE, variables={"ifs_flush": 200.})
    ok &= check("purge_by_color: up to the measured flush in one round",
                got == [(90., 300., 158., 300.)])
    got, log = sized(BLACK, WHITE, {"purge_multiplier": 3.})
    ok &= check("purge_by_color: never more than the usual rounds",
                got == full1 * 2)
    got, log = sized(RED, BLUE, {"stock_color_quirk": True})
    ok &= check("purge_by_color: the real colours with stock_color_quirk",
                got == [(90., 300., 64., 300.)])
    got, log = sized(WHITE, BLACK, params={"FLUSH": "50"})
    ok &= check("purge_by_color: FLUSH= wins", got == [(90., 300., 50., 300.)])
    got, log = sized(WHITE, BLACK, params={"ROUNDS": "2"})
    ok &= check("purge_by_color: ROUNDS= wins", got == full1 * 2)
    # Lengths of a local.cfg: no push stage, no flush stage, neither
    got, log = sized(WHITE, BLACK, {"push_length": 45.})
    ok &= check("purge_by_color: push_length 45", got == [
        (45., 300., 63., 300.)])
    got, log = sized(WHITE, BLACK, {"flush_length": 0., "purge_rounds": 3})
    ok &= check("purge_by_color: no flush stage", got == [
        (90., 300., 0., 300.), (18., 300., 0., 300.)])
    # Speeds
    flows = {"purge_by_color": False, "purge_flow_pla": 19.}
    fast = [(90., 474., 90., 474.)]
    got, log = sized(WHITE, BLACK, flows)
    ok &= check("purge_flow_pla 19: push and flush at 474 mm/min", got == fast)
    got, log = sized(WHITE, ("PETG", "000000"), flows)
    ok &= check("purge_flow: a material without a value keeps 300",
                got == full1)
    got, log = sized(WHITE, ("PETG", "000000"),
                     dict(flows, purge_flow_petg=5.))
    ok &= check("purge_flow: the slower of the two materials",
                got == [(90., 124., 90., 124.)])
    got, log = sized(WHITE, BLACK, dict(flows, nozzle=.25))
    ok &= check("purge_flow: not faster with a smaller nozzle", got == full1)
    got, log = sized(WHITE, BLACK, dict(flows, nozzle=.6, purge_nozzle=.6))
    ok &= check("purge_flow: the nozzle it was measured with", got == fast)
    got, log = sized(WHITE, BLACK, flows, start=None)
    ok &= check("purge_flow: nothing known in the nozzle keeps 300",
                got == full1)

    # 6. Pre-feed of newly inserted spools (stock, at power-on).
    log, st, wire = run_case(None, [], [("@ready", {})])
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    feed = [c for c in sent if c.split()[0] in
            ("F24", "F10", "F11", "F112", "F23", "F39")]
    want = []
    for ch in (1, 2, 3, 4):
        want += ["F24 C%d" % ch, "F10 C%d L600 S1200" % ch, "F112",
                 "F23 C%d" % ch, "F39 C%d" % ch]
    ok &= check("pre-feed: F24, F10 L600, F112, F23, F39 per new spool",
                feed == want)
    ok &= check("pre-feed: inserted flags cleared",
                st["inserted"] == [False] * 4)
    log, st, wire = run_case(None, [], [
        ("IFS_SET_CHANNEL", {"CHANNEL": 2}), ("@ready", {})])
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    ok &= check("pre-feed: loaded channel only acknowledged (F23 C2)",
                "F23 C2" in sent and not any(
                    c.startswith(("F24 C2", "F10 C2", "F11 C2", "F39 C2"))
                    for c in sent) and "F10 C1 L600 S1200" in sent)
    log, st, wire = run_case(None, [], [("@ready", {})],
                             opts={"head_sensor":
                                   "temperature_sensor filamentValue"},
                             head_after=2)
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    # Fed for a moment only, and this sensor stays full (_prefeed_back)
    ok &= check("pre-feed: reaches the toolhead -> F112, F11 back off",
                "F11 C1 L25 S1200" in sent
                and sent.index("F112") < sent.index("F11 C1 L25 S1200"))
    ok &= check("pre-feed: toolhead already full -> IFS ends it, no back off",
                "F10 C2 L600 S1200" in sent
                and not any(c.startswith("F11 C2") for c in sent))
    def watch_mutex(mod):
        get = mod.gcode.get_mutex
        def watched():
            mod.gcode.log.append(("gcode-mutex",))
            return get()
        mod.gcode.get_mutex = watched
    log, st, wire = run_case(None, [], [watch_mutex, ("@ready", {})])
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    ok &= check("pre-feed: serial mode never takes the G-code mutex",
                "F10 C1 L600 S1200" in sent and ("gcode-mutex",) not in log)
    log, st, wire = run_case(None, [], [("@printing", {}), ("@ready", {})])
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    ok &= check("pre-feed: nothing while printing",
                not any(c.startswith(("F10", "F23", "F24")) for c in sent))
    log, st, wire = run_case(None, [], [
        ("IFS_SET_CHANNEL", {"CHANNEL": 1}),
        ("IFS_PREFEED", {"CHANNEL": 3}), ("IFS_PREFEED", {"CHANNEL": 1})],
        opts={"prefeed_on_insert": False})
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    ok &= check("IFS_PREFEED feeds one channel; refuses the loaded one",
                "F10 C3 L600 S1200" in sent and "F23 C3" in sent
                and ("ok", "IFS_PREFEED") in log
                and any(e[:2] == ("error", "IFS_PREFEED") for e in log)
                and not any(c.startswith("F10 C1") for c in sent))

    # 8. HelixScreen "module" contract (FX): printer.ifs fields.
    log, st, wire = run_case(None, ["--silk", "11"], [("IFS_STATUS", {})])
    ok &= check("status: loaded_channels from silk_state, 1-based ints",
                st["loaded_channels"] == [1, 2, 4])
    ok &= check("status: active_channel int, activity 'ready', error None",
                st["active_channel"] == 0 and st["activity"] == "ready"
                and st["activity_channel"] == 0 and st["error"] is None)
    ok &= check("status: tool_map string keys -> 1-based slots, 4 channels",
                st["tool_map"] == {"0": 1, "1": 2, "2": 3, "3": 4}
                and st["channel_count"] == 4)
    ok &= check("activity decode: FX wire values and ours",
                ifs.decode_activity(22) == ("loading", 2)
                and ifs.decode_activity(10) == ("loading", 1)
                and ifs.decode_activity(26) == ("unloading", 2)
                and ifs.decode_activity(36) == ("unloading", 3)
                and ifs.decode_activity(45) == ("unclamping", 4)
                and ifs.decode_activity(18) == ("clamped", 2)
                and ifs.decode_activity(127) == ("driver_error", 0)
                and ifs.decode_activity(3) == ("polling", 0)
                and ifs.decode_activity(None) == (None, None))
    log, st, wire = run_case(None, ["--fail-load", "2"], [
        ("IFS_FEED", {"CHANNEL": 1}), ("IFS_RESET_DRIVER", {})],
        {"load_timeout": .5, "load_retries": 0})
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    ok &= check("failure sets error; IFS_RESET_DRIVER sends F15, clears it",
                any(e[:2] == ("error", "IFS_FEED") for e in log)
                and sent[-2:] == ["F15", "F13"] and st["error"] is None
                and st["activity"] == "ready" and st["error_channel"] == 0)
    log, st, wire = run_case(None, ["--fail-load", "1"], [
        ("IFS_FEED", {"CHANNEL": 1})], {"load_timeout": .5,
                                         "load_retries": 0})
    ok &= check("status error carries the failure text",
                st["error"] and "faulted" in st["error"])
    ok &= check("status after the fault: driver_error, error_channel 1",
                st["activity"] == "driver_error" and st["error_channel"] == 1
                and st["operation"] == "" and st["busy"] is False)

    # 8b. Host-tracked progress (not FX's contract) on the serial link: F13
    # reads ready between the IFS's own moves, so printer.ifs shows the step
    # the module runs. A swap 1 -> 3 (2 purge rounds).
    snaps = []
    def snap_serial(mod):
        snapshots(mod, snaps)
        command = mod._command
        def sent(cmd):
            # Also as each IFS command goes out (the last F13 read ready)
            s = mod.get_status(mod.reactor.monotonic())
            snaps.append((s["operation"], s["phase"], s["activity"],
                          s["activity_channel"], s["target_channel"]))
            return command(cmd)
        mod._command = sent
    log, st, wire = run_case(None, [], [
        snap_serial, ("IFS_SET_CHANNEL", {"CHANNEL": 1}),
        ("IFS_SWAP", {"CHANNEL": 3})])
    steps = set(s[1:4] for s in snaps)
    ok &= check("progress: swap 1->3 cuts and unloads slot 1, loads slot 3",
                ("cutting", "unloading", 1) in steps
                and ("unloading", "unloading", 1) in steps
                and ("selecting", "selecting", 3) in steps
                and ("feeding", "loading", 3) in steps
                and ("purging", "loading", 3) in steps
                and all(s[0] == "swap" and s[4] == 3 for s in snaps))
    ok &= check("progress: idle after, mode serial, no error slot",
                st["operation"] == "" and st["phase"] == ""
                and st["target_channel"] == 0 and st["activity"] == "ready"
                and st["mode"] == "serial" and st["error_channel"] == 0
                and st["tune"]["flush"] is None)

    # 9. ifs_materials and IFS_SET_MATERIAL / IFS_SET_COLOR.
    def mat(t, c, temp, **spool):
        """A slot entry: type, colour, temp, the spool details (1.12)."""
        m = {"type": t, "color": c, "temp": temp}
        m.update((f, spool.get(f)) for f in ifs.SPOOL_FIELDS)
        return m
    sv = SaveVariables()
    log, st, wire = run_case(None, [], [
        ("IFS_SET_MATERIAL", {"SLOT": 2, "TYPE": "petg", "COLOR": "7EC8E3"}),
        ("IFS_SET_MATERIAL", {"SLOT": 3, "COLOR": "F80"}),
        ("IFS_SET_MATERIAL", {"SLOT": 3, "TYPE": "ABS", "TEMP": "260"}),
        ("IFS_SET_COLOR", {"CHANNEL": 1, "COLOR": "#ff0000"}),
        ("IFS_SET_MATERIAL", {"SLOT": 1, "TYPE": "PLA"}),
        ("IFS_SET_MATERIAL", {"SLOT": 1, "COLOR": ""}),
        ("IFS_SET_MATERIAL", {"SLOT": 4, "TYPE": "P L A"}),
        ("IFS_SET_MATERIAL", {"SLOT": 4, "COLOR": "xyz"}),
        ("IFS_SET_MATERIAL", {"SLOT": 4}),
    ], objects={"save_variables": sv})
    slots = run_case.materials["slots"]
    ok &= check("ifs_materials: type, #RRGGBB colour, temp from the type",
                slots["2"] == mat("PETG", "#7EC8E3", 250.))
    ok &= check("IFS_SET_MATERIAL: #RGB expanded, TEMP= overrides",
                slots["3"] == mat("ABS", "#FF8800", 260.))
    ok &= check("IFS_SET_COLOR feeds ifs_materials; COLOR= empty clears",
                slots["1"] == mat("PLA", None, 220.)
                and st["colors"] == [None, "#7EC8E3", "#FF8800", None])
    errs = [e for e in log if e[:2] == ("error", "IFS_SET_MATERIAL")]
    ok &= check("IFS_SET_MATERIAL: bad TYPE, bad COLOR, nothing to set",
                len(errs) == 3 and slots["4"] == mat(None, None, None))
    saves = [save_variable(e[1]) for e in log
             if e[0] == "gcode" and e[1].startswith("SAVE_VARIABLE")]
    ok &= check("materials saved as ifs_materials (parses like Klipper)",
                saves and saves[-1][0] == "ifs_materials"
                and saves[-1][1][1] == mat("PETG", "#7EC8E3", None)
                and saves[-1][1][2]["temp"] == 260.)
    log, st, wire = run_case(None, [], [], objects={"save_variables":
        SaveVariables({"ifs_channel": 3,
                       "ifs_colors": ["#FF0000", None, "00ff00", "nope"]})})
    ok &= check("migration: ifs_channel and ifs_colors read when new absent",
                st["channel"] == 3
                and st["colors"] == ["#FF0000", None, "#00FF00", None])
    log, st, wire = run_case(None, [], [], objects={"save_variables":
        SaveVariables({"ifs_channel": 3, "ifs_loaded": 2, "ifs_colors":
                       ["#FF0000"] * 4, "ifs_materials": [
                           {"type": "TPU", "color": "#123456", "temp": None},
                           {}, {}, {}]})})
    ok &= check("ifs_loaded and ifs_materials win over the old variables",
                st["channel"] == 2 and run_case.materials["slots"]["1"]
                == mat("TPU", "#123456", 230.)
                and run_case.materials["loaded"]["color"] is None)

    # 9b. The spool's details (plugin API 1.12, issue #101): SPOOL_ID=,
    # VENDOR=, NAME=, FILAMENT_ID=, BED_TEMP= kept per slot.
    sv = SaveVariables()
    log, st, wire = run_case(None, [], [
        ("IFS_SET_MATERIAL", {"SLOT": 1, "TYPE": "PLA", "COLOR": "FF0000",
                              "SPOOL_ID": "12", "VENDOR": "Polymaker",
                              "NAME": "PolyTerra PLA #2",
                              "FILAMENT_ID": "GFL99", "BED_TEMP": "60"}),
        ("IFS_SET_MATERIAL", {"SLOT": 2, "TYPE": "PETG"}),
        ("IFS_SET_MATERIAL", {"SLOT": 2, "SPOOL_ID": 7}),
        ("IFS_SET_MATERIAL", {"SLOT": 2, "VENDOR": "Сунлу"}),
        ("IFS_SET_MATERIAL", {"SLOT": 2, "FILAMENT_ID": "  OGFL99  "}),
        ("IFS_SET_MATERIAL", {"SLOT": 2, "NAME": "Basic"}),
        ("IFS_SET_MATERIAL", {"SLOT": 2, "BED_TEMP": "70.4"}),
        # The same TYPE again (any case), COLOR, TEMP: the details stay
        ("IFS_SET_MATERIAL", {"SLOT": 2, "TYPE": "petg", "COLOR": "00FF00"}),
        ("IFS_SET_MATERIAL", {"SLOT": 2, "TEMP": "245"}),
        ("IFS_SET_MATERIAL", {"SLOT": 2, "TEMP": ""}),
        ("IFS_SET_COLOR", {"CHANNEL": 2, "COLOR": "#00FF00"}),
        # A new TYPE clears them, but for those given with it
        ("IFS_SET_MATERIAL", {"SLOT": 4, "TYPE": "PLA", "SPOOL_ID": "9",
                              "VENDOR": "Old", "NAME": "Old",
                              "FILAMENT_ID": "GFL00", "BED_TEMP": "60"}),
        ("IFS_SET_COLOR", {"CHANNEL": 4, "COLOR": "#0000FF"}),
        ("IFS_SET_MATERIAL", {"SLOT": 4, "TYPE": "ABS", "VENDOR": "New"}),
        # empty = clear, one field at a time
        ("IFS_SET_MATERIAL", {"SLOT": 3, "SPOOL_ID": "3", "VENDOR": "X",
                              "NAME": "Y", "FILAMENT_ID": "Z",
                              "BED_TEMP": "55"}),
        ("IFS_SET_MATERIAL", {"SLOT": 3, "SPOOL_ID": ""}),
        ("IFS_SET_MATERIAL", {"SLOT": 3, "VENDOR": ""}),
        ("IFS_SET_MATERIAL", {"SLOT": 3, "NAME": " "}),
        ("IFS_SET_MATERIAL", {"SLOT": 3, "FILAMENT_ID": ""}),
        ("IFS_SET_MATERIAL", {"SLOT": 3, "BED_TEMP": "0"}),
    ], objects={"save_variables": sv})
    slots = run_case.materials["slots"]
    errs = [e for e in log if e[0] == "error"]
    ok &= check("spool details: each set on a slot, no errors",
                not errs and slots["1"] == mat(
                    "PLA", "#FF0000", 220., spool_id=12, vendor="Polymaker",
                    name="PolyTerra PLA #2", filament_id="GFL99",
                    bed_temp=60))
    ok &= check("spool details: a new TYPE clears all but those given",
                slots["4"] == mat("ABS", "#0000FF", 250., vendor="New"))
    ok &= check("spool details: one at a time, kept over the same TYPE, "
                "COLOR, TEMP",
                slots["2"] == mat("PETG", "#00FF00", 250., spool_id=7,
                                  vendor="Сунлу", name="Basic",
                                  filament_id="OGFL99", bed_temp=70))
    ok &= check("spool details: FILAMENT_ID as sent (case kept)",
                slots["1"]["filament_id"] == "GFL99")
    ok &= check("spool details: empty (or BED_TEMP=0) clears each",
                slots["3"] == mat(None, None, None))
    saves = [save_variable(e[1]) for e in log
             if e[0] == "gcode" and e[1].startswith("SAVE_VARIABLE")]
    ok &= check("spool details: every save goes through Klipper's file",
                not [e for e in log if e[0] == "save_error"])
    ok &= check("spool details saved in ifs_materials (parses like Klipper)",
                saves[-1][0] == "ifs_materials"
                and saves[-1][1][0] == dict(mat(
                    "PLA", "#FF0000", None, spool_id=12, vendor="Polymaker",
                    name="PolyTerra PLA #2", filament_id="GFL99",
                    bed_temp=60))
                and saves[-1][1][1]["vendor"] == "Сунлу")
    infos = [e[1] for e in log if e[0] == "info"]
    ok &= check("IFS_SET_MATERIAL reply names the spool",
                any("spool 12 Polymaker PolyTerra PLA #2 [GFL99] bed 60C"
                    in i for i in infos))
    # Persistence: read back at the next start, a bad saved value dropped
    log, st, wire = run_case(None, [], [("IFS_MATERIALS", {})],
        objects={"save_variables": SaveVariables({"ifs_materials": [
            saves[-1][1][0], saves[-1][1][1],
            {"type": "ABS", "color": None, "temp": None, "spool_id": -3,
             "vendor": "a;b", "name": 5, "filament_id": "x" * 65,
             "bed_temp": 500},
            # (slot 4: "%" saved by a release before the check: dropped)
            {"type": "TPU", "color": None, "temp": None, "spool_id": True,
             "bed_temp": "60", "vendor": "15%", "name": "%(x)s"}]})})
    slots = run_case.materials["slots"]
    ok &= check("spool details: read back after a restart",
                slots["1"] == mat("PLA", "#FF0000", 220., spool_id=12,
                                  vendor="Polymaker", name="PolyTerra PLA #2",
                                  filament_id="GFL99", bed_temp=60)
                and slots["2"]["vendor"] == "Сунлу"
                and run_case.materials["loaded"] is None)
    ok &= check("spool details: unusable saved values dropped",
                slots["3"] == mat("ABS", None, 250.)
                and slots["4"]["spool_id"] is None
                and slots["4"]["bed_temp"] == 60
                and slots["4"]["vendor"] is None
                and slots["4"]["name"] is None)
    ok &= check("IFS_MATERIALS lists the spool details",
                any("slot 1: PLA #FF0000 220C spool 12" in e[1]
                    for e in log if e[0] == "info"))
    # The test's save check is Klipper's: "%" in a saved text breaks it
    try:
        save_variable("SAVE_VARIABLE VARIABLE=x VALUE=\"%r\"" % (
            {"name": "PETG-CF 15%"},))
        caught = False
    except ValueError:
        caught = True
    ok &= check("save check: a % in a saved value fails as in Klipper", caught)
    # Validation: refused, the slot unchanged
    bad = [("VENDOR", "15%"), ("NAME", "PETG-CF 15%"),
           ("FILAMENT_ID", "%(x)s"), ("BED_TEMP", "1e2"),
           ("BED_TEMP", "1_00"), ("BED_TEMP", "0.4"), ("BED_TEMP", "130.4"),
           ("BED_TEMP", " 6 0"), ("SPOOL_ID", "012"), ("SPOOL_ID", "1_0"),
           ("SPOOL_ID", "+5"), ("SPOOL_ID", "0"), ("SPOOL_ID", "-1"), ("SPOOL_ID", "1.5"),
           ("SPOOL_ID", "abc"), ("SPOOL_ID", "99999999999"),
           ("BED_TEMP", "131"), ("BED_TEMP", "-5"), ("BED_TEMP", "hot"),
           ("BED_TEMP", "nan"), ("VENDOR", "x" * 65), ("VENDOR", 'say "hi"'),
           ("NAME", "it's"), ("NAME", "a\\b"), ("FILAMENT_ID", "GFL;99"),
           ("FILAMENT_ID", "GF\tL99"), ("NAME", "line\nbreak")]
    log, st, wire = run_case(None, [], [
        ("IFS_SET_MATERIAL", {"SLOT": 1, "TYPE": "PLA", "SPOOL_ID": "4"})] + [
        ("IFS_SET_MATERIAL", {"SLOT": 1, k: v}) for k, v in bad] + [
        ("IFS_SET_MATERIAL", {"SLOT": 1, "TYPE": "ABS", "SPOOL_ID": "x"}),
        ("IFS_SET_MATERIAL", {"SLOT": 1, "VENDOR": "x" * 64,
                              "BED_TEMP": "130"})])
    errs = [e for e in log if e[:2] == ("error", "IFS_SET_MATERIAL")]
    ok &= check("spool details: bad values refused (%d of %d)"
                % (len(errs), len(bad) + 1), len(errs) == len(bad) + 1
                and all(k in e[2] for e, (k, v) in zip(errs, bad)))
    ok &= check("spool details: a refused command changes nothing, limits ok",
                run_case.materials["slots"]["1"] == mat(
                    "PLA", None, 220., spool_id=4, vendor="x" * 64,
                    bed_temp=130))
    ok &= check("spool details: a refused TYPE change clears nothing",
                errs[-1][2].startswith("IFS_SET_MATERIAL: SPOOL_ID"))
    log, st, wire = run_case(None, [], [
        ("IFS_SET_MATERIAL", {"SLOT": 1, "TYPE": "PLA", "COLOR": "FF0000",
                              "SPOOL_ID": "4", "VENDOR": "V", "NAME": "N",
                              "FILAMENT_ID": "GFL99", "BED_TEMP": "60"}),
        ("IFS_SET_MATERIAL", {"SLOT": 1, "TYPE": "TPU"}),
        ("IFS_SET_MATERIAL", {"SLOT": 2, "TYPE": "PLA", "VENDOR": "V"}),
        ("IFS_SET_MATERIAL", {"SLOT": 2, "TYPE": ""})])
    ok &= check("spool details: a new TYPE alone clears them all",
                run_case.materials["slots"]["1"] == mat("TPU", "#FF0000", 230.))
    ok &= check("spool details: TYPE= (no material) clears them too",
                run_case.materials["slots"]["2"] == mat(None, None, None))

    # 10. IFS_LOAD SLOT= = full swap; ifs_loaded saved.
    sv = SaveVariables()
    log, st, wire = run_case(None, [], [("IFS_LOAD", {"SLOT": 3})],
                             objects={"save_variables": sv})
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    saves = [save_variable(e[1]) for e in log
             if e[0] == "gcode" and e[1].startswith("SAVE_VARIABLE")]
    ok &= check("IFS_LOAD SLOT=3: swap sequence, records slot 3",
                [s for s in sent if s.split()[0] in ("F24", "F10", "F39")]
                == ["F24 C3", "F10 C3 L1000 S1200", "F10 C3 L90 S300",
                    "F39 C3"] and st["channel"] == 3)
    ok &= check("IFS_LOAD saves ifs_loaded = 3",
                ("ifs_loaded", 3) in saves)
    log, st, wire = run_case(None, [], [
        ("IFS_SET_CHANNEL", {"CHANNEL": 3}), ("IFS_LOAD", {"SLOT": 3})])
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    ok &= check("IFS_LOAD of the loaded slot: nothing to do",
                not any(s.startswith(("F10", "F24")) for s in sent)
                and ("ok", "IFS_LOAD") in log)

    # 11. IFS_UNLOAD: cut, unload, pull back, release; ifs_loaded 0.
    sv = SaveVariables()
    log, st, wire = run_case(None, [], [
        ("IFS_SET_CHANNEL", {"CHANNEL": 2}), ("IFS_UNLOAD", {})],
        objects={"save_variables": sv})
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    order = [e[1] for e in log if e[0] == "template"]
    saves = [save_variable(e[1]) for e in log
             if e[0] == "gcode" and e[1].startswith("SAVE_VARIABLE")]
    ok &= check("IFS_UNLOAD: F24 C2, F11 L60, F11 L70, F39 C2, no load",
                [s for s in sent if s.split()[0] in ("F24", "F10", "F11",
                                                    "F39")]
                == ["F24 C2", "F11 C2 L60 S600", "F11 C2 L70 S1200",
                    "F39 C2"])
    ok &= check("IFS_UNLOAD: before, cut, unload, after templates",
                order == ["before_gcode", "cut_gcode", "unload_gcode",
                          "after_gcode"])
    ok &= check("IFS_UNLOAD: channel 0, ifs_loaded saved as 0",
                st["channel"] == 0 and saves[-1] == ("ifs_loaded", 0))
    log, st, wire = run_case(None, [], [
        ("IFS_UNLOAD", {}),
        ("IFS_SET_CHANNEL", {"CHANNEL": 1}), ("IFS_UNLOAD", {"SLOT": 2}),
        ("IFS_SET_CHANNEL", {"CHANNEL": 0}), ("IFS_UNLOAD", {"SLOT": 2})])
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    errs = [e[2] for e in log if e[:2] == ("error", "IFS_UNLOAD")]
    ok &= check("IFS_UNLOAD: refuses nothing-loaded and the wrong slot",
                len(errs) == 2 and "give SLOT" in errs[0]
                and "not loaded" in errs[1])
    ok &= check("IFS_UNLOAD SLOT=2 with no record: unloads slot 2",
                "F11 C2 L60 S600" in sent and st["channel"] == 0)

    # 11b. A failed unload (the head sensor still sees filament) raises, and
    # the lane is still released (F39) so the spool can be pulled by hand.
    # The channel stays recorded: the strand is still in the nozzle.
    log, st, wire = run_case(None, [], [
        ("IFS_SET_CHANNEL", {"CHANNEL": 2}), ("IFS_UNLOAD", {})],
        opts={"head_sensor": "temperature_sensor filamentValue"},
        head_after=[.9])
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    errs = [e[2] for e in log if e[:2] == ("error", "IFS_UNLOAD")]
    ok &= check("IFS_UNLOAD failed: lane released after the error",
                len(errs) == 1 and "still in the toolhead" in errs[0]
                and "F39 C2" in sent and st["channel"] == 2)

    # 12. IFS_EJECT.
    log, st, wire = run_case(None, [], [("IFS_EJECT", {"SLOT": 3})])
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    ok &= check("IFS_EJECT idle slot: F24, F11 L1000 S1200, F39, no moves",
                [s for s in sent if s.split()[0] in ("F24", "F11", "F39")]
                == ["F24 C3", "F11 C3 L1000 S1200", "F39 C3"]
                and not any(e[0] == "template" for e in log))
    log, st, wire = run_case(None, [], [
        ("IFS_SET_CHANNEL", {"CHANNEL": 2}), ("IFS_EJECT", {"SLOT": 2})])
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    ok &= check("IFS_EJECT loaded slot: unload (cut) first, then eject",
                any(e[:2] == ("template", "cut_gcode") for e in log)
                and sent.index("F11 C2 L60 S600")
                < sent.index("F11 C2 L1000 S1200") and st["channel"] == 0)
    log, st, wire = run_case(None, [], [("IFS_EJECT", {"SLOT": 1})],
                             {"head_sensor":
                              "temperature_sensor filamentValue"},
                             head_after=0)
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    ok &= check("IFS_EJECT refused: toolhead full, loaded slot unknown",
                any(e[:2] == ("error", "IFS_EJECT") for e in log)
                and not any(s.startswith("F11") for s in sent))

    # 13. Tool map.
    def end_print(mod):
        mod._note_print_state("printing")
        mod._note_print_state("complete")
    log, st, wire = run_case(None, ["--silk", "7"], [
        ("IFS_MAP_TOOL", {"TOOL": 0, "SLOT": 3}),
        ("IFS_STATUS", {}),
        ("IFS_MAP_TOOL", {"TOOL": 0, "SLOT": 3}),
        ("IFS_MAP_TOOL", {"TOOL": 1, "SLOT": 4}),
        ("IFS_MAP_TOOL", {"TOOL": 4, "SLOT": 1}),
        lambda mod: mod.gcode.log.append(
            ("map", dict(mod.get_status(0)["tool_map"]))),
        ("IFS_MAP_TOOL", {"RESET": 1}),
        lambda mod: mod.gcode.log.append(
            ("map", dict(mod.get_status(0)["tool_map"]))),
        ("IFS_MAP_TOOL", {"TOOL": 2, "SLOT": 1}),
        end_print])
    errs = [e[2] for e in log if e[:2] == ("error", "IFS_MAP_TOOL")]
    maps = [e[1] for e in log if e[0] == "map"]
    ok &= check("IFS_MAP_TOOL: refused before a reading, for an empty slot, "
                "bad tool", len(errs) == 3 and "no IFS reading" in errs[0]
                and "no filament" in errs[1])
    ok &= check("IFS_MAP_TOOL TOOL=0 SLOT=3 -> tool_map['0'] == 3",
                maps[0] == {"0": 3, "1": 2, "2": 3, "3": 4})
    ok &= check("IFS_MAP_TOOL RESET=1 and print end restore identity",
                maps[1] == {"0": 1, "1": 2, "2": 3, "3": 4}
                and st["tool_map"] == {"0": 1, "1": 2, "2": 3, "3": 4}
                and any(e[0] == "info" and "tool map reset" in e[1]
                        for e in log))

    # 13a. Issue #104: HelixScreen maps T0-T2 back to slots 1-3 at the end
    # of a print, with filament only in slot 1. A tool's own slot is the
    # reset map: accepted without the filament check, also before a
    # reading. Another tool on an empty slot is still refused.
    log, st, wire = run_case(None, ["--silk", "1"], [
        ("IFS_MAP_TOOL", {"TOOL": 0, "SLOT": 1}),
        ("IFS_STATUS", {}),
        ("IFS_MAP_TOOL", {"TOOL": 0, "SLOT": 1}),
        ("IFS_MAP_TOOL", {"TOOL": 1, "SLOT": 2}),
        ("IFS_MAP_TOOL", {"TOOL": 2, "SLOT": 3}),
        ("IFS_MAP_TOOL", {"TOOL": 3, "SLOT": 2}),
        lambda mod: mod.gcode.log.append(
            ("map", dict(mod.get_status(0)["tool_map"])))])
    errs = [e[2] for e in log if e[:2] == ("error", "IFS_MAP_TOOL")]
    maps = [e[1] for e in log if e[0] == "map"]
    ok &= check("IFS_MAP_TOOL: a tool to its own slot accepted, empty or "
                "before a reading (issue #104)",
                len(errs) == 1 and "slot 2 has no filament" in errs[0]
                and maps[-1] == {"0": 1, "1": 2, "2": 3, "3": 4})

    # 13b. Tool map mode "loaded": tools use the slots with filament.
    def map_now(mod):
        mod.gcode.log.append(("map", dict(mod.get_status(0)["tool_map"])))
    log, st, wire = run_case(None, ["--silk", "2"], [
        ("IFS_STATUS", {}),
        ("IFS_MAP_MODE", {"MODE": "loaded"}),
        ("IFS_MAP_TOOL", {"RESET": 1}),
        lambda mod: mod._note_print_state("printing"),
        map_now,
        end_print,
        ("IFS_MAP_MODE", {"MODE": "fixed"}),
        map_now])
    maps = [e[1] for e in log if e[0] == "map"]
    ok &= check("loaded mode, only slot 2 has filament: print start maps every tool to slot 2",
                maps[0] == {"0": 2, "1": 2, "2": 2, "3": 2})
    ok &= check("MODE=fixed restores T0-T3 -> slots 1-4",
                maps[1] == {"0": 1, "1": 2, "2": 3, "3": 4})
    log, st, wire = run_case(None, ["--silk", "5"], [
        ("IFS_STATUS", {}),
        ("IFS_MAP_MODE", {"MODE": "loaded"}),
        map_now])
    maps = [e[1] for e in log if e[0] == "map"]
    ok &= check("loaded mode, slots 1 and 3: tools alternate 1, 3, 1, 3",
                maps[0] == {"0": 1, "1": 3, "2": 1, "3": 3})

    # 13c. Loaded mode reads the file's colours: same material, nearest colour
    # (test_ifs_matching.py has the matching itself).
    slots = [("IFS_SET_MATERIAL", {"SLOT": 1, "TYPE": "PLA", "COLOR": "FE0000"}),
             ("IFS_SET_MATERIAL", {"SLOT": 2, "TYPE": "PETG", "COLOR": "0000FE"}),
             ("IFS_SET_MATERIAL", {"SLOT": 3, "TYPE": "PLA", "COLOR": "101010"}),
             ("IFS_STATUS", {}),
             ("IFS_MAP_MODE", {"MODE": "loaded"}),
             ("IFS_MAP_TOOL", {"RESET": 1}),
             lambda mod: mod._note_print_state("printing"),
             map_now,
             end_print]
    fd, colour_gcode = tempfile.mkstemp(suffix=".gcode")
    with os.fdopen(fd, "w") as f:
        f.write('G28\n; filament_type = PETG;PLA;PLA;PLA\n'
                '; filament_colour = "#0000FE;#111111;#FF0000;#00FF00"\n')
    log, st, wire = run_case(None, ["--silk", "7"], slots,
                             objects={"virtual_sdcard": FakeSdcard(colour_gcode)})
    os.unlink(colour_gcode)
    maps = [e[1] for e in log if e[0] == "map"]
    ok &= check("file colours: PETG blue -> slot 2, PLA dark -> slot 3, "
                "PLA red -> slot 1, PLA green -> slot 1",
                maps[0] == {"0": 2, "1": 3, "2": 1, "3": 1})
    fd, plain_gcode = tempfile.mkstemp(suffix=".gcode")
    with os.fdopen(fd, "w") as f:
        f.write("G28\n")
    log, st, wire = run_case(None, ["--silk", "7"], slots,
                             objects={"virtual_sdcard": FakeSdcard(plain_gcode)})
    os.unlink(plain_gcode)
    maps = [e[1] for e in log if e[0] == "map"]
    ok &= check("no file colours: slot order, tools 1, 2, 3, 1",
                maps[0] == {"0": 1, "1": 2, "2": 3, "3": 1})

    # 13c1. IFS_FILE_FIRST_TOOL (zmod-compat's START_PRINT without TOOL=):
    # the first T<n> line from the top, as zMod's find_t_code; comments and
    # T in other commands don't count
    def first_tool(text):
        fd, path = tempfile.mkstemp(suffix=".gcode")
        with os.fdopen(fd, "w") as f:
            f.write(text)
        try:
            return ifs.IFS._parse_first_tool(path)
        finally:
            os.unlink(path)
    thumb = "".join("; %s\n" % ("A" * 76,) for _ in range(4000))
    for label, text, want in (
            ("T2 after the start", "; T0 in a comment\nG28\nSTART_PRINT "
             "EXTRUDER_TEMP=220\nM104 T1 S200\nT2\nT0\n", 2),
            ("comment after it", "G28\n  T3 ; tool 3\n", 3),
            ("lower case", "G28\nt1\n", 1),
            ("no tool change (one colour)", "G28\nG1 X10\n", None),
            ("past 3000 G-code lines", "G1 X1\n" * 3000 + "T1\n", None),
            ("4000 thumbnail comment lines first", thumb + "G28\nT1\n", 1),
            ("T10 (splitter)", "T10\n", 10),
            ("T2X is not a tool change", "T2X\nTEST\nT1\n", 1)):
        ok &= check("first tool: %s" % (label,), first_tool(text) == want)
    fd, tool_gcode = tempfile.mkstemp(suffix=".gcode")
    with os.fdopen(fd, "w") as f:
        f.write("G28\nSTART_PRINT\nT2\n")
    fd, plain_gcode = tempfile.mkstemp(suffix=".gcode")
    with os.fdopen(fd, "w") as f:
        f.write("G28\nSTART_PRINT\n")
    fd, far_gcode = tempfile.mkstemp(suffix=".gcode")
    with os.fdopen(fd, "w") as f:
        f.write("G28\nT7\n")
    seen = []
    def note_first(mod):
        seen.append(mod.get_status(0.)["file_first_tool"])
    log, st, wire = run_case(None, [], [
        ("IFS_FILE_FIRST_TOOL", {}), note_first,
        lambda m: setattr(m.printer.objects["virtual_sdcard"], "path",
                          plain_gcode),
        ("IFS_FILE_FIRST_TOOL", {}), note_first,
        lambda m: setattr(m.printer.objects["virtual_sdcard"], "path",
                          far_gcode),
        ("IFS_FILE_FIRST_TOOL", {}), note_first,
        lambda m: setattr(m.printer.objects["virtual_sdcard"], "path",
                          None),
        ("IFS_FILE_FIRST_TOOL", {}), note_first,
        lambda m: setattr(m.printer.objects["virtual_sdcard"], "path",
                          tool_gcode),
        ("IFS_FILE_FIRST_TOOL", {}), note_first,
        lambda m: m._note_print_state("printing"), note_first,
        end_print, note_first],
        objects={"virtual_sdcard": FakeSdcard(tool_gcode)})
    for path in (tool_gcode, plain_gcode, far_gcode):
        os.unlink(path)
    ok &= check("IFS_FILE_FIRST_TOOL: T2, none, T7 not a tool, no file",
                seen[:4] == [2, -1, -1, -1]
                and log.count(("ok", "IFS_FILE_FIRST_TOOL")) == 5)
    ok &= check("IFS_FILE_FIRST_TOOL: kept at the print's start, -1 after "
                "its end", seen[4:] == [2, 2, -1])

    # 13c2. The file's first line (PRINT_START) reads printer.ifs before the
    # 1 s poll has seen the print (issue #33): the status takes the start and
    # shows this print's map. It takes no end and nothing before klippy:ready.
    def first_line_case(ready=True, end=False):
        fd, path = tempfile.mkstemp(suffix=".gcode")
        with os.fdopen(fd, "w") as f:
            f.write('; filament_type = PLA\n; filament_colour = "#111111"\n')
        def set_ready(mod):
            mod.is_ready = ready
        steps = slots[:-3] + [set_ready, map_now]
        if end:
            steps += [lambda m: setattr(
                m.printer.objects["print_stats"], "state", "complete"), map_now]
        log, st, wire = run_case(None, ["--silk", "7"], steps, objects={
            "virtual_sdcard": FakeSdcard(path),
            "print_stats": PrintStats("printing")})
        os.unlink(path)
        return [e[1] for e in log if e[0] == "map"], run_case.mod
    maps, mod = first_line_case()
    ok &= check("first line reads printer.ifs before the poll: T0 PLA dark -> slot 3",
                maps[0]["0"] == 3 and mod.print_state == "printing"
                and mod.first_swap_pending)
    maps, mod = first_line_case(end=True)
    ok &= check("status takes no print end: the map stays for the poll",
                maps[1] == maps[0] and mod.print_state == "printing")
    maps, mod = first_line_case(ready=False)
    ok &= check("status before klippy:ready: no print start taken",
                maps[0]["0"] == 1 and mod.print_state is None)

    # 13c2a. IFS_MAP_TOOL as the file's first line, before any status read or
    # poll has seen the print (kiln-host PR #2): loaded mode maps T0 PLA to
    # slot 3 first and the file's own line stands. RESET=1 too. A slot picked
    # before the print starts stands as well, for the tool it names.
    def map_first_case(params, in_file=True):
        fd, path = tempfile.mkstemp(suffix=".gcode")
        with os.fdopen(fd, "w") as f:
            f.write('; filament_type = PLA;PLA\n'
                    '; filament_colour = "#111111;#111111"\n')
        steps = [("IFS_MAP_TOOL", params),
                 lambda m: setattr(m.printer.objects["print_stats"], "state",
                                   "printing")]
        if in_file:
            steps.reverse()
        log, st, wire = run_case(
            None, ["--silk", "7"], slots[:-3]
            + [lambda m: setattr(m, "is_ready", True)] + steps
            + [map_now, lambda m: m._watch_print(0.), map_now], objects={
                "virtual_sdcard": FakeSdcard(path),
                "print_stats": PrintStats("standby")})
        os.unlink(path)
        maps = [e[1] for e in log if e[0] == "map"]
        return maps, run_case.mod
    maps, mod = map_first_case({"TOOL": 0, "SLOT": 1})
    ok &= check("IFS_MAP_TOOL as the file's first line stands, the other "
                "tools as the file's colours (loaded mode)",
                len(maps) == 2 and maps[0] == maps[1]
                and maps[0]["0"] == 1 and maps[0]["1"] == 3
                and mod.first_swap_pending)
    maps, mod = map_first_case({"RESET": 1})
    ok &= check("IFS_MAP_TOOL RESET=1 as the file's first line stands",
                maps == [{"0": 1, "1": 2, "2": 3, "3": 4}] * 2)
    maps, mod = map_first_case({"TOOL": 0, "SLOT": 1}, in_file=False)
    ok &= check("IFS_MAP_TOOL before the print starts: the pick stands, the "
                "other tools as the file's colours (loaded mode)",
                maps[0] == maps[1] and maps[0]["0"] == 1
                and maps[0]["1"] == 3)

    # 13c2b. Slots picked before a print (loaded mode), Discord report #28:
    # for the next print only, and only what the user picked. Slots 1-3 have
    # filament; the file's T0 and T1 match slot 3.
    def picks_case(*steps, objects=None):
        fd, path = tempfile.mkstemp(suffix=".gcode")
        with os.fdopen(fd, "w") as f:
            f.write('; filament_type = PLA;PLA\n'
                    '; filament_colour = "#111111;#111111"\n')
        objs = {"virtual_sdcard": FakeSdcard(path),
                "print_stats": PrintStats("standby")}
        objs.update(objects or {})
        log, st, wire = run_case(
            None, ["--silk", "7"], slots[:-3]
            + [lambda m: setattr(m, "is_ready", True)] + list(steps),
            objects=objs)
        os.unlink(path)
        picks_case.log = log
        return [(e[1]["0"], e[1]["1"]) for e in log if e[0] == "map"]
    def state(name, poll=True):
        def step(m):
            m.printer.objects["print_stats"].state = name
            if poll:
                m._watch_print(0.)
        return step
    def pick(t, s, **marks):
        return ("IFS_MAP_TOOL", dict({"TOOL": t, "SLOT": s}, **marks))
    begin, done = state("printing"), state("complete")
    zmod = ("IFS_MAP_MODE", {"MODE": "loaded", "ZMOD": 1})
    fixed = ("IFS_MAP_MODE", {"MODE": "fixed"})
    for what, steps, want in (
            ("the next print matches the colours again",
             (pick(0, 1), begin, map_now, done, map_now, begin, map_now),
             [(1, 3), (1, 2), (3, 3)]),
            ("after a cancel too",
             (pick(0, 1), begin, map_now, state("cancelled"),
              ("IFS_MAP_TOOL", {"RESET": 1}), begin, map_now),
             [(1, 3), (3, 3)]),
            ("RESET=1 before the print drops it",
             (pick(0, 1), ("IFS_MAP_TOOL", {"RESET": 1}), begin, map_now),
             [(3, 3)]),
            ("the last of two picks counts",
             (pick(0, 1), pick(0, 2), begin, map_now), [(2, 3)]),
            ("a pause and resume keep it",
             (pick(0, 1), begin, state("paused"), begin, map_now),
             [(1, 3)]),
            ("mapped in a pause: for this print, not the next",
             (begin, state("paused"), pick(0, 1), begin, map_now, done,
              begin, map_now), [(1, 3), (3, 3)]),
            ("the file's line wins over the pick",
             (pick(0, 1), begin, pick(0, 2), map_now), [(2, 3)]),
            ("the file's line wins, START_PRINT after it",
             (pick(0, 1), begin, pick(0, 2), zmod, map_now), [(2, 3)]),
            ("fixed mode, START_PRINT's loaded mode",
             (fixed, pick(0, 2), begin, zmod, map_now, done, map_now,
              begin, map_now, zmod, map_now),
             [(2, 3), (1, 2), (1, 2), (3, 3)]),
            ("fixed mode: as before",
             (fixed, pick(0, 2), begin, map_now, done, begin, map_now),
             [(2, 2), (1, 2)]),
            ("MODE=fixed after it drops it",
             (pick(0, 2), fixed, begin, zmod, map_now), [(3, 3)]),
            ("MODE=loaded after it keeps it",
             (pick(0, 2), ("IFS_MAP_MODE", {"MODE": "loaded"}), map_now,
              begin, map_now), [(2, 3), (2, 3)]),
            ("RESTORE=1 after a print is no pick",
             (pick(0, 1), begin, done, pick(0, 2, RESTORE=1), map_now,
              begin, map_now), [(2, 2), (3, 3)]),
            ("RESTORE=1 to the tool's own slot is no pick",
             (pick(0, 2), begin, done, pick(0, 1, RESTORE=1), begin,
              map_now), [(3, 3)]),
            ("RESTORE=1 before the print drops it (the start failed)",
             (pick(0, 2), pick(0, 1, RESTORE=1), map_now, begin, map_now),
             [(1, 2), (3, 3)]),
            ("RESTORE=1 in a print changes nothing",
             (pick(0, 2), begin, pick(0, 1, RESTORE=1), map_now),
             [(2, 3)]),
            ("RESTORE=1 in a pause changes nothing",
             (pick(0, 2), begin, state("paused"), pick(0, 1, RESTORE=1),
              map_now), [(2, 3)]),
            ("AUTO=1 is no pick",
             (pick(0, 1, AUTO=1), begin, map_now), [(3, 3)]),
            ("AUTO=1 leaves a pick alone",
             (pick(0, 2), pick(0, 1, AUTO=1), map_now, begin, map_now),
             [(2, 2), (2, 3)]),
            ("picked right after a print, before the poll saw its end",
             (begin, state("complete", poll=False), pick(0, 2),
              lambda m: m._watch_print(0.), map_now, begin, map_now),
             [(2, 2), (2, 3)]),
            # (ad5x_resume's _restore_map: the start first, then the saved map)
            ("RESUME_INTERRUPTED: the print's own map, the pick is used up",
             (pick(0, 2), state("printing", poll=False),
              lambda m: m._catch_print_start(0.),
              lambda m: setattr(m, "tool_map", [1, 2, 3, 4]),
              lambda m: m._watch_print(0.), map_now, done, begin, map_now),
             [(1, 2), (3, 3)]),
            ("auto-refill moves the tool, the next print is matched",
             (pick(0, 2), begin, lambda m: m._refill_map_tools(2, 1),
              zmod, map_now, done, begin, map_now),
             [(1, 3), (3, 3)])):
        got = picks_case(*steps)
        ok &= check("picked slot: %s" % (what,), got == want)
        if got != want:
            print("  got %s, want %s" % (got, want))
    picks_case(pick(0, 1), begin, zmod)
    said = [str(e) for e in picks_case.log
            if "picked before the print: T0 -> slot 1" in str(e)]
    ok &= check("picked slot: said once at the print's start",
                len(said) == 1)

    # 13c3. The file is read once per print, at most 128 KB from each end
    # (PR #24): the footer wins over the header, a line cut at either block
    # edge is dropped and a whole one at the edge is kept, a re-uploaded file
    # under the same name is read again, an unreadable one warns once.
    chunk = ifs.FILAMENT_SCAN_BYTES
    def big_file(head, tail):
        """head + filler + tail, longer than two blocks"""
        fd, path = tempfile.mkstemp(suffix=".gcode")
        filler = b"G1 X1 Y1\n" * ((3 * chunk) // 9)
        with os.fdopen(fd, "wb") as f:
            f.write(head + filler + tail)
        return path
    def parse(path):
        return ifs.IFS._parse_file_filaments(path,
                                             os.path.getsize(path))[:3]
    path = big_file(b'; filament_type = PLA\n; filament_colour = "#111111"\n',
                    b'; filament_type = PETG\n; filament_colour = "#FF0000"\n')
    ok &= check("big file: the footer wins over the header",
                parse(path) == (["PETG"], ["#FF0000"], []))
    os.unlink(path)
    path = big_file(b'; filament_type = TPU\n', b'')
    ok &= check("big file: the header is read when the footer has nothing",
                parse(path) == (["TPU"], [], []))
    os.unlink(path)
    # Filament lines at the block edges: "whole" puts the head line's newline
    # at the first byte after the head (offset chunk) and starts the tail line
    # exactly at size - chunk; "cut" puts both edges inside the lines.
    line = b'; filament_type = ABS\n'
    tail_line = b'; filament_colour = "#00FF00"\n'
    def edge_file(edge):
        fd, path = tempfile.mkstemp(suffix=".gcode")
        cut = edge == "cut"
        start = chunk + 1 - len(line) + (len(line) // 2 if cut else 0)
        body = b"G" * (start - 1) + b"\n" + line
        body += b"G1 X1\n" * (chunk // 6 + 10)
        off = len(tail_line) // 2 if cut else 0
        trailing = chunk + off - len(tail_line)
        body += b"\n" + tail_line + b"G" * (trailing - 1) + b"\n"
        with os.fdopen(fd, "wb") as f:
            f.write(body)
        size = len(body)
        assert body.index(tail_line, size - 2 * chunk) == size - chunk - off
        assert body.index(line) + len(line) - 1 == chunk + (
            len(line) // 2 if cut else 0)
        return path
    for edge, want in (("whole", (["ABS"], ["#00FF00"], [])),
                       ("cut", ([], [], []))):
        path = edge_file(edge)
        got = parse(path)
        ok &= check("big file, filament lines %s at both block edges: %s"
                    % ("ending/starting exactly" if edge == "whole" else "cut",
                       "both read" if edge == "whole" else "both dropped"),
                    got == want)
        os.unlink(path)

    reads = []
    real_parse = ifs.IFS._parse_file_filaments
    def counting(path, size):
        reads.append(path)
        return real_parse(path, size)
    ifs.IFS._parse_file_filaments = staticmethod(counting)
    try:
        fd, path = tempfile.mkstemp(suffix=".gcode")
        with os.fdopen(fd, "w") as f:
            f.write('G28\n; filament_type = PETG;PLA;PLA;PLA\n'
                    '; filament_colour = "#0000FE;#111111;#FF0000;#00FF00"\n')
        # Loaded mode with a shared slot: print start asks for the file
        # twice (_map_loaded, _warn_shared_slots). IFS_MAP_MODE reads it
        # before the print too, so counting starts at print start.
        def start(mod):
            del reads[:]
            mod.printer.log.append(("mark", "print start"))
            mod._note_print_state("printing")
        def since_start(log):
            return log[[e[0] for e in log].index("mark"):]
        steps = slots[:-4] + [("IFS_MAP_TOOL", {"TOOL": 1, "SLOT": 1}), start]
        log, st, wire = run_case(None, ["--silk", "7"], steps,
                                 objects={"virtual_sdcard": FakeSdcard(path)})
        mod = run_case.mod
        ok &= check("print start reads the file once", len(reads) == 1)
        # Re-upload under the same name (new size and mtime) in the same print
        with open(path, "w") as f:
            f.write('; filament_type = TPU\n; filament_colour = "#ABCDEF"\n')
        os.utime(path, ns=(time.time_ns() + 10**9,) * 2)
        ok &= check("same name, new file: read again with the new values",
                    mod._file_filaments()[:3] == (["TPU"], ["#ABCDEF"], [])
                    and len(reads) == 2)
        ok &= check("unchanged file: no new read",
                    mod._file_filaments()[:3] == (["TPU"], ["#ABCDEF"], [])
                    and len(reads) == 2)
        mod._note_print_state("complete")
        ok &= check("print end clears the cache",
                    mod.file_filaments_cache is None)
        os.unlink(path)
        missing = os.path.join(tempfile.gettempdir(), "kiln-no-such-%d.gcode"
                               % os.getpid())
        log, st, wire = run_case(None, ["--silk", "7"], steps,
                                 objects={"virtual_sdcard": FakeSdcard(missing)})
        mod = run_case.mod
        mod._file_filaments()
        warns = [e for e in since_start(log)
                 if e[0] == "info" and "cannot read" in e[1]]
        ok &= check("unreadable file: one console warning per print, "
                    "slot order", len(warns) == 1 and
                    mod._file_filaments() == ([], [], [], {}))
    finally:
        ifs.IFS._parse_file_filaments = staticmethod(real_parse)

    def poll_later(mod):
        mod._watch_print(mod.reactor.monotonic() + ifs.SHARED_WARN_TIME)

    # 13d. Two tools on one slot: one warning at print start if the file
    # names different filament for them; none if it is the same filament.
    def shared_case(types, colours):
        fd, path = tempfile.mkstemp(suffix=".gcode")
        with os.fdopen(fd, "w") as f:
            f.write('G28\n; filament_type = %s\n; filament_colour = "%s"\n'
                    % (types, colours))
        log, st, wire = run_case(None, ["--silk", "7"], [
            ("IFS_STATUS", {}),
            ("IFS_MAP_TOOL", {"TOOL": 1, "SLOT": 1}),
            lambda mod: mod._note_print_state("printing"), poll_later],
            objects={"virtual_sdcard": FakeSdcard(path)})
        os.unlink(path)
        return [e[1] for e in log if e[0] == "info" and "both use" in e[1]]
    warn = shared_case("PLA;PETG", "#FF0000;#0000FE")
    ok &= check("shared slot, different filament: one warning, slot 1, T0 and T1",
                len(warn) == 1 and "slot 1" in warn[0]
                and "T0" in warn[0] and "T1" in warn[0])
    ok &= check("shared slot, same filament for both: no warning",
                not shared_case("PLA;PLA", "#FF0000;#FF0000"))

    # 13d1. The file's own map lines count, whatever comes first: a clash they
    # end isn't named, one they make is, once a print
    def own_lines(*steps):
        fd, path = tempfile.mkstemp(suffix=".gcode")
        with os.fdopen(fd, "w") as f:
            f.write('G28\n; filament_type = PLA;PETG;PLA;PLA\n'
                    '; filament_colour = "#FF0000;#0000FE;#FF0000;#FF0000"\n')
        log, st, wire = run_case(None, ["--silk", "7"], [
            ("IFS_STATUS", {}),
            ("IFS_MAP_TOOL", {"TOOL": 1, "SLOT": 1}),
            lambda mod: mod._note_print_state("printing"),
            lambda mod: mod._watch_print(mod.reactor.monotonic())]
            + list(steps), objects={"virtual_sdcard": FakeSdcard(path)})
        os.unlink(path)
        return [e[1][14:].split(";")[0] for e in log
                if e[0] == "info" and "both use" in e[1]]
    ok &= check("the file's next line ends the clash: no warning",
                own_lines(("IFS_MAP_TOOL", {"RESET": 1}), poll_later) == [])
    said = own_lines(poll_later, poll_later,
                     ("IFS_MAP_TOOL", {"TOOL": 0, "SLOT": 1}), poll_later,
                     ("IFS_MAP_TOOL", {"TOOL": 2, "SLOT": 2}),
                     ("IFS_MAP_TOOL", {"TOOL": 1, "SLOT": 2}), poll_later)
    ok &= check("one the file's own line makes: named, each once",
                said == ["T0 (PLA #FF0000) and T1 (PETG #0000FE) both use slot"
                         " 1", "T1 (PETG #0000FE) and T2 (PLA #FF0000) both "
                         "use slot 2"])
    ok &= check("the print over before the look: no warning",
                own_lines(lambda mod: mod._note_print_state("complete"),
                          poll_later) == [])

    # 13d2. Only tools the file prints with count (issue #67): Orca names
    # every filament of the project, used or not. 8 filaments, T0 and T3
    # used; slots 1, 2 and 4 loaded. Unused white T2 gets the nearest colour,
    # slot 4, as T3 does. Usage comes from the footer's '; filament used
    # [mm]'; a file without it warns for every tool, as before.
    issue_colours = ("#1729AB;#1729AB;#FFFFFF;#CD7F32;#010101;#B00A07;"
                     "#FF8000;#E6E6E6")
    def usage_case(used):
        fd, path = tempfile.mkstemp(suffix=".gcode")
        with os.fdopen(fd, "w") as f:
            f.write("; filament_type = %s\n; filament_colour = %s\nG28\n"
                    % (";".join(["PLA"] * 8), issue_colours))
            if used is not None:
                f.write("; filament used [mm] = %s\n" % (used,))
        log, st, wire = run_case(None, ["--silk", "11"], [
            ("IFS_SET_MATERIAL", {"SLOT": 1, "TYPE": "PLA+", "COLOR": "1729AB"}),
            ("IFS_SET_MATERIAL", {"SLOT": 2, "TYPE": "PLA+", "COLOR": "1729AB"}),
            ("IFS_SET_MATERIAL", {"SLOT": 4, "TYPE": "PLA+", "COLOR": "CD7F32"}),
            ("IFS_STATUS", {}),
            ("IFS_MAP_MODE", {"MODE": "loaded"}),
            ("IFS_MAP_TOOL", {"RESET": 1}),
            lambda mod: mod._note_print_state("printing"),
            map_now, poll_later,
            end_print], objects={"virtual_sdcard": FakeSdcard(path)})
        parsed = ifs.IFS._parse_file_filaments(
            path, os.path.getsize(path))[:3]
        os.unlink(path)
        warns = [e[1] for e in log if e[0] == "info" and "both use" in e[1]]
        return [e[1] for e in log if e[0] == "map"][0], warns, parsed
    m, warns, parsed = usage_case(
        "281.99, 0.00, 0.00, 613.38, 0.00, 0.00, 0.00, 0.00")
    ok &= check("issue #67: footer usage read", parsed[2][:4] ==
                ["281.99", "0.00", "0.00", "613.38"])
    ok &= check("issue #67: T0 -> slot 1, T3 -> slot 4, no warning for "
                "unused T2", m["0"] == 1 and m["3"] == 4 and m["2"] == 4
                and not warns)
    m, warns, parsed = usage_case(
        "281.99, 0.00, 12.50, 613.38, 0.00, 0.00, 0.00, 0.00")
    ok &= check("T2 and T3 both used on slot 4: still one warning",
                len(warns) == 1 and "T2" in warns[0] and "T3" in warns[0]
                and "slot 4" in warns[0])
    m, warns, parsed = usage_case(None)
    ok &= check("no usage line: every tool counts, as before (T2/T3 warn)",
                parsed[2] == [] and m["0"] == 1 and m["3"] == 4
                and len(warns) == 1 and "T2" in warns[0] and "T3" in warns[0])
    ok &= check("usage: above 0 mm prints; missing or not a number counts",
                ifs.IFS._used_tools(FOUR_TOOLS, []) == [0, 1, 2, 3]
                and ifs.IFS._used_tools(FOUR_TOOLS, ["1.5", "0.00", "x"])
                == [0, 2, 3]
                and ifs.IFS._used_tools(FOUR_TOOLS, ["0", "0", "0", "0"])
                == [])

    # 13e. zMod-compat print (START_PRINT: IFS_MAP_MODE ZMOD=1): the map is
    # loaded for the print, and the mode from before it comes back when the
    # print ends in any state, or at the next start after a restart. A manual
    # IFS_MAP_MODE in the print stands. Without a zMod print the default fixed
    # map is unchanged.
    def saved_vars(log):
        return dict(save_variable(e[1]) for e in log
                    if e[0] == "gcode" and e[1].startswith("SAVE_VARIABLE"))
    zmod_start = ("IFS_MAP_MODE", {"MODE": "loaded", "ZMOD": 1})
    def zmod_print(end=None, saved=None, printing=True, after=()):
        steps = [("IFS_STATUS", {})]
        if printing:
            steps.append(lambda m: m._note_print_state("printing"))
        steps += [zmod_start, map_now] + list(after)
        if end is not None:
            steps += [lambda m, s=end: m._note_print_state(s), map_now]
        objs = {"save_variables": SaveVariables(saved or {}),
                "print_stats": PrintStats("printing" if printing
                                          else "standby")}
        log, st, wire = run_case(None, ["--silk", "2"], steps, objects=objs)
        maps = [e[1] for e in log if e[0] == "map"]
        return maps, st, saved_vars(log)
    identity = {"0": 1, "1": 2, "2": 3, "3": 4}
    maps, st, sv = zmod_print()
    ok &= check("zMod start: loaded map (slot 2 only), saves loaded and "
                "the fixed mode to return to",
                maps[0] == {"0": 2, "1": 2, "2": 2, "3": 2}
                and st["map_mode"] == "loaded"
                and sv.get("ifs_map_mode") == "loaded"
                and sv.get("ifs_zmod_prev") == "fixed")
    for end in ("complete", "cancelled", "error"):
        maps, st, sv = zmod_print(end)
        ok &= check("zMod print ends %s: mode back to fixed, identity map"
                    % end,
                    maps[1] == identity and st["map_mode"] == "fixed"
                    and sv.get("ifs_map_mode") == "fixed"
                    and "ifs_zmod_prev" in sv and sv["ifs_zmod_prev"] is None)
    maps, st, sv = zmod_print("error", printing=False)
    ok &= check("zMod start, then error before a printing state (start "
                "failed): mode back to fixed",
                st["map_mode"] == "fixed"
                and sv.get("ifs_map_mode") == "fixed")
    # The real order: the print is already "printing" when the zMod start
    # runs (the file's first line), and the first status poll comes after it.
    # The start itself takes the print start, so the poll does not restore.
    log, st, wire = run_case(
        None, ["--silk", "2"],
        [("IFS_STATUS", {}), zmod_start, lambda m: m._note_print_state("printing"),
         map_now],
        objects={"save_variables": SaveVariables({}),
                 "print_stats": PrintStats("printing")})
    ok &= check("zMod start while already printing, then the first poll: "
                "loaded map kept for the print",
                st["map_mode"] == "loaded"
                and [e[1] for e in log if e[0] == "map"][-1]
                == {"0": 2, "1": 2, "2": 2, "3": 2})
    maps, st, sv = zmod_print("complete", saved={"ifs_map_mode": "loaded"},
                              after=[("IFS_MAP_MODE", {"MODE": "fixed"})])
    ok &= check("manual IFS_MAP_MODE in a zMod print stands at its end",
                st["map_mode"] == "fixed" and sv.get("ifs_map_mode") == "fixed")
    maps, st, sv = zmod_print("complete", saved={"ifs_map_mode": "loaded"})
    ok &= check("zMod print from a loaded map: loaded again at its end",
                st["map_mode"] == "loaded"
                and sv.get("ifs_map_mode") == "loaded")
    log, st, wire = run_case(None, ["--silk", "2"], [
        ("IFS_STATUS", {}), zmod_start,
        lambda m: m._note_print_state("printing"), map_now],
        objects={"save_variables": SaveVariables(),
                 "print_stats": PrintStats("standby")})
    maps = [e[1] for e in log if e[0] == "map"]
    ok &= check("stray zMod start, then a new print: mode fixed before it maps",
                maps[0] == identity and st["map_mode"] == "fixed")
    log, st, wire = run_case(None, ["--silk", "2"], [
        ("IFS_STATUS", {}),
        lambda m: m._note_print_state("printing"), map_now,
        lambda m: m._note_print_state("complete"), map_now],
        objects={"save_variables": SaveVariables(),
                 "print_stats": PrintStats("printing")})
    maps = [e[1] for e in log if e[0] == "map"]
    sv = saved_vars(log)
    ok &= check("non-zMod print: fixed map, no zMod flag saved",
                maps == [identity, identity] and st["map_mode"] == "fixed"
                and "ifs_zmod_prev" not in sv and "ifs_map_mode" not in sv)
    def startup(saved):
        def ready(m):
            with m.reactor.assert_no_pause():   # as klippy.py runs klippy:ready
                m._handle_ready()
        def settle(m):  # the restore the ready handler deferred
            m._ready_zmod_restore(m.reactor.monotonic())
        log, st, wire = run_case(None, ["--silk", "2"], [
            ("IFS_STATUS", {}), ready, settle, map_now],
            objects={"save_variables": SaveVariables(saved),
                     "print_stats": PrintStats("standby")})
        maps = [e[1] for e in log if e[0] == "map"]
        return maps, st, saved_vars(log)
    maps, st, sv = startup({"ifs_map_mode": "loaded", "ifs_zmod_prev": "fixed"})
    ok &= check("startup, stale zMod loaded and no print: fixed restored, saved",
                st["map_mode"] == "fixed" and maps[0] == identity
                and sv.get("ifs_map_mode") == "fixed"
                and "ifs_zmod_prev" in sv and sv["ifs_zmod_prev"] is None)
    maps, st, sv = startup({"ifs_map_mode": "loaded",
                            "ifs_zmod_prev": "loaded"})
    ok &= check("startup, stale zMod with a loaded pre-print mode: loaded kept",
                st["map_mode"] == "loaded" and sv.get("ifs_map_mode") == "loaded")
    maps, st, sv = startup({"ifs_map_mode": "fixed"})
    ok &= check("startup, no zMod flag: saved mode kept, nothing saved",
                st["map_mode"] == "fixed" and not sv)

    # 14. Heating and homing for the full operations.
    def gc(log):
        return [e[1] for e in log if e[0] == "gcode"
                and e[1].startswith(("M109", "M104"))]
    log, st, wire = run_case(None, [], [
        ("IFS_SET_MATERIAL", {"SLOT": 2, "TYPE": "PETG"}),
        ("IFS_LOAD", {"SLOT": 2})], objects={"extruder": Extruder(0.)})
    ok &= check("cold IFS_LOAD heats to the slot material, restores target",
                gc(log) == ["M104 S250", "M109 S250", "M104 S0"]
                and st["channel"] == 2)
    order = [e[1] if e[0] == "template" else e[1].split()[0] for e in log
             if e[0] == "template" or (e[0] == "gcode"
                                       and e[1].startswith(("M104", "M109")))]
    ok &= check("parallel heat: M104 first, M109 only before the push",
                order.index("M104") < order.index("before_gcode")
                < order.index("purge_start_gcode") < order.index("M109"))
    log, st, wire = run_case(None, [], [("IFS_SWAP", {"CHANNEL": 2})],
                             objects={"extruder": Extruder(0.)})
    ok &= check("cold swap, unknown material: default_temp 220",
                gc(log) == ["M104 S220", "M109 S220", "M104 S0"])
    log, st, wire = run_case(None, [], [("IFS_SWAP", {"CHANNEL": 2})],
                             objects={"extruder": Extruder(210.)})
    ok &= check("nozzle already set (printing): no temperature change",
                gc(log) == [])
    log, st, wire = run_case(None, [], [
        ("IFS_SET_CHANNEL", {"CHANNEL": 1}),
        ("IFS_UNLOAD", {"TEMP": 240})], objects={"extruder": Extruder(210.)})
    ok &= check("TEMP= heats to it and restores the old target",
                gc(log) == ["M104 S240", "M109 S240", "M104 S210"])
    order = [e[1] if e[0] == "template" else e[1].split()[0] for e in log
             if e[0] == "template" or (e[0] == "gcode"
                                       and e[1].startswith(("M104", "M109")))]
    ok &= check("parallel heat: unload waits for the nozzle before the cut",
                order.index("before_gcode") < order.index("M109")
                < order.index("cut_gcode"))
    th = Toolhead()
    th.homed = "z"
    log, st, wire = run_case(None, [], [("IFS_LOAD", {"SLOT": 1}),
                                        ("IFS_UNLOAD", {"SLOT": 1})],
                             objects={"toolhead": th})
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    ok &= check("not homed: IFS_LOAD/IFS_UNLOAD refused, nothing moves",
                len([e for e in log if e[0] == "error"
                     and "G28" in e[2]]) == 2
                and not any(e[0] == "template" for e in log)
                and not any(s.startswith(("F10", "F11", "F24")) for s in sent))
    # HOME=1 (the touch screen, UNLOAD_FILAMENT): an idle printer homes
    # first, inside the operation, and says so; then the operation runs
    def homes_on_g28(th, seen):
        def setup(mod):
            def handler(script):
                if script == "G28":
                    st = mod.get_status(mod.reactor.monotonic())
                    seen.append((st["operation"], st["phase"], st["busy"]))
                    th.homed = "xyz"
            mod.gcode.handler = handler
        return setup
    def steps(log):
        # G-code lines and templates, in order
        return [e[1] for e in log if e[0] in ("gcode", "template")]
    th, seen = Toolhead(), []
    th.homed = ""
    log, st, wire = run_case(None, [], [
        homes_on_g28(th, seen),
        ("IFS_SET_CHANNEL", {"CHANNEL": 1}),
        ("IFS_UNLOAD", {"SLOT": 1, "HOME": 1})], objects={"toolhead": th})
    order = steps(log)
    ok &= check("not homed, HOME=1, idle: G28 first (phase homing_printer, "
                "a line says so), then the cut and unload",
                ("ok", "IFS_UNLOAD") in log and order.count("G28") == 1
                and order.index("G28") < order.index("cut_gcode")
                and seen == [("unload", "homing_printer", True)]
                and any(e[0] == "info" and e[1] == "IFS: homing first (G28)"
                        for e in log)
                and st["channel"] == 0 and st["operation"] == ""
                and st["phase"] == "")
    th, seen = Toolhead(), []
    th.homed = "xy"
    log, st, wire = run_case(None, [], [
        homes_on_g28(th, seen),
        ("IFS_LOAD", {"SLOT": 2, "HOME": 1})], objects={"toolhead": th})
    ok &= check("not homed, HOME=1, idle: IFS_LOAD homes, then loads",
                ("ok", "IFS_LOAD") in log and steps(log).count("G28") == 1
                and seen == [("load", "homing_printer", True)]
                and st["channel"] == 2)
    th, seen = Toolhead(), []
    th.homed = ""
    log, st, wire = run_case(None, [], [
        homes_on_g28(th, seen),
        ("IFS_SET_CHANNEL", {"CHANNEL": 1}),
        ("IFS_EJECT", {"SLOT": 1, "HOME": 1})], objects={"toolhead": th})
    ok &= check("not homed, HOME=1, idle: IFS_EJECT of the loaded slot "
                "homes, then unloads and ejects",
                ("ok", "IFS_EJECT") in log and steps(log).count("G28") == 1
                and seen == [("eject", "homing_printer", True)]
                and st["channel"] == 0)
    th, seen = Toolhead(), []
    th.homed = ""
    log, st, wire = run_case(None, [], [
        homes_on_g28(th, seen),
        ("IFS_SET_CHANNEL", {"CHANNEL": 1}),
        ("IFS_UNLOAD", {"SLOT": 1})], objects={"toolhead": th})
    ok &= check("not homed, no HOME= (console): the plain error, no G28",
                any(e[0] == "error" and e[2] ==
                    "IFS: home the printer first (G28)" for e in log)
                and "G28" not in steps(log) and not seen
                and st["channel"] == 1)
    # An interrupted print to continue (ad5x_resume): homing would send the
    # bed down; one that can't be continued any more holds nothing up
    class Resume:
        def __init__(self, available):
            self.available = available
        def get_status(self, eventtime):
            return {"available": self.available}
    for available in (True, False):
        th, seen = Toolhead(), []
        th.homed = ""
        log, st, wire = run_case(None, [], [
            homes_on_g28(th, seen),
            ("IFS_SET_CHANNEL", {"CHANNEL": 1}),
            ("IFS_UNLOAD", {"SLOT": 1, "HOME": 1})],
            objects={"toolhead": th, "ad5x_resume": Resume(available)})
        refused = any(e[0] == "error" and "CLEAR_INTERRUPTED" in e[2]
                      for e in log)
        ok &= check("not homed, HOME=1, interrupted print %s: %s" % (
            ("available", "refused, no G28, nothing moves") if available
            else ("not resumable", "homes and unloads")),
            refused == available and bool(seen) != available
            and (st["channel"] == 1) == available)
    for state in ("printing", "paused"):
        th, seen = Toolhead(), []
        th.homed = ""
        log, st, wire = run_case(None, [], [
            homes_on_g28(th, seen),
            ("IFS_SET_CHANNEL", {"CHANNEL": 1}),
            ("IFS_UNLOAD", {"SLOT": 1, "HOME": 1})],
            objects={"toolhead": th, "print_stats": PrintStats(state)})
        sent = [w[3:] for w in wire if w.startswith("-> ")]
        ok &= check("not homed, HOME=1, %s: refused, no G28, nothing moves"
                    % (state,),
                    any(e[0] == "error" and "G28" in e[2]
                        and "during a print" in e[2] for e in log)
                    and "G28" not in steps(log) and not seen
                    and not any(e[0] == "template" for e in log)
                    and not any(s.startswith(("F10", "F11", "F24"))
                                for s in sent)
                    and st["channel"] == 1)
    th, seen = Toolhead(), []
    th.homed = ""
    def g28_fails(mod):
        def handler(script):
            if script == "G28":
                raise CommandError("Homing failed")
        mod.gcode.handler = handler
    log, st, wire = run_case(None, [], [
        g28_fails,
        ("IFS_SET_CHANNEL", {"CHANNEL": 1}),
        ("IFS_UNLOAD", {"SLOT": 1, "HOME": 1})], objects={"toolhead": th})
    ok &= check("HOME=1, the G28 fails: that error, no cut, nothing "
                "unloaded, no operation left running",
                any(e[0] == "error" and "Homing failed" in e[2] for e in log)
                and "cut_gcode" not in steps(log) and st["channel"] == 1
                and st["operation"] == "" and not st["busy"])
    log, st, wire = run_case(None, [], [
        ("IFS_SET_CHANNEL", {"CHANNEL": 1}),
        ("IFS_UNLOAD", {"SLOT": 1, "HOME": 1})])
    ok &= check("homed, HOME=1: no G28",
                ("ok", "IFS_UNLOAD") in log and "G28" not in steps(log))

    # 15. IFS_STOP.
    log, st, wire = run_case(None, [], [("IFS_STOP", {})])
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    ok &= check("IFS_STOP idle: F112", sent[-1] == "F112"
                and ("ok", "IFS_STOP") in log)
    def stop_during_prefeed(mod):
        def stopper(eventtime):
            mod.gcode.commands["IFS_STOP"](GCmd(mod.gcode.log))
        mod.reactor.register_callback(stopper,
                                      mod.reactor.monotonic() + .2)
        mod._ready_prefeed(mod.reactor.monotonic())
    log, st, wire = run_case(None, ["--move-time", "3"],
                             [stop_during_prefeed])
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    ok &= check("IFS_STOP during a pre-feed ends it (F15, no more feeds)",
                any(e[0] == "info" and "stop requested" in e[1] for e in log)
                and any(e[0] == "info" and "stopped by IFS_STOP" in e[1]
                        for e in log)
                and "F15" in sent
                and len([s for s in sent if s.startswith("F24")]) == 1)

    # 16. Swap tuning (IFS_TUNE) on the lane model of fake_ifs.py: sensor
    # 30 mm from where the tips start, drive slips above 1800 mm/min, lanes
    # merge 30 mm before the sensor (a parked lane blocks the others unless
    # pulled back 30 mm past the sensor).
    tune_opts = {"load_timeout": 20, "unload_timeout": 20,
                 "select_timeout": 5, "release_timeout": 5,
                 "retract_length": 50, "tune_max_speed": 2100}
    phys = ["--sensor-dist", "30", "--max-speed", "1800", "--merge", "30"]
    sv = SaveVariables()
    log, st, wire = run_case(None, ["--silk", "3"], [
        ("IFS_TUNE", {"TUBE": 1})], tune_opts, physics=phys,
        objects={"save_variables": sv})
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    saves = dict(save_variable(e[1]) for e in log
                 if e[0] == "gcode" and e[1].startswith("SAVE_VARIABLE"))
    ok &= check("IFS_TUNE runs on the loaded slots 1 and 2",
                ("ok", "IFS_TUNE") in log
                and not any(s.startswith(("F10 C3", "F10 C4")) for s in sent))
    ok &= check("speed sweep 1200..: 2100 slips, 1800 fastest, keeps 1500",
                saves.get("ifs_speed") == 1500.
                and "F10 C1 L1000 S2100" in sent
                and "F10 C1 L1000 S2400" not in sent)
    ok &= check("load distance from the parked position (50 mm) per slot",
                all(45 <= (saves.get("ifs_load_dist_%d" % c) or 0) <= 56
                    for c in (1, 2)) and "ifs_load_dist_3" not in saves)
    ok &= check("tube test: 25 mm blocks the merge, keeps 35 + 10 = 45",
                saves.get("ifs_tube_unload") == 45.)
    ok &= check("no unload measured with an empty toolhead",
                "ifs_unload_dist" not in saves and not any(
                    e[:2] == ("template", "cut_gcode") for e in log))
    lane = [x for x in sent if x.split()[0] in ("F10", "F11", "F39")]
    ok &= check("lanes released at the end of the tuning",
                lane[-2:] == ["F39 C1", "F39 C2"])
    ok &= check("status: tune values, not running",
                st["tune"]["speed"] == 1500. and st["tune"]["tube_unload"]
                == 45. and st["tune"]["running"] is False
                and st["tune"]["load_dist"]["3"] is None)

    # 16a. A slot that comes out during the tuning (rc7 report,
    # 2026-11-23, the setup wizard's IFS step). Stock firmware: the toolhead
    # runout is off for the whole IFS_TUNE (it holds the G-code mutex, so
    # idle_timeout says "Printing" and a park off the sensor paused the idle
    # printer) and back on after, also after the error; the empty slot is
    # reported as such (not a fault), no speed is saved from the sweep it
    # broke; putting it back (the new-spool pre-feed) clears the error.
    class TuneRunout:
        sensor_enabled = True
    class TuneHeadSwitch:
        runout_helper = TuneRunout()
    pulled = {"feeds": 0, "out": False, "at": 4, "record": True}
    runout_seen, snaps = [], []
    def pull_slot_1(mod):
        mod.printer.objects["filament_switch_sensor toolhead"] = \
            TuneHeadSwitch()
        request = mod._request
        def req(cmd):
            if cmd.split()[0] in ("F10", "F11") and pulled["record"]:
                runout_seen.append(
                    TuneHeadSwitch.runout_helper.sensor_enabled)
            return request(cmd)
        mod._request = req
        feed = mod._feed_until_head
        def feed_until_head(chan, length, speed, what, *a):
            if chan == 1:
                # at 4: the settling run, 2 runs at 1200, then out at 1500
                pulled["feeds"] += 1
                if pulled["feeds"] == pulled["at"]:
                    pulled["out"] = True
                if pulled["out"]:
                    return False
            return feed(chan, length, speed, what, *a)
        mod._feed_until_head = feed_until_head
        query = mod._query_status
        def query_status():
            st = query()
            if pulled["out"]:
                st = dict(st, silk_state=st.get('silk_state', 0) & ~1)
                mod.last_status = st
            return st
        mod._query_status = query_status
    def snap_tune(mod):
        # The tune is over: the pre-feed's moves later aren't counted
        pulled["record"] = False
        snaps.append(dict(mod.get_status(mod.reactor.monotonic())))
    def settle_tune(mod):
        mod.reactor.pause(mod.reactor.monotonic() + ifs.RUNOUT_SETTLE_TIME
                          + .5)
        snaps.append(TuneHeadSwitch.runout_helper.sensor_enabled)
    def put_back(mod):
        pulled["out"] = False
        mod._prefeed_channels([1])
    sv = SaveVariables()
    log, st, wire = run_case(None, ["--silk", "3"], [
        pull_slot_1, ("IFS_TUNE", {}), snap_tune, settle_tune, put_back],
        tune_opts, physics=phys, objects={"save_variables": sv})
    saves = dict(save_variable(e[1]) for e in log
                 if e[0] == "gcode" and e[1].startswith("SAVE_VARIABLE"))
    err = [e for e in log if e[0] == "error" and e[1] == "IFS_TUNE"]
    ok &= check("slot out during IFS_TUNE: 'no filament at the IFS ... "
                "Retry', not a speed limit",
                len(err) == 1 and "slot 1: no filament at the IFS" in err[0][2]
                and "Retry" in err[0][2] and "ifs_speed" not in saves
                and not any(k.startswith("ifs_load_dist") for k in saves))
    ok &= check("slot out during IFS_TUNE: error on slot 1, no driver_error",
                snaps and snaps[0]["error_channel"] == 1
                and "no filament" in (snaps[0]["error"] or "")
                and snaps[0]["activity"] != "driver_error"
                and snaps[0]["tune"]["running"] is False)
    ok &= check("stock IFS_TUNE: toolhead runout off for every lane move",
                runout_seen and not any(runout_seen))
    ok &= check("stock IFS_TUNE: toolhead runout back on after the error",
                len(snaps) > 1 and snaps[1] is True)
    ok &= check("slot put back and pre-fed: the tuning error is cleared",
                st["error"] is None and st["error_channel"] == 0
                and st["activity"] != "driver_error")

    # 16a2. The same tuning with nothing pulled: the runout is still back
    # on after a tuning that worked (stock firmware)
    TuneHeadSwitch.runout_helper.sensor_enabled = True
    runout_seen[:] = []
    def head_switch_only(mod):
        mod.printer.objects["filament_switch_sensor toolhead"] = \
            TuneHeadSwitch()
        request = mod._request
        def req(cmd):
            if cmd.split()[0] in ("F10", "F11"):
                runout_seen.append(
                    TuneHeadSwitch.runout_helper.sensor_enabled)
            return request(cmd)
        mod._request = req
    snaps[:] = []
    log, st, wire = run_case(None, ["--silk", "3"], [
        head_switch_only, ("IFS_TUNE", {}), settle_tune], tune_opts,
        physics=phys, objects={"save_variables": SaveVariables()})
    ok &= check("stock IFS_TUNE that works: runout off during, on after",
                ("ok", "IFS_TUNE") in log and runout_seen
                and not any(runout_seen) and snaps == [True])

    # 16a3. A slot whose filament is gone at a load measurement says so
    # (LOAD only, no sweep)
    pulled.update(feeds=0, out=False, at=1)
    log, st, wire = run_case(None, ["--silk", "3"], [
        pull_slot_1, ("IFS_TUNE", {"SPEED": 0})], tune_opts, physics=phys,
        objects={"save_variables": SaveVariables()})
    err = [e for e in log if e[0] == "error" and e[1] == "IFS_TUNE"]
    ok &= check("load measurement on an empty slot: 'no filament at the IFS'",
                len(err) == 1 and "slot 1: no filament at the IFS" in err[0][2])

    # 16b. Measured unload: slot 1 in the toolhead (tip 15 mm past the
    # sensor), cut, pull until the sensor clears.
    sv = SaveVariables()
    log, st, wire = run_case(None, ["--silk", "1", "--tips", "45,0,0,0"], [
        ("IFS_SET_CHANNEL", {"CHANNEL": 1}), ("IFS_TUNE_UNLOAD", {})],
        tune_opts, physics=["--sensor-dist", "30"],
        objects={"save_variables": sv})
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    saves = dict(save_variable(e[1]) for e in log
                 if e[0] == "gcode" and e[1].startswith("SAVE_VARIABLE"))
    order = [e[1] for e in log if e[0] == "template"]
    ok &= check("IFS_TUNE_UNLOAD: cut, F11 L90, sensor clear ~15 mm -> 25",
                ("ok", "IFS_TUNE_UNLOAD") in log
                and order[:3] == ["before_gcode", "cut_gcode", "unload_gcode"]
                and "F11 C1 L90 S600" in sent
                and 23. <= (saves.get("ifs_unload_dist") or 0) <= 28.
                and st["channel"] == 0)
    ok &= check("unload_gcode gets LENGTH/SPEED for the extruder retract",
                any(e[:2] == ("template", "unload_gcode")
                    and e[2].get("LENGTH") == 90. and e[2].get("SPEED") == 600.
                    and e[2].get("RETRACT") == 1
                    for e in log))

    # 16c. A swap with tuned values: unload and pull-back lengths, fast
    # feed to 20 mm short of the measured distance, at the tuned speed
    # (set_speeds: a new spool, and the speeds the user sets).
    tuned = {"ifs_speed": 2400., "ifs_load_dist_2": 100.,
             "ifs_unload_dist": 40., "ifs_tube_unload": 50.}
    log, st, wire = run_case(None, [], [
        # Slot 2 was pre-fed (the fake's spools are all new)
        ("IFS_SEND", {"CMD": "F23 C2"}),
        ("IFS_SET_CHANNEL", {"CHANNEL": 1}), ("IFS_SWAP", {"CHANNEL": 2})],
        {"head_sensor": "temperature_sensor filamentValue", "purge_rounds": 1},
        head_after=[.9, .5, .5, .5, .9],
        objects={"save_variables": SaveVariables(tuned)})
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    moves = [s for s in sent if s.split()[0] in ("F10", "F11")]
    ok &= check("tuned swap: F11 L40, pull-back L50 at 2400, F10 L80 S2400",
                moves[:3] == ["F11 C1 L40 S600", "F11 C1 L50 S2400",
                              "F10 C2 L80 S2400"]
                and "F10 C2 L1000 S1200" not in sent
                and ("ok", "IFS_SWAP") in log)
    ok &= check("tuned values read from variables.cfg into status",
                st["tune"]["speed"] == 2400.
                and st["tune"]["load_dist"]["2"] == 100.
                and st["tune"]["unload_dist"] == 40.)
    log, st, wire = run_case(None, [], [("IFS_TUNE_RESET", {})],
                             objects={"save_variables": SaveVariables(tuned)})
    saves = [save_variable(e[1]) for e in log
             if e[0] == "gcode" and e[1].startswith("SAVE_VARIABLE")]
    ok &= check("IFS_TUNE_RESET: all tuned values None, saved as None",
                st["tune"]["speed"] is None
                and st["tune"]["load_dist"]["2"] is None
                and sorted(n for n, v in saves if v is None)
                == sorted(ifs.TUNE_VARS + tuple(
                    ifs.load_dist_var(c) for c in (1, 2, 3, 4))))
    log, st, wire = run_case(None, [], [
        ("IFS_SET_CHANNEL", {"CHANNEL": 1}), ("IFS_SWAP", {"CHANNEL": 2})],
        {"head_sensor": "temperature_sensor filamentValue", "purge_rounds": 1},
        head_after=[.9, .5, .5, .9])
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    ok &= check("untuned swap unchanged: F11 L60, L70 S1200, F10 L1000",
                [s for s in sent if s.split()[0] in ("F10", "F11")][:3]
                == ["F11 C1 L60 S600", "F11 C1 L70 S1200",
                    "F10 C2 L1000 S1200"])

    # 16d. IFS_FIND_HEAD_SLOT (a fresh install: slot 2 left in the toolhead
    # by the stock firmware, Kiln knows no slot; slots 1, 2 and 4 have
    # filament). The lane model with the extruder: sensor at 30, extruder
    # gears at 40 (the sensor above them), slot 2's strand cut at 50 (the
    # cut's E-5 takes it to 45). Phase 1, the extruder alone: the end leaves
    # the gears at 40, the sensor still sees it. Phase 2, lanes only: slot 1
    # pulled back 25 mm and fed back; slot 2 clears the sensor, is fed back
    # to it to confirm, then unloaded; slot 4 is never moved.
    find_opts = dict(tune_opts, unload_length=25, unload_speed=1200,
                     retract_length=20, retract_speed=1200, find_settle=.15)
    state_file = os.path.join(tempfile.gettempdir(),
                              "fake-ifs-%d.state" % os.getpid())
    def lanes_now():
        return json.load(open(state_file))["tips"]
    def saved(log):
        """The save variables the module wrote (the last value of each)."""
        return dict(save_variable(e[1]) for e in log
                    if e[0] == "gcode" and e[1].startswith("SAVE_VARIABLE"))
    picked = {}
    def log_tips(mod):
        picked.clear()
        picked.update(result=mod.find_result, tips=lanes_now(),
                      find_open=mod.find_open, blocked=mod.tube_blocked)
    sv = SaveVariables()
    log, st, wire = run_case(None, ["--silk", "11", "--tips", "0,50,0,0"], [
        ("IFS_FIND_HEAD_SLOT", {})], find_opts,
        physics=["--sensor-dist", "30"], gears=40.,
        objects={"extruder": Extruder(0.), "save_variables": sv})
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    moves = [x for x in sent if x.split()[0] in ("F10", "F11", "F24", "F39")]
    tips = lanes_now()
    order = [e[1] for e in log if e[0] == "template"]
    ex = [m for e in log if e[0] == "gcode" for m in extruder_moves(e[1])]
    ok &= check("find: extruder alone first, 5 mm steps to 25 mm, no lane",
                ex[:5] == [-5.] * 5 and moves[0] == "F24 C1")
    ok &= check("find: slot 1 pulled 25 and fed back; slot 2 clears: found 2",
                ("ok", "IFS_FIND_HEAD_SLOT") in log
                and run_case.mod.head_found == 2 and st["channel"] == 0
                and st["find_result"] == "found" and st["head_found"] == 2
                and moves[:5] == ["F24 C1", "F11 C1 L25 S1200",
                                  "F10 C1 L25 S1200", "F24 C2",
                                  "F11 C2 L25 S1200"]
                and not any(" C4 " in x or " C3 " in x or x.endswith("C4")
                            for x in moves))
    ok &= check("find: slot 2 fed back to the sensor, then the normal unload",
                moves[5:] == ["F10 C2 L35 S1200", "F24 C2", "F11 C2 L25 S1200",
                              "F11 C2 L20 S1200", "F39 C2"]
                and any(e[0] == "info" and "slot 2 was in the toolhead" in e[1]
                        for e in log))
    ok &= check("find: lanes: slot 1 back where it was, slot 2 out, 4 untouched",
                abs(tips[0]) < 3. and tips[1] < 30. and tips[3] == 0.)
    ok &= check("find: cut first; after it the find is closed (saved)",
                order[:2] == ["before_gcode", "cut_gcode"]
                and order[-1] == "after_gcode"
                and "abort_gcode" not in order
                and run_case.mod.find_open is False
                and saved(log).get("ifs_find_open", "x") is None)
    ok &= check("find: no slot material: heats to find_temp 240, restores",
                ("gcode", "M104 S240") in log and ("gcode", "M109 S240") in log
                and ("gcode", "M104 S0") in log)
    # A slot with a material: its temperature counts (PETG 250 > 240)
    log, st, wire = run_case(None, ["--silk", "11", "--tips", "0,50,0,0"], [
        ("IFS_SET_MATERIAL", {"SLOT": 2, "TYPE": "PETG"}),
        ("IFS_FIND_HEAD_SLOT", {})], find_opts,
        physics=["--sensor-dist", "30"], gears=40.,
        objects={"extruder": Extruder(0.)})
    ok &= check("find: slot 2 is PETG, the others unknown: heats to 250",
                ("gcode", "M104 S250") in log
                and run_case.mod.head_found == 2)
    # Repeated finds (Retry): the strand in the head is slot 3's, which has
    # no spool at the IFS; slots 1, 2 and 4 are pulled and fed back each
    # time, so three finds leave them where they were
    log, st, wire = run_case(None, ["--silk", "11", "--tips", "0,0,50,0"], [
        ("IFS_FIND_HEAD_SLOT", {}), ("IFS_FIND_HEAD_SLOT", {}),
        ("IFS_FIND_HEAD_SLOT", {})], find_opts,
        physics=["--sensor-dist", "30"], gears=40.,
        objects={"extruder": Extruder(0.)})
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    pulls = [x for x in sent if x.startswith(("F11", "F10"))]
    err = [e for e in log if e[0] == "error" and e[1] == "IFS_FIND_HEAD_SLOT"]
    tips = lanes_now()
    ok &= check("find: none clears: each slot pulled and fed back, clear error",
                pulls[:6] == ["F11 C1 L25 S1200", "F10 C1 L25 S1200",
                              "F11 C2 L25 S1200", "F10 C2 L25 S1200",
                              "F11 C4 L25 S1200", "F10 C4 L25 S1200"]
                and len(err) == 3
                and "no slot cleared the toolhead sensor" in err[0][2]
                and "by hand" in err[0][2]
                and st["find_result"] == "none"
                and st["tube_blocked"] is False
                and run_case.mod.head_found == 0 and st["channel"] == 0)
    ok &= check("find: three finds leave slots 1, 2, 4 where they were",
                all(abs(tips[i]) < 3. for i in (0, 1, 3)))
    ok &= check("find: none clears: lane 4 released, abort_gcode each time",
                "F39 C4" in sent
                and len([e for e in log
                         if e[:2] == ("template", "abort_gcode")]) == 3)
    # Restart after a failed find: the IFS still has the last lane tried
    # selected and the head full; it must not be adopted as loaded
    sv = SaveVariables()
    def restart(mod):
        # What a Klipper restart reads back: variables.cfg
        sv.allVariables.update(saved(mod.gcode.log))
        mod.channel = 0
        mod._load_variables()
        mod.adopt_pending = True
        mod._query_status()
        mod._adopt_loaded()
    log, st, wire = run_case(None, ["--silk", "11", "--tips", "0,0,50,0"], [
        ("IFS_FIND_HEAD_SLOT", {}), restart], find_opts,
        physics=["--sensor-dist", "30"], gears=40.,
        objects={"extruder": Extruder(0.), "save_variables": sv})
    ok &= check("find failed, restart: nothing adopted (ifs_find_open kept)",
                st["channel"] == 0 and st["selected"] == 4
                and saved(log).get("ifs_find_open") is True
                and not any(e[0] == "info" and "recorded as loaded" in e[1]
                            for e in log))
    # 16e. The owner's stale record (2026-11-19): slot 2's strand in the
    # toolhead, the IFS pointing at lane 1 (a failed unload of slot 1 left
    # it there), Kiln knowing no slot. The startup check adopts slot 1, but
    # as a guess: loaded_source "adopted", saved before ifs_loaded, kept
    # over a restart. A print starting with slot 1 loads it again instead
    # of printing with what is there (IFS_SWAP to the same slot): its
    # unload pulls lane 1 the unload length, the toolhead stays full, so
    # nothing is recorded and the error says the slot was a guess.
    # IFS_FIND_HEAD_SLOT then finds slot 2.
    def snap(key):
        def take(mod):
            seen[key] = dict(mod.get_status(mod.reactor.monotonic()),
                             saved=saved(mod.gcode.log))
        return take
    seen = {}
    sv = SaveVariables()
    log, st, wire = run_case(None, ["--silk", "11", "--tips", "0,50,0,0"], [
        ("IFS_SELECT", {"CHANNEL": 1}), restart, snap("adopted"),
        restart, snap("again"), ("IFS_SWAP", {"CHANNEL": 1}),
        snap("swapped"), ("IFS_FIND_HEAD_SLOT", {})], find_opts,
        physics=["--sensor-dist", "30"], gears=40.,
        objects={"extruder": Extruder(0.), "save_variables": sv})
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    a, b, c = (seen.get(k, {}) for k in ("adopted", "again", "swapped"))
    err = [e for e in log if e[0] == "error" and e[1] == "IFS_SWAP"]
    names = [save_variable(e[1])[0] for e in log if e[0] == "gcode"
             and e[1].startswith("SAVE_VARIABLE VARIABLE=ifs_loaded")]
    ok &= check("adopt: lane 1 selected, head full: slot 1 kept as a guess",
                a.get("channel") == 1 and a.get("loaded_source") == "adopted"
                and a["saved"].get("ifs_loaded_source") == "adopted"
                and a["saved"].get("ifs_loaded") == 1
                and names[:2] == ["ifs_loaded_source", "ifs_loaded"]
                and any(e[0] == "info" and "a guess" in e[1] for e in log))
    ok &= check("adopt: still a guess after another restart",
                b.get("channel") == 1 and b.get("loaded_source") == "adopted")
    ok &= check("adopt: IFS_SWAP to the adopted slot loads it again (cut)",
                not any(e[0] == "info" and "already loaded" in e[1]
                        for e in log)
                and any(e[:2] == ("template", "cut_gcode") for e in log)
                and any(x.startswith("F11 C1 L25 ") for x in sent))
    ok &= check("adopt: wrong guess: unload leaves the head full, dropped",
                len(err) == 1
                and "filament still in the toolhead" in err[0][2]
                and "only a guess" in err[0][2]
                and "IFS_FIND_HEAD_SLOT" in err[0][2]
                and c.get("channel") == 0 and c.get("loaded_source") == ""
                and c["saved"].get("ifs_loaded") == 0
                and c.get("tube_blocked") is False)
    ok &= check("adopt: then IFS_FIND_HEAD_SLOT finds slot 2",
                ("ok", "IFS_FIND_HEAD_SLOT") in log
                and run_case.mod.head_found == 2 and st["channel"] == 0)
    # The wizard's path: IFS_FIND_HEAD_SLOT with slot 1 adopted runs the
    # find (lane 1 tried first) instead of answering "known"
    sv = SaveVariables()
    log, st, wire = run_case(None, ["--silk", "11", "--tips", "0,50,0,0"], [
        ("IFS_SELECT", {"CHANNEL": 1}), restart,
        ("IFS_FIND_HEAD_SLOT", {})], find_opts,
        physics=["--sensor-dist", "30"], gears=40.,
        objects={"extruder": Extruder(0.), "save_variables": sv})
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    pulls = [x for x in sent if x.startswith("F11")]
    ok &= check("adopt: IFS_FIND_HEAD_SLOT doesn't trust it: finds slot 2",
                ("ok", "IFS_FIND_HEAD_SLOT") in log
                and not any(e[0] == "info" and "(known)" in e[1] for e in log)
                and run_case.mod.head_found == 2 and st["channel"] == 0
                and st.get("loaded_source") == ""
                and pulls[:1] == ["F11 C1 L25 S1200"])
    # A right guess: slot 2 adopted, a swap to 4 unloads it (the toolhead
    # clears) and loads 4, Kiln's own from then on
    seen = {}
    sv = SaveVariables()
    log, st, wire = run_case(None, ["--silk", "11", "--tips", "0,50,0,0"], [
        ("IFS_SELECT", {"CHANNEL": 2}), restart, snap("adopted"),
        ("IFS_SWAP", {"CHANNEL": 4})],
        dict(find_opts, load_length=200, push_length=0),
        physics=["--sensor-dist", "30"], gears=40.,
        objects={"extruder": Extruder(0.), "save_variables": sv})
    a = seen.get("adopted", {})
    ok &= check("adopt: right guess (slot 2): swap to 4 works, Kiln's then",
                a.get("channel") == 2 and a.get("loaded_source") == "adopted"
                and ("ok", "IFS_SWAP") in log and st["channel"] == 4
                and st.get("loaded_source") == "kiln"
                and saved(log).get("ifs_loaded_source") is None
                and saved(log).get("ifs_loaded") == 4)
    # The user names it: trusted (user), saved, kept over a restart; a
    # swap to it is "already loaded". A channel saved before
    # ifs_loaded_source existed reads as Kiln's.
    sv = SaveVariables()
    log, st, wire = run_case(None, ["--silk", "11", "--tips", "0,50,0,0"], [
        ("IFS_SELECT", {"CHANNEL": 1}), restart,
        ("IFS_SET_CHANNEL", {"CHANNEL": 2}), restart,
        ("IFS_SWAP", {"CHANNEL": 2})], find_opts,
        physics=["--sensor-dist", "30"], gears=40.,
        objects={"extruder": Extruder(0.), "save_variables": sv})
    ok &= check("adopt: IFS_SET_CHANNEL names it: user, kept, trusted",
                st["channel"] == 2 and st.get("loaded_source") == "user"
                and saved(log).get("ifs_loaded_source") == "user"
                and any(e[0] == "info" and "already loaded" in e[1]
                        for e in log))
    log, st, wire = run_case(None, [], [], objects={
        "save_variables": SaveVariables({"ifs_loaded": 3})})
    ok &= check("ifs_loaded saved without a source: Kiln's (as before)",
                st["channel"] == 3 and st.get("loaded_source") == "kiln")
    # The other geometry: the sensor (35) between the gears (25) and the
    # cutter (50). The extruder alone clears it, so no lane pull can tell
    # the slot: the strand goes back, the user names the slot. Retry gives
    # the same, nothing moves a lane; then IFS_SET_CHANNEL and IFS_UNLOAD
    # (the stock unload: extruder and lane together) take it out.
    sv = SaveVariables()
    log, st, wire = run_case(None, ["--silk", "11", "--tips", "0,50,0,0"], [
        ("IFS_FIND_HEAD_SLOT", {}), ("IFS_FIND_HEAD_SLOT", {}),
        lambda mod: log_tips(mod),
        ("IFS_SET_CHANNEL", {"CHANNEL": 2}), ("IFS_UNLOAD", {})], find_opts,
        physics=["--sensor-dist", "35"], gears=25.,
        objects={"extruder": Extruder(0.), "save_variables": sv})
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    err = [e for e in log if e[0] == "error" and e[1] == "IFS_FIND_HEAD_SLOT"]
    ok &= check("find, sensor below the gears: 'name the slot', twice",
                len(err) == 2 and all("name the slot" in e[2] for e in err)
                and picked.get("result") == "pick"
                and picked.get("tips", [0, 0])[1] >= 35.
                and picked.get("find_open") is True)
    ok &= check("find, sensor below the gears: no lane moved before the name",
                "F24 C2" in sent
                and not any(x.startswith(("F10", "F11", "F24"))
                            for x in sent[:sent.index("F24 C2")]))
    ok &= check("find, sensor below the gears: named, then unloaded",
                ("ok", "IFS_UNLOAD") in log and st["channel"] == 0
                and lanes_now()[1] < 35. and st["find_result"] == "pick"
                and saved(log).get("ifs_find_open", "x") is None)
    # The strand doesn't come back to the sensor (the gears end right at
    # it): it sits in the tube above it. Loads are refused until the slot
    # is named; SLOT=2 pulls lane 2 back, then loads work again.
    sv = SaveVariables()
    log, st, wire = run_case(None, ["--silk", "11", "--tips", "0,50,0,0"], [
        ("IFS_FIND_HEAD_SLOT", {}), ("IFS_LOAD", {"SLOT": 1}),
        ("IFS_TUNE", {}), ("IFS_FIND_HEAD_SLOT", {}),
        lambda mod: log_tips(mod),
        ("IFS_FIND_HEAD_SLOT", {"SLOT": 2})], find_opts,
        physics=["--sensor-dist", "35"], gears=33.,
        objects={"extruder": Extruder(0.), "save_variables": sv})
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    errs = [e for e in log if e[0] == "error"]
    ok &= check("find, strand left in the tube: blocked, loads refused",
                len(errs) == 4 and "sits in the tube" in errs[0][2]
                and errs[1][1] == "IFS_LOAD" and "unknown slot" in errs[1][2]
                and errs[2][1] == "IFS_TUNE" and errs[3][1] ==
                "IFS_FIND_HEAD_SLOT" and "give SLOT=n" in errs[3][2]
                and picked.get("blocked") is True
                and not any(x.startswith("F10") for x in sent))
    ok &= check("find SLOT=2: lane 2 pulled back 45 mm, the block cleared",
                ("ok", "IFS_FIND_HEAD_SLOT") in log
                and "F11 C2 L45 S1200" in sent and lanes_now()[1] < 0.
                and st["tube_blocked"] is False
                and saved(log).get("ifs_tube_blocked", "x") is None)
    # The block holds until the slot is named or the strand is said to be
    # out: IFS_UNLOAD (the screen's Unload sends the IFS's selected lane,
    # a guess) and IFS_SET_CHANNEL CHANNEL=n are refused and move nothing;
    # a load would otherwise jam at the merge (no stall detection on
    # Klipper firmware). IFS_SET_CHANNEL CHANNEL=0 (pulled out by hand)
    # lifts it.
    sv = SaveVariables()
    held = {}
    def hold(mod):
        held.update(blocked=mod.tube_blocked, channel=mod.channel,
                    tips=lanes_now())
    log, st, wire = run_case(None, ["--silk", "11", "--tips", "0,50,0,0"], [
        ("IFS_FIND_HEAD_SLOT", {}), lambda mod: log_tips(mod),
        ("IFS_UNLOAD", {"SLOT": 2}), ("IFS_UNLOAD", {}), ("IFS_SET_CHANNEL", {"CHANNEL": 2}),
        ("IFS_LOAD", {"SLOT": 1}), hold,
        ("IFS_SET_CHANNEL", {"CHANNEL": 0})], find_opts,
        physics=["--sensor-dist", "35", "--merge", "10"], gears=33.,
        objects={"extruder": Extruder(0.), "save_variables": sv})
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    errs = [e for e in log if e[0] == "error"]
    ok &= check("tube: IFS_UNLOAD / SET_CHANNEL n / LOAD refused, block kept",
                [e[1] for e in errs] == ["IFS_FIND_HEAD_SLOT", "IFS_UNLOAD",
                                         "IFS_UNLOAD", "IFS_SET_CHANNEL",
                                         "IFS_LOAD"]
                and all("unknown slot sits in the tube" in e[2]
                        for e in errs[1:])
                and held.get("blocked") is True and held.get("channel") == 0
                and held.get("tips") == picked.get("tips")
                and not any(x.startswith(("F10", "F11")) for x in sent))
    ok &= check("tube: IFS_SET_CHANNEL CHANNEL=0 (pulled out) lifts the block",
                ("ok", "IFS_SET_CHANNEL") in log and st["tube_blocked"] is False
                and saved(log).get("ifs_tube_blocked", "x") is None)
    # A find that fails or is stopped after the strand left the sensor
    # leaves it in the tube above it: the tube is blocked as for "tube",
    # the slot named when known. Stopped as slot 2 (the right one) is fed
    # back to the sensor:
    def stop_feed_back(mod):
        orig = mod._feed_until_head
        def wrapped(chan, length, speed, what):
            if "find" in what:
                mod.stop_requested = True     # the wizard's abort
                mod._check_stop(what)
            return orig(chan, length, speed, what)
        mod._feed_until_head = wrapped
    sv = SaveVariables()
    log, st, wire = run_case(None, ["--silk", "11", "--tips", "0,50,0,0"], [
        stop_feed_back, ("IFS_FIND_HEAD_SLOT", {}), lambda mod: log_tips(mod),
        ("IFS_LOAD", {"SLOT": 1}), ("IFS_FIND_HEAD_SLOT", {"SLOT": 2})],
        find_opts, physics=["--sensor-dist", "30", "--merge", "10"], gears=40.,
        objects={"extruder": Extruder(0.), "save_variables": sv})
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    errs = [e for e in log if e[0] == "error"]
    ok &= check("find stopped in slot 2's feed-back: tube blocked, slot named",
                len(errs) == 2 and "stopped by IFS_STOP" in errs[0][2]
                and "slot 2's strand sits in the tube" in errs[0][2]
                and "IFS_FIND_HEAD_SLOT SLOT=2" in errs[0][2]
                and picked.get("blocked") is True
                and picked.get("result") == "tube"
                and errs[1][1] == "IFS_LOAD"
                and "slot 2's filament sits in the tube" in errs[1][2]
                and not any(x.startswith("F10 C1 L1000") for x in sent))
    ok &= check("find stopped, then SLOT=2: pulled back, block lifted",
                ("ok", "IFS_FIND_HEAD_SLOT") in log
                and "F11 C2 L45 S1200" in sent
                and st["tube_blocked"] is False and st["find_result"] == "found"
                and saved(log).get("ifs_tube_blocked", "x") is None)
    # Slot 2 cleared the sensor but doesn't bring filament back to it
    def no_feed_back(mod):
        mod._feed_until_head = lambda chan, length, speed, what: False
    log, st, wire = run_case(None, ["--silk", "11", "--tips", "0,50,0,0"], [
        no_feed_back, ("IFS_FIND_HEAD_SLOT", {})], find_opts,
        physics=["--sensor-dist", "30"], gears=40.,
        objects={"extruder": Extruder(0.), "save_variables": SaveVariables()})
    errs = [e for e in log if e[0] == "error"]
    ok &= check("find: slot 2 doesn't come back: tube blocked, slot 2 named",
                len(errs) == 1 and "does not bring filament back" in errs[0][2]
                and "slot 2's strand sits in the tube" in errs[0][2]
                and st["tube_blocked"] is True and st["find_result"] == "tube")
    # Phase 1: the extruder alone cleared the sensor, then its feed-back
    # fails (a cold extrude: the wizard's abort held the heater off)
    def cold_feed_back(mod):
        inner = mod.gcode.handler
        def handler(script):
            if "G1 E" in script and "G1 E-" not in script:
                raise CommandError("Extrude below minimum temp")
            if inner is not None:
                inner(script)
        mod.gcode.handler = handler
    log, st, wire = run_case(None, ["--silk", "11", "--tips", "0,50,0,0"], [
        cold_feed_back, ("IFS_FIND_HEAD_SLOT", {})], find_opts,
        physics=["--sensor-dist", "35"], gears=25.,
        objects={"extruder": Extruder(0.), "save_variables": SaveVariables()})
    errs = [e for e in log if e[0] == "error"]
    ok &= check("find: phase 1 feed-back fails: tube blocked, slot unknown",
                len(errs) == 1 and "minimum temp" in errs[0][2]
                and "slot unknown" in errs[0][2]
                and st["tube_blocked"] is True and st["find_result"] == "tube")
    # An abort while the slots are queried (before the find's own run):
    # it still counts, the find stops before the cut
    def stop_in_query(mod):
        orig = mod._find_candidates
        def wrapped():
            r = orig()
            mod.stop_requested = True
            return r
        mod._find_candidates = wrapped
    log, st, wire = run_case(None, ["--silk", "11", "--tips", "0,50,0,0"], [
        stop_in_query, ("IFS_FIND_HEAD_SLOT", {})], find_opts,
        physics=["--sensor-dist", "30"], gears=40.,
        objects={"extruder": Extruder(0.)})
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    order = [e[1] for e in log if e[0] == "template"]
    ok &= check("find: abort during the slot query: stopped before the cut",
                any(e[0] == "error" and "stopped by IFS_STOP" in e[2]
                    for e in log)
                and "cut_gcode" not in order
                and not any(x.startswith(("F10", "F11")) for x in sent)
                and st["find_result"] == "error"
                and st["tube_blocked"] is False)
    # No stale result: a later find reads its own; a find that finds the
    # toolhead empty (pulled out by hand after "none") closes the open find
    def hand_pulled(mod):
        mod.head_state = lambda: False
    sv = SaveVariables()
    log, st, wire = run_case(None, ["--silk", "11", "--tips", "0,0,50,0"], [
        ("IFS_FIND_HEAD_SLOT", {}), lambda mod: log_tips(mod), hand_pulled,
        ("IFS_FIND_HEAD_SLOT", {})], find_opts,
        physics=["--sensor-dist", "30"], gears=40.,
        objects={"extruder": Extruder(0.), "save_variables": sv})
    ok &= check("find: none, pulled out by hand, find again: empty, closed",
                picked.get("result") == "none" and picked.get("find_open")
                and picked.get("blocked") is False
                and any(e[0] == "info" and "toolhead is empty" in e[1]
                        for e in log)
                and st["find_result"] == "" and run_case.mod.find_open is False
                and saved(log).get("ifs_find_open", "x") is None)
    # An unload (IFS_UNLOAD, a swap's first half) that fails or is stopped
    # after the strand left the toolhead sensor: the strand may still sit
    # in the tube, so nothing is recorded as loaded and the tube is
    # blocked, naming the slot (the next swap would see an empty toolhead,
    # skip the unload and feed into it). Stopped in the tube pull-back:
    def stop_in_tube_pull(mod):
        orig = mod._unload_start
        calls = []
        def wrapped(chan, length, speed, *a, **kw):
            calls.append(length)
            if len(calls) == 2:       # the pull-back after the sensor cleared
                mod.stop_requested = True
                mod._check_stop("unload channel %d" % (chan,))
            return orig(chan, length, speed, *a, **kw)
        mod._unload_start = wrapped
    sv = SaveVariables()
    log, st, wire = run_case(None, ["--silk", "11", "--tips", "50,0,0,0"], [
        ("IFS_SET_CHANNEL", {"CHANNEL": 1}), stop_in_tube_pull,
        ("IFS_UNLOAD", {}), lambda mod: log_tips(mod),
        ("IFS_LOAD", {"SLOT": 2}), ("IFS_FIND_HEAD_SLOT", {}),
        ("IFS_FIND_HEAD_SLOT", {"SLOT": 1})], find_opts,
        physics=["--sensor-dist", "30"],
        objects={"extruder": Extruder(0.), "save_variables": sv})
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    errs = [e for e in log if e[0] == "error"]
    ok &= check("unload stopped in the tube pull: blocked, slot 1 named",
                len(errs) == 3 and errs[0][1] == "IFS_UNLOAD"
                and "stopped by IFS_STOP" in errs[0][2]
                and "slot 1's strand may still sit in the tube" in errs[0][2]
                and "IFS_FIND_HEAD_SLOT SLOT=1" in errs[0][2]
                and picked.get("blocked") is True
                and errs[1][1] == "IFS_LOAD"
                and "slot 1's filament sits in the tube" in errs[1][2]
                and errs[2][1] == "IFS_FIND_HEAD_SLOT"
                and "give SLOT=1" in errs[2][2]
                and not any(x.startswith("F10 C2") for x in sent))
    ok &= check("unload stopped, then SLOT=1: pulled back, block lifted",
                ("ok", "IFS_FIND_HEAD_SLOT") in log
                and "F11 C1 L45 S1200" in sent
                and st["tube_blocked"] is False and st["channel"] == 0
                and saved(log).get("ifs_tube_blocked", "x") is None
                and saved(log).get("ifs_loaded") == 0)
    # Stopped before the sensor cleared: the toolhead still full, slot 1
    # stays recorded as before, nothing blocked
    def stop_in_retract(mod):
        def wrapped(chan, length, speed, what, **kw):
            mod.stop_requested = True
            mod._check_stop(what)
        mod._retract_until_clear = wrapped
    log, st, wire = run_case(None, ["--silk", "11", "--tips", "50,0,0,0"], [
        ("IFS_SET_CHANNEL", {"CHANNEL": 1}), stop_in_retract,
        ("IFS_UNLOAD", {})], find_opts, physics=["--sensor-dist", "30"],
        objects={"extruder": Extruder(0.), "save_variables": SaveVariables()})
    errs = [e for e in log if e[0] == "error"]
    ok &= check("unload stopped, toolhead still full: slot 1 kept, no block",
                len(errs) == 1 and "stopped by IFS_STOP" in errs[0][2]
                and "tube" not in errs[0][2]
                and st["channel"] == 1 and st["tube_blocked"] is False)
    # A swap from 1 to 2 whose unload of 1 is stopped in the tube pull:
    # slot 2 isn't loaded into slot 1's strand; the tube is blocked
    log, st, wire = run_case(None, ["--silk", "11", "--tips", "50,0,0,0"], [
        ("IFS_SET_CHANNEL", {"CHANNEL": 1}), stop_in_tube_pull,
        ("IFS_SWAP", {"CHANNEL": 2}), ("IFS_SWAP", {"CHANNEL": 2})],
        find_opts, physics=["--sensor-dist", "30"],
        objects={"extruder": Extruder(0.), "save_variables": SaveVariables()})
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    errs = [e for e in log if e[0] == "error"]
    ok &= check("swap 1->2, unload stopped in the tube: blocked, 2 not loaded",
                len(errs) == 2 and "slot 1's strand may still sit" in errs[0][2]
                and "slot 1's filament sits in the tube" in errs[1][2]
                and st["channel"] == 0 and st["tube_blocked"] is True
                and not any(x.startswith("F10 C2") for x in sent))
    # Known slot, empty head, no head sensor, no reading yet
    log, st, wire = run_case(None, [], [
        ("IFS_SET_CHANNEL", {"CHANNEL": 3}), ("IFS_FIND_HEAD_SLOT", {})],
        {"head_sensor": "temperature_sensor filamentValue"}, head_after=0)
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    ok &= check("find: slot known: reported, nothing moves",
                run_case.mod.head_found == 3
                and not any(x.split()[0] in ("F10", "F11", "F24") for x in sent)
                and any(e[0] == "info" and "slot 3 is in the toolhead" in e[1]
                        for e in log))
    log, st, wire = run_case(None, [], [("IFS_FIND_HEAD_SLOT", {})],
                             {"head_sensor": "temperature_sensor filamentValue"})
    log2, st2, wire2 = run_case(None, [], [("IFS_FIND_HEAD_SLOT", {})])
    def no_reading(mod):
        mod.printer.objects["query_adc"].adc[
            "temperature_sensor filamentValue"].get_last_value = \
            lambda: (0., 0.)
    log3, st3, wire3 = run_case(None, [], [no_reading,
                                           ("IFS_FIND_HEAD_SLOT", {})],
                                {"head_sensor":
                                 "temperature_sensor filamentValue"})
    ok &= check("find: empty -> says so; no sensor / no reading -> refused",
                any(e[0] == "info" and "toolhead is empty" in e[1]
                    for e in log)
                and any(e[0] == "error" and "needs the toolhead sensor" in e[2]
                        for e in log2)
                and any(e[0] == "error" and "no reading yet" in e[2]
                        for e in log3))
    # Abort while the nozzle heats (the wizard holds the heater off, so
    # M109 returns at once): no cut, no lane moves; the runout sensor and
    # G-code state come back (abort_gcode), the old target too
    def stop_on_heat(mod):
        inner = mod.gcode.handler
        def handler(script):
            if script.startswith("M109"):
                mod.stop_requested = True
            if inner is not None:
                inner(script)
        mod.gcode.handler = handler
    log, st, wire = run_case(None, ["--silk", "11", "--tips", "0,50,0,0"], [
        stop_on_heat, ("IFS_FIND_HEAD_SLOT", {})], find_opts,
        physics=["--sensor-dist", "30"], gears=40.,
        objects={"extruder": Extruder(0.)})
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    order = [e[1] for e in log if e[0] == "template"]
    ok &= check("find: stop during heating: no cut, abort_gcode, heat back",
                any(e[0] == "error" and "stopped by IFS_STOP" in e[2]
                    for e in log)
                and "cut_gcode" not in order and "abort_gcode" in order
                and not any(x.startswith(("F10", "F11")) for x in sent)
                and log.index(("gcode", "M104 S0")) > log.index(
                    ("gcode", "M109 S240"))
                and run_case.mod.swap_open is None
                and st["find_result"] == "error"
                and st["tube_blocked"] is False)
    # A G-code error inside (a cold extrude refused): the same clean-up
    def cold(mod):
        inner = mod.gcode.handler
        def handler(script):
            if "G1 E-" in script:
                raise CommandError("Extrude below minimum temp")
            if inner is not None:
                inner(script)
        mod.gcode.handler = handler
    log, st, wire = run_case(None, ["--silk", "11", "--tips", "0,50,0,0"], [
        cold, ("IFS_FIND_HEAD_SLOT", {})], find_opts,
        physics=["--sensor-dist", "30"], gears=40.,
        objects={"extruder": Extruder(0.)})
    order = [e[1] for e in log if e[0] == "template"]
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    ok &= check("find: G-code error inside: abort_gcode, F15, heat back",
                any(e[0] == "error" and "minimum temp" in e[2] for e in log)
                and "abort_gcode" in order and "F15" in sent
                and ("gcode", "M104 S0") in log
                and run_case.mod.swap_open is None)
    # IFS_UNLOAD has the same holes: a stop during its heat wait, and a
    # G-code error in the cut
    log, st, wire = run_case(None, [], [
        stop_on_heat, ("IFS_SET_CHANNEL", {"CHANNEL": 1}),
        ("IFS_UNLOAD", {})], {"head_sensor":
                              "temperature_sensor filamentValue"},
        head_after=0, objects={"extruder": Extruder(0.)})
    order = [e[1] for e in log if e[0] == "template"]
    ok &= check("IFS_UNLOAD: stop during heating: no cut, abort_gcode",
                any(e[0] == "error" and "stopped by IFS_STOP" in e[2]
                    for e in log)
                and "cut_gcode" not in order and "abort_gcode" in order
                and st["channel"] == 1 and run_case.mod.swap_open is None)

    # 17. Sensor-checked purge: one round, 5 mm steps checked against the
    # head sensor, then the finish flush, scaled for a 0.6 nozzle.
    log, st, wire = run_case(None, [], [("IFS_SWAP", {"CHANNEL": 2})],
                             {"head_sensor": "temperature_sensor filamentValue",
                              "sensor_purge": True},
                             head_after=[.5, .5, .9],
                             objects={"configfile": ConfigFile(.6)})
    steps = [e[1] for e in log if e[0] == "gcode"
             and e[1].startswith("M83\nG1 E") and "F300" in e[1]]
    purge = [e[2] for e in log if e[:2] == ("template", "purge_gcode")]
    ok &= check("sensor purge: 1 round, 22.5 mm in steps, FLUSH 22.5",
                ("ok", "IFS_SWAP") in log and len(purge) == 1
                and purge[0].get("FLUSH") == 22.5
                and steps[1:] == ["M83\nG1 E5 F300"] * 4 + ["M83\nG1 E2.5 F300"])
    log, st, wire = run_case(None, [], [("IFS_SWAP", {"CHANNEL": 2})],
                             {"head_sensor": "temperature_sensor filamentValue",
                              "sensor_purge": True},
                             head_after=[.5, .5, .9, .9, .5])
    errs = [e for e in log if e[:2] == ("error", "IFS_SWAP")]
    ok &= check("sensor purge: filament lost -> swap error, no flush",
                errs and "no filament at the toolhead sensor" in errs[0][2]
                and not any(e[:2] == ("template", "purge_gcode")
                            for e in log))

    # 18. Purge mode (nopoop plugin: purge_mode_variable). In a print with
    # use_trash_on_print 0 (prime tower) or 2 (slicer flush) a swap cuts,
    # unloads and loads as usual, then only primes: prime_length on the IFS
    # and extruder together, release, prime_gcode, F23; no purge rounds.
    nopoop = {"purge_mode_variable": "use_trash_on_print"}
    def mode_case(mode, state="printing", opts=nopoop, params=None):
        objs = {"print_stats": PrintStats(state)}
        if mode is not None:
            objs["save_variables"] = SaveVariables({"use_trash_on_print": mode})
        p = {"CHANNEL": 3}
        p.update(params or {})
        return run_case(None, [], [("IFS_SET_CHANNEL", {"CHANNEL": 1}),
                                   ("IFS_SWAP", p)], opts, objects=objs)
    for mode in (0, 2):
        log, st, wire = mode_case(mode)
        sent = [w[3:] for w in wire if w.startswith("-> ")]
        order = [e[1] for e in log if e[0] == "template"]
        moves = [s for s in sent if s.split()[0] in ("F10", "F11", "F24",
                                                       "F39", "F23")]
        ok &= check("mode %d in a print: cut, unload, load, prime only" % mode,
                    ("ok", "IFS_SWAP") in log
                    and order == ["before_gcode", "cut_gcode", "unload_gcode",
                                  "purge_start_gcode", "prime_gcode",
                                  "after_gcode"]
                    and moves == ["F24 C1", "F11 C1 L60 S600",
                                  "F11 C1 L70 S1200", "F24 C3",
                                  "F10 C3 L1000 S1200", "F10 C3 L12 S300",
                                  "F39 C3", "F23 C3"]
                    and st["channel"] == 3)
        ok &= check("mode %d: extruder primes 12 mm with the IFS, no flush"
                    % mode,
                    [e[1] for e in log if e[0] == "gcode"
                     and e[1].startswith("M83\nG1 E")] == ["M83\nG1 E12 F300"])
    log, st, wire = mode_case(1)
    order = [e[1] for e in log if e[0] == "template"]
    ok &= check("mode 1 in a print: purge rounds as before",
                "purge_gcode" in order and "prime_gcode" not in order)
    log, st, wire = mode_case(0, state="standby")
    order = [e[1] for e in log if e[0] == "template"]
    ok &= check("mode 0 outside a print: purges (idle swaps always do)",
                "purge_gcode" in order and "prime_gcode" not in order)
    log, st, wire = mode_case(0, opts={})
    order = [e[1] for e in log if e[0] == "template"]
    ok &= check("no purge_mode_variable: the variable is ignored",
                "purge_gcode" in order and "prime_gcode" not in order)
    log, st, wire = mode_case(None)
    order = [e[1] for e in log if e[0] == "template"]
    ok &= check("variable not set: purges",
                "purge_gcode" in order and "prime_gcode" not in order)
    log, st, wire = mode_case(0, params={"PURGE": 1})
    order = [e[1] for e in log if e[0] == "template"]
    ok &= check("PURGE=1 wins over the variable",
                "purge_gcode" in order and "prime_gcode" not in order)
    log, st, wire = mode_case(None, state="standby", opts={},
                              params={"PURGE": 0})
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    order = [e[1] for e in log if e[0] == "template"]
    ok &= check("PURGE=0 outside a print: prime only",
                "prime_gcode" in order and "purge_gcode" not in order
                and "F10 C3 L12 S300" in sent)
    log, st, wire = mode_case(0, opts=dict(nopoop, prime_length=20))
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    ok &= check("prime_length sets the prime feed",
                "F10 C3 L20 S300" in sent
                and ("gcode", "M83\nG1 E20 F300") in log)

    # 18a. prime_at_print (nopoop plugin, zMod's mode 0 from layer 2 on):
    # cut_gcode AT_PRINT=1 goes back to the print (the prime tower), the
    # unload, load and prime happen there, prime_at_print_gcode flattens
    # the bead; no purge_start_gcode (the box). Everything else: the box.
    part = [{"name": "PART", "polygon": [[80, 80], [120, 80], [120, 120],
                                         [80, 120]]}]
    def atp_case(mode=0, layer=3, pos=(170., 170.), objects=part,
                 current=None, opts=None, start=1, params=None):
        objs = {"print_stats": PrintStats("printing", layer),
                "gcode_move": GCodeMove(*pos)}
        if mode is not None:
            objs["save_variables"] = SaveVariables({"use_trash_on_print": mode})
        if objects is not None:
            objs["exclude_object"] = ExcludeObject(objects, current)
        o = dict(nopoop, prime_at_print=True)
        o.update(opts or {})
        p = {"CHANNEL": 3}
        p.update(params or {})
        log, st, wire = run_case(None, [], [("IFS_SET_CHANNEL",
                                             {"CHANNEL": start}),
                                            ("IFS_SWAP", p)], o, objects=objs)
        tmpl = [e for e in log if e[0] == "template"]
        sent = [w[3:] for w in wire if w.startswith("-> ")]
        return log, [e[1] for e in tmpl], dict((e[1], e[2]) for e in tmpl), \
            sent, st
    box = ["before_gcode", "cut_gcode", "unload_gcode", "purge_start_gcode",
           "prime_gcode", "after_gcode"]
    log, order, tp, sent, st = atp_case()
    ok &= check("prime_at_print, mode 0, layer 3: cut, back to the print, "
                "unload, load, prime there, flatten",
                ("ok", "IFS_SWAP") in log
                and order == ["before_gcode", "cut_gcode", "unload_gcode",
                              "prime_at_print_gcode", "after_gcode"]
                and tp["cut_gcode"].get("AT_PRINT") == 1
                and "F10 C3 L12 S300" in sent
                and [e[1] for e in log if e[0] == "gcode"
                     and e[1].startswith("M83\nG1 E")] == ["M83\nG1 E12 F300"]
                and st["channel"] == 3)
    log, order, tp, sent, st = atp_case(layer=2)
    ok &= check("prime_at_print: layer 2 primes at the print",
                "prime_at_print_gcode" in order and "purge_start_gcode"
                not in order)
    for label, kw in (
            ("layer 1", {"layer": 1}),
            ("no layer info", {"layer": None}),
            ("mode 2", {"mode": 2}),
            ("option off", {"opts": {"prime_at_print": False}}),
            ("print position at an object (margin)",
             {"pos": (123., 100.)}),
            ("inside an object (current_object)",
             {"current": "PART"}),
            ("no object labels", {"objects": None}),
            ("labels without objects", {"objects": []}),
            ("an object without an outline",
             {"objects": [{"name": "PART", "center": [100, 100]}]}),
            ("nothing loaded (no cut)", {"start": 0})):
        log, order, tp, sent, st = atp_case(**kw)
        ok &= check("prime_at_print, %s: at the box as before" % (label,),
                    ("ok", "IFS_SWAP") in log
                    and order == (box if kw.get("start", 1) else
                                  ["before_gcode", "purge_start_gcode",
                                   "prime_gcode", "after_gcode"])
                    and "AT_PRINT" not in tp.get("cut_gcode", {}))
    log, order, tp, sent, st = atp_case(mode=1)
    ok &= check("prime_at_print, mode 1: purge rounds at the box",
                "purge_gcode" in order and "prime_at_print_gcode" not in order
                and "AT_PRINT" not in tp["cut_gcode"])
    log, order, tp, sent, st = atp_case(params={"PURGE": 1})
    ok &= check("prime_at_print, PURGE=1: purge rounds at the box",
                "purge_gcode" in order and "AT_PRINT" not in tp["cut_gcode"])
    log, order, tp, sent, st = atp_case(pos=(127., 100.))
    ok &= check("prime_at_print: 7 mm from an object primes at the print",
                "prime_at_print_gcode" in order)

    # 18b. With the slicer's prime tower on (mode 0), the first tool load of
    # a print only primes: the bed purge does the purge. With the trash
    # (mode 1) and the slicer's flush at the box (mode 2: no prime tower,
    # no flush before the first tool; goldfinv's Discord report) it purges
    # in full at the box. A resume is not a new print; a first tool already
    # in the nozzle clears the flag.
    def first_case(steps, mode=0):
        objs = {"print_stats": PrintStats("printing"),
                "save_variables": SaveVariables({"use_trash_on_print": mode})}
        log, st, wire = run_case(None, [], [("IFS_SET_CHANNEL", {"CHANNEL": 1})]
                                 + steps, nopoop, objects=objs)
        return [e[1] for e in log if e[0] == "template"
                and e[1] in ("purge_gcode", "prime_gcode")], log
    new_print = lambda m: m._note_print_state("printing")
    seq, log = first_case([new_print, ("IFS_SWAP", {"CHANNEL": 3}),
                           ("IFS_SWAP", {"CHANNEL": 2})])
    ok &= check("new print, mode 0: first swap only primes (no box purge)",
                "purge_gcode" not in seq and seq.count("prime_gcode") == 2)
    seq, log = first_case([new_print, ("IFS_SWAP", {"CHANNEL": 3})], mode=1)
    ok &= check("new print, mode 1 (trash): first swap purges at the box",
                seq[:1] == ["purge_gcode"])
    seq, log = first_case([new_print, ("IFS_SWAP", {"CHANNEL": 3}),
                           ("IFS_SWAP", {"CHANNEL": 2})], mode=2)
    ok &= check("new print, mode 2: first swap purges at the box, the next "
                "only primes",
                ("ok", "IFS_SWAP") in log and "purge_gcode" in seq
                and seq[-1] == "prime_gcode"
                and seq.index("prime_gcode") > seq.index("purge_gcode")
                and seq.count("prime_gcode") == 1)
    seq, log = first_case([new_print, ("IFS_SWAP", {"CHANNEL": 3})], mode="2")
    ok &= check("new print, mode \"2\" (text): first swap purges too",
                "purge_gcode" in seq and "prime_gcode" not in seq)
    seq, log = first_case([new_print, ("IFS_SWAP", {"CHANNEL": 1}),
                           ("IFS_SWAP", {"CHANNEL": 3})], mode=2)
    ok &= check("new print, mode 2, first tool already loaded: next swap "
                "primes", seq == ["prime_gcode"])
    seq, log = first_case([new_print, ("IFS_SWAP", {"CHANNEL": 3,
                                                    "PURGE": "0"})])
    ok &= check("new print: PURGE=0 on the first swap still purges",
                "purge_gcode" in seq and "prime_gcode" not in seq)
    seq, log = first_case([new_print, ("IFS_SWAP", {"CHANNEL": 1}),
                           ("IFS_SWAP", {"CHANNEL": 3})])
    ok &= check("new print, first tool already loaded: next swap primes",
                seq == ["prime_gcode"])
    seq, log = first_case([lambda m: m._note_print_state("paused"),
                           new_print, ("IFS_SWAP", {"CHANNEL": 3})])
    ok &= check("resume from pause is not a new print: primes",
                seq == ["prime_gcode"])

    # 18b2. The first load of a print is over once the print is under way
    # (goldfinv's rc1 report: PRINT_START had skipped the swap, AFC took the
    # file's own T0, and the first real change purged in full on top of the
    # slicer's flush): PRINT_START says so for a colour already loaded
    # (_IFS_FIRST_LOADED), a swap from layer 1 on is none, and any swap ends
    # it. modes 0, 1, 2; no layer info, layer 0, 1, 3.
    def load_case(mode, layer, before=(), params=None, source="kiln"):
        ps = PrintStats("printing", layer)
        def state(name):
            return lambda m: setattr(ps, "state", name)
        steps = [state(e) if isinstance(e, str) else e for e in before]
        log, st, wire = run_case(
            None, [], [lambda m: m._set_channel(1, source), new_print]
            + steps + [lambda m: m.printer.log.append(("mark",)),
                       ("IFS_SWAP", dict({"CHANNEL": 3}, **(params or {})))],
            nopoop, objects={"print_stats": ps, "save_variables":
                             SaveVariables({"use_trash_on_print": mode})})
        log = log[log.index(("mark",)):]
        return ([e[1] for e in log if e[0] == "template"
                 and e[1] in ("purge_gcode", "prime_gcode")][:1],
                ("ok", "IFS_SWAP") in log)
    PURGE, PRIME = (["purge_gcode"], True), (["prime_gcode"], True)
    loaded = ("_IFS_FIRST_LOADED", {"CHANNEL": 1})
    for mode in (0, 1, 2):
        change = PURGE if mode == 1 else PRIME
        for layer in (None, 0, 1, 3):
            real = layer is None or layer < 1
            ok &= check("mode %d, layer %s: swap with no load seen before "
                        "%s" % (mode, layer, "is the first load" if real
                                else "is a colour change"),
                        load_case(mode, layer) == (
                            PURGE if real and mode else change))
            ok &= check("mode %d, layer %s: after PRINT_START found the "
                        "colour loaded, a colour change" % (mode, layer),
                        load_case(mode, layer, [loaded]) == change)
        ok &= check("mode %d: PURGE=0 / PURGE=1 on a first load purge, from "
                    "layer 1 as asked" % (mode,),
                    load_case(mode, None, params={"PURGE": 0}) == PURGE
                    and load_case(mode, None, params={"PURGE": 1}) == PURGE
                    and load_case(mode, 1, params={"PURGE": 0}) == PRIME
                    and load_case(mode, 1, params={"PURGE": 1}) == PURGE)
        ok &= check("mode %d: a swap in a pause ends the first load too"
                    % (mode,),
                    load_case(mode, None, [
                        "paused", ("IFS_SWAP", {"CHANNEL": 2}), "printing"])
                    == change)
        # RESUME_INTERRUPTED: a new print to Klipper, the slot named, no
        # PRINT_START and no layer total yet: as rc1
        ok &= check("mode %d: first swap after a power-loss resume as "
                    "before" % (mode,),
                    load_case(mode, None, [("IFS_SET_CHANNEL",
                                            {"CHANNEL": 1})])
                    == (PURGE if mode else PRIME))
    ok &= check("_IFS_FIRST_LOADED for another slot, none, or a guessed one: "
                "the first load stays",
                load_case(2, None, [("_IFS_FIRST_LOADED", {"CHANNEL": 2})])
                == PURGE
                and load_case(2, None, [("_IFS_FIRST_LOADED", {})]) == PURGE
                and load_case(2, None, [loaded], source="adopted") == PURGE)
    log, st, wire = run_case(None, [], [
        lambda m: m._set_channel(1, "kiln"), new_print,
        lambda m: setattr(m, "tube_blocked", True),
        lambda m: m.printer.log.append(("mark",)), loaded], nopoop,
        objects={"print_stats": PrintStats("printing")})
    ok &= check("_IFS_FIRST_LOADED sends, moves and says nothing, also with "
                "the tube blocked", log[log.index(("mark",)) + 1:]
                == [("ok", "_IFS_FIRST_LOADED")])

    # 18b3. "Nobody purges" at the print start: mode 2 and a filament change
    # G-code without a flush
    flush = ("_GOTO_TRASH\\nM83\\n{if flush_length_1 > 1}\\nG1 "
             "E{flush_length_1} F300\\n{endif}\\n_SBROS_TRASH")
    for label, code, want in (
            ("empty (the slicer's own T<n>)", "", False),
            ("T<n> only", "T[next_extruder]", False),
            ("T{...}, comments", "; G1 E50\\nT{next_extruder} ; _GOTO_TRASH",
             False),
            ("retracts and moves", "G1 E-2 F1800\\nG1 E-[old_retract_length]"
             "\\nG1 E{-retract}\\nG1 Z{z_after_toolchange + 5} F600\\nG92 E0"
             "\\nG1 E0\\nT1\\nM400\\nSET_PRESSURE_ADVANCE ADVANCE=0.04", False),
            ("zMod's slicer-controlled purge", flush, True),
            ("G1 E<number>", "T1\\nG1 E40.5 F300", True),
            ("G1 E.5", "T1\\nG1 E.5", True),
            ("G1 E[placeholder]", "T1\\nG1 E[flush_length] F300", True),
            ("after an {if} on one line", "{if x > 1}G1 E{x}{else}G1 "
             "E-1{endif}", True),
            ("a macro of the user's", "T1\\nMY_PURGE", None),
            ("a filament change by hand", "M600", None),
            ("a computed line", "{\"G1 E\" + flush}", None),
            ("a set variable", "{local x = 5}\\nT1", False)):
        ok &= check("change G-code: %s: flush %s" % (label, want),
                    ifs.code_flushes(ifs.slicer_lines(code)) is want)
    kiln_t = "IFS_SWAP CHANNEL={printer.ifs.tool_map['0']}"
    def start_lines(code="T[next_extruder]", mode=2, start="START_PRINT",
                   count="; total filament change = 12\n", extra="",
                   used="100.0, 50.0", t0=kiln_t, opts=nopoop, big=False):
        text = start + "\nT0\nG1 X1\n"
        if big:
            text += "G1 X1 Y1\n" * (3 * chunk // 9)
        text += count
        if used:
            text += "; filament used [mm] = %s\n" % (used,)
        if code is not None:
            text += "; change_filament_gcode = %s\n" % (code,)
        text += extra
        fd, path = tempfile.mkstemp(suffix=".gcode")
        with os.fdopen(fd, "w") as f:
            f.write(text)
        conf = ConfigFile(.4, {"gcode_macro t0": {"gcode": t0}})
        try:
            log, st, wire = run_case(None, [], [new_print], opts, objects={
                "print_stats": PrintStats("printing"),
                "virtual_sdcard": FakeSdcard(path), "configfile": conf,
                "gcode_macro T0": conf, "save_variables":
                    SaveVariables({"use_trash_on_print": mode})})
        finally:
            os.unlink(path)
        return [e[1] for e in log if e[0] == "info" and (
            "nobody purges" in e[1] or "colour changes in" in e[1])]
    def flush_case(**kw):
        return [x for x in start_lines(**kw) if "nobody purges" in x]
    save = "SAVE_VARIABLE VARIABLE=use_trash_on_print VALUE=%s\nSTART_PRINT"
    for big in (False, True):
        w = flush_case(big=big)
        ok &= check("mode 2, T<n> only%s: one warning, the number of changes, "
                    "what to set" % (", a big file" if big else "",),
                    len(w) == 1 and "at the 12 colour changes" in w[0]
                    and "Set use_trash_on_print to 1 (SAVE_VARIABLE "
                    "VARIABLE=use_trash_on_print VALUE=1)" in w[0])
    w = flush_case(count="")
    ok &= check("no count in the file: still said, two filaments used",
                len(w) == 1 and "at the colour changes of" in w[0])
    w = flush_case(count="; total toolchanges = 1\n", code=None,
                   extra="; toolchange_gcode = T[next_extruder]\n")
    ok &= check("PrusaSlicer's names, one change",
                len(w) == 1 and "the 1 colour change of" in w[0])
    w = flush_case(mode=0, start=save % 2)
    ok &= check("the file's own start G-code sets 2 (0 saved before): said, "
                "with where to change it",
                len(w) == 1 and "to 1 in the slicer's start G-code" in w[0])
    ok &= check("SAVE_ZMOD_DATA USE_TRASH_ON_PRINT=2 in the file",
                len(flush_case(mode=1, start="SAVE_ZMOD_DATA "
                               "USE_TRASH_ON_PRINT=2")) == 1)
    ok &= check("the start G-code only in the slicer's settings (thumbnails "
                "push it past the read)",
                len(flush_case(mode=0, start="G28", extra="; "
                               "machine_start_gcode = G28\\nSAVE_VARIABLE "
                               "VARIABLE=use_trash_on_print VALUE=2\n")) == 1)
    ok &= check("prime tower on, but the purge kept out of it: said",
                len(flush_case(extra="; enable_prime_tower = 1\n; "
                               "purge_in_prime_tower = 0\n")) == 1)
    for label, kw in (
            ("mode 0", {"mode": 0}), ("mode 1", {"mode": 1}),
            ("no mode saved", {"mode": None}),
            ("no nopoop plugin", {"opts": {}}),
            ("the file sets 1 (2 saved before)", {"start": save % 1}),
            ("the file sets a placeholder", {"start": save % "[mode]"}),
            ("the slicer flushes", {"code": flush}),
            ("a macro that may flush", {"code": "T1\\nMY_PURGE"}),
            ("the filament's start G-code flushes",
             {"extra": '; filament_start_gcode = "";"G1 E40 F300\\n"\n'}),
            ("no change G-code setting in the file", {"code": None}),
            ("a prime tower", {"extra": "; enable_prime_tower = 1\n"}),
            ("no change", {"count": "; total filament change = 0\n"}),
            ("one filament used, no count", {"count": "",
                                             "used": "100.0, 0.0"}),
            ("nothing said about changes", {"count": "", "used": ""}),
            ("T0 is a plugin's", {"t0": "_NOPOOP_T TOOL=0"})):
        ok &= check("no warning: %s" % (label,), flush_case(**kw) == [])

    # 18b4. Who purges at the colour changes, one line at the print start
    # (Discord idea #25): never next to the warning above, silent when it
    # isn't known or nothing changes
    here = ["IFS: colour changes in this print: the printer purges at the "
            "purge box"]
    def slicer(mode):
        return ["IFS: colour changes in this print: the purge is left to the "
                "slicer, the printer does none (use_trash_on_print is %d)"
                % (mode,)]
    for label, kw, want in (
            ("mode 1", {"mode": 1}, here),
            ("no mode saved", {"mode": None}, here),
            ("no nopoop plugin", {"opts": {}}, here),
            ("no nopoop plugin, no count, two filaments",
             {"opts": {}, "count": ""}, here),
            ("no change G-code in the file, mode 1",
             {"mode": 1, "code": None}, here),
            ("mode 0", {"mode": 0}, slicer(0)),
            ("mode 2, the slicer flushes", {"code": flush}, slicer(2)),
            ("mode 2, a prime tower",
             {"extra": "; enable_prime_tower = 1\n"}, slicer(2)),
            ("mode 2, no change G-code in the file", {"code": None},
             slicer(2)),
            ("the file sets 1 (2 saved before)", {"start": save % 1}, here),
            ("the file sets 0 (1 saved before)",
             {"mode": 1, "start": save % 0}, slicer(0)),
            ("the file sets a placeholder", {"start": save % "[mode]"}, []),
            ("no change", {"mode": 1, "count": "; total filament change = "
                           "0\n"}, []),
            ("one filament used, no count",
             {"mode": 1, "count": "", "used": "100.0, 0.0"}, []),
            ("nothing said about changes",
             {"mode": 1, "count": "", "used": ""}, []),
            ("T0 is a plugin's", {"mode": 1, "t0": "_NOPOOP_T TOOL=0"},
             [])):
        ok &= check("who purges: %s" % (label,), start_lines(**kw) == want)
    w = start_lines()
    ok &= check("who purges: the warning alone when nobody does",
                len(w) == 1 and "nobody purges" in w[0])

    # 18b5. One line a purge with its length
    def purge_lines(steps, opts=None, variables=None):
        log, st, wire = run_case(None, [], steps, opts, objects={
            "configfile": ConfigFile(.6),
            "save_variables": SaveVariables(variables or {})})
        return [e[1] for e in log if e[0] == "info"
                and e[1].startswith("IFS: purge")]
    one = ("IFS_SET_CHANNEL", {"CHANNEL": 1})
    for label, steps, opts, want in (
            ("a load", [("IFS_SWAP", {"CHANNEL": 2})], None,
             "IFS: purge 180 mm for slot 2, 1 round"),
            ("a change", [one, ("IFS_SWAP", {"CHANNEL": 3})], None,
             "IFS: purge 360 mm for slot 1 to 3, 2 rounds"),
            ("no flush", [one, ("IFS_SWAP", {"CHANNEL": 3, "FLUSH": 0,
                                             "ROUNDS": 1})], None,
             "IFS: purge 90 mm for slot 1 to 3, 1 round"),
            # push 90 mm + (15 + 15 mm) x 0.6 / 0.4
            ("sensor_purge", [one, ("IFS_SWAP", {"CHANNEL": 3})],
             {"sensor_purge": True},
             "IFS: purge 135 mm for slot 1 to 3, 1 round")):
        got = purge_lines(steps, opts)
        ok &= check("purge line: %s" % (label,), got == [want])
    ok &= check("purge line: none for a swap that doesn't purge",
                purge_lines([one, ("IFS_SWAP", {"CHANNEL": 3, "PURGE": 0})])
                == [])
    ok &= check("purge line: a measured flush counts",
                purge_lines([one, ("IFS_SWAP", {"CHANNEL": 3})], None,
                            {"ifs_flush": 45.})
                == ["IFS: purge 135 mm for slot 1 to 3, 1 round"])
    ok &= check("purge line: one, not two, with purge_by_color",
                len(purge_lines([one, ("IFS_SWAP", {"CHANNEL": 3})],
                                {"purge_by_color": True})) == 1)

    # 18c. Auto-refill (zMod's timing, Discord report #13): the loaded slot
    # runs empty at the IFS in a print; that only arms the refill. The
    # print uses up the strand in the tube, and at the toolhead runout
    # (its pause, then runout_gcode's IFS_RUNOUT) another slot with the
    # same material and colour takes over: swap with the toolhead empty,
    # map, resume.
    def refill_case(mats, silk, enabled=True, state="printing", loaded=1,
                    tool_map=None, opts=None, insert=0, runout=True,
                    before_runout=None):
        out = {}
        objs = {"print_stats": PrintStats(state)}
        def step(m):
            m.auto_refill = enabled
            m.channel = loaded
            for i, (t, c) in enumerate(mats):
                m.materials[i] = {"type": t, "color": c, "temp": None}
            if tool_map:
                m.tool_map = list(tool_map)
            m.last_status = dict(m.last_status, silk_state=silk,
                                 ffs_channels_insert=insert)
            calls = []
            m.reactor.register_callback = lambda cb, *a: calls.append(cb)
            m._check_refill(0.)
            out["scheduled"] = bool(calls)
            st = m.get_status(0.)
            out["pending"] = st["refill_pending"]
            out["armed_scripts"] = [e[1] for e in m.printer.log
                                    if e[0] in ("script", "gcode")]
            if before_runout is not None:
                before_runout(m)
            if runout:
                m.gcode.commands["IFS_RUNOUT"](GCmd(m.printer.log))
            out["note"] = m.refill_note
            out["busy"] = m.refill_busy
            out["after"] = m.get_status(0.)["refill_pending"]
            out["tool_map"] = list(m.tool_map)
        log, st, wire = run_case(None, [], [step], opts, objects=objs)
        out["scripts"] = [e[1] for e in log if e[0] in ("script", "gcode")]
        out["info"] = [e[1] for e in log if e[0] == "info"]
        return out
    red, red2, blue = "#FF0000", "#F00A05", "#0000FF"
    # silk_state bit n-1 = slot n has filament
    r = refill_case([("PLA", red), ("PLA", blue), ("PLA", red2), ("PETG", red)],
                    silk=0b1110, tool_map=[1, 2, 3, 1], runout=False)
    ok &= check("refill: the IFS runout only arms (no pause, no swap)",
                not r["scheduled"] and not r["scripts"]
                and r["pending"] == {"slot": 1, "backup": 3}
                and any("slot 3 takes over when the filament end reaches "
                        "the toolhead" in i for i in r["info"])
                and r["note"] == "")
    r = refill_case([("PLA", red), ("PLA", blue), ("PLA", red2), ("PETG", red)],
                    silk=0b1110, tool_map=[1, 2, 3, 1])
    ok &= check("refill: toolhead runout: slot 3 takes over",
                r["scripts"] == ["IFS_SWAP CHANNEL=3\n"
                                 "IFS_MAP_TOOL TOOL=0 SLOT=3\n"
                                 "IFS_MAP_TOOL TOOL=3 SLOT=3\nRESUME"]
                and not r["busy"] and r["after"] is None
                and "continued with slot 3" in r["note"])
    r = refill_case([("PLA", red), ("PLA", blue), ("PLA", red2), ("PETG", red)],
                    silk=0b1110, insert=0b0100)
    ok &= check("refill: a spool put in during the print is pre-fed first",
                r["scripts"] == ["IFS_PREFEED CHANNEL=3\n"
                                 "IFS_SWAP CHANNEL=3\n"
                                 "IFS_MAP_TOOL TOOL=0 SLOT=3\nRESUME"])
    r = refill_case([("PLA", red), ("PLA", blue), ("PETG", red2), (None, red)],
                    silk=0b1110)
    ok &= check("refill: no match (colour, material, untyped): no swap, told",
                not r["scheduled"] and not r["scripts"]
                and r["pending"] is None
                and any("no other slot" in i for i in r["info"]))
    r = refill_case([("PLA", red), ("PLA", red), ("PLA", red), ("PLA", red)],
                    silk=0b1111)
    ok &= check("refill: loaded slot still has filament: nothing",
                r["pending"] is None and not r["scripts"])
    r = refill_case([("PLA", red), ("PLA", red), ("PLA", red), ("PLA", red)],
                    silk=0b0010, enabled=False)
    ok &= check("refill: off: nothing", r["pending"] is None
                and not r["scripts"])
    r = refill_case([("PLA", red), ("PLA", red), ("PLA", red), ("PLA", red)],
                    silk=0b0010, state="paused")
    ok &= check("refill: not printing: nothing", r["pending"] is None
                and not r["scripts"])
    r = refill_case([("PLA", None), ("PLA", None), ("PLA", red), ("PLA", None)],
                    silk=0b1110)
    ok &= check("refill: no colours on either side: material decides",
                bool(r["scripts"]) and "IFS_SWAP CHANNEL=2" in r["scripts"][0])
    # IFS_RUNOUT with nothing armed: the runout's pause stays, nothing else
    r = refill_case([("PLA", red), ("PLA", blue), ("PETG", red2), (None, red)],
                    silk=0b1110)
    ok &= check("refill: toolhead runout, nothing armed: pause stays",
                not r["scripts"] and r["after"] is None)
    # Armed, then the backup is taken out before the runout: the next
    # matching slot, else none (paused)
    def take_out(silk):
        def f(m):
            m.last_status = dict(m.last_status, silk_state=silk)
        return f
    r = refill_case([("PLA", red), ("PLA", red2), ("PLA", red), ("PETG", red)],
                    silk=0b1110, before_runout=take_out(0b1010))
    ok &= check("refill: armed backup taken out: the other match takes over",
                r["pending"] == {"slot": 1, "backup": 3}
                and r["scripts"] and "IFS_SWAP CHANNEL=2" in r["scripts"][0])
    r = refill_case([("PLA", red), ("PLA", blue), ("PLA", red2), ("PETG", red)],
                    silk=0b1110, before_runout=take_out(0b1010))
    ok &= check("refill: armed backup gone, no other: paused, told",
                not r["scripts"] and "no other slot" in r["note"]
                and any("stays paused" in i for i in r["info"]))
    # A spool put back into the slot that ran out: disarmed
    def put_back(m):
        m.last_status = dict(m.last_status, silk_state=0b1111)
        m._check_refill(0.)
    r = refill_case([("PLA", red), ("PLA", blue), ("PLA", red2), ("PETG", red)],
                    silk=0b1110, before_runout=put_back)
    ok &= check("refill: slot refilled before the runout: disarmed",
                not r["scripts"] and r["after"] is None)
    # The print ends (cancel) while armed: disarmed
    def cancel(m):
        m.print_state = "printing"
        m._note_print_state("cancelled")
    r = refill_case([("PLA", red), ("PLA", blue), ("PLA", red2), ("PETG", red)],
                    silk=0b1110, before_runout=cancel)
    ok &= check("refill: print cancelled while armed: disarmed, no swap",
                not r["scripts"] and r["after"] is None)
    # A new print while armed (no end state seen): disarmed
    def new_print_armed(m):
        m.print_state = "standby"
        m._note_print_state("printing")
    r = refill_case([("PLA", red), ("PLA", blue), ("PLA", red2), ("PETG", red)],
                    silk=0b1110, before_runout=new_print_armed)
    ok &= check("refill: a new print while armed: disarmed",
                not r["scripts"] and r["after"] is None)
    def refill_off(m):
        m.gcode.commands["IFS_AUTO_REFILL"](GCmd(m.printer.log, ENABLE=0))
    r = refill_case([("PLA", red), ("PLA", blue), ("PLA", red2), ("PETG", red)],
                    silk=0b1110, before_runout=refill_off)
    ok &= check("refill: auto-refill switched off while armed: disarmed",
                not [x for x in r["scripts"] if "IFS_SWAP" in x]
                and r["after"] is None)
    def unloaded(m):
        m._set_channel(0)
    r = refill_case([("PLA", red), ("PLA", blue), ("PLA", red2), ("PETG", red)],
                    silk=0b1110, before_runout=unloaded)
    ok &= check("refill: the slot unloaded while armed: disarmed",
                not r["scripts"] and r["after"] is None)
    # Toolhead sensor sees filament at IFS_RUNOUT: no swap (it would cut)
    r = refill_case([("PLA", red), ("PLA", blue), ("PLA", red2), ("PETG", red)],
                    silk=0b1110,
                    opts={"head_sensor": "temperature_sensor filamentValue"},
                    before_runout=lambda m: m.printer.objects[
                        "query_adc"].adc.update({
                            "temperature_sensor filamentValue":
                            HeadAdc([.9])}))
    ok &= check("refill: filament at the toolhead at the runout: no swap",
                not r["scripts"] and "sensor sees filament" in r["note"])

    # The whole refill at the toolhead runout, the swap run for real: the
    # toolhead is empty, so no cut and no unload (no "filament still in
    # the toolhead"), slot 3 loads, the tools follow, the print resumes.
    def runout_swap_case(head_after):
        out = {}
        objs = {"print_stats": PrintStats("printing"),
                "pause_resume": PauseResume(paused=True)}
        def step(m):
            m.auto_refill = True
            m._set_channel(1)
            for i, c in enumerate((red, blue, red2, blue)):
                m.materials[i] = {"type": "PLA", "color": c, "temp": None}
            m.tool_map = [1, 2, 1, 4]
            m.last_status = dict(m.last_status, silk_state=0b1110)
            m._check_refill(0.)
            # The G-code the refill sends runs through the commands
            def handler(script):
                for line in script.split("\n"):
                    cmd, _, rest = line.partition(" ")
                    if cmd in m.gcode.commands:
                        params = dict(kv.split("=", 1) for kv in rest.split())
                        m.gcode.commands[cmd](GCmd(m.printer.log, **params))
            m.gcode.handler = handler
            m.gcode.commands["IFS_RUNOUT"](GCmd(m.printer.log))
            m.gcode.handler = None
            out["note"] = m.refill_note
            out["channel"] = m.channel
            out["tool_map"] = list(m.tool_map)
        log, st, wire = run_case(None, [], [step],
                                 {"head_sensor":
                                  "temperature_sensor filamentValue"},
                                 head_after=head_after, objects=objs)
        out["templates"] = [e[1] for e in log if e[0] == "template"]
        out["errors"] = [e for e in log if e[0] == "error"]
        out["sent"] = [w[3:] for w in wire if w.startswith("-> ")]
        out["gcode"] = [e[1] for e in log if e[0] == "gcode"]
        return out
    # Empty for the runout check and the swap's two reads, then the new
    # strand arrives
    r = runout_swap_case(head_after=3)
    ok &= check("refill at the runout: toolhead empty, no cut, no unload",
                "cut_gcode" not in r["templates"]
                and "unload_gcode" not in r["templates"]
                and not any(x.split()[0] == "F11" for x in r["sent"])
                and "F10 C3 L1000 S1200" in r["sent"]
                and r["channel"] == 3 and r["tool_map"] == [3, 2, 3, 4]
                and "continued with slot 3" in r["note"]
                and "filament still in the toolhead" not in r["note"]
                and any(g.startswith("IFS_SWAP CHANNEL=3\n")
                        and g.endswith("\nRESUME") for g in r["gcode"])
                and not r["errors"])

    # A print tool change while armed. To the slot that ran out (its tool):
    # already loaded, still armed. Away from it: the tools on it go to the
    # backup (a later change back loads the backup), the refill is off.
    def toolchange_case(target):
        out = {}
        objs = {"print_stats": PrintStats("printing")}
        def step(m):
            m.auto_refill = True
            m._set_channel(1)
            for i, c in enumerate((red, blue, red2, blue)):
                m.materials[i] = {"type": "PLA", "color": c, "temp": None}
            m.tool_map = [1, 2, 1, 4]
            m.last_status = dict(m.last_status, silk_state=0b1110)
            m._check_refill(0.)
            try:
                m.gcode.commands["IFS_SWAP"](GCmd(m.printer.log,
                                                  CHANNEL=target))
            except CommandError as e:
                m.printer.log.append(("error", "IFS_SWAP", str(e)))
            out["pending"] = m.get_status(0.)["refill_pending"]
            out["tool_map"] = list(m.tool_map)
        log, st, wire = run_case(None, [], [step], objects=objs)
        out["info"] = [e[1] for e in log if e[0] == "info"]
        return out
    t = toolchange_case(1)
    ok &= check("refill armed, tool change to its slot: loaded, still armed",
                t["pending"] == {"slot": 1, "backup": 3}
                and t["tool_map"] == [1, 2, 1, 4])
    t = toolchange_case(2)
    ok &= check("refill armed, tool change away: tools to the backup",
                t["pending"] is None and t["tool_map"] == [3, 2, 3, 4]
                and any("T0, T2 now on slot 3" in i for i in t["info"]))
    black, black2 = "#1A1A1A", "#000000"     # 45 apart
    def match_case(match, mats, silk):
        out = {}
        def step(m):
            m.refill_match = match
            for i, (t, c) in enumerate(mats):
                m.materials[i] = {"type": t, "color": c, "temp": None}
            m.last_status = dict(m.last_status, silk_state=silk)
            out["backups"] = m.get_status(0.)["refill_backups"]
        run_case(None, [], [step])
        return out["backups"]
    mats = [("PLA", black), ("PLA", "#FF9800"), ("PLA", black2),
            ("PLA", black)]
    b = match_case("exact", mats, 0b1111)
    ok &= check("refill match exact: only the same colour code",
                b == {"1": [4], "2": [], "3": [], "4": [1]})
    b = match_case("similar", [("PLA", black), ("PLA", "#FF9800"),
                               ("PLA", "#101010"), ("PLA", red)], 0b1111)
    ok &= check("refill match similar: close shades pair up",
                b == {"1": [3], "2": [], "3": [1], "4": []})
    b = match_case("any", [("PLA", black), ("PLA", "#FF9800"),
                           ("PETG", red), ("PLA", None)], 0b0111)
    ok &= check("refill match any: same material, nearest first; empty "
                "slot left out", b == {"1": [2], "2": [1], "3": [], "4": []})
    # The notice: a print loads a slot with no backup -> told once, no pause
    def notice_case(silk, mats, loads, enabled=True, state="printing"):
        out = {}
        objs = {"print_stats": PrintStats(state)}
        def step(m):
            m.auto_refill = enabled
            for i, (t, c) in enumerate(mats):
                m.materials[i] = {"type": t, "color": c, "temp": None}
            m.last_status = dict(m.last_status, silk_state=silk)
            for chan in loads:
                m._set_channel(chan)
            out["notice"] = m.refill_notice
        log, st, wire = run_case(None, [], [step], objects=objs)
        out["info"] = [e[1] for e in log if e[0] == "info"
                       and "no backup" in e[1]]
        out["scripts"] = [e[1] for e in log if e[0] == "script"
                          and "PAUSE" in e[1]]
        return out
    four = [("PLA", black), ("PLA", "#FF9800"), ("PLA", black), ("PLA", red)]
    n = notice_case(0b1111, four, [2, 1, 2])
    ok &= check("notice: a slot without a backup is told once, no pause",
                len(n["info"]) == 1 and "slot 2 (PLA #FF9800)" in n["info"][0]
                and not n["scripts"] and "slot 2" in n["notice"])
    n = notice_case(0b1111, four, [1])
    ok &= check("notice: a slot with a backup says nothing", not n["info"])
    n = notice_case(0b1111, four, [2], enabled=False)
    ok &= check("notice: auto-refill off says nothing", not n["info"])
    n = notice_case(0b1111, four, [2], state="standby")
    ok &= check("notice: loads outside a print say nothing", not n["info"])

    # 18c2. A print's swap away from a slot that ran empty at the IFS while
    # its strand is still in the toolhead (Discord report #13, issue
    # #117): no cut and unload (the IFS no longer grips the strand's end);
    # the rest is purged out at the box in purge_gcode rounds until the
    # toolhead sensor clears, then the new slot loads with no cut. With
    # auto-refill armed or not. At most the tube plus a margin.
    class PurgeOutHead:
        """Toolhead sensor: filament until CLEAR_AFTER purge-out rounds
        (purge_gcode with OLD == NEW) ran (None: never), then empty until
        the new slot feeds, then filament again."""
        def __init__(self, mod, clear_after):
            self.mod, self.clear_after, self.rounds = mod, clear_after, 0
            self.fed = False
            run = mod._run_template
            def template(tmpl, **params):
                if tmpl.name == "purge_gcode" and \
                        params.get("OLD") == params.get("NEW"):
                    self.rounds += 1
                run(tmpl, **params)
            mod._run_template = template
        def get_last_value(self):
            if self.mod.phase == "feeding":
                self.fed = True
            if self.fed or self.clear_after is None \
                    or self.rounds < self.clear_after:
                return 1., .9
            return 1., .5
    def purge_out_case(silk=0b1110, armed=True, clear_after=3, state="printing",
                       opts=None, load_dist=None, poll_in_wait=False):
        out = {}
        objs = {"print_stats": PrintStats(state)}
        def step(m):
            out["head"] = PurgeOutHead(m, clear_after)
            m.printer.objects["query_adc"].adc[
                "temperature_sensor filamentValue"] = out["head"]
            m.auto_refill = armed
            m.tuned["load_dist"][0] = load_dist
            m._set_channel(1)
            for i, c in enumerate(("#FF0000", "#0000FF", "#FF0000",
                                   "#0000FF")):
                m.materials[i] = {"type": "PLA", "color": c, "temp": None}
            m.tool_map = [1, 2, 1, 4]
            m.last_status = dict(m.last_status, silk_state=silk)
            m._check_refill(0.)
            out["armed"] = m.get_status(0.)["refill_pending"]
            out["polled"] = []
            if poll_in_wait:
                # The IFS status poll runs while the swap waits for the
                # queued moves (_run waits before it sets busy)
                def wait_moves():
                    m._check_refill(0.)
                    out["polled"].append(m.refill_pending)
                m.printer.objects["toolhead"].wait_moves = wait_moves
        o = {"head_sensor": "temperature_sensor filamentValue",
             "find_settle": 0}
        o.update(opts or {})
        log, st, wire = run_case(None, ["--silk", str(silk)],
                                 [step, ("IFS_SWAP", {"CHANNEL": 2})], o,
                                 objects=objs)
        tmpl = [e for e in log if e[0] == "template"]
        out["order"] = [e[1] for e in tmpl]
        out["rounds"] = [e[2] for e in tmpl if e[1] == "purge_gcode"
                         and e[2].get("OLD") == e[2].get("NEW")]
        out["sent"] = [w[3:] for w in wire if w.startswith("-> ")]
        out["errors"] = [e for e in log if e[0] == "error"]
        out["info"] = [e[1] for e in log if e[0] == "info"]
        out["st"] = st
        return out
    r = purge_out_case(poll_in_wait=True)
    ok &= check("purge-out: a status poll during the swap doesn't re-arm",
                r["armed"] == {"slot": 1, "backup": 3} and r["polled"]
                and all(x is None for x in r["polled"])
                and not r["errors"] and r["st"]["channel"] == 2
                and r["st"]["refill_pending"] is None)
    r = purge_out_case(clear_after=None, opts={"load_length": 150},
                       poll_in_wait=True)
    ok &= check("purge-out: limit hit with polls: no refill left armed",
                r["armed"] == {"slot": 1, "backup": 3} and r["errors"]
                and "250 mm pushed out" in r["errors"][0][2]
                and all(x is None for x in r["polled"])
                and r["st"]["channel"] == 1
                and r["st"]["refill_pending"] is None
                and r["st"]["tool_map"] == {"0": 3, "1": 2, "2": 3, "3": 4})
    r = purge_out_case()
    ok &= check("purge-out: armed, swap away: 3 rounds at the box, no cut",
                r["armed"] == {"slot": 1, "backup": 3}
                and not r["errors"] and len(r["rounds"]) == 3
                and all(x["FLUSH"] == 90. and x["OLD"] == 1
                        for x in r["rounds"])
                and "cut_gcode" not in r["order"]
                and "unload_gcode" not in r["order"]
                and r["order"][:3] == ["before_gcode", "purge_start_gcode",
                                       "purge_gcode"]
                and not any(x.split()[0] == "F11" for x in r["sent"])
                and "F10 C2 L1000 S1200" in r["sent"]
                and r["st"]["channel"] == 2
                and r["st"]["tool_map"] == {"0": 3, "1": 2, "2": 3, "3": 4}
                and r["st"]["refill_pending"] is None
                and any("purging the rest" in i for i in r["info"]))
    r = purge_out_case(armed=False)
    ok &= check("purge-out: auto-refill off, slot empty at the IFS: same",
                not r["errors"] and len(r["rounds"]) == 3
                and "cut_gcode" not in r["order"]
                and r["st"]["channel"] == 2
                and r["st"]["tool_map"] == {"0": 1, "1": 2, "2": 1, "3": 4})
    r = purge_out_case(clear_after=None, opts={"load_length": 150})
    ok &= check("purge-out: never clears: stops at tube + margin, told",
                [x["FLUSH"] for x in r["rounds"]] == [90., 90., 70.]
                and r["errors"] and "250 mm pushed out" in r["errors"][0][2]
                and "swap to slot 2 is not done" in r["errors"][0][2]
                and not any(x.startswith("F10 C2") for x in r["sent"])
                and "abort_gcode" in r["order"]
                and r["st"]["channel"] == 1)
    r = purge_out_case(clear_after=None, load_dist=100.)
    ok &= check("purge-out: the tuned load distance sets the limit",
                [x["FLUSH"] for x in r["rounds"]] == [90., 90., 20.]
                and r["errors"] and "200 mm pushed out" in r["errors"][0][2])
    r = purge_out_case(silk=0b1111, armed=False)
    ok &= check("purge-out: slot still has filament: cut and unload as "
                "before", not r["rounds"] and "cut_gcode" in r["order"]
                and "unload_gcode" in r["order"])
    r = purge_out_case(armed=False, state="standby")
    ok &= check("purge-out: outside a print: cut and unload as before",
                not r["rounds"] and "cut_gcode" in r["order"])

    # 18d. Plugins hear which slot is in the nozzle: "ifs:loaded"
    log, st, wire = run_case(None, [], [("IFS_SET_CHANNEL", {"CHANNEL": 3}),
                                        ("IFS_SET_CHANNEL", {"CHANNEL": 0})])
    events = [e[1:] for e in log if e[0] == "event"]
    ok &= check("event ifs:loaded with the slot (0 = emptied)",
                events == [("ifs:loaded", 3), ("ifs:loaded", 0)])

    # 18e. Pre-cut retract (PR #99, experimental, off by default): at every
    # tool change in a print (any purge mode, the first one too, as zMod's
    # filament_unload_before_cutting), PLA to PLA, sensor and IFS seeing
    # filament, nozzle hot, flow/speed 100 %: release slot 1, the extruder
    # retracts pre_cut_retract_length before the cut; a prime then feeds
    # prime_length plus that on the IFS and extruder together, a purge
    # covers it (nothing added).
    class FactorMove(GCodeMove):
        def __init__(self, ef=1., sf=1.):
            GCodeMove.__init__(self, 170., 170.)
            self.ef, self.sf = ef, sf
        def get_status(self, eventtime):
            st = GCodeMove.get_status(self, eventtime)
            st.update(extrude_factor=self.ef, speed_factor=self.sf)
            return st
    class WireHead:
        """Toolhead sensor that follows the swap: filament until the unload
        (F11) pulls it, none until the load (F10) feeds; lose=True: the
        pre-cut retract (G1 E-) pulls it past the sensor."""
        def __init__(self, mod, lose=False):
            self.present, self.lose = True, lose
            command = mod._command
            def wired(cmd, *a, **kw):
                if cmd.startswith("F11"):
                    self.present = False
                elif cmd.startswith("F10"):
                    self.present = True
                return command(cmd, *a, **kw)
            mod._command = wired
            gcode = mod.printer.lookup_object("gcode")
            def handler(script):
                if self.lose and "G1 E-" in script:
                    self.present = False
            gcode.handler = handler
            self.adc = {"temperature_sensor filamentValue": self}
        def get_last_value(self):
            return 1., (.9 if self.present else .5)
    def pc_case(length=20., mode=2, mats=("PLA", "PLA"), state="printing",
                source="kiln", temp=220., lose=False, ef=1., speed=None,
                sensor=True, first=False, params=None, layer=None,
                opts=None, objects=None):
        o = dict(nopoop)
        o.update(opts or {})
        if length is not None:
            o["pre_cut_retract_length"] = length
        if speed is not None:
            o["pre_cut_retract_speed"] = speed
        if sensor:
            o["head_sensor"] = "temperature_sensor filamentValue"
        objs = {"print_stats": PrintStats(state, layer),
                "save_variables": SaveVariables({"use_trash_on_print": mode}),
                "extruder": Extruder(temp), "gcode_move": FactorMove(ef)}
        if objects is not None:
            objs["exclude_object"] = ExcludeObject(objects)
        steps = [("IFS_SET_MATERIAL", {"SLOT": 1, "TYPE": mats[0]}),
                 ("IFS_SET_MATERIAL", {"SLOT": 3, "TYPE": mats[1]}),
                 lambda m: m._set_channel(1, source)]
        if sensor:
            steps.append(lambda m: m.printer.objects.__setitem__(
                "query_adc", WireHead(m, lose)))
        if first:
            steps.append(lambda m: m._note_print_state("printing"))
        p = {"CHANNEL": 3}
        p.update(params or {})
        log, st, wire = run_case(None, [], steps + [("IFS_SWAP", p)], o,
                                 objects=objs)
        sent = [w[3:] for w in wire if w.startswith("-> ")]
        ext = [e[1] for e in log if e[0] == "gcode"
               and e[1].startswith("M83\nG1 E")]
        order = [e[1] for e in log if e[0] == "template"]
        return log, st, sent, ext, order
    log, st, sent, ext, order = pc_case()
    ok &= check("pre-cut: release, retract 20 mm, then the cut",
                ("ok", "IFS_SWAP") in log
                and ext == ["M83\nG1 E-20 F600", "M83\nG1 E32 F300"]
                and sent.index("F39 C1") < sent.index("F24 C3")
                and order[:2] == ["before_gcode", "cut_gcode"]
                and st["channel"] == 3)
    ok &= check("pre-cut: prime 12 + 20 mm on the IFS and the extruder",
                "F10 C3 L32 S300" in sent and "F10 C3 L12 S300" not in sent)
    log, st, sent, ext, order = pc_case(length=7.5, speed=300)
    ok &= check("pre-cut: length and speed from the config",
                ext == ["M83\nG1 E-7.5 F300", "M83\nG1 E19.5 F300"]
                and "F10 C3 L19.5 S300" in sent)
    # A purging swap retracts too; the purge covers it, nothing is added
    # (the push is the usual 90 mm, no prime)
    def purged_with_retract(r):
        log, st, sent, ext, order = r
        return (("ok", "IFS_SWAP") in log and "purge_gcode" in order
                and "prime_gcode" not in order
                and ext[:1] == ["M83\nG1 E-20 F600"]
                and "M83\nG1 E90 F300" in ext
                and not any(e.startswith("M83\nG1 E32") for e in ext)
                and not any(s.startswith("F10 C3 L32") for s in sent)
                and sent.index("F39 C1") < sent.index("F24 C3")
                and order[:2] == ["before_gcode", "cut_gcode"]
                and st["channel"] == 3)
    ok &= check("pre-cut: the print's first tool change (mode 2 purges it "
                "in full): retract, no compensation",
                purged_with_retract(pc_case(first=True)))
    ok &= check("pre-cut: mode 1 (purge at the box): retract, no "
                "compensation", purged_with_retract(pc_case(mode=1)))
    ok &= check("pre-cut: PURGE=1 in mode 2: retract, no compensation",
                purged_with_retract(pc_case(params={"PURGE": 1})))
    ok &= check("pre-cut: mode 1, first tool change: retract",
                purged_with_retract(pc_case(mode=1, first=True)))
    # Priming swaps: the prime puts the retract back (12 + 20 mm)
    for label, kw in (
            ("mode 0 (prime tower)", {"mode": 0}),
            ("mode 0, first tool change (prime only)", {"mode": 0,
                                                       "first": True}),
            ("slot set by the user", {"source": "user"}),
            ("slot only adopted at startup", {"source": "adopted"})):
        log, st, sent, ext, order = pc_case(**kw)
        ok &= check("pre-cut: %s: retract 20, prime 32 mm" % (label,),
                    ("ok", "IFS_SWAP") in log
                    and ext == ["M83\nG1 E-20 F600", "M83\nG1 E32 F300"]
                    and "F10 C3 L32 S300" in sent
                    and "purge_gcode" not in order
                    and st["channel"] == 3)
    # Priming at the print (prime_at_print, mode 0, layer 2 on): unchanged,
    # no retract, the bead on the tower stays prime_length
    log, st, sent, ext, order = pc_case(
        mode=0, layer=3, opts={"prime_at_print": True},
        objects=[{"name": "PART", "polygon": [[80, 80], [120, 80],
                                              [120, 120], [80, 120]]}])
    ok &= check("pre-cut: prime at the print: no retract, prime 12 mm",
                ("ok", "IFS_SWAP") in log
                and "prime_at_print_gcode" in order
                and ext == ["M83\nG1 E12 F300"])
    for label, kw in (
            ("off (default)", {"length": None}),
            ("length 0", {"length": 0.}),
            ("not printing (PURGE=0)", {"state": "standby",
                                        "params": {"PURGE": 0}}),
            ("PLA to PETG", {"mats": ("PLA", "PETG")}),
            ("PETG to PLA", {"mats": ("PETG", "PLA")}),
            ("no material set", {"mats": ("", "PLA")}),
            ("nozzle cold", {"temp": 0.}),
            ("flow override", {"ef": .95}),
            ("no toolhead sensor", {"sensor": False})):
        log, st, sent, ext, order = pc_case(**kw)
        ok &= check("pre-cut: %s: no retract, prime 12 mm" % (label,),
                    ("ok", "IFS_SWAP") in log
                    and not any(e.startswith("M83\nG1 E-") for e in ext)
                    and "F10 C3 L12 S300" in sent
                    and "F10 C3 L32 S300" not in sent)
    # The remaining gates skip a purging swap too: it purges as before
    for label, kw in (
            ("PLA to PETG", {"mats": ("PLA", "PETG")}),
            ("nozzle cold", {"temp": 0.}),
            ("no toolhead sensor", {"sensor": False}),
            ("flow override", {"ef": 1.1})):
        log, st, sent, ext, order = pc_case(mode=1, **kw)
        ok &= check("pre-cut: mode 1, %s: no retract, purge" % (label,),
                    ("ok", "IFS_SWAP") in log and "purge_gcode" in order
                    and not any(e.startswith("M83\nG1 E-") for e in ext))
    # Not printing, purging (outside a print every swap purges): none
    log, st, sent, ext, order = pc_case(state="standby")
    ok &= check("pre-cut: not printing, purging swap: no retract",
                ("ok", "IFS_SWAP") in log and "purge_gcode" in order
                and not any(e.startswith("M83\nG1 E-") for e in ext))
    # The strand left the toolhead sensor in the retract: the swap stops
    # before the cut, the tube is marked blocked (the strand may sit above)
    log, st, sent, ext, order = pc_case(lose=True)
    errs = [e for e in log if e[:2] == ("error", "IFS_SWAP")]
    ok &= check("pre-cut: toolhead sensor cleared: swap stops, no cut",
                errs and "pre-cut retract" in errs[0][2]
                and "cut_gcode" not in order and "abort_gcode" in order
                and not any(s.startswith("F24 C3") for s in sent)
                and st["channel"] == 0 and run_case.mod.tube_blocked)

    # 7. No IFS present: module loads, commands fail cleanly.
    log, st, wire = run_case(None, [], [("IFS_STATUS", {})],
                             {"serial": "/nonexistent/ttyS4"})
    ok &= check("missing port: not connected, command errors",
                st and not st["connected"]
                and any(e[0] == "error" for e in log))

    # 19. MCU mode (the IFS on Klipper firmware), with fake manual steppers.
    log, mod, feeder, selector, st = run_mcu([("IFS_STATUS", {})], {"mode": "auto"})
    ok &= check("MCU mode: auto picks it when the feeder exists",
                mod.is_mcu_mode and st["connected"])
    ok &= check("MCU mode: IFS_STATUS answers without a serial link",
                ("ok", "IFS_STATUS") in log and mod.fd is None)
    log, mod, feeder, selector, st = run_mcu([("IFS_STATUS", {})], {"mode": "serial"})
    ok &= check("MCU mode: mode serial keeps the serial path",
                not mod.is_mcu_mode)
    # The screen shows printer.ifs.version: the IFS's Klipper version from
    # [mcu ifs] (PR #41), "Klipper" when the IFS has no MCU section
    class McuIfs:
        def get_status(self, eventtime):
            return {"mcu_version": "v0.13.0-806-g131fffdc4"}
    log, mod, feeder, selector, st = run_mcu(
        [("IFS_STATUS", {})], {"mode": "auto"}, objects={"mcu ifs": McuIfs()})
    ok &= check("MCU mode: version is the IFS's Klipper version",
                st["version"] == "Klipper v0.13.0-806"
                and any(e[0] == "info" and e[1].startswith(
                    "IFS Klipper v0.13.0-806: state") for e in log))
    log, mod, feeder, selector, st = run_mcu([("IFS_STATUS", {})],
                                             {"mode": "auto"})
    ok &= check("MCU mode without [mcu ifs]: version Klipper",
                st["version"] == "Klipper")

    # 19b. A load in MCU mode feeds the feeder until the toolhead sensor
    # sees filament, then the channel is recorded.
    log, mod, feeder, selector, st = run_mcu(
        [("IFS_LOAD", {"SLOT": 2})], {"mode": "mcu",
                                         "head_sensor": "temperature_sensor filamentValue"},
        head_at=20.)
    ok &= check("MCU load: the feeder moved past the toolhead sensor (20 mm)",
                ("ok", "IFS_LOAD") in log and feeder.position(
                    feeder.react.monotonic()) >= 20.)
    ok &= check("MCU load: channel 2 loaded, feeder off after the load",
                mod.channel == 2 and not feeder.enabled)

    # 19c. IFS_RESET and IFS_STOP in MCU mode switch the motors off
    log, mod, feeder, selector, st = run_mcu(
        [("IFS_LOAD", {"SLOT": 1}), ("IFS_STOP", {}), ("IFS_RESET", {})],
        {"mode": "mcu", "head_sensor": "temperature_sensor filamentValue"},
        head_at=20.)
    ok &= check("MCU IFS_RESET: both motors disabled, no F15 sent",
                not feeder.enabled and not selector.enabled
                and ("info", "IFS: reset (motors disabled)") in log)
    ok &= check("MCU IFS_STOP: feeder disabled",
                ("info", "IFS: stopped") in log)

    # 19d. IFS_SEND has no meaning in MCU mode
    log, mod, feeder, selector, st = run_mcu(
        [("IFS_SEND", {"CMD": "F19"})], {"mode": "mcu"})
    ok &= check("MCU IFS_SEND: refused",
                any(e[0] in ("error", "ifs-error") and e[1] == "IFS_SEND"
                    for e in log))

    # 19f. IFS_STOP during a push cuts it too (the feeder and extruder move
    # in short steps, not one 90 mm move).
    pushed = {}
    def push_stop(mod):
        stop_after(.5, mod)
        try:
            mod._push(1)
        except ifs.IfsError as e:
            pushed["error"] = str(e)
        pushed["fed"] = mod.fake_steppers["ifs_feeder"].position(
            mod.reactor.monotonic())
        mod.stop_requested = False
    log, mod, feeder, selector, st = run_mcu(
        [push_stop], {"mode": "mcu"}, head_at=None)
    ok &= check("MCU push: IFS_STOP ends it, feeder off",
                "stopped by IFS_STOP" in pushed.get("error", "")
                and not feeder.enabled)
    ok &= check("MCU push: cut well short of the 90 mm push",
                0. < pushed.get("fed", 0.) < 30.)

    # 19g. MCU load the toolhead sensor never sees: the load fails at the
    # length limit (no stall detection on the feeder to stop it earlier).
    log, mod, feeder, selector, st = run_mcu(
        [("IFS_LOAD", {"SLOT": 1})],
        {"mode": "mcu", "head_sensor": "temperature_sensor filamentValue",
         "load_length": 60, "load_retries": 0}, head_at=None)
    ok &= check("MCU load: no sensor: fails at the length limit",
                any(e[0] in ("error", "ifs-error") and e[1] == "IFS_LOAD"
                    and "length limit" in e[2] for e in log))
    fed = [float(t.split("=")[1]) for e in log if e[0] == "gcode"
           and "STEPPER=ifs_feeder" in e[1] for t in e[1].split()
           if t.startswith("MOVE=")]
    ok &= check("MCU load: the feeder ran the length and no more",
                fed and abs(max(fed) - 60.) < 1e-6)
    # Then pulled back the unload and tube lengths (Discord #17): the
    # sensor never saw it, so 60 + 70 mm
    ok &= check("MCU load: then slot 1 pulled back 60 + 70 mm",
                abs(feeder.travel(mod.reactor.monotonic()) - (60. - 130.))
                < 1. and any(e[1] == "IFS_LOAD" and e[2].endswith(
                    "; slot 1 pulled back") for e in log
                    if e[0] in ("error", "ifs-error")))

    # 19h. The selector's endstop never fires: the load stops with the
    # endstop error before the feeder moves, and both motors are off.
    log, mod, feeder, selector, st = run_mcu(
        [("IFS_LOAD", {"SLOT": 2})],
        {"mode": "mcu", "head_sensor": "temperature_sensor filamentValue"}, head_at=20.,
        endstop=None)
    ok &= check("MCU selector: no endstop: load fails with the endstop error",
                any(e[0] in ("error", "ifs-error") and "endstop did not fire"
                    in e[2] for e in log))
    ok &= check("MCU selector: feeder never moved, motors off",
                not feeder.moves and not feeder.enabled
                and not selector.enabled)

    # 19i. A reset that fails after an error is reported with the error
    # (not swallowed), and the other motor is still switched off.
    def feeder_wont_stop(mod):
        inner = mod.gcode.handler
        def handler(script):
            if "STEPPER=ifs_feeder ENABLE=0" in script:
                raise CommandError("feeder stuck")
            inner(script)
        mod.gcode.handler = handler
    log, mod, feeder, selector, st = run_mcu(
        [feeder_wont_stop, ("IFS_LOAD", {"SLOT": 2})],
        {"mode": "mcu", "head_sensor": "temperature_sensor filamentValue"},
        head_at=20., endstop=None)
    ok &= check("MCU error: reset failure reported with the error",
                any(e[0] in ("error", "ifs-error") and "endstop did not fire"
                    in e[2] and "reset failed: feeder stuck" in e[2]
                    for e in log))
    ok &= check("MCU error: selector still switched off",
                not selector.enabled)

    # 19j. Pre-feed in MCU mode: a spool inserted after ready is fed up to
    # the toolhead sensor (one move), backed off and released, from the
    # status timer, under the G-code mutex.
    def mcu_insert(chan, ready=True):
        def step(mod):
            mod.is_ready = ready
            mod.mcu_inserted |= 1 << (chan - 1)
            mod.last_status['ffs_channels_insert'] = mod.mcu_inserted
            mod._prefeed_inserted(mod.reactor.monotonic())
        return step
    head = {"mode": "mcu", "head_sensor": "temperature_sensor filamentValue"}
    log, mod, feeder, selector, st = run_mcu([mcu_insert(2)], head,
                                             head_at=150.)
    lines = [e[1] for e in log if e[0] == "gcode"]
    fwd = [float(l.split("MOVE=")[1].split()[0]) for l in lines
           if "STEPPER=ifs_feeder" in l and "MOVE=" in l]
    ok &= check("MCU pre-feed: stops near the toolhead sensor (150 mm)",
                fwd and 150. <= max(fwd) <= 175.)
    ok &= check("MCU pre-feed: then the 100 mm back off",
                abs(feeder.position(mod.reactor.monotonic()) + 100.) < 1.)
    ok &= check("MCU pre-feed: flag cleared, motors off, nothing loaded",
                mod.mcu_inserted == 0 and not feeder.enabled
                and not selector.enabled and mod.channel == 0
                and not any(e[0] == "info" and "failed" in e[1] for e in log))
    # The back off empties the toolhead sensor while idle_timeout says
    # "Printing": its runout is off during the pre-feed, on again after
    class Runout:
        sensor_enabled = True
    class HeadSwitch:
        runout_helper = Runout()
    seen = []
    def head_switch(mod):
        mod.printer.objects["filament_switch_sensor toolhead"] = HeadSwitch()
        inner = mod.gcode.handler
        def handler(script):
            if "STEPPER=ifs_feeder" in script and "MOVE=" in script:
                seen.append(HeadSwitch.runout_helper.sensor_enabled)
            inner(script)
        mod.gcode.handler = handler
    def settle(mod):
        mod.reactor.pause(mod.reactor.monotonic() + ifs.RUNOUT_SETTLE_TIME
                          + .5)
    log, mod, feeder, selector, st = run_mcu(
        [head_switch, mcu_insert(2), settle], head, head_at=20.)
    ok &= check("MCU pre-feed: toolhead runout off while it feeds",
                seen and not any(seen))
    ok &= check("MCU pre-feed: toolhead runout back on after",
                HeadSwitch.runout_helper.sensor_enabled is True)
    log, mod, feeder, selector, st = run_mcu([mcu_insert(2, ready=False)],
                                             head, head_at=20.)
    ok &= check("MCU pre-feed: nothing before klippy:ready, flag kept",
                not feeder.moves and mod.mcu_inserted == 2)
    for state in ("printing", "paused"):
        def print_state(mod, state=state):
            mod.printer.objects["print_stats"] = PrintStats(state)
        log, mod, feeder, selector, st = run_mcu(
            [print_state, mcu_insert(2)], head, head_at=20.)
        ok &= check("MCU pre-feed: nothing while the print is %s" % (state,),
                    not feeder.moves and mod.mcu_inserted == 2)
    def gcode_busy(mod):
        class Held(Mutex):
            def test(self):
                return True
        mod.gcode.get_mutex = lambda: Held()
    log, mod, feeder, selector, st = run_mcu([gcode_busy, mcu_insert(2)],
                                             head, head_at=20.)
    ok &= check("MCU pre-feed: waits while a G-code command runs",
                not feeder.moves and mod.mcu_inserted == 2)
    log, mod, feeder, selector, st = run_mcu([mcu_insert(2)], {"mode": "mcu"},
                                             head_at=20.)
    ok &= check("MCU pre-feed: no head_sensor: not fed, flag cleared",
                not feeder.moves and mod.mcu_inserted == 0
                and any(e[0] == "info" and "not pre-fed" in e[1] for e in log))
    def loaded(mod):
        mod.channel = 2
    log, mod, feeder, selector, st = run_mcu([loaded, mcu_insert(2)], head,
                                             head_at=0.)
    ok &= check("MCU pre-feed: the loaded channel is only acknowledged",
                not feeder.moves and mod.mcu_inserted == 0
                and mod.channel == 2)
    # The toolhead empty: its old filament is gone (loaded_gone below)
    log, mod, feeder, selector, st = run_mcu([loaded, mcu_insert(2)], head,
                                             head_at=20.)
    ok &= check("MCU pre-feed: loaded channel, empty toolhead: fed",
                feeder.moves and mod.mcu_inserted == 0 and mod.channel == 0)
    log, mod, feeder, selector, st = run_mcu([mcu_insert(2)], head,
                                             head_at=20., endstop=None)
    ok &= check("MCU pre-feed: a failure is reported, not raised",
                any(e[0] == "info" and "pre-feed channel 2 failed" in e[1]
                    for e in log)
                and not any(e[0] == "ifs-error" for e in log))
    ok &= check("MCU pre-feed: after a failure motors off, no retry",
                not feeder.enabled and not selector.enabled
                and mod.mcu_inserted == 0 and not mod.busy)
    log, mod, feeder, selector, st = run_mcu(
        [mcu_insert(2)], dict(head, prefeed_on_insert=False), head_at=20.)
    ok &= check("MCU pre-feed: off with prefeed_on_insert: False",
                not feeder.moves and mod.mcu_inserted == 2)

    # 19k. printer.ifs progress in MCU mode (host-tracked): a swap 1 -> 2
    # through its steps, then all clear. Lanes: slot 1's tip 15 mm past
    # the toolhead sensor, slot 2 parked at 0.
    fast = dict(head, unload_speed=1200, retract_speed=2400, load_speed=2400,
                push_speed=1200, push_length=10, purge_rounds=1)
    snaps = []
    def swap_lanes(mod):
        Lanes({1: 45., 2: 0.}, 30.).install(mod)
        snapshots(mod, snaps)
    log, mod, feeder, selector, st = run_mcu(
        [swap_lanes, ("IFS_SET_CHANNEL", {"CHANNEL": 1}),
         ("IFS_SWAP", {"CHANNEL": 2})], fast)
    steps = []
    for s in snaps:
        if not steps or steps[-1] != s:
            steps.append(s)
    def first(phase, activity, chan):
        for i, s in enumerate(steps):
            if s[1:4] == (phase, activity, chan):
                return i
        return None
    order = [first("cutting", "unloading", 1), first("homing", "homing", 0),
             first("selecting", "selecting", 1),
             first("unloading", "unloading", 1),
             first("selecting", "selecting", 2),
             first("feeding", "loading", 2), first("purging", "loading", 2),
             first("purging", "selecting", 2)]
    ok &= check("MCU progress: swap 1->2: cut, home, select, unload, feed, "
                "purge, release", ("ok", "IFS_SWAP") in log
                and None not in order and order == sorted(order))
    ok &= check("MCU progress: operation swap, target 2 all the way",
                all(s[0] == "swap" and s[4] == 2 for s in snaps[2:]))
    ok &= check("MCU progress: idle after: no operation, phase, target",
                st["operation"] == "" and st["phase"] == ""
                and st["target_channel"] == 0 and st["activity"] == "ready"
                and st["activity_channel"] == 0 and st["mode"] == "mcu"
                and st["channel"] == 2 and st["active_channel"] == 2)
    # 19k2. Auto-refill on Klipper firmware (Discord report #13): slot 1
    # ran out at the IFS (armed), its end has passed the toolhead sensor
    # (the runout): IFS_RUNOUT loads slot 3 with no cut and no unload.
    refill_out = {}
    def mcu_refill(mod):
        Lanes({3: 0.}, 30.).install(mod)
        inlets(mod, loaded=(2, 3))
        mod._query_status_mcu()
        mod.auto_refill = True
        mod._set_channel(1)
        for i, c in enumerate(("#FF0000", "#0000FF", "#FF0000", "#0000FF")):
            mod.materials[i] = {"type": "PLA", "color": c, "temp": None}
        mod.printer.objects["print_stats"] = PrintStats("printing")
        mod._check_refill(0.)
        refill_out["armed"] = mod.get_status(0.)["refill_pending"]
        inner = mod.gcode.handler
        def handler(script):
            inner(script)
            for line in script.split("\n"):
                cmd, _, rest = line.partition(" ")
                if cmd.startswith("IFS_") and cmd in mod.gcode.commands:
                    params = dict(kv.split("=", 1) for kv in rest.split())
                    mod.gcode.commands[cmd](GCmd(mod.printer.log, **params))
        mod.gcode.handler = handler
        snapshots(mod, refill_out.setdefault("snaps", []))
        mod.gcode.commands["IFS_RUNOUT"](GCmd(mod.printer.log))
        mod.gcode.handler = inner
        refill_out["note"] = mod.refill_note
    log, mod, feeder, selector, st = run_mcu([mcu_refill], fast)
    ok &= check("MCU refill at the runout: no cut, no unload, slot 3 in",
                refill_out["armed"] == {"slot": 1, "backup": 3}
                and not any(e[0] == "template" and e[1] in
                            ("cut_gcode", "unload_gcode") for e in log)
                and st["channel"] == 3 and st["refill_pending"] is None
                and "continued with slot 3" in refill_out["note"]
                and any(s[0] == "refill" for s in refill_out["snaps"]))

    # 19k3. The purge-out on Klipper firmware (issue #117): slot 1 empty at
    # its inlet, its strand in the toolhead; a print's swap to 2 purges it
    # out at the box, no cut or unload, then loads slot 2.
    mcu_po = {}
    def mcu_purge_out(mod):
        inlets(mod, loaded=(2, 3))
        mod._query_status_mcu()
        mod.printer.objects["print_stats"] = PrintStats("printing")
        mcu_po["head"] = PurgeOutHead(mod, 2)
        mod.printer.objects["query_adc"].adc[
            "temperature_sensor filamentValue"] = mcu_po["head"]
        mod._set_channel(1)
    log, mod, feeder, selector, st = run_mcu(
        [mcu_purge_out, ("IFS_SWAP", {"CHANNEL": 2})],
        dict(fast, find_settle=0))
    order = [e[1] for e in log if e[0] == "template"]
    ok &= check("MCU purge-out: 2 rounds at the box, no cut, slot 2 in",
                ("ok", "IFS_SWAP") in log and mcu_po["head"].rounds == 2
                and "cut_gcode" not in order and "unload_gcode" not in order
                and order[:2] == ["before_gcode", "purge_start_gcode"]
                and st["channel"] == 2)

    snaps = []
    def load_lanes(mod):
        Lanes({1: 0.}, 30.).install(mod)
        snapshots(mod, snaps)
    log, mod, feeder, selector, st = run_mcu(
        [load_lanes, ("IFS_LOAD", {"SLOT": 1})], fast)
    ok &= check("MCU progress: a load into an empty nozzle is 'load'",
                ("ok", "IFS_LOAD") in log and bool(snaps)
                and all(s[0] == "load" and s[4] == 1 for s in snaps))

    # 19l. Selecting is not loading: printer.ifs.channel (and
    # ifs_materials.loaded) only change when a load succeeds; active_channel
    # is where the selector points.
    snaps = []
    def snap_only(mod):
        snapshots(mod, snaps)
    log, mod, feeder, selector, st = run_mcu(
        [snap_only, ("IFS_SELECT", {"CHANNEL": 2})], head, head_at=20.)
    ok &= check("MCU select: channel stays 0, active_channel 2, nothing loaded",
                ("ok", "IFS_SELECT") in log and st["channel"] == 0
                and st["active_channel"] == 2
                and mod.materials_status()["loaded"] is None)
    ok &= check("MCU select: operation select, phase selecting, slot 2",
                ("select", "selecting", "selecting", 2, 2) in snaps)
    log, mod, feeder, selector, st = run_mcu(
        [("IFS_LOAD", {"SLOT": 1})],
        dict(head, load_length=40, load_retries=0), head_at=None)
    ok &= check("MCU failed load: nothing recorded as loaded",
                any(e[0] == "error" and e[1] == "IFS_LOAD" for e in log)
                and mod.channel == 0 and st["channel"] == 0)
    ok &= check("MCU failed load: driver_error for slot 1",
                st["activity"] == "driver_error" and st["error_channel"] == 1
                and "length limit" in st["error"])

    # 19m. IFS_EJECT of an idle slot in MCU mode: the loaded slot stays
    # loaded; the eject move runs under eject_timeout, not unload_timeout.
    log, mod, feeder, selector, st = run_mcu(
        [("IFS_SET_CHANNEL", {"CHANNEL": 1}), ("IFS_EJECT", {"SLOT": 3})],
        dict(head, eject_length=20, unload_timeout=.5, eject_timeout=10),
        head_at=20.)
    ok &= check("MCU eject idle slot 3: slot 1 stays loaded, selector at 3",
                ("ok", "IFS_EJECT") in log and st["channel"] == 1
                and st["active_channel"] == 3)
    ok &= check("MCU eject: 20 mm back under eject_timeout (1 s > 0.5 s)",
                abs(feeder.position(mod.reactor.monotonic()) + 20.) < .5)

    # 19n. IFS_RESET / IFS_RESET_DRIVER in MCU mode clear the error.
    for reset in ("IFS_RESET", "IFS_RESET_DRIVER"):
        before = {}
        def failed(mod):
            before.update(mod.get_status(mod.reactor.monotonic()))
        log, mod, feeder, selector, st = run_mcu(
            [("IFS_LOAD", {"SLOT": 2}), failed, (reset, {})],
            {"mode": "mcu", "head_sensor": "temperature_sensor filamentValue"},
            head_at=20., endstop=None)
        ok &= check("MCU %s: clears the error and driver_error" % (reset,),
                    before.get("error")
                    and before.get("activity") == "driver_error"
                    and before.get("error_channel") == 2
                    and st["error"] is None and st["error_channel"] == 0
                    and st["activity"] == "ready"
                    and st["active_channel"] == 0)

    # 19o. IFS_FEED / IFS_RETRACT in MCU mode select the slot first.
    log, mod, feeder, selector, st = run_mcu(
        [("IFS_FEED", {"CHANNEL": 3})], head, head_at=20.)
    lines = [e[1] for e in log if e[0] == "gcode"]
    sel = [i for i, l in enumerate(lines)
           if "STEPPER=ifs_selector" in l and "MOVE=20.48" in l]
    feed = [i for i, l in enumerate(lines)
            if "STEPPER=ifs_feeder" in l and "MOVE=" in l]
    ok &= check("MCU IFS_FEED: selector to slot 3 before the feeder moves",
                ("ok", "IFS_FEED") in log and bool(sel) and bool(feed)
                and sel[0] < feed[0] and st["active_channel"] == 3
                and st["channel"] == 0)
    log, mod, feeder, selector, st = run_mcu(
        [("IFS_RETRACT", {"CHANNEL": 2, "LENGTH": 10})], head, head_at=20.)
    ok &= check("MCU IFS_RETRACT: selector to slot 2, then 10 mm back",
                ("ok", "IFS_RETRACT") in log
                and abs(selector.position(mod.reactor.monotonic())
                        - 10.24) < .01
                and abs(feeder.position(mod.reactor.monotonic()) + 10.) < .5)

    # 19p. Background pre-feed: operation prefeed, the slot fed, then the
    # back off.
    snaps = []
    log, mod, feeder, selector, st = run_mcu(
        [snap_only, mcu_insert(2)], head, head_at=20.)
    moving = [s for s in snaps if s[2] in ("loading", "unloading")]
    ok &= check("MCU pre-feed progress: prefeed of slot 2, feed then back off",
                bool(moving) and all(s[0] == "prefeed" and s[3:] == (2, 2)
                                     for s in moving)
                and [s[2] for s in moving][0] == "loading"
                and [s[2] for s in moving][-1] == "unloading"
                and st["operation"] == "")

    # 19q. Slot presence in MCU mode follows the inlet sensors within half a
    # second (status_interval stays 5 s), also while an operation runs; a
    # spool going in is flagged as inserted.
    seen = {}
    def presence(mod):
        sensors = inlets(mod)
        mod.reactor.pause(mod.reactor.monotonic() + .4)
        sensors[2].temp = 500.
        t = mod.reactor.monotonic()
        while 2 not in mod.get_status(t)["loaded_channels"]:
            if mod.reactor.monotonic() - t > 3.:
                break
            mod.reactor.pause(mod.reactor.monotonic() + .02)
        seen["delay"] = mod.reactor.monotonic() - t
        seen["pending"] = mod.get_status(t)["pending_insert_channels"]
        mod.busy = True
        sensors[3].temp = 500.
        sensors[2].temp = 2048.
        mod.reactor.pause(mod.reactor.monotonic() + .5)
        seen["busy"] = mod.get_status(mod.reactor.monotonic())[
            "loaded_channels"]
        mod.busy = False
    log, mod, feeder, selector, st = run_mcu(
        [presence], {"mode": "mcu", "status_interval": 5,
                     "presence_interval": .25}, head_at=20.)
    ok &= check("MCU presence: a new spool shows within 0.5 s, as inserted",
                seen.get("delay", 9.) <= .5 and seen.get("pending") == [2])
    ok &= check("MCU presence: also while an operation runs",
                seen.get("busy") == [3])

    # 19r. Swap tuning in MCU mode: each slot's load distance from the
    # feeder moves (lanes: sensor 30 mm ahead, tips at 0); no speed sweep,
    # no tube test (no stall detection); lanes parked at a swap's speeds.
    measured = {}
    def measure(mod):
        lanes = Lanes({1: 0.}, 30.)
        lanes.install(mod)
        mod._select(1)
        measured["reached"] = mod._feed_until_head(1, 200., 1200., "measure")
        lanes.update()
        measured["fed"], measured["tip"] = mod.last_feed, lanes.tips[1]
    log, mod, feeder, selector, st = run_mcu([measure], head)
    ok &= check("MCU measured feed: mm at the sensor, not the overshoot",
                measured.get("reached")
                and abs(measured.get("fed", 0.) - 30.) <= 1.5
                and measured.get("tip", 0.) >= 35.)
    tune = dict(head, retract_length=50)
    def tune_lanes(mod):
        Lanes({1: 0., 2: 0.}, 30.).install(mod)
        inlets(mod, (1, 2))
    log, mod, feeder, selector, st = run_mcu(
        [tune_lanes, ("IFS_TUNE", {"TUBE": 1})], tune)
    dists = mod.tuned["load_dist"]
    ok &= check("MCU IFS_TUNE: runs without a serial link",
                ("ok", "IFS_TUNE") in log and mod.fd is None)
    ok &= check("MCU IFS_TUNE: load distance 50-60 mm for slots 1 and 2",
                all(d is not None and 49. <= d <= 61.5 for d in dists[:2])
                and dists[2] is None and dists[3] is None)
    ok &= check("MCU IFS_TUNE: no speed sweep, no tube test, says so",
                mod.tuned["speed"] is None and mod.tuned["tube_unload"] is None
                and any(e[0] == "info" and "no stall detection" in e[1]
                        for e in log)
                and not any(e[0] == "gcode" and "SPEED=25 " in e[1]
                            for e in log))
    ok &= check("MCU IFS_TUNE: status flush field, tuning not running",
                "flush" in st["tune"] and st["tune"]["running"] is False
                and st["operation"] == "")
    def unload_lanes(mod):
        Lanes({1: 45., 2: 0.}, 30.).install(mod)
        inlets(mod, (1, 2))
    log, mod, feeder, selector, st = run_mcu(
        [unload_lanes, ("IFS_SET_CHANNEL", {"CHANNEL": 1}),
         ("IFS_TUNE_UNLOAD", {})], tune)
    ok &= check("MCU IFS_TUNE_UNLOAD: sensor clear 15 mm in -> 25-27 mm",
                ("ok", "IFS_TUNE_UNLOAD") in log
                and 25. <= (mod.tuned["unload_dist"] or 0) <= 27.
                and st["channel"] == 0)
    recovered = {}
    def recover(mod):
        lanes = Lanes({1: 40.}, 30.)
        lanes.install(mod)
        mod._select(1)
        mod.last_feed = 40.
        mod._tune_recover(1)
        lanes.update()
        recovered["tip"] = lanes.tips[1]
    log, mod, feeder, selector, st = run_mcu([recover], tune)
    ok &= check("MCU tune recovery: no F15, the lane is parked",
                recovered.get("tip", 99.) < 30.)

    # 19s. The push in MCU mode: feeder and extruder steps start together
    # (SYNC=0, then a bare SYNC=1 waits for both), not one after the other.
    def push(mod):
        mod._push(1)
    log, mod, feeder, selector, st = run_mcu(
        [push], dict(head, push_length=10, push_speed=600))
    lines = [e[1] for e in log if e[0] == "gcode"]
    ok &= check("MCU push: SYNC=0 feeder step, G1 E, SYNC=1, feeder off",
                "MANUAL_STEPPER STEPPER=ifs_feeder MOVE=5 SPEED=10 ACCEL=500 "
                "SYNC=0\nM83\nG1 E5 F600\nMANUAL_STEPPER STEPPER=ifs_feeder "
                "SYNC=1" in lines and not feeder.enabled
                and abs(feeder.position(mod.reactor.monotonic()) - 10.) < .01)

    # 19t. The unload in MCU mode: unload_gcode does not retract (RETRACT=0);
    # the extruder retracts here, step by step with the feeder, and stops
    # with it when the sensor clears (a G1 E queued first would run before
    # any feeder move). Lanes: sensor at 30 mm, the tip 15 mm past it.
    def e_moves(log):
        # The extruder mm of every G1 E line the module ran
        out = []
        for e in log:
            if e[0] != "gcode":
                continue
            for line in e[1].split("\n"):
                if line.startswith("G1 E"):
                    out.append(float(line.split()[1][1:]))
        return out
    def unload_lane(tip):
        def setup(mod):
            Lanes({1: tip}, 30.).install(mod)
            inlets(mod, (1,))
        return setup
    unload_opts = dict(head, unload_speed=600)
    log, mod, feeder, selector, st = run_mcu(
        [unload_lane(45.), ("IFS_SET_CHANNEL", {"CHANNEL": 1}),
         ("IFS_UNLOAD", {})], unload_opts)
    tmpl = [e[2] for e in log if e[:2] == ("template", "unload_gcode")]
    lines = [e[1] for e in log if e[0] == "gcode"]
    joint = [l for l in lines if "SYNC=0\nM83\nG1 E-" in l]
    pulls = [l for l in lines if l.startswith("MANUAL_STEPPER STEPPER=ifs_feeder MOVE=-")]
    ex = e_moves(log)
    ok &= check("MCU unload: unload_gcode gets RETRACT=0, LENGTH 60",
                ("ok", "IFS_UNLOAD") in log and len(tmpl) == 1
                and tmpl[0].get("RETRACT") == 0 and tmpl[0].get("LENGTH") == 60.)
    ok &= check("MCU unload: feeder and extruder retract together in steps",
                "MANUAL_STEPPER STEPPER=ifs_feeder MOVE=-5 SPEED=10 ACCEL=500 "
                "SYNC=0\nM83\nG1 E-5 F600\nMANUAL_STEPPER STEPPER=ifs_feeder "
                "SYNC=1" in lines and joint and all(x < 0 for x in ex))
    ok &= check("MCU unload: the extruder stops with the sensor (<= 25 mm, "
                "not the full 60)",
                ex and 15. <= -sum(ex) <= 25.)
    ok &= check("MCU unload: the tube pull-back after it is feeder only",
                pulls and len(pulls) > 0 and st["channel"] == 0)
    # The same joint pull while tuning: the measured length is strand travel
    log, mod, feeder, selector, st = run_mcu(
        [unload_lane(45.), ("IFS_SET_CHANNEL", {"CHANNEL": 1}),
         ("IFS_TUNE_UNLOAD", {})], dict(unload_opts, retract_length=50))
    tmpl = [e[2] for e in log if e[:2] == ("template", "unload_gcode")]
    ex = e_moves(log)
    ok &= check("MCU IFS_TUNE_UNLOAD: joint pull too, 25-27 mm saved",
                ("ok", "IFS_TUNE_UNLOAD") in log and tmpl
                and tmpl[0].get("RETRACT") == 0
                and 25. <= (mod.tuned["unload_dist"] or 0) <= 27.
                and ex and 15. <= -sum(ex) <= 25.)
    # A swap with that tuned length clears the sensor within it
    def tuned_26(mod):
        mod.tuned["unload_dist"] = 26.
    def swap_lanes(mod):
        Lanes({1: 45., 2: 0.}, 30.).install(mod)
        inlets(mod, (1, 2))
    log, mod, feeder, selector, st = run_mcu(
        [swap_lanes, tuned_26, ("IFS_SET_CHANNEL", {"CHANNEL": 1}),
         ("IFS_SWAP", {"CHANNEL": 2})],
        dict(unload_opts, purge_rounds=1, push_length=10))
    tmpl = [e[2] for e in log if e[:2] == ("template", "unload_gcode")]
    ok &= check("MCU tuned swap: unload LENGTH 26, joint pull, swap done",
                ("ok", "IFS_SWAP") in log and tmpl
                and tmpl[0].get("LENGTH") == 26. and tmpl[0].get("RETRACT") == 0
                and st["channel"] == 2)
    # Too short a length: the sensor never clears -> the error, the
    # channel still recorded
    def tuned_10(mod):
        mod.tuned["unload_dist"] = 10.
    log, mod, feeder, selector, st = run_mcu(
        [unload_lane(45.), tuned_10, ("IFS_SET_CHANNEL", {"CHANNEL": 1}),
         ("IFS_UNLOAD", {})], unload_opts)
    ok &= check("MCU unload too short: 'filament still in the toolhead'",
                any(e[0] in ("error", "ifs-error") and e[1] == "IFS_UNLOAD"
                    and "filament still in the toolhead" in e[2] for e in log)
                and st["channel"] == 1 and -sum(e_moves(log)) <= 20.)
    # No head sensor: the full length, extruder and feeder together
    log, mod, feeder, selector, st = run_mcu(
        [("IFS_SET_CHANNEL", {"CHANNEL": 1}), ("IFS_UNLOAD", {})],
        {"mode": "mcu", "unload_speed": 600})
    ex = e_moves(log)
    ok &= check("MCU unload without a head sensor: joint pull of LENGTH",
                ("ok", "IFS_UNLOAD") in log and abs(-sum(ex) - 60.) < .01
                and not feeder.enabled)

    # 19u. IFS_FIND_HEAD_SLOT in MCU mode, the lane model with the
    # extruder: sensor 30, gears 40, slot 2's strand cut at 50 (the cut
    # template's E-5 is not modelled here: 50). The extruder alone, then
    # the lanes one by one, feeder only.
    find_lanes = {}
    def find_setup(tips, sensor, gears):
        def setup(mod):
            find_lanes["l"] = Lanes(tips, sensor, gears)
            find_lanes["l"].install(mod)
            inlets(mod, (1, 2, 4))
        return setup
    mcu_find = dict(unload_opts, unload_length=25, retract_length=20,
                    find_settle=.05)
    log, mod, feeder, selector, st = run_mcu(
        [find_setup({1: 0., 2: 50., 4: 0.}, 30., 40.),
         ("IFS_FIND_HEAD_SLOT", {})], mcu_find)
    find_lanes["l"].update()
    tips = find_lanes["l"].tips
    sel = [e[1] for e in log if e[0] == "gcode" and e[1].startswith(
        "MANUAL_STEPPER STEPPER=ifs_selector ENABLE=1 MOVE=")]
    first_feeder = next(i for i, e in enumerate(log) if e[0] == "gcode"
                        and "STEPPER=ifs_feeder MOVE=" in e[1])
    ex_before = [m for e in log[:first_feeder] if e[0] == "gcode"
                 for m in extruder_moves(e[1])]
    ok &= check("MCU find: extruder alone 25 mm first (lane released)",
                ex_before == [-5.] * 5
                and sel and sel[0].split("MOVE=")[1].split()[0] == "5.12")
    ok &= check("MCU find: slot 1 pulled and fed back, slot 2 found, unloaded",
                ("ok", "IFS_FIND_HEAD_SLOT") in log and mod.head_found == 2
                and st["channel"] == 0 and abs(tips[1]) < 1.
                and tips[2] < 30. and tips[4] == 0.)
    ok &= check("MCU find: selects slot 1, then 2; slot 4 never",
                [l.split("MOVE=")[1].split()[0] for l in sel][1:3]
                == ["0.00", "10.24"]
                and not any("MOVE=30.72" in l for l in sel))
    # Sensor between the gears (25) and the cutter: the extruder alone
    # clears it; the strand goes back, the slot is to be named, no lane
    # moved
    log, mod, feeder, selector, st = run_mcu(
        [find_setup({1: 0., 2: 50., 4: 0.}, 35., 25.),
         ("IFS_FIND_HEAD_SLOT", {})], mcu_find)
    find_lanes["l"].update()
    tips = find_lanes["l"].tips
    err = [e for e in log if e[0] in ("error", "ifs-error")
           and e[1] == "IFS_FIND_HEAD_SLOT"]
    ok &= check("MCU find, sensor below the gears: name the slot, strand back",
                err and "name the slot" in err[0][2] and mod.head_found == 0
                and st["find_result"] == "pick" and tips[2] >= 35.
                and tips[1] == 0. and tips[4] == 0.
                and not any(e[0] == "gcode" and "STEPPER=ifs_feeder MOVE="
                            in e[1] for e in log))
    # IFS_STOP during a find (the wizard's abort): it ends between moves
    def stop_soon(mod):
        stop_after(1.5, mod)
    log, mod, feeder, selector, st = run_mcu(
        [find_setup({1: 0., 2: 50., 4: 0.}, 30., 40.), stop_soon,
         ("IFS_FIND_HEAD_SLOT", {})], mcu_find)
    err = [e for e in log if e[0] in ("error", "ifs-error")
           and e[1] == "IFS_FIND_HEAD_SLOT"]
    ok &= check("MCU find: IFS_STOP ends it, abort_gcode, nothing recorded",
                err and "stopped by IFS_STOP" in err[0][2]
                and mod.head_found == 0 and st["channel"] == 0
                and st["find_result"] == "error" and mod.find_open
                and any(e[:2] == ("template", "abort_gcode") for e in log)
                and not feeder.enabled)

    # 19z. The status light (MCU mode): [output_pin _ifs_led_red] and
    # [output_pin _ifs_led_green] from generic-flashforge-ifs.cfg, driven
    # through output_pin's request queue, only on a change.
    class FakePin:
        """An output_pin: gcrq.send_async_request(value) records it."""
        def __init__(self):
            self.sent, self.gcrq = [], self
        def send_async_request(self, value, print_time=None):
            self.sent.append(value)
    def led_objects(**extra):
        pins = {"red": FakePin(), "green": FakePin()}
        objs = {ifs.LED_RED: pins["red"], ifs.LED_GREEN: pins["green"]}
        objs.update(extra)
        return pins, objs
    def wait(seconds):
        def step(mod):
            mod.reactor.pause(mod.reactor.monotonic() + seconds)
        return step
    def ready(mod):
        mod.is_ready = True
        mod._led_setup()
    seen = {}
    def mark(name, pins):
        def step(mod):
            seen[name] = (list(pins["red"].sent), list(pins["green"].sent),
                          mod.led_timer is not None)
        return step
    pins, objs = led_objects(save_variables=SaveVariables())
    def busy(on):
        def step(mod):
            mod.busy = on
        return step
    def fail(mod):
        mod.error = "IFS: load failed"
    log, mod, feeder, selector, st = run_mcu(
        [mark("start", pins), ready, wait(.7), mark("ready", pins),
         wait(1.2), mark("idle", pins),
         busy(True), wait(2.1), mark("busy", pins), busy(False), fail,
         wait(.7), mark("error", pins), wait(1.2), mark("error2", pins),
         ("IFS_RESET", {}), wait(.7), mark("reset", pins),
         ("IFS_LED", {"ENABLE": 0}), mark("off", pins), busy(True), wait(1.2),
         mark("off2", pins), busy(False), ("IFS_LED", {}),
         ("IFS_LED", {"ENABLE": 1}), wait(.7), mark("on", pins)],
        {"mode": "mcu"}, objects=objs)
    ok &= check("MCU light: both off until ready, nothing sent",
                seen["start"] == ([], [], False))
    ok &= check("MCU light: ready and idle: green on, red off",
                seen["ready"][:2] == ([], [1.]))
    ok &= check("MCU light: idle: nothing sent again while it stays",
                seen["idle"][:2] == ([], [1.]))
    blink = seen["busy"][1][1:]
    ok &= check("MCU light: busy: green blinks (on/off every 0.5 s)",
                len(blink) >= 3 and seen["busy"][0] == []
                and all(a != b for a, b in zip(blink, blink[1:])))
    ok &= check("MCU light: error: red on, green off",
                seen["error"][0] == [1.] and seen["error"][1][-1] == 0.)
    ok &= check("MCU light: error: stays red, nothing sent again",
                seen["error2"][:2] == seen["error"][:2])
    ok &= check("MCU light: IFS_RESET clears it: green again",
                seen["reset"][0] == [1., 0.] and seen["reset"][1][-1] == 1.)
    ok &= check("MCU light: IFS_LED ENABLE=0: both off, no timer, saved",
                seen["off"][0][-1] == 0. and seen["off"][1][-1] == 0.
                and not seen["off"][2]
                and ("gcode", 'SAVE_VARIABLE VARIABLE=ifs_led VALUE="False"')
                in log)
    ok &= check("MCU light: switched off: no updates while busy",
                seen["off2"][:2] == seen["off"][:2])
    ok &= check("MCU light: IFS_LED shows the setting",
                ("info", "IFS: status light off, screen awake") in log)
    ok &= check("MCU light: IFS_LED ENABLE=1: green again, saved",
                seen["on"][1][-1] == 1. and seen["on"][2]
                and ("gcode", 'SAVE_VARIABLE VARIABLE=ifs_led VALUE="True"')
                in log and ("info", "IFS: status light on, screen awake") in log)
    # Screen asleep (IFS_LED SLEEP=1, from HelixScreen): off while idle,
    # green in a print, blinking while busy, red always; ENABLE=0 wins
    pins, objs = led_objects(save_variables=SaveVariables())
    def printing(state):
        def step(mod):
            mod.printer.objects["print_stats"] = PrintStats(state)
        return step
    def last(name):
        return seen[name][0][-1:] + seen[name][1][-1:]
    log, mod, feeder, selector, st = run_mcu(
        [ready, wait(.7), mark("awake", pins),
         ("IFS_LED", {"SLEEP": 1}), wait(.7), mark("asleep", pins),
         ("IFS_LED", {}), printing("printing"), wait(.7),
         mark("sleep-print", pins), printing("paused"), wait(.7),
         mark("sleep-paused", pins), printing("complete"), wait(.7),
         mark("sleep-done", pins),
         busy(True), wait(1.6), mark("sleep-busy", pins), busy(False), fail,
         wait(.7), mark("sleep-error", pins), ("IFS_RESET", {}), wait(.7),
         mark("sleep-reset", pins), ("IFS_LED", {"SLEEP": 0}), wait(.7),
         mark("woke", pins), ("IFS_LED", {"SLEEP": 1}), fail,
         ("IFS_LED", {"ENABLE": 0}), wait(.7), mark("sleep-off", pins),
         printing("printing"), busy(True), wait(1.2),
         mark("sleep-off2", pins), busy(False)],
        {"mode": "mcu"}, objects=objs)
    ok &= check("MCU light: screen asleep, idle: both off",
                last("awake") == [1.] and seen["asleep"][1][-1] == 0.
                and seen["asleep"][0] == [])
    ok &= check("MCU light: IFS_LED shows the sleep flag",
                ("info", "IFS: status light on, screen asleep") in log)
    ok &= check("MCU light: screen asleep, printing or paused: green",
                seen["sleep-print"][1][-1] == 1.
                and seen["sleep-paused"][1][-1] == 1.
                and seen["sleep-paused"][1] == seen["sleep-print"][1])
    ok &= check("MCU light: screen asleep, print over: off again",
                seen["sleep-done"][1][-1] == 0.)
    blink = seen["sleep-busy"][1][len(seen["sleep-done"][1]):]
    ok &= check("MCU light: screen asleep, busy: green blinks",
                len(blink) >= 2
                and all(a != b for a, b in zip(blink, blink[1:])))
    ok &= check("MCU light: screen asleep, error: red",
                seen["sleep-error"][0][-1] == 1.
                and seen["sleep-error"][1][-1] == 0.)
    ok &= check("MCU light: screen asleep, error cleared: off",
                seen["sleep-reset"][0][-1] == 0.
                and seen["sleep-reset"][1][-1] == 0.)
    ok &= check("MCU light: screen awake again: green",
                seen["woke"][1][-1] == 1.)
    ok &= check("MCU light: ENABLE=0 wins over an error and a print",
                last("sleep-off") == [0., 0.] and not seen["sleep-off"][2]
                and seen["sleep-off2"][:2] == seen["sleep-off"][:2])
    ok &= check("MCU light: SLEEP is not saved",
                not any(e[0] == "gcode" and "SAVE_VARIABLE" in e[1]
                        and "sleep" in e[1].lower() for e in log))
    # Saved off (ifs_led False): nothing sent after ready, no timer
    pins, objs = led_objects(save_variables=SaveVariables({"ifs_led": False}))
    log, mod, feeder, selector, st = run_mcu(
        [ready, wait(1.2), mark("saved", pins)], {"mode": "mcu"},
        objects=objs)
    ok &= check("MCU light: saved off: stays off after a restart",
                seen["saved"] == ([], [], False) and not mod.led_enabled)
    # A failed load: green blinks while it runs, then red
    pins, objs = led_objects()
    log, mod, feeder, selector, st = run_mcu(
        [ready, wait(.7), ("IFS_LOAD", {"SLOT": 2}), wait(.7),
         mark("failed", pins)], {"mode": "mcu", "head_sensor": "temperature_sensor filamentValue"},
        head_at=20., endstop=None,
        objects=objs)
    ok &= check("MCU light: failed load: blinked, then red",
                any(e[0] in ("error", "ifs-error") for e in log)
                and 0. in seen["failed"][1][1:]
                and seen["failed"][0] == [1.]
                and seen["failed"][1][-1] == 0.)
    # No pins (a config without them): nothing to do, IFS_LED says so
    log, mod, feeder, selector, st = run_mcu(
        [ready, wait(.7), ("IFS_LED", {})], {"mode": "mcu"})
    ok &= check("MCU light: no pins: no timer, IFS_LED says so",
                mod.led_pins is None and mod.led_timer is None
                and ("info", "IFS: status light on, screen awake (no status "
                     "light pins in the config)") in log)
    # Stock firmware (serial mode): the pins are not touched
    pins, objs = led_objects()
    log, mod, feeder, selector, st = run_mcu(
        [ready, wait(.7), mark("stock", pins)], {"mode": "serial"},
        objects=objs)
    ok &= check("MCU light: stock firmware: pins left alone",
                seen["stock"] == ([], [], False) and mod.led_pins is None)

    ok &= port_findings()
    ok &= issue_131_133()
    ok &= discord_17()
    ok &= loaded_gone(serial=True)
    ok &= loaded_gone(serial=False)
    ok &= swapped_while_off(serial=True)
    ok &= swapped_while_off(serial=False)
    ok &= empty_since_start(serial=False)
    ok &= empty_since_start(serial=True)
    ok &= cable_out()
    ok &= ran_out(serial=True)
    ok &= ran_out(serial=False)
    ok &= print_faults(serial=True)
    ok &= print_faults(serial=False)
    ok &= first_line_splitter()
    ok &= way_blocked_serial()
    ok &= way_blocked_mcu()
    ok &= pull_jam()
    ok &= set_speeds()
    ok &= standard_moves()
    ok &= feed_faults()

    print("%d passed, %d failed" % (RESULTS["PASS"], RESULTS["FAIL"]))
    # Off when a plugin drives the IFS (plugin.json owns_ifs, its
    # plugin.cfg sets enable: False): no object, the section's options
    # (templates in local.cfg) all read so Klipper accepts them.
    class Reading(Config):
        def get(self, name, default=None):
            self.read = getattr(self, 'read', set()) | {name}
            return Config.get(self, name, default)
    off = Reading(None, {"enable": False, "load_length": "900",
                         "purge_gcode": "G1 E1"})
    ok &= check("enable False: no ifs object, every option read",
                ifs.load_config(off) is None
                and off.read >= {"load_length", "purge_gcode"})

    print("%s in %.1fs" % ("ALL PASS" if ok else "FAILURES", time.time() - t0))
    sys.exit(0 if ok else 1)

class KlippySaves:
    """SAVE_VARIABLE as Klipper's save_variables runs it, in reactor time:
    copy the variables, add the new one, write the file (the executor: the
    caller pauses), read the file back (the executor again). install()
    puts it behind the module's G-code and gives the G-code a real reactor
    mutex, held by the commands cmd() runs, as Klipper's G-code mutex."""
    def __init__(self, mod, variables):
        self.mod, self.react = mod, mod.reactor
        self.sv = SaveVariables(variables)
        self.file = dict(variables)
        mod.printer.objects["save_variables"] = self.sv
        self.mutex = self.react.mutex()
        gcode = mod.gcode
        gcode.get_mutex = lambda: self.mutex
        inner = gcode.handler
        def handler(script):
            if script.startswith("SAVE_VARIABLE"):
                self.save(*save_variable(script))
            elif inner is not None:
                inner(script)
        gcode.handler = handler
    def save(self, name, value):
        new = dict(self.sv.allVariables)
        new[name] = value
        self.react.pause(self.react.monotonic() + .05)     # the write
        self.file = new
        self.react.pause(self.react.monotonic() + .05)     # the read back
        self.sv.allVariables = dict(self.file)
    def cmd(self, script):
        """A G-code command from another client (a macro's SAVE_VARIABLE),
        started now, under the G-code mutex."""
        def run(eventtime):
            with self.mutex:
                self.mod.gcode.run_script_from_command(script)
        self.react.register_callback(run)

def issue_131_133():
    """IFS_PURGE_TEST's heaters off on a failure (issue #131), a select
    into the IFS fault state and the RESUME check after a swap that failed
    in a print (issue #133)."""
    ok = True
    # #133: a select into the fault state (127) is tried once more after
    # F15, and doesn't wait the whole select_timeout
    t = time.time()
    log, st, wire = run_case(None, ["--fail-select", "1"], [
        ("IFS_SELECT", {"CHANNEL": 2})], {"select_timeout": 10})
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    ok &= check("#133: select fault once: F15, F24 again, selected",
                ("ok", "IFS_SELECT") in log
                and [x for x in sent if x in ("F24 C2", "F15")]
                == ["F24 C2", "F15", "F24 C2"]
                and time.time() - t < 5)
    retry = ("info", "IFS: selecting slot 2 failed (IFS fault, state 127); "
             "resetting the IFS and trying again (1 of 1)")
    ok &= check("#133: ... the retry on the console, once, no error",
                log.count(retry) == 1
                and not [e for e in log if e[0] == "error"])
    t = time.time()
    log, st, wire = run_case(None, ["--fail-select", "2"], [
        ("IFS_SELECT", {"CHANNEL": 2})], {"select_timeout": 10})
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    errs = [e for e in log if e[0] == "error"]
    ok &= check("#133: select fault twice: 'IFS fault on slot 2' at once",
                errs and "select channel 2: IFS fault on slot 2" in errs[0][2]
                and "timed out" not in errs[0][2]
                and sent.count("F24 C2") == 2 and time.time() - t < 5)
    ok &= check("#133: ... its one retry on the console, once",
                log.count(retry) == 1)
    ok &= check("#133: ... a driver error, slot 2", st["error_channel"] == 2
                and st["activity"] == "driver_error")
    # The report: a swap 4 -> 3 in a print, the unload of 4 (after the
    # cut) selects channel 4 into the fault state
    ps = PrintStats("printing")
    pr = PauseResume()
    def resume(force=None):
        def step(mod):
            gcmd = GCmd(mod.gcode.log, **({"FORCE": force}
                                          if force is not None else {}))
            try:
                mod.cmd_RESUME_CHECK(gcmd)
                mod.gcode.log.append(("resume", "ok", mod.resume_needs))
            except CommandError as e:
                mod.gcode.log.append(("resume", str(e), mod.resume_needs))
        return step
    def paused(mod):
        ps.state, pr.paused = "paused", True
    log, st, wire = run_case(None, ["--fail-select", "2"], [
        ("IFS_SET_CHANNEL", {"CHANNEL": 4}),
        ("IFS_SWAP", {"CHANNEL": 3}), paused, resume(), resume(),
        resume(force=1), resume()],
        {"select_timeout": 10},
        objects={"print_stats": ps, "pause_resume": pr})
    errs = [e for e in log if e[0] == "error"]
    res = [e for e in log if e[0] == "resume"]
    ok &= check("#133: swap 4 -> 3 fails on slot 4 at once",
                errs and errs[0][1] == "IFS_SWAP"
                and "IFS fault on slot 4" in errs[0][2])
    ok &= check("#133: RESUME refused, slot 3 named, FORCE=1 told",
                len(res) == 4 and res[0][2] == 3
                and res[0][1].startswith(
                    "RESUME refused: the colour change to slot 3 failed")
                and "slot 4 is still recorded in the toolhead" in res[0][1]
                and "IFS_LOAD SLOT=3" in res[0][1]
                and "RESUME FORCE=1" in res[0][1])
    ok &= check("#133: refused again, FORCE=1 resumes and clears it",
                res[1][1] == res[0][1] and res[2][1:] == ("ok", 0)
                and res[3][1:] == ("ok", 0)
                and ("info", "IFS: resuming with FORCE=1, although slot 3 "
                     "is not loaded") in log)
    # Cleared by a later load (any slot), by naming the slot loaded, and
    # by the print's end; not set outside a print
    def fail_then(*steps):
        return [("IFS_SET_CHANNEL", {"CHANNEL": 4}),
                ("IFS_SWAP", {"CHANNEL": 3}), paused] + list(steps)
    seen = {}
    def note(key):
        def step(mod):
            seen[key] = mod.resume_needs
        return step
    ps.state, pr.paused = "printing", False
    log, st, wire = run_case(None, ["--fail-select", "2"], fail_then(
        note("set"), ("IFS_LOAD", {"SLOT": 2}), note("load"), resume()),
        {"select_timeout": 10},
        objects={"print_stats": ps, "pause_resume": pr})
    ok &= check("#133: a later load of another slot clears it",
                seen.get("set") == 3 and seen.get("load") == 0
                and ("resume", "ok", 0) in log)
    ps.state, pr.paused = "printing", False
    log, st, wire = run_case(None, ["--fail-select", "2"], fail_then(
        ("IFS_SET_CHANNEL", {"CHANNEL": 2}), note("other"),
        ("IFS_SET_CHANNEL", {"CHANNEL": 3}), note("named"), resume()),
        {"select_timeout": 10},
        objects={"print_stats": ps, "pause_resume": pr})
    ok &= check("#133: IFS_SET_CHANNEL: another slot keeps it, slot 3 clears",
                seen.get("other") == 3 and seen.get("named") == 0
                and ("resume", "ok", 0) in log)
    ps.state, pr.paused = "printing", False
    def cancel(mod):
        mod._note_print_state("paused")
        ps.state = "cancelled"
        mod._note_print_state("cancelled")
    log, st, wire = run_case(None, ["--fail-select", "2"], fail_then(
        note("before"), cancel, note("after")), {"select_timeout": 10},
        objects={"print_stats": ps, "pause_resume": pr})
    ok &= check("#133: the print's end (cancel) clears it",
                seen.get("before") == 3 and seen.get("after") == 0)
    log, st, wire = run_case(None, ["--fail-select", "2"], [
        ("IFS_SET_CHANNEL", {"CHANNEL": 4}),
        ("IFS_SWAP", {"CHANNEL": 3}), note("idle"), resume()],
        {"select_timeout": 10},
        objects={"print_stats": PrintStats("standby")})
    ok &= check("#133: a failed swap outside a print: no check",
                seen.get("idle") == 0 and ("resume", "ok", 0) in log)
    # #131: _IFS_HEAT_GUARD runs the macro with the other parameters; a
    # failure turns the nozzle and bed heaters off, then the error
    def failing(mod):
        def handler(script):
            if script.startswith("_IFS_PURGE_TEST_RUN"):
                raise CommandError("IFS: load channel 2 faulted (stall 2)")
        mod.gcode.handler = handler
    def guard(**params):
        def step(mod):
            try:
                mod.cmd_HEAT_GUARD(GCmd(mod.gcode.log, **params))
                mod.gcode.log.append(("guard", "ok"))
            except CommandError as e:
                mod.gcode.log.append(("guard", str(e)))
        return step
    log, st, wire = run_case(None, [], [
        guard(MACRO="_ifs_purge_test_run", FROM=1, TO=2, STEP=10.0),
        failing, guard(MACRO="_IFS_PURGE_TEST_RUN", FROM=1, TO=2)])
    gc = [e[1] for e in log if e[0] == "gcode"]
    ok &= check("#131: heat guard: the macro with its parameters",
                gc[0] == "_IFS_PURGE_TEST_RUN FROM=1 STEP=10.0 TO=2"
                and ("guard", "ok") in log)
    ok &= check("#131: heat guard: a failure: heaters off, then the error",
                gc[1:] == ["_IFS_PURGE_TEST_RUN FROM=1 TO=2",
                           "M104 S0\nM140 S0"]
                and ("info", "IFS: _IFS_PURGE_TEST_RUN stopped: nozzle and "
                     "bed heaters off") in log
                and ("guard", "IFS: load channel 2 faulted (stall 2)") in log)
    return ok

def discord_17():
    """Discord report #17: a load that fails after the IFS fed the lane
    pulls it back before the error, so its tip doesn't stay in the merge
    where the next slot's load jams on it."""
    ok = True
    state = os.path.join(tempfile.gettempdir(),
                         "fake-ifs-%d.state" % os.getpid())
    seen = {}
    def tips(key):
        def step(mod):
            with open(state) as f:
                seen[key] = json.load(f)["tips"]
        return step
    def moves(wire):
        return [w[3:] for w in wire if w.startswith("-> ")
                and w[3:].split()[0] in ("F10", "F11", "F15", "F24", "F112")]
    opts = {"load_retries": 0, "unload_length": 30, "retract_length": 40,
            "unload_speed": 1200, "load_timeout": 10, "unload_timeout": 10,
            "select_timeout": 5}
    jam = ["--sensor-dist", "60", "--merge", "30", "--max-speed", "1800",
           "--tips", "0,0,15,0"]
    # T1: slot 3 fed too fast stalls past the merge (35 mm): pulled back
    # the unload and tube lengths (the toolhead sensor is clear), so slot
    # 4 loads past the merge. Before: the error with slot 3 left at 35 mm,
    # and slot 4 jammed on it.
    log, st, wire = run_case(None, [], [
        ("IFS_FEED", {"CHANNEL": 3, "SPEED": 2400}), tips("t1"),
        ("IFS_FEED", {"CHANNEL": 4})], opts, physics=jam)
    errs = [e for e in log if e[0] == "error"]
    sent = moves(wire)
    ok &= check("#17 T1: stalled load: F15, F11 C3 L70 S1200, then error",
                sent[:3] == ["F10 C3 L1000 S2400", "F15", "F11 C3 L70 S1200"]
                and errs and errs[0][1] == "IFS_FEED"
                and errs[0][2] == "IFS: load channel 3 faulted (stall 4); "
                "slot 3 pulled back")
    ok &= check("#17 T1: slot 3's tip out of the merge (below 30 mm)",
                "t1" in seen and seen["t1"][2] < 30.)
    ok &= check("#17 T1: slot 4 then loads",
                ("ok", "IFS_FEED") in log and "F10 C4 L1000 S1200" in sent
                and len(errs) == 1 and st["error"] is None)
    # T2: the IFS refuses F112 at the toolhead sensor and latches a fault
    # (his log): F15, pulled until the sensor clears, then the tube length
    log, st, wire = run_case(None, ["--fail-stop", "1"], [
        ("IFS_FEED", {"CHANNEL": 3}), tips("t2"),
        ("IFS_FEED", {"CHANNEL": 4})], opts,
        physics=["--sensor-dist", "60", "--merge", "30"])
    errs = [e for e in log if e[0] == "error"]
    sent = moves(wire)
    ok &= check("#17 T2: F112 refused: F15, F11 to clear, F112, F11 L40",
                sent[:6] == ["F10 C3 L1000 S1200", "F112", "F15",
                             "F11 C3 L30 S1200", "F112", "F11 C3 L40 S1200"]
                and errs and errs[0][2] == "IFS: F112 refused: F112 ok. "
                "error.; slot 3 pulled back")
    ok &= check("#17 T2: tip out of the merge, slot 4 then loads",
                "t2" in seen and seen["t2"][2] < 30.
                and ("ok", "IFS_FEED") in log and len(errs) == 1)
    # T3: nothing fed: F10 refused (his log, "FFS not ready"), or
    # IFS_STOP: no pull-back
    def refuse_f10(mod):
        command = mod._command
        def cmd(line):
            if line.startswith("F10"):
                raise ifs.IfsError("%s refused: F10 ok. FFS not ready." %
                                   (line,))
            return command(line)
        mod._command = cmd
    log, st, wire = run_case(None, [], [
        refuse_f10, ("IFS_FEED", {"CHANNEL": 3})], opts,
        physics=["--sensor-dist", "60", "--merge", "30"])
    errs = [e for e in log if e[0] == "error"]
    ok &= check("#17 T3: F10 refused: no F11, the error as it was",
                errs and errs[0][2] == "IFS: F10 C3 L1000 S1200 refused: F10 "
                "ok. FFS not ready."
                and not any(s.startswith("F11") for s in moves(wire)))
    log, st, wire = run_case(None, [], [
        lambda mod: stop_after(1., mod), ("IFS_FEED", {"CHANNEL": 3})], opts,
        physics=["--sensor-dist", "60", "--merge", "30"])
    errs = [e for e in log if e[0] == "error"]
    ok &= check("#17 T3: IFS_STOP mid-load: no pull-back",
                errs and "stopped by IFS_STOP" in errs[0][2]
                and "pulled back" not in errs[0][2]
                and not any(s.startswith("F11") for s in moves(wire)))
    # T4: the pull-back itself stalls (the strand gripped): the sensor
    # clear: the tube is blocked, the note says how to clear it; the
    # sensor still full: only the note
    sv = SaveVariables()
    log, st, wire = run_case(None, ["--fail-unload", "1"], [
        ("IFS_FEED", {"CHANNEL": 3, "SPEED": 2400}),
        ("IFS_LOAD", {"SLOT": 4})], opts, physics=jam,
        objects={"save_variables": sv})
    errs = [e for e in log if e[0] == "error"]
    ok &= check("#17 T4: pull-back stalls, sensor clear: tube blocked",
                errs and errs[0][2].startswith(
                    "IFS: load channel 3 faulted (stall 4); pulling slot 3 "
                    "back failed (pull slot 3 back faulted")
                and "IFS_FIND_HEAD_SLOT SLOT=3 pulls it back" in errs[0][2]
                and "IFS_SET_CHANNEL CHANNEL=0" in errs[0][2]
                and st["tube_blocked"] is True
                and ("gcode", 'SAVE_VARIABLE VARIABLE=ifs_tube_blocked '
                     'VALUE="True"') in log)
    ok &= check("#17 T4: ... the next load refused, nothing fed",
                len(errs) == 2 and errs[1][1] == "IFS_LOAD"
                and "slot 3's filament sits in the tube" in errs[1][2]
                and "F10 C4 L1000 S1200" not in moves(wire))
    sv = SaveVariables()
    log, st, wire = run_case(None, ["--fail-stop", "1", "--fail-unload", "1"],
                             [("IFS_FEED", {"CHANNEL": 3})], opts,
                             physics=["--sensor-dist", "60", "--merge", "30"],
                             objects={"save_variables": sv})
    errs = [e for e in log if e[0] == "error"]
    ok &= check("#17 T4: pull-back stalls, sensor full: note, no block",
                errs and errs[0][2].startswith(
                    "IFS: F112 refused: F112 ok. error.; pulling slot 3 back "
                    "failed (")
                and "IFS_FIND_HEAD_SLOT" not in errs[0][2]
                and st["tube_blocked"] is False
                and not any(e[0] == "gcode" and "ifs_tube_blocked" in e[1]
                            for e in log))
    # T5: a print's swap 4 -> 3 fails in the load: slot 3 pulled back, the
    # RESUME check still waits for slot 3
    ps, pr = PrintStats("printing"), PauseResume()
    def paused(mod):
        ps.state, pr.paused = "paused", True
    def resume(mod):
        try:
            mod.cmd_RESUME_CHECK(GCmd(mod.gcode.log))
            mod.gcode.log.append(("resume", "ok", mod.resume_needs))
        except CommandError as e:
            mod.gcode.log.append(("resume", str(e), mod.resume_needs))
    o = dict(opts, load_speed=2400)
    log, st, wire = run_case(None, [], [
        ("IFS_SET_CHANNEL", {"CHANNEL": 4}), ("IFS_SWAP", {"CHANNEL": 3}),
        tips("t5"), paused, resume], o,
        physics=["--sensor-dist", "60", "--merge", "30", "--max-speed",
                 "1800", "--tips", "0,0,15,65"],
        objects={"print_stats": ps, "pause_resume": pr})
    errs = [e for e in log if e[0] == "error"]
    sent = moves(wire)
    res = [e for e in log if e[0] == "resume"]
    i = sent.index("F10 C3 L1000 S2400") if "F10 C3 L1000 S2400" in sent \
        else -1
    ok &= check("#17 T5: swap 4 -> 3: load fails, slot 3 pulled back",
                i > 0 and sent[i + 1:i + 3] == ["F15", "F11 C3 L70 S1200"]
                and errs and errs[0][1] == "IFS_SWAP"
                and errs[0][2].endswith("; slot 3 pulled back")
                and "t5" in seen and seen["t5"][2] < 30.
                and seen["t5"][3] < 30.)
    ok &= check("#17 T5: RESUME refused, waits for slot 3",
                res and res[0][2] == 3 and res[0][1].startswith(
                    "RESUME refused: the colour change to slot 3 failed"))
    return ok

class HeadValue:
    """The toolhead sensor by hand: .5 empty, .9 filament; t 0: no report
    yet."""
    def __init__(self):
        self.t, self.value = 1., .5
    def get_last_value(self):
        return self.t, self.value

class Status:
    """A printer object with this get_status()."""
    def __init__(self, **st):
        self.st = st
    def get_status(self, eventtime):
        return self.st

class PulledOut:
    """A printer whose slot 1 is recorded as loaded, driven by status polls
    5 s apart (the times given to the poll; nothing waits). filament():
    slot 1's IFS sensor; head: the toolhead sensor."""
    def __init__(self, mod, serial, silk_file):
        self.mod, self.serial, self.silk_file = mod, serial, silk_file
        self.log, self.t = mod.gcode.log, 1000.
        self.saves = KlippySaves(mod, {"ifs_loaded": 1})
        self.head = mod.printer.objects["query_adc"].adc[
            "temperature_sensor filamentValue"] = HeadValue()
        self.objects = mod.printer.objects
        self.objects["print_stats"] = PrintStats("standby")
        mod._load_variables()
        if serial:
            mod._read_counts = lambda: None
            with mod.mutex:
                for c in mod.channels:
                    mod._request("F23 C%d" % (c,))
        else:
            self.inlets = inlets(mod, (2, 3))
        self.filament(False)
        with mod.reactor.assert_no_pause():     # as klippy.py runs it
            mod._handle_ready()
        mod.reactor.pause(mod.reactor.monotonic() + .5)
    def filament(self, there):
        if self.serial:
            with open(self.silk_file + ".new", "w") as f:
                f.write("%d" % (0b0110 | there,))
            os.replace(self.silk_file + ".new", self.silk_file)
        else:
            self.inlets[1].temp = 500. if there else 2048.
            self.mod._presence_event(0.)
    def poll(self, count=1):
        """count polls; slot 1's record after the last"""
        for _ in range(count):
            self.mod._status_event(self.t)
            self.t += 5.
        return self.mod.channel
    def loaded(self):
        """Slot 1 recorded as loaded again, a new count"""
        if self.mod.channel != 1:
            with self.saves.mutex:
                self.mod._set_channel(1)
        self.mod.gone_since = None
        self.mark = len(self.log)
    def said(self, text):
        return len([e for e in self.log[self.mark:]
                    if e[0] == "info" and text in e[1]])
    def cleared(self):
        """Recorded as IFS_SET_CHANNEL CHANNEL=0 does, told once"""
        return (self.mod.channel == 0 and self.mod.channel_source == ""
                and self.saves.file["ifs_loaded"] == 0
                and self.log[self.mark:].count(("event", "ifs:loaded", 0))
                == 1
                and self.said("slot 1 is no longer marked as loaded") == 1)

def loaded_gone(serial):
    """The loaded slot's filament pulled out by hand, of the toolhead and
    the IFS (2026-12-24): slot 1 stayed recorded as loaded, across a
    restart too, and its next spool was only acknowledged, never pre-fed.
    serial: the stock firmware's link, else MCU mode."""
    ok = True
    silk_file = os.path.join(tempfile.gettempdir(),
                             "fake-ifs-%d.silk" % os.getpid())
    opts = {"head_sensor": "temperature_sensor filamentValue",
            "prefeed_length": 20.}
    def run(step):
        """step(rig) in this mode; the lane feeds it saw"""
        def body(mod):
            step(PulledOut(mod, serial, silk_file))
        if serial:
            log, st, wire = run_case(None, [
                "--silk", "6", "--silk-file", silk_file, "--move-time",
                ".05"], [body], opts)
            os.unlink(silk_file)
            return [w[3:] for w in wire if w.startswith("-> F10 ")]
        log, mod, feeder, selector, st = run_mcu([body],
                                                 dict(opts, mode="mcu"))
        return [e[1] for e in log if e[0] == "gcode"
                and "STEPPER=ifs_feeder" in e[1] and "MOVE=" in e[1]]
    # What keeps the record: (name, on, off)
    def put(name, obj):
        return (lambda r: r.objects.__setitem__(name, obj),
                lambda r: r.objects.pop(name))
    def field(name, on, off):
        return (lambda r: setattr(r.mod, name, on),
                lambda r: setattr(r.mod, name, off))
    def state(name):
        return (lambda r: setattr(r.objects["print_stats"], "state", name),
                lambda r: setattr(r.objects["print_stats"], "state",
                                  "standby"))
    def head(**kw):
        return (lambda r: r.head.__dict__.update(kw),
                lambda r: r.head.__dict__.update(t=1., value=.5))
    keeps = [
        ("printing", *state("printing")),
        ("print paused", *state("paused")),
        ("a pause without print_stats",
         *put("pause_resume", Status(is_paused=True))),
        ("idle_timeout Printing",
         *put("idle_timeout", Status(state="Printing"))),
        ("filament at the toolhead", *head(value=.9)),
        ("toolhead sensor without a report", *head(t=0.)),
        ("no head_sensor", *field("head_sensor", None,
                                  "temperature_sensor filamentValue")),
        ("tube blocked", *field("tube_blocked", True, False)),
        ("open find", *field("find_open", True, False)),
        ("RESUME waits for a slot", *field("resume_needs", 1, 0)),
        ("refill armed", *field("refill_pending", (1, 2), None)),
        ("interrupted print saved",
         *put("ad5x_resume", Status(available=True))),
        ("not ready", *field("is_ready", False, True))]
    mode = "serial" if serial else "MCU"
    seen = {}
    def hold_time(r):
        r.loaded()
        seen["before"] = r.poll(3)      # 0, 5 and 10 s
        seen["saved"] = r.saves.file["ifs_loaded"]
        seen["text"] = r.said("no longer marked")
        r.poll()
        seen["after"] = r.cleared()
        seen["exact"] = r.said(
            "IFS: slot 1's filament is out of the toolhead and the IFS: "
            "slot 1 is no longer marked as loaded")
        r.poll(5)
        seen["once"] = r.cleared()
        # Its next spool, taken out and put in again: fed each time
        seen["fed"] = []
        for _ in range(3):
            r.filament(True)
            r.poll()
            # Once that the old one is gone, and each new one's speed
            seen["fed"].append(r.said("IFS: "))
            r.filament(False)
            r.poll()
        # Any reading of filament in between: counted from the start
        r.loaded()
        r.poll(3)
        r.head.value = .9
        r.poll()
        r.head.value = .5
        seen["blip"] = (r.poll(3), r.poll())
        r.loaded()
        r.poll(3)
        r.filament(True)
        r.mod.mcu_inserted = 0
        if serial:
            with r.mod.mutex:
                r.mod._query_status()
                r.mod._request("F23 C1")
        r.poll()
        seen["inlet"] = r.poll(5)
        r.filament(False)
        seen["inlet off"] = (r.poll(3), r.poll())
        # Polls skipped for an operation, and one that fails
        r.loaded()
        r.poll(3)
        r.mod.busy = True
        r.poll(5)
        r.mod.busy = False
        seen["busy"] = (r.poll(3), r.poll())
        r.loaded()
        r.poll(3)
        query = r.mod._query_status
        def fails():
            raise ifs.IfsError("no reply to F13", fault=False)
        r.mod._query_status = fails
        r.poll(5)
        r.mod._query_status = query
        seen["failed poll"] = r.mod.channel
    feeds = run(hold_time)
    ok &= check("gone, %s: kept for 10 s, nothing saved or said" % mode,
                (seen.get("before"), seen.get("saved"), seen.get("text"))
                == (1, 1, 0))
    ok &= check("gone, %s: then nothing loaded, saved, told once" % mode,
                seen.get("after") and seen.get("exact") == 1
                and seen.get("once"))
    ok &= check("gone, %s: the next three spools pre-fed" % mode,
                (len(feeds) == 3 if serial else len(feeds) >= 3)
                and seen.get("fed") == [2, 3, 4])
    ok &= check("gone, %s: filament seen in between: a new count" % mode,
                seen.get("blip") == (1, 0) and seen.get("inlet") == 1
                and seen.get("inlet off") == (1, 0))
    ok &= check("gone, %s: operation, failed polls: a new count" % mode,
                seen.get("busy") == (1, 0)
                and seen.get("failed poll") == 1)
    # What still needs the record, or can't tell: kept
    kept, after = {}, {}
    def keep(r):
        for name, on, off in keeps:
            r.loaded()
            on(r)
            kept[name] = r.poll(6) == 1 and not r.said("no longer")
            off(r)
            after[name] = (r.poll(3), r.poll())
        if not serial:
            name = "no inlet sensor"
            r.loaded()
            inlet = "temperature_sensor ifs_spool1_inlet"
            sensor = r.objects.pop(inlet)
            kept[name] = r.poll(6) == 1
            r.objects[inlet] = sensor
            after[name] = (r.poll(3), r.poll())
        r.loaded()
        r.mod.channel = 6
        kept["slot beyond the channels"] = r.poll(6) == 6
    run(keep)
    for name in kept:
        ok &= check("gone, %s: kept: %s" % (mode, name),
                    kept[name] and after.get(name, (1, 0)) == (1, 0))
    # Out and in again before the count is over
    quick, fed = {}, {}
    def out_and_in(r):
        r.loaded()
        r.poll(2)
        r.filament(True)
        r.poll()
        quick["cleared"] = r.cleared() and r.said(
            "IFS: new filament in slot 1, the toolhead is empty: ") == 1
        quick["at"] = len(r.log)
        r.poll(4)
        quick["quiet"] = len(r.log) == quick["at"]
    feeds = run(out_and_in)
    ok &= check("gone, %s: out and in again quickly: cleared, pre-fed"
                % mode, bool(quick.get("cleared") and quick.get("quiet"))
                and (len(feeds) == 1 if serial else bool(feeds)))
    def as_before(r):
        for name, on, off in keeps:
            if name == "not ready" and serial:
                continue        # no pre-feed before ready either way
            r.loaded()
            on(r)
            r.poll()
            r.filament(True)
            r.poll(2)
            fed[name] = r.mod.channel == 1 and not r.said("IFS: ")
            r.filament(False)
            r.poll()
            off(r)
            if serial:
                with r.mod.mutex:
                    r.mod._request("F23 C1")
    feeds = run(as_before)
    for name in fed:
        ok &= check("gone, %s: spool in, as before: %s" % (mode, name),
                    fed[name] and not feeds)
    # A restart with the stale record; a command running then
    again = {}
    def restart(r):
        r.loaded()
        r.poll(3)
        r.mod._load_variables()
        r.mod._handle_ready()
        again["count"] = (r.poll(3), r.poll())
        again["cleared"] = r.cleared()
        r.mod._load_variables()
        r.mod._handle_ready()
        again["none"] = r.poll(5)
        r.head.value = .9
        again["not adopted"] = r.poll(2)
        r.head.value = .5
        # A command holds the G-code mutex: not in the middle of it
        r.loaded()
        with r.saves.mutex:
            again["command"] = r.poll(5)
            r.filament(True)
            r.poll()
            again["command, spool in"] = (r.mod.channel, r.said("IFS: "))
        r.poll()
        again["after it"] = r.cleared()
        r.filament(False)
        # A command's save at the same time: both kept
        r.loaded()
        r.poll(3)
        r.saves.cmd("SAVE_VARIABLE VARIABLE=user_var VALUE=1")
        r.poll()
        r.mod.reactor.pause(r.mod.reactor.monotonic() + .5)
        again["file"] = (r.poll(), r.saves.file["ifs_loaded"],
                         r.saves.file.get("user_var"))
        # The save fails (storage full): no error out of the timer
        r.loaded()
        def full(name, value):
            raise CommandError("Unable to save variable")
        r.saves.save = full
        try:
            again["save failed"] = r.poll(4)
        except CommandError as e:
            again["save failed"] = str(e)
    run(restart)
    if serial:
        # Power off, filament out, a new spool in, power on: the board
        # reports it as inserted at klippy:ready, before the first poll
        # (the startup adopt)
        def power_on(r):
            r.loaded()
            r.filament(True)
            r.mod._handle_ready()
            r.mod.reactor.pause(r.mod.reactor.monotonic() + 1.5)
            again["power on"] = r.cleared()
            r.head.value = .9
            again["then"] = r.poll()
        feeds = run(power_on)
        ok &= check("gone, serial: new spool at power-on: pre-fed, not "
                    "adopted", bool(again.get("power on"))
                    and len(feeds) == 1 and again.get("then") == 0)
    ok &= check("gone, %s: restart with a stale record: counted afresh"
                % mode, again.get("count") == (1, 0)
                and again.get("cleared"))
    ok &= check("gone, %s: none after the next one, nothing adopted"
                % mode, again.get("none") == 0
                and again.get("not adopted") == 0)
    ok &= check("gone, %s: not while a command runs, right after it"
                % mode, again.get("command") == 1
                and again.get("command, spool in") == (1, 0)
                and again.get("after it"))
    ok &= check("gone, %s: a command's save at the same time: both kept"
                % mode, again.get("file") == (0, 0, 1))
    ok &= check("gone, %s: a save that fails stays in the poll" % mode,
                again.get("save failed") == 0)
    return ok

def swapped_while_off(serial):
    """New filament in the loaded slot, seen before the toolhead sensor's
    first report (2026-12-26): the flag was acknowledged with the toolhead
    not known, so the slot stayed recorded as loaded and the spool wasn't
    pre-fed. Serial: the board reports a spool changed while the printer
    was off at klippy:ready. MCU mode counts none from before the start (the
    first look is the baseline): only one put in right after it."""
    ok = True
    mode = "serial" if serial else "MCU"
    silk_file = os.path.join(tempfile.gettempdir(),
                             "fake-ifs-%d.silk" % os.getpid())
    opts = {"head_sensor": "temperature_sensor filamentValue",
            "prefeed_length": 20.}
    seen = {}
    def run(step):
        """step(rig, events); the slots pre-fed and acknowledged"""
        events = []
        def body(mod):
            rig = PulledOut(mod, serial, silk_file)
            mod.status_interval = 5.    # polls: the rig's own
            feed, clear = mod._prefeed_channel, mod._clear_inserted
            def prefeed_channel(chan):
                events.append(("fed", chan))
                feed(chan)
            def clear_inserted(chan):
                events.append(("seen", chan))
                clear(chan)
            mod._prefeed_channel = prefeed_channel
            mod._clear_inserted = clear_inserted
            step(rig, events)
        if serial:
            run_case(None, ["--silk", "6", "--silk-file", silk_file,
                            "--move-time", ".05"], [body], opts)
            os.unlink(silk_file)
        else:
            run_mcu([body], dict(opts, mode="mcu"))
    def flags(r):
        with r.mod.mutex:
            return r.mod._query_status()['ffs_channels_insert']
    def start(r, events, also=(), link=True):
        """Power-on: slot 1 has a new spool, no toolhead report yet"""
        if r.mod.channel != 1:
            with r.saves.mutex:
                r.mod._set_channel(1)
        r.filament(False)
        for other in also:
            if serial:
                put(r, 0b0010)
            else:
                r.inlets[other].temp = 2048.
        flags(r)
        r.head.t = 0.
        r.mark = len(r.log)
        del events[:]
        if serial:
            put(r, 0b0111 | sum(1 << (o - 1) for o in also))
        if not link:
            r.mod._drop_link(ifs.IfsError("cable"))
        r.mod._handle_ready()
        r.t = r.mod.reactor.monotonic()
        if not serial:
            r.mod._presence_event(0.)
            r.inlets[1].temp = 500.
            for other in also:
                r.inlets[other].temp = 500.
            r.mod._presence_event(0.)
        r.mod.reactor.pause(r.t + .5)
        if not serial:
            r.poll()
            r.t -= 5.
    def put(r, mask):
        with open(silk_file + ".new", "w") as f:
            f.write("%d" % (mask,))
        os.replace(silk_file + ".new", silk_file)
    def report(r, value):
        r.head.t, r.head.value = 1., value
    def state(r):
        return r.mod.channel, flags(r) & 1
    def cases(r, events):
        # The toolhead turns out empty
        start(r, events)
        seen["wait"] = (state(r), events[:])
        report(r, .5)
        r.poll()
        seen["empty"] = (r.cleared(), flags(r) & 1, events[:1])
        r.poll(3)
        seen["once"] = events.count(("fed", 1))
        # Filament there: the slot is really loaded
        start(r, events)
        report(r, .9)
        r.poll(3)
        seen["filament"] = (state(r), events[:], r.said("IFS: "))
        # Another slot's new spool doesn't wait
        start(r, events, also=(3,))
        seen["other"] = (state(r), ("fed", 3) in events,
                         ("fed", 1) in events or ("seen", 1) in events)
        report(r, .5)
        r.poll()
        seen["other after"] = (r.cleared(), ("fed", 1) in events)
        # Nothing loaded: every slot waits, it couldn't see its strand come
        start(r, events)
        r.mod.channel = 0
        r.poll()
        seen["none loaded"] = [events[:]]
        # Nor is a slot guessed as loaded: unreported, the sensor reads 0,
        # as filament
        polled = r.mod.last_status
        r.head.value = 0.
        for value in (None, .5):
            if value is not None:
                report(r, value)
            r.mod.adopt_pending = True
            r.mod.last_status = dict(polled, chan=1, silk_state=1)
            r.mod._adopt_loaded()
            seen["none loaded"].append((r.mod.channel, r.mod.adopt_pending))
        r.mod.last_status = polled
        r.poll()
        seen["none loaded"].append(("fed", 1) in events)
        # Never a report: waited for 10 s, then acknowledged as before,
        # and nothing cleared, also not by a report after that
        start(r, events)
        r.poll(2)
        seen["silent"] = (state(r), events[:])
        r.poll()
        seen["bound"] = (state(r), events[:])
        report(r, .5)
        r.poll(3)
        seen["late"] = (state(r), events[:], r.said("no longer"))
        # No sensor to wait for: as before, at once
        adcs = r.objects["query_adc"].adc
        for name, off, on in (
                ("no head_sensor",
                 lambda: setattr(r.mod, "head_sensor", None),
                 lambda: setattr(r.mod, "head_sensor",
                                 "temperature_sensor filamentValue")),
                ("no such sensor",
                 lambda: adcs.pop("temperature_sensor filamentValue"),
                 lambda: adcs.__setitem__(
                     "temperature_sensor filamentValue", r.head)),
                ("no status polls",
                 lambda: setattr(r.mod, "status_interval", 0.),
                 lambda: setattr(r.mod, "status_interval", 5.))):
            off()
            start(r, events)
            seen[name] = (state(r), events[:])
            on()
        # A print started before the report: nothing during it, and with
        # the pause (idle_timeout no longer "Printing") only acknowledged
        start(r, events)
        r.objects["idle_timeout"] = Status(state="Printing")
        r.objects["print_stats"].state = "printing"
        report(r, .5)
        r.poll(2)
        seen["print"] = (state(r), events[:])
        r.objects["idle_timeout"].st["state"] = "Ready"
        r.objects["print_stats"].state = "paused"
        r.poll(2)
        seen["paused"] = (state(r)[0], ("fed", 1) in events)
        # Its end with the flag still there: decided then
        start(r, events)
        r.objects["idle_timeout"].st["state"] = "Printing"
        r.objects["print_stats"].state = "printing"
        r.poll(3)
        report(r, .9)
        r.poll()
        r.objects["idle_timeout"].st["state"] = "Ready"
        r.objects["print_stats"].state = "standby"
        r.poll()
        seen["print end"] = (state(r), events[:])
        del r.objects["idle_timeout"]
        # A poll before klippy:ready (serial: they start at connect)
        start(r, events)
        r.mod.is_ready = False
        report(r, .5)
        r.poll()
        seen["not ready"] = (state(r), events[:])
        r.mod.is_ready = True
        r.poll()
        seen["then ready"] = (r.cleared(), events[:1])
    run(cases)
    keep, fed, ack = (1, 1), [("fed", 1)], [("seen", 1)]
    ok &= check("swapped while off, %s: no toolhead report yet: the flag waits"
                % mode, seen.get("wait") == (keep, []))
    ok &= check("swapped while off, %s: toolhead empty: cleared and pre-fed"
                % mode, seen.get("empty") == (True, 0, fed))
    ok &= check("swapped while off, %s: pre-fed once"
                % mode, seen.get("once") == 1)
    ok &= check("swapped while off, %s: filament at the toolhead: acknowledged"
                % mode, seen.get("filament") == ((1, 0), ack, 0))
    ok &= check("swapped while off, %s: nothing loaded: no blind feed or guess"
                % mode, seen.get("none loaded") == [
                    [], (0, True), (0, False), True])
    ok &= check("swapped while off, %s: another slot is pre-fed meanwhile"
                % mode, seen.get("other") == (keep, True, False))
    ok &= check("swapped while off, %s: then the loaded one"
                % mode, seen.get("other after") == (True, True))
    ok &= check("swapped while off, %s: no report: waits"
                % mode, seen.get("silent") == (keep, []))
    ok &= check("swapped while off, %s: no report in 10 s: only acknowledged"
                % mode, seen.get("bound") == ((1, 0), ack))
    ok &= check("swapped while off, %s: a report after that clears nothing"
                % mode, seen.get("late") == ((1, 0), ack, 0))
    for name in ("no head_sensor", "no such sensor", "no status polls"):
        ok &= check("swapped while off, %s: %s: acknowledged at once"
                    % (mode, name), seen.get(name) == ((1, 0), ack))
    ok &= check("swapped while off, %s: a print started first: left alone"
                % mode, seen.get("print") == (keep, []))
    ok &= check("swapped while off, %s: a pause: kept, not pre-fed"
                % mode, seen.get("paused") == (1, False))
    ok &= check("swapped while off, %s: decided after the print"
                % mode, seen.get("print end") == ((1, 0), ack))
    ok &= check("swapped while off, %s: a poll before ready: waits"
                % mode, seen.get("not ready") == (keep, []))
    ok &= check("swapped while off, %s: then cleared and pre-fed"
                % mode, seen.get("then ready") == (True, fed))
    if serial:
        # The IFS answers only later: the link is back before the report,
        # or long after klippy:ready
        def link(r, events):
            for name, value in (("link", .5), ("link, filament", .9)):
                start(r, events, link=False)
                fd = r.mod.fd
                r.poll()
                r.mod._reconnect_event(r.mod.reactor.monotonic())
                seen[name] = (fd, state(r), events[:])
                r.poll()
                seen[name + " wait"] = (state(r), events[:])
                report(r, value)
                r.poll()
                seen[name + " after"] = (r.mod.channel, events[:1])
        run(link)
        for name, chan, what in (("link", 0, fed),
                                 ("link, filament", 1, ack)):
            ok &= check("swapped while off, %s: %s: back before the report"
                        % (mode, name), seen.get(name) == (None, keep, []))
            ok &= check("swapped while off, %s: %s: waits"
                        % (mode, name), seen.get(name + " wait") == (keep, []))
            ok &= check("swapped while off, %s: %s: decided by the report"
                        % (mode, name),
                        seen.get(name + " after") == (chan, what))
    return ok

def empty_since_start(serial):
    """A slot recorded as loaded, its IFS sensor with filament and the
    toolhead empty since klippy:ready (2026-12-26): a spool changed while the
    printer was off, or an unload cut off by a power loss. MCU mode sees no
    insertion then: it only stops marking the slot as loaded, so the next
    load feeds it in (a print start took it as already in the nozzle).
    Nothing moves. Serial mode: the board's insert flag decides, no flag
    keeps the record."""
    ok = True
    silk_file = os.path.join(tempfile.gettempdir(),
                             "fake-ifs-%d.silk" % os.getpid())
    opts = {"head_sensor": "temperature_sensor filamentValue"}
    seen, kept = {}, {}
    fed = []
    def ready(r, value=.5, t=1.):
        """Klipper starts with slot 1 saved as loaded, filament in it"""
        with r.saves.mutex:
            r.mod._set_channel(1)
        r.filament(True)
        r.head.t, r.head.value = t, value
        start(r)
    def start(r):
        r.mod._load_variables()
        r.mod._handle_ready()
        r.mod.reactor.pause(r.mod.reactor.monotonic() + .3)
        r.mark = len(r.log)
    def cases(r):
        r.mod._prefeed_channel = fed.append
        if serial:
            r.filament(True)
            with r.mod.mutex:
                r.mod._query_status()
                r.mod._request("F23 C1")
            ready(r)
            seen["serial"] = (r.poll(8), r.said("IFS: "))
            return
        ready(r)
        seen["before"] = (r.poll(3), r.said("IFS: "))
        r.poll()
        seen["after"] = (r.cleared(), r.said(
            "IFS: the toolhead has been empty since the start: slot 1 is no "
            "longer marked as loaded. The next load feeds its filament in "
            "(IFS_LOAD SLOT=1, the screen or a print)"))
        # Once: nothing more now, nor at the next restart
        at = len(r.log)
        r.poll(4)
        start(r)
        r.poll(6)
        seen["once"] = (r.mod.channel, len(r.log) == at)
        # Named again: the user's word, until the next restart
        with r.saves.mutex:
            r.mod._set_channel(1, "user")
        r.mark = len(r.log)
        seen["named"] = (r.poll(8), r.said("IFS: "))
        # Filament seen once at the toolhead: emptied later, the record
        # stays as before (IFS_RETRACT, a jam)
        ready(r, value=.9)
        r.poll()
        r.head.value = .5
        seen["seen once"] = r.poll(8)
        # No report, then one
        ready(r, t=0.)
        seen["silent"] = r.poll(8)
        r.head.t = 1.
        seen["report"] = (r.poll(3), r.poll())
        # Whatever needs the record keeps it; counted from its end
        for name, obj in (
                ("printing", Status(state="printing")),
                ("paused", Status(state="paused")),
                ("interrupted print", Status(available=True)),
                ("is_paused", Status(is_paused=True)),
                ("idle_timeout Printing", Status(state="Printing"))):
            key = {"printing": "print_stats", "paused": "print_stats",
                   "interrupted print": "ad5x_resume",
                   "is_paused": "pause_resume"}.get(name, "idle_timeout")
            old = r.objects.get(key)
            r.objects[key] = obj
            ready(r)
            kept[name] = (r.poll(8), r.said("IFS: "))
            r.objects.pop(key)
            if old is not None:
                r.objects[key] = old
            kept[name] += (r.poll(3), r.poll())
        for name in ("tube_blocked", "find_open"):
            ready(r)
            setattr(r.mod, name, True)
            kept[name] = (r.poll(8), r.said("IFS: "))
            setattr(r.mod, name, False)
            kept[name] += (r.poll(3), r.poll())
        # A save that fails: said once, the next start tries again
        ready(r)
        save = r.saves.save
        def full(name, value):
            raise CommandError("Unable to save variable")
        r.saves.save = full
        seen["save failed"] = (r.poll(4), r.saves.file["ifs_loaded"])
        r.saves.save = save
        start(r)
        seen["next start"] = (r.poll(4), r.saves.file["ifs_loaded"])
    def body(mod):
        cases(PulledOut(mod, serial, silk_file))
    if serial:
        run_case(None, ["--silk", "6", "--silk-file", silk_file,
                        "--move-time", ".05"], [body], opts)
        os.unlink(silk_file)
        return check("empty since the start, serial: no flag: kept",
                     seen.get("serial") == (1, 0) and not fed)
    moves = [e for e in run_mcu([body], dict(opts, mode="mcu"))[0]
             if e[0] == "gcode" and "MANUAL_STEPPER" in e[1]]
    ok &= check("empty since the start, MCU: kept for 10 s",
                seen.get("before") == (1, 0))
    ok &= check("empty since the start, MCU: then nothing loaded, told",
                seen.get("after") == (True, 1))
    ok &= check("empty since the start, MCU: nothing moves",
                not fed and not moves)
    ok &= check("empty since the start, MCU: once, also after a restart",
                seen.get("once") == (0, True))
    ok &= check("empty since the start, MCU: a slot named later: kept",
                seen.get("named") == (1, 0))
    ok &= check("empty since the start, MCU: filament seen before: kept",
                seen.get("seen once") == 1)
    ok &= check("empty since the start, MCU: no report: kept, then counted",
                seen.get("silent") == 1 and seen.get("report") == (1, 0))
    for name, got in kept.items():
        ok &= check("empty since the start, MCU: kept: %s" % (name,),
                    got == (1, 0, 1, 0))
    ok &= check("empty since the start, MCU: a save that fails: next start",
                seen.get("save failed") == (0, 1)
                and seen.get("next start") == (0, 0))
    return ok

def cable_out():
    """Serial mode, the IFS cable pulled out (kiln-sim, 2026-12-26): the
    port stays open, so printer.ifs said connected and its last slots until
    the next command failed. Idle polls without an answer say not connected;
    any answer says connected again. Nothing else changes."""
    ok = True
    seen, calls = {}, []
    def body(mod):
        saves = KlippySaves(mod, {"ifs_loaded": 2})
        mod.printer.objects["print_stats"] = stats = PrintStats("standby")
        mod._load_variables()
        mod.reply_timeout = .06
        write = mod._write
        def status():
            return mod.get_status(mod.reactor.monotonic())
        def poll(count=1):
            for _ in range(count):
                mod._status_event(mod.reactor.monotonic())
            return status()["connected"]
        def out():
            mod._write = lambda cmd: None
        def back():
            mod._write = write
        poll()
        before = status()
        drop = mod._drop_link
        mod._drop_link = calls.append
        out()
        seen["two"] = poll(2)
        seen["three"] = poll()
        st = status()
        seen["rest"] = [k for k in st if st[k] != before[k]]
        seen["log"] = mod.gcode.log[:]
        poll(3)
        back()
        seen["back"] = poll()
        seen["same"] = status() == before
        # Answers in between: a new count
        out()
        poll(2)
        back()
        poll()
        out()
        seen["new count"] = poll(2)
        back()
        poll()
        # A print, a pause, a command running: a missed poll is normal
        for name in ("printing", "paused"):
            stats.state = name
            out()
            seen[name] = poll(5)
            stats.state = "standby"
            seen[name + " after"] = (poll(2), poll())
            back()
            poll()
        out()
        with saves.mutex:
            seen["command"] = poll(5)
        poll(3)
        back()
        # A command's answer counts too
        with mod.mutex:
            mod._request("F13")
        seen["by command"] = status()["connected"]
        # An answer the module can't read is still an answer
        request = mod._request
        def odd(cmd):
            request(cmd)
            return "F13 ok."
        mod._request = odd
        seen["odd answer"] = poll(5)
        mod._request = request
        mod._drop_link = drop
        # A real link loss as before
        mod._drop_link(ifs.IfsError("hung up"))
        seen["lost"] = status()["connected"]
        seen["saved"] = saves.file["ifs_loaded"]
    log, st, wire = run_case(None, ["--silk", "6"], [body],
                             {"prefeed_on_insert": False})
    ok &= check("cable out: two missed polls: still connected",
                seen.get("two") is True)
    ok &= check("cable out: three: not connected, nothing else changes",
                seen.get("three") is False
                and seen.get("rest") == ["connected"])
    ok &= check("cable out: no G-code, no message, link kept open",
                not calls and seen.get("saved") == 2
                and not [e for e in seen.get("log", [1])
                         if e[0] in ("gcode", "info")])
    ok &= check("cable out: back in: connected with the first answer",
                seen.get("back") is True and seen.get("same") is True)
    ok &= check("cable out: an answer in between: a new count",
                seen.get("new count") is True)
    for name in ("printing", "paused"):
        ok &= check("cable out: not counted: %s" % (name,),
                    seen.get(name) is True
                    and seen.get(name + " after") == (True, False))
    ok &= check("cable out: not counted while a command runs",
                seen.get("command") is True)
    ok &= check("cable out: a command's answer connects again",
                seen.get("by command") is True)
    ok &= check("cable out: an odd answer is an answer",
                seen.get("odd answer") is True)
    ok &= check("cable out: a lost link: not connected, as before",
                seen.get("lost") is False)
    return ok

class RunoutSensor:
    """[adc_filament_sensor toolhead]'s runout_helper: what its last poll
    saw, and whether SET_FILAMENT_SENSOR left it on."""
    def __init__(self, present=False):
        self.runout_helper = self
        self.filament_present, self.sensor_enabled = present, True
        self.runout_gcode = None

def ran_out(serial):
    """The loaded slot ran out (kiln-sim, 2026-12-27): the toolhead empty,
    the slot still recorded. A load of it said "already loaded" and fed
    nothing, and RESUME printed on without filament."""
    ok = True
    mode = "serial" if serial else "MCU"
    opts = {"head_sensor": "temperature_sensor filamentValue",
            "load_length": 40., "before_gcode": "BEFORE"}
    seen = {}
    def body(mod):
        react = mod.reactor
        KlippySaves(mod, {"ifs_loaded": 1})
        mod._load_variables()
        objects = mod.printer.objects
        head = HeadValue()
        head.t, head.value = 1., .5
        objects["query_adc"].adc["temperature_sensor filamentValue"] = head
        sensor = RunoutSensor()
        name = "filament_switch_sensor toolhead"
        objects[name] = sensor
        ps = objects["print_stats"] = PrintStats("paused")
        pr = objects["pause_resume"] = PauseResume(True)
        toolhead = objects["toolhead"]
        homed = toolhead.get_status
        with mod.mutex:
            mod._query_status()
        # What the swap itself does is tested above: here only which one
        starts = []
        def with_heat(gcmd, chans, func, old, new, *args, **kw):
            starts.append((old, new, args[2], kw["op"]))
        mod._with_heat, mod.is_ready = with_heat, True
        def load(cmd="IFS_LOAD", **params):
            """What a load of slot 1 does: its swap, its answer, or its
            error"""
            del starts[:]
            mark = len(mod.gcode.log)
            key = "CHANNEL" if cmd == "IFS_SWAP" else "SLOT"
            try:
                getattr(mod, "cmd_" + cmd)(
                    GCmd(mod.gcode.log, **dict({key: 1}, **params)))
            except CommandError as e:
                return str(e)
            said = [e[1] for e in mod.gcode.log[mark:] if e[0] == "info"]
            return starts[0] if starts else said[-1]
        def resume(**params):
            mark = len(mod.gcode.log)
            try:
                mod.cmd_RESUME_CHECK(GCmd(mod.gcode.log, **params))
            except CommandError as e:
                return str(e)
            return [e[1] for e in mod.gcode.log[mark:] if e[0] == "info"]
        def value(empty):
            head.value, sensor.filament_present = (
                (.5, False) if empty else (.9, True))
        def both():
            return load(), resume()
        # Paused by the runout, a new spool in the slot
        seen["paused"] = load(HOME=1)
        seen["swap"] = load("IFS_SWAP")
        seen["resume"], seen["again"] = resume(), resume()
        seen["forced"] = resume(FORCE=1)
        mod.refill_busy = True
        seen["refill"] = resume()
        mod.refill_busy = False
        value(False)
        seen["filled"] = both()
        value(True)
        # Not certain: silent, missing, switched off by the user, the
        # sensor's own poll not there yet
        head.t = 0.
        seen["silent"] = both()
        head.t = 1.
        mod.head_sensor = None
        seen["missing"] = both()
        mod.head_sensor = "temperature_sensor filamentValue"
        sensor.sensor_enabled = False
        seen["off"] = both()
        # Off for a moment only (_runout_off): read all the same
        mod.runout_holds = 1
        seen["held"] = both()
        mod.runout_holds = 0
        sensor.sensor_enabled = sensor.filament_present = True
        seen["one look"] = both()
        sensor.filament_present = False
        del objects[name]
        seen["no runout"] = both()
        objects[name] = sensor
        # Nothing recorded; not homed (nothing printed yet: the screen's
        # Load would refuse); no pause
        with mod.gcode.get_mutex():
            mod._set_channel(0)
        seen["none"] = resume()
        with mod.gcode.get_mutex():
            mod._set_channel(1)
        toolhead.get_status = lambda t: dict(homed(t), homed_axes="z")
        seen["unhomed"] = resume()
        toolhead.get_status = homed
        pr.paused = False
        seen["not paused"] = resume()
        ps.state = "standby"
        seen["idle"] = both()
        pr.paused = True
        seen["idle pause"] = resume()
        pr.paused = False
        # A print's own T0. Empty before the print: loaded, purged as its
        # first load
        def start(empty):
            ps.state = "standby"
            mod._note_print_state("standby")
            value(empty)
            ps.state = "printing"
            mod.get_status(react.monotonic())
        start(True)
        seen["start"] = load("IFS_SWAP")
        seen["start once"] = mod.first_swap_pending
        # In the middle: the runout's pause is on its way
        start(False)
        value(True)
        seen["middle"] = load("IFS_SWAP")
        seen["middle first"] = mod.first_swap_pending
        # Empty before the print, filled by hand, run out
        start(True)
        value(False)
        mod._watch_print(react.monotonic())
        value(True)
        seen["filled since"] = load("IFS_SWAP")
        # Started before the sensor's first report: empty all the time,
        # and filament there first
        for key, first in (("early", True), ("early filled", False)):
            head.t, ps.state = 0., "standby"
            mod._note_print_state("standby")
            ps.state = "printing"
            mod.get_status(react.monotonic())
            mod._watch_print(react.monotonic())
            head.t = 1.
            value(first)
            mod._watch_print(react.monotonic())
            value(True)
            seen[key] = load("IFS_SWAP")
        # The slot itself is empty: nothing moves
        ps.state, pr.paused = "paused", True
        silk = mod.last_status["silk_state"]
        mod.last_status["silk_state"] = silk & ~1
        seen["no spool"] = load()
        mod.last_status["silk_state"] = silk
        # An armed refill of that slot: its tools stay on it
        mod.refill_pending = (1, 2)
        seen["armed"] = load(), mod.tool_map[0]
        mod.refill_pending = None
        # After a failed change the failed slot comes first
        mod.resume_needs = 2
        seen["failed"] = resume()
        seen["failed forced"] = resume(FORCE=1), mod.resume_needs
        mod.resume_needs = 1
        seen["failed, named"] = resume(), mod.resume_needs
    if serial:
        run_case(None, ["--silk", "7"], [body], opts)
    else:
        def mcu(mod):
            inlets(mod, (1, 2))
            for _ in range(2):
                mod._presence_event(0.)
            body(mod)
        run_mcu([mcu], dict(opts, mode="mcu"))
    def here(what, cond):
        return check("ran out, %s: %s" % (mode, what), cond)
    swap = (1, 1, True, "swap")
    held = "IFS: channel 1 already loaded"
    refused = (
        "RESUME refused: the toolhead has no filament. Load slot 1 first "
        "(IFS_LOAD SLOT=1; new filament into the slot "
        "before that if it ran out), then RESUME. To resume anyway: RESUME "
        "FORCE=1")
    ok &= here("paused: IFS_LOAD and IFS_SWAP load the slot again",
               seen.get("paused") == swap and seen.get("swap") == swap)
    ok &= here("RESUME refused, twice, and says what to do",
               seen.get("resume") == refused == seen.get("again"))
    ok &= here("RESUME FORCE=1 goes on and says so", seen.get("forced") == [
        "IFS: resuming with FORCE=1, although the toolhead has no filament"])
    ok &= here("the auto-refill's own RESUME", seen.get("refill") == [])
    ok &= here("filament there: already loaded, RESUME goes on",
               seen.get("filled") == (held, []))
    if not serial:
        # MCU mode loads nothing without the sensor, as before
        said, checked = seen.get("missing")
        ok &= here("no head_sensor: IFS_LOAD refused, RESUME goes on",
                   "head_sensor" in said and checked == [])
        seen["missing"] = held, []
    for name in ("silent", "missing", "off", "one look"):
        ok &= here("sensor not certain (%s): as before" % (name,),
                   seen.get(name) == (held, []))
    for name in ("held", "no runout"):
        ok &= here("sensor certain (%s): loaded, refused" % (name,),
                   seen.get(name) == (swap, refused))
    ok &= here("nothing recorded: refused, no slot named",
               str(seen.get("none")).startswith(
                   "RESUME refused: the toolhead has no filament. Load a "
                   "slot first (IFS_LOAD SLOT=n; "))
    ok &= here("not homed, not paused, no print: not refused",
               seen.get("unhomed") == seen.get("not paused")
               == seen.get("idle pause") == [])
    ok &= here("idle: loaded again, no RESUME check",
               seen.get("idle") == (swap, []))
    ok &= here("a print's first T0, empty before it: loaded",
               seen.get("start") == swap)
    ok &= here("a T0 in the middle: already loaded, as before",
               seen.get("middle") == held
               and seen.get("middle first") is False)
    ok &= here("filled since the print's start: as in the middle",
               seen.get("filled since") == held)
    ok &= here("started before the sensor's first report: its answer counts",
               seen.get("early") == swap
               and seen.get("early filled") == held)
    ok &= here("no spool in the slot: refused, nothing moves",
               "slot 1 has no filament" in str(seen.get("no spool")))
    ok &= here("a refill armed: loaded, the tools stay on the slot",
               seen.get("armed") == (swap, 1))
    ok &= here("a failed change first", str(seen.get("failed")).startswith(
        "RESUME refused: the colour change to slot 2 failed")
        and seen.get("failed forced") == (
            ["IFS: resuming with FORCE=1, although slot 2 is not loaded"], 0))
    ok &= here("a failed change's slot recorded, but the toolhead empty",
               seen.get("failed, named") == (refused, 0))
    return ok

class FileReader:
    """printer.virtual_sdcard: a file being printed, and whether the line
    that runs now is from it."""
    def __init__(self, from_file=False):
        self.active, self.from_file = True, from_file
    def is_active(self):
        return self.active
    def is_cmd_from_sd(self):
        return self.from_file
    def file_path(self):
        return None

def first_line_splitter():
    """T4 to T15 (a splitter) as a print file's very first line, before any
    status read or poll has seen the print: this print's map, as T0 to T3."""
    fd, path = tempfile.mkstemp(suffix=".gcode")
    with os.fdopen(fd, "w") as f:
        f.write('; filament_type = %s\n; filament_colour = "%s"\n'
                % (";".join(["PLA"] * 8), ";".join(["#111111"] * 8)))
    asked = []
    def case(state):
        def body(mod):
            mod._tool_change = lambda gcmd, slot: asked.append(slot)
            mod.is_ready = True
            mod.printer.objects["print_stats"].state = state
        run_case(None, ["--units", "2"], [
            ("IFS_STATUS", {}),
            ("IFS_SET_MATERIAL", {"SLOT": 7, "TYPE": "PLA",
                                  "COLOR": "111111"}),
            ("IFS_MAP_MODE", {"MODE": "loaded"}),
            ("IFS_MAP_TOOL", {"RESET": 1}), body, ("T5", {})],
            objects={"virtual_sdcard": FakeSdcard(path),
                     "print_stats": PrintStats("standby")})
    case("printing")
    case("standby")
    os.unlink(path)
    return check("splitter: T5 as the file's first line, this print's map; "
                 "by hand between prints, the map as it is", asked == [7, 6])

IN_WAY = ("IFS: slot 2's filament may be in the way where the tubes meet (its "
          "pre-feed ended about there): pulling it back")
def way_blocked_serial():
    """The hunt's seed 170: a pre-feed ends between the merge and the toolhead
    sensor; the next load of another slot jams on that strand."""
    ok = True
    def case(steps):
        # (a tenth of the real lengths: the fake runs in real time)
        log, st, wire = run_case(None, [], [
            ("IFS_PREFEED", {"CHANNEL": 2})] + steps, {
                "load_timeout": 20, "unload_timeout": 20, "find_settle": 0.,
                "prefeed_length": 60., "prefeed_backoff": 10.,
                "backoff_length": 5., "unload_length": 6.,
                "retract_length": 7.}, physics=[
                "--sensor-dist", "62", "--merge", "4"])
        return (log, [e[1] for e in log if e[0] == "info" and "way" in e[1]],
                [e[2] for e in log if e[0] == "error"], wire, run_case.mod)
    def load(chan):
        def step(mod):
            with mod.mutex:
                mod._select(chan)
                try:
                    mod._load(chan, mod.load_length, mod.load_speed)
                except ifs.IfsError as e:
                    mod.printer.log.append(("error", "load", str(e)))
        return step
    log, said, errs, wire, mod = case([load(4)])
    sent = [w[3:] for w in wire if w[:6] in ("-> F10", "-> F11", "-> F24")]
    ok &= check("a short pre-feed in the way: pulled back, then it loads",
                said == [IN_WAY] and not errs and not mod.prefeed_short)
    i = sent.index("F11 C2 L10 S600") if "F11 C2 L10 S600" in sent else 0
    ok &= check("on the wire: after the back-off, between two selects",
                sent[i - 2:i + 3] == ["F11 C4 L5 S600", "F24 C2",
                                      "F11 C2 L10 S600", "F24 C4",
                                      "F10 C4 L1000 S1200"])
    log, said, errs, wire, mod = case([load(2)])
    ok &= check("the pre-fed slot itself loads as before",
                not said and not errs and not mod.prefeed_short)
    # Not moved, or out of it: named, or left alone
    def stuck(mod):
        move = mod._lane_move
        def lane(chan, length, speed, what):
            if chan == 2:
                raise ifs.IfsError("%s faulted (stall 2)" % (what,))
            return move(chan, length, speed, what)
        mod._lane_move = lane
    log, said, errs, wire, mod = case([stuck, load(4)])
    ok &= check("it doesn't move: one try, the error names slot 2",
                said == [IN_WAY] and len(errs) == 1 and errs[0].endswith(
                    "slot 4 pulled back; slot 2's filament may be in the way "
                    "where the tubes meet: take it out of the IFS by hand, "
                    "then load slot 4 again"))
    def marks(mod):
        got = []
        st = mod.last_status
        for silk, new in ((15, 0), (13, 0), (15, 2)):
            st.update(silk_state=silk, ffs_channels_insert=new)
            got.append(mod._in_the_way(4))
        got.append(mod._in_the_way(2))
        mod.printer.log.append(("marks", got))
    log, said, errs, wire, mod = case([marks])
    ok &= check("pulled out, or new filament not fed yet: not in the way",
                [e[1] for e in log if e[0] == "marks"] == [[[2], [], [], []]])
    log, said, errs, wire, mod = case([("IFS_RETRACT", {"CHANNEL": 2})])
    ok &= check("pulled back by hand: not in the way", not mod.prefeed_short)
    return ok

def way_blocked_mcu():
    """The same with the IFS on Klipper firmware"""
    ok = True
    def case(at, sensor):
        def setup(mod):
            inlets(mod, (2, 4))
            mod._presence_event(0.)
            lanes = Lanes({2: 0., 4: 0.}, sensor)
            lanes.install(mod)
            update = lanes.update
            def jam():
                # Lane 4 stops at the merge while lane 2's tip is past it
                update()
                if lanes.tips[2] > at:
                    lanes.tips[4] = min(lanes.tips[4], at)
            lanes.update = jam
            mod.lanes = lanes
        def load(mod):
            with mod.mutex:
                mod._select(4)
                mod._load(4, mod.load_length, mod.load_speed)
        log, mod, feeder, sel, st = run_mcu(
            [setup, ("IFS_PREFEED", {"CHANNEL": 2}), load], {
                "mode": "mcu", "head_sensor":
                "temperature_sensor filamentValue"})
        return mod, [e[1] for e in log if e[0] == "info" and "way" in e[1]]
    mod, said = case(580., 620.)
    ok &= check("MCU: a short pre-feed in the way: pulled back, it loads",
                said == [IN_WAY] and not mod.prefeed_short
                and mod.lanes.tips[4] >= 620.
                and abs(mod.lanes.tips[2] - 500.) < 1.)
    mod, said = case(480., 520.)
    ok &= check("MCU: a pre-feed that reached the toolhead isn't",
                not said and not mod.prefeed_short)
    return ok

class Wheel:
    """temperature_sensor ifs_spoolN_stall: what the owner's printer shows
    (low, swing, a turn in 10.526 mm), a report every 0.3 s. moved(): the mm
    the strand has moved."""
    def __init__(self, react, moved, power=1.615, swing=1065.):
        self.react, self.moved = react, moved
        self.power, self.swing = power, swing
        self.due, self.value = 0., 2150.
    def get_status(self, eventtime):
        now = self.react.monotonic()
        if now >= self.due:
            self.due = now + .3
            turn = (1. - math.cos(2. * math.pi * self.moved() / 10.526)) / 2.
            self.value = round(2150. + self.swing * turn ** self.power
                               + 10. * math.sin(97. * now), 2)
        return {"temperature": self.value}

def pull_jam():
    """The hunt's seed 176, IFS on Klipper firmware: a strand that jams once
    the toolhead is clear. Only its wheel in the IFS shows it."""
    ok = True
    def case(jam=None, free=None, wheel=True, speed=None, **opts):
        """jam: the strand stands still from so many mm on; free: until the
        feeder has pulled so far. Returns (error, mm the feeder pulled)"""
        out = {}
        def setup(mod):
            inlets(mod, (1,))
            mod._presence_event(0.)
            react, feeder = mod.reactor, mod.fake_steppers["ifs_feeder"]
            def pulled():
                return -feeder.travel(react.monotonic())
            def moved():
                p = pulled()
                if jam is None or p < jam:
                    return p
                return jam if free is None or p < free else p - free + jam
            if wheel:
                mod.printer.objects["temperature_sensor ifs_spool1_stall"] = \
                    Wheel(react, moved, **opts)
            class Head:
                def get_last_value(self):
                    return (react.monotonic(), .9 if pulled() < 28. else .5)
            mod.printer.objects["query_adc"].adc[
                "temperature_sensor filamentValue"] = Head()
            mod.tuned["speed"] = speed
            try:
                with mod.mutex:
                    mod._unload(1)
            except ifs.IfsError as e:
                out["error"] = (str(e), e.fault)
            out["mm"] = pulled()
        run_mcu([setup], {"mode": "mcu", "head_sensor":
                          "temperature_sensor filamentValue"})
        return out.get("error"), out["mm"]
    plain = case(wheel=False)
    ok &= check("MCU unload without a wheel sensor: as before",
                plain[0] is None and 98. <= plain[1] <= 112.)
    ok &= check("the strand moves: nothing more is pulled", case() == plain)
    stuck = ("unload channel 1: slot 1's strand does not move back (its "
             "wheel in the IFS stands still)", True)
    err, mm = case(jam=plain[1] - 70.)
    ok &= check("jammed for the whole tube pull: an error, 7 mm more",
                err == stuck and abs(mm - plain[1] - 7.) < .1)
    err, mm = case(jam=plain[1] - 70., free=plain[1])
    ok &= check("it came free by then: the tube pull once more",
                err is None and abs(mm - plain[1] - 77.) < .1)
    ok &= check("a wheel that doesn't turn at all says nothing",
                case(swing=0.) == plain and case(jam=0.) == plain)
    # A whole or half turn from one report to the next: no jam
    ok &= check("no false alarm at the speeds that fool the reports",
                [case(speed=v)[0] for v in (1053., 2105., 3000.)]
                == [None] * 3)
    return ok

def set_speeds():
    """IFS_SPEED and the tuned speed: which one a move runs at, and the one
    console line a load, unload, new spool or eject says it with"""
    ok = True
    head = {"head_sensor": "temperature_sensor filamentValue",
            "purge_rounds": 1}
    tuned = {"ifs_speed": 2400., "ifs_load_dist_2": 100.}
    swap = [("IFS_SET_CHANNEL", {"CHANNEL": 1}), ("IFS_SWAP", {"CHANNEL": 2})]
    old_spool = ("IFS_SEND", {"CMD": "F23 C2"})     # the fake's are all new
    def serial(steps, saved=None, opts=head, args=(), **kw):
        """(moves on the wire, console lines on speeds, log)"""
        log, st, wire = run_case(
            None, list(args), steps, opts,
            objects={"save_variables": SaveVariables(saved)}, **kw)
        return ([w[3:] for w in wire if w.startswith(("-> F10 ", "-> F11 "))],
                [e[1] for e in log if e[0] == "info" and "mm/min" in e[1]],
                log)
    def saves(log):
        return [save_variable(e[1]) for e in log
                if e[0] == "gcode" and e[1].startswith("SAVE_VARIABLE")
                and "speed" in e[1]]
    after = {"head_after": [.9, .5, .5, .5, .9]}

    # The command
    _, said, log = serial([
        ("IFS_SPEED", {}), ("IFS_SPEED", {"TUBE": 1800, "UNLOAD": 800}),
        ("IFS_SPEED", {"TUBE": 0}), ("IFS_SPEED", {"RESET": 1})])
    ok &= check("IFS_SPEED alone: the standard speeds, nothing saved",
                said[0] == "IFS speeds: TUBE 1200 mm/min through the tube "
                "(standard), NOZZLE 300 into the nozzle (standard), UNLOAD "
                "600 out of the toolhead (standard)")
    ok &= check("IFS_SPEED TUBE= UNLOAD=: said and saved; 0, RESET forget",
                "TUBE 1800 mm/min through the tube (set by you)" in said[1]
                and "UNLOAD 800 out of the toolhead (set by you)" in said[1]
                and "TUBE 1200" in said[2] and "UNLOAD 800" in said[2]
                and said[3] == said[0]
                and saves(log) == [("ifs_set_speed_tube", 1800.),
                                   ("ifs_set_speed_unload", 800.),
                                   ("ifs_set_speed_tube", None),
                                   ("ifs_set_speed_unload", None)])
    _, said, log = serial([
        ("IFS_SPEED", {"UNLOAD": 800, "TUBE": 3001}),
        ("IFS_SPEED", {"NOZZLE": 149}), ("IFS_SPEED", {"TUBE": "nan"}),
        ("IFS_SPEED", {"LOAD": 1800})])
    errors = [e[2] for e in log if e[0] == "error"]
    ok &= check("IFS_SPEED outside the limits, another name: refused",
                len(errors) == 4 and not saves(log) and not said
                and errors[0] == "IFS_SPEED: TUBE must be 600 to 3000 mm/min, "
                "or 0 to forget it; nothing changed"
                and "LOAD= isn't a speed" in errors[3])
    _, said, log = serial([("IFS_SPEED", {})], {
        "ifs_set_speed_tube": 9000., "ifs_set_speed_nozzle": 250.,
        "ifs_set_speed_unload": "fast"})
    ok &= check("saved speeds: read at the start, unusable ones ignored",
                "TUBE 1200" in said[0] and "NOZZLE 250" in said[0]
                and "UNLOAD 600" in said[0])

    # A swap
    moves, said, log = serial(swap, **after)
    ok &= check("standard swap: the moves as before, one line each way",
                moves[:4] == ["F11 C1 L60 S600", "F11 C1 L70 S1200",
                              "F10 C2 L1000 S1200", "F10 C2 L90 S300"]
                and said == [
                    "IFS: unloading slot 1: 600 mm/min out of the toolhead "
                    "(standard), 1200 mm/min back through the tube (standard)",
                    "IFS: loading slot 2: 1200 mm/min through the tube "
                    "(standard), 300 mm/min into the nozzle (standard)"])
    moves, said, log = serial([old_spool] + swap, tuned, **after)
    ok &= check("tuned swap: says the slow last part too",
                moves[2] == "F10 C2 L80 S2400" and said[1:] == [
                    "IFS: loading slot 2: 2400 mm/min through the tube "
                    "(tuned), 1200 for the last 20 mm, 300 mm/min into the "
                    "nozzle (standard)"]
                and "2400 mm/min back through the tube (tuned)" in said[0])
    for what, saved, steps in (
            ("a new spool", tuned, swap),
            ("a slot not measured", {"ifs_speed": 2400.},
             [old_spool] + swap)):
        moves, said, log = serial(steps, saved, **after)
        ok &= check("tuned swap, %s: fast all the way" % (what,),
                    moves[2] == "F10 C2 L1000 S2400"
                    and "2400 mm/min through the tube (tuned), 300" in said[1]
                    and ("ok", "IFS_SWAP") in log)
    moves, said, log = serial(swap, {"ifs_speed": 1200.}, **after)
    ok &= check("tuned to just the standard speed: said as tuned",
                moves[2] == "F10 C2 L1000 S1200" and
                "1200 mm/min through the tube (tuned), 300" in said[1])
    own = {"ifs_set_speed_tube": 1800., "ifs_set_speed_nozzle": 240.,
           "ifs_set_speed_unload": 900.}
    moves, said, log = serial([old_spool] + swap, dict(tuned, **own), **after)
    ok &= check("set speeds win over the tuned ones, in all three parts",
                moves[:4] == ["F11 C1 L60 S900", "F11 C1 L70 S1800",
                              "F10 C2 L80 S1800", "F10 C2 L90 S240"]
                and ("gcode", "M83\nG1 E90 F240") in log
                and [e[2]["SPEED"] for e in log
                     if e[:2] == ("template", "unload_gcode")] == [900.]
                and [s.count("(set by you)") for s in said] == [2, 2])
    moves, said, log = serial(
        [old_spool] + swap, dict(tuned, ifs_set_speed_tube=900.), **after)
    ok &= check("a set speed below the standard: the whole load at it",
                moves[1:3] == ["F11 C1 L70 S900", "F10 C2 L1000 S900"]
                and "900 mm/min through the tube (set by you), 300" in said[1])
    moves, said, log = serial(
        [old_spool] + swap, None, dict(head, load_speed=1500., push_speed=280.),
        **after)
    ok &= check("speeds changed in [ifs]: used, said as set by the user",
                moves[2] == "F10 C2 L1000 S1500"
                and "1500 mm/min through the tube (set by you), 280 mm/min "
                "into the nozzle (set by you)" in said[1])
    moves, said, log = serial(
        swap, own, args=["--fail-load", "1"],
        head_after=[.9, .5, .5, .5, .5, .5, .9])
    tries = [m for m in moves if m.startswith("F10 C2 L1000")]
    ok &= check("a fast load that fails: tried again at the standard speed",
                tries == ["F10 C2 L1000 S1800", "F10 C2 L1000 S1200"]
                and len([s for s in said if "loading slot 2:" in s]) == 1
                and any("trying again at 1200 mm/min (1 of 3)" in s
                        for s in said) and ("ok", "IFS_SWAP") in log)
    moves, said, log = serial(
        [("IFS_FEED", {"CHANNEL": 2, "SPEED": 700, "LENGTH": 300})], tuned,
        head_after=1)
    ok &= check("IFS_FEED SPEED=: that speed, tuned or not",
                moves == ["F10 C2 L300 S700"] and not said)
    # (slot 2: 100 mm measured, 80 of them fast)
    for length, want in ((90, ["F10 C2 L80 S2400", "F10 C2 L10 S1200"]),
                         (80.5, ["F10 C2 L80.5 S2400"]),
                         (30, ["F10 C2 L30 S2400"])):
        moves, _, log = serial(
            [old_spool, ("IFS_FEED", {"CHANNEL": 2, "LENGTH": length})],
            tuned, dict(head, load_retries=1), head_after=99)
        ok &= check("IFS_FEED LENGTH=%g: no more than that, fast part and "
                    "rest together" % (length,),
                    moves[:len(want)] == want
                    and [m for m in moves if m.startswith("F10")][len(want):]
                    == ["F10 C2 L%g S1200" % (length,)])
    _, said, log = serial([("IFS_TUNE_RESET", {}), ("IFS_SPEED", {})],
                          dict(tuned, **own))
    ok &= check("IFS_TUNE_RESET keeps the set speeds and says so",
                "TUBE 1800" in said[0] and any(
                    "the speeds you set (IFS_SPEED)" in e[1] for e in log
                    if e[0] == "info"))

    # A new spool put in, and one taken out
    def ready(saved, opts=head, args=(), **kw):
        others = [("IFS_SEND", {"CMD": "F23 C%d" % (c,)}) for c in (1, 3, 4)]
        return serial(others + [("@ready", {})], saved, opts, args, **kw)
    line = "IFS: feeding slot 2's new filament in: %s"
    for what, saved, opts, speed, source in (
            ("standard", None, head, 1200, "standard"),
            ("tuned", tuned, head, 2400, "tuned"),
            ("set", dict(tuned, **own), head, 1800, "set by you"),
            ("prefeed_speed changed in [ifs]", tuned,
             dict(head, prefeed_speed=600.), 600, "set by you")):
        moves, said, log = ready(saved, opts, head_after=2)
        ok &= check("new spool, %s: F10 and the way back at %d" % (
                        what, speed),
                    moves[0] == "F10 C2 L600 S%d" % (speed,)
                    and len(moves) > 1
                    and all(m.startswith("F11 C2")
                            and m.endswith(" S%d" % (speed,))
                            for m in moves[1:])
                    and said == [line % "%d mm/min through the tube (%s)" % (
                        speed, source)])
    # The lane model: the sensor at 60 mm, stalls past 1500 mm/min
    moves, said, log = ready(
        {"ifs_speed": 2400.}, dict(head, load_timeout=8, unload_timeout=8),
        ["--max-speed", "1500"], physics=["--sensor-dist", "60"])
    ok &= check("new spool that stalls at the tuned speed: on at 1200",
                [m.split()[3] for m in moves[:3]]
                == ["S2400", "S1200", "S1200"]
                and 500. <= float(moves[1].split()[2][1:]) <= 590.
                and said[1:] == ["IFS: slot 2 stalled at 2400 mm/min, feeding "
                                 "on at 1200"]
                and not any(e[0] == "info" and "failed" in e[1] for e in log))
    # The sensor never reached: 300 mm take 7.5 s at 2400
    moves, said, log = ready(
        {"ifs_speed": 2400.}, dict(head, load_timeout=5, unload_timeout=8,
                                   prefeed_length=300),
        physics=["--sensor-dist", "900"])
    ok &= check("new spool that takes too long at the tuned speed: said so",
                [m.split()[3] for m in moves[:2]] == ["S2400", "S1200"]
                and said[1:] == ["IFS: slot 2 took too long at 2400 mm/min, "
                                 "feeding on at 1200"])
    moves, said, log = serial([("IFS_EJECT", {"SLOT": 2})], own, head_after=99)
    ok &= check("eject at the set speed, said",
                moves == ["F11 C2 L1000 S1800"] and said == [
                    "IFS: ejecting slot 2: 1800 mm/min back through the tube "
                    "(set by you)"])

    # MCU mode
    def mcu(steps, saved=None, tips=None, sensor=150.):
        def setup(mod):
            mod.lanes = Lanes(tips or {2: 0.}, sensor)
            mod.lanes.install(mod)
            inlets(mod, (1, 2))
            mod._presence_event(0.)
        log, mod, feeder, selector, st = run_mcu(
            [setup] + steps, dict(head, mode="mcu", push_length=10),
            objects={"save_variables": SaveVariables(saved)})
        return ([e[1].split("MOVE=")[1] for e in log if e[0] == "gcode"
                 and "ifs_feeder MOVE=" in e[1]],
                [e[1] for e in log if e[0] == "info" and "mm/min" in e[1]],
                mod, log)
    # (pre-fed to 60 mm of the 150)
    for length, want, tries in (
            (90, ["%d 40" % (n,) for n in range(10, 90, 10)] + ["10 20"], []),
            # (short of the sensor: load_retries 0 still tries once at 1200)
            (30, ["10 40", "20 40", "30 40"], ["10 20", "20 20", "30 20"])):
        start = []
        def prepare(mod, start=start):
            mod.load_retries = mod.backoff_length = 0
            start.append(len(mod.printer.log))
        _, _, mod, log = mcu(
            [("IFS_PREFEED", {"CHANNEL": 2}), prepare,
             ("IFS_FEED", {"CHANNEL": 2, "LENGTH": length})], tuned)
        moves = [e[1].split("MOVE=")[1].replace("SPEED=", "").rsplit(" ", 1)[0]
                 for e in log[start[0]:] if "ifs_feeder MOVE=" in str(e[1])]
        ok &= check("MCU IFS_FEED LENGTH=%d: no more than that, fast part and "
                    "rest together" % (length,),
                    [m for m in moves if m[0] != "-"] == want + tries)
    fast = {"ifs_set_speed_tube": 3000.}
    tips = []
    def tip(mod):
        mod.lanes.update()
        tips.append(mod.lanes.tips[2])
    for saved in (None, fast):
        moves, said, mod, log = mcu(
            [lambda mod: setattr(mod, "prefeed_backoff", 0.),
             ("IFS_PREFEED", {"CHANNEL": 2}), tip], saved)
    ok &= check("MCU new spool at 3000: about as close behind the sensor as "
                "at 1200", all(150. <= t <= 172. for t in tips)
                and moves[0].startswith("10 SPEED=50 ")
                and "3000 mm/min through the tube (set by you)" in said[0])
    moves, said, mod, log = mcu(
        [("IFS_PREFEED", {"CHANNEL": 2}),
         lambda mod: mod.lanes.tips.update({1: 0.}),
         ("IFS_SWAP", {"CHANNEL": 2})],
        {"ifs_set_speed_tube": 2400., "ifs_load_dist_2": 60.},
        {1: 200., 2: 0.})
    ok &= check("MCU: a spool that couldn't be pre-fed loads fast all the way",
                any("not pre-fed" in e[1] for e in log if e[0] == "info")
                and len(said) == 1
                and "2400 mm/min through the tube (set by you), 300" in said[0]
                and not any("SPEED=20 " in m for m in moves)
                and ("ok", "IFS_SWAP") in log and not mod.not_fed)
    return ok

# What v1.3.1 sent without tuning or a set speed (standard_moves): serial as on
# the wire without the F13 polls, MCU mode the feeder's moves (mm, mm/s)
STANDARD_MOVES = {
    "swap":
        "F19 | F24 C1 | F11 C1 L60 S600 | F112 | F11 C1 L70 S1200 | F24 C2 "
        "| F10 C2 L1000 S1200 | F112 | F10 C2 L90 S300 | F112 | F39 C2 | "
        "F23 C2",
    "swap, retry":
        "F19 | F24 C1 | F11 C1 L60 S600 | F112 | F11 C1 L70 S1200 | F24 C2 "
        "| F10 C2 L1000 S1200 | F15 | F11 C2 L50 S600 | F10 C2 L1000 S1200 "
        "| F112 | F10 C2 L90 S300 | F112 | F39 C2 | F23 C2",
    "swap, no retries":
        "F19 | F24 C1 | F11 C1 L60 S600 | F112 | F11 C1 L70 S1200 | F24 C2 "
        "| F10 C2 L1000 S1200 | F15 | F11 C2 L130 S600 | F15",
    "new spool":
        "F19 | F23 C1 | F23 C3 | F23 C4 | F24 C2 | F10 C2 L600 S1200 | F112 "
        "| F11 C2 L20 S1200 | F23 C2 | F39 C2",
    "new spool, toolhead full":
        "F19 | F23 C1 | F23 C3 | F23 C4 | F24 C2 | F10 C2 L600 S1200 | F112 "
        "| F23 C2 | F39 C2",
    "new spool, stall":
        "F19 | F23 C1 | F23 C3 | F23 C4 | F24 C2 | F10 C2 L600 S1200 | F15 "
        "| F23 C2",
    "eject":
        "F19 | F24 C2 | F11 C2 L1000 S1200 | F39 C2",
    "eject, stall":
        "F19 | F24 C2 | F11 C2 L1000 S1200 | F15",
    "feed":
        "F19 | F10 C2 L300 S1200 | F112 | F10 C3 L1000 S2400 | F112",
    "MCU new spool":
        "10 20 | 20 20 | 30 20 | 40 20 | 50 20 | 60 20 | -10 20 | -20 20",
    "MCU load":
        "10 20 | 20 20 | 30 20 | 40 20 | 50 20 | 60 20 | 2.5 5 | 5 5 | 7.5 "
        "5 | 10 5",
    "MCU eject":
        "-10 20 | -20 20 | -30 20 | -40 20 | -50 20 | -60 20",
    "MCU feed":
        "10 20 | 20 20 | 30 20 | 40 20 | 50 20 | 60 20 | 25 50 | 50 50 | 75 "
        "50",
}

def standard_moves():
    """Without tuning or a set speed: the moves of v1.3.1, command for
    command (STANDARD_MOVES was printed by its ifs.py)"""
    ok = True
    head = {"head_sensor": "temperature_sensor filamentValue",
            "purge_rounds": 1, "prefeed_backoff": 20.}
    load = [("IFS_SET_CHANNEL", {"CHANNEL": 1}), ("IFS_SWAP", {"CHANNEL": 2})]
    spool = [("IFS_SEND", {"CMD": "F23 C%d" % (c,)}) for c in (1, 3, 4)] \
        + [("@ready", {})]
    seen = {}
    for name, steps, opts, args, after in (
            ("swap", load, {}, [], [.9, .5, .5, .5, .9]),
            ("swap, retry", load, {}, ["--fail-load", "1"],
             [.9, .5, .5, .5, .5, .5, .9]),
            ("swap, no retries", load, {"load_retries": 0},
             ["--fail-load", "1"], [.9] + [.5] * 30),
            ("new spool", spool, {}, [], 2),
            ("new spool, toolhead full", spool, {}, [], 0),
            ("new spool, stall", spool, {}, ["--fail-load", "1"], 99),
            ("eject", [("IFS_EJECT", {"SLOT": 2})], {}, [], 99),
            ("eject, stall", [("IFS_EJECT", {"SLOT": 2})], {},
             ["--fail-unload", "1"], 99),
            ("feed", [("IFS_FEED", {"CHANNEL": 2, "LENGTH": 300}),
                      ("IFS_FEED", {"CHANNEL": 3, "SPEED": 2400})], {}, [],
             [.5, .5, .9, .5, .5, .9])):
        log, st, wire = run_case(None, args, steps, dict(head, **opts), after)
        seen[name] = " | ".join(w[3:] for w in wire if w.startswith("-> ")
                                and w != "-> F13")
    def setup(mod):
        mod.lanes = Lanes({2: 0.}, 45.)
        mod.lanes.install(mod)
        inlets(mod, (1, 2))
        mod._presence_event(0.)
    def park(mod):
        mod.lanes.tips[2] = 0.
    for name, steps in (
            ("MCU new spool", [("IFS_PREFEED", {"CHANNEL": 2})]),
            ("MCU load", [("IFS_SWAP", {"CHANNEL": 2})]),
            ("MCU eject", [("IFS_EJECT", {"SLOT": 2})]),
            ("MCU feed", [("IFS_FEED", {"CHANNEL": 2}), park,
                          ("IFS_FEED", {"CHANNEL": 2, "SPEED": 3000})])):
        log = run_mcu([setup] + steps, dict(
            head, mode="mcu", push_length=10, eject_length=60))[0]
        seen[name] = " | ".join(
            line.split("MOVE=")[1].replace("SPEED=", "").rsplit(" ACCEL", 1)[0]
            for e in log if e[0] == "gcode" for line in e[1].split("\n")
            if "ifs_feeder MOVE=" in line)
    for name in seen:
        ok &= check("no tuning, no set speed: %s as v1.3.1" % (name,),
                    seen[name] == STANDARD_MOVES.get(name))
    return ok

class LateSensor:
    """A toolhead sensor whose reading comes LATE seconds after the fact."""
    def __init__(self, react, adc, late):
        self.react, self.adc, self.late, self.since = react, adc, late, None
    def get_last_value(self):
        now = self.react.monotonic()
        on = self.adc.get_last_value()[1] == .9
        if not on:
            self.since = None
        elif self.since is None:
            self.since = now
        return now, .9 if on and now >= self.since + self.late else .5

def feed_faults():
    """The ways a fast feed goes wrong (the review of the load and unload
    speeds, 2027-01-01)"""
    ok = True
    head = {"head_sensor": "temperature_sensor filamentValue",
            "purge_rounds": 1, "load_timeout": 15, "unload_timeout": 15}
    def serial(steps, saved, opts=None, args=(), **kw):
        """(wire without the F13 polls, console lines, log, ifs)"""
        log, st, wire = run_case(
            None, list(args), steps, dict(head, **(opts or {})),
            objects={"save_variables": SaveVariables(saved)}, **kw)
        return ([w[3:] for w in wire if w.startswith("-> ") and w != "-> F13"],
                [e[1] for e in log if e[0] == "info"], log, run_case.mod)
    def ready(*before):
        return [("IFS_SEND", {"CMD": "F23 C%d" % (c,)}) for c in (1, 3, 4)] \
            + list(before) + [("@ready", {})]
    def sent(wire, *names):
        return [w for w in wire if w.split()[0] in names]
    def no_tries(said):
        return not any("feeding on" in s or "failed" in s for s in said)

    # 1. Another slot's strand in the toolhead: nothing but the IFS ends the
    # feed, and the strand jams on it where the tubes meet (100 mm)
    wire, said, log, mod = serial(ready(), {"ifs_speed": 2400.}, physics=[
        "--tips", "300,0,0,0", "--sensor-dist", "200", "--merge", "100"])
    ok &= check("new spool, another one in the toolhead: standard speed, "
                "one push",
                sent(wire, "F10") == ["F10 C2 L600 S1200"]
                and not any("feeding on" in s for s in said)
                and any("1200 mm/min through the tube (standard)" in s
                        for s in said))

    # 2, 7. MCU mode
    def mcu(steps, saved, tips, sensor, opts=None):
        def setup(mod):
            mod.lanes = Lanes(tips, sensor)
            mod.lanes.install(mod)
            inlets(mod, (1, 2))
            mod._presence_event(0.)
        log, mod, feeder, selector, st = run_mcu(
            [setup] + steps, dict(head, mode="mcu", push_length=10,
                                  prefeed_backoff=0., **(opts or {})),
            objects={"save_variables": SaveVariables(saved)})
        return ([float(e[1].split("SPEED=")[1].split()[0]) for e in log
                 if e[0] == "gcode" and "ifs_feeder MOVE=" in e[1]],
                [e[1] for e in log if e[0] == "info"], log, mod)
    over = []
    mcu([lambda mod: mod._clear_inserted(2), ("IFS_FEED", {"CHANNEL": 2}),
         lambda mod: (mod.lanes.update(), over.append(mod.lanes.tips[2]))],
        {"ifs_set_speed_tube": 3000., "ifs_load_dist_2": 200.}, {2: 0.}, 60.)
    ok &= check("MCU, a measured slot that is there early: stops within "
                "25 mm of the sensor (%.0f)" % (over[0] - 60.,),
                60. <= over[0] <= 85.)
    tuned = {"ifs_speed": 2400.}
    for what, steps, saved, want in (
            ("new spool", [("IFS_PREFEED", {"CHANNEL": 2})], tuned, {20.}),
            ("new spool, set", [("IFS_PREFEED", {"CHANNEL": 2})],
             {"ifs_set_speed_tube": 2400.}, {40.}),
            ("eject", [("IFS_EJECT", {"SLOT": 2})], tuned, {20.}),
            ("slot not measured", [
                lambda mod: mod._clear_inserted(2),
                ("IFS_FEED", {"CHANNEL": 2})], tuned, {20.}),
            ("measured slot", [
                lambda mod: mod._clear_inserted(2),
                ("IFS_FEED", {"CHANNEL": 2})],
             dict(tuned, ifs_load_dist_2=60.), {40., 20.}),
            ("slot not measured, set", [("IFS_FEED", {"CHANNEL": 2})],
             {"ifs_set_speed_tube": 2400.}, {40.})):
        speeds, said, log, mod = mcu(steps, saved, {2: 0.}, 60.,
                                     {"eject_length": 60.})
        ok &= check("MCU, tuned on stock firmware: %s at %s mm/s" % (
                        what, sorted(want)), set(speeds) == want)

    # 3. The way back through the tube stalls above 2000
    for what, steps, tail, tip in (
            ("unload", [("IFS_SET_CHANNEL", {"CHANNEL": 1}),
                        ("IFS_UNLOAD", {})], "C1 L70", 65),
            ("eject", [("IFS_EJECT", {"SLOT": 1})], "C1 L100", 40)):
        wire, said, log, mod = serial(
            steps, {"ifs_set_speed_tube": 3000.}, {"eject_length": 100.},
            ["--max-speed", "2000"], physics=["--tips", "%d,0,0,0" % (tip,)])
        back = sent(wire, "F11", "F15")
        ok &= check("%s that stalls at the set speed: F15, once more at 1200"
                    % (what,), back[-3:] == [
                        "F11 %s S3000" % (tail,), "F15", "F11 %s S1200" % tail]
                    and ("ok", steps[-1][0]) in log and not mod.tube_blocked
                    and "IFS: slot 1 stalled at 3000 mm/min on its way back, "
                    "pulling again at 1200" in said)

    # 4. The gears 15 mm behind the sensor, which reads 0.4 s late: the IFS
    # stalls before the stop. Its fault read first, or the sensor
    for what, poll in (("fault", .05), ("sensor", 3.)):
        def late(mod):
            adc = mod.printer.objects["query_adc"].adc
            name = "temperature_sensor filamentValue"
            adc[name] = LateSensor(mod.reactor, adc[name], .4)
        wire, said, log, mod = serial(
            ready(late), {"ifs_set_speed_tube": 3000.},
            {"poll_interval": poll}, physics=["--sensor-dist", "60"],
            gears=75.)
        ok &= check("new spool, stalled at the gears, %s first: reached, F15, "
                    "backed off" % (what,),
                    sent(wire, "F10") == ["F10 C2 L600 S3000"]
                    and "F15" in wire and bool(sent(wire, "F11"))
                    and all(w.endswith(" S1200") for w in sent(wire, "F11"))
                    and wire[-2:] == ["F23 C2", "F39 C2"]
                    and no_tries(said) and not mod.prefeed_short & 2)
    # ... and without a stall: stopped at the sensor, no status asked first
    log, st, wire = run_case(
        None, [], ready(), dict(head, poll_interval=3.), objects={
            "save_variables": SaveVariables({"ifs_set_speed_tube": 3000.})},
        physics=["--sensor-dist", "60"])
    asked = [w for w in wire if w.startswith("-> ")]
    at = asked.index("-> F112")
    ok &= check("fast new spool at the sensor: F112 is the next command",
                asked[at - 2:at] == ["-> F10 C2 L600 S3000", "-> F13"])

    # 5. A stall 20 mm in, 0.5 s at 2400: the time it stood isn't fed
    wire, said, log, mod = serial(
        ready(), {"ifs_speed": 2400.}, {"poll_interval": .3},
        ["--max-speed", "1500"], physics=["--sensor-dist", "60"])
    ok &= check("new spool that stalls: the rest is no shorter than it is",
                sent(wire, "F10")[1].endswith(" S1200")
                and float(sent(wire, "F10")[1].split()[2][1:]) >= 580.)

    # 6. load_retries: 0
    for part, saved in (("all the way", {}), ("first part",
                                              {"ifs_load_dist_2": 200.})):
        wire, said, log, mod = serial(
            [("IFS_SEND", {"CMD": "F23 C2"}), ("IFS_FEED", {"CHANNEL": 2})],
            dict(saved, ifs_set_speed_tube=1800.), {"load_retries": 0},
            ["--fail-load", "1"], head_after=[.5] * 3 + [.9])
        ok &= check("load_retries 0, a fast try fails (%s): one at 1200" % (
                        part,),
                    [w.split()[3] for w in sent(wire, "F10")]
                    == ["S1800", "S1200"] and ("ok", "IFS_FEED") in log
                    and any("at 1200 mm/min (1 of 1)" in s for s in said))

    # 8. Tuned with a low load_speed: never slower than the options
    for what, steps, want in (
            ("new spool", ready(), ["F10 C2 L600 S1200"]),
            ("eject", [("IFS_EJECT", {"SLOT": 2})], ["F11 C2 L1000 S1200"])):
        wire, said, log, mod = serial(steps, {"ifs_speed": 300.},
                                      {"prefeed_backoff": 0.}, head_after=99)
        ok &= check("tuned to 300: %s at the standard speed" % (what,),
                    sent(wire, "F10", "F11") == want
                    and any("1200 mm/min" in s and "(standard)" in s
                            for s in said))
    return ok

def print_faults(serial):
    """What the fault hunt found (2026-12-27): a spool that ends in a colour
    change, an unload by hand in a running print, a strand whose end has
    left the feeder, a strand in the tube after a power cut, the runout's
    message, saves refused in a timer, the shutdown analysis."""
    ok = True
    mode = "serial" if serial else "MCU"
    seen = {}
    def here(what, cond):
        return check("print faults, %s: %s" % (mode, what), cond)
    def run(body, saved=None, opts=None):
        """body(mod, env) with the printer of a print that runs: slots 1-3
        filled, slot 1 loaded, filament in the toolhead."""
        opts = dict({"head_sensor": "temperature_sensor filamentValue",
                     "before_gcode": "BEFORE", "after_gcode": "AFTER",
                     "abort_gcode": "ABORT", "cut_gcode": "CUT",
                     "find_settle": 0.}, **(opts or {}))
        class Env:
            pass
        def setup(mod):
            env = Env()
            env.saves = KlippySaves(mod, dict({"ifs_loaded": 1},
                                              **(saved or {})))
            mod._load_variables()
            objects = mod.printer.objects
            env.head = head = HeadValue()
            head.value = .9
            objects["query_adc"].adc["temperature_sensor filamentValue"] = \
                head
            env.sensor = objects["filament_switch_sensor toolhead"] = \
                RunoutSensor(True)
            env.sensor.runout_gcode, env.sensor.runout_pause = object(), True
            env.sensor.min_event_systime = 0.
            env.runouts = []
            env.sensor._runout_event_handler = env.runouts.append
            env.ps = objects["print_stats"] = PrintStats("printing")
            env.pr = objects["pause_resume"] = PauseResume(False)
            env.vsd = objects["virtual_sdcard"] = FileReader()
            mod.is_ready = True
            with mod.mutex:
                mod._query_status()
            def do(cmd, **params):
                """The console text and the error of a command"""
                mark = len(mod.gcode.log)
                env.error = ""
                try:
                    with mod.gcode.get_mutex():
                        getattr(mod, "cmd_" + cmd)(
                            GCmd(mod.gcode.log, **params))
                except CommandError as e:
                    env.error = str(e)
                env.lines = mod.gcode.log[mark:]
                return [e[1] for e in env.lines if e[0] == "info"]
            env.do = do
            body(mod, env)
        if serial:
            run_case(None, ["--silk", "7"], [setup], opts)
        else:
            def mcu(mod):
                inlets(mod, (1, 2, 3))
                for _ in range(2):
                    mod._presence_event(0.)
                setup(mod)
            run_mcu([mcu], dict(opts, mode="mcu"))
    def moves(mod):
        """The lane and extruder steps recorded, not run"""
        steps = []
        def rec(name):
            def step(*args, **kw):
                steps.append((name,) + args)
            return step
        for name in ("_select", "_release", "_lane_move", "_push",
                     "_ensure_hot"):
            setattr(mod, name, rec(name))
        mod._run_template = lambda t, **kw: steps.append((t.name,))
        def unload(chan, length=None):
            steps.append(("_unload", chan))
        mod._unload = unload
        def load(chan, length, speed, fast=None):
            steps.append(("_load", chan))
        mod._load = load
        return steps

    # The spool ended while the swap had the runout switched off
    def dry(mod, env):
        react = mod.reactor
        def swap(gcmd, chans, func, old, new, *args, **kw):
            mod._set_channel(new)
            env.head.value, env.sensor.filament_present = env.after
        mod._with_heat = swap
        def case(name, after=(.5, False), **sensor):
            env.after = after
            env.head.value, env.sensor.filament_present = .9, True
            env.sensor.min_event_systime = 0.
            env.sensor.sensor_enabled = sensor.get("on", True)
            env.sensor.runout_pause = sensor.get("pause", True)
            del env.runouts[:]
            sent = env.pr.sent
            with mod.gcode.get_mutex():
                mod._set_channel(1)
            said = env.do("IFS_SWAP", CHANNEL=2)
            react.pause(react.monotonic() + .1)
            seen[name] = (len(env.runouts), env.pr.sent - sent, env.error,
                          any("filament ended during" in m for m in said))
        env.vsd.from_file = True
        case("dry")
        seen["dry busy"] = env.sensor.min_event_systime == react.NEVER
        case("dry, no pause", pause=False)
        case("dry, off", on=False)
        case("dry, one look", (.5, True))
        case("dry, other look", (.9, False))
        case("fine", (.9, True))
        env.head.t = 0.
        case("dry, silent")
        env.head.t = 1.
        env.pr.paused = True
        case("dry, paused")
        env.pr.paused, env.ps.state = False, "standby"
        case("dry, idle")
        env.ps.state = "paused"
        mod.refill_busy = True
        case("dry, refill")
        mod.refill_busy = False
        # Auto-refill on, the slot reads empty: another one is armed
        env.ps.state = "printing"
        mod.auto_refill = True
        for slot in (2, 3):
            mod.materials[slot - 1].update(type="PLA", color="#FF0000")
        silk = 5
        if serial:
            query = mod._query_status
            def status():
                st = query()
                st["silk_state"] = silk
                mod.last_status["silk_state"] = silk
                return st
            mod._query_status = status
        else:
            mod._query_status = lambda: mod.last_status.update(
                silk_state=silk) or mod.last_status
        case("dry, armed")
        seen["armed"] = mod.refill_pending
    run(dry)
    ok &= here("a spool that ends in a change: the runout follows, paused",
               seen.get("dry") == (1, 1, "", True) and seen.get("dry busy"))
    ok &= here("without pause_on_runout: only the runout's G-code",
               seen.get("dry, no pause") == (1, 0, "", True))
    for name in ("dry, off", "dry, one look", "dry, other look", "fine",
                 "dry, silent", "dry, paused", "dry, idle"):
        ok &= here("no runout (%s)" % (name,),
                   seen.get(name) == (0, 0, "", False))
    ok &= here("the refill's own swap ran dry: it stops, no RESUME",
               seen.get("dry, refill") == (
                   0, 0, "slot 2 ran out too while it was loaded", False))
    ok &= here("auto-refill: another slot is armed before the runout",
               seen.get("dry, armed") == (1, 1, "", True)
               and seen.get("armed") == (2, 3))

    # Unloads and loads by hand in a running print
    def refuse(mod, env):
        ran = []
        mod._with_heat = lambda *a, **kw: ran.append("heat")
        mod._run = lambda *a, **kw: ran.append("run")
        def case(name):
            for cmd, params in (("IFS_UNLOAD", {}),
                                ("IFS_EJECT", {"SLOT": 1}),
                                ("IFS_RETRACT", {"CHANNEL": 1}),
                                ("IFS_LOAD", {"SLOT": 2}),
                                ("IFS_EJECT", {"SLOT": 2}),
                                ("IFS_RETRACT", {"CHANNEL": 2})):
                del ran[:]
                env.do(cmd, **params)
                seen.setdefault(name, []).append(
                    env.error if env.error else bool(ran))
        case("hand")
        env.vsd.from_file = True
        case("file")
        # Waited for RESUME: the file goes on, print_stats says so later
        env.vsd.from_file, env.ps.state = False, "paused"
        case("resumed")
        # Waited for PAUSE: the file's reader has stopped
        env.vsd.active, env.ps.state = False, "printing"
        case("pausing")
        env.pr.paused, env.ps.state = True, "paused"
        case("paused")
        env.pr.paused, env.ps.state = False, "complete"
        case("done")
    run(refuse)
    def no(cmd):
        return ("%s: refused while a print runs, it would go on %s. Pause "
                "the print first (PAUSE), then send it again" % (
                    cmd, "with this slot's filament" if cmd == "IFS_LOAD"
                    else "without filament"))
    ok &= here("by hand in a print: refused, other slots not",
               seen.get("hand") == [no("IFS_UNLOAD"), no("IFS_EJECT"),
                                    no("IFS_RETRACT"), no("IFS_LOAD"),
                                    True, True])
    ok &= here("by hand, waited for RESUME: refused as well",
               seen.get("resumed") == seen.get("hand"))
    for name in ("file", "pausing", "paused", "done"):
        ok &= here("unload and load let through (%s)" % (name,),
                   seen.get(name) == [True] * 6)

    # A swap by hand that fails in a running print: it pauses
    def fails(mod, env):
        steps = moves(mod)
        def load(chan, length, speed, fast=None):
            raise ifs.IfsError("jam")
        mod._load = load
        for name in ("hand", "file", "resumed", "pausing"):
            env.vsd.from_file = name == "file"
            env.vsd.active = name != "pausing"
            env.ps.state = "paused" if name in ("resumed",
                                                "pausing") else "printing"
            env.pr.paused = name == "pausing"
            with mod.gcode.get_mutex():
                mod._set_channel(1)
            del steps[:]
            sent = env.pr.sent
            env.do("IFS_SWAP", CHANNEL=2)
            seen["fails " + name] = (
                env.pr.sent - sent, ("gcode", "PAUSE") in env.lines,
                "jam" in env.error, steps[-1][0])
    run(fails)
    ok &= here("a swap by hand fails in a print: way back, then paused",
               seen.get("fails hand") == (1, True, True, "after_gcode"))
    ok &= here("the same after a wait for RESUME, not in the pause",
               seen.get("fails resumed") == (1, True, True, "after_gcode")
               and seen.get("fails pausing") == (0, False, True,
                                                 "abort_gcode"))
    ok &= here("the file's own: its error stops the print, as before",
               seen.get("fails file") == (0, False, True, "abort_gcode"))

    # The loaded strand's end has left the feeder
    def end(mod, env):
        steps = moves(mod)
        now = mod.reactor.monotonic()
        silk = mod.last_status["silk_state"]
        env.ps.state, env.vsd.active = "standby", False
        def push(old, new):
            steps.append(("out", old, new))
        def poll(t, value):
            mod.last_status["silk_state"] = value
            mod._watch_loaded_end(now + t)
            if mod._end_value() != mod.saved_end:
                mod._poll_save(mod._save_loaded_end)
            return mod.loaded_end
        real, mod._purge_out = mod._purge_out, push
        seen["end"] = [poll(0., silk), poll(1., silk & ~1),
                       poll(2., silk), poll(4., silk & ~1),
                       poll(5., silk & ~1), poll(6., silk & ~1),
                       poll(20., silk)]
        seen["end saved"] = env.saves.file.get("ifs_loaded_end")
        # The poll itself: soon again once the slot reads empty
        status, mod._query_status = mod._query_status, lambda: None
        counts, mod._read_counts = mod._read_counts, lambda: None
        prefeed, mod.prefeed = mod.prefeed, False
        mod.loaded_end = mod.saved_end = 0
        mod.last_status["silk_state"] = silk & ~1
        interval, mod.status_interval = mod.status_interval, 5.
        seen["end poll"] = [mod._status_event(t) - t for t in (
            now + 30., now + 31., now + 32.)]
        mod._query_status, mod._read_counts = status, counts
        mod.prefeed = prefeed
        mod.status_interval = interval
        # Found while a command held the G-code mutex, which then restarts
        env.saves.file.pop("ifs_loaded_end", None)
        mod.saved_end = 0
        with mod.gcode.get_mutex():
            mod._handle_request_restart(0.)
        seen["end restart"] = env.saves.file.get("ifs_loaded_end")
        mod.last_status["silk_state"] = silk
        env.do("IFS_UNLOAD")
        seen["end unload"] = [s for s in steps if s[0] in (
            "out", "_unload", "cut_gcode")], env.error
        seen["end after"] = (mod.loaded_end,
                             env.saves.file.get("ifs_loaded_end"))
        # And a change
        with mod.gcode.get_mutex():
            mod._set_channel(1)
        mod.loaded_end = 1
        del steps[:]
        with mod.mutex:
            mod._swap(1, 2)
        seen["end swap"] = [s for s in steps if s[0] in (
            "out", "_unload", "cut_gcode", "_load")]
        # Empty toolhead: nothing left of it
        with mod.gcode.get_mutex():
            mod._set_channel(1)
        mod.loaded_end = 1
        env.head.value, env.sensor.filament_present = .5, False
        seen["end gone"] = poll(30., silk)
        # The purge itself, for an unload
        env.head.value = .9
        rounds = []
        def template(t, **kw):
            rounds.append(t.name)
            if rounds.count("purge_gcode") == 2:
                env.head.value = .5
        mod._run_template = template
        mark = len(mod.gcode.log)
        with mod.mutex:
            real(1, 0)
        seen["end purge"] = rounds, [e[1] for e in mod.gcode.log[mark:]
                                     if e[0] == "info"]
        # At its limit: the slot has filament (an old record) or not
        env.head.value = .9
        mod._run_template = lambda t, **kw: None
        for name, value in (("full", silk), ("empty", silk & ~1)):
            mod.last_status["silk_state"] = value
            mod.loaded_end = 1
            with mod.gcode.get_mutex():
                mod._save_loaded_end()
            try:
                with mod.mutex:
                    real(1, 2)
            except ifs.IfsError as e:
                seen["end limit " + name] = (
                    mod.loaded_end, env.saves.file.get("ifs_loaded_end"),
                    "try again (slot 1 is then cut" in str(e))
        # Named by hand
        mod.last_status["silk_state"] = silk
        with mod.gcode.get_mutex():
            mod._set_channel(1)
        seen["end named"] = [mod.loaded_end]
        env.do("IFS_SET_CHANNEL", CHANNEL=1)
        seen["end named"] += [mod.loaded_end,
                              env.saves.file.get("ifs_loaded_end")]
    run(end)
    ok &= here("the end past the feeder: known after 2 s without, kept",
               seen.get("end") == [0, 0, 0, 0, 0, 1, 1]
               and seen.get("end saved") == 1)
    ok &= here("until then the poll comes every second",
               seen.get("end poll") == [1., 1., 5.])
    ok &= here("found in a long command: saved before its restart",
               seen.get("end restart") == 1)
    ok &= here("its unload pushes it out, no cut",
               seen.get("end unload") == ([("out", 1, 0)], "")
               and seen.get("end after") == (0, None))
    ok &= here("a change pushes it out, then loads",
               seen.get("end swap") == [("out", 1, 2), ("_load", 2)])
    ok &= here("the toolhead empty: forgotten", seen.get("end gone") == 0)
    ok &= here("pushed out for an unload: its rounds and text",
               seen.get("end purge") == (
                   ["purge_start_gcode", "purge_gcode", "purge_gcode"],
                   ["IFS: slot 1 ran out at the IFS: purging the rest of its "
                    "filament at the purge box, up to about 1100 mm"]))
    ok &= here("the purge's limit, the slot has filament: not its end",
               seen.get("end limit full") == (0, None, True))
    ok &= here("the purge's limit, the slot empty: still its end",
               seen.get("end limit empty") == (1, 1, False))
    ok &= here("IFS_SET_CHANNEL by hand: forgotten",
               seen.get("end named") == [1, 0, None])
    for value, want in ((1, (1, False)), (-1, (1, True)), (2, (0, False)),
                        ("x", (0, False))):
        def load_end(mod, env):
            seen["end start"] = mod.loaded_end, mod.end_loose
        run(load_end, {"ifs_loaded_end": value})
        ok &= here("after a start, saved %r" % (value,),
                   seen.pop("end start", None) == want)

    # A failed unload names the way out
    def stuck(mod, env):
        for name, exc in (("full", ifs.HeadNotClear("unload channel 1: "
                                                    "filament still there")),
                          ("print", ifs.HeadNotClear("unload channel 1: x")),
                          ("guess", ifs.HeadNotClear("unload channel 1: x")),
                          ("stall", ifs.IfsError("unload channel 1 faulted",
                                                 fault=True))):
            def until(*args, exc=exc, **kw):
                raise exc
            mod._select = lambda chan: None
            mod._run_template = lambda t, **kw: None
            mod._retract_until_clear = until
            env.ps.state = "paused" if name in ("print",
                                                "guess") else "standby"
            with mod.gcode.get_mutex():
                mod._set_channel(1, "adopted" if name == "guess" else "kiln")
            try:
                mod._unload(1)
            except ifs.IfsError as e:
                seen["stuck " + name] = str(e)
    run(stuck)
    for name in ("full", "stall"):
        said = str(seen.get("stuck " + name))
        ok &= here("an unload that doesn't clear says what to do (%s)" % name,
                   said.startswith("unload channel 1")
                   and "IFS_SET_CHANNEL CHANNEL=0, then IFS_FIND_HEAD_SLOT"
                   in said)

    for name in ("print", "guess"):
        said = str(seen.get("stuck " + name))
        ok &= here("in a pause only what works there (%s)" % (name,),
                   "ull it out at the toolhead by hand" in said
                   and "IFS_SET_CHANNEL CHANNEL=" in said
                   and "IFS_FIND_HEAD_SLOT" not in said)

    # A new spool's pre-feed pushed an old end into the toolhead
    def pushed(mod, env):
        steps = moves(mod)
        env.ps.state = "standby"
        with mod.gcode.get_mutex():
            mod._set_channel(0)
        # The back-off: a strand fed further than it; one fed 60 mm, parked
        # (the toolhead clears) or behind an old end (it doesn't)
        seen["back"] = []
        for fed, clears in ((400., True), (60., True), (60., False),
                            (10., False)):
            env.head.value, moved = .9, []
            def back(length, moved=moved, clears=clears):
                moved.append(length)
                if clears:
                    env.head.value = .5
            mod.pushed_end = 0
            mod._prefeed_back(2, fed, back)
            seen["back"].append((moved, mod.pushed_end))
        seen["back"].append(mod.end_gap)
        mod.pushed_end = 0
        env.head.value = .5
        mod._note_pushed_end(2, 40.)
        seen["pushed clear"] = mod.pushed_end
        env.head.value = .9
        mod._note_pushed_end(2, 40.)
        mark = len(mod.gcode.log)
        mod._watch_print(mod.reactor.monotonic())
        seen["pushed"] = (mod.channel, mod.loaded_end, mod.end_loose,
                          env.saves.file.get("ifs_loaded_end"),
                          mod.channel_source,
                          any("pushed the end of the old one" in e[1]
                              for e in mod.gcode.log[mark:]
                              if e[0] == "info"))
        env.ps.state, env.pr.paused = "paused", True
        env.do("RESUME_CHECK")
        seen["pushed resume"] = env.error
        env.ps.state, env.pr.paused = "printing", False
        env.vsd.from_file = True
        def template(t, **kw):
            steps.append((t.name,))
            if t.name == "purge_gcode" and ("_load", 2) not in steps:
                env.head.value = .5
        mod._run_template = template
        def load(chan, length, speed, fast=None):
            steps.append(("_load", chan))
            env.head.value = .9
        mod._load = load
        env.do("IFS_SWAP", CHANNEL=2)
        seen["pushed swap"] = [s[:2] for s in steps if s[0] in (
            "_lane_move", "_push", "_load", "cut_gcode", "_unload")]
        seen["pushed after"] = (mod.channel, mod.loaded_end, mod.end_loose,
                                env.error)
    run(pushed, None, {"purge_rounds": 1})
    ok &= here("a pre-feed's back-off keeps the strand in the feeder",
               seen.get("back") == [([100.], 0), ([35., 65.], 0),
                                    ([35.], 2), ([25.], 2), 25.])
    ok &= here("a pre-feed that leaves the toolhead clear: nothing",
               seen.get("pushed clear") == 0)
    ok &= here("an old end pushed up by a pre-feed: recorded, said",
               seen.get("pushed") == (2, 2, True, -2, "adopted",
                                          True))
    ok &= here("RESUME refused with it",
               "the toolhead has no filament" in str(
                   seen.get("pushed resume")))
    ok &= here("a load of the slot pushes it out first",
               seen.get("pushed swap") == [
                   ("_push", 2), ("_push", 2), ("_load", 2),
                   ("_push", 2)]
               and seen.get("pushed after") == (2, 0, False, ""))

    # The strand a power cut left moving
    def record(mod, env):
        steps = moves(mod)
        script = mod.gcode.run_script_from_command
        def saves(text):
            if text.startswith("SAVE_VARIABLE"):
                name, value = save_variable(text)
                if name in ("ifs_strand_move", "ifs_loaded"):
                    steps.append((name, value))
            script(text)
        mod.gcode.run_script_from_command = saves
        with mod.mutex:
            mod._swap(1, 2)
        seen["record"] = [s for s in steps if s[0] in (
            "ifs_strand_move", "ifs_loaded", "cut_gcode", "_unload",
            "_load")]
    run(record, None, {"purge_rounds": 1})
    ok &= here("a change saves what moves before it moves",
               seen.get("record") == [
                   ("ifs_strand_move", [1, 2]), ("cut_gcode",),
                   ("_unload", 1), ("ifs_loaded", 0), ("_load", 2),
                   ("ifs_loaded", 2)])
    def after_cut(name, saved, value, then=None):
        def body(mod, env):
            steps = moves(mod)
            env.ps.state = "standby"
            env.head.t = 0.
            env.head.value = value
            env.sensor.filament_present = value > .72
            now = mod.reactor.monotonic()
            mod._watch_print(now)
            early = mod.strand_open
            env.head.t = 1.
            mark = len(mod.gcode.log)
            mod._watch_print(now)
            said = [e[1] for e in mod.gcode.log[mark:] if e[0] == "info"]
            seen[name] = (early, mod.channel, mod.tube_left, len(said))
            if then is not None:
                then(mod, env, steps)
        run(body, saved)
    def change(name, new, fail=False, cmd="IFS_SWAP"):
        def then(mod, env, steps):
            if fail:
                def lane(*args):
                    raise ifs.IfsError("stall")
                mod._lane_move = lane
            del steps[:]
            if cmd == "IFS_FEED":
                env.do(cmd, CHANNEL=new)
            else:
                env.do(cmd, **({"CHANNEL": new} if new else {}))
            seen[name] = ([s[:2] for s in steps if s[0] in (
                "_lane_move", "_load")], env.error, mod.tube_blocked,
                mod.channel)
        return then
    def again(name):
        def then(mod, env, steps):
            seen[name] = (mod.channel_source, mod.strand_move,
                          env.saves.file.get("ifs_loaded_source"),
                          env.saves.file.get("ifs_strand_move"))
            env.ps.state, env.pr.paused = "paused", True
            env.vsd.active = False
            def unload(chan):
                steps.append(("_unload", chan))
                env.head.value = .5
            def load(chan, length, speed, fast=None):
                steps.append(("_load", chan))
                env.head.value = .9
            mod._unload, mod._load = unload, load
            del steps[:]
            env.do("IFS_LOAD", SLOT=mod.channel)
            seen[name] += ([s[0] for s in steps if s[0] in (
                "cut_gcode", "_unload", "_load")], env.error,
                mod.channel_source)
        return then
    out = {"ifs_loaded": 1, "ifs_strand_move": [1, 2]}
    after_cut("cut out", out, .5, change("cut out 2", 2))
    ok &= here("cut in an unload, toolhead empty: slot 1 in the tube",
               seen.get("cut out") == (1, 1, 1, 1))
    ok &= here("the next load pulls it back first",
               seen.get("cut out 2") == (
                   [("_lane_move", 1), ("_load", 2)], "", False, 2))
    after_cut("x", out, .5, change("cut out 1", 1))
    ok &= here("a load of the slot itself: it feeds on",
               seen.get("cut out 1") == ([("_load", 1)], "", False, 1))
    after_cut("x", out, .5, change("cut out 3", 2, True))
    said = seen.get("cut out 3")
    ok &= here("the pull fails: the tube is blocked, the error says what",
               said and said[0] == [] and said[2:] == (True, 0)
               and "IFS_FIND_HEAD_SLOT SLOT=1" in said[1])
    after_cut("x", out, .5, change("cut out 4", 2, cmd="IFS_FEED"))
    ok &= here("a raw feed of another slot: refused, says what",
               "IFS_FIND_HEAD_SLOT SLOT=1" in seen.get("cut out 4")[1])
    def pause(mod, env, steps):
        env.ps.state, env.pr.paused = "paused", True
        env.vsd.active = False
        change("cut out 5", 2, cmd="IFS_FEED")(mod, env, steps)
        change("cut out 6", 2, True)(mod, env, steps)
        env.do("IFS_LOAD", SLOT=3)
        seen["cut out 7"] = env.error
        env.do("IFS_SET_CHANNEL", CHANNEL=0)
        seen["cut out 8"] = env.error, mod.tube_blocked
        mod.tube_blocked = True
        env.do("IFS_LOAD", SLOT=3)
        seen["cut out 9"] = env.error
    after_cut("x", out, .5, pause)
    for name in ("cut out 5", "cut out 6", "cut out 7", "cut out 9"):
        said = seen.get(name)
        said = said if isinstance(said, str) else said[1]
        ok &= here("in a pause only a way that works there (%s)" % (name,),
                   "Pull it out by hand, then IFS_SET_CHANNEL CHANNEL=0"
                   in said and "IFS_FIND_HEAD_SLOT" not in said)
    ok &= here("and it works", seen.get("cut out 8") == ("", False))
    after_cut("cut full", out, .9, again("cut full load"))
    ok &= here("cut in an unload, filament there: slot 1 still loaded",
               seen.get("cut full") == (1, 1, 0, 0))
    after_cut("cut in", {"ifs_loaded": 0, "ifs_strand_move": [1, 2]}, .5,
              change("cut in 3", 3))
    ok &= here("cut in a load, toolhead empty: slot 2 in the tube",
               seen.get("cut in") == (2, 0, 2, 1)
               and seen.get("cut in 3") == (
                   [("_lane_move", 2), ("_load", 3)], "", False, 3))
    after_cut("cut in full", {"ifs_loaded": 0, "ifs_strand_move": [1, 2]}, .9,
              again("cut in full load"))
    for name in ("cut full load", "cut in full load"):
        ok &= here("maybe cut: adopted, a plain load loads it (%s)" % (name,),
                   seen.get(name) == ("adopted", None, "adopted", None,
                                      ["cut_gcode", "_unload", "_load"], "",
                                      "kiln"))
    ok &= here("cut in a load, filament there: slot 2 loaded",
               seen.get("cut in full") == (2, 2, 0, 1))
    for name, saved in (
            ("a change that ended", {"ifs_loaded": 2,
                                     "ifs_strand_move": [1, 2]}),
            ("an unload that ended", {"ifs_loaded": 0,
                                      "ifs_strand_move": [1, 0]}),
            ("nothing saved", {}),
            ("no use", {"ifs_strand_move": [1, "x"]}),
            ("a blocked tube", dict(out, ifs_tube_blocked=True))):
        after_cut("x", saved, .5)
        ok &= here("no strand in the tube: %s" % (name,),
                   seen.get("x", (1,))[0] == 0 and seen["x"][2:] == (0, 0))

    # An unload that fails after the cut, the filament still at the toolhead:
    # it doesn't count as in the nozzle any more
    def failing(mod, env, steps, err):
        def unload(chan, length=None):
            steps.append(("_unload", chan))
            if err:
                raise err[0]("unload channel %d: stuck" % (chan,))
            env.head.value = .5
        def load(chan, length, speed, fast=None):
            steps.append(("_load", chan))
            env.head.value = .9
        mod._unload, mod._load = unload, load
    def state(mod, env):
        return (mod.channel, mod.channel_source,
                env.saves.file.get("ifs_loaded_source"),
                env.saves.file.get("ifs_strand_move"))
    def resume(mod, env, force=None):
        said = env.do("RESUME_CHECK", **(
            {} if force is None else {"FORCE": force}))
        return env.error, said
    def moved(steps):
        out = [s[0] for s in steps if s[0] in (
            "cut_gcode", "_unload", "_load")]
        del steps[:]
        return out
    def cut_source(mod):
        return getattr(mod, "cut_source", "")
    def cut_swap(mod, env):
        # The IFS restarts in the file's change; the next print starts with
        # the slot that was cut
        steps, err = moves(mod), [ifs.IfsError]
        failing(mod, env, steps, err)
        env.vsd.from_file = True
        env.do("IFS_SWAP", CHANNEL=2)
        seen["cut swap"] = state(mod, env), bool(env.error), moved(steps)
        env.do("FIRST_LOADED", CHANNEL=1)
        del err[:]
        env.do("IFS_SWAP", CHANNEL=1)
        seen["cut swap again"] = (state(mod, env)[:3], env.error,
                                  moved(steps), cut_source(mod))
        env.do("IFS_SWAP", CHANNEL=1)
        seen["cut swap loaded"] = env.error, moved(steps)
    run(cut_swap, None, {"purge_rounds": 1})
    ok &= here("a change's unload fails: slot 1 is maybe cut",
               seen.get("cut swap") == (
                   (1, "adopted", "adopted", [1, 0]), True,
                   ["cut_gcode", "_unload"]))
    ok &= here("... the next print with it loads it again",
               seen.get("cut swap again") == (
                   (1, "kiln", None), "", ["cut_gcode", "_unload", "_load"],
                   "") and seen.get("cut swap loaded") == ("", []))
    def cut_unload(mod, env):
        # By hand in a pause
        steps, err = moves(mod), [ifs.IfsError]
        failing(mod, env, steps, err)
        env.ps.state, env.pr.paused = "paused", True
        env.vsd.active = False
        env.do("IFS_UNLOAD")
        seen["cut unload"] = state(mod, env)
        seen["cut resume"] = resume(mod, env)
        seen["cut force"] = resume(mod, env, 1), state(mod, env)
        seen["cut forced"] = resume(mod, env)
        env.do("IFS_UNLOAD")
        moved(steps)
        env.head.value, env.sensor.filament_present = .5, False
        seen["cut empty"] = resume(mod, env)
        env.head.value, env.sensor.filament_present = .9, True
        env.do("IFS_LOAD", SLOT=1)
        seen["cut same"] = resume(mod, env), mod.resume_needs
        env.do("IFS_SET_CHANNEL", CHANNEL=1)
        seen["cut named"] = resume(mod, env), state(mod, env)
        env.do("IFS_UNLOAD")
        del err[:]
        moved(steps)
        env.do("IFS_LOAD", SLOT=1)
        seen["cut loaded"] = (resume(mod, env), moved(steps),
                              state(mod, env)[:3])
        env.do("IFS_UNLOAD")
        seen["unloaded"] = env.error, state(mod, env)[0], cut_source(mod)
    run(cut_unload, None, {"purge_rounds": 1})
    ok &= here("an unload in a pause fails: maybe cut",
               seen.get("cut unload") == (1, "adopted", "adopted", [1, 0]))
    ok &= here("... RESUME refused, says to load it again",
               seen.get("cut resume", ("",))[0].startswith(
                   "RESUME refused: the unload of slot 1 failed")
               and "IFS_LOAD SLOT=1" in seen["cut resume"][0]
               and "FORCE=1" in seen["cut resume"][0])
    ok &= here("... FORCE=1 resumes, then no more questions",
               seen.get("cut force") == (
                   ("", ["IFS: resuming with FORCE=1, although slot 1's "
                         "filament may be cut"]),
                   (1, "adopted", "adopted", None))
               and seen.get("cut forced") == ("", []))
    ok &= here("... pulled out by hand: no filament, as ever",
               "the toolhead has no filament" in seen.get(
                   "cut empty", ("",))[0])
    ok &= here("... its load fails too: RESUME waits for it",
               seen.get("cut same", ((("",),), 0))[1] == 1
               and seen["cut same"][0][0].startswith(
                   "RESUME refused: the colour change to slot 1 failed"))
    ok &= here("... named by hand: the user's word",
               seen.get("cut named") == (("", []), (1, "user", "user", None)))
    ok &= here("... loaded again: RESUME goes",
               seen.get("cut loaded") == (
                   ("", []), ["cut_gcode", "_unload", "_load"],
                   (1, "kiln", None)))
    ok &= here("an unload that works: nothing loaded, not cut",
               seen.get("unloaded") == ("", 0, ""))
    def twice(source):
        def body(mod, env):
            # The strand stays in the toolhead: the real _unload's error
            mod._run_template = lambda t, **kw: None
            def full(chan, length, speed, what, **kw):
                raise err[0](what + ": filament still in the toolhead")
            mod._retract_until_clear = full
            mod._select = mod._ensure_hot = lambda *args: None
            env.ps.state, env.vsd.active = "standby", False
            mod.channel_source = source
            for err[0] in (ifs.IfsError, ifs.HeadNotClear, ifs.HeadNotClear):
                env.do("IFS_UNLOAD", SLOT=1)
                seen.setdefault("twice " + source, []).append(
                    (mod.channel, "only a guess" in env.error,
                     "the strand there is stuck" in env.error))
        err = [None]
        return body
    for source in ifs.LOADED_SOURCES:
        run(twice(source))
    ok &= here("stuck again and again: a slot Kiln knows stays recorded",
               seen.get("twice kiln") == seen.get("twice user")
               == [(1, False, True)] * 3)
    ok &= here("... one it only guessed at the start doesn't",
               seen.get("twice adopted", [])[:2] == [(1, False, True),
                                                     (0, True, False)])
    def cut_cold(mod, env):
        # Stopped before the cut (the heat wait): nothing has moved
        steps = moves(mod)
        failing(mod, env, steps, [])
        def hot():
            raise ifs.IfsError("heating failed")
        mod._ensure_hot = hot
        env.ps.state, env.vsd.active = "standby", False
        env.do("IFS_UNLOAD")
        seen["cut cold"] = (state(mod, env), env.error, cut_source(mod),
                            moved(steps))
    run(cut_cold)
    ok &= here("an unload that stops before the cut: slot 1 still loaded",
               seen.get("cut cold") == ((1, "kiln", None, None),
                                        "IFS: heating failed", "", []))
    after_cut("cut restart", dict(out, ifs_strand_move=[1, 0],
                                  ifs_loaded_source="adopted"), .9,
              again("cut restart load"))
    ok &= here("a restart with it cut: loaded again too",
               seen.get("cut restart") == (1, 1, 0, 0)
               and seen.get("cut restart load") == (
                   "adopted", None, "adopted", None,
                   ["cut_gcode", "_unload", "_load"], "", "kiln"))

    # The runout's text, a refused save, the shutdown analysis
    def small(mod, env):
        env.ps.state, env.pr.paused = "paused", True
        env.head.value, env.sensor.filament_present = .5, False
        seen["said"] = env.do("IFS_RUNOUT")
        env.head.value = .9
        seen["said full"] = env.do("IFS_RUNOUT")
        env.head.value, env.ps.state = .5, "standby"
        seen["said idle"] = env.do("IFS_RUNOUT")
        with mod.gcode.get_mutex():
            mod._set_channel(0)
        ran = []
        def refused(*args):
            ran.append("asked")
            raise CommandError("Lost communication")
        inner, mod._save_variable = mod._save_variable, refused
        mod.adopt_pending = False
        mod.saved_end = mod._end_value() + 1
        try:
            mod._status_event(mod.reactor.monotonic())
            ran.append("polled")
        except CommandError as e:
            ran.append(str(e))
        mod._save_variable = inner
        seen["save"] = ran
        class Board:
            def clock_to_print_time(self, clock):
                return clock / 1000.
        mod.printer.objects["mcu ifs"] = Board()
        try:
            seen["clock"] = mod.clock_to_print_time(2000)
        except AttributeError as e:
            seen["clock"] = str(e)
    run(small)
    ok &= here("a runout says which slot and what to do",
               seen.get("said") == [
                   "IFS: slot 1 ran out, no filament in the toolhead: the "
                   "print is paused. New filament into the slot, load it "
                   "(IFS_LOAD SLOT=1), then RESUME"])
    ok &= here("filament there, or no print: nothing said",
               seen.get("said full") == seen.get("said idle") == [])
    ok &= here("a save refused in the status poll: it goes on",
               seen.get("save") == ["asked", "polled"])
    ok &= here("motion_report finds the board's clock",
               seen.get("clock") == 2.)
    return ok

def port_findings():
    """Kiln bugs the Rust port of klippy found (docs: bleeding-edge.md,
    stage 7 I0-I3b and S, "Kiln bugs the port found")."""
    ok = True
    # I0: the startup zMod restore saves from a reactor callback; a
    # command's SAVE_VARIABLE at the same time lost one of the writes
    seen = {}
    def ready_with_command(mod):
        saves = KlippySaves(mod, {"ifs_map_mode": "loaded",
                                  "ifs_zmod_prev": "fixed"})
        mod._load_variables()
        with mod.reactor.assert_no_pause():     # as klippy.py runs it
            mod._handle_ready()
        saves.cmd("SAVE_VARIABLE VARIABLE=user_var VALUE=1")
        mod.reactor.pause(mod.reactor.monotonic() + 1.)
        seen["file"] = dict(saves.file)
    log, st, wire = run_case(None, [], [ready_with_command],
                             {"prefeed_on_insert": False},
                             objects={"print_stats": PrintStats("standby")})
    f = seen.get("file", {})
    ok &= check("I0: startup zMod restore and a command's save: both kept",
                f.get("user_var") == 1 and f.get("ifs_map_mode") == "fixed"
                and "ifs_zmod_prev" in f and f["ifs_zmod_prev"] is None
                and st["map_mode"] == "fixed")
    # The same for the startup adopt (the first status poll's save): the
    # IFS points at slot 2, filament at the toolhead
    def adopt_with_command(mod):
        saves = KlippySaves(mod, {})
        mod.adopt_pending = True
        saves.cmd("SAVE_VARIABLE VARIABLE=user_var VALUE=1")
        for poll in range(2):
            mod._status_event(mod.reactor.monotonic())
            mod.reactor.pause(mod.reactor.monotonic() + 1.)
        seen["adopt"] = dict(saves.file)
    log, st, wire = run_case(None, [], [
        ("IFS_SELECT", {"CHANNEL": 2}), adopt_with_command],
        {"prefeed_on_insert": False,
         "head_sensor": "temperature_sensor filamentValue"}, head_after=0)
    f = seen.get("adopt", {})
    ok &= check("I0: startup adopt and a command's save: both kept",
                f.get("user_var") == 1 and f.get("ifs_loaded") == 2
                and f.get("ifs_loaded_source") == "adopted"
                and st["channel"] == 2)
    # The toolhead runout sensor, as filament_switch_sensor's helper
    class Runout:
        def __init__(self):
            self.sensor_enabled = self.filament_present = True
    class HeadSwitch:
        def __init__(self):
            self.runout_helper = Runout()
    def watch_runout(serial, seen):
        """Install a runout sensor on the toolhead; record its enable state
        at every lane move (F10/F11 on the serial link, a feeder MOVE in
        MCU mode) into seen."""
        def setup(mod):
            switch = HeadSwitch()
            seen["switch"] = switch
            mod.printer.objects["filament_switch_sensor toolhead"] = switch
            if serial:
                request = mod._request
                def req(cmd):
                    if cmd.split()[0] in ("F10", "F11"):
                        seen.setdefault("moves", []).append(
                            switch.runout_helper.sensor_enabled)
                    return request(cmd)
                mod._request = req
                return
            inner = mod.gcode.handler
            def handler(script):
                if "STEPPER=ifs_feeder" in script and "MOVE=" in script:
                    seen.setdefault("moves", []).append(
                        switch.runout_helper.sensor_enabled)
                inner(script)
            mod.gcode.handler = handler
        return setup
    def settle_runout(seen):
        # Waits for the switch-on in steps, up to 10 s past the settle
        # time: a fixed .5 s margin failed on a loaded builder (rc3,
        # 2026-12-11), the timer firing late, not missing
        def step(mod):
            runout = seen["switch"].runout_helper
            end = mod.reactor.monotonic() + ifs.RUNOUT_SETTLE_TIME + 10.
            while not runout.sensor_enabled \
                    and mod.reactor.monotonic() < end:
                mod.reactor.pause(mod.reactor.monotonic() + .25)
            seen["after"] = runout.sensor_enabled
        return step
    def mark_runout(seen, key):
        def step(mod):
            seen[key] = len(seen.get("moves", []))
        return step
    # I3b: two tuning commands back to back (and the wizard's find, then
    # IFS_TUNE): the first one's runout switch-on came 2 s later, in the
    # middle of the second, whose park off the sensor then paused the
    # idle printer
    tune_opts = {"load_timeout": 20, "unload_timeout": 20,
                 "select_timeout": 5, "release_timeout": 5,
                 "retract_length": 50, "tune_max_speed": 2100}
    phys = ["--sensor-dist", "30", "--max-speed", "1800", "--merge", "30"]
    seen = {}
    log, st, wire = run_case(None, ["--silk", "3"], [
        watch_runout(True, seen), ("IFS_TUNE_LOAD", {"CHANNEL": 1}),
        mark_runout(seen, "first"), ("IFS_TUNE_LOAD", {"CHANNEL": 1}),
        settle_runout(seen)], tune_opts, physics=phys,
        objects={"save_variables": SaveVariables()})
    moves = seen.get("moves", [])
    ok &= check("I3b: IFS_TUNE_LOAD twice: runout off in both, on after",
                [e for e in log if e[0] == "ok"].count(
                    ("ok", "IFS_TUNE_LOAD")) == 2
                and len(moves) > seen.get("first", 0) > 0
                and not any(moves) and seen.get("after") is True)
    # I1: IFS_FEED and IFS_RETRACT on Klipper firmware: the feeder's moves
    # are toolhead moves (idle_timeout "Printing"), the strand leaving the
    # sensor a runout. I3a: IFS_PREFEED's back off the same
    head = {"mode": "mcu", "head_sensor": "temperature_sensor filamentValue"}
    for label, cmd in (("IFS_FEED", ("IFS_FEED", {"CHANNEL": 1})),
                       ("IFS_RETRACT", ("IFS_RETRACT", {"CHANNEL": 1})),
                       ("IFS_PREFEED", ("IFS_PREFEED", {"CHANNEL": 2}))):
        seen = {}
        log, mod, feeder, selector, st = run_mcu(
            [watch_runout(False, seen), cmd, settle_runout(seen)], head,
            head_at=20.)
        moves = seen.get("moves", [])
        ok &= check("I1/I3a: MCU %s: runout off while it moves, on after"
                    % (label,),
                    ("ok", label) in log and moves and not any(moves)
                    and seen.get("after") is True)
    # I3a: the link hangs up during a stock pre-feed (from the status
    # poll): the error must stay in the pre-feed, not escape the timer
    # (klippy shut down: "Unhandled exception during run")
    seen = {}
    def hang_up_in_prefeed(mod):
        def hang_up(eventtime):
            mod._drop_link("end of file")
        mod.reactor.register_callback(hang_up,
                                      mod.reactor.monotonic() + .3)
        try:
            mod._ready_prefeed(mod.reactor.monotonic())
        except Exception as e:
            seen["escaped"] = repr(e)
    log, st, wire = run_case(None, ["--move-time", "3"],
                             [hang_up_in_prefeed])
    ok &= check("I3a: link hang-up in a stock pre-feed: no exception "
                "out of the timer",
                "escaped" not in seen and not st["connected"]
                and any(e[0] == "info" and "pre-feed channel 1 failed" in e[1]
                        for e in log))
    # I3a: IFS_STOP during a stock pre-feed ends it for good: the slot's
    # inserted flag is cleared (F23), so the next poll doesn't feed it again
    def stop_prefeed_then_poll(mod):
        def stopper(eventtime):
            mod.gcode.commands["IFS_STOP"](GCmd(mod.gcode.log))
        mod.reactor.register_callback(stopper,
                                      mod.reactor.monotonic() + .2)
        mod._ready_prefeed(mod.reactor.monotonic())
        with mod.mutex:
            seen["insert"] = mod._query_status()["ffs_channels_insert"]
    log, st, wire = run_case(None, ["--move-time", "3"],
                             [stop_prefeed_then_poll])
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    ok &= check("I3a: IFS_STOP in a stock pre-feed: slot 1's flag cleared",
                "F15" in sent and "F23 C1" in sent
                and sent.index("F15") < sent.index("F23 C1")
                and not seen.get("insert", 1) & 1)
    # I3a: MCU mode without head_sensor: every load ran to the length limit
    # and failed (with retries). Refused before anything moves
    for label, cmd in (("IFS_LOAD", ("IFS_LOAD", {"SLOT": 1})),
                       ("IFS_FEED", ("IFS_FEED", {"CHANNEL": 1}))):
        log, mod, feeder, selector, st = run_mcu(
            [cmd], {"mode": "mcu", "load_length": 30, "load_retries": 1})
        errs = [e for e in log if e[0] == "error" and e[1] == label]
        ok &= check("I3a: MCU %s without head_sensor: refused, nothing "
                    "moves" % (label,),
                    errs and "without the toolhead sensor" in errs[0][2]
                    and not feeder.moves and not selector.moves
                    and not any(e[0] == "template" for e in log))
    # I3b: a failed measured unload (IFS_TUNE_UNLOAD, IFS_TUNE) ran
    # before_gcode but no abort_gcode: part fan and G-code state not back
    head = {"head_sensor": "temperature_sensor filamentValue"}
    log, st, wire = run_case(None, [], [
        ("IFS_SET_CHANNEL", {"CHANNEL": 1}), ("IFS_TUNE_UNLOAD", {})],
        head, head_after=0)
    order = [e[1] for e in log if e[0] == "template"]
    errs = [e for e in log if e[0] == "error" and e[1] == "IFS_TUNE_UNLOAD"]
    ok &= check("I3b: failed measured unload: abort_gcode runs",
                errs and "still in the toolhead" in errs[0][2]
                and order[:2] == ["before_gcode", "cut_gcode"]
                and order[-1] == "abort_gcode"
                and run_case.mod.swap_open is None
                and st["channel"] == 1 and not st["tube_blocked"])
    # ... and one that fails after the strand left the toolhead sensor
    # (its tube pull-back) blocks the tube, as IFS_UNLOAD's does
    class ClearsOnF11:
        def __init__(self, mod):
            self.present = True
            command = mod._command
            def wired(cmd, *a, **kw):
                if cmd.startswith("F11"):
                    self.present = False
                return command(cmd, *a, **kw)
            mod._command = wired
            start = mod._unload_start
            def unload_start(chan, length, speed, *a, **kw):
                if length == mod._tube_len():
                    raise ifs.IfsError("tube pull faulted")
                return start(chan, length, speed, *a, **kw)
            mod._unload_start = unload_start
            self.adc = {"temperature_sensor filamentValue": self}
        def get_last_value(self):
            return 1., (.9 if self.present else .5)
    log, st, wire = run_case(None, [], [
        ("IFS_SET_CHANNEL", {"CHANNEL": 1}),
        lambda m: m.printer.objects.__setitem__("query_adc",
                                                ClearsOnF11(m)),
        ("IFS_TUNE_UNLOAD", {})], dict(head, find_settle=0), head_after=0)
    order = [e[1] for e in log if e[0] == "template"]
    errs = [e for e in log if e[0] == "error" and e[1] == "IFS_TUNE_UNLOAD"]
    ok &= check("I3b: measured unload fails, toolhead clear: tube blocked",
                errs and "tube pull faulted" in errs[0][2]
                and "IFS_FIND_HEAD_SLOT SLOT=1" in errs[0][2]
                and order[-1] == "abort_gcode"
                and st["channel"] == 0 and st["tube_blocked"])
    # I3b: a stock fault during IFS_FIND_HEAD_SLOT (slot 1's feed back
    # stalls): the release after the error ran while the fault was latched
    # ("F39 ok. FFS not ready."), so the lane stayed clamped. F15 first
    find_opts = dict(tune_opts, unload_length=25, unload_speed=1200,
                     retract_length=20, retract_speed=1200, find_settle=.15)
    log, st, wire = run_case(
        None, ["--silk", "11", "--tips", "0,50,0,0", "--fail-load", "1"],
        [("IFS_FIND_HEAD_SLOT", {})], find_opts,
        physics=["--sensor-dist", "30"], gears=40.,
        objects={"extruder": Extruder(0.),
                 "save_variables": SaveVariables()})
    pairs = [w for w in wire if w.startswith(("-> ", "<- "))]
    replies = {}
    for i, w in enumerate(pairs[:-1]):
        if w.startswith("-> ") and pairs[i + 1].startswith("<- "):
            replies.setdefault(w[3:], []).append(pairs[i + 1][3:])
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    errs = [e for e in log if e[0] == "error"
            and e[1] == "IFS_FIND_HEAD_SLOT"]
    ok &= check("I3b: stock fault in the find: F15, then slot 1 released",
                errs and "faulted" in errs[0][2]
                and "F39 C1" in sent
                and sent.index("F15") < sent.index("F39 C1")
                and replies.get("F39 C1")
                and all("release" in r for r in replies["F39 C1"]))
    # S: IFS_LOAD with the nozzle target set (M104 S220 just before) but
    # the nozzle still cold: the push was sent cold ("Extrude below
    # minimum temp"). It now waits for the target before the push
    class HeatingHeater(Heater):
        def get_status(self, eventtime):
            return {"target": self.target, "temperature": 25.}
    class HeatingExtruder(Extruder):
        def __init__(self, target):
            self.heater = HeatingHeater(target)
    log, st, wire = run_case(None, [], [("IFS_LOAD", {"SLOT": 2})],
                             objects={"extruder": HeatingExtruder(220.)})
    temps = [e[1] for e in log if e[0] == "gcode"
             and e[1].startswith(("M104", "M109"))]
    order = [e[1] if e[0] == "template" else e[1].split()[0] for e in log
             if e[0] == "template" or (e[0] == "gcode"
                                       and e[1].startswith(("M109", "M83")))]
    ok &= check("S: IFS_LOAD, target set but nozzle cold: M109 before push",
                ("ok", "IFS_LOAD") in log and temps == ["M109 S220"]
                and order.index("M109") < order.index("M83"))
    log, st, wire = run_case(None, [], [("IFS_LOAD", {"SLOT": 2})],
                             objects={"extruder": Extruder(220.)})
    ok &= check("S: IFS_LOAD with the nozzle hot: no temperature command",
                ("ok", "IFS_LOAD") in log and not any(
                    e[0] == "gcode" and e[1].startswith(("M104", "M109"))
                    for e in log))

    # T. IFS splitters (PR #126): two to four IFS units on the one link as
    # channels 1-4n (fake_ifs.py --units). One IFS: as before, no T4.
    log, st, wire = run_case(None, [], [("IFS_SWAP", {"CHANNEL": 2})])
    mod = run_case.mod
    ok &= check("T: one IFS: 4 channels, no board count, no T4-T15",
                st["channel_count"] == 4 and st["board_channels"] is None
                and len(st["inserted"]) == 4
                and sorted(st["tool_map"]) == ["0", "1", "2", "3"]
                and not any(n in mod.gcode.commands
                            for n in ifs.TOOL_COMMANDS)
                and run_case.materials["channel_count"] == 4)
    log, st, wire = run_case(None, [], [
        lambda m: m._run(m._lane_move, 2, -62.4, 600.6, "test"),
    ])
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    ok &= check("T: one IFS: lane move lengths as before (%g)",
                "F11 C2 L62.4 S600.6" in sent)
    tuned = {"ifs_unload_dist": 40.6}
    def t5(m):
        m.gcode.commands["T5"](GCmd(m.printer.log))
        m.printer.log.append(("ok", "T5"))
    log, st, wire = run_case(None, ["--units", "2"], [
        ("IFS_SET_CHANNEL", {"CHANNEL": 2}),
        t5,
        lambda m: m._run(m._lane_move, 6, -62.4, 600.6, "test"),
    ], objects={"save_variables": SaveVariables(tuned)})
    mod = run_case.mod
    sent = [w[3:] for w in wire if w.startswith("-> ")]
    moves = [x for x in sent if x.split()[0] in ("F10", "F11")]
    ok &= check("T: 2 units: 8 channels from F13, T4-T7 registered",
                st["channel_count"] == 8 and st["board_channels"] == 8
                and len(st["inserted"]) == 8 and len(st["silk"]) == 8
                and sorted(st["tool_map"], key=int)
                == [str(t) for t in range(8)]
                and all("T%d" % t in mod.gcode.commands for t in range(4, 8))
                and not any("T%d" % t in mod.gcode.commands
                            for t in range(8, 16))
                and sorted(run_case.materials["slots"], key=int)
                == [str(c) for c in range(1, 9)])
    ok &= check("T: T5 loads slot 6 on the wire (2 -> 6)",
                ("ok", "T5") in log and st["channel"] == 6
                and "F24 C6" in sent
                and any(x.startswith("F10 C6 ") for x in moves)
                and not any(x.startswith("F10 C2 ") for x in moves))
    ok &= check("T: splitter moves in whole numbers (tuned 40.6 -> 41)",
                "F11 C2 L41 S600" in moves
                and all("." not in x for x in moves))
    ok &= check("T: splitter lane move in whole numbers (62.4 -> 62)",
                "F11 C6 L62 S601" in moves)
    log, st, wire = run_case(None, ["--units", "2"], [
        ("IFS_SWAP", {"CHANNEL": 9}),
        ("IFS_MAP_TOOL", {"TOOL": 8, "SLOT": 1}),
        ("IFS_SET_MATERIAL", {"SLOT": 9, "TYPE": "PLA"}),
        lambda m: m._run(m._query_status, wait=False),
        ("IFS_MAP_TOOL", {"TOOL": 7, "SLOT": 3}),
    ])
    errs = [e[1] for e in log if e[0] == "error"]
    ok &= check("T: past the count refused: CHANNEL=9, TOOL=8, SLOT=9",
                errs == ["IFS_SWAP", "IFS_MAP_TOOL", "IFS_SET_MATERIAL"]
                and "T8" not in run_case.mod.gcode.commands
                and ("ok", "IFS_MAP_TOOL") in log
                and st["tool_map"]["7"] == 3)
    # The count from the board changes: up at once; down never in a print,
    # else only after two replies in a row (a reply without channel_count
    # reads as 4); a T<n> defined elsewhere stays theirs
    report = os.path.join(tempfile.gettempdir(),
                          "fake-ifs-count-%d" % os.getpid())
    def say(count):
        def step(m):
            with open(report, "w") as f:
                f.write(count)
            m._run(m._query_status, wait=False)
            m.printer.log.append(("count", len(m.channels),
                                  "T4" in m.gcode.commands,
                                  len(m.materials_status()["slots"]),
                                  sorted(m.get_status(0)["tool_map"],
                                         key=int)))
        return step
    def macro_t5(m):
        m.gcode.commands["T5"] = "macro"
    def state(s):
        def step(m):
            m.printer.objects["print_stats"].state = s
        return step
    with open(report, "w") as f:
        f.write("")     # at connect: no channel_count
    log, st, wire = run_case(None, ["--units", "2", "--report", report], [
        say(""), macro_t5, say("8"),
        lambda m: m.printer.log.append(("t5", m.gcode.commands["T5"])),
        ("IFS_MAP_TOOL", {"TOOL": 6, "SLOT": 2}),
        state("printing"), say(""), say(""), say(""),
        state("paused"), say(""), say(""),
        state("complete"), say(""), say("8"), say(""), say(""),
    ], objects={"print_stats": PrintStats("standby")})
    counts = [e[1:] for e in log if e[0] == "count"]
    eight = list(range(8))
    ok &= check("T: no count at first: 4; reported 8: up at once",
                counts[0][:3] == (4, False, 4) and counts[1][:3]
                == (8, True, 8)
                and [e for e in log if e[0] == "t5"] == [("t5", "macro")])
    ok &= check("T: no shrink while printing or paused",
                all(c[:3] == (8, True, 8) for c in counts[2:7])
                and all(c[3] == [str(t) for t in eight] for c in counts[2:7]))
    ok &= check("T: outside a print: down after 2 replies in a row only",
                counts[7][:2] == (8, True) and counts[8][:2] == (8, True)
                and counts[9][:2] == (8, True)
                and counts[10][:3] == (4, False, 4)
                and counts[10][3] == ["0", "1", "2", "3"]
                and run_case.mod.gcode.commands.get("T5") == "macro")
    if os.path.exists(report):
        os.unlink(report)
    # ifs_loaded beyond the count: unknown after the first F13 (kept saved)
    saved = {"ifs_loaded": 6}
    log, st, wire = run_case(None, [], [],
                             objects={"save_variables": SaveVariables(saved)})
    ok &= check("T: one IFS, ifs_loaded 6 saved: unknown, not rewritten",
                st["channel"] == 0 and st["loaded_source"] == ""
                and not any(e[0] == "gcode" and "ifs_loaded" in e[1]
                            for e in log))
    log, st, wire = run_case(None, ["--units", "2"], [],
                             objects={"save_variables": SaveVariables(saved)})
    ok &= check("T: 2 units, ifs_loaded 6 saved: slot 6 loaded",
                st["channel"] == 6)
    return ok

if __name__ == "__main__":
    main()
