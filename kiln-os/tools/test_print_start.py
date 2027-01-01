#!/usr/bin/env python3
"""Test the print start's steps: the user's PRINT_START
(klipper/ad5x/macros/print_start.cfg) and the factory one
(klipper/ad5x/ad5x.cfg),
on their main paths, against the step texts HelixScreen's AD5X print start
profile reads (ad5x.json in buildroot/package/helixscreen/
0067-ad5x-print-start-steps.patch).

usage: test_print_start.py

No Klipper needed: the templates are rendered with jinja2 as in
test_print_temps.py (its helpers). The macros that name steps or move
are run too (CALLED: _CHECK_Z, _CHECK_Z_SCRUB, the _PRINT_START_*
helpers, _PRIME_LINE, _APPLY_Z_OFFSET, ...) when called; ad5x_soak's
BED_SOAK_WAIT stands for its "Heat soak m:ss" line; every other command
only goes into the output. The toolhead position (G90/G91 G1, G28 to
the switches with Z at 215 as _HOME_ZXY leaves it,
SET_KINEMATIC_POSITION), the extruder (M82/M83, G92 E) and the heater
targets (M104/M140) are followed, so the start's moves, retractions and
temperatures can be checked.
Checks: the step texts (_PRINT_STATUS MSG=) of each path, in order; each
matches one of the profile's patterns and the profile's steps come in its
checklist order; the soak's own texts match the soak step; _PRINT_STATUS
writes both the M117 and the console line the profile reads; nothing says
"Print start" (HelixScreen ends its step list there).

One mesh and one prime line per print (issue #73): BED_MESH_CALIBRATE and
LINE_PURGE go through ad5x_config.py's guard (klipper/common/extras, imported
with stand-ins for Klipper's objects) and then the macro that defines them
(Kiln's, zmod-compat's or a KAMP-style one); SET_GCODE_VARIABLE changes
the printer state the next macros read, and the print's time
(print_stats total_duration) goes on by one second per command. Checks:
one mesh per normal print; the slicer's BED_MESH_CALIBRATE / LINE_PURGE
after PRINT_START skipped with the message; FORCE=1, PROFILE=, ADAPTIVE=0,
no print running, mesh_every_print 0 and a mark from an earlier print
mesh; the warning at Klipper start for a KAMP include in local.cfg
(config merged as Klipper does), naming its file, and for a
[save_variables] that reads another file than Kiln's variables.cfg.
The "Z offset for this print:" line of every Z path (_APPLY_Z_OFFSET).

M106/M107: the part fan, and P/T 2 and 101 on the aux fan
(fan_generic chamber_fan) only when it is defined; 102 ignored.
"""
import ast
import configparser
import importlib.util
import json
import os
import re
import shlex
import sys
import tempfile
import unittest

from jinja2.sandbox import SandboxedEnvironment

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.dont_write_bytecode = True
from test_print_temps import ActionError, KLIPPER, load_section, raise_error  # noqa: E402,F401

REPO = os.path.dirname(HERE)
AD5X = os.path.join(KLIPPER, "ad5x", "ad5x.cfg")
USER = os.path.join(KLIPPER, "ad5x", "macros", "print_start.cfg")
QUICK = os.path.join(KLIPPER, "ad5x", "macros", "quick_actions.cfg")
PRIME = os.path.join(KLIPPER, "ad5x", "macros", "prime_line.cfg")
SOAK = os.path.join(KLIPPER, "common", "extras", "ad5x_soak.py")
# zmod-compat's AD5X part (1.7.0: the macros moved out of plugin.cfg)
ZMOD = os.path.join(KLIPPER, "plugins", "zmod-compat", "ad5x.cfg")
CONFIG_PY = os.path.join(KLIPPER, "common", "extras", "ad5x_config.py")
PATCH = os.path.join(REPO, "buildroot", "patches", "ad5x", "helixscreen",
                     "0067-ad5x-print-start-steps.patch")

# Macros run when called (the ones that name steps): name -> file
CALLED = {
    "_CHECK_Z": AD5X,
    "_KILN_LEAVE_BOX": AD5X,
    "_CHECK_Z_SCRUB": AD5X,
    "_KILN_EDGE_SCRUB_MOVES": AD5X,
    "KILN_EDGE_PROBE": AD5X,
    "KILN_EDGE_SCRUB": AD5X,
    "_CHECK_Z_APPLY": AD5X,
    "KILN_Z_MODE": AD5X,
    "_KILN_Z_MODE_SYNC": AD5X,
    "_PRINT_START_TOOL": USER,
    "_PRINT_START_LIFT": USER,
    "_PRINT_START_TO_BOX": USER,
    "_PRINT_START_MESH": USER,
    "_PRINT_START_END": USER,
    "_PRIME_LINE": PRIME,
    "_KILN_START_DONE": AD5X,
    "_APPLY_Z_OFFSET": AD5X,
    "BED_MESH_CALIBRATE": AD5X,
    "_KILN_MESH_RUN": AD5X,
    "_KILN_MESH_Z": AD5X,
    "_SAVE_CENTER_Z": AD5X,
    "_CENTER_Z_RESTORE": AD5X,
    "LINE_PURGE": ZMOD,
    "PRINT_START": USER,
    "PRINT_END": AD5X,
    "CANCEL_PRINT": AD5X,
}
# The commands ad5x_config.py wraps, and Klipper's own mesh under the names
# Kiln's macro (_BED_MESH_CALIBRATE_BASE) and KAMP's rename it to
GUARDED = ("BED_MESH_CALIBRATE", "LINE_PURGE", "VORON_PURGE")
NATIVE_MESH = ("_BED_MESH_CALIBRATE_BASE", "_BED_MESH_CALIBRATE")
SOAK_LINE = "Heat soak 1:00"


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


CFG = load_module("ad5x_config", CONFIG_PY)


def load_profile():
    """ad5x.json, as the patch creates it."""
    lines, inside = [], False
    with open(PATCH) as f:
        for line in f:
            if line.startswith("+++ b/assets/config/print_start_profiles/"
                               "ad5x.json"):
                inside = True
            elif inside and line.startswith("diff --git"):
                break
            elif inside and line.startswith("+"):
                lines.append(line[1:])
    assert lines, "ad5x.json not in " + PATCH
    return json.loads("".join(lines))


PROFILE = load_profile()
STEPS = PROFILE["checklist"]["steps"]


def phase_of(msg):
    """The profile's phase for a step text (as the screen's console line
    has it), or None."""
    for p in PROFILE["response_patterns"]:
        if re.search(p["pattern"], "echo: " + msg):
            return p["phase"]
    return None


def printer_state(ifs=True, channel=0, soak=True, slicer_purges=False,
                  prime_line=True, printing=True, source=None,
                  z_pressed=False, mode=None, head=None):
    printer = {
        "extruder": {"target": 0., "temperature": 25., "can_extrude": True},
        "heater_bed": {"target": 0., "temperature": 25.},
        "configfile": {"settings": {
            "extruder": {"min_extrude_temp": 170., "max_temp": 350.,
                         "nozzle_diameter": 0.4, "filament_diameter": 1.75},
            "heater_bed": {"max_temp": 130.},
            # The prime line's plate comes from the config range
            "stepper_x": {"position_min": -2., "position_max": 230.},
            "stepper_y": {"position_min": -3., "position_max": 230.},
            "stepper_z": {"position_endstop": 220., "position_max": 230.},
            "probe": {"z_offset": 0.},
            "bed_mesh": {"mesh_min": [0., 0.], "mesh_max": [215., 215.]},
            "ifs": {"purge_mode_variable": "use_trash_on_print"}},
            "save_config_pending_items": {}},
        "save_variables": {"variables": {"ad5x_center_z": 0.}},
        "toolhead": {"homed_axes": "xyz",
                     "position": {"x": 107.5, "y": 107.5, "z": 5.},
                     # the jog area ([ad5x_envelope]), not the plate
                     "axis_minimum": {"x": 0., "y": 0.},
                     "axis_maximum": {"x": 220., "y": 220., "z": 230.}},
        "probe": {"last_probe_position": {"z": 0.}},
        "bed_mesh": {"profiles": {"default": {}}},
        "exclude_object": {"objects": []},
        "gcode_macro _AD5X_UNIT": {"z_offset": 0.},
        "gcode_macro SET_GCODE_OFFSET": {"min_z": -1., "max_z": 1.},
        # position: G-code Z plus the offset (Klipper's, before the mesh)
        "gcode_move": {"homing_origin": {"z": 0.},
                       "position": {"x": 107.5, "y": 107.5, "z": 5.},
                       "gcode_position": {"x": 107.5, "y": 107.5, "z": 5.}},
        "print_stats": {"state": "printing" if printing else "standby",
                        "total_duration": 0.},
        "gcode_macro _KILN_START_DONE": {"mesh": -1.0, "line": -1.0,
                                         "probe": -1.0, "start": -1.0},
        "gcode_macro BED_MESH_CALIBRATE": {"travel_clearance": 5,
                                           "lift_speed": 10},
        "gcode_macro KILN_POWER_OFF_WHEN_COOL": {"armed": 0},
        "gcode_macro _PURGE_BOX_POS": {"dx": 0., "dy": 0., "x": 52.5,
                                       "y": 229.},
        "query_endstops": {"last_query": {"stepper_z": 1 if z_pressed
                                          else 0}},
    }
    if ifs:
        if head is not None:
            printer["filament_switch_sensor toolhead"] = {
                "filament_detected": head[0], "enabled": head[1]}
        printer["ifs"] = {"channel": channel, "tool_map": [1, 2, 3, 4],
                          "file_first_tool": -1}
        if source is not None:
            printer["ifs"]["loaded_source"] = source
    if soak:
        printer["ad5x_soak"] = {"cancel": False}
    if slicer_purges:
        printer["save_variables"]["variables"]["use_trash_on_print"] = 0
    if mode is not None:
        printer["save_variables"]["variables"]["use_trash_on_print"] = mode
    if prime_line:
        printer["gcode_macro _PRIME_LINE"] = {"owed": 0, "prime_line": 1}
    return printer


def parse(line):
    """(command, {PARAM: value}) of one output line."""
    words = shlex.split(line)
    params = {}
    gcode = re.match(r"^[GM]\d+$", words[0].upper())
    for w in words[1:]:
        if "=" in w:
            k, v = w.split("=", 1)
            params[k.upper()] = v
        elif gcode and len(w) > 1:
            # G1 X10 E-0.5: letter and number
            params[w[0].upper()] = w[1:]
    return words[0].upper(), params


def render(path, name, params, printer, local=None):
    """Render a macro; local: {name: {variable: value}} as set in
    local.cfg."""
    sec = load_section(path, "gcode_macro " + name)
    ctx = {k[9:]: ast.literal_eval(v) for k, v in sec.items()
           if k.startswith("variable_")}
    ctx.update((local or {}).get(name, {}))
    # What SET_GCODE_VARIABLE changed since (Sim keeps it in the printer
    # state, as Klipper's printer["gcode_macro NAME"])
    ctx.update((k, v) for k, v in printer.get("gcode_macro " + name,
                                              {}).items() if k in ctx)
    ctx.update({
        "params": params,
        "rawparams": " ".join("%s=%s" % kv for kv in params.items()),
        "printer": printer,
        "action_raise_error": raise_error,
        "action_respond_info": lambda msg: "",
    })
    env = SandboxedEnvironment('{%', '%}', '{', '}')
    return env.from_string(sec["gcode"]).render(ctx)


# Klipper's stand-ins for ad5x_config.py
class FakeReactor:
    def monotonic(self):
        return 0.

    def register_callback(self, cb):
        cb(0.)


class FakeGCode:
    """register_command as Klipper's: None takes the command off and
    returns its handler; a name registered twice is an error."""
    def __init__(self):
        self.cmds, self.raw, self.info = {}, [], []

    def register_command(self, name, fn, when_not_ready=False, desc=None):
        if fn is None:
            return self.cmds.pop(name, None)
        if name in self.cmds:
            raise AssertionError("gcode command %s already registered" % name)
        self.cmds[name] = fn

    def respond_raw(self, msg):
        self.raw.append(msg)

    def respond_info(self, msg):
        self.info.append(msg)


class FakeMacro:
    def __init__(self, state, name):
        self.state, self.name = state, name

    @property
    def variables(self):
        return self.state[self.name]

    @variables.setter
    def variables(self, value):
        self.state[self.name] = value


class GCmd:
    """A parsed G-code command as ad5x_config.py's handler gets it."""
    def __init__(self, **p):
        self.params, self.info = p, []

    def get_command_parameters(self):
        return self.params

    def respond_info(self, msg):
        self.info.append(msg)


class FakeStatus:
    def __init__(self, status):
        self.status = status

    def get_status(self, eventtime):
        return self.status


class FakeConfigfile:
    def __init__(self, settings):
        self.settings, self.warnings = settings, []
        self.config = {}    # the sections as written

    def get_status(self, eventtime):
        return {"settings": self.settings, "config": self.config}

    def runtime_warning(self, msg):
        self.warnings.append(msg)


class FakeSaveVariables:
    """Klipper's save_variables: its file (filename, user folder
    expanded)."""
    def __init__(self, filename):
        self.filename = filename


class FakePrinter:
    def __init__(self, state, settings=None, config_file=None,
                 save_file=None):
        self.state = state
        self.gcode = FakeGCode()
        self.configfile = FakeConfigfile(settings or {})
        self.config_file = config_file
        self.save_file = save_file
        self.handlers = {}

    def lookup_object(self, name, default=None):
        if name == "gcode":
            return self.gcode
        if name == "configfile":
            return self.configfile
        if name == "save_variables" and self.save_file:
            return FakeSaveVariables(self.save_file)
        if name == "print_stats" and name in self.state:
            return FakeStatus(self.state[name])
        if name.startswith("gcode_macro ") and name in self.state:
            return FakeMacro(self.state, name)
        return default

    def get_reactor(self):
        return FakeReactor()

    def get_start_args(self):
        return {"config_file": self.config_file} if self.config_file else {}

    def register_event_handler(self, event, fn):
        self.handlers.setdefault(event, []).append(fn)


class FakeConfig:
    def __init__(self, printer, config_dir="/nonexistent"):
        self.printer, self.config_dir = printer, config_dir

    def get_printer(self):
        return self.printer

    def get(self, name, default=None):
        return self.config_dir if name == "config_dir" else default


def ad5x_config(state, settings=None, config_file=None, config_dir=None,
                save_file=None):
    printer = FakePrinter(state, settings, config_file, save_file)
    return CFG.AD5XConfig(FakeConfig(printer, config_dir or "/nonexistent"))


class Sim:
    """Runs G-code lines as Klipper would for these macros: the guarded
    commands through ad5x_config.py's guard, then the macro that defines
    them (defs: name -> file, over CALLED); Klipper's mesh counted."""
    def __init__(self, printer, defs=None, local=None, settings=None):
        self.printer = printer
        self.defs = dict(CALLED)
        self.defs.update(defs or {})
        if self.defs.get("START_PRINT") == ZMOD:
            # zmod-compat's START_PRINT without TOOL= calls its helper
            self.defs.setdefault("_ZMOD_PRINT_START", ZMOD)
        # The native mesh's parameters and where the toolhead was
        self.mesh_calls = []
        # IFS_FILE_FIRST_TOOL's answer (ifs.py reads the printing file):
        # the file's first T<n>, -1 none
        self.file_tool = -1
        self.local = local or {}
        for name, values in self.local.items():
            if "gcode_macro " + name in printer:
                printer["gcode_macro " + name].update(values)
        self.cfg = ad5x_config(printer, settings)
        self.msgs, self.out, self.skipped = [], [], []
        self.meshes = 0
        # Where the bed's surface is: a function of x, y (None: PROBE leaves
        # everything as the test set it)
        self.bed = None
        self.lines = 0
        # Moves: (index in out, from (x, y, z), to, F mm/min)
        self.moves = []
        self.relative = False
        self.e_relative = False
        self.e_pos = 0.     # the G-code E position
        self.e_total = 0.   # filament pushed in, net
        self.e_max = 0.     # the most it was (net) since the start
        # (index in out, heater, target) of every M104/M140
        self.temps = []
        self.feed = 6000.

    def tick(self):
        ps = self.printer["print_stats"]
        if ps["state"] == "printing":
            ps["total_duration"] += 1.

    def line(self, line):
        """One G-code line (from the file or a macro)."""
        line = line.strip()
        if not line or line.startswith("#"):
            return
        self.tick()
        self.out.append(line)
        cmd, p = parse(line)
        if cmd in GUARDED:
            # ad5x_config.py's handler around the defining macro
            if cmd not in self.defs:
                return
            g = GCmd(**p)
            self.cfg._guarded(cmd, lambda gcmd: self.run(cmd, p))(g)
            if g.info:
                self.skipped.append((cmd, g.info[0]))
            return
        self.run(cmd, p)

    def move(self, p):
        pos = self.printer["toolhead"]["position"]
        old = (pos["x"], pos["y"], pos["z"])
        if "F" in p:
            self.feed = float(p["F"])
        for a in "XYZ":
            if a in p:
                v = float(p[a])
                pos[a.lower()] = pos[a.lower()] + v if self.relative else v
        if "E" in p:
            v = float(p["E"])
            d = v if self.relative or self.e_relative else v - self.e_pos
            self.e_pos = self.e_pos + d
            self.e_total += d
            self.e_max = max(self.e_max, self.e_total)
        new = (pos["x"], pos["y"], pos["z"])
        if new != old:
            self.moves.append((len(self.out) - 1, old, new, self.feed))

    def run(self, cmd, p):
        if cmd in ("G1", "G0"):
            self.move(p)
        elif cmd == "G90":
            self.relative = False
        elif cmd == "G91":
            self.relative = True
        elif cmd == "M82":
            self.e_relative = False
        elif cmd == "M83":
            self.e_relative = True
        elif cmd == "G92" and "E" in p:
            self.e_pos = float(p["E"])
        elif cmd == "G28":
            # homing_override: _HOME_ZXY homes Z, raises the bed to 215,
            # homes X and Y (their switches at 220)
            self.printer["toolhead"]["position"].update(
                {"x": 220., "y": 220., "z": 215.})
        elif cmd == "SET_KINEMATIC_POSITION":
            for a in "XYZ":
                if a in p:
                    self.printer["toolhead"]["position"][a.lower()] = \
                        float(p[a])
        elif cmd in ("M104", "M140") and "S" in p:
            heater = "extruder" if cmd == "M104" else "heater_bed"
            self.printer[heater]["target"] = float(p["S"])
            self.temps.append((len(self.out) - 1, heater, float(p["S"])))
        elif cmd == "IFS_FILE_FIRST_TOOL" and "ifs" in self.printer:
            self.printer["ifs"]["file_first_tool"] = self.file_tool
        elif cmd == "_PRINT_STATUS":
            if p.get("MSG"):
                self.msgs.append(p["MSG"])
        elif cmd == "BED_SOAK_WAIT":
            self.msgs.append(SOAK_LINE)
        elif cmd == "PROBE" and self.bed is not None:
            # The trigger: the nozzle stays there, in the bed
            pos = self.printer["toolhead"]["position"]
            z = self.bed(pos["x"], pos["y"])
            pos["z"] = z + self.printer["configfile"]["settings"]["probe"][
                "z_offset"]
            self.printer["probe"]["last_probe_position"] = {
                "x": pos["x"], "y": pos["y"], "z": z}
        elif cmd in NATIVE_MESH:
            self.meshes += 1
            self.mesh_calls.append((dict(p), dict(
                self.printer.get("toolhead", {}).get("position", {}))))
            self.native_mesh(p)
        elif cmd == "EXCLUDE_OBJECT_DEFINE" and "exclude_object" in \
                self.printer:
            ob = self.printer["exclude_object"]
            if "RESET" in p:
                ob["objects"] = []
            else:
                ob["objects"] = ob["objects"] + [{
                    "name": p["NAME"], "polygon": json.loads(p["POLYGON"])}]
        elif cmd == "SET_GCODE_VARIABLE":
            macro = self.printer.setdefault("gcode_macro " + p["MACRO"], {})
            macro[p["VARIABLE"]] = ast.literal_eval(p["VALUE"])
        elif cmd == "_SET_GCODE_OFFSET" and "gcode_move" in self.printer:
            # Klipper's own: the live offset (homing_origin)
            o = self.printer["gcode_move"]["homing_origin"]
            if "Z" in p:
                o["z"] = float(p["Z"])
            o["z"] += float(p.get("Z_ADJUST", 0.))
        elif cmd == "SAVE_VARIABLE":
            # save_variables: the value parsed as a Python literal
            self.printer["save_variables"]["variables"][p["VARIABLE"]] = \
                ast.literal_eval(p["VALUE"])
        elif cmd in self.defs:
            self.call(self.defs[cmd], cmd, p)

    def native_mesh(self, p):
        """What Klipper's BED_MESH_CALIBRATE keeps: an adaptive mesh with
        objects known nothing, any other the profile (default), waiting for
        SAVE_CONFIG (bed_mesh.py set_adaptive_mesh, probe_finalize)."""
        objects = self.printer.get("exclude_object", {}).get("objects")
        bm = self.printer.get("bed_mesh")
        if bm is None or (int(p.get("ADAPTIVE", 0)) and objects):
            return
        name = p.get("PROFILE", "default")
        bm["profiles"] = dict(bm["profiles"], **{
            name: {"points": [[self.meshes + .5]]}})
        self.printer["configfile"].setdefault(
            "save_config_pending_items", {})["bed_mesh " + name] = {}

    def sync_gcode_move(self):
        """gcode_move as Klipper's for the moves so far (no mesh): the
        moves here are G-code coordinates, kept in toolhead.position;
        position adds the live offset (homing_origin)."""
        gm = self.printer.get("gcode_move")
        if gm is None or "toolhead" not in self.printer:
            return
        pos = self.printer["toolhead"]["position"]
        off = gm.get("homing_origin", {})
        gm["gcode_position"] = dict(pos)
        gm["position"] = {a: v + off.get(a, 0.) for a, v in pos.items()}

    def call(self, path, name, params):
        self.sync_gcode_move()
        for line in render(path, name, params, self.printer,
                           self.local).splitlines():
            self.line(line)

    def lines_of(self, *lines):
        for line in lines:
            self.line(line)
        return self


def run(path, params, printer, out=None):
    """Run PRINT_START from path; the step texts in order (out: every
    command line, for checks on what was sent)."""
    sim = Sim(printer, defs={"PRINT_START": path})
    sim.call(path, "PRINT_START", params)
    if out is not None:
        out.extend(sim.out)
    return sim.msgs


BASE = {"EXTRUDER": "220", "BED": "60"}


class Steps(unittest.TestCase):
    def check(self, msgs, want):
        self.assertEqual(msgs, want)
        last = 0
        for m in msgs:
            ph = phase_of(m)
            self.assertIsNotNone(ph, "no ad5x.json pattern for %r" % m)
            self.assertIn(ph, STEPS, m)
            self.assertGreaterEqual(STEPS.index(ph), last,
                                    "%r (%s) after a later step" % (m, ph))
            last = STEPS.index(ph)

    def test_user_first_colour_loaded_by_swap(self):
        # Mesh of the print area, soak, tool 0 not in the nozzle: changed
        # at the box while the bed heats (the screen's Heating step), then
        # the prime line
        out = []
        self.check(run(USER, dict(BASE, TOOL="0"), printer_state(), out), [
            "Homing", "Heating bed and nozzle", "Purging at the box",
            "Heating bed and nozzle", SOAK_LINE, "Bed mesh: print area",
            "Heating to print temperature", "Prime line"])
        self.assertIn("IFS_SWAP CHANNEL=1", out)

    def test_user_first_colour_already_loaded(self):
        # No change, no purge at the box: straight on to the soak
        out = []
        self.check(run(USER, dict(BASE, TOOL="0"),
                       printer_state(channel=1), out), [
            "Homing", "Heating bed and nozzle", SOAK_LINE,
            "Bed mesh: print area", "Heating to print temperature",
            "Prime line"])
        self.assertFalse(any(line.startswith("IFS_SWAP") for line in out))
        # ifs.py hears that the print's first load is done, once, for the
        # slot the tool map names; only then
        first = [x for x in out if x.startswith("_IFS_FIRST_LOADED")]
        self.assertEqual(first, ["_IFS_FIRST_LOADED CHANNEL=1"])
        for kw, tool in (({"channel": 2}, "0"), ({"channel": 0}, "0"),
                         ({"channel": 1, "source": "adopted"}, "0"),
                         ({"channel": 1}, "-1"), ({"ifs": False}, "0")):
            out = []
            run(USER, dict(BASE, TOOL=tool), printer_state(**kw), out)
            self.assertFalse(any(x.startswith("_IFS_FIRST_LOADED")
                                 for x in out), kw)

    def test_user_first_colour_only_adopted(self):
        # Tool 0's slot only adopted at startup (a guess): loaded again by
        # the swap, as if not in the nozzle
        out = []
        self.check(run(USER, dict(BASE, TOOL="0"),
                       printer_state(channel=1, source="adopted"), out), [
            "Homing", "Heating bed and nozzle", "Purging at the box",
            "Heating bed and nozzle", SOAK_LINE, "Bed mesh: print area",
            "Heating to print temperature", "Prime line"])
        self.assertTrue(any(line.startswith("IFS_SWAP CHANNEL=1")
                            for line in out), out)
        # Kiln's own load or the user's word: in the nozzle, as before
        for source in ("kiln", "user"):
            out = []
            run(USER, dict(BASE, TOOL="0"),
                printer_state(channel=1, source=source), out)
            self.assertFalse(any(line.startswith("IFS_SWAP")
                                 for line in out), source)

    def test_user_no_tool_centre_check(self):
        # No IFS tool, LEVEL=0 (centre Z check): no front-edge probe and
        # scrub, one "Checking Z"
        self.check(run(USER, dict(BASE, LEVEL="0"),
                       printer_state(ifs=False, soak=False)), [
            "Homing", "Heating bed and nozzle", "Checking Z",
            "Heating to print temperature", "Prime line"])

    def test_user_whole_bed_mesh(self):
        msgs = run(USER, dict(BASE, ADAPTIVE="0"), printer_state(ifs=False))
        self.assertIn("Bed mesh: whole bed", msgs)
        self.check(msgs, msgs)

    def test_user_slicer_purges(self):
        out = []
        msgs = run(USER, dict(BASE, TOOL="0"),
                   printer_state(soak=False, slicer_purges=True), out)
        self.check(msgs, [
            "Homing", "Heating bed and nozzle", "Purging at the box",
            "Heating bed and nozzle", "Bed mesh: print area",
            "Heating to print temperature", "Prime line"])
        self.assertTrue(any(line.startswith("IFS_SWAP CHANNEL=1")
                            for line in out))
        for line in out:
            self.assertNotIn("Print start", line)

    def test_factory_start(self):
        self.check(run(AD5X, dict(BASE, TOOL="0"),
                       printer_state(soak=False, prime_line=False)), [
            "Homing", "Heating bed and nozzle", "Purging at the box",
            "Checking Z", "Cleaning nozzle on the bed edge", "Checking Z",
            "Heating to print temperature", "Loading first colour"])
        self.check(run(AD5X, dict(BASE, LEVEL="1", ADAPTIVE="1"),
                       printer_state(ifs=False, soak=False,
                                     prime_line=False)), [
            "Homing", "Heating bed and nozzle", "Purging at the box",
            "Checking Z", "Cleaning nozzle on the bed edge",
            "Bed mesh: print area", "Heating to print temperature"])

    def test_soak_texts(self):
        with open(SOAK) as f:
            src = f.read()
        texts = re.findall(r'_status\("(Heat soak[^"]*)"', src)
        self.assertTrue(texts, "no Heat soak status in ad5x_soak.py")
        for t in texts + [SOAK_LINE]:
            self.assertEqual(phase_of(t.replace("%d:%02d", "1:41")),
                             "SOAKING", t)

    def test_status_line(self):
        out = render(AD5X, "_PRINT_STATUS", {"MSG": "Homing"},
                     printer_state()).split("\n")
        out = [line.strip() for line in out if line.strip()]
        self.assertEqual(out, ["M117 Homing", 'RESPOND MSG="Homing"'])


# A KAMP-style include in local.cfg (Adaptive_Meshing.cfg, Line_Purge.cfg of
# Klipper-Adaptive-Meshing-Purging): same sections as Kiln's, read later
KAMP_MESH = """# Klipper Adaptive Meshing (stand-in)
[gcode_macro BED_MESH_CALIBRATE]
rename_existing: _BED_MESH_CALIBRATE
gcode:
    {% set all_points = printer.exclude_object.objects | map(attribute='polygon') | sum(start=[]) %}
    _BED_MESH_CALIBRATE mesh_min=10,10 mesh_max=200,200 ALGORITHM=bicubic PROBE_COUNT=5,5
"""
KAMP_PURGE = """[gcode_macro LINE_PURGE]
description: A purge macro that adapts to be near your actual printed objects
gcode:
    _KAMP_PURGE_DRAW
"""


def section_text(path, name):
    """The raw text of [name] in path, header included."""
    out, inside = [], False
    with open(path) as f:
        for line in f:
            if line.startswith("["):
                inside = line.strip() == "[%s]" % name
            if inside:
                out.append(line)
    assert out, "%s not in %s" % (name, path)
    return "".join(out)


def klipper_settings(main):
    """printer.configfile.settings for the gcode_macro sections of the
    config at main, read as Klipper's ConfigFileReader does: comments cut,
    includes relative to the including file (patterns sorted), lines
    between includes parsed as one block, one parser for all, so a section
    read again is merged (its options win)."""
    import glob as _glob
    fc = configparser.RawConfigParser(strict=False,
                                      inline_comment_prefixes=(";", "#"))

    def add(buf, name):
        if buf:
            fc.read_string("\n".join(buf), name)

    def parse_file(path):
        buf = []
        with open(path) as f:
            for line in f.read().split("\n"):
                pos = line.find("#")
                if pos >= 0:
                    line = line[:pos]
                mo = configparser.RawConfigParser.SECTCRE.match(line)
                header = mo and mo.group("header")
                if header and header.startswith("include "):
                    add(buf, path)
                    buf = []
                    spec = os.path.join(os.path.dirname(path),
                                        header[8:].strip())
                    for inc in sorted(_glob.glob(spec)):
                        parse_file(inc)
                else:
                    buf.append(line)
        add(buf, path)
    parse_file(main)
    return {sec.lower(): {k.lower(): v for k, v in fc.items(sec)}
            for sec in fc.sections() if sec.startswith("gcode_macro ")}


class ConfigTree:
    """A config folder: printer.cfg -> kiln.cfg (Kiln's BED_MESH_CALIBRATE,
    _PRIME_LINE and zmod-compat's LINE_PURGE, copied from the image's
    files) and local.cfg (last); kamp=True includes KAMP/ from local.cfg."""
    def __init__(self, kamp):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.dir = self.tmp.name
        self.write("printer.cfg", "[include kiln.cfg]\n[include local.cfg]\n")
        self.write("kiln.cfg", section_text(AD5X, "gcode_macro BED_MESH_CALIBRATE")
                   + section_text(PRIME, "gcode_macro _PRIME_LINE")
                   + section_text(ZMOD, "gcode_macro LINE_PURGE"))
        local = "# This printer's own settings\n"
        if kamp:
            os.mkdir(os.path.join(d, "KAMP"))
            self.write("KAMP/KAMP_Settings.cfg",
                       "[include Adaptive_Meshing.cfg]\n"
                       "[include Line_Purge.cfg]\n")
            self.write("KAMP/Adaptive_Meshing.cfg", KAMP_MESH)
            self.write("KAMP/Line_Purge.cfg", KAMP_PURGE)
            local += "[include KAMP/KAMP_Settings.cfg]\n"
        self.write("local.cfg", local)
        self.main = os.path.join(d, "printer.cfg")
        self.settings = klipper_settings(self.main)

    def write(self, name, text):
        with open(os.path.join(self.dir, name), "w") as f:
            f.write(text)

    def path(self, name):
        return os.path.join(self.dir, name)

    def close(self):
        self.tmp.cleanup()


START = 'PRINT_START BED=60 EXTRUDER=220'


class OneMeshOneLine(unittest.TestCase):
    """Issue #73: PRINT_START meshes and draws the prime line once; the
    slicer's (KAMP's) BED_MESH_CALIBRATE / LINE_PURGE after it are
    skipped during the print."""
    def sim(self, **kw):
        sk = {k: kw.pop(k) for k in ("defs", "local", "settings") if k in kw}
        kw.setdefault("ifs", False)
        kw.setdefault("soak", False)
        return Sim(printer_state(**kw), **sk)

    def test_normal_print_one_mesh(self):
        s = self.sim().lines_of(START)
        self.assertEqual(s.meshes, 1)
        self.assertEqual(s.skipped, [])
        self.assertEqual(s.msgs.count("Prime line"), 1)
        done = s.printer["gcode_macro _KILN_START_DONE"]
        self.assertGreaterEqual(done["mesh"], 0.)
        self.assertGreaterEqual(done["line"], done["mesh"])
        # The mesh is Kiln's: tare first (the line HelixScreen's start
        # analyzer reads stays BED_MESH_CALIBRATE ADAPTIVE=1)
        self.assertIn("BED_MESH_CALIBRATE ADAPTIVE=1", s.out)
        self.assertEqual([p.get("ADAPTIVE") for p, pos in s.mesh_calls],
                         ["1"])
        i = s.out.index("WEIGHT_TARE")
        self.assertEqual(s.out[i + 1:i + 4], [
            "_KILN_MESH_Z Z=5.0", "G1 X107.5 Y107.5 F3000.0",
            "PROBE SAMPLES=1"])

    def test_slicer_mesh_after_start_skipped(self):
        for line in ("BED_MESH_CALIBRATE", "BED_MESH_CALIBRATE ADAPTIVE=1"):
            s = self.sim().lines_of(START, line)
            self.assertEqual(s.meshes, 1, line)
            self.assertEqual(len(s.skipped), 1, line)
            cmd, msg = s.skipped[0]
            self.assertEqual(cmd, "BED_MESH_CALIBRATE")
            for words in ("skipped", "already meshed", "issue #73",
                          "KILN_Z_MODE MODE=stock",
                          "no bed centre saved", "FORCE=1"):
                self.assertIn(words, msg)

    def test_force_profile_whole_bed_mesh(self):
        for line in ("BED_MESH_CALIBRATE FORCE=1",
                     "BED_MESH_CALIBRATE ADAPTIVE=1 FORCE=true",
                     "BED_MESH_CALIBRATE PROFILE=pei",
                     "BED_MESH_CALIBRATE ADAPTIVE=0"):
            s = self.sim().lines_of(START, line)
            self.assertEqual(s.meshes, 2, line)
            self.assertEqual(s.skipped, [], line)

    def test_outside_a_print_meshes(self):
        s = self.sim(printing=False).lines_of(START, "BED_MESH_CALIBRATE")
        self.assertEqual(s.meshes, 2)
        self.assertEqual(s.skipped, [])
        # Not printing: nothing noted
        self.assertEqual(s.printer["gcode_macro _KILN_START_DONE"]["mesh"], -1.)
        # A mark left over, no print running: still meshes
        s = self.sim(printing=False)
        s.printer["gcode_macro _KILN_START_DONE"]["mesh"] = 0.
        self.assertIsNone(s.cfg.skip_reason("BED_MESH_CALIBRATE", {}))

    def test_mesh_every_print_0_slicer_mesh_runs(self):
        local = {"PRINT_START": {"mesh_every_print": 0}}
        s = self.sim(local=local).lines_of(START, "BED_MESH_CALIBRATE")
        self.assertEqual(s.meshes, 1)
        self.assertEqual(s.skipped, [])
        self.assertIn("Checking Z", s.msgs)
        # The file's LEVEL=0 does the same
        s = self.sim().lines_of(START + " LEVEL=0", "BED_MESH_CALIBRATE")
        self.assertEqual((s.meshes, s.skipped), (1, []))

    def load_file(self, s):
        """Klipper's virtual_sdcard loads the next file."""
        for fn in s.cfg.printer.handlers["virtual_sdcard:reset_file"]:
            fn()
        s.printer["print_stats"]["total_duration"] = 0.

    def test_mark_from_an_earlier_print(self):
        # A print that ended without PRINT_END (an error) left its marks;
        # the next file has no PRINT_START
        s = self.sim()
        done = s.printer["gcode_macro _KILN_START_DONE"]
        done["mesh"] = done["line"] = 600.
        # Even without the file load: a mark later than the print's time
        s.printer["print_stats"]["total_duration"] = 30.
        s.lines_of("BED_MESH_CALIBRATE", "LINE_PURGE")
        self.assertEqual(s.meshes, 1)
        self.assertEqual(s.skipped, [])
        # The old mark earlier than the new print's mesh (20 s into the old
        # print, the new one meshes after 30 s): the file load forgot it
        s = self.sim()
        done = s.printer["gcode_macro _KILN_START_DONE"]
        done["mesh"] = done["line"] = 20.
        self.load_file(s)
        self.assertEqual(s.printer["gcode_macro _KILN_START_DONE"],
                         {"mesh": -1., "line": -1., "probe": -1.,
                          "start": -1.})
        s.printer["print_stats"]["total_duration"] = 30.
        s.lines_of("BED_MESH_CALIBRATE", "LINE_PURGE")
        self.assertEqual((s.meshes, s.skipped), (1, []))
        # ... where without the load the mark would count
        s = self.sim()
        done = s.printer["gcode_macro _KILN_START_DONE"]
        done["mesh"] = 20.
        s.printer["print_stats"]["total_duration"] = 30.
        s.lines_of("BED_MESH_CALIBRATE")
        self.assertEqual((s.meshes, len(s.skipped)), (0, 1))

    def test_purge_ran_in_print_is_noted(self):
        # KAMP's LINE_PURGE replaced zmod-compat's and prime_line is 0:
        # START_PRINT's LINE_PURGE draws KAMP's line (no mark of its own),
        # the file's LINE_PURGE is then skipped: one purge line
        tree = ConfigTree(kamp=True)
        try:
            defs = {"START_PRINT": ZMOD,
                    "BED_MESH_CALIBRATE": tree.path("KAMP/Adaptive_Meshing.cfg"),
                    "LINE_PURGE": tree.path("KAMP/Line_Purge.cfg")}
            s = self.sim(defs=defs, settings=tree.settings,
                         local={"_PRIME_LINE": {"prime_line": 0}})
            s.lines_of("START_PRINT EXTRUDER_TEMP=220 BED_TEMP=60",
                       "LINE_PURGE")
            self.assertEqual(s.out.count("_KAMP_PURGE_DRAW"), 1)
            self.assertEqual(s.msgs.count("Prime line"), 0)
            self.assertEqual([c for c, _ in s.skipped], ["LINE_PURGE"])
        finally:
            tree.close()
        # Outside a print nothing is noted
        s = self.sim(printing=False).lines_of("LINE_PURGE", "LINE_PURGE")
        self.assertEqual((s.msgs.count("Prime line"), s.skipped), (2, []))

    def test_voron_purge(self):
        with tempfile.TemporaryDirectory() as d:
            voron = os.path.join(d, "voron.cfg")
            with open(voron, "w") as f:
                f.write("[gcode_macro VORON_PURGE]\ngcode:\n"
                        "    _VORON_PURGE_DRAW\n")
            s = self.sim(defs={"VORON_PURGE": voron})
            s.lines_of(START, "VORON_PURGE", "VORON_PURGE FORCE=1")
            self.assertEqual([c for c, _ in s.skipped], ["VORON_PURGE"])
            self.assertIn("VORON_PURGE FORCE=1", s.skipped[0][1])
            self.assertEqual(s.out.count("_VORON_PURGE_DRAW"), 1)
        # Not defined: nothing wrapped, nothing run
        s = self.sim().lines_of(START, "VORON_PURGE")
        self.assertEqual(s.skipped, [])

    def test_print_end_and_cancel_forget(self):
        for end in ("PRINT_END", "CANCEL_PRINT"):
            s = self.sim().lines_of(START, end)
            self.assertEqual(s.printer["gcode_macro _KILN_START_DONE"],
                             {"mesh": -1., "line": -1., "probe": -1.,
                          "start": -1.}, end)
            s.lines_of("BED_MESH_CALIBRATE", "LINE_PURGE")
            self.assertEqual(s.meshes, 2, end)
            self.assertEqual(s.skipped, [], end)

    def test_new_start_forgets_the_last(self):
        # Two starts in one print (a file that runs PRINT_START twice): the
        # second meshes, its _CHECK_Z forgets the first one's mark
        s = self.sim().lines_of(START, START)
        self.assertEqual(s.meshes, 2)
        self.assertEqual(s.skipped, [])

    def test_slicer_line_purge_after_prime_line_skipped(self):
        s = self.sim().lines_of(START, "LINE_PURGE")
        self.assertEqual(s.msgs.count("Prime line"), 1)
        self.assertEqual([c for c, _ in s.skipped], ["LINE_PURGE"])
        msg = s.skipped[0][1]
        for words in ("already has its purge line", "issue #73",
                      "variable_prime_line: 0", "[gcode_macro _PRIME_LINE]",
                      "FORCE=1"):
            self.assertIn(words, msg)
        s = self.sim().lines_of(START, "LINE_PURGE FORCE=1")
        self.assertEqual(s.msgs.count("Prime line"), 2)

    def test_line_purge_when_no_prime_line_ran(self):
        # prime_line 0: no line in PRINT_START, the slicer's LINE_PURGE draws
        s = self.sim(local={"_PRIME_LINE": {"prime_line": 0}})
        s.lines_of(START, "LINE_PURGE")
        self.assertEqual((s.msgs.count("Prime line"), s.skipped), (1, []))
        # The first colour loaded by the IFS (purges at the box): the
        # prime line still draws, the file's LINE_PURGE is skipped
        s = self.sim(ifs=True).lines_of(START + " TOOL=0", "LINE_PURGE")
        self.assertEqual(s.msgs.count("Prime line"), 1)
        self.assertEqual([c for c, _ in s.skipped], ["LINE_PURGE"])

    def test_zmod_start_print(self):
        # zmod-compat's START_PRINT: LINE_PURGE only when the prime line is
        # off (unchanged); with it on, the file's own LINE_PURGE is skipped
        defs = {"START_PRINT": ZMOD}
        z = "START_PRINT EXTRUDER_TEMP=220 BED_TEMP=60"
        s = self.sim(defs=defs).lines_of(z, "LINE_PURGE")
        self.assertEqual(s.msgs.count("Prime line"), 1)
        self.assertEqual([c for c, _ in s.skipped], ["LINE_PURGE"])
        s = self.sim(defs=defs, local={"_PRIME_LINE": {"prime_line": 0}})
        s.lines_of(z, "LINE_PURGE")
        self.assertEqual(s.msgs.count("Prime line"), 1)
        self.assertEqual([c for c, _ in s.skipped], ["LINE_PURGE"])
        self.assertEqual(s.meshes, 1)

    # zMod's nopoop profile runs BED_MESH_PROFILE LOAD=auto after
    # START_PRINT (goldfinv: "Unknown profile [auto]" stopped the print)
    AUTO = "BED_MESH_PROFILE LOAD=auto"
    BASE_PROFILE = "_ZMOD_BED_MESH_PROFILE_BASE"

    def mesh_sim(self, saved=(), in_use="", **kw):
        s = self.sim(defs={"START_PRINT": ZMOD, "BED_MESH_PROFILE": ZMOD},
                     **kw)
        bm = s.printer["bed_mesh"]
        bm["profile_name"] = in_use
        bm["profiles"].update({name: {} for name in saved})
        return s

    def loads(self, s):
        return [x for x in s.out if x.startswith(self.BASE_PROFILE)]

    def said(self, s):
        return [x for x in s.out if x.startswith(
            'RESPOND MSG="BED_MESH_PROFILE LOAD=')]

    def test_zmod_auto_mesh_kept_after_the_start(self):
        for start in (START, "START_PRINT EXTRUDER_TEMP=220 BED_TEMP=60"):
            for saved in ((), ("auto",)):
                with self.subTest(start=start, saved=saved):
                    s = self.mesh_sim(saved)
                    s.line(start)
                    s.printer["bed_mesh"]["profile_name"] = "adaptive-1F"
                    before = len(self.loads(s))
                    s.line(self.AUTO)
                    self.assertEqual(len(self.loads(s)), before)
                    said = self.said(s)
                    self.assertEqual(len(said), 1)
                    self.assertIn("from the print start stays in use",
                                  said[0])
                    self.assertEqual("saved profile auto is not loaded"
                                     in said[0], bool(saved))
        # The Z check's start (stock, auto, none) prints on "default"; its
        # own LOAD=default goes to Klipper
        s = self.mesh_sim(("auto",))
        s.line(START + " LEVEL=0")
        s.printer["bed_mesh"]["profile_name"] = "default"
        self.assertEqual(self.loads(s), [self.BASE_PROFILE + " LOAD=default"])
        s.line(self.AUTO)
        self.assertEqual(self.loads(s), [self.BASE_PROFILE + " LOAD=default"])
        self.assertEqual(len(self.said(s)), 1)

    def test_zmod_auto_mesh_own_start(self):
        # A start of the user's own (no PRINT_START): a saved auto is loaded,
        # without one the mesh in use stays, or none is; the print goes on
        s = self.mesh_sim(("auto",), "default").lines_of(self.AUTO)
        self.assertEqual(self.loads(s), [self.BASE_PROFILE + " LOAD=auto"])
        self.assertEqual(self.said(s), [])
        s = self.mesh_sim((), "default").lines_of(self.AUTO)
        self.assertEqual(self.loads(s), [])
        self.assertIn("the bed mesh in use (default) stays", self.said(s)[0])
        s = self.mesh_sim().lines_of(self.AUTO)
        self.assertEqual(self.loads(s), [])
        self.assertIn("nothing loaded", self.said(s)[0])
        # An earlier print's start doesn't count: ended, or its mark is
        # later than this print's time, or the next file was loaded
        for how in ("PRINT_END", "CANCEL_PRINT", "time", "file"):
            with self.subTest(how=how):
                s = self.mesh_sim(("auto",)).lines_of(START)
                self.assertGreater(
                    s.printer["gcode_macro _KILN_START_DONE"]["start"], 0)
                if how == "time":
                    s.printer["print_stats"]["total_duration"] = 0.
                elif how == "file":
                    s.cfg.forget_marks()
                else:
                    s.line(how)
                s.printer["bed_mesh"]["profile_name"] = "default"
                del s.out[:]
                s.line(self.AUTO)
                self.assertEqual(self.loads(s),
                                 [self.BASE_PROFILE + " LOAD=auto"])

    def test_mesh_profile_otherwise_klippers(self):
        # Other names, SAVE, REMOVE, and anything outside a print or in a
        # pause: Klipper's command, the parameters as they came
        for line in ("BED_MESH_PROFILE LOAD=default",
                     "BED_MESH_PROFILE LOAD=80C", "BED_MESH_PROFILE",
                     "BED_MESH_PROFILE SAVE=auto",
                     "BED_MESH_PROFILE REMOVE=auto"):
            s = self.mesh_sim().lines_of(START)
            s.printer["bed_mesh"]["profile_name"] = "default"
            del s.out[:]
            s.line(line)
            self.assertEqual([x.strip() for x in self.loads(s)], [
                line.replace("BED_MESH_PROFILE", self.BASE_PROFILE)])
            self.assertEqual(self.said(s), [])
        for state in ("standby", "paused", "complete"):
            s = self.mesh_sim((), "default")
            s.printer["print_stats"]["state"] = state
            s.line(self.AUTO)
            self.assertEqual(self.loads(s), [self.BASE_PROFILE
                                             + " LOAD=auto"])

    def test_kamp_include(self):
        # KAMP's macros replace Kiln's: PRINT_START's mesh is KAMP's (one),
        # the slicer's KAMP-style BED_MESH_CALIBRATE and LINE_PURGE are
        # skipped
        tree = ConfigTree(kamp=True)
        try:
            defs = {"BED_MESH_CALIBRATE": tree.path("KAMP/Adaptive_Meshing.cfg"),
                    "LINE_PURGE": tree.path("KAMP/Line_Purge.cfg")}
            s = self.sim(defs=defs, settings=tree.settings)
            s.cfg.override_warnings()  # at Klipper start
            s.lines_of(START, "BED_MESH_CALIBRATE", "LINE_PURGE")
            self.assertEqual(s.meshes, 1)
            # The advice: remove the include, not mesh_every_print 0 (no
            # centre Z saved with KAMP's macro)
            msg = s.skipped[0][1]
            for words in ("remove that include", "no bed centre saved",
                          "FORCE=1"):
                self.assertIn(words, msg)
            self.assertNotIn("[gcode_macro PRINT_START] in local.cfg", msg)
            self.assertIn("_BED_MESH_CALIBRATE mesh_min=10,10 mesh_max=200,200"
                          " ALGORITHM=bicubic PROBE_COUNT=5,5", s.out)
            self.assertEqual([c for c, _ in s.skipped],
                             ["BED_MESH_CALIBRATE", "LINE_PURGE"])
            self.assertNotIn("_KAMP_PURGE_DRAW", s.out)
        finally:
            tree.close()


class StartWarnings(unittest.TestCase):
    """At Klipper start: the guards go on, and a warning names a config
    that replaced Kiln's BED_MESH_CALIBRATE / brings a LINE_PURGE."""
    def start(self, tree, state=None, config_file=True):
        state = state or printer_state(ifs=False, soak=False)
        cfg = ad5x_config(state, tree.settings,
                          tree.main if config_file else None, tree.dir)
        return cfg, cfg.printer

    def test_merge_as_klipper(self):
        tree = ConfigTree(kamp=True)
        try:
            bmc = tree.settings["gcode_macro bed_mesh_calibrate"]
            self.assertEqual(bmc["rename_existing"], "_BED_MESH_CALIBRATE")
            self.assertNotIn("WEIGHT_TARE", bmc["gcode"])
            self.assertIn("_KAMP_PURGE_DRAW",
                          tree.settings["gcode_macro line_purge"]["gcode"])
        finally:
            tree.close()

    def test_kamp_include_warned(self):
        tree = ConfigTree(kamp=True)
        try:
            cfg, printer = self.start(tree)
            printer.gcode.cmds["BED_MESH_CALIBRATE"] = lambda g: None
            for fn in printer.handlers["klippy:ready"]:
                fn()
            warns = printer.configfile.warnings
            self.assertEqual(len(warns), 2, warns)
            self.assertIn("BED_MESH_CALIBRATE is replaced by "
                          "KAMP/Adaptive_Meshing.cfg", warns[0])
            for words in ("issue #73", "tare", "centre Z", "skipped"):
                self.assertIn(words, warns[0])
            self.assertIn("LINE_PURGE comes from KAMP/Line_Purge.cfg",
                          warns[1])
            self.assertIn("variable_prime_line: 0", warns[1])
            # The same on the console, as errors
            self.assertEqual(len(printer.gcode.raw), 1)
            self.assertTrue(all(l.startswith("!! ") for l in
                                printer.gcode.raw[0].split("\n")))
            # Without the config file's path: a general description
            cfg, printer = self.start(tree, config_file=False)
            warns = cfg.override_warnings()
            self.assertIn("another config (for example KAMP's "
                          "Adaptive_Meshing.cfg)", warns[0])
        finally:
            tree.close()

    def test_miscased_section(self):
        # goldfinv's [Ifs] beside Kiln's [ifs]: Klipper ignored its
        # pre_cut_retract_length without a word
        cfg = ad5x_config(printer_state(ifs=False, soak=False), {})
        printer = cfg.printer
        printer.configfile.config = {
            "ifs": {"serial": "/dev/ttyS4"},
            "Ifs": {"pre_cut_retract_length": "20", "prime_length": "14"},
            "bed_mesh default": {}, "bed_mesh Auto": {}, "bed_mesh auto": {},
            "gcode_macro PRINT_START": {}, "gcode_macro print_start": {},
            "AFC": {}, "AFC_lane lane1": {}, "stepper_x": {},
            "Stepper_X": {}, "Gcode_macro PRINT_START": {"gcode": ""}}
        for fn in printer.handlers["klippy:ready"]:
            fn()
        warns = printer.configfile.warnings
        self.assertEqual(warns, [
            "[Ifs] in the config is ignored, with its settings "
            "(pre_cut_retract_length, prime_length): Klipper wants the name "
            "in small letters. Write [ifs].",
            "[Stepper_X] in the config is ignored, with its settings (none):"
            " Klipper wants the name in small letters. Write [stepper_x].",
            "[Gcode_macro PRINT_START] in the config is ignored, with its "
            "settings (gcode): Klipper wants the name in small letters. "
            "Write [gcode_macro PRINT_START]."])
        self.assertEqual(printer.gcode.raw,
                         ["\n".join("!! " + w for w in warns)])
        del printer.configfile.config["Ifs"], \
            printer.configfile.config["Stepper_X"], \
            printer.configfile.config["Gcode_macro PRINT_START"]
        self.assertEqual(cfg.miscased_warnings(), [])

    # [save_variables] reading another file (the Discord report: Happy
    # Hare's mmu_vars.cfg in printer.cfg, Kiln's values then read from it)
    KILN_VARS = "/home/klipper/printer_data/config/variables.cfg"
    MMU_VARS = "/data/ad5x/printer_data/config/mmu_vars.cfg"

    def save_start(self, save_file, tree=None, config_dir=CFG.CONFIG_DIR):
        state = printer_state(ifs=False, soak=False)
        return ad5x_config(state, tree.settings if tree else {},
                           tree.main if tree else None, config_dir,
                           save_file)

    def test_save_variables_kiln_file_no_warning(self):
        # Kiln's file under either name of the data folder (a link on the
        # printer), or no save_variables at all
        for name in (self.KILN_VARS,
                     "/data/ad5x/printer_data/config/variables.cfg",
                     "/home/klipper/printer_data/config/./variables.cfg",
                     "/data/ad5x/printer_data/logs/../config/variables.cfg",
                     None):
            with self.subTest(name=name):
                cfg = self.save_start(name)
                self.assertEqual(cfg.save_variables_warnings(), [])

    def test_save_variables_other_file_warned(self):
        tree = ConfigTree(kamp=False)
        try:
            tree.write("printer.cfg", "[include kiln.cfg]\n"
                       "[save_variables]\nfilename: %s\n"
                       "[include local.cfg]\n" % (self.MMU_VARS,))
            cfg = self.save_start(self.MMU_VARS, tree, tree.dir)
            printer = cfg.printer
            printer.gcode.cmds["BED_MESH_CALIBRATE"] = lambda g: None
            for fn in printer.handlers["klippy:ready"]:
                fn()
            warns = printer.configfile.warnings
            self.assertEqual(len(warns), 1, warns)
            kiln = os.path.join(tree.dir, "variables.cfg")
            self.assertEqual(warns[0], CFG.save_variables_message(
                self.MMU_VARS, kiln, "printer.cfg"))
            self.assertTrue(warns[0].startswith(
                "[save_variables] reads and writes %s (set in printer.cfg),"
                " not Kiln's variables.cfg." % (self.MMU_VARS,)))
            for words in ("the Z offset (zoffset)", "(ad5x_center_z)",
                          "(kiln_z_mode)", "the IFS state", "(trash_offset)",
                          "run a full BED_MESH_CALIBRATE once",
                          "check the Z offset and KILN_Z_MODE",
                          "filename back to " + kiln,
                          "remove that section"):
                self.assertIn(words, warns[0])
            # Once on the console, as an error line
            self.assertEqual(printer.gcode.raw, ["!! " + warns[0]])
        finally:
            tree.close()

    def test_save_variables_other_file_without_origin(self):
        # Without the config file's path: no "set in"; another file in the
        # config folder is still another file
        for name in (self.MMU_VARS,
                     "/home/klipper/printer_data/config/variables.cfg.bak",
                     "/home/klipper/variables.cfg"):
            with self.subTest(name=name):
                warns = self.save_start(name).save_variables_warnings()
                self.assertEqual(warns, [CFG.save_variables_message(
                    name, self.KILN_VARS)])
                self.assertNotIn("(set in", warns[0])

    def test_save_variables_check_error_not_fatal(self):
        # A failing check is logged, the other warnings still go out
        tree = ConfigTree(kamp=True)
        try:
            cfg = self.save_start(self.MMU_VARS, tree, tree.dir)
            cfg.save_variables_warnings = lambda: 1 / 0
            cfg.printer.gcode.cmds["BED_MESH_CALIBRATE"] = lambda g: None
            with self.assertLogs(level="ERROR"):
                cfg._ready_guards()
            self.assertEqual(len(cfg.printer.configfile.warnings), 2)
        finally:
            tree.close()

    def test_kiln_config_no_warning(self):
        tree = ConfigTree(kamp=False)
        try:
            cfg, printer = self.start(tree)
            self.assertEqual(cfg.override_warnings(), [])
        finally:
            tree.close()

    def test_line_purge_with_prime_line_off_not_warned(self):
        tree = ConfigTree(kamp=True)
        try:
            state = printer_state(ifs=False, soak=False)
            state["gcode_macro _PRIME_LINE"]["prime_line"] = 0
            cfg, printer = self.start(tree, state)
            warns = cfg.override_warnings()
            self.assertEqual(len(warns), 1)
            self.assertIn("BED_MESH_CALIBRATE", warns[0])
        finally:
            tree.close()

    def test_old_prime_line_warning(self):
        # An edited macros/prime_line.cfg from before issue #73: its line
        # isn't noted, so the warning doesn't promise a skip
        tree = ConfigTree(kamp=True)
        try:
            prime = tree.settings["gcode_macro _prime_line"]
            prime["gcode"] = prime["gcode"].replace("_KILN_START_DONE", "")
            cfg, printer = self.start(tree)
            warns = cfg.override_warnings()
            self.assertIn("draws a second one", warns[1])
            self.assertNotIn("is skipped", warns[1])
        finally:
            tree.close()

    def test_origin_semicolon_comments(self):
        tree = ConfigTree(kamp=True)
        try:
            tree.write("local.cfg", "; [include KAMP/KAMP_Settings.cfg]\n"
                       "[include KAMP/KAMP_Settings.cfg] ; KAMP\n")
            tree.write("KAMP/Adaptive_Meshing.cfg",
                       "[gcode_macro BED_MESH_CALIBRATE] ; adaptive\n"
                       "rename_existing: _BED_MESH_CALIBRATE\n"
                       ";gcode: commented out\n"
                       "gcode:\n    _BED_MESH_CALIBRATE\n")
            files = CFG.config_origins(tree.main,
                                       "gcode_macro BED_MESH_CALIBRATE")
            self.assertEqual([os.path.relpath(f, tree.dir) for f in files],
                             ["kiln.cfg", "KAMP/Adaptive_Meshing.cfg"])
        finally:
            tree.close()

    def test_origin_is_last_gcode(self):
        # Kiln's file, then local.cfg's own section that only sets a
        # variable, then KAMP's: the gcode comes from KAMP's
        tree = ConfigTree(kamp=True)
        try:
            tree.write("local.cfg", "[include KAMP/KAMP_Settings.cfg]\n"
                       "[gcode_macro BED_MESH_CALIBRATE]\n"
                       "description: mine\n")
            files = CFG.config_origins(tree.main,
                                       "gcode_macro  BED_MESH_CALIBRATE")
            self.assertEqual([os.path.relpath(f, tree.dir) for f in files],
                             ["kiln.cfg", "KAMP/Adaptive_Meshing.cfg"])
        finally:
            tree.close()

    def test_guards_installed(self):
        state = printer_state(ifs=False, soak=False)
        cfg = ad5x_config(state)
        gcode = cfg.printer.gcode
        ran = []
        gcode.cmds["BED_MESH_CALIBRATE"] = lambda g: ran.append(g.params)
        cfg._install_guards()
        # none defined: none made
        self.assertNotIn("LINE_PURGE", gcode.cmds)
        self.assertNotIn("VORON_PURGE", gcode.cmds)

        class GCmd:
            def __init__(self, **p):
                self.params, self.info = p, []

            def get_command_parameters(self):
                return self.params

            def respond_info(self, msg):
                self.info.append(msg)
        g = GCmd()
        gcode.cmds["BED_MESH_CALIBRATE"](g)
        self.assertEqual((ran, g.info), ([{}], []))
        state["gcode_macro _KILN_START_DONE"]["mesh"] = 0.
        state["print_stats"]["total_duration"] = 5.
        g = GCmd()
        gcode.cmds["BED_MESH_CALIBRATE"](g)
        self.assertEqual(len(ran), 1)
        self.assertIn("issue #73", g.info[0])
        gcode.cmds["BED_MESH_CALIBRATE"](GCmd(FORCE="1"))
        self.assertEqual(len(ran), 2)
        # A mesh that ran during the print is noted at the print's time
        state["print_stats"]["total_duration"] = 9.
        gcode.cmds["BED_MESH_CALIBRATE"](GCmd(FORCE="1"))
        self.assertEqual(state["gcode_macro _KILN_START_DONE"]["mesh"], 9.)
        # A broken check runs the command (no Klipper shutdown mid-print)
        state["print_stats"]["total_duration"] = "broken"
        state["print_stats"]["state"] = None
        cfg.skip_reason = lambda c, p: 1 / 0
        import logging
        logging.disable(logging.ERROR)
        try:
            gcode.cmds["BED_MESH_CALIBRATE"](GCmd())
        finally:
            logging.disable(logging.NOTSET)
        self.assertEqual(len(ran), 4)



class MacroNames(unittest.TestCase):
    """Klipper reads a command name as letters and '_' up to the first digit
    (gcode.py args_r): a macro named _AD5X_X would be run as '_AD5' and
    fail with "Unknown command". Every gcode_macro in the repo's configs
    must come out of that rule whole, or be a plain letter+number name
    (M600, T0)."""

    def test_every_macro_name_parses_whole(self):
        args_r = re.compile('([A-Z_]+|[A-Z*])')
        root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..",
                            "klipper")
        bad = []
        for d, _, files in os.walk(root):
            for f in files:
                if not f.endswith(".cfg"):
                    continue
                path = os.path.join(d, f)
                with open(path, errors="replace") as fh:
                    for line in fh:
                        m = re.match(r"\[gcode_macro\s+([^\]\s]+)\s*\]", line)
                        if not m:
                            continue
                        name = m.group(1).upper()
                        parts = args_r.split(name)
                        cmd = parts[1] + parts[2].strip() if len(parts) >= 3 else ""
                        if cmd != name and not re.fullmatch(r"[A-Z]\d+(\.\d+)?", name):
                            bad.append("%s: %s (Klipper reads %r)" % (
                                os.path.relpath(path, root), name, cmd))
        # only a problem for a macro that is run as a command: one that
        # only holds variables (SET_GCODE_VARIABLE MACRO=_AD5X_UNIT) is fine
        called = []
        for entry in bad:
            name = entry.split(": ")[1].split(" ")[0]
            pat = re.compile(r"^\s*(\{%[^%]*%\}\s*)?" + re.escape(name) + r"(\s|$)",
                             re.I)
            for d, _, files in os.walk(root):
                for f in files:
                    if f.endswith((".cfg", ".py")):
                        with open(os.path.join(d, f), errors="replace") as fh:
                            if any(pat.match(l) for l in fh):
                                called.append(entry)
                                break
                else:
                    continue
                break
        self.assertEqual(called, [])


class NozzleWaits(unittest.TestCase):
    """PR #100: the factory start waits for the nozzle at 180 before the
    brushing, and _CHECK_Z_SCRUB waits for 140 (part fan still on) before
    the mesh or the centre probe. The wait is _PRINT_START_WAIT, which the
    factory start in ad5x.cfg needs without macros/print_start.cfg. The
    user's start (NewStart below) keeps the nozzle at 140 and brushes a
    hot one only after a colour change, at 180 or below."""

    WAIT = "_PRINT_START_WAIT HEATER=extruder"

    def after(self, out, first, then):
        """then comes after first in out, with nothing hot-swapped between:
        the index of then."""
        self.assertIn(first, out)
        i = out.index(first)
        self.assertIn(then, out[i + 1:], out[i:i + 6])
        return out.index(then, i + 1)

    def paths(self):
        yield "factory", AD5X, dict(BASE, TOOL="0"), printer_state(
            soak=False, prime_line=False)
        yield "factory mesh", AD5X, dict(BASE, LEVEL="1", ADAPTIVE="1"), \
            printer_state(ifs=False, soak=False, prime_line=False)

    def test_wait_for_180_before_brushing(self):
        for name, path, params, printer in self.paths():
            with self.subTest(name):
                out = []
                run(path, params, printer, out)
                i = out.index("M104 S180")
                self.assertEqual(out[i + 1], self.WAIT, out[i:i + 4])
                brush = out.index("_NOZZLE_BRUSH")
                self.assertGreater(brush, i + 1)
                # a cancel noted meanwhile ends the start before the brush
                self.assertIn("_PRINT_START_CHECK", out[i + 1:brush])

    def test_wait_for_140_before_probing(self):
        for name, path, params, printer in self.paths():
            with self.subTest(name):
                out = []
                run(path, params, printer, out)
                i = out.index("M104 S140")
                w = self.after(out, "M104 S140", self.WAIT)
                # lifted off the edge first, fan on until the wait is over
                self.assertIn("G1 Z5 F6000", out[i:w])
                self.assertNotIn("M106 S0", out[i:w])
                self.assertEqual(out[w + 1], "M106 S0")
                # the probing after it: the mesh or the centre probe
                rest = out[w:]
                probe = [n for n, line in enumerate(rest)
                         if line.startswith(("BED_MESH_CALIBRATE", "PROBE"))]
                self.assertTrue(probe, rest[:8])

    def test_wait_helper_in_factory_config(self):
        # Defined in ad5x.cfg (the factory start uses it), not twice
        load_section(AD5X, "gcode_macro _PRINT_START_WAIT")
        with open(USER) as f:
            self.assertNotIn("[gcode_macro _PRINT_START_WAIT]", f.read())

    def test_wait_helper_renders(self):
        def lines(params, printer):
            return [line.strip() for line in render(
                AD5X, "_PRINT_START_WAIT", params, printer).splitlines()
                if line.strip()]
        st = printer_state()
        st["extruder"]["target"] = 180.
        self.assertEqual(lines({"HEATER": "extruder"}, st),
                         ["_PRINT_START_HEAT HEATER=extruder"])
        self.assertEqual(lines({"HEATER": "heater_bed", "MINIMUM": "59"}, st),
                         ["_PRINT_START_HEAT HEATER=heater_bed MINIMUM=59"])
        # Without ad5x_soak: M109 at the target set before (as cooling
        # waits too: Klipper's M109 waits for the PID to settle either way;
        # target 0 doesn't wait), TEMPERATURE_WAIT with MINIMUM
        st = printer_state(soak=False)
        st["extruder"]["target"] = 140.
        self.assertEqual(lines({"HEATER": "extruder"}, st), ["M109 S140.0"])
        self.assertEqual(
            lines({"HEATER": "heater_bed", "MINIMUM": "59"}, st),
            ["TEMPERATURE_WAIT SENSOR=heater_bed MINIMUM=59"])
        # MAXIMUM (the cooling wait before the brush after a colour
        # change): passed on to ad5x_soak, else TEMPERATURE_WAIT
        self.assertEqual(
            lines({"HEATER": "extruder", "MAXIMUM": "180"}, st),
            ["TEMPERATURE_WAIT SENSOR=extruder MAXIMUM=180"])
        self.assertEqual(
            lines({"HEATER": "extruder", "MAXIMUM": "180"},
                  printer_state()),
            ["_PRINT_START_HEAT HEATER=extruder MAXIMUM=180"])


    def test_m190_waits_only_while_heating(self):
        # Kiln's M190: S heats and waits only up to S-1 (never for the bed
        # to cool: twitchingLeg's M190 S40 after a warm bed); R waits
        # either way with Klipper's own (renamed M190.1); S0 / no S: off
        sec = load_section(AD5X, "gcode_macro M190")
        self.assertEqual(sec["rename_existing"].strip(), "M190.1")

        def lines(params, st):
            return [line.strip() for line in render(
                AD5X, "M190", params, st).splitlines() if line.strip()]
        st = printer_state()
        self.assertEqual(lines({"S": "40"}, st), [
            "M140 S40.0",
            "_PRINT_START_WAIT HEATER=heater_bed MINIMUM=39.0"])
        self.assertEqual(lines({"R": "40"}, st), ["M190.1 S40"])
        self.assertEqual(lines({"S": "50", "R": "40"}, st), ["M190.1 S40"])
        self.assertEqual(lines({"S": "0"}, st), ["M140 S0.0"])
        self.assertEqual(lines({}, st), ["M140 S0.0"])
        # The wait it uses never waits for cooling (MINIMUM only)
        self.assertEqual(
            [line.strip() for line in render(
                AD5X, "_PRINT_START_WAIT",
                {"HEATER": "heater_bed", "MINIMUM": "39.0"},
                printer_state(soak=False)).splitlines() if line.strip()],
            ["TEMPERATURE_WAIT SENSOR=heater_bed MINIMUM=39.0"])


class NewStart(unittest.TestCase):
    """The user's start (macros/print_start.cfg, v1.2): bed heating from
    the first line, the bed off the bottom switch before homing, one move
    to the purge box, the first colour changed at the box during the bed
    heat only when needed, soak and mesh at 140 parked in the box, heat in
    the box, one wipe, prime line, nothing left retracted."""

    SLUG = {"BED": "55", "EXTRUDER": "220", "TOOL": "0"}

    def start(self, params=None, local=None, defs=None, line=None, **kw):
        sim = Sim(printer_state(**kw), defs=defs, local=local)
        if line is not None:
            sim.line(line)
        else:
            sim.call(USER, "PRINT_START",
                     dict(self.SLUG) if params is None else params)
        return sim

    def paths(self):
        """(name, sim) of the main paths."""
        yield "change", self.start()
        yield "loaded", self.start(channel=1)
        yield "adopted", self.start(channel=1, source="adopted")
        yield "other slot", self.start(channel=3)
        yield "slicer purges", self.start(slicer_purges=True)
        yield "slicer purges loaded", self.start(slicer_purges=True,
                                                 channel=1)
        yield "no ifs", self.start(dict(BASE), ifs=False)
        yield "centre check", self.start(dict(self.SLUG, LEVEL="0"),
                                         channel=1)
        yield "no soak", self.start(soak=False)
        yield "z pressed", self.start(z_pressed=True, channel=1)

    @staticmethod
    def first(out, prefix, start=0):
        for i in range(start, len(out)):
            if out[i].startswith(prefix):
                return i
        raise AssertionError("%r not in %r" % (prefix, out[start:]))

    def target_at(self, sim, index, heater="extruder"):
        """The heater's target at out[index]."""
        t = 0.
        for i, h, v in sim.temps:
            if i <= index and h == heater:
                t = v
        return t

    def pos_at(self, sim, index):
        """The toolhead (x, y, z) at out[index]."""
        pos = None
        for i, old, new, f in sim.moves:
            if i <= index:
                pos = new
            elif pos is None:
                pos = old
        return pos

    def extruder_temps(self, sim):
        return [v for i, h, v in sim.temps if h == "extruder"]

    def test_bed_heats_before_homing(self):
        for name, sim in self.paths():
            with self.subTest(name):
                home = sim.out.index("G28")
                bed = float(BASE["BED"] if name == "no ifs" else "55")
                self.assertEqual(self.target_at(sim, home, "heater_bed"),
                                 bed)
                self.assertEqual(self.target_at(sim, home), 140.)
                # nothing switched off before it
                self.assertNotIn("M104 S0", sim.out[:home])
                self.assertNotIn("M140 S0", sim.out[:home])

    def test_lift_when_z_switch_pressed(self):
        sim = self.start(z_pressed=True)
        home = sim.out.index("G28")
        i = self.first(sim.out, "SET_KINEMATIC_POSITION")
        self.assertLess(i, home)
        self.assertEqual(sim.out[i], "SET_KINEMATIC_POSITION Z=220.0 "
                                     "SET_HOMED=z")
        lift = [m for m in sim.moves if m[0] < home]
        self.assertEqual(len(lift), 1, lift)
        _, old, new, f = lift[0]
        self.assertEqual((old[2], new[2]), (220., 215.))
        self.assertEqual(f, 900.)
        # The query it reads comes first
        self.assertLess(sim.out.index("QUERY_ENDSTOPS"), i)
        # z_lift / z_speed from local.cfg
        sim = self.start(z_pressed=True, local={
            "PRINT_START": {"z_lift": 3, "z_speed": 10}})
        lift = [m for m in sim.moves if m[0] < sim.out.index("G28")]
        self.assertEqual((lift[0][2][2], lift[0][3]), (217., 600.))
        # Switch open: no lift, nothing moves before the homing
        sim = self.start()
        home = sim.out.index("G28")
        self.assertIn("QUERY_ENDSTOPS", sim.out[:home])
        self.assertFalse(any(line.startswith("SET_KINEMATIC_POSITION")
                             for line in sim.out[:home]))
        self.assertEqual([m for m in sim.moves if m[0] < home], [])

    def test_one_move_to_the_box(self):
        for local, zs in ((None, 15.), ({"PRINT_START": {"z_speed": 10}},
                                        10.)):
            for name, kw in (("loaded", {"channel": 1}), ("change", {}),
                             ("z pressed", {"z_pressed": True})):
                with self.subTest(name, z_speed=zs):
                    sim = self.start(local=local, **kw)
                    home = sim.out.index("G28")
                    after = [m for m in sim.moves if m[0] > home]
                    _, old, new, f = after[0]
                    self.assertEqual(old, (220., 220., 215.))
                    self.assertEqual(new, (52.5, 220., 5.))
                    d = sum((a - b) ** 2 for a, b in zip(old, new)) ** .5
                    self.assertAlmostEqual(f / 60. * 210. / d, zs, delta=.1)
        # TRASH_OFFSET moves the box spot
        st = printer_state(channel=1)
        st["gcode_macro _PURGE_BOX_POS"].update(
            {"dx": -3., "dy": -2., "x": 49.5, "y": 227.})
        sim = Sim(st)
        sim.call(USER, "PRINT_START", dict(self.SLUG))
        after = [m for m in sim.moves if m[0] > sim.out.index("G28")]
        self.assertEqual(after[0][2], (49.5, 218., 5.))

    def test_long_z_moves_at_z_speed(self):
        # No long bed move faster than z_speed (the old start lifted to
        # Z50 at F3000 before reheating)
        for name, sim in self.paths():
            with self.subTest(name):
                for i, old, new, f in sim.moves:
                    dz = abs(new[2] - old[2])
                    if dz < 10:
                        continue
                    d = sum((a - b) ** 2 for a, b in zip(old, new)) ** .5
                    self.assertLessEqual(f / 60. * dz / d, 15.01,
                                         sim.out[i])

    def test_no_change_no_box_purge(self):
        for name, kw in (("loaded", {"channel": 1}),
                         ("user named", {"channel": 1, "source": "user"}),
                         ("slicer purges", {"channel": 1,
                                            "slicer_purges": True})):
            with self.subTest(name):
                sim = self.start(**kw)
                self.assertFalse(any(line.startswith("IFS_SWAP")
                                     for line in sim.out))
                prime = sim.msgs.index("Prime line")
                line_at = sim.out.index('_PRINT_STATUS MSG="Prime line"')
                # nothing extruded before the prime line
                self.assertFalse(any(" E" in line and line.startswith("G1")
                                     for line in sim.out[:line_at]))
                self.assertGreater(prime, 0)
                # the nozzle: 140, then the print temperature only after
                # the mesh
                self.assertEqual(self.extruder_temps(sim), [140., 220.])
                mesh = sim.out.index("BED_MESH_CALIBRATE ADAPTIVE=1")
                self.assertEqual(self.target_at(sim, mesh), 140.)
                self.assertTrue(any(
                    "already in the nozzle: no purge at the box" in line
                    for line in sim.out))

    def test_longer_end_retract_pushed_back(self):
        """_KILN_END_RETRACT over 2 mm (Discord idea #27): put back at the
        box, hot, before the prime line; not after a full purge, which does
        it; nothing in the start at the default 2"""
        def calls(length, **kw):
            st = printer_state(**kw)
            st["gcode_macro _KILN_END_RETRACT"] = {"length": length}
            sim = Sim(st)
            sim.call(USER, "PRINT_START", dict(self.SLUG))
            at = [i for i, x in enumerate(sim.out)
                  if x == "_KILN_END_RETRACT"]
            if at:
                self.assertEqual(self.target_at(sim, at[0]), 220.)
                self.assertGreater(
                    sim.out.index('_PRINT_STATUS MSG="Prime line"'), at[0])
                # After the waits for both heaters
                self.assertTrue(sim.out[at[0] - 2].startswith(
                    "_PRINT_START_WAIT HEATER=heater_bed"))
            return len(at)
        self.assertEqual(calls(6., channel=1), 1)
        self.assertEqual(calls(2., channel=1), 0)
        # The first colour changed: a full purge, or only a prime (mode 0)
        self.assertEqual(calls(6., channel=3), 0)
        self.assertEqual(calls(6., channel=3, slicer_purges=True), 1)

    def test_loaded_slot_and_the_toolhead_sensor(self):
        # (filament_detected, enabled): empty for certain loads the slot
        # again (below); filament there or the sensor switched off doesn't
        for head in ((True, True), (False, False)):
            sim = self.start(channel=1, head=head)
            self.assertNotIn("IFS_SWAP CHANNEL=1", sim.out, head)

    def test_change_at_the_box_during_bed_heat(self):
        for name, kw in (("nothing known", {"channel": 0}),
                         ("other slot", {"channel": 3}),
                         ("adopted", {"channel": 1, "source": "adopted"}),
                         ("ran out", {"channel": 1, "head": (False, True)})):
            with self.subTest(name):
                sim = self.start(**kw)
                self.assertEqual(name == "ran out", any(
                    "slot 1, no filament in the toolhead: changing" in line
                    for line in sim.out))
                swap = sim.out.index("IFS_SWAP CHANNEL=1")
                bed_wait = sim.out.index("_PRINT_START_WAIT "
                                         "HEATER=heater_bed MINIMUM=54.0")
                self.assertLess(swap, bed_wait)
                self.assertLess(swap, self.first(sim.out, "BED_SOAK_START"))
                self.assertEqual(self.pos_at(sim, swap), (52.5, 229., 5.))
                # heated in the box, not over the plate
                heat = sim.out.index("M104 S220.0")
                self.assertEqual(self.pos_at(sim, heat), (52.5, 229., 5.))
                self.assertEqual(self.target_at(sim, swap), 220.)
                # heated and waited for before the swap
                self.assertIn("_PRINT_START_WAIT HEATER=extruder",
                              sim.out[sim.out.index("M104 S220.0"):swap])
                # then down to 140, brushed once at 180 or below
                brush = sim.out.index("_NOZZLE_BRUSH")
                self.assertEqual(sim.out.count("_NOZZLE_BRUSH"), 1)
                self.assertIn("_PRINT_START_WAIT HEATER=extruder "
                              "MAXIMUM=180.0", sim.out[swap:brush])
                self.assertEqual(self.target_at(sim, brush), 140.)
                self.assertEqual(self.extruder_temps(sim),
                                 [140., 220., 140., 220.])
                self.assertTrue(any("changing at the box while the bed "
                                    "heats" in line for line in sim.out))
                # fan off before the soak
                soak = sim.out.index("BED_SOAK_WAIT")
                fans = [line for line in sim.out[:soak]
                        if line.startswith("M106")]
                self.assertEqual(fans[-1], "M106 S0")

    def test_hot_nozzle_cools_with_the_fan(self):
        # Back to back (nozzle still at 210, colour in): down to 140 with
        # the part fan, off before the brush; a cold one gets no fan
        st = printer_state(channel=1)
        st["extruder"]["temperature"] = 210.
        sim = Sim(st)
        sim.call(USER, "PRINT_START", dict(self.SLUG))
        brush = sim.out.index("_NOZZLE_BRUSH")
        wait = sim.out.index("_PRINT_START_WAIT HEATER=extruder")
        self.assertEqual(sim.out[wait - 1], "M106 S255")
        self.assertEqual(sim.out[wait + 1], "M106 S0")
        self.assertLess(wait, brush)
        sim = self.start(channel=1)
        self.assertNotIn("M106 S255", sim.out)

    def test_never_down_to_180_needlessly(self):
        for name, sim in self.paths():
            with self.subTest(name):
                self.assertNotIn(180., self.extruder_temps(sim))
                temps = self.extruder_temps(sim)
                # the print temperature is set once, or twice with a change
                self.assertEqual(temps.count(220.),
                                 2 if any(line.startswith("IFS_SWAP")
                                          for line in sim.out) else 1)

    def test_soak_on_off_capped(self):
        # Whatever the soak: the bed wait and the soak with the nozzle at
        # 140, parked in the purge box, up to the mesh
        cases = (
            ("on", {"channel": 1}, None, None, "MAX=600"),
            ("on, change", {}, None, None, "MAX=600"),
            ("off", {"channel": 1, "soak": False}, None, None, None),
            ("capped", {"channel": 1}, {"PRINT_START": {"soak_max": 300}},
             None, "MAX=300"),
            ("SOAK=0", {"channel": 1}, None, "0", "SECONDS=0"),
            ("SOAK=120", {"channel": 1}, None, "120", "SECONDS=120"),
        )
        for name, kw, local, soak, want in cases:
            with self.subTest(name):
                params = dict(self.SLUG)
                if soak is not None:
                    params["SOAK"] = soak
                sim = self.start(params, local=local, **kw)
                bed = sim.out.index(
                    "_PRINT_START_WAIT HEATER=heater_bed MINIMUM=54.0")
                mesh = sim.out.index("BED_MESH_CALIBRATE ADAPTIVE=1")
                if want is None:
                    self.assertFalse(any(line.startswith("BED_SOAK")
                                         for line in sim.out))
                    self.assertNotIn(SOAK_LINE, sim.msgs)
                else:
                    start = self.first(sim.out, "BED_SOAK_START")
                    self.assertIn(want, sim.out[start].split())
                    self.assertTrue(bed < start < sim.out.index(
                        "BED_SOAK_WAIT") < mesh)
                for i in range(bed, self.first(sim.out, "_PRINT_START_MESH")):
                    self.assertEqual(self.pos_at(sim, i)[:2], (52.5, 229.),
                                     sim.out[i])
                self.assertEqual(self.target_at(sim, bed), 140.)
                self.assertEqual(self.target_at(sim, mesh), 140.)

    def test_mesh_every_print_no_front_edge(self):
        for name, kw in (("loaded", {"channel": 1}), ("change", {})):
            with self.subTest(name):
                sim = self.start(**kw)
                self.assertEqual(sim.meshes, 1)
                self.assertNotIn("PROBE", sim.out)
                self.assertFalse(any(new[1] < 0 for _, _, new, _ in
                                     sim.moves[:self.first(
                                         sim.out, "_BED_MESH")]))
                self.assertNotIn("Cleaning nozzle on the bed edge",
                                 sim.msgs)
                mesh = sim.out.index("BED_MESH_CALIBRATE ADAPTIVE=1")
                self.assertEqual(self.target_at(sim, mesh), 140.)
                self.assertIn("_PRINT_START_WAIT HEATER=extruder",
                              sim.out[sim.out.index("BED_SOAK_WAIT"):mesh])
                # brushed before, at the box
                self.assertLess(sim.out.index("_NOZZLE_BRUSH"), mesh)

    def test_mesh_every_print_0_one_centre_probe(self):
        for params, local in ((dict(self.SLUG, LEVEL="0"), None),
                              (dict(self.SLUG),
                               {"PRINT_START": {"mesh_every_print": 0}})):
            sim = self.start(params, local=local, channel=1)
            self.assertEqual(sim.out.count("PROBE"), 1)
            probe = sim.out.index("PROBE")
            self.assertEqual(sim.out[probe - 1], "WEIGHT_TARE")
            self.assertEqual(self.pos_at(sim, probe)[:2], (107.5, 107.5))
            self.assertEqual(self.target_at(sim, probe), 140.)
            self.assertTrue(any(l.split()[0] == "_CHECK_Z_APPLY"
                                for l in sim.out[probe:]))
            self.assertEqual(sim.meshes, 0)
            self.assertFalse(any(new[1] < 0 for _, _, new, _ in sim.moves))
            self.assertEqual(sim.msgs.count("Checking Z"), 1)

    def test_heat_in_the_box_wipe_once(self):
        for name, sim in self.paths():
            with self.subTest(name):
                heat = sim.out.index(
                    '_PRINT_STATUS MSG="Heating to print temperature"')
                last = max(i for i, h, v in sim.temps
                           if h == "extruder" and v == 220.)
                self.assertGreater(last, heat)
                self.assertEqual(self.pos_at(sim, last)[:2], (52.5, 229.))
                line = sim.out.index('_PRINT_STATUS MSG="Prime line"')
                moves = [m for m in sim.moves if last < m[0] < line]
                # out of the box over its edge, once, then the prime line
                self.assertEqual(moves[0][1][:2], (52.5, 229.))
                self.assertEqual(moves[0][2][:2], (52.5, 220.))
                self.assertFalse(any(m[2][1] > 220. for m in moves))
                self.assertFalse(any(m[2][2] > 10. for m in moves))

    def test_prime_line_leaves_nothing_retracted(self):
        for name, sim in self.paths():
            with self.subTest(name):
                self.assertIn("Prime line", sim.msgs)
                self.assertGreater(sim.e_total, 0)
                self.assertAlmostEqual(sim.e_total, sim.e_max, places=6)
        # prime_line 0: _PRINT_START_END puts the change's 3 mm back
        sim = self.start(local={"_PRIME_LINE": {"prime_line": 0}})
        self.assertNotIn("Prime line", sim.msgs)
        self.assertAlmostEqual(sim.e_total, 3.)

    def test_nopoop_modes(self):
        # 1 (and not set, and text): the change purges in full at the box,
        # its 3 mm retract put back in the prime line. 0: the change only
        # primes (ifs.py), nothing owed, said in the console. 2 (no prime
        # tower, no slicer flush before the first tool): purges in full as
        # 1, said in the console. No change: the same in every mode.
        for mode in (1, None, "x"):
            with self.subTest(mode=mode):
                sim = self.start(mode=mode)
                self.assertIn("IFS_SWAP CHANNEL=1", sim.out)
                line = sim.out.index('_PRINT_STATUS MSG="Prime line"')
                self.assertIn("G1 E3 F1800", sim.out[line:])
                self.assertFalse(any("Slicer purges" in x for x in sim.out))
        for mode in (2, "2"):
            with self.subTest(mode=mode):
                sim = self.start(mode=mode)
                swap = sim.out.index("IFS_SWAP CHANNEL=1")
                self.assertLess(swap, sim.out.index("BED_SOAK_WAIT"))
                line = sim.out.index('_PRINT_STATUS MSG="Prime line"')
                self.assertIn("G1 E3 F1800", sim.out[line:])
                self.assertTrue(any(
                    "Slicer purges (use_trash_on_print %s): the first colour "
                    "change purges in full at the box (no prime tower)" % mode
                    in x for x in sim.out))
                self.assertFalse(any("only primes" in x for x in sim.out))
        for mode in (0, "0"):
            with self.subTest(mode=mode):
                sim = self.start(mode=mode)
                swap = sim.out.index("IFS_SWAP CHANNEL=1")
                self.assertLess(swap, sim.out.index("BED_SOAK_WAIT"))
                self.assertFalse(any(x.startswith("G1 E3") for x in sim.out))
                self.assertTrue(any(
                    "Slicer purges (use_trash_on_print %s): the first colour "
                    "change only primes at the box" % mode in x
                    for x in sim.out))
        for mode in (0, 1, 2):
            with self.subTest(mode=mode, loaded=True):
                sim = self.start(mode=mode, channel=1)
                self.assertFalse(any(x.startswith("IFS_SWAP")
                                     for x in sim.out))
                self.assertEqual(self.extruder_temps(sim), [140., 220.])
                self.assertIn("Prime line", sim.msgs)

    def test_no_loading_first_colour_text(self):
        # Nothing loads at the end any more: the text that said so is gone
        for name, sim in self.paths():
            with self.subTest(name):
                self.assertNotIn("Loading first colour", sim.msgs)

    def test_zmod_start_print_same_path(self):
        defs = {"START_PRINT": ZMOD}
        for kw in ({"channel": 1}, {"channel": 0}, {"channel": 1,
                                                     "slicer_purges": True}):
            with self.subTest(**kw):
                direct = self.start(**kw)
                z = self.start(defs=defs, line="START_PRINT EXTRUDER_TEMP=220"
                               " BED_TEMP=55 TOOL=0", **kw)
                self.assertIn("IFS_MAP_MODE MODE=loaded ZMOD=1", z.out)
                self.assertEqual(z.msgs, direct.msgs)
                self.assertEqual(
                    [x for x in z.out if x.startswith(("IFS_SWAP", "M104",
                                                       "BED_MESH"))],
                    [x for x in direct.out if x.startswith(
                        ("IFS_SWAP", "M104", "BED_MESH"))])
                self.assertEqual([m[1:] for m in z.moves],
                                 [m[1:] for m in direct.moves])
        # A colour already loaded: no purge at the box through START_PRINT
        # either
        z = self.start(defs=defs, line="START_PRINT EXTRUDER_TEMP=220 "
                       "BED_TEMP=55 TOOL=0", channel=1)
        self.assertEqual(z.msgs, [
            "Homing", "Heating bed and nozzle", SOAK_LINE,
            "Bed mesh: print area", "Heating to print temperature",
            "Prime line"])
        self.assertFalse(any(x.startswith(("IFS_SWAP", "G1 E90"))
                             for x in z.out))

    def zmod_no_tool(self, file_tool, tool_map=None, line=None, **kw):
        """zmod-compat's START_PRINT as zMod's profiles send it (no TOOL=),
        the file's first T<n> being file_tool (-1: none)."""
        sim = Sim(printer_state(**kw), defs={"START_PRINT": ZMOD})
        sim.file_tool = file_tool
        if tool_map is not None:
            sim.printer["ifs"]["tool_map"] = tool_map
        sim.line(line or "START_PRINT EXTRUDER_TEMP=220 BED_TEMP=55")
        return sim

    def test_zmod_no_tool_loads_file_first_tool(self):
        # zMod's profiles give no TOOL=: the file's first T<n> (ifs.py's
        # IFS_FILE_FIRST_TOOL) becomes TOOL=, so the first colour is loaded
        # before the prime line, as zMod loads it before the print
        sim = self.zmod_no_tool(2, channel=1)
        first = self.first(sim.out, "IFS_FILE_FIRST_TOOL")
        self.assertLess(self.first(sim.out, "IFS_MAP_MODE"), first)
        self.assertEqual(
            [x for x in sim.out if x.startswith("PRINT_START")],
            ["PRINT_START BED=55.0 EXTRUDER=220.0 TOOL=2"])
        swap = self.first(sim.out, "IFS_SWAP")
        self.assertTrue(sim.out[swap].startswith("IFS_SWAP CHANNEL=3"))
        self.assertLess(first, swap)
        self.assertLess(swap, self.first(sim.out, "_PRIME_LINE"))
        # The same start as TOOL=2 given by the file
        direct = self.start(defs={"START_PRINT": ZMOD}, channel=1,
                            line="START_PRINT EXTRUDER_TEMP=220 BED_TEMP=55 "
                                 "TOOL=2")
        self.assertEqual(sim.msgs, direct.msgs)
        self.assertEqual([m[1:] for m in sim.moves],
                         [m[1:] for m in direct.moves])
        # The tool map decides the slot, as for the file's own T2
        sim = self.zmod_no_tool(2, tool_map={"0": 1, "1": 2, "2": 4, "3": 3},
                                channel=1)
        self.assertTrue(sim.out[self.first(sim.out, "IFS_SWAP")]
                        .startswith("IFS_SWAP CHANNEL=4"))
        # Already in the nozzle: no swap, no purge
        sim = self.zmod_no_tool(0, channel=1)
        self.assertIn("PRINT_START BED=55.0 EXTRUDER=220.0 TOOL=0", sim.out)
        self.assertFalse(any(x.startswith("IFS_SWAP") for x in sim.out))
        # Level, soak and brim go through the helper too
        sim = self.zmod_no_tool(1, channel=1, line=(
            "START_PRINT EXTRUDER_TEMP=220 BED_TEMP=55 FORCE_KAMP=1 SOAK=0 "
            "BRIM=3"))
        self.assertIn("PRINT_START BED=55.0 EXTRUDER=220.0 LEVEL=1 "
                      "ADAPTIVE=1 SOAK=0 BRIM=3 TOOL=1", sim.out)

    def test_zmod_no_tool_single_colour_or_given(self):
        # No T<n> in the file (one colour): TOOL=-1, nothing loaded
        sim = self.zmod_no_tool(-1, channel=1)
        self.assertIn("IFS_FILE_FIRST_TOOL", sim.out)
        self.assertIn("PRINT_START BED=55.0 EXTRUDER=220.0 TOOL=-1", sim.out)
        self.assertFalse(any(x.startswith("IFS_SWAP") for x in sim.out))
        self.assertIn("Prime line", sim.msgs)
        # TOOL= given (also -1): kept, the file isn't read
        for tool, swap in (("1", "IFS_SWAP CHANNEL=2"), ("-1", None)):
            with self.subTest(tool=tool):
                sim = self.zmod_no_tool(
                    3, channel=1, line="START_PRINT EXTRUDER_TEMP=220 "
                    "BED_TEMP=55 TOOL=" + tool)
                self.assertNotIn("IFS_FILE_FIRST_TOOL", sim.out)
                self.assertIn("PRINT_START BED=55.0 EXTRUDER=220.0 TOOL="
                              + tool, sim.out)
                swaps = [x for x in sim.out if x.startswith("IFS_SWAP")]
                self.assertEqual(bool(swaps), swap is not None)
                if swap:
                    self.assertTrue(swaps[0].startswith(swap))
        # An IFS module without IFS_FILE_FIRST_TOOL (a kiln-host not
        # updated yet): as before, no TOOL, the file's T<n> loads it
        sim = Sim(printer_state(channel=1), defs={"START_PRINT": ZMOD})
        del sim.printer["ifs"]["file_first_tool"]
        sim.file_tool = 2
        sim.line("START_PRINT EXTRUDER_TEMP=220 BED_TEMP=55")
        self.assertNotIn("IFS_FILE_FIRST_TOOL", sim.out)
        self.assertIn("PRINT_START BED=55.0 EXTRUDER=220.0 TOOL=-1", sim.out)
        self.assertFalse(any(x.startswith("IFS_SWAP") for x in sim.out))
        # No IFS: the file isn't read, no tool
        sim = self.zmod_no_tool(2, ifs=False)
        self.assertNotIn("IFS_FILE_FIRST_TOOL", sim.out)
        self.assertIn("PRINT_START BED=55.0 EXTRUDER=220.0 TOOL=-1", sim.out)

    def test_zmod_keep_tool_map_same_path(self):
        # Saved auto_assign_colors 0 (SAVE_ZMOD_DATA AUTO_ASSIGN_COLORS=0):
        # START_PRINT sends no IFS_MAP_MODE, says so once, and the start is
        # otherwise the one with the matching
        defs = {"START_PRINT": ZMOD}
        line = "START_PRINT EXTRUDER_TEMP=220 BED_TEMP=55 TOOL=0"
        for kw in ({"channel": 1}, {"channel": 0}, {"channel": 1,
                                                     "slicer_purges": True}):
            with self.subTest(**kw):
                auto = self.start(defs=defs, line=line, **kw)
                st = printer_state(**kw)
                st["save_variables"]["variables"]["auto_assign_colors"] = 0
                st["ifs"]["map_mode"] = "fixed"
                keep = Sim(st, defs=defs)
                keep.line(line)
                self.assertFalse(any(x.startswith("IFS_MAP_MODE")
                                     for x in keep.out))
                self.assertEqual(
                    [x for x in keep.out if "tool map kept" in x],
                    ['RESPOND MSG="START_PRINT: tool map kept (IFS map mode '
                     'fixed), the file\'s tools are not matched to the '
                     'loaded slots. SAVE_ZMOD_DATA AUTO_ASSIGN_COLORS=1 '
                     'turns the matching back on"'])
                self.assertEqual(keep.msgs, auto.msgs)
                pre = ("IFS_SWAP", "M104", "BED_MESH", "PRINT_START")
                self.assertEqual([x for x in keep.out if x.startswith(pre)],
                                 [x for x in auto.out if x.startswith(pre)])
                self.assertEqual(keep.moves, auto.moves)
        # Not set, or 1: the matching as before
        for saved in (None, 1):
            st = printer_state(channel=1)
            if saved is not None:
                st["save_variables"]["variables"]["auto_assign_colors"] = saved
            sim = Sim(st, defs=defs)
            sim.line(line)
            self.assertIn("IFS_MAP_MODE MODE=loaded ZMOD=1", sim.out)
            self.assertFalse(any("tool map kept" in x for x in sim.out))


class ParkEnd(unittest.TestCase):
    """_PARK_END (CANCEL_PRINT, the print end) lowers the bed 10 mm, never
    past the bottom switch at 220, also with position_max above it (230:
    stock's, Kiln's until v1.1.1, or one from local.cfg). Right
    after homing the bed is at 215, so a cancel during the print start
    drove it to 225, into the base (goldfinv on rc7, Discord report #3).

    G1 Z is G-code Z; Klipper adds the G-code offset and the bed mesh and
    refuses a move past position_max ("Move out of range"). The cap was
    on the toolhead Z, so a print ending at 210 or more with a positive
    offset asked for more than 220 and PRINT_END stopped before the
    heaters went off. Here: the cap holds for the offset (SET_GCODE_OFFSET
    and G92) and the mesh's highest point, and the bed never goes up."""
    TOP = 220.

    def park(self, gz, offset=0., g92=0., mesh=None, homed="xyz",
             can_extrude=True, y=None, dy=0.):
        """_PARK_END's lines for a bed at G-code Z gz; mesh: the active
        mesh_matrix (None: no bed_mesh in the printer)."""
        st = printer_state()
        st["toolhead"]["homed_axes"] = homed
        st["extruder"]["can_extrude"] = can_extrude
        gm = st["gcode_move"]
        gm["homing_origin"]["z"] = offset
        gm["gcode_position"]["z"] = gz
        gm["position"]["z"] = gz + offset + g92
        if mesh is None:
            del st["bed_mesh"]
        else:
            st["bed_mesh"]["mesh_matrix"] = mesh
        # The toolhead Z (after the mesh): not what the cap goes by
        st["toolhead"]["position"]["z"] = gz + offset + g92
        if y is not None:
            st["toolhead"]["position"]["y"] = y
        st["gcode_macro _PURGE_BOX_POS"]["dy"] = dy
        self.base = offset + g92
        rows = [r for r in (mesh or []) if r]
        self.mesh_top = max(max(r) for r in rows) if rows else 0.
        out = render(AD5X, "_PARK_END", {}, st)
        return [line.strip() for line in out.splitlines() if line.strip()]

    def z_of(self, lines):
        return [float(parse(l)[1]["Z"]) for l in lines
                if l.startswith("G1") and "Z" in parse(l)[1]]

    def check_in_range(self, lines, gz):
        """Every move, Z and the X/Y park (at the end Z, over any mesh
        point), within Klipper's limit; never up."""
        z = gz
        for line in lines:
            cmd, p = parse(line)
            if cmd != "G1" or "E" in p:
                continue
            if "Z" in p:
                self.assertGreater(float(p["Z"]), z, "bed moved up")
                z = float(p["Z"])
            self.assertLessEqual(z + self.base + self.mesh_top, self.TOP,
                                 line)

    def test_after_homing_stops_at_the_bottom_switch(self):
        # 0.1 mm short of it: rounding margin
        self.assertEqual(self.z_of(self.park(215.)), [219.9])

    def test_mid_print_lowers_10_mm(self):
        # Byte for byte as before with no offset and no mesh
        self.assertEqual(self.park(5.), ["G91", "G1 E-2 F1800", "G90",
                                         "G1 Z15.0 F1200",
                                         "G1 X107.5 Y215 F9000"])

    def test_mid_print_lowers_10_mm_with_offset_and_mesh(self):
        # 10 mm in G-code Z; before, the toolhead Z + 10 (offset and mesh
        # counted twice)
        out = self.park(5., offset=.3, mesh=[[-.2, .4], [.1, .6]])
        self.assertEqual(self.z_of(out), [15.])

    def test_tall_print_positive_offset(self):
        # The report: toolhead 212.3, the old cap gave G1 Z220, 220.3
        for gz in (210., 212., 215., 219.):
            out = self.park(gz, offset=.3)
            self.check_in_range(out, gz)
            self.assertIn("G1 X107.5 Y215 F9000", out)
        self.assertEqual(self.z_of(self.park(212., offset=.3)), [219.6])

    def test_mesh_highest_point_counted(self):
        mesh = [[-.2, .4, .1], [.1, .6, .3], [0., .2, -.1]]
        for gz in (200., 205., 212., 218.):
            out = self.park(gz, offset=.2, mesh=mesh)
            self.check_in_range(out, gz)
        self.assertEqual(self.z_of(self.park(212., offset=.2, mesh=mesh)),
                         [219.1])

    def test_low_mesh_lets_it_reach_the_switch(self):
        # Kiln's meshes sit below Z 0 (homed zero above the bed): the
        # toolhead after homing at 215 is G-code 217 with a mesh at -2
        out = self.park(217., mesh=[[-2., -2.1], [-1.9, -2.]])
        self.assertEqual(self.z_of(out), [221.8])
        self.check_in_range(out, 217.)

    def test_g92_counted(self):
        out = self.park(212., g92=1.)
        self.assertEqual(self.z_of(out), [218.9])
        self.check_in_range(out, 212.)

    def test_no_mesh_or_empty_mesh(self):
        self.assertEqual(self.z_of(self.park(215., mesh=None)), [219.9])
        self.assertEqual(self.z_of(self.park(215., mesh=[[]])), [219.9])

    def test_never_up(self):
        # Already past the cap (offset raised at the end, or a higher mesh
        # point elsewhere): no Z move, no X/Y move across the bed
        out = self.park(219.8, offset=.3)
        self.assertEqual(self.z_of(out), [])
        self.assertFalse(any(l.startswith("G1 X") for l in out))
        self.assertTrue(any(l.startswith("RESPOND") for l in out))
        self.assertIn("G1 E-2 F1800", out)

    def test_cold_nozzle_no_retract(self):
        out = self.park(5., can_extrude=False)
        self.assertNotIn("G1 E-2 F1800", out)
        self.assertIn("G1 Z15.0 F1200", out)

    def test_in_the_box_leaves_along_y_first(self):
        """A cancel during the print start with the head in the purge box
        (Discord report #7): pure Y out of the box before the diagonal to
        the park spot, which swept the head into the waste chute lever."""
        out = self.park(5., y=231., dy=2.)
        moves = [l for l in out if l.startswith("G1") and "E" not in l]
        self.assertEqual(moves[-2:], ["G1 Y222.0 F3000",
                                      "G1 X107.5 Y215 F9000"])
        self.assertNotIn("X", moves[-2])

    def test_outside_the_box_no_extra_move(self):
        for y in (215., 222.):
            out = self.park(5., y=y, dy=2.)
            self.assertFalse([l for l in out if l.startswith("G1 Y")], y)

    def test_bed_lowers_at_z_homing_speed(self):
        """20 mm/s like G28's Z homing (Discord idea #8), not 10."""
        out = self.park(5.)
        self.assertIn("G1 Z15.0 F1200", out)

    def test_not_homed_nothing(self):
        self.assertEqual(self.park(5., homed="xy"), [])


class LimitSim(Sim):
    """Sim refusing a move past Z's limit as Klipper does (toolhead Z:
    G-code Z plus the live offset; no mesh here)."""
    limit = 220.

    def move(self, p):
        if "Z" in p and not self.relative:
            off = self.printer["gcode_move"]["homing_origin"]["z"]
            if float(p["Z"]) + off > self.limit:
                raise ActionError("Move out of range: Z %s" % p["Z"])
        Sim.move(self, p)


class PrintEndHeatersFirst(unittest.TestCase):
    """PRINT_END switches the heaters and the part fan off before the
    park, so a refused park move can't leave them on."""
    DEFS = {"_PARK_END": AD5X, "_RESTORE_Z_OFFSET": AD5X,
            "SET_GCODE_OFFSET": AD5X, "PRINT_END": AD5X}

    def end(self, z, offset, limit=220., macro="PRINT_END"):
        st = printer_state()
        st["toolhead"]["position"]["z"] = z
        st["gcode_move"]["homing_origin"]["z"] = offset
        st["extruder"]["target"] = 220.
        st["heater_bed"]["target"] = 60.
        sim = LimitSim(st, defs=self.DEFS)
        sim.limit = limit
        return sim

    def test_tall_print_positive_offset_ends(self):
        # The report: G-code Z 212 with +0.3 mm; before, "Move out of
        # range" and the heaters stayed on
        sim = self.end(212., .3)
        sim.line("PRINT_END")
        self.assertEqual(sim.printer["extruder"]["target"], 0.)
        self.assertEqual(sim.printer["heater_bed"]["target"], 0.)
        self.assertIn("M84 X Y E", sim.out)
        self.assertEqual(sim.printer["toolhead"]["position"]["z"], 219.6)

    def test_heaters_off_even_if_the_park_fails(self):
        # A limit the park can't know of (Klipper would stop the macro)
        sim = self.end(150., .3, limit=155.)
        with self.assertRaises(ActionError):
            sim.line("PRINT_END")
        self.assertEqual(sim.printer["extruder"]["target"], 0.)
        self.assertEqual(sim.printer["heater_bed"]["target"], 0.)
        self.assertIn("M106 S0", sim.out)
        self.assertLess(sim.out.index("M104 S0"), sim.out.index("_PARK_END"))
        self.assertLess(sim.out.index("M140 S0"), sim.out.index("_PARK_END"))

    def test_order(self):
        sim = self.end(5., 0.)
        sim.line("PRINT_END")
        out = sim.out
        self.assertEqual(out[:7], ["PRINT_END", "M400", "M104 S0",
                                   "M140 S0", "M106 S0",
                                   "_KILN_MOTION_RESET", "_PARK_END"])
        # The retract still runs: the nozzle is hot right after M104 S0
        self.assertIn("G1 E-2 F1800", out)
        self.assertLess(out.index("_PARK_END"), out.index("M84 X Y E"))


class CentreRise(unittest.TestCase):
    """_CHECK_Z_APPLY stops the start when the bed centre is more than
    max_rise (0.5 mm) above the saved one and the drift isn't applied
    (goldfinv on rc5: a mesh saved 1.45 mm low after a Z slip in the
    wizard's scrub, the test patch went into the bed). Probe z_offset
    -0.25 and saved centre -3.885 as in that log."""
    SAVED = -3.885

    def apply(self, probe_z, local=None):
        st = printer_state()
        st["configfile"]["settings"]["probe"]["z_offset"] = -0.25
        st["probe"]["last_probe_position"]["z"] = probe_z
        st["save_variables"]["variables"]["ad5x_center_z"] = self.SAVED
        out = render(AD5X, "_CHECK_Z_APPLY", {}, st, local)
        return [line.strip() for line in out.splitlines() if line.strip()]

    def test_mesh_too_low_stops(self):
        with self.assertRaises(ActionError) as e:
            self.apply(-2.186)
        msg = str(e.exception)
        self.assertIn("bed centre is 1.45 mm above the saved mesh", msg)
        self.assertIn("BED_MESH_CALIBRATE", msg)

    def test_far_above_window_stops(self):
        # Above the 2.0 window: stock skips the offset; still into the bed
        for apply_drift in (0, 1):
            with self.assertRaises(ActionError):
                self.apply(-1.0, {"_CHECK_Z_APPLY":
                                  {"apply_drift": apply_drift}})

    def test_normal_drift_prints(self):
        for diff in (0.1, -0.3, 0.45):
            out = self.apply(self.SAVED + 0.25 + diff)
            self.assertIn("BED_MESH_PROFILE LOAD=default", out)
            self.assertIn('RESPOND MSG="Z before print: stock, centre '
                          '%+.3f mm, not applied (as stock)"' % diff, out)
            self.assertIn("_APPLY_Z_OFFSET DRIFT=0", out)

    def test_bed_lower_than_mesh_prints(self):
        # Outside the window below: prints high, reported as before
        out = self.apply(self.SAVED + 0.25 - 1.0)
        self.assertTrue(any("centre moved" in line for line in out), out)
        self.assertIn("_APPLY_Z_OFFSET DRIFT=0", out)

    def test_applied_drift_prints(self):
        # apply_drift 1 inside the window: the offset follows the bed
        out = self.apply(-2.186, {"_CHECK_Z_APPLY": {"apply_drift": 1}})
        self.assertTrue(any(line.startswith("_APPLY_Z_OFFSET DRIFT=1.44")
                            for line in out), out)

    def test_max_rise_from_local_cfg(self):
        self.apply(-2.186, {"_CHECK_Z_APPLY": {"max_rise": 2.0}})


def macro_vars(path, name, local=None):
    """A macro's variables as Klipper's printer["gcode_macro NAME"] has
    them (local.cfg's on top)."""
    sec = load_section(path, "gcode_macro " + name)
    out = {k[9:]: ast.literal_eval(v) for k, v in sec.items()
           if k.startswith("variable_")}
    out.update((local or {}).get(name, {}))
    return out


def z_lines(out):
    """The "Z before print:" console lines of a start."""
    return [l for l in out if l.startswith("RESPOND")
            and "Z before print:" in l]


class ZMode(unittest.TestCase):
    """KILN_Z_MODE (issue #111): what PRINT_START does about Z before each
    print, saved as kiln_z_mode. mesh (default): a mesh of the print area;
    auto: centre probe, the drift from the saved mesh added to the Z offset
    when within auto_max (0.30 mm), else a mesh of the print area; stock:
    the centre check, drift shown, not applied; none (asked on Discord):
    no tare, probe or mesh, the saved default mesh and Z offset. LEVEL= in
    a file wins for that print. No mode saved: mesh_every_print /
    apply_drift as before. Probe z_offset -0.25 and saved centre -3.885
    as in CentreRise."""
    SAVED = -3.885
    SLUG = {"BED": "55", "EXTRUDER": "220", "TOOL": "0"}

    def state(self, mode=None, diff=0.042, centre=True, profiles=("default",),
              **kw):
        kw.setdefault("channel", 1)
        st = printer_state(**kw)
        st["configfile"]["settings"]["probe"]["z_offset"] = -0.25
        sv = st["save_variables"]["variables"]
        if centre:
            sv["ad5x_center_z"] = self.SAVED
        else:
            del sv["ad5x_center_z"]
        if mode is not None:
            sv["kiln_z_mode"] = mode
        # The toolhead Z where the probe triggered: saved + diff
        st["probe"]["last_probe_position"]["z"] = self.SAVED + 0.25 + diff
        st["bed_mesh"]["profiles"] = {p: {} for p in profiles}
        return st

    def start(self, params=None, local=None, defs=None, line=None, **kw):
        sim = Sim(self.state(**kw), defs=defs, local=local)
        if line is not None:
            sim.line(line)
        else:
            sim.call(USER, "PRINT_START",
                     dict(self.SLUG) if params is None else params)
        return sim

    def one_line(self, sim):
        lines = z_lines(sim.out)
        self.assertEqual(len(lines), 1, lines)
        return lines[0]

    def drift(self, sim):
        return sim.printer["gcode_macro _CHECK_Z_APPLY"]["drift"]

    def applied(self, sim):
        return [l for l in sim.out if l.startswith("_APPLY_Z_OFFSET")]

    def assert_meshed_instead(self, sim):
        # The print area meshed in the centre probe's place, noted for the
        # print (a slicer mesh after it is skipped), no drift, the saved
        # offset only, the default mesh not loaded
        self.assertEqual(sim.meshes, 1)
        self.assertEqual(sim.out.count("PROBE"), 1)
        probe = sim.out.index("PROBE")
        self.assertIn("BED_MESH_CALIBRATE ADAPTIVE=1", sim.out[probe:])
        self.assertNotIn("BED_MESH_PROFILE LOAD=default", sim.out)
        self.assertGreaterEqual(
            sim.printer["gcode_macro _KILN_START_DONE"]["mesh"], 0.)
        self.assertEqual(self.drift(sim), 0)
        self.assertEqual(self.applied(sim), ["_APPLY_Z_OFFSET"])
        self.assertEqual(sim.msgs.count("Checking Z"), 1)
        self.assertEqual(sim.msgs.count("Bed mesh: print area"), 1)
        Steps.check(self, sim.msgs, sim.msgs)

    # The four modes

    def test_default_is_mesh(self):
        for mode in (None, "mesh", "MESH"):
            with self.subTest(mode=mode):
                sim = self.start(mode=mode)
                self.assertEqual(sim.meshes, 1)
                self.assertNotIn("PROBE", sim.out)
                self.assertEqual(self.one_line(sim), 'RESPOND MSG="Z before '
                                 'print: mesh of the print area"')
                self.assertEqual(self.applied(sim), ["_APPLY_Z_OFFSET"])

    def test_mesh_whole_bed(self):
        sim = self.start(local={"PRINT_START": {"adaptive_mesh": 0}})
        self.assertEqual(self.one_line(sim), 'RESPOND MSG="Z before print: '
                         'mesh of the whole bed"')
        self.assertIn("BED_MESH_CALIBRATE", sim.out)

    def test_auto_applies_the_drift(self):
        sim = self.start(mode="auto", diff=0.042)
        self.assertEqual(sim.meshes, 0)
        self.assertEqual(sim.out.count("PROBE"), 1)
        probe = sim.out.index("PROBE")
        self.assertEqual(sim.out[probe - 1], "WEIGHT_TARE")
        self.assertEqual(sim.out[probe - 2], "G1 X107.5 Y107.5 F30000")
        # after the brush, at standby
        self.assertLess(sim.out.index("_NOZZLE_BRUSH"), probe)
        self.assertEqual(NewStart.target_at(self, sim, probe), 140.)
        self.assertEqual(sim.out[probe + 1], "_CHECK_Z_APPLY MODE=auto")
        self.assertEqual(self.one_line(sim), 'RESPOND MSG="Z before print: '
                         'auto, centre +0.042 mm applied"')
        self.assertIn("BED_MESH_PROFILE LOAD=default", sim.out)
        self.assertAlmostEqual(self.drift(sim), 0.042, places=6)
        (apply,) = self.applied(sim)
        self.assertAlmostEqual(float(apply.split("DRIFT=")[1]), 0.042,
                               places=6)
        self.assertEqual(sim.msgs.count("Checking Z"), 1)
        self.assertNotIn("Bed mesh: print area", sim.msgs)

    def test_auto_limit_edges(self):
        for diff, shown in ((0.30, "+0.300"), (-0.30, "-0.300"),
                            (0.3004, "+0.300"), (0.0, "0.000"),
                            (-0.0002, "0.000")):
            with self.subTest(diff=diff):
                sim = self.start(mode="auto", diff=diff)
                self.assertEqual(sim.meshes, 0)
                self.assertEqual(self.one_line(sim), 'RESPOND MSG="Z before '
                                 'print: auto, centre %s mm applied"' % shown)
                self.assertAlmostEqual(self.drift(sim), diff, places=6)
        for diff, shown in ((0.31, "+0.310"), (-0.31, "-0.310"),
                            (0.301, "+0.301"), (-0.3006, "-0.301"),
                            (0.41, "+0.410")):
            with self.subTest(diff=diff):
                sim = self.start(mode="auto", diff=diff)
                self.assertEqual(self.one_line(sim), 'RESPOND MSG="Z before '
                                 'print: auto, centre %s mm is more than 0.30 '
                                 'mm off the saved mesh, meshing the print '
                                 'area instead"' % shown)
                self.assert_meshed_instead(sim)

    def test_auto_max_from_local_cfg(self):
        local = {"_CHECK_Z_APPLY": {"auto_max": 0.5}}
        sim = self.start(mode="auto", diff=0.41, local=local)
        self.assertEqual(sim.meshes, 0)
        self.assertAlmostEqual(self.drift(sim), 0.41, places=6)
        sim = self.start(mode="auto", diff=0.51, local=local)
        self.assertIn("more than 0.50 mm", self.one_line(sim))
        self.assert_meshed_instead(sim)

    def test_auto_big_rise_meshes_not_stops(self):
        # The rc5 case (mesh saved 1.45 mm low): stock stops, auto meshes
        sim = self.start(mode="auto", diff=1.449)
        self.assertIn("centre +1.449 mm is more than 0.30", self.one_line(sim))
        self.assert_meshed_instead(sim)
        with self.assertRaises(ActionError) as e:
            self.start(mode="stock", diff=1.449)
        self.assertIn("bed centre is 1.45 mm above the saved mesh",
                      str(e.exception))

    def test_auto_without_saved_centre_meshes(self):
        # A default mesh without a centre saved with it (another
        # BED_MESH_CALIBRATE, or [save_variables] reading another file:
        # the Discord report)
        sim = self.start(mode="auto", centre=False)
        self.assertEqual(self.one_line(sim), 'RESPOND MSG="Z before print: '
                         'auto, no bed centre is saved with the default bed '
                         'mesh, meshing the print area instead. A full '
                         'BED_MESH_CALIBRATE (the whole bed) saves one"')
        self.assert_meshed_instead(sim)
        # Neither: no full mesh yet
        sim = self.start(mode="auto", centre=False, profiles=())
        self.assertEqual(self.one_line(sim), 'RESPOND MSG="Z before print: '
                         'auto, no full bed mesh saved yet (no default mesh, '
                         'no bed centre), meshing the print area instead. A '
                         'full BED_MESH_CALIBRATE (the whole bed) saves '
                         'both"')
        self.assert_meshed_instead(sim)
        # No default mesh (a centre left from before): the same
        sim = self.start(mode="auto", profiles=())
        self.assertIn("no saved default bed mesh, meshing the print area",
                      self.one_line(sim))
        self.assert_meshed_instead(sim)
        # stock still stops there, as before, worded for each case
        with self.assertRaises(ActionError) as e:
            self.start(mode="stock", centre=False)
        self.assertEqual(str(e.exception), "_CHECK_Z: no bed centre is saved "
                         "with the default bed mesh, and this Z check needs "
                         "one: run a full BED_MESH_CALIBRATE (the whole bed) "
                         "once, then print")
        with self.assertRaises(ActionError) as e:
            self.start(mode="stock", centre=False, profiles=())
        self.assertEqual(str(e.exception), "_CHECK_Z: no full bed mesh saved "
                         "yet (no default mesh, no bed centre): run a full "
                         "BED_MESH_CALIBRATE (the whole bed), then print")

    def test_auto_fallback_skips_slicer_mesh(self):
        sim = self.start(mode="auto", diff=0.5)
        sim.line("BED_MESH_CALIBRATE ADAPTIVE=1")
        self.assertEqual(sim.meshes, 1)
        self.assertEqual([c for c, _ in sim.skipped], ["BED_MESH_CALIBRATE"])
        # applied: no mesh of Kiln's, the slicer's runs
        sim = self.start(mode="auto", diff=0.1)
        sim.line("BED_MESH_CALIBRATE ADAPTIVE=1")
        self.assertEqual((sim.meshes, sim.skipped), (1, []))

    def test_stock_shows_not_applies(self):
        sim = self.start(mode="stock", diff=0.1)
        self.assertEqual(sim.meshes, 0)
        self.assertEqual(sim.out[sim.out.index("PROBE") + 1],
                         "_CHECK_Z_APPLY MODE=stock")
        self.assertEqual(self.one_line(sim), 'RESPOND MSG="Z before print: '
                         'stock, centre +0.100 mm, not applied (as stock)"')
        self.assertEqual(self.drift(sim), 0)
        self.assertEqual(self.applied(sim), ["_APPLY_Z_OFFSET DRIFT=0"])
        # far below: shown as an error line, still not applied
        sim = self.start(mode="stock", diff=-0.8)
        self.assertTrue(self.one_line(sim).startswith(
            'RESPOND TYPE=error MSG="Z before print: stock, centre moved '
            '-0.800 mm since the mesh, not applied.'))

    def test_saved_mode_ignores_old_variables(self):
        old = {"PRINT_START": {"mesh_every_print": 0},
               "_CHECK_Z_APPLY": {"apply_drift": 1}}
        sim = self.start(mode="stock", diff=0.1, local=old)
        self.assertIn("not applied (as stock)", self.one_line(sim))
        self.assertEqual(self.drift(sim), 0)
        sim = self.start(mode="mesh", local=old)
        self.assertEqual(sim.meshes, 1)
        sim = self.start(mode="none", local=old)
        self.assertEqual((sim.meshes, sim.out.count("PROBE")), (0, 0))

    # Mode none

    NONE_LINE = ('RESPOND MSG="Z before print: none, the saved default bed '
                 'mesh and Z offset, nothing probed"')
    NONE_ERROR = ("PRINT_START: Z mode none prints on the saved default bed "
                  "mesh, and none is saved. Run a full BED_MESH_CALIBRATE "
                  "(the whole bed) once, or choose another mode "
                  "(KILN_Z_MODE MODE=mesh), then print")

    def test_none_probes_nothing(self):
        for mode, kw in (("none", {}), ("NONE", {}),
                         # no saved centre needed: nothing compares with it
                         ("none", {"centre": False}),
                         # a first-colour change before it
                         ("none", {"channel": 3})):
            with self.subTest(mode=mode, **kw):
                sim = self.start(mode=mode, **kw)
                self.assertEqual(sim.meshes, 0)
                for cmd in ("PROBE", "WEIGHT_TARE", "BED_MESH_CALIBRATE",
                            "_CHECK_Z_APPLY"):
                    self.assertFalse(any(l.split()[0] == cmd
                                         for l in sim.out), cmd)
                self.assertEqual(self.one_line(sim), self.NONE_LINE)
                load = sim.out.index("BED_MESH_PROFILE LOAD=default")
                self.assertEqual(sim.out.count(
                    "BED_MESH_PROFILE LOAD=default"), 1)
                # The mesh loaded and the saved offset set (no drift)
                # before the prime line, after the brush
                self.assertEqual(self.applied(sim), ["_APPLY_Z_OFFSET"])
                self.assertLess(load, sim.out.index("_APPLY_Z_OFFSET"))
                self.assertLess(sim.out.index("_NOZZLE_BRUSH"), load)
                self.assertLess(load, sim.out.index("_PRIME_LINE"))
                self.assertEqual(self.drift(sim), 0)
                # Not noted as meshed: no mesh of Kiln's in this print
                self.assertEqual(
                    sim.printer["gcode_macro _KILN_START_DONE"]["mesh"], -1.)
                self.assertNotIn("Checking Z", sim.msgs)
                self.assertFalse(any(m.startswith("Bed mesh")
                                     for m in sim.msgs))
                Steps.check(self, sim.msgs, sim.msgs)

    def test_none_no_wait_for_standby(self):
        # Nothing probes: no wait for 140 between the soak and the Z step,
        # the nozzle heats to print temperature next
        sim = self.start(mode="none", channel=3)
        z = next(i for i, l in enumerate(sim.out)
                 if l.startswith("_PRINT_START_MESH"))
        self.assertEqual(sim.out[z], "_PRINT_START_MESH MESH=0 ADAPTIVE=1 "
                         "MODE=none")
        soak = sim.out.index("BED_SOAK_WAIT")
        self.assertFalse(any(l.startswith("_PRINT_START_WAIT HEATER=extruder")
                             for l in sim.out[soak:z]), sim.out[soak:z])
        # mode stock still waits there
        sim = self.start(mode="stock", channel=3)
        z = next(i for i, l in enumerate(sim.out)
                 if l.startswith("_PRINT_START_MESH"))
        soak = sim.out.index("BED_SOAK_WAIT")
        self.assertIn("_PRINT_START_WAIT HEATER=extruder", sim.out[soak:z])

    def test_none_without_default_mesh_stops_first(self):
        # No default mesh: stop before anything heats or moves
        for profiles in ((), ("plate2",)):
            with self.subTest(profiles=profiles):
                sim = Sim(self.state(mode="none", profiles=profiles))
                with self.assertRaises(ActionError) as e:
                    sim.call(USER, "PRINT_START", dict(self.SLUG))
                self.assertEqual(str(e.exception), self.NONE_ERROR)
                self.assertEqual(sim.out, [])
                self.assertEqual(sim.moves, [])
                self.assertEqual(sim.temps, [])
        # The file's LEVEL=1 meshes: no saved mesh needed
        sim = self.start(dict(self.SLUG, LEVEL="1"), mode="none", profiles=())
        self.assertEqual(sim.meshes, 1)
        # _PRINT_START_MESH checks again (a profile removed meanwhile)
        st = self.state(mode="none", profiles=())
        with self.assertRaises(ActionError) as e:
            render(USER, "_PRINT_START_MESH",
                   {"MESH": "0", "ADAPTIVE": "1", "MODE": "none"}, st)
        self.assertEqual(str(e.exception), self.NONE_ERROR)

    def test_none_soak_by_time(self):
        probe = {"PRINT_START": {"soak_mode": "probe"}}
        sim = self.start(mode="none", local=probe)
        (soak,) = [l for l in sim.out if l.startswith("BED_SOAK_START")]
        self.assertIn(" MODE=time ", soak)
        self.assertIn('RESPOND MSG="Z mode none: bed soak by time, not by '
                      'probing (soak_mode probe)"', sim.out)
        # Other modes keep soak_mode probe
        sim = self.start(mode="mesh", local=probe)
        (soak,) = [l for l in sim.out if l.startswith("BED_SOAK_START")]
        self.assertIn(" MODE=probe ", soak)
        self.assertFalse(any("Z mode none" in l for l in sim.out))
        # soak_mode time: no line
        sim = self.start(mode="none")
        self.assertFalse(any("Z mode none" in l for l in sim.out))

    def test_none_slicer_mesh_runs(self):
        # No mesh of Kiln's in this print: a slicer's BED_MESH_CALIBRATE
        # after PRINT_START is not skipped (take it out of the start G-code
        # for no mesh at all)
        sim = self.start(mode="none")
        sim.line("BED_MESH_CALIBRATE ADAPTIVE=1")
        self.assertEqual((sim.meshes, sim.skipped), (1, []))

    # LEVEL= in the file

    def test_level_1_meshes_in_every_mode(self):
        for mode, note in (("auto", " (LEVEL=1 from the file)"),
                           ("stock", " (LEVEL=1 from the file)"),
                           ("none", " (LEVEL=1 from the file)"),
                           ("mesh", ""), (None, "")):
            with self.subTest(mode=mode):
                sim = self.start(dict(self.SLUG, LEVEL="1"), mode=mode)
                self.assertEqual(sim.meshes, 1)
                self.assertNotIn("PROBE", sim.out)
                self.assertEqual(self.one_line(sim), 'RESPOND MSG="Z before '
                                 'print: mesh of the print area%s"' % note)
        sim = self.start(dict(self.SLUG, LEVEL="1", ADAPTIVE="0"),
                         mode="auto")
        self.assertEqual(self.one_line(sim), 'RESPOND MSG="Z before print: '
                         'mesh of the whole bed (LEVEL=1 from the file)"')

    def test_level_0_runs_the_non_mesh_behaviour(self):
        lvl0 = dict(self.SLUG, LEVEL="0")
        # auto: auto (no note, it is the mode's own)
        sim = self.start(lvl0, mode="auto", diff=0.2)
        self.assertEqual(self.one_line(sim), 'RESPOND MSG="Z before print: '
                         'auto, centre +0.200 mm applied"')
        sim = self.start(lvl0, mode="auto", diff=0.4)
        self.assert_meshed_instead(sim)
        # stock: stock
        sim = self.start(lvl0, mode="stock", diff=0.2)
        self.assertIn("stock, centre +0.200 mm, not applied",
                      self.one_line(sim))
        # mesh: today's meaning, the stock centre check, said why
        sim = self.start(lvl0, mode="mesh", diff=0.2)
        self.assertEqual(sim.meshes, 0)
        self.assertEqual(sim.out[sim.out.index("PROBE") + 1],
                         "_CHECK_Z_APPLY MODE=stock FILE=1")
        self.assertEqual(self.one_line(sim), 'RESPOND MSG="Z before print: '
                         'stock (LEVEL=0 from the file), centre +0.200 mm, '
                         'not applied (as stock)"')
        # none: the stock centre check too (the file asked for a check),
        # said why, the default mesh loaded by it
        sim = self.start(lvl0, mode="none", diff=0.2)
        self.assertEqual(sim.meshes, 0)
        self.assertEqual(sim.out.count("PROBE"), 1)
        self.assertEqual(sim.out[sim.out.index("PROBE") + 1],
                         "_CHECK_Z_APPLY MODE=stock FILE=1")
        self.assertEqual(self.one_line(sim), 'RESPOND MSG="Z before print: '
                         'stock (LEVEL=0 from the file), centre +0.200 mm, '
                         'not applied (as stock)"')
        # and stops as stock does: a centre far above the saved mesh
        with self.assertRaises(ActionError):
            self.start(lvl0, mode="none", diff=1.0)

    # No mode saved: the variables from before

    def test_legacy_variables(self):
        cases = (
            # (local.cfg, LEVEL, meshes, the line)
            ({}, None, 1, "mesh of the print area"),
            ({"PRINT_START": {"mesh_every_print": 0}}, None, 0,
             "stock, centre +0.200 mm, not applied (as stock)"),
            ({"PRINT_START": {"mesh_every_print": 0},
              "_CHECK_Z_APPLY": {"apply_drift": 1}}, None, 0,
             "stock with apply_drift: 1, centre +0.200 mm applied"),
            ({"_CHECK_Z_APPLY": {"apply_drift": 1}}, "0", 0,
             "stock with apply_drift: 1 (LEVEL=0 from the file), centre "
             "+0.200 mm applied"),
            ({"PRINT_START": {"mesh_every_print": 0}}, "1", 1,
             "mesh of the print area (LEVEL=1 from the file)"),
        )
        for local, level, meshes, line in cases:
            with self.subTest(local=local, level=level):
                params = dict(self.SLUG)
                if level is not None:
                    params["LEVEL"] = level
                sim = self.start(params, local=local, diff=0.2)
                self.assertEqual(sim.meshes, meshes)
                self.assertEqual(self.one_line(sim),
                                 'RESPOND MSG="Z before print: %s"' % line)
                if meshes == 0:
                    # MODE left out: _CHECK_Z_APPLY's own apply_drift
                    probe = sim.out.index("PROBE")
                    self.assertNotIn("MODE=", sim.out[probe + 1])
                applied = "applied" in line and "not applied" not in line
                self.assertAlmostEqual(self.drift(sim),
                                       0.2 if applied else 0, places=6)
        # A value that isn't a mode: as if none were saved
        sim = self.start(mode="fast")
        self.assertEqual(sim.meshes, 1)
        sim = self.start(mode="fast",
                         local={"PRINT_START": {"mesh_every_print": 0}})
        self.assertEqual(sim.meshes, 0)

    def test_factory_start_unchanged(self):
        # The factory PRINT_START (stock): the stock check whatever the
        # mode, MODE left out
        for mode in (None, "auto", "mesh"):
            with self.subTest(mode=mode):
                sim = Sim(self.state(mode=mode, diff=0.1),
                          defs={"PRINT_START": AD5X})
                sim.call(AD5X, "PRINT_START", dict(BASE))
                self.assertEqual(sim.meshes, 0)
                self.assertIn("_CHECK_Z_APPLY", sim.out)
                self.assertEqual(self.one_line(sim), 'RESPOND MSG="Z before '
                                 'print: stock, centre +0.100 mm, not '
                                 'applied (as stock)"')

    def test_zmod_start_print(self):
        defs = {"START_PRINT": ZMOD}
        base = "START_PRINT EXTRUDER_TEMP=220 BED_TEMP=55 TOOL=0"
        sim = self.start(defs=defs, line=base, mode="auto", diff=0.1)
        self.assertEqual(sim.meshes, 0)
        self.assertIn("auto, centre +0.100 mm applied", self.one_line(sim))
        sim = self.start(defs=defs, line=base + " FORCE_KAMP=1", mode="auto")
        self.assertIn("BED_MESH_CALIBRATE ADAPTIVE=1", sim.out)
        self.assertIn("mesh of the print area (LEVEL=1 from the file)",
                      self.one_line(sim))
        sim = self.start(defs=defs, line=base + " FORCE_LEVELING=1",
                         mode="stock")
        self.assertIn("BED_MESH_CALIBRATE", sim.out)
        self.assertNotIn("BED_MESH_CALIBRATE ADAPTIVE=1", sim.out)
        self.assertIn("mesh of the whole bed (LEVEL=1 from the file)",
                      self.one_line(sim))
        sim = self.start(defs=defs, line=base, mode="mesh")
        self.assertEqual(sim.meshes, 1)

    def test_zmod_start_print_mesh_test_param(self):
        # zMod's START_PRINT doesn't read MESH_TEST= / PRINT_LEVELING=: a
        # line each, the saved mode runs, nothing is saved
        defs = {"START_PRINT": ZMOD}
        base = "START_PRINT EXTRUDER_TEMP=220 BED_TEMP=55 TOOL=0"
        sim = self.start(defs=defs, mode="stock", diff=0.1,
                         line=base + " MESH_TEST=3 PRINT_LEVELING=1")
        self.assertEqual(sim.meshes, 0)
        self.assertIn("stock, centre +0.100 mm, not applied",
                      self.one_line(sim))
        self.assertFalse(any(l.startswith("SAVE_VARIABLE VARIABLE=kiln_z_mode")
                             for l in sim.out))
        said = [l for l in sim.out if l.startswith('RESPOND MSG="START_PRINT: ')]
        self.assertEqual(said, [
            'RESPOND MSG="START_PRINT: %s ignored (zMod\'s START_PRINT '
            'doesn\'t read it either), the saved Z mode is used: '
            'SAVE_ZMOD_DATA %s= or KILN_Z_MODE sets it"' % (kv, kv.split("=")[0])
            for kv in ("MESH_TEST=3", "PRINT_LEVELING=1")])
        sim = self.start(defs=defs, line=base, mode="auto", diff=0.1)
        self.assertFalse(any(l.startswith('RESPOND MSG="START_PRINT: ')
                             for l in sim.out))

    def test_one_z_line_on_every_path(self):
        for mode in (None, "mesh", "auto", "stock", "none"):
            for level in (None, "0", "1"):
                for diff in (0.05, 0.4, -0.7):
                    params = dict(self.SLUG)
                    if level is not None:
                        params["LEVEL"] = level
                    with self.subTest(mode=mode, level=level, diff=diff):
                        sim = self.start(params, mode=mode, diff=diff)
                        self.one_line(sim)
                        Steps.check(self, sim.msgs, sim.msgs)

    def test_no_semicolons_in_lines(self):
        # Klipper cuts a G-code line at ';' (RESPOND would lose the rest)
        for name in ("_CHECK_Z_APPLY", "_KILN_Z_MODE_SYNC", "KILN_Z_MODE"):
            gcode = load_section(AD5X, "gcode_macro " + name)["gcode"]
            for line in gcode.splitlines():
                if "RESPOND" in line:
                    self.assertNotIn(";", line, line)
                    self.assertNotIn("#", line, line)
        gcode = load_section(USER, "gcode_macro _PRINT_START_MESH")["gcode"]
        self.assertFalse(any(";" in l for l in gcode.splitlines()
                             if "RESPOND" in l))
        # zmod-compat's lines about the Z mode
        for name in ("SAVE_ZMOD_DATA", "START_PRINT"):
            gcode = load_section(ZMOD, "gcode_macro " + name)["gcode"]
            for line in gcode.splitlines():
                if "RESPOND" in line or "set why" in line:
                    self.assertNotIn(";", line, line)
                    self.assertNotIn("#", line, line)


def offset_lines(out):
    """The "Z offset for this print:" console lines of a start."""
    return [l for l in out if l.startswith("RESPOND")
            and "Z offset for this print:" in l]


class MeshTravel(unittest.TestCase):
    """BED_MESH_CALIBRATE's travel height: from the bed's height touched
    right before, never a fixed low one (the bed was found from Z -1.3 to
    -4.1 on one printer)."""
    # What the nozzle must keep over the touched bed centre (mm)
    LIMIT = 5.

    def sim(self, bed, cfg=None, probe=None, local=None, user=None,
            defs=None, **state):
        st = printer_state(**state)
        st["configfile"]["settings"]["bed_mesh"].update(
            {"horizontal_move_z": 5., "speed": 300.}, **(cfg or {}))
        st["configfile"]["settings"]["probe"] = dict(
            {"x_offset": 0., "y_offset": 0., "z_offset": -.25, "speed": 5.,
             "lift_speed": 5.}, **(probe or {}))
        st["configfile"]["config"] = {"probe": user or {}}
        st["gcode_macro BED_MESH_CALIBRATE"].update(local or {})
        sim = Sim(st, defs=defs)
        sim.bed = bed if bed is None or callable(bed) else (lambda x, y: bed)
        return sim

    def mesh(self, bed, line="BED_MESH_CALIBRATE", **kw):
        sim = self.sim(bed, **kw)
        sim.line(line)
        self.assertEqual(sim.meshes, 1, sim.out)
        params, pos = sim.mesh_calls[0]
        return sim, params, pos

    def test_travel_follows_the_bed(self):
        # As now, 1 mm and more higher, lower: always LIMIT over the bed,
        # less only where 5 as before is the most there is
        for bed in (-3.82, -2.82, -1.3, -0.5, 0., .5, -5., -8.):
            for line in ("BED_MESH_CALIBRATE", "BED_MESH_CALIBRATE "
                         "ADAPTIVE=1", "BED_MESH_CALIBRATE PROFILE=x"):
                with self.subTest(bed=bed, line=line):
                    sim, p, pos = self.mesh(bed, line)
                    z = float(p["HORIZONTAL_MOVE_Z"])
                    self.assertGreaterEqual(z - bed, min(self.LIMIT, 5. - bed)
                                            - 1e-3)
                    self.assertLessEqual(z, 5.)
                    # Klipper: not below the probe's z_offset
                    self.assertGreaterEqual(z, -.25)
                    # there already, at 10 mm/s: Klipper's own first Z move
                    # would run at the mesh's speed
                    self.assertAlmostEqual(pos["z"], z, places=2)
        self.assertAlmostEqual(float(self.mesh(-3.82)[1][
            "HORIZONTAL_MOVE_Z"]), 1.18)

    def test_tilted_bed(self):
        # 1 mm corner to corner: the highest corner keeps LIMIT - 0.5
        def bed(x, y):
            return -3.8 + (x + y - 215.) / 430.
        sim, p, pos = self.mesh(bed)
        self.assertGreaterEqual(float(p["HORIZONTAL_MOVE_Z"]) - bed(215, 215),
                                self.LIMIT - .5 - 1e-3)

    def test_no_travel_on_the_bed(self):
        # Every X/Y move of the macro itself, the start's way to the box
        # included, well over the bed
        for line in ("PRINT_START BED=55 EXTRUDER=220 TOOL=0",
                     "PRINT_START BED=55 EXTRUDER=220 TOOL=0 ADAPTIVE=0",
                     "PRINT_START BED=55 EXTRUDER=220 TOOL=0 LEVEL=1 "
                     "ADAPTIVE=0",
                     "START_PRINT EXTRUDER_TEMP=220 BED_TEMP=55 TOOL=0 "
                     "FORCE_LEVELING=1",
                     "BED_MESH_CALIBRATE"):
            for bed in (-3.8, 0.):
                with self.subTest(line=line, bed=bed):
                    sim = self.sim(bed, defs={"START_PRINT": ZMOD})
                    sim.printer["toolhead"]["position"].update(x=52.5, y=220.)
                    sim.line(line)
                    self.assertEqual(sim.meshes, 1)
                    end = next((i for i, x in enumerate(sim.out)
                                if x.startswith("_PRIME_LINE")), len(sim.out))
                    start = sim.out.index("WEIGHT_TARE")
                    seen = 0
                    for i, a, b, _f in sim.moves:
                        if start < i < end and a[:2] != b[:2]:
                            seen += 1
                            self.assertGreaterEqual(
                                min(a[2], b[2]) - bed, 4.9, sim.out[i])
                    self.assertGreater(seen, 0)

    def test_ends_at_the_old_height(self):
        for line in ("BED_MESH_CALIBRATE", "BED_MESH_CALIBRATE ADAPTIVE=1",
                     "BED_MESH_CALIBRATE PROFILE=x"):
            sim = self.mesh(-3.8, line)[0]
            self.assertAlmostEqual(sim.printer["toolhead"]["position"]["z"],
                                   5., places=3)
            self.assertFalse(sim.relative)

    def test_height_not_known(self):
        # PROBE gave nothing for this spot (another probe's PROBE, an old
        # result): 5 as before, said in the console
        sim, p, pos = self.mesh(None)
        self.assertEqual(float(p["HORIZONTAL_MOVE_Z"]), 5.)
        self.assertTrue(any("Bed height not known" in x for x in sim.out))
        # an old result at the same spot: the nozzle isn't where it fired
        sim = self.sim(None)
        sim.printer["probe"]["last_probe_position"] = {
            "x": 107.5, "y": 107.5, "z": -3.8}
        sim.line("BED_MESH_CALIBRATE")
        self.assertEqual(float(sim.mesh_calls[0][0]["HORIZONTAL_MOVE_Z"]), 5.)

    def test_as_klipper_does(self):
        # The caller's height or method, another probe, unhomed, switched
        # off: no touch, nothing set
        for kw in ({"line": "BED_MESH_CALIBRATE HORIZONTAL_MOVE_Z=8"},
                   {"line": "BED_MESH_CALIBRATE METHOD=manual"},
                   {"probe": {"z_offset": 1.5}}, {"probe": {"y_offset": 20.}},
                   {"local": {"travel_clearance": 0}}):
            with self.subTest(**kw):
                sim, p, pos = self.mesh(-3.8, **kw)
                self.assertNotIn("PROBE SAMPLES=1", sim.out)
                self.assertEqual(p.get("HORIZONTAL_MOVE_Z"),
                                 "8" if "HORIZONTAL" in kw.get("line", "")
                                 else None)
        sim = self.sim(-3.8)
        sim.printer["toolhead"]["homed_axes"] = "xy"
        sim.line("BED_MESH_CALIBRATE ADAPTIVE=1")
        self.assertNotIn("PROBE SAMPLES=1", sim.out)

    def test_owner_settings(self):
        def height(**kw):
            return float(self.mesh(-3.8, **kw)[1]["HORIZONTAL_MOVE_Z"])
        # a larger horizontal_move_z adds as much; a smaller one is the most
        self.assertAlmostEqual(height(cfg={"horizontal_move_z": 8.}), 4.2)
        self.assertAlmostEqual(height(cfg={"horizontal_move_z": 1.}), 1.)
        self.assertAlmostEqual(height(local={"travel_clearance": 7}), 3.2)
        # never closer than 3
        self.assertAlmostEqual(height(local={"travel_clearance": 1}), -.25)
        self.assertAlmostEqual(float(self.mesh(-1.3, local={
            "travel_clearance": 1})[1]["HORIZONTAL_MOVE_Z"]), 1.7)

    def test_lift_speed(self):
        def lift(**kw):
            return self.mesh(-3.8, **kw)[1].get("LIFT_SPEED")
        self.assertEqual(lift(), "10")
        self.assertEqual(lift(local={"lift_speed": 25}), "10")
        self.assertIsNone(lift(local={"lift_speed": 0}))
        self.assertIsNone(lift(user={"lift_speed": "5"}))
        self.assertEqual(lift(line="BED_MESH_CALIBRATE LIFT_SPEED=3"), "3")
        # Only the mesh: the bed centre compared with the Z check's is
        # probed as that one, and [probe] keeps its speeds
        sim = self.mesh(-3.8)[0]
        self.assertIn("PROBE", sim.out)
        sec = load_section(AD5X, "probe")
        self.assertNotIn("lift_speed", sec)
        self.assertEqual(sec["speed"], "5")

    def test_screen_takes_the_line_for_no_step(self):
        for x in self.mesh(-3.8)[0].out:
            if x.startswith("RESPOND MSG="):
                self.assertIsNone(phase_of(parse(x)[1]["MSG"]), x)


class MeshAndCentre(unittest.TestCase):
    """The saved default mesh and the saved bed centre belong together: a
    print's mesh without object labels touches neither, in every
    KILN_Z_MODE and from zMod's files, and a full mesh that was never
    saved gives both back at the next Klipper start."""
    SAVED = ZMode.SAVED
    M0 = {"points": ((0.1, 0.2), (0.3, 0.4))}       # the mesh in printer.cfg
    PART = [{"name": "PART", "polygon": [[90, 90], [110, 90], [110, 110]]}]

    def sim(self, mode=None, diff=0.042, objects=(), **kw):
        st = ZMode.state(self, mode=mode, diff=diff)
        st["bed_mesh"]["profiles"] = {"default": self.M0}
        st["exclude_object"]["objects"] = list(objects)
        return Sim(st, **kw)

    def pair(self, sim):
        p = sim.printer
        return (p["bed_mesh"]["profiles"].get("default"),
                p["save_variables"]["variables"].get("ad5x_center_z"),
                p["configfile"]["save_config_pending_items"])

    def restart(self, sim):
        """Klipper restarts without SAVE_CONFIG: printer.cfg's mesh, the
        saved variables as they are"""
        p = sim.printer
        p["bed_mesh"]["profiles"] = {"default": self.M0}
        p["configfile"]["save_config_pending_items"] = {}
        sim.line("_CENTER_Z_RESTORE")

    def test_print_mesh_keeps_the_pair(self):
        slug = "PRINT_START BED=55 EXTRUDER=220 TOOL=0"
        cases = [(mode, diff, slug, meshes) for mode, diff, meshes in (
            (None, .042, 1), ("mesh", .042, 1), ("auto", .042, 0),
            ("auto", .41, 1), ("stock", .042, 0), ("none", .042, 0))]
        zmod = "START_PRINT EXTRUDER_TEMP=220 BED_TEMP=55 TOOL=0"
        cases += [(mode, .042, zmod + kamp, meshes) for mode, kamp, meshes in (
            (None, "", 1), (None, " FORCE_KAMP=1", 1),
            ("stock", " FORCE_KAMP=1", 1), ("auto", " FORCE_KAMP=1", 1),
            ("none", " FORCE_KAMP=1", 1))]
        for objects in ((), self.PART):
            for mode, diff, line, meshes in cases:
                with self.subTest(mode=mode, diff=diff, line=line,
                                  labels=bool(objects)):
                    sim = self.sim(mode, diff, objects,
                                   defs={"START_PRINT": ZMOD})
                    sim.line(line)
                    self.assertEqual(sim.meshes, meshes)
                    self.assertEqual(self.pair(sim),
                                     (self.M0, self.SAVED, {}))
                    # The bed's stand-in is gone, a part's object stays
                    self.assertEqual(
                        sim.printer["exclude_object"]["objects"],
                        list(objects))
                    self.assertEqual(
                        sum("No object labels" in x for x in sim.out),
                        meshes if not objects else 0)

    def test_next_print_measures_against_the_pair(self):
        # A print without labels in mode mesh, then auto and stock: the
        # drift is from the saved mesh, which is the one loaded
        for mode in ("auto", "stock"):
            sim = self.sim("mesh")
            sim.line("PRINT_START BED=55 EXTRUDER=220 TOOL=0")
            sim.printer["save_variables"]["variables"]["kiln_z_mode"] = mode
            sim.out[:] = []
            sim.line("PRINT_START BED=55 EXTRUDER=220 TOOL=0")
            self.assertIn("BED_MESH_PROFILE LOAD=default", sim.out)
            self.assertTrue(any("centre +0.042 mm" in x for x in sim.out))
            self.assertEqual(self.pair(sim), (self.M0, self.SAVED, {}))

    def test_whole_bed_stands_in(self):
        sim = self.sim()
        sim.line("BED_MESH_CALIBRATE ADAPTIVE=1")
        i = sim.out.index("WEIGHT_TARE") + 1
        self.assertEqual(sim.out[i - 3:i], [
            "EXCLUDE_OBJECT_DEFINE RESET=1",
            "EXCLUDE_OBJECT_DEFINE NAME=_KILN_WHOLE_BED POLYGON="
            "[[0.0,0.0],[215.0,0.0],[215.0,215.0],[0.0,215.0]]",
            "WEIGHT_TARE"])
        i = next(n for n, x in enumerate(sim.out)
                 if x.startswith("_BED_MESH_CALIBRATE_BASE "))
        self.assertEqual(sim.out[i + 1:], ["EXCLUDE_OBJECT_DEFINE RESET=1",
                                           "_KILN_MESH_Z Z=5.0"])

    def test_stand_in_left_by_a_failed_mesh(self):
        sim = self.sim(objects=[{"name": "_KILN_WHOLE_BED", "polygon": []}])
        sim.line("BED_MESH_CALIBRATE ADAPTIVE=1")
        self.assertEqual(sim.printer["exclude_object"]["objects"], [])
        self.assertEqual(self.pair(sim), (self.M0, self.SAVED, {}))

    def test_named_profile_as_klipper(self):
        sim = self.sim()
        sim.line("BED_MESH_CALIBRATE ADAPTIVE=1 PROFILE=plate2")
        self.assertIn("plate2", sim.printer["bed_mesh"]["profiles"])
        self.assertEqual(self.pair(sim)[:2], (self.M0, self.SAVED))
        self.assertFalse(any("EXCLUDE_OBJECT" in x for x in sim.out))

    FULL = ("BED_MESH_CALIBRATE", "BED_MESH_CALIBRATE PROFILE=default",
            "PRINT_START BED=55 EXTRUDER=220 TOOL=0 LEVEL=1 ADAPTIVE=0",
            "START_PRINT EXTRUDER_TEMP=220 BED_TEMP=55 TOOL=0 "
            "FORCE_LEVELING=1")

    def full(self, line, times=1):
        sim = self.sim("auto", defs={"START_PRINT": ZMOD})
        for _ in range(times):
            sim.line(line)
        mesh, centre, pending = self.pair(sim)
        self.assertNotEqual(mesh, self.M0)
        self.assertAlmostEqual(centre, self.SAVED + .042)
        self.assertIn("bed_mesh default", pending)
        return sim

    def test_full_mesh_updates_both(self):
        for line in self.FULL:
            with self.subTest(line=line):
                self.full(line)

    def test_unsaved_full_mesh_gives_both_back(self):
        for line in self.FULL:
            for times in (1, 2):
                with self.subTest(line=line, times=times):
                    sim = self.full(line, times)
                    self.restart(sim)
                    self.assertEqual(self.pair(sim),
                                     (self.M0, self.SAVED, {}))
                    n = len(sim.out)
                    sim.line("_CENTER_Z_RESTORE")   # nothing more to do
                    self.assertEqual(len(sim.out), n + 1)

    def test_saved_full_mesh_keeps_both(self):
        sim = self.full("BED_MESH_CALIBRATE")
        new = self.pair(sim)[:2]
        # SAVE_CONFIG: printer.cfg has the new mesh
        sim.printer["configfile"]["save_config_pending_items"] = {}
        sim.line("_CENTER_Z_RESTORE")
        self.assertEqual(self.pair(sim)[:2], new)

    def test_restore_waits_for_a_mesh_in_session(self):
        sim = self.full("BED_MESH_CALIBRATE")
        before = self.pair(sim)
        sim.line("_CENTER_Z_RESTORE")
        self.assertEqual(self.pair(sim), before)

    def test_mesh_without_a_centre(self):
        # A default mesh saved without one (KAMP's macro): none after too
        sim = self.sim()
        sim.printer["save_variables"]["variables"]["ad5x_center_z"] = None
        sim.line("BED_MESH_CALIBRATE")
        self.restart(sim)
        self.assertEqual(self.pair(sim), (self.M0, None, {}))

    def test_nothing_kept_nothing_done(self):
        sim = self.sim()
        sim.line("_CENTER_Z_RESTORE")
        self.assertEqual(sim.out, ["_CENTER_Z_RESTORE"])
        sim.printer["bed_mesh"]["profiles"] = {}
        sim.line("BED_MESH_CALIBRATE")
        self.assertNotIn("ad5x_center_kept",
                         sim.printer["save_variables"]["variables"])


class ZOffsetLine(unittest.TestCase):
    """Every print start says the Z offset the print uses, once, after its
    "Z before print:" line (_APPLY_Z_OFFSET; the Discord report: nothing
    said which offset the print-area mesh used): the saved offset, plus
    the centre drift when one is added. ZMode's printer, saved zoffset
    0.1."""
    SAVED, SLUG = ZMode.SAVED, ZMode.SLUG
    start, one_line = ZMode.start, ZMode.one_line

    def state(self, zoffset=0.1, **kw):
        st = ZMode.state(self, **kw)
        if zoffset is not None:
            st["save_variables"]["variables"]["zoffset"] = {"z": zoffset}
        return st

    def line_of(self, sim):
        lines = offset_lines(sim.out)
        self.assertEqual(len(lines), 1, lines)
        # After the Z line, and with the offset it names set
        z = z_lines(sim.out)
        if z:
            self.assertLess(sim.out.index(z[0]), sim.out.index(lines[0]))
        return lines[0]

    def want(self, text):
        return 'RESPOND MSG="Z offset for this print: %s"' % text

    def test_mesh(self):
        for params in (None, dict(self.SLUG, LEVEL="1"),
                       dict(self.SLUG, LEVEL="1", ADAPTIVE="0")):
            with self.subTest(params=params):
                sim = self.start(params, mode="mesh")
                self.assertEqual(self.line_of(sim),
                                 self.want("0.100 mm (saved 0.100)"))
                self.assertEqual(
                    sim.printer["gcode_move"]["homing_origin"]["z"], 0.1)

    def test_auto_applied(self):
        sim = self.start(mode="auto", diff=0.042)
        self.assertEqual(self.one_line(sim), 'RESPOND MSG="Z before print: '
                         'auto, centre +0.042 mm applied"')
        self.assertEqual(self.line_of(sim), self.want(
            "0.142 mm (saved 0.100 + centre +0.042)"))
        self.assertAlmostEqual(
            sim.printer["gcode_move"]["homing_origin"]["z"], 0.142)
        sim = self.start(mode="auto", diff=-0.02)
        self.assertEqual(self.line_of(sim), self.want(
            "0.080 mm (saved 0.100 + centre -0.020)"))
        # A drift that shows as 0.000 is left out
        sim = self.start(mode="auto", diff=0.0004)
        self.assertEqual(self.line_of(sim),
                         self.want("0.100 mm (saved 0.100)"))

    def test_auto_meshed_instead(self):
        for kw in ({"centre": False}, {"diff": 0.5}, {"profiles": ()}):
            with self.subTest(**kw):
                sim = self.start(mode="auto", **kw)
                self.assertEqual(self.line_of(sim),
                                 self.want("0.100 mm (saved 0.100)"))

    def test_stock(self):
        sim = self.start(mode="stock", diff=0.1)
        self.assertEqual(self.one_line(sim), 'RESPOND MSG="Z before print: '
                         'stock, centre +0.100 mm, not applied (as stock)"')
        self.assertEqual(self.line_of(sim),
                         self.want("0.100 mm (saved 0.100)"))
        # Legacy apply_drift: 1 (no mode saved): the drift is in it
        sim = self.start(dict(self.SLUG, LEVEL="0"), diff=0.1,
                         local={"_CHECK_Z_APPLY": {"apply_drift": 1}})
        self.assertEqual(self.line_of(sim), self.want(
            "0.200 mm (saved 0.100 + centre +0.100)"))
        # The file's LEVEL=0 in mode mesh: the stock check
        sim = self.start(dict(self.SLUG, LEVEL="0"), mode="mesh", diff=0.1)
        self.assertEqual(self.line_of(sim),
                         self.want("0.100 mm (saved 0.100)"))

    def test_none(self):
        # Mode none: the saved offset, nothing added, after its Z line
        sim = self.start(mode="none", diff=0.2)
        self.assertEqual(self.one_line(sim), ZMode.NONE_LINE)
        self.assertEqual(self.line_of(sim),
                         self.want("0.100 mm (saved 0.100)"))
        self.assertEqual(sim.printer["gcode_move"]["homing_origin"]["z"], 0.1)
        # A drift left from an auto print before is not carried over
        sim = self.start(mode="auto", diff=0.2)
        sim.printer["save_variables"]["variables"]["kiln_z_mode"] = "none"
        sim.out.clear()
        sim.call(USER, "PRINT_START", dict(self.SLUG))
        self.assertEqual(self.line_of(sim),
                         self.want("0.100 mm (saved 0.100)"))
        self.assertEqual(
            sim.printer["gcode_macro _CHECK_Z_APPLY"]["drift"], 0)
        # Before _SEED_ZOFFSET: unit.cfg's
        sim = self.start(mode="none", zoffset=None)
        self.assertEqual(self.line_of(sim),
                         self.want("0.000 mm (unit.cfg z_offset 0.000)"))

    def test_factory_start(self):
        # ad5x.cfg's PRINT_START (no macros/print_start.cfg): its centre
        # check and its LEVEL=1 meshes go through _APPLY_Z_OFFSET too
        defs = {"PRINT_START": AD5X}
        for params in (dict(BASE), dict(BASE, LEVEL="1"),
                       dict(BASE, LEVEL="1", ADAPTIVE="1")):
            with self.subTest(params=params):
                sim = Sim(self.state(diff=0.05), defs=defs)
                sim.call(AD5X, "PRINT_START", params)
                self.assertEqual(self.line_of(sim),
                                 self.want("0.100 mm (saved 0.100)"))

    def test_no_saved_offset(self):
        # Before _SEED_ZOFFSET has saved one: unit.cfg's, said so
        sim = self.start(mode="mesh", zoffset=None)
        self.assertEqual(self.line_of(sim),
                         self.want("0.000 mm (unit.cfg z_offset 0.000)"))

    def test_nothing_outside_a_start(self):
        # Only print starts call _APPLY_Z_OFFSET (every caller in klipper/)
        callers = []
        for root, _, files in os.walk(KLIPPER):
            for name in files:
                if not name.endswith((".cfg", ".py")):
                    continue
                path = os.path.join(root, name)
                with open(path) as f:
                    for line in f:
                        code = line.split("#", 1)[0]
                        if re.search(r"^\s*_APPLY_Z_OFFSET\b", code):
                            callers.append(os.path.relpath(path, KLIPPER))
        self.assertEqual(sorted(set(callers)),
                         [os.path.join("ad5x", "ad5x.cfg"),
                          os.path.join("ad5x", "macros", "print_start.cfg"),
                          # the FLSun deltas' own copies of the two
                          os.path.join("flsun", "flsun.cfg"),
                          os.path.join("flsun", "macros", "print_start.cfg")])
        for name in ("_CHECK_Z_SCRUB", "_CHECK_Z_APPLY"):
            self.assertIn("_APPLY_Z_OFFSET",
                          load_section(AD5X, "gcode_macro " + name)["gcode"])
        self.assertIn("_APPLY_Z_OFFSET", load_section(
            USER, "gcode_macro _PRINT_START_MESH")["gcode"])


class ZModeCommand(unittest.TestCase):
    """KILN_Z_MODE MODE=mesh|auto|stock|none saves kiln_z_mode; no MODE shows
    it. printer['gcode_macro KILN_Z_MODE'] mode and source (for screens),
    set by the command and at Klipper start (_KILN_Z_MODE_INIT)."""

    def sim(self, saved=None, local=None, factory=False, profiles=None):
        st = printer_state(ifs=False, soak=False)
        if profiles is not None:
            st["bed_mesh"]["profiles"] = {p: {} for p in profiles}
        if saved is not None:
            st["save_variables"]["variables"]["kiln_z_mode"] = saved
        st["gcode_macro PRINT_START"] = (
            {} if factory else macro_vars(USER, "PRINT_START", local))
        st["gcode_macro _CHECK_Z_APPLY"] = macro_vars(
            AD5X, "_CHECK_Z_APPLY", local)
        st["gcode_macro KILN_Z_MODE"] = macro_vars(AD5X, "KILN_Z_MODE")
        return Sim(st, local=local)

    def run_cmd(self, params=None, **kw):
        sim = self.sim(**kw)
        sim.call(AD5X, "KILN_Z_MODE", params or {})
        return sim

    def mirror(self, sim):
        m = sim.printer["gcode_macro KILN_Z_MODE"]
        return m["mode"], m["source"]

    def said(self, sim):
        return [shlex.split(l)[-1][4:] for l in sim.out
                if l.startswith("RESPOND")]

    def test_set_each_mode(self):
        for mode in ("mesh", "auto", "stock", "none", "Auto", "NONE"):
            with self.subTest(mode=mode):
                sim = self.run_cmd({"MODE": mode})
                want = mode.lower()
                self.assertIn("SAVE_VARIABLE VARIABLE=kiln_z_mode "
                              "VALUE=\"'%s'\"" % want, sim.out)
                self.assertEqual(
                    sim.printer["save_variables"]["variables"]["kiln_z_mode"],
                    want)
                self.assertEqual(self.mirror(sim), (want, "saved"))
                said = self.said(sim)
                self.assertEqual(said[0], "Z before each print: %s (saved "
                                 "with KILN_Z_MODE)" % want)
                self.assertTrue(said[1].startswith(want + ":"), said[1])
                self.assertEqual(said[-1], "Change it: KILN_Z_MODE "
                                 "MODE=mesh, MODE=auto, MODE=stock or "
                                 "MODE=none")

    def test_bad_mode_refused(self):
        for bad in ("", "kamp", "1", "[mode]", "off", "none "):
            with self.assertRaises(ActionError, msg=bad) as e:
                self.run_cmd({"MODE": bad})
            self.assertEqual(str(e.exception), "KILN_Z_MODE: MODE=mesh, "
                             "MODE=auto, MODE=stock or MODE=none")

    def test_show_only(self):
        sim = self.run_cmd(saved="auto")
        self.assertFalse(any(l.startswith("SAVE_VARIABLE") for l in sim.out))
        said = self.said(sim)
        self.assertEqual(said[0], "Z before each print: auto (saved with "
                         "KILN_Z_MODE)")
        self.assertIn("Within 0.30 mm", said[1])
        self.assertIn("LEVEL=0 probes the centre (auto)", said[2])

    def test_show_none(self):
        sim = self.run_cmd(saved="none")
        self.assertFalse(any(l.startswith("SAVE_VARIABLE") for l in sim.out))
        self.assertEqual(self.mirror(sim), ("none", "saved"))
        said = self.said(sim)
        self.assertEqual(said[0], "Z before each print: none (saved with "
                         "KILN_Z_MODE)")
        self.assertEqual(said[1], "none: no probing before the print: the "
                         "saved default bed mesh and the saved Z offset. "
                         "Nothing checks the bed then: run a full "
                         "BED_MESH_CALIBRATE (the whole bed) now and then, "
                         "and after changing or moving the plate")
        self.assertEqual(said[2], "PRINT_START LEVEL=1 in a file meshes for "
                         "that print, LEVEL=0 probes the centre (stock)")
        self.assertFalse(any("TYPE=error" in l for l in sim.out))
        # No default mesh saved yet: said, as an error line
        sim = self.run_cmd({"MODE": "none"}, profiles=())
        self.assertEqual(self.mirror(sim), ("none", "saved"))
        errors = [l for l in sim.out if l.startswith("RESPOND TYPE=error")]
        self.assertEqual(errors, [
            'RESPOND TYPE=error MSG="KILN_Z_MODE: no default bed mesh is '
            'saved yet: prints stop at the start until a full '
            'BED_MESH_CALIBRATE saves one"'])
        # Other modes don't say it
        sim = self.run_cmd({"MODE": "stock"}, profiles=())
        self.assertFalse(any("no default bed mesh" in l for l in sim.out))

    def test_mirror_without_saved_mode(self):
        cases = (
            ({}, ("mesh", "default"), "the default, no mode saved"),
            ({"PRINT_START": {"mesh_every_print": 0}}, ("stock", "legacy"),
             "from mesh_every_print / apply_drift in the config"),
            ({"_CHECK_Z_APPLY": {"apply_drift": 1}}, ("mesh", "legacy"),
             "from mesh_every_print"),
        )
        for local, want, text in cases:
            with self.subTest(local=local):
                sim = self.run_cmd(local=local)
                self.assertEqual(self.mirror(sim), want)
                self.assertIn(text, self.said(sim)[0])
        sim = self.run_cmd(local={"PRINT_START": {"mesh_every_print": 0},
                                  "_CHECK_Z_APPLY": {"apply_drift": 1}})
        said = self.said(sim)
        self.assertTrue(said[1].startswith("stock with apply_drift: 1:"))
        self.assertIn("(stock with apply_drift: 1)", said[2])

    def test_old_variables_named_when_a_mode_is_saved(self):
        sim = self.run_cmd({"MODE": "auto"},
                           local={"PRINT_START": {"mesh_every_print": 0}})
        self.assertIn("mesh_every_print / apply_drift in the config are not "
                      "used while a mode is saved", self.said(sim))

    def test_bad_saved_value(self):
        sim = self.run_cmd(saved="fast")
        self.assertEqual(self.mirror(sim), ("mesh", "default"))
        self.assertTrue(any("kiln_z_mode = fast in variables.cfg is not a "
                            "mode" in l for l in sim.out))

    def test_factory_start_named(self):
        sim = self.run_cmd(saved="auto", factory=True)
        self.assertTrue(any("factory PRINT_START is in use" in l
                            for l in self.said(sim)))

    def test_init_at_start(self):
        sec = load_section(AD5X, "delayed_gcode _KILN_Z_MODE_INIT")
        self.assertEqual(sec["gcode"].strip(), "_KILN_Z_MODE_SYNC")
        self.assertGreater(float(sec["initial_duration"]), 0)
        for saved in ("stock", "none"):
            sim = self.sim(saved=saved)
            sim.line("_KILN_Z_MODE_SYNC")
            self.assertEqual(self.mirror(sim), (saved, "saved"))
            # quiet at start
            self.assertFalse(any(l.startswith("RESPOND") for l in sim.out))

    def test_persists_across_restart(self):
        # save_variables writes repr() into [Variables] and reads it back
        # with ast.literal_eval at the next start; the next PRINT_START
        # reads it there
        for mode, line in (("auto", "auto, centre +0.100 mm applied"),
                           ("none", "none, the saved default bed mesh")):
            sim = self.run_cmd({"MODE": mode})
            value = sim.printer["save_variables"]["variables"]["kiln_z_mode"]
            cp = configparser.ConfigParser()
            cp.add_section("Variables")
            cp.set("Variables", "kiln_z_mode", repr(value))
            with tempfile.TemporaryDirectory() as d:
                path = os.path.join(d, "variables.cfg")
                with open(path, "w") as f:
                    cp.write(f)
                back = configparser.ConfigParser()
                back.read(path)
                loaded = ast.literal_eval(back.get("Variables",
                                                   "kiln_z_mode"))
            self.assertEqual(loaded, mode)
            z = ZMode()
            start = Sim(z.state(mode=loaded, diff=0.1))
            start.call(USER, "PRINT_START", dict(ZMode.SLUG))
            self.assertEqual(start.meshes, 0)
            self.assertIn(line, z_lines(start.out)[0])


class ZModeDrift(unittest.TestCase):
    """Auto's drift is kept out of a saved Z offset (SET_GCODE_OFFSET's
    keep) and cleared by the screen's Z offset calibration
    (_ZOFFSET_CAL_PREPARE, PR #107) and by the next PRINT_START."""

    def test_babystep_after_auto_saves_without_drift(self):
        sim = ZMode().start(mode="auto", diff=0.2)
        drift = sim.printer["gcode_macro _CHECK_Z_APPLY"]["drift"]
        self.assertAlmostEqual(drift, 0.2, places=6)
        # live = saved 0.05 + drift 0.2; a babystep of -0.02
        st = {"gcode_move": {"homing_origin": {"z": 0.25}},
              "gcode_macro _CHECK_Z_APPLY": {"drift": drift},
              "gcode_macro SET_GCODE_OFFSET": {"min_z": -1., "max_z": 1.},
              "bed_mesh": {"profiles": {"default": {}}},
              "save_variables": {"variables": {"zoffset": {"z": 0.05}}}}
        out = render(AD5X, "SET_GCODE_OFFSET", {"Z_ADJUST": "-0.02"}, st)
        self.assertIn("{'z': 0.03}", out)
        # The screen's calibration: drift back to 0, then its jog is saved
        # as it is
        st2 = printer_state()
        st2.update(st)
        sim2 = Sim(st2, defs={"_ZOFFSET_CAL_PREPARE": AD5X})
        sim2.line("_ZOFFSET_CAL_PREPARE")
        self.assertIn("SET_GCODE_VARIABLE MACRO=_CHECK_Z_APPLY "
                      "VARIABLE=drift VALUE=0", sim2.out)
        self.assertEqual(
            sim2.printer["gcode_macro _CHECK_Z_APPLY"]["drift"], 0)
        st["gcode_move"]["homing_origin"]["z"] = 0.
        out = render(AD5X, "SET_GCODE_OFFSET", {"Z": "0.07"}, st)
        self.assertIn("{'z': 0.07}", out)

    def test_next_start_clears_drift(self):
        sim = ZMode().start(mode="auto", diff=0.2)
        # the next print, mode mesh now: drift reset before anything else
        sim.printer["save_variables"]["variables"]["kiln_z_mode"] = "mesh"
        sim.out.clear()
        sim.call(USER, "PRINT_START", dict(ZMode.SLUG))
        reset = sim.out.index(
            "SET_GCODE_VARIABLE MACRO=_CHECK_Z_APPLY VARIABLE=drift VALUE=0")
        self.assertLess(reset, sim.out.index("G28"))
        self.assertEqual(
            sim.printer["gcode_macro _CHECK_Z_APPLY"]["drift"], 0)
        # the fallback mesh clears it too
        sim = ZMode().start(mode="auto", diff=0.5)
        self.assertEqual(
            sim.printer["gcode_macro _CHECK_Z_APPLY"]["drift"], 0)


class ZOffsetNotANumber(unittest.TestCase):
    """SET_GCODE_OFFSET (ad5x.cfg's wrapper) refuses nan / inf: Klipper
    takes them, range checks pass NaN, and {'z': nan} can't be saved or read
    back (the wizard's adjust, a later park). _APPLY_Z_OFFSET ignores a
    saved zoffset that isn't a finite number."""

    def status(self, saved=None):
        return {"gcode_move": {"homing_origin": {"z": .1}},
                "gcode_macro _CHECK_Z_APPLY": {"drift": 0.},
                "gcode_macro _AD5X_UNIT": {"z_offset": -.2},
                "gcode_macro SET_GCODE_OFFSET": {"min_z": -1., "max_z": 1.},
                "save_variables": {"variables": {} if saved is None
                                   else {"zoffset": {"z": saved}}}}

    def test_refused(self):
        for params in ({"Z_ADJUST": "nan"}, {"Z": "inf"}, {"Z": "-inf"},
                       {"Z_ADJUST": "NaN", "MOVE": "1"}, {"X": "nan"},
                       {"Z": "1e999"}):
            with self.assertRaises(ActionError, msg=params) as e:
                render(AD5X, "SET_GCODE_OFFSET", params, self.status())
            self.assertIn("is not a number", str(e.exception))

    def test_numbers_pass(self):
        out = render(AD5X, "SET_GCODE_OFFSET",
                     {"Z_ADJUST": "-0.05", "MOVE": "1"}, self.status())
        self.assertIn("_SET_GCODE_OFFSET Z_ADJUST=-0.05 MOVE=1", out)
        self.assertIn("{'z': 0.05}", out)

    def test_apply_ignores_saved_nan(self):
        for bad in (float('nan'), float('inf')):
            out = render(AD5X, "_APPLY_Z_OFFSET", {}, self.status(bad))
            self.assertIn("_SET_GCODE_OFFSET Z=-0.2 MOVE=1", out)
        out = render(AD5X, "_APPLY_Z_OFFSET", {}, self.status(.07))
        self.assertIn("_SET_GCODE_OFFSET Z=0.07 MOVE=1", out)


class ZOffsetRange(unittest.TestCase):
    """PR #107 (jolting): SET_GCODE_OFFSET refuses a Z offset outside
    min_z..max_z (without the drift) before it sets or saves anything; the
    screen's Z offset calibration runs _ZOFFSET_CAL_PREPARE (HelixScreen
    patch 0113) before it lowers to Z0.1; _APPLY_Z_OFFSET stops a start
    with a saved offset outside the range (one saved before the range)."""

    PATCH = os.path.join(REPO, "buildroot", "patches", "shared", "helixscreen",
                         "0113-z-offset-gcode-offset-prepare-macro.patch")

    def status(self, live=.1, drift=0., saved=None, profiles=("default",)):
        return {"gcode_move": {"homing_origin": {"z": live}},
                "gcode_macro _CHECK_Z_APPLY": {"drift": drift},
                "gcode_macro _AD5X_UNIT": {"z_offset": -.25},
                "gcode_macro SET_GCODE_OFFSET": {"min_z": -1., "max_z": 1.},
                "bed_mesh": {"profiles": {p: {} for p in profiles}},
                "save_variables": {"variables": {} if saved is None
                                   else {"zoffset": {"z": saved}}}}

    def offset(self, params, local=None, **st):
        out = render(AD5X, "SET_GCODE_OFFSET", params, self.status(**st),
                     local)
        return [l.strip() for l in out.splitlines() if l.strip()]

    def refused(self, params, keep, **st):
        with self.assertRaises(ActionError, msg=params) as e:
            self.offset(params, **st)
        self.assertIn("Z offset %s mm is outside -1.00 to 1.00 mm, not set "
                      "or saved" % keep, str(e.exception))

    def test_range_variables(self):
        sec = load_section(AD5X, "gcode_macro SET_GCODE_OFFSET")
        self.assertEqual(float(sec["variable_min_z"]), -1.)
        self.assertEqual(float(sec["variable_max_z"]), 1.)

    def test_outside_refused(self):
        # The panel's whole-gap result from the PR, and its other cases
        self.refused({"Z": "-1.700"}, "-1.700")
        self.refused({"Z": "1.2"}, "1.200")
        self.refused({"Z_ADJUST": "-1.5"}, "-1.440", live=.06)
        self.refused({"Z_ADJUST": "0.95", "MOVE": "1"}, "1.050")

    def test_inside_set_and_saved(self):
        self.assertEqual(self.offset({"Z": "0.08"}), [
            "_SET_GCODE_OFFSET Z=0.08",
            "SAVE_VARIABLE VARIABLE=zoffset VALUE=\"{'z': 0.08}\"",
            'RESPOND MSG="Z offset saved: 0.080 mm"'])
        out = self.offset({"Z_ADJUST": "-0.02"}, live=.08)
        self.assertEqual(out[0], "_SET_GCODE_OFFSET Z_ADJUST=-0.02")
        self.assertIn("{'z': 0.06}", out[1])
        # The limits themselves are inside
        self.offset({"Z": "-1.0"})
        self.offset({"Z": "1"})

    def test_drift_left_out(self):
        # A print with apply_drift: live 0.1 saved + 0.6 drift. A babystep
        # to 1.15 live keeps 0.55: allowed, saved without the drift
        out = self.offset({"Z_ADJUST": "0.45", "MOVE": "1"}, live=.7,
                          drift=.6)
        self.assertIn("{'z': 0.55}", out[1])
        self.refused({"Z_ADJUST": "0.6"}, "1.100", live=1.1, drift=.6)

    def test_left_out_step_set_again(self):
        """RESUME_INTERRUPTED left the pause's -0.3 out: it is in the saved
        offset already, set again it counts from the one before it"""
        for state, params, left, saved, over in (
                ("printing", {"Z_ADJUST": "-0.3"}, .02, "-0.28", True),
                ("printing", {"Z_ADJUST": "0.05"}, .02, "0.07", True),
                ("printing", {"Z": "-0.35"}, .02, None, True),
                ("printing", {"X": "0"}, .02, None, False),
                ("printing", {"Z_ADJUST": "-0.05"}, None, "-0.33", False),
                ("standby", {"Z": "0.1"}, .02, "0.1", True)):
            st = self.status(live=-.05, saved=-.28)
            st["print_stats"] = {"state": state}
            st["ad5x_resume"] = {"zoffset_base": left}
            out = render(AD5X, "SET_GCODE_OFFSET", params, st)
            msg = (state, params, left, out)
            if saved is None:
                self.assertNotIn("SAVE_VARIABLE", out, msg)
            else:
                self.assertIn("{'z': %s}" % saved, out, msg)
            self.assertEqual("_KILN_Z_STEP_SET" in out, over, msg)

    def test_left_out_step_ends_with_the_next_start(self):
        for left in (None, .02):
            st = dict(self.status(saved=-.28),
                      ad5x_resume={"zoffset_base": left})
            out = render(AD5X, "_APPLY_Z_OFFSET", {}, st)
            self.assertIn("_SET_GCODE_OFFSET Z=-0.28 MOVE=1", out)
            self.assertEqual("_KILN_Z_STEP_SET" in out, left is not None)

    def test_other_axes_pass(self):
        self.assertEqual(self.offset({"X": "0"}), ["_SET_GCODE_OFFSET X=0"])
        # Not a Z change: a live offset already outside doesn't stop it
        self.assertEqual(self.offset({"Y": "0.1"}, live=-1.7),
                         ["_SET_GCODE_OFFSET Y=0.1"])

    def test_local_cfg_range(self):
        # local.cfg's min_z (Klipper's printer["gcode_macro ..."] has it too)
        st = self.status()
        st["gcode_macro SET_GCODE_OFFSET"]["min_z"] = -2.
        out = render(AD5X, "SET_GCODE_OFFSET", {"Z": "-1.7"}, st)
        self.assertIn("{'z': -1.7}", out)
        out = render(AD5X, "_APPLY_Z_OFFSET", {}, dict(
            st, save_variables={"variables": {"zoffset": {"z": -1.7}}}))
        self.assertIn("_SET_GCODE_OFFSET Z=-1.7 MOVE=1", out)

    def test_nan_still_not_a_number(self):
        with self.assertRaises(ActionError) as e:
            self.offset({"Z": "nan"})
        self.assertIn("is not a number", str(e.exception))

    def prepare(self, **st):
        out = render(AD5X, "_ZOFFSET_CAL_PREPARE", {}, self.status(**st))
        return [l.strip() for l in out.splitlines() if l.strip()]

    def test_prepare(self):
        # No offset, no drift, the saved default mesh; nothing saved
        self.assertEqual(self.prepare(live=.05, drift=.3), [
            "_SET_GCODE_OFFSET Z=0",
            "SET_GCODE_VARIABLE MACRO=_CHECK_Z_APPLY VARIABLE=drift VALUE=0",
            "BED_MESH_PROFILE LOAD=default"])

    def test_prepare_without_mesh(self):
        for profiles in ((), ("adaptive",)):
            with self.assertRaises(ActionError) as e:
                self.prepare(profiles=profiles)
            self.assertIn("no saved bed mesh; run BED_MESH_CALIBRATE first",
                          str(e.exception))

    def test_apply_refuses_saved_outside(self):
        for bad in (-1.7, 1.2):
            with self.assertRaises(ActionError) as e:
                render(AD5X, "_APPLY_Z_OFFSET", {"DRIFT": "0"},
                       self.status(saved=bad))
            self.assertIn("outside -1.00 to 1.00 mm, print not started",
                          str(e.exception))
        # Inside: applied, the drift on top (may take it past the range)
        out = render(AD5X, "_APPLY_Z_OFFSET", {"DRIFT": "0.5"},
                     self.status(saved=.9))
        self.assertIn("_SET_GCODE_OFFSET Z=1.4 MOVE=1", out)
        out = render(AD5X, "_APPLY_Z_OFFSET", {}, self.status())
        self.assertIn("_SET_GCODE_OFFSET Z=-0.25 MOVE=1", out)

    def test_patch_sends_this_macro(self):
        # The patch's macro name is the one ad5x.cfg defines, and the panel
        # sends it between the move over the centre and G1 Z0.1
        text = open(self.PATCH, encoding="utf-8").read()
        self.assertIn('kZOffsetCalPrepareMacro = "_ZOFFSET_CAL_PREPARE"',
                      text)
        self.assertIn('centre + "_ZOFFSET_CAL_PREPARE\\nG1 Z0.1 F300"', text)
        self.assertIn("gcode",
                      load_section(AD5X, "gcode_macro _ZOFFSET_CAL_PREPARE"))


class ZOffsetDuringPrint(unittest.TestCase):
    """Issue #111: during a print (print_stats printing or paused) only
    baby-steps (Z_ADJUST=) are saved; an absolute Z= (a slicer's start or
    end G-code) is applied for that print only and says so. Idle Z= (the
    screen's calibration, the wizard) still saves; the wizard's Z offset
    step saves its Z= even if print_stats says printing. Every save says
    "Z offset saved: <z> mm" (without the drift). PRINT_END and
    CANCEL_PRINT put the saved offset back, drift 0, no move."""

    SAVED = "Z offset saved: "
    LIVE_ONLY = ("from the print applied for this print only, not saved "
                 "(baby-steps are saved)")

    def state(self, ps="printing", live=-.085, drift=0., saved=-.085,
              wizard=None):
        st = printer_state()
        st.update({
            "gcode_move": {"homing_origin": {"z": live}},
            "gcode_macro _CHECK_Z_APPLY": {"drift": drift},
            "gcode_macro SET_GCODE_OFFSET": {"min_z": -1., "max_z": 1.},
            "gcode_macro _AD5X_UNIT": {"z_offset": -.25}})
        st["print_stats"]["state"] = ps
        st["save_variables"]["variables"]["zoffset"] = {"z": saved}
        if wizard is not None:
            st["ad5x_setup"] = {"step": wizard[0], "state": wizard[1]}
        return st

    def offset(self, params, **kw):
        out = render(AD5X, "SET_GCODE_OFFSET", params, self.state(**kw))
        return [l.strip() for l in out.splitlines() if l.strip()]

    def saved(self, out):
        return [l for l in out if l.startswith("SAVE_VARIABLE")]

    def test_babystep_during_print_saved(self):
        for ps in ("printing", "paused"):
            out = self.offset({"Z_ADJUST": "-0.01", "MOVE": "1"}, ps=ps)
            self.assertEqual(out, [
                "_SET_GCODE_OFFSET Z_ADJUST=-0.01 MOVE=1",
                "SAVE_VARIABLE VARIABLE=zoffset VALUE=\"{'z': -0.095}\"",
                'RESPOND MSG="Z offset saved: -0.095 mm"'], ps)

    def test_babystep_saved_without_drift(self):
        out = self.offset({"Z_ADJUST": "0.02"}, live=.115, drift=.2)
        self.assertIn('RESPOND MSG="Z offset saved: -0.065 mm"', out)
        self.assertIn("{'z': -0.065}", self.saved(out)[0])

    def test_babystep_after_file_z_moves_saved(self):
        # zm06: the file's SET_GCODE_OFFSET Z=0.2 (live only), then a
        # baby-step of 0.01 saves the saved offset plus 0.01, not 0.21;
        # the live offset moves by the step (Klipper's Z_ADJUST)
        st = self.state(live=-.085, saved=-.085)
        sim = Sim(st, defs={"SET_GCODE_OFFSET": AD5X})
        sim.line("SET_GCODE_OFFSET Z=0.2")
        self.assertEqual(sim.printer["save_variables"]["variables"]
                         ["zoffset"], {"z": -.085})
        sim.line("SET_GCODE_OFFSET Z_ADJUST=0.01")
        self.assertEqual(sim.printer["save_variables"]["variables"]
                         ["zoffset"], {"z": -.075})
        self.assertAlmostEqual(
            sim.printer["gcode_move"]["homing_origin"]["z"], .21)
        self.assertIn('RESPOND MSG="Z offset saved: -0.075 mm"', sim.out)
        for ps in ("printing", "paused"):
            out = self.offset({"Z_ADJUST": "0.01", "MOVE": "1"}, ps=ps,
                              live=.2)
            self.assertEqual(out, [
                "_SET_GCODE_OFFSET Z_ADJUST=0.01 MOVE=1",
                "SAVE_VARIABLE VARIABLE=zoffset VALUE=\"{'z': -0.075}\"",
                'RESPOND MSG="Z offset saved: -0.075 mm"'], ps)

    def test_babystep_with_drift_same_as_before(self):
        # Auto Z mode: live = saved + drift. Saved + step equals the old
        # live + step - drift
        for drift in (.2, -.13, .3):
            live = -.085 + drift
            out = self.offset({"Z_ADJUST": "-0.02"}, live=live, drift=drift)
            self.assertIn("{'z': -0.105}", self.saved(out)[0], drift)
        # Power-loss resume: live set with _SET_GCODE_OFFSET, drift 0
        # after the restart; the step still moves the saved one
        out = self.offset({"Z_ADJUST": "0.01"}, live=.115, drift=0.)
        self.assertIn("{'z': -0.075}", self.saved(out)[0])

    def test_babystep_saved_fallback_unit(self):
        # No finite saved value: unit.cfg z_offset (-0.25), as
        # _APPLY_Z_OFFSET reads it
        for bad in (float("nan"), float("inf"), "x"):
            out = self.offset({"Z_ADJUST": "0.05"}, saved=bad, live=.3)
            self.assertIn("{'z': -0.2}", self.saved(out)[0], bad)
        st = self.state(live=.3)
        del st["save_variables"]["variables"]["zoffset"]
        out = render(AD5X, "SET_GCODE_OFFSET", {"Z_ADJUST": "0.05"}, st)
        self.assertIn("{'z': -0.2}", out)

    def test_babystep_range_on_saved_value(self):
        # The range check is on the value saved, not the live one: live
        # 0.95 (a file's Z=) + 0.1 is past 1.0 but saved 0.85 + 0.1 is in
        out = self.offset({"Z_ADJUST": "0.1"}, live=.95, saved=.85)
        self.assertIn("{'z': 0.95}", self.saved(out)[0])
        # Live 0 (file Z=0), saved 0.95: + 0.1 saves 1.05, refused
        with self.assertRaises(ActionError) as e:
            self.offset({"Z_ADJUST": "0.1"}, live=0., saved=.95)
        self.assertIn("Z offset 1.050 mm is outside -1.00 to 1.00 mm",
                      str(e.exception))
        # The edges themselves are inside
        out = self.offset({"Z_ADJUST": "0.05"}, live=0., saved=.95)
        self.assertIn("{'z': 1.0}", self.saved(out)[0])
        out = self.offset({"Z_ADJUST": "-0.05"}, live=0., saved=-.95)
        self.assertIn("{'z': -1.0}", self.saved(out)[0])

    def test_babystep_idle_unchanged(self):
        # Idle: the live offset plus the step, without the drift (after
        # PRINT_END live is the saved one, so the same value)
        for ps in ("standby", "complete", "cancelled", "error"):
            out = self.offset({"Z_ADJUST": "0.01"}, ps=ps, live=.2,
                              saved=-.085)
            self.assertIn("{'z': 0.21}", self.saved(out)[0], ps)
            out = self.offset({"Z_ADJUST": "0.01"}, ps=ps, live=.3,
                              drift=.1, saved=-.085)
            self.assertIn("{'z': 0.21}", self.saved(out)[0], ps)
        # The wizard's Z offset step (should print_stats say printing):
        # its Z_ADJUST= moves from its own Z=, the live one
        for state in ("running", "waiting_user"):
            out = self.offset({"Z_ADJUST": "0.02"}, live=.1, saved=-.085,
                              wizard=("zoffset", state))
            self.assertIn("{'z': 0.12}", self.saved(out)[0], state)
        # Another wizard step or a finished one: a print's baby-step
        for wiz in (("mesh", "running"), ("zoffset", "done")):
            out = self.offset({"Z_ADJUST": "0.02"}, live=.1, saved=-.085,
                              wizard=wiz)
            self.assertIn("{'z': -0.065}", self.saved(out)[0], wiz)

    def test_z_with_z_adjust_is_absolute(self):
        # Klipper uses Z= when both are given: during a print not saved
        out = self.offset({"Z": "0.2", "Z_ADJUST": "0.01"})
        self.assertFalse(self.saved(out))

    def boot(self, homed="", **kw):
        # Klipper start: live 0, drift 0, nothing homed; the delayed_gcode
        # runs _RESTORE_Z_OFFSET_BOOT
        st = self.state(live=0., drift=0., **kw)
        st["toolhead"]["homed_axes"] = homed
        sec = load_section(AD5X, "delayed_gcode _RESTORE_Z_OFFSET_INIT")
        self.assertEqual(float(sec["initial_duration"]), 1.)
        self.assertEqual(sec["gcode"].strip(), "_RESTORE_Z_OFFSET_BOOT")
        sim = Sim(st, defs={"SET_GCODE_OFFSET": AD5X,
                            "_RESTORE_Z_OFFSET": AD5X,
                            "_RESTORE_Z_OFFSET_BOOT": AD5X})
        sim.line("_RESTORE_Z_OFFSET_BOOT")
        return sim

    def live(self, sim):
        return sim.printer["gcode_move"]["homing_origin"]["z"]

    def test_boot_restores_saved_then_idle_step(self):
        sim = self.boot(ps="standby", saved=-.085)
        self.assertIn("_SET_GCODE_OFFSET Z=-0.085", sim.out)
        self.assertFalse(any("MOVE" in l for l in sim.out
                             if l.startswith("_SET_GCODE_OFFSET")))
        self.assertFalse(any(l.startswith("SAVE_VARIABLE") for l in sim.out))
        self.assertAlmostEqual(self.live(sim), -.085)
        self.assertEqual(sim.printer["gcode_macro _CHECK_Z_APPLY"]["drift"],
                         0)
        # Fluidd's idle baby-step now moves the saved value
        sim.line("SET_GCODE_OFFSET Z_ADJUST=0.01")
        self.assertEqual(sim.printer["save_variables"]["variables"]
                         ["zoffset"], {"z": -.075})
        self.assertAlmostEqual(self.live(sim), -.075)

    def test_boot_fallbacks(self):
        # As _APPLY_Z_OFFSET: no finite saved value, unit.cfg z_offset
        # (-0.25); a saved value outside the range (a hand edit): 0
        for saved, z in ((float("nan"), -.25), (float("inf"), -.25),
                         ("x", -.25), (-1.7, 0.)):
            sim = self.boot(ps="standby", saved=saved)
            self.assertAlmostEqual(self.live(sim), z, msg=saved)
        st = self.state(live=0., ps="standby")
        del st["save_variables"]["variables"]["zoffset"]
        st["toolhead"]["homed_axes"] = ""
        sim = Sim(st, defs={"_RESTORE_Z_OFFSET": AD5X,
                            "_RESTORE_Z_OFFSET_BOOT": AD5X})
        sim.line("_RESTORE_Z_OFFSET_BOOT")
        self.assertAlmostEqual(self.live(sim), -.25)

    def test_boot_leaves_others_alone(self):
        # Printing or paused (the power-loss resume), the wizard's Z offset
        # step, or Z already homed (a print start, the screen's
        # calibration after _ZOFFSET_CAL_PREPARE, the resume's
        # SET_KINEMATIC_POSITION): nothing set
        cases = [dict(ps="printing"), dict(ps="paused"),
                 dict(ps="standby", wizard=("zoffset", "running")),
                 dict(ps="standby", wizard=("zoffset", "waiting_user")),
                 dict(ps="standby", homed="xyz"),
                 dict(ps="standby", homed="z")]
        for kw in cases:
            sim = self.boot(saved=-.085, **kw)
            self.assertFalse(any("GCODE_OFFSET" in l for l in sim.out), kw)
            self.assertEqual(self.live(sim), 0., kw)
        # Another wizard step, X/Y homed only, no print_stats: restored
        for kw in (dict(ps="standby", wizard=("mesh", "running")),
                   dict(ps="standby", homed="xy"),
                   dict(ps="complete"), dict(ps="error")):
            sim = self.boot(saved=-.085, **kw)
            self.assertAlmostEqual(self.live(sim), -.085, msg=kw)

    def test_absolute_during_print_not_saved(self):
        for ps in ("printing", "paused"):
            out = self.offset({"Z": "0"}, ps=ps)
            self.assertEqual(out, [
                "_SET_GCODE_OFFSET Z=0",
                'RESPOND MSG="Z offset Z=0.000 %s"' % self.LIVE_ONLY], ps)
        out = self.offset({"Z": "-0.2", "MOVE": "1"})
        self.assertEqual(out[0], "_SET_GCODE_OFFSET Z=-0.2 MOVE=1")
        self.assertFalse(self.saved(out))
        self.assertIn("Z offset Z=-0.200 " + self.LIVE_ONLY, out[1])

    def test_absolute_during_print_still_range_checked(self):
        with self.assertRaises(ActionError) as e:
            self.offset({"Z": "-1.7"})
        self.assertIn("outside -1.00 to 1.00 mm", str(e.exception))

    def test_absolute_idle_saved(self):
        for ps in ("standby", "complete", "cancelled", "error"):
            out = self.offset({"Z": "0.07"}, ps=ps)
            self.assertEqual(out, [
                "_SET_GCODE_OFFSET Z=0.07",
                "SAVE_VARIABLE VARIABLE=zoffset VALUE=\"{'z': 0.07}\"",
                'RESPOND MSG="Z offset saved: 0.070 mm"'], ps)
        # No print_stats at all (as the older tests' state): idle
        st = self.state()
        del st["print_stats"]
        out = render(AD5X, "SET_GCODE_OFFSET", {"Z": "0.07"}, st)
        self.assertIn("{'z': 0.07}", out)

    def test_wizard_zoffset_step_saves(self):
        # The wizard's PRINT_START is not a print_stats print (standby);
        # and should print_stats say printing, its step still saves
        for ps in ("standby", "printing", "paused"):
            out = self.offset({"Z": "0.0700"}, ps=ps,
                              wizard=("zoffset", "running"))
            self.assertIn("{'z': 0.07}", self.saved(out)[0])
            self.assertIn('RESPOND MSG="Z offset saved: 0.070 mm"', out)
        # Another step, the zoffset step waiting (patch printed, its
        # clear-the-bed prompt; its own adjustments are Z_ADJUST=) or
        # finished: a print's Z= is not saved
        for wiz in (("mesh", "running"), ("zoffset", "waiting_user"),
                    ("zoffset", "done"), ("zoffset", "aborted"),
                    (None, "idle")):
            out = self.offset({"Z": "0.07"}, wizard=wiz)
            self.assertFalse(self.saved(out), wiz)

    def test_other_axes_say_nothing(self):
        self.assertEqual(self.offset({"X": "0"}), ["_SET_GCODE_OFFSET X=0"])
        self.assertEqual(self.offset({"X": "0"}, ps="standby"),
                         ["_SET_GCODE_OFFSET X=0"])

    def end(self, macro, defs=None, **kw):
        st = self.state(**kw)
        d = {"_PARK_END": AD5X, "_RESTORE_Z_OFFSET": AD5X,
             "SET_GCODE_OFFSET": AD5X}
        d.update(defs or {})
        sim = Sim(st, defs=d)
        sim.line(macro)
        return sim

    def check_restored(self, sim, z):
        out = sim.out
        self.assertIn("_SET_GCODE_OFFSET Z=%s" % z, out)
        self.assertFalse(any(l.startswith("_SET_GCODE_OFFSET")
                             and "MOVE" in l for l in out))
        park = [i for i, l in enumerate(out) if l.split()[0] == "_PARK_END"]
        self.assertEqual(len(park), 1)
        self.assertLess(park[0], out.index("_SET_GCODE_OFFSET Z=%s" % z))
        self.assertEqual(sim.printer["gcode_macro _CHECK_Z_APPLY"]["drift"],
                         0)
        self.assertAlmostEqual(
            sim.printer["gcode_move"]["homing_origin"]["z"], float(z))
        self.assertFalse(any(l.startswith("SAVE_VARIABLE") for l in out))

    def test_print_end_restores_saved(self):
        # A print with drift 0.2 and a slicer Z=0: back to the saved
        for macro in ("PRINT_END", "CANCEL_PRINT"):
            sim = self.end(macro, live=0., drift=.2, saved=-.085)
            self.check_restored(sim, "-0.085")

    def test_end_print_zmod_calls_through(self):
        sim = self.end("END_PRINT", defs={"END_PRINT": ZMOD}, live=.3,
                       drift=.1, saved=.05)
        self.assertIn("PRINT_END", sim.out)
        self.check_restored(sim, "0.05")

    def test_restore_fallbacks(self):
        # No saved finite value: unit.cfg z_offset; outside the range: 0
        for saved, z in ((float("nan"), "-0.25"), (-1.7, "0")):
            sim = self.end("PRINT_END", saved=saved)
            self.check_restored(sim, z)

    def test_babystep_then_end_keeps_it(self):
        # Saved -0.085, drift 0.1: live 0.015. A baby-step of -0.01 saves
        # -0.095; PRINT_END puts that back as the live offset
        sim = self.end("SET_GCODE_OFFSET Z_ADJUST=-0.01 MOVE=1", live=.015,
                       drift=.1)
        self.assertEqual(sim.printer["save_variables"]["variables"]
                         ["zoffset"], {"z": -0.095})
        sim.printer["print_stats"]["state"] = "printing"
        sim.line("SET_GCODE_OFFSET Z=0")
        self.assertEqual(sim.printer["save_variables"]["variables"]
                         ["zoffset"], {"z": -0.095})
        sim.line("PRINT_END")
        self.assertAlmostEqual(
            sim.printer["gcode_move"]["homing_origin"]["z"], -.095)
        self.assertEqual(sim.printer["gcode_macro _CHECK_Z_APPLY"]["drift"],
                         0)


class ZTravel(unittest.TestCase):
    """Z travel (Kiln v1.1.1, Discord report: the Z motor buzzed and
    skipped lifting the bed from the bottom switch): stock Z current, no
    travel past the switch, the bed lifted alone at 10 mm/s after homing,
    and _HOME_ZXY's Y back-off on Klipper's endstop name, "stepper_y"
    (issue #114)."""

    def test_z_current_is_stock(self):
        # Stock AD5X 3.1.0 printer.base.cfg [tmc2209 stepper_z]: 0.9 / 0.9
        sec = load_section(AD5X, "tmc2209 stepper_z")
        self.assertEqual(float(sec["run_current"]), 0.9)
        self.assertEqual(float(sec["hold_current"]), 0.9)

    def test_z_ends_at_the_bottom_switch(self):
        sec = load_section(AD5X, "stepper_z")
        self.assertEqual(float(sec["position_max"]),
                         float(sec["position_endstop"]))

    def home(self, last_query, homed="", pos=(30., 40., 12.)):
        st = {"query_endstops": {"last_query": last_query},
              "toolhead": {"homed_axes": homed,
                           "position": dict(zip("xyz", pos))}}
        out = render(AD5X, "_HOME_ZXY", {"X": "1", "Y": "1", "Z": "1"}, st)
        return [l.strip() for l in out.splitlines() if l.strip()]

    def test_y_backoff_on_rail_name(self):
        # Klipper's stepper.py registers the endstop under the rail's
        # name: M119 shows stepper_y (issue #114, printer on v1.2.0-rc4)
        out = self.home({"manual_stepper ifs_selector": 0, "stepper_x": 0,
                         "stepper_y": 1, "stepper_z": 0})
        self.assertEqual(out[:5], [
            "SET_KINEMATIC_POSITION X=0 Y=0 Z=12.0 SET_HOMED=xy", "G91",
            "G1 Y-20 F600", "G90",
            "SET_KINEMATIC_POSITION SET_HOMED= CLEAR_HOMED=xy"])
        self.assertLess(out.index("G90"), out.index("G28 Z"))

    def test_y_backoff_on_short_name(self):
        # the short name is still accepted, in case a later Klipper uses it
        out = self.home({"x": 0, "y": 1, "z": 0})
        self.assertEqual(out[1:4], ["G91", "G1 Y-20 F600", "G90"])

    def test_y_backoff_keeps_homed_axes(self):
        # X/Y homed: their real position, nothing unhomed after; Z is
        # never marked homed by the back-off
        out = self.home({"stepper_y": 1}, homed="xy", pos=(30., 220., 12.))
        self.assertEqual(out[0], "SET_KINEMATIC_POSITION X=30.0 Y=220.0 "
                         "Z=12.0 SET_HOMED=xy")
        self.assertFalse(any("CLEAR_HOMED" in l for l in out))
        out = self.home({"stepper_y": 1}, homed="x")
        self.assertIn("SET_KINEMATIC_POSITION SET_HOMED= CLEAR_HOMED=y", out)

    def test_no_backoff_when_released(self):
        for lq in ({"stepper_y": 0}, {"y": 0}, {"stepper_x": 1}, {}):
            out = self.home(lq)
            self.assertFalse(any(l.startswith("SET_KINEMATIC") for l in out),
                             lq)
            self.assertEqual(out[0], "G28 Z")

    def test_trash_check_lifts_z_alone(self):
        out = self.trash_check(y=220.)
        self.assertEqual(out[1:4], ["G1 Z10 F600", "_KILN_LEAVE_BOX",
                                    "G1 X52.5 Y220.0 F12000"])

    def trash_check(self, y, dx=0., dy=0.):
        st = printer_state()
        st["gcode_macro _PURGE_BOX_POS"].update(dx=dx, dy=dy)
        st["toolhead"]["position"].update(x=52.5, y=y, z=10.)
        sim = Sim(st)
        sim.call(AD5X, "_TRASH_CHECK", {})
        return sim.out

    def test_trash_check_again_from_the_box(self):
        # TRASH_OFFSET X=3 Y=-2 MOVE=1 with the head in the box: out along
        # Y first, never X on the way (the waste chute lever)
        out = self.trash_check(y=229., dx=3., dy=-2.)
        self.assertEqual([l for l in out if l.startswith("G1")], [
            "G1 Z10 F600", "G1 Y218.0 F3000", "G1 X55.5 Y218.0 F12000",
            "G1 Y227.0 F3000"])


class LeaveBox(unittest.TestCase):
    """Out of the purge box along Y, never with X on the way (the waste
    chute lever beside it, Discord report #7): the print start's Z step and
    probed soak, which begin with the head in the box, and the macros that
    can be sent with the head there."""

    class BoxSim(Sim):
        """Also where the head is when Klipper's mesh and the soak's
        probing begin: they move in X and Y first."""
        def run(self, cmd, p):
            if cmd in NATIVE_MESH or cmd == "BED_SOAK_WAIT":
                pos = self.printer["toolhead"]["position"]
                self.begins = getattr(self, "begins", []) + [
                    (cmd, pos["x"], pos["y"])]
            Sim.run(self, cmd, p)

    def diagonals(self, sim, out):
        """Moves that start in the box (X 52.5 to the brush's 78; homing
        ends at X 220) and change X and Y"""
        return [m for m in sim.moves if m[1][1] > out + .5 and m[1][0] < 100.
                and m[1][0] != m[2][0] and m[1][1] != m[2][1]]

    def start(self, dy=0., path=USER, params=None, soak=None, **kw):
        st = ZMode.state(ZMode, **kw)
        st["gcode_macro _PURGE_BOX_POS"].update(dy=dy, y=229. + dy)
        sim = self.BoxSim(st, defs={"PRINT_START": path},
                          local={"PRINT_START": {"soak_mode": soak}}
                          if soak else None)
        sim.call(path, "PRINT_START", dict(ZMode.SLUG, **(params or {})))
        return sim

    def test_print_start(self):
        for mode in ("mesh", "auto", "stock", "none"):
            for params in ({}, {"LEVEL": "1", "ADAPTIVE": "0"}):
                for dy in (0., -4.):
                    with self.subTest(mode=mode, params=params, dy=dy):
                        sim = self.start(dy, params=params, mode=mode)
                        out = 220. + dy
                        self.assertEqual(self.diagonals(sim, out), [])
                        for cmd, x, y in getattr(sim, "begins", []):
                            if cmd in NATIVE_MESH:
                                # (after its touch at the bed centre, on
                                # the way there from the box's front edge)
                                self.assertEqual((x, y), (107.5, 107.5))
                                self.assertIn(
                                    ((52.5, out), (107.5, 107.5)),
                                    [(m[1][:2], m[2][:2])
                                     for m in sim.moves])
                        # In the box for the soak's time all the same
                        self.assertIn(("BED_SOAK_WAIT", 52.5, 229. + dy),
                                      sim.begins)

    def test_mode_none_stays_in_the_box(self):
        # Nothing probed: no way out and in again before it heats
        sim = self.start(mode="none")
        z = next(i for i, l in enumerate(sim.out)
                 if l.startswith("_PRINT_START_MESH"))
        self.assertNotIn("_KILN_LEAVE_BOX", sim.out[z:])

    def test_soak_mode_probe(self):
        sim = self.start(mode="stock", soak="probe")
        self.assertIn(("BED_SOAK_WAIT", 52.5, 220.), sim.begins)

    def macro(self, name, path=AD5X, y=229., homed="xyz"):
        st = printer_state()
        st["toolhead"]["homed_axes"] = homed
        st["toolhead"]["position"].update(x=52.5, y=y, z=10.)
        st["configfile"]["settings"]["screws_tilt_adjust"] = {
            "screw1": [20., 20.], "horizontal_move_z": 5., "speed": 50.}
        sim = self.BoxSim(st, defs={name: path})
        sim.call(path, name, {})
        return sim

    def test_macros_sent_from_the_box(self):
        for name, path in (("AUTO_FULL_BED_LEVEL", QUICK),
                           ("BED_MESH_CALIBRATE", AD5X),
                           ("SCREWS_TILT_CALCULATE", AD5X),
                           ("KILN_EDGE_PROBE", AD5X)):
            with self.subTest(name=name):
                sim = self.macro(name, path)
                self.assertEqual(self.diagonals(sim, 220.), [])
                out = next(m for m in sim.moves if m[1][:2] != m[2][:2])
                self.assertEqual((out[1][:2], out[2][:2]),
                                 ((52.5, 229.), (52.5, 220.)))

    def test_outside_or_not_homed_no_move(self):
        for y, homed in ((220.02, "xyz"), (100., "xyz"), (229., "x")):
            with self.subTest(y=y, homed=homed):
                self.assertEqual(
                    self.macro("_KILN_LEAVE_BOX", y=y, homed=homed).out, [])


class PrimeLinePlate(unittest.TestCase):
    """The prime line's plate is the config range (stepper_x/y), not
    toolhead.axis_*, which report the smaller jog area of [ad5x_envelope]
    (Discord report #6): the same line as before that module."""

    def test_plate_from_config_not_jog_area(self):
        p = printer_state()
        cfg = p["configfile"]["settings"]
        cfg["stepper_x"] = {"position_min": -20., "position_max": 225.}
        cfg["stepper_y"] = {"position_min": -20., "position_max": 232.}
        p["toolhead"]["axis_minimum"] = {"x": 0., "y": 0., "z": -2.7}
        p["toolhead"]["axis_maximum"] = {"x": 220., "y": 220., "z": 220.}
        # From the front and the left edge: the line goes along the
        # right side, X 199 + 10 gap + 0.5 (half the 1 mm line); the plate
        # ends at 225 - 10 - 2 margin - 0.5 = 212.5 (207.5 with the jog
        # area: no room, no line)
        p["exclude_object"] = {"objects": [
            {"polygon": [[0., 0.], [199., 0.], [199., 150.], [0., 150.]]}]}
        out = render(PRIME, "_PRIME_LINE", {"FORCE": "1"}, p)
        self.assertIn("G1 X209.5 Y2.5 F12000", out)


class PrimeLineBrim(unittest.TestCase):
    """The prime line keeps gap (10, KAMP's purge_margin) plus the brim
    PRINT_START's BRIM= passes from the objects (Discord report: the line
    landed on a brim; object labels don't include it). BRIM= that is not
    a number is ignored with a line, never an error (issue #12); the brim
    is for that start's line only."""

    # One object, X 80-140, Y 80-140: the line goes in front of it at
    # Y 80 - clear, clear = gap + brim + 0.5 (half the 1 mm line)
    OBJ = [{"polygon": [[80., 80.], [140., 80.], [140., 140.],
                        [80., 140.]]}]

    def state(self):
        p = printer_state()
        p["exclude_object"] = {"objects": self.OBJ}
        return p

    def start(self, **params):
        p = dict(NewStart.SLUG, **params)
        sim = Sim(self.state())
        sim.call(USER, "PRINT_START", p)
        return sim

    def line_y(self, sim):
        """Y of the prime line (its start move, the one before the
        status line's G90/M83 and Z move)."""
        i = sim.out.index('_PRINT_STATUS MSG="Prime line"')
        for line in sim.out[i:]:
            cmd, p = parse(line)
            if cmd == "G1" and "X" in p and "Y" in p and "F" in p \
                    and p["F"] == "12000":
                return float(p["Y"])
        raise AssertionError("no prime line move in %r" % sim.out[i:])

    def brim_left(self, sim):
        return sim.printer["gcode_macro _PRIME_LINE"].get("brim", 0)

    def test_default_gap_10(self):
        self.assertEqual(load_section(PRIME, "gcode_macro _PRIME_LINE")
                         ["variable_gap"], "10")
        out = render(PRIME, "_PRIME_LINE", {"FORCE": "1"}, self.state())
        self.assertIn("G1 X80.0 Y69.5 F12000", out)
        sim = self.start()
        self.assertEqual(self.line_y(sim), 69.5)

    def test_brim_moves_the_line(self):
        self.assertEqual(self.line_y(self.start(BRIM="5")), 64.5)
        self.assertEqual(self.line_y(self.start(BRIM="2.5")), 67.0)
        self.assertEqual(self.line_y(self.start(BRIM="0")), 69.5)
        # local.cfg's gap adds to the brim
        sim = Sim(self.state(), local={"_PRIME_LINE": {"gap": 3}})
        sim.call(USER, "PRINT_START", dict(NewStart.SLUG, BRIM="5"))
        self.assertEqual(self.line_y(sim), 71.5)

    def test_brim_capped_at_50(self):
        sim = self.start(BRIM="80")
        self.assertTrue(any("BRIM=80 is more than 50 mm" in x
                            for x in sim.out))
        # Y 80 - 60.5 = 19.5: still in front of the object
        self.assertEqual(self.line_y(sim), 19.5)

    def test_bad_brim_ignored(self):
        for raw in ("[brim_width]", "{brim_width}", "-5", "abc", "5mm",
                    '{if brim_type=="no_brim"}0{else}[brim_width]{endif}'):
            with self.subTest(raw):
                sim = self.start(BRIM=raw)
                notes = [x for x in sim.out if "is not a width in mm" in x]
                self.assertEqual(len(notes), 1)
                self.assertTrue(notes[0].startswith("RESPOND MSG="))
                self.assertNotIn("TYPE=error", notes[0])
                parse(notes[0])     # one valid line for Klipper's parser
                # the print starts: the line as without BRIM=
                self.assertIn("Prime line", sim.msgs)
                self.assertEqual(self.line_y(sim), 69.5)
                self.assertEqual(self.brim_left(sim), 0)
        # empty or no BRIM=: nothing said
        for sim in (self.start(BRIM=""), self.start()):
            self.assertFalse(any("BRIM=" in x and x.startswith("RESPOND")
                                 for x in sim.out))

    def test_brim_cleared_after_the_start(self):
        sim = self.start(BRIM="5")
        self.assertIn("SET_GCODE_VARIABLE MACRO=_PRIME_LINE VARIABLE=brim "
                      "VALUE=5.0", sim.out)
        self.assertEqual(self.brim_left(sim), 0)
        # a LINE_PURGE later in the print: no brim left over
        out = render(PRIME, "_PRIME_LINE", {"FORCE": "1"}, sim.printer)
        self.assertIn("Y69.5 F12000", out)
        # no line drawn (prime_line 0, no room): _PRINT_START_END clears it
        sim = Sim(self.state(), local={"_PRIME_LINE": {"prime_line": 0}})
        sim.call(USER, "PRINT_START", dict(NewStart.SLUG, BRIM="5"))
        self.assertNotIn("Prime line", sim.msgs)
        self.assertEqual(self.brim_left(sim), 0)
        p = self.state()
        p["exclude_object"] = {"objects": [
            {"polygon": [[0., 0.], [218., 0.], [218., 218.], [0., 218.]]}]}
        sim = Sim(p)
        sim.call(USER, "PRINT_START", dict(NewStart.SLUG, BRIM="5"))
        self.assertTrue(any("no room on the plate" in x for x in sim.out))
        self.assertEqual(self.brim_left(sim), 0)

    def test_zmod_start_print_passes_brim(self):
        zc = os.path.join(KLIPPER, "plugins", "zmod-compat", "ad5x.cfg")
        p = self.state()
        p["gcode_macro _PRIME_LINE"]["prime_line"] = 1
        out = render(zc, "START_PRINT", {"EXTRUDER_TEMP": "220",
                                         "BED_TEMP": "60", "BRIM": "5"}, p)
        # With the IFS and no TOOL=: through _ZMOD_PRINT_START (the file's
        # first tool), which passes BRIM= on too
        line = [x.strip() for x in out.splitlines()
                if x.strip().startswith(("PRINT_START", "_ZMOD_PRINT_START"))]
        self.assertEqual(len(line), 1)
        self.assertEqual(parse(line[0])[1].get("BRIM"), "5")
        cmd, params = parse(line[0])
        if cmd == "_ZMOD_PRINT_START":
            p["ifs"]["file_first_tool"] = 1
            out2 = render(zc, cmd, params, p)
            line = [x.strip() for x in out2.splitlines()
                    if x.strip().startswith("PRINT_START")]
            self.assertEqual(len(line), 1)
            self.assertEqual(parse(line[0])[1].get("BRIM"), "5")
            self.assertEqual(parse(line[0])[1].get("TOOL"), "1")
        out = render(zc, "START_PRINT", {"EXTRUDER_TEMP": "220",
                                         "BED_TEMP": "60"}, p)
        self.assertNotIn("BRIM", out)


class StartApi(unittest.TestCase):
    """Plugin API 1.13 (docs/plugin-api.md, "Print start helpers"): the
    PRINT_START helpers the kiln-sequences plugin calls keep their names,
    PRINT_START keeps its settings variables, and _PRINT_START_TOOL passes
    FLUSH= on to IFS_SWAP (nothing extra without it)."""

    HELPERS = {"_PRINT_START_WAIT": AD5X, "_PRINT_START_CHECK": AD5X,
               "_KILN_START_DONE": AD5X, "_CHECK_Z_APPLY": AD5X,
               "_APPLY_Z_OFFSET": AD5X, "_PRINT_START_TOOL": USER}
    SETTINGS = ("mesh_every_print", "adaptive_mesh", "retract",
                "standby_temp", "brush_temp", "z_speed", "z_lift", "box_z",
                "soak_per_degree", "soak_max", "soak_mode", "soak_points")

    def tool(self, **params):
        out = render(USER, "_PRINT_START_TOOL", params, printer_state())
        return [l.strip() for l in out.splitlines() if l.strip()]

    def test_helpers_keep_their_names(self):
        for name, path in self.HELPERS.items():
            self.assertIn("gcode", load_section(path, "gcode_macro " + name),
                          name)
        # _SET_GCODE_OFFSET is Klipper's own, renamed by Kiln's macro
        sec = load_section(AD5X, "gcode_macro SET_GCODE_OFFSET")
        self.assertEqual(sec["rename_existing"].strip(), "_SET_GCODE_OFFSET")
        self.assertIn("variable_drift",
                      load_section(AD5X, "gcode_macro _CHECK_Z_APPLY"))

    def test_settings_variables(self):
        sec = load_section(USER, "gcode_macro PRINT_START")
        for v in self.SETTINGS:
            self.assertIn("variable_" + v, sec, v)

    def test_tool_without_flush_unchanged(self):
        self.assertEqual(self.tool(CHANNEL="3"), ["IFS_SWAP CHANNEL=3"])
        self.assertEqual(self.tool(CHANNEL="3", FLUSH=""),
                         ["IFS_SWAP CHANNEL=3"])

    def test_tool_passes_flush(self):
        self.assertEqual(self.tool(CHANNEL="2", FLUSH="120"),
                         ["IFS_SWAP CHANNEL=2 FLUSH=120"])
        self.assertEqual(self.tool(CHANNEL="2", FLUSH="7.5"),
                         ["IFS_SWAP CHANNEL=2 FLUSH=7.5"])
        self.assertEqual(self.tool(CHANNEL="2", FLUSH="0"),
                         ["IFS_SWAP CHANNEL=2 FLUSH=0"])

    def test_tool_refuses_text_flush(self):
        for bad in ("auto", "-5", "1e3", "[flush]"):
            with self.assertRaises(ActionError, msg=bad):
                self.tool(CHANNEL="2", FLUSH=bad)

    def test_print_start_calls_tool_without_flush(self):
        # PRINT_START itself sets no flush: the swap's own, as before 1.13
        sim = Sim(printer_state(channel=0))
        sim.call(USER, "PRINT_START",
                 {"BED": "60", "EXTRUDER": "220", "TOOL": "0"})
        self.assertIn("IFS_SWAP CHANNEL=1", sim.out)
        self.assertFalse(any("FLUSH=" in l for l in sim.out))


class FanIndexes(unittest.TestCase):
    """M106/M107 (klipper/ad5x/ad5x.cfg): the slicer's aux part fan (P/T 2 and
    101, as stock routes them) goes to [fan_generic chamber_fan] when a
    config defines it (the aux-fan plugin), else is ignored; 102 is
    always ignored, every other index is the part fan."""
    def fan(self, name, params, aux):
        printer = printer_state()
        if aux:
            printer["fan_generic chamber_fan"] = {"speed": 0., "rpm": None}
        out = render(AD5X, name, params, printer)
        return [l.strip() for l in out.splitlines() if l.strip()]

    def test_part_fan(self):
        for aux in (False, True):
            self.assertEqual(self.fan("M106", {"S": "128"}, aux),
                             ["SET_FAN_SPEED FAN=fanM106 SPEED=0.502"])
            self.assertEqual(self.fan("M106", {"P": "0", "S": "255"}, aux),
                             ["SET_FAN_SPEED FAN=fanM106 SPEED=1.0"])
            self.assertEqual(self.fan("M106", {"P": "1", "S": "300"}, aux),
                             ["SET_FAN_SPEED FAN=fanM106 SPEED=1.0"])
            self.assertEqual(self.fan("M107", {}, aux),
                             ["SET_FAN_SPEED FAN=fanM106 SPEED=0"])

    def test_aux_fan_fitted(self):
        for key in ("P", "T"):
            for idx in ("2", "101"):
                self.assertEqual(
                    self.fan("M106", {key: idx, "S": "51"}, True),
                    ["SET_FAN_SPEED FAN=chamber_fan SPEED=0.2"])
                self.assertEqual(
                    self.fan("M106", {key: idx}, True),
                    ["SET_FAN_SPEED FAN=chamber_fan SPEED=1.0"])
                self.assertEqual(self.fan("M107", {key: idx}, True),
                                 ["SET_FAN_SPEED FAN=chamber_fan SPEED=0"])
        # P wins over T, as stock
        self.assertEqual(self.fan("M106", {"T": "0", "P": "2", "S": "255"},
                                  True),
                         ["SET_FAN_SPEED FAN=chamber_fan SPEED=1.0"])

    def test_aux_fan_absent_ignored(self):
        for idx in ("2", "101", "102"):
            self.assertEqual(self.fan("M106", {"P": idx, "S": "255"}, False),
                             [])
            self.assertEqual(self.fan("M107", {"P": idx}, False), [])

    def test_102_always_ignored(self):
        self.assertEqual(self.fan("M106", {"P": "102", "S": "255"}, True), [])
        self.assertEqual(self.fan("M107", {"P": "102"}, True), [])


class MotionReset(unittest.TestCase):
    """Speed after a print (Discord report: the brush very slow until a
    restart). Klipper keeps M220/M221 and SET_VELOCITY_LIMIT/M204 until a
    restart; the slicer's last ACCEL (500 on the first layer) or a speed
    set on the screen carried over. _KILN_MOTION_RESET puts the config's
    back at the start, end and cancel; _PURGE_WIPE and _NOZZLE_BRUSH move
    at the config's limits, the acceleration capped by _KILN_BOX_MOTION
    (layer shifts after colour changes, issue #117 thread), and put the
    caller's back after."""
    CFG = {"max_velocity": 600., "max_accel": 20000.,
           "square_corner_velocity": 9., "minimum_cruise_ratio": .75}
    LIMITS = ("SET_VELOCITY_LIMIT VELOCITY=600.0 ACCEL=20000.0 "
              "SQUARE_CORNER_VELOCITY=9.0 MINIMUM_CRUISE_RATIO=0.75")
    # The brush and the wipe: the config's, at most 5000 mm/s^2 and 5 mm/s
    BOX = ("SET_VELOCITY_LIMIT VELOCITY=600.0 ACCEL=5000.0 "
           "SQUARE_CORNER_VELOCITY=5.0 MINIMUM_CRUISE_RATIO=0.75")
    # What a cancelled first layer leaves
    STALE = ("SET_VELOCITY_LIMIT VELOCITY=600.0 ACCEL=500.0 "
             "SQUARE_CORNER_VELOCITY=9.0 MINIMUM_CRUISE_RATIO=0.75")

    def state(self, loaded=None):
        st = printer_state()
        st["configfile"]["settings"]["printer"] = dict(self.CFG)
        st["toolhead"].update({"max_velocity": 600., "max_accel": 500.,
                               "square_corner_velocity": 9.,
                               "minimum_cruise_ratio": .75})
        if loaded is not None:
            st["ifs_materials"] = {"loaded": loaded}
        return st

    def lines(self, name, params=None, st=None, local=None):
        out = render(AD5X, name, params or {}, st or self.state(), local)
        return [x.strip() for x in out.splitlines() if x.strip()
                and not x.strip().startswith("#")]

    def test_reset_from_config(self):
        self.assertEqual(self.lines("_KILN_MOTION_RESET"),
                         ["M220 S100", "M221 S100", self.LIMITS])

    def test_start_end_cancel_reset_before_moving(self):
        for path, name, first_move in ((USER, "PRINT_START", "G28"),
                                       (AD5X, "PRINT_START", "G28"),
                                       (AD5X, "PRINT_END", "_PARK_END"),
                                       (AD5X, "CANCEL_PRINT",
                                        "_PARK_END CANCEL=1")):
            out = [x.strip() for x in render(
                path, name, {"BED": "60", "EXTRUDER": "220"},
                printer_state()).splitlines()]
            self.assertEqual(out.count("_KILN_MOTION_RESET"), 1, name)
            self.assertLess(out.index("_KILN_MOTION_RESET"),
                            out.index(first_move), (path, name))
            # Before any G1 of its own
            g1 = [i for i, x in enumerate(out) if x.startswith("G1 ")]
            if g1:
                self.assertLess(out.index("_KILN_MOTION_RESET"), g1[0],
                                (path, name))

    def test_start_tells_the_end_fan_the_material(self):
        # KILN_END_FAN's MATERIALS=: a start that names none forgets the
        # last one
        st = printer_state()
        for given in ({}, {"MATERIAL": "ABS"}, {"MATERIAL": 'PLA "x" CF'}):
            for there in (False, True):
                st.pop("gcode_macro _KILN_END_FAN", None)
                if there:
                    st["gcode_macro _KILN_END_FAN"] = {}
                out = [x for x in self.lines_of(USER, given, st)
                       if x.startswith("_KILN_END_FAN")]
                want = given.get("MATERIAL", "").replace('"', "")
                self.assertEqual(out, ['_KILN_END_FAN MATERIAL="%s"' % want]
                                 if there else [])

    def lines_of(self, path, params, st):
        return [x.strip() for x in render(
            path, "PRINT_START", dict(params, BED="60", EXTRUDER="220"),
            st).splitlines()]

    def wrapped(self, out, state):
        """The moves run between the config's limits and the caller's."""
        self.assertEqual(out[0], "SAVE_GCODE_STATE NAME=" + state)
        self.assertEqual(out[1], "M220 S100")
        self.assertEqual(out[2], "_KILN_BOX_MOTION CONFIG=1")
        self.assertEqual(out[-2], self.STALE)
        self.assertEqual(out[-1], "RESTORE_GCODE_STATE NAME=" + state)
        moves = [i for i, x in enumerate(out) if x.startswith("G1 ")]
        self.assertGreater(moves[0], 2)
        self.assertLess(moves[-1], len(out) - 2)

    def strokes(self, out):
        return [x for x in out if x.startswith("G1 X")]

    def test_box_motion(self):
        # CONFIG=1: the config's limits, acceleration and corner speed
        # capped; without it the limits in effect (here the stale 500)
        self.assertEqual(self.lines("_KILN_BOX_MOTION", {"CONFIG": "1"}),
                         [self.BOX])
        self.assertEqual(self.lines("_KILN_BOX_MOTION"), [
            "SET_VELOCITY_LIMIT VELOCITY=600.0 ACCEL=500.0 "
            "SQUARE_CORNER_VELOCITY=5.0 MINIMUM_CRUISE_RATIO=0.75"])
        # 0: no cap; a lower setting in local.cfg wins
        self.assertEqual(self.lines(
            "_KILN_BOX_MOTION", {"CONFIG": "1"},
            local={"_KILN_BOX_MOTION": {"accel": 0,
                                        "square_corner_velocity": 0}}),
            [self.LIMITS])
        self.assertEqual(self.lines(
            "_KILN_BOX_MOTION", {"CONFIG": "1"},
            local={"_KILN_BOX_MOTION": {"accel": 3000}}),
            [self.BOX.replace("5000.0", "3000.0")])
        # Never above the config's max_accel
        st = self.state()
        st["configfile"]["settings"]["printer"]["max_accel"] = 4000.
        self.assertEqual(self.lines("_KILN_BOX_MOTION", {"CONFIG": "1"},
                                    st),
                         [self.BOX.replace("5000.0", "4000.0")])

    def test_wipe_wrapped(self):
        out = self.lines("_PURGE_WIPE")
        self.wrapped(out, "_purge_wipe")
        self.assertEqual([x for x in out if x.startswith("G1")],
                         ["G1 Y220.0 F12000", "G1 Y229.0 F3000",
                          "G1 Y220.0 F12000", "G1 Y229.0 F3000",
                          "G1 Y220.0 F12000"])

    def test_brush_one_pass_is_stock(self):
        out = self.lines("_NOZZLE_BRUSH")
        self.wrapped(out, "_nozzle_brush")
        self.assertEqual([x for x in out if x.startswith("G1")],
                         ["G1 Y220.0 F3000", "G1 X78.0 F12000",
                          "G1 Y229.0 F3000", "G1 X65.0 F12000",
                          "G1 X73.0", "G1 X65.0", "G1 X73.0", "G1 X65.0",
                          "G1 X78.0", "G1 Y220.0"])

    def test_brush_passes(self):
        one = len(self.strokes(self.lines("_NOZZLE_BRUSH")))
        per = 6
        cases = (
            ({}, None, None, 1),
            ({"PASSES": "3"}, None, None, 3),
            ({"PASSES": "0"}, None, None, 1),
            ({"PASSES": "9"}, None, None, 5),
            ({}, {"passes": 2}, None, 2),
            # By the loaded slot's type, either case
            ({}, {"material_passes": {"PETG": 2}}, {"type": "petg"}, 2),
            ({}, {"material_passes": {"petg": 3}}, {"type": "PETG"}, 3),
            ({}, {"material_passes": {"PETG": 2}}, {"type": "PLA"}, 1),
            ({}, {"material_passes": {"PETG": 2}}, {"type": ""}, 1),
            ({}, {"material_passes": {"PETG": 2}}, {"type": None}, 1),
            # PASSES= wins
            ({"PASSES": "1"}, {"material_passes": {"PETG": 2}},
             {"type": "PETG"}, 1),
        )
        for params, local, loaded, n in cases:
            st = self.state(loaded)
            out = self.lines("_NOZZLE_BRUSH", params, st,
                             {"_NOZZLE_BRUSH": local} if local else None)
            self.assertEqual(len(self.strokes(out)), one + per * (n - 1),
                             (params, local, loaded))
            self.wrapped(out, "_nozzle_brush")

    def test_brush_without_ifs_materials(self):
        st = self.state()
        self.assertNotIn("ifs_materials", st)
        out = self.lines("_NOZZLE_BRUSH", {}, st,
                         {"_NOZZLE_BRUSH": {"material_passes": {"PETG": 2}}})
        self.assertEqual(len(self.strokes(out)), 7)
        # No slot loaded
        out = self.lines("_NOZZLE_BRUSH", {}, self.state(None) | {
            "ifs_materials": {"loaded": None}},
            {"_NOZZLE_BRUSH": {"material_passes": {"PETG": 2}}})
        self.assertEqual(len(self.strokes(out)), 7)



class PurgeBoxClamp(unittest.TestCase):
    """The purge box spot stays 1 mm or more inside stepper_y's
    position_max (232: Y 231 at most), with a console line when held back
    (layer shifts after colour changes, issue #117 thread)."""

    def box(self, trash=None, unit_y=0., ymax=232.):
        st = printer_state()
        st["configfile"]["settings"]["stepper_y"]["position_max"] = ymax
        if trash is not None:
            st["save_variables"]["variables"]["trash_offset"] = trash
        st["gcode_macro _AD5X_UNIT"] = {"x_offset": 0.5, "y_offset": unit_y}
        out = [x.strip() for x in render(AD5X, "_PURGE_BOX_POS", {},
                                         st).splitlines() if x.strip()]
        vals = {}
        for line in out:
            cmd, p = parse(line)
            if cmd == "SET_GCODE_VARIABLE":
                vals[p["VARIABLE"]] = float(p["VALUE"])
        return vals, [x for x in out if x.startswith("RESPOND")]

    def test_inside_unchanged(self):
        for trash, unit_y, y in ((None, 0., 229.), (None, 1.1, 230.1),
                                 ({"x": 0., "y": 2.}, 0., 231.),
                                 ({"x": 0., "y": -14.}, 3., 215.)):
            vals, notes = self.box(trash, unit_y)
            self.assertAlmostEqual(vals["y"], y, msg=(trash, unit_y))
            self.assertAlmostEqual(vals["dy"], y - 229.)
            self.assertEqual(notes, [])

    def test_clamped_with_note(self):
        vals, notes = self.box(None, 2.6)
        self.assertAlmostEqual(vals["y"], 231.)
        self.assertAlmostEqual(vals["dy"], 2.)
        self.assertAlmostEqual(vals["x"], 53.)
        self.assertEqual(len(notes), 1)
        self.assertIn("231.6", notes[0])
        self.assertIn("Y 231.0", notes[0])
        # A shorter Y travel (local.cfg): 1 mm inside it
        vals, notes = self.box({"x": 0., "y": 2.}, 0., ymax=230.5)
        self.assertAlmostEqual(vals["y"], 229.5)
        self.assertEqual(len(notes), 1)

if __name__ == "__main__":
    sys.exit(not unittest.main(exit=False, verbosity=1).result.wasSuccessful())
