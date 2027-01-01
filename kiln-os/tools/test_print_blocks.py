#!/usr/bin/env python3
"""Test the print start and end pieces of plugin API 1.19 that a print
sequence of the user's own calls (the kiln-sequences plugin's blocks, a
local.cfg PRINT_START or PRINT_END), in klipper/ad5x/ad5x.cfg:

- the bed-edge scrub on its own: KILN_EDGE_PROBE, KILN_EDGE_SCRUB and
  the moves both it and the factory start's _CHECK_Z run
  (_KILN_EDGE_SCRUB_MOVES). _CHECK_Z sends exactly what it sent before
  (v1.2.2-rc1, the lines below); KILN_EDGE_SCRUB refuses outside a print,
  without an edge probe in this print and when the last probe was
  elsewhere, and takes the nozzle-hit guard off for the scrub;
- KILN_POWER_OFF_WHEN_COOL and its check every 10 s
  (_KILN_POWER_OFF_CHECK): waits for the print to complete, never while
  paused, forgets it on a cancel, an error or a new print (CANCEL_PRINT
  cancels it at once), waits for the nozzle (heater off, below TEMP,
  Klipper idle), gives up after TIMEOUT,
  then asks Moonraker to shut down (shutdown_machine).

usage: test_print_blocks.py

No Klipper needed: the macros run in test_print_start.py's Sim (jinja2,
Klipper's delimiters; SET_GCODE_VARIABLE changes the printer state the next
macro reads; one second of print time per command).
"""
import os
import sys
import unittest

from jinja2.sandbox import SandboxedEnvironment

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.dont_write_bytecode = True
import test_print_start as tps  # noqa: E402
from test_print_temps import ActionError, load_section  # noqa: E402

AD5X = tps.AD5X
EDGE = {"x": 60., "y": -3., "z": 0.137}

# _CHECK_Z's lines in v1.2.2-rc1, with the probe at the edge at Z 0.137,
# probe z_offset 0 and the centre at 0.137 (the saved centre 0): the stock
# path (no MESH). The mesh paths are the same up to "_PRINT_START_CHECK"
# after "M106 S0".
CHECK_Z_BEFORE = [
    '_KILN_START_DONE RESET=1',
    'SET_GCODE_VARIABLE MACRO=_KILN_START_DONE VARIABLE=mesh VALUE=-1.0',
    'SET_GCODE_VARIABLE MACRO=_KILN_START_DONE VARIABLE=line VALUE=-1.0',
    '_PRINT_STATUS MSG="Checking Z"',
    'G90',
    'G1 Z5 F800',
    'G1 X60 Y-3 F30000',
    'WEIGHT_TARE',
    'PROBE',
    '_CHECK_Z_SCRUB MESH=0 ADAPTIVE=0',
    '_PRINT_START_CHECK',
    '_PRINT_STATUS MSG="Cleaning nozzle on the bed edge"',
    'M106 S255',
    'G1 X60 Y-3 F12000',
    'G1 Z0.437 F1000',
    'G1 X130 F1200',
    'G1 X150 F1200',
    'G1 Z0.23700000000000002 F1000',
    'M104 S140',
    'G4 P2000',
    'G1 Z5 F6000',
    '_PRINT_START_WAIT HEATER=extruder',
    'M106 S0',
    '_PRINT_START_CHECK',
    '_PRINT_STATUS MSG="Checking Z"',
    'G1 X107.5 Y107.5 F30000',
    'WEIGHT_TARE',
    'PROBE',
    '_CHECK_Z_APPLY',
    'BED_MESH_PROFILE LOAD=default',
    'RESPOND MSG="Z before print: stock, centre +0.137 mm, not applied '
    '(as stock)"',
    'SET_GCODE_VARIABLE MACRO=_CHECK_Z_APPLY VARIABLE=drift VALUE=0',
    '_APPLY_Z_OFFSET DRIFT=0',
    '_SET_GCODE_OFFSET Z=0.0 MOVE=1',
    'RESPOND MSG="Z offset for this print: 0.000 mm (unit.cfg z_offset '
    '0.000)"',
    'G1 Z5 F800',
]
# BED_MESH_CALIBRATE's touch at the centre and Klipper's mesh; these tests'
# last probe was at the edge: height not known, 5 as before
def mesh_run(more):
    return ['_KILN_MESH_Z Z=5.0', 'G1 X107.5 Y107.5 F3000.0',
            'PROBE SAMPLES=1', '_KILN_MESH_RUN LIFT_SPEED=10' + more,
            'RESPOND MSG="Bed height not known: the nozzle travels at Z '
            '5.00 between the mesh points"', '_KILN_MESH_Z Z=5.0',
            '_BED_MESH_CALIBRATE_BASE HORIZONTAL_MOVE_Z=5.000 '
            'LIFT_SPEED=10' + more]


# The mesh paths after the scrub's "_PRINT_START_CHECK" (the mesh mark's
# value is the print's time, one second a command here: left out)
MESH_TAIL = {
    "1": ['_PRINT_STATUS MSG="Bed mesh: whole bed"', 'BED_MESH_CALIBRATE',
          'G90', 'WEIGHT_TARE'] + mesh_run('') + ['G1 Z5 F800',
          'G1 X107.5 Y107.5 F30000', 'WEIGHT_TARE', 'PROBE',
          'SAVE_VARIABLE VARIABLE=ad5x_center_kept VALUE=', '_SAVE_CENTER_Z',
          'SAVE_VARIABLE VARIABLE=ad5x_center_z VALUE=',
          '_KILN_MESH_Z Z=5.0',
          '_KILN_START_DONE STEP=mesh',
          'SET_GCODE_VARIABLE MACRO=_KILN_START_DONE VARIABLE=mesh VALUE=',
          '_APPLY_Z_OFFSET', '_SET_GCODE_OFFSET Z=0.0 MOVE=1',
          'RESPOND MSG="Z offset for this print: 0.000 mm (unit.cfg '
          'z_offset 0.000)"'],
    "adaptive": ['_PRINT_STATUS MSG="Bed mesh: print area"',
                 'BED_MESH_CALIBRATE ADAPTIVE=1', 'G90',
                 # no object labels in this file: the bed stands in
                 'RESPOND MSG="No object labels: meshing the whole bed for '
                 'now only, the saved default mesh stays as it was"',
                 'EXCLUDE_OBJECT_DEFINE RESET=1',
                 'EXCLUDE_OBJECT_DEFINE NAME=_KILN_WHOLE_BED POLYGON='
                 '[[0.0,0.0],[215.0,0.0],[215.0,215.0],[0.0,215.0]]',
                 'WEIGHT_TARE'] + mesh_run(' ADAPTIVE=1') + [
                 'EXCLUDE_OBJECT_DEFINE RESET=1', '_KILN_MESH_Z Z=5.0',
                 '_KILN_START_DONE STEP=mesh',
                 'SET_GCODE_VARIABLE MACRO=_KILN_START_DONE VARIABLE=mesh '
                 'VALUE=',
                 '_APPLY_Z_OFFSET', '_SET_GCODE_OFFSET Z=0.0 MOVE=1',
                 'RESPOND MSG="Z offset for this print: 0.000 mm (unit.cfg '
                 'z_offset 0.000)"'],
}
# What 1.19 adds to _CHECK_Z's lines, and v1.3.1 (when this start began,
# for zmod-compat's BED_MESH_PROFILE LOAD=auto), nothing else
ADDED = ("_KILN_EDGE_SCRUB_MOVES ", "_KILN_LEAVE_BOX",
         "SET_GCODE_VARIABLE MACRO=_KILN_START_DONE VARIABLE=start ",
         "SET_GCODE_VARIABLE MACRO=_KILN_START_DONE VARIABLE=probe ")


def state(printing=True, guard=None):
    st = tps.printer_state(ifs=False, soak=True)
    st["probe"]["last_probe_position"] = dict(EDGE)
    st["print_stats"]["state"] = "printing" if printing else "standby"
    st["print_stats"]["total_duration"] = 100.
    if guard is not None:
        st["ad5x_nozzle_guard"] = {"armed": guard}
    return st


def scrub_lines(out):
    """The scrub's own moves out of a run's lines."""
    i = out.index("M106 S255")
    return out[i:out.index("M106 S0", i) + 1]


class CheckZUnchanged(unittest.TestCase):
    def run_check_z(self, params):
        sim = tps.Sim(state())
        sim.call(AD5X, "_CHECK_Z", params)
        return sim.out

    def test_stock_path_same_lines(self):
        out = self.run_check_z({})
        self.assertEqual([x for x in out if not x.startswith(ADDED)],
                         CHECK_Z_BEFORE)
        # The additions: the start's time, the probe mark reset and the
        # scrub's macro call
        self.assertEqual([x for x in out if x.startswith(ADDED)], [
            "SET_GCODE_VARIABLE MACRO=_KILN_START_DONE VARIABLE=start "
            "VALUE=101.0",
            "SET_GCODE_VARIABLE MACRO=_KILN_START_DONE VARIABLE=probe "
            "VALUE=-1.0", "_KILN_EDGE_SCRUB_MOVES Z=0.137"])

    def test_mesh_paths_same_until_the_mesh(self):
        for name, params in (("1", {"MESH": "1"}),
                             ("adaptive", {"MESH": "1", "ADAPTIVE": "1"})):
            out = [x for x in self.run_check_z(params)
                   if not x.startswith(ADDED)]
            head = CHECK_Z_BEFORE[:CHECK_Z_BEFORE.index("M106 S0") + 2]
            head = [x.replace("MESH=0 ADAPTIVE=0", "MESH=1 ADAPTIVE=%d" % (
                name == "adaptive")) for x in head]
            self.assertEqual(out[:len(head)], head, name)
            tail = [x.split("VALUE=")[0] + "VALUE="
                    if "VARIABLE=mesh VALUE=" in x
                    or x.startswith("SAVE_VARIABLE") else x
                    for x in out[len(head):]]
            self.assertEqual(tail, MESH_TAIL[name], name)


class EdgeScrub(unittest.TestCase):
    def scrub(self, st):
        sim = tps.Sim(st)
        sim.call(AD5X, "KILN_EDGE_SCRUB", {})
        return sim

    def probed(self, **kw):
        """A print that ran KILN_EDGE_PROBE (its mark set) at 100 s."""
        st = state(**kw)
        sim = tps.Sim(st)
        sim.call(AD5X, "KILN_EDGE_PROBE", {})
        return st, sim.out

    def test_probe_at_the_edge_and_mark(self):
        st, out = self.probed()
        self.assertEqual(out[:6], ["G90", "G1 Z5 F800", "_KILN_LEAVE_BOX",
                                   "G1 X60 Y-3 F30000", "WEIGHT_TARE", "PROBE"])
        mark = st["gcode_macro _KILN_START_DONE"]["probe"]
        self.assertGreater(mark, 100.)
        # Outside a print the mark is none
        st, _ = self.probed(printing=False)
        self.assertEqual(st["gcode_macro _KILN_START_DONE"]["probe"], -1.)

    def test_scrub_moves_as_check_z(self):
        st, _ = self.probed()
        sim = self.scrub(st)
        check = tps.Sim(state())
        check.call(AD5X, "_CHECK_Z", {})
        self.assertEqual(scrub_lines(sim.out), scrub_lines(check.out))
        self.assertIn("Cleaning nozzle on the bed edge", sim.msgs)
        self.assertEqual(sim.out.count("_PRINT_START_CHECK"), 2)
        self.assertNotIn("NOZZLE_GUARD ARM=0", sim.out)
        # Cooled to 140 at Z5, part fan off at the end
        self.assertIn("M104 S140", sim.out)
        self.assertEqual(sim.out[-2:], ["M106 S0", "_PRINT_START_CHECK"])
        self.assertEqual(sim.printer["toolhead"]["position"]["z"], 5.)

    def test_scrub_height_from_the_probe(self):
        st, _ = self.probed()
        st["probe"]["last_probe_position"]["z"] = 0.5
        st["configfile"]["settings"]["probe"]["z_offset"] = -0.25
        out = self.scrub(st).out
        self.assertIn("G1 Z0.55 F1000", out)
        self.assertIn("G1 Z0.35 F1000", out)

    def refused(self, st, words):
        with self.assertRaises(ActionError) as cm:
            self.scrub(st)
        self.assertIn(words, str(cm.exception))
        self.assertTrue(str(cm.exception).startswith("KILN_EDGE_SCRUB: "))

    def test_refused_outside_a_print(self):
        st, _ = self.probed()
        for s in ("standby", "paused", "complete", "cancelled"):
            st["print_stats"]["state"] = s
            self.refused(st, "only in a print (now %s)" % s)

    def test_refused_without_edge_probe(self):
        self.refused(state(), "no bed-edge probe in this print")
        # The start's RESET forgets it
        st, _ = self.probed()
        tps.Sim(st).call(AD5X, "_KILN_START_DONE", {"RESET": "1"})
        self.refused(st, "no bed-edge probe in this print")

    def test_refused_mark_from_an_earlier_print(self):
        # A mark later than this print's time: an earlier print's
        st, _ = self.probed()
        st["print_stats"]["total_duration"] = 20.
        self.refused(st, "no bed-edge probe in this print")

    def test_refused_last_probe_elsewhere(self):
        st, _ = self.probed()
        st["probe"]["last_probe_position"].update({"x": 107.5, "y": 107.5})
        self.refused(st, "the last probe was at X107.5 Y107.5, not the bed "
                         "edge")
        st["probe"]["last_probe_position"].update({"x": 60.4, "y": -2.6})
        self.scrub(st)

    def test_guard_off_during_scrub(self):
        st, _ = self.probed(guard=True)
        out = self.scrub(st).out
        off, on = out.index("NOZZLE_GUARD ARM=0"), out.index(
            "NOZZLE_GUARD ARM=1")
        self.assertLess(off, out.index("M106 S255"))
        self.assertGreater(on, out.index("M106 S0"))
        st, _ = self.probed(guard=False)
        self.assertFalse(any(x.startswith("NOZZLE_GUARD")
                             for x in self.scrub(st).out))

    def test_moves_need_z(self):
        with self.assertRaises(ActionError):
            tps.render(AD5X, "_KILN_EDGE_SCRUB_MOVES", {}, state())


class Machine:
    """Runs KILN_POWER_OFF_WHEN_COOL and _KILN_POWER_OFF_CHECK: their
    variables as Klipper's gcode_macro keeps them, the remote method calls
    and the other lines recorded."""
    NAME = "KILN_POWER_OFF_WHEN_COOL"

    def __init__(self, ps_state="printing", relay=False):
        sec = load_section(AD5X, "gcode_macro " + self.NAME)
        self.vars = {k[9:]: tps.ast.literal_eval(v) for k, v in sec.items()
                     if k.startswith("variable_")}
        self.printer = {
            "print_stats": {"state": ps_state, "total_duration": 500.},
            "extruder": {"target": 0., "temperature": 210.},
            "idle_timeout": {"state": "Ready"},
            "configfile": {"settings": {
                "heater_fan heat_fan": {"heater_temp": 50.}}},
            "ad5x_plugins": {"enabled": ["power-relay"] if relay else []},
            "gcode_macro " + self.NAME: self.vars,
        }
        self.calls, self.lines, self.timer = [], [], None

    def call(self, name, params=None):
        sec = load_section(AD5X, "gcode_macro " + name)
        ctx = {k[9:]: tps.ast.literal_eval(v) for k, v in sec.items()
               if k.startswith("variable_")}
        if name == self.NAME:
            ctx.update(self.vars)
        ctx.update({"params": params or {}, "printer": self.printer,
                    "action_raise_error": tps.raise_error,
                    "action_call_remote_method":
                        lambda m, **kw: self.calls.append(m) or ""})
        env = SandboxedEnvironment('{%', '%}', '{', '}')
        out = env.from_string(sec["gcode"]).render(ctx)
        for line in out.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            cmd, p = tps.parse(line)
            if cmd == "SET_GCODE_VARIABLE":
                self.assertEqual(p["MACRO"], self.NAME)
                self.assertIn(p["VARIABLE"], self.vars)
                self.vars[p["VARIABLE"]] = tps.ast.literal_eval(p["VALUE"])
            elif cmd == "UPDATE_DELAYED_GCODE":
                self.assertEqual(p["ID"], "_KILN_POWER_OFF_TICK")
                self.timer = float(p["DURATION"]) or None
            else:
                self.lines.append(line)

    def assertEqual(self, a, b):
        assert a == b, (a, b)

    def assertIn(self, a, b):
        assert a in b, (a, b)

    def tick(self):
        """The delayed_gcode firing (it only calls the check)."""
        assert self.timer == 10., self.timer
        self.timer = None
        self.call("_KILN_POWER_OFF_CHECK")

    def ticks(self, n):
        for _ in range(n):
            if self.timer is None:
                return
            self.tick()


class PowerOff(unittest.TestCase):
    def test_tick_calls_the_check(self):
        sec = load_section(AD5X, "delayed_gcode _KILN_POWER_OFF_TICK")
        self.assertEqual(sec["gcode"].strip(), "_KILN_POWER_OFF_CHECK")
        self.assertNotIn("initial_duration", sec)
        self.assertIn("description", load_section(
            AD5X, "gcode_macro KILN_POWER_OFF_WHEN_COOL"))

    def test_print_end_completes_cools_then_off(self):
        m = Machine()
        m.call(m.NAME)
        self.assertEqual((m.vars["armed"], m.vars["phase"], m.vars["temp"],
                          m.vars["timeout"], m.timer),
                         (1, "print", 50., 3600, 10.))
        self.assertIn("after the print, once the nozzle is below 50.0 C",
                      m.lines[0])
        self.assertIn("no power-relay plugin", m.lines[1])
        # Still the end of the print, then paused: waits, never off
        for st in ("printing", "paused", "paused"):
            m.printer["print_stats"]["state"] = st
            m.printer["print_stats"]["total_duration"] += 10
            m.tick()
            self.assertEqual((m.vars["phase"], m.timer), ("print", 10.))
        m.printer["print_stats"]["state"] = "complete"
        m.tick()
        self.assertEqual(m.vars["phase"], "cooling")
        # Hot: waits, counting
        m.printer["extruder"]["temperature"] = 120.
        m.ticks(3)
        self.assertEqual((m.vars["waited"], m.calls), (30, []))
        # Below TEMP but the heater on, or Klipper busy: waits
        m.printer["extruder"].update({"temperature": 45., "target": 200.})
        m.tick()
        m.printer["extruder"]["target"] = 0.
        m.printer["idle_timeout"]["state"] = "Printing"
        m.tick()
        self.assertEqual(m.calls, [])
        m.printer["idle_timeout"]["state"] = "Idle"
        m.tick()
        self.assertEqual(m.calls, ["shutdown_machine"])
        self.assertEqual((m.vars["armed"], m.vars["phase"], m.timer),
                         (0, "", None))
        self.assertIn("switching the printer off", m.lines[-1])

    def test_armed_idle_cools_at_once(self):
        m = Machine("complete", relay=True)
        m.call(m.NAME, {"TEMP": "60", "TIMEOUT": "600"})
        self.assertEqual((m.vars["phase"], m.vars["temp"],
                          m.vars["timeout"]), ("cooling", 60., 600))
        self.assertEqual(len(m.lines), 1)       # no relay warning
        self.assertIn("once the nozzle is below 60.0 C; not cool within "
                      "10 min, it stays on", m.lines[0])
        m.printer["extruder"]["temperature"] = 59.
        m.tick()
        self.assertEqual(m.calls, ["shutdown_machine"])

    def test_cancel_error_or_cleared_print_forgets(self):
        for st in ("cancelled", "error", "standby"):
            m = Machine()
            m.call(m.NAME)
            m.printer["print_stats"]["state"] = st
            m.tick()
            self.assertEqual((m.vars["armed"], m.timer), (0, None), st)
            self.assertIn("did not complete (%s)" % st, m.lines[-1])
            m.printer["extruder"]["temperature"] = 20.
            self.assertEqual(m.calls, [])

    def test_new_print_forgets(self):
        # While waiting for the end: the print's time restarted
        m = Machine()
        m.call(m.NAME)
        m.printer["print_stats"]["total_duration"] = 3.
        m.tick()
        self.assertEqual((m.vars["armed"], m.timer), (0, None))
        self.assertIn("a new print started", m.lines[-1])
        # While cooling
        m = Machine("complete")
        m.call(m.NAME)
        m.printer["print_stats"]["state"] = "printing"
        m.printer["extruder"]["temperature"] = 20.
        m.tick()
        self.assertEqual((m.vars["armed"], m.calls), (0, []))
        self.assertIn("a print started", m.lines[-1])

    def test_gives_up_after_timeout(self):
        m = Machine("complete")
        m.call(m.NAME, {"TIMEOUT": "60"})
        m.printer["extruder"].update({"temperature": 180., "target": 180.})
        m.ticks(10)
        self.assertEqual((m.vars["armed"], m.timer, m.calls), (0, None, []))
        self.assertIn("RESPOND TYPE=error", m.lines[-1])
        self.assertIn("still at 180.0 C (target 180) after 1 min",
                      m.lines[-1])

    def test_cancel_command(self):
        m = Machine()
        m.call(m.NAME, {"CANCEL": "1"})
        self.assertIn("not armed", m.lines[-1])
        m.call(m.NAME)
        m.call(m.NAME, {"CANCEL": "1"})
        self.assertEqual((m.vars["armed"], m.vars["phase"], m.timer),
                         (0, "", None))
        self.assertIn("cancelled, the printer stays on", m.lines[-1])

    def test_bad_values_refused(self):
        for params, words in (
                ({"TEMP": "40"}, "outside 50-100 C (the hotend fan stops "
                                 "below 50 C)"),
                ({"TEMP": "120"}, "outside 50-100 C"),
                ({"TEMP": "[temp]"}, "is not a temperature"),
                ({"TIMEOUT": "10"}, "outside 60-86400 s"),
                ({"TIMEOUT": "1.5"}, "not a whole number of seconds"),
                ({"TIMEOUT": "-5"}, "not a whole number of seconds")):
            m = Machine()
            with self.assertRaises(ActionError, msg=params) as cm:
                m.call(m.NAME, params)
            self.assertIn(words, str(cm.exception), params)
            self.assertEqual((m.vars["armed"], m.timer), (0, None))

    def test_cancel_print_cancels_it(self):
        m = Machine()
        m.call(m.NAME)
        st = tps.printer_state()
        for armed in (0, 1):
            st["gcode_macro " + m.NAME] = {"armed": armed}
            out = [l.strip() for l in tps.render(
                AD5X, "CANCEL_PRINT", {}, st).splitlines() if l.strip()
                and not l.strip().startswith("#")]
            sent = [l for l in out if l.startswith(m.NAME)]
            self.assertEqual(sent, [m.NAME + " CANCEL=1"] if armed else [])
            if armed:
                # after the cancel itself and the park (only the print
                # top's STOP=1 may follow: Discord report #15)
                for before in ("_CANCEL_PRINT_BASE", "_PARK_END CANCEL=1"):
                    self.assertLess(out.index(before), out.index(sent[0]))
                self.assertEqual(
                    out[out.index(sent[0]) + 1:], ["_KILN_PRINT_TOP STOP=1"])
        cmd, params = tps.parse(sent[0])
        m.call(cmd, params)
        self.assertEqual((m.vars["armed"], m.vars["phase"], m.timer),
                         (0, "", None))
        self.assertIn("cancelled, the printer stays on", m.lines[-1])

    def test_fan_temperature_from_the_config(self):
        m = Machine()
        m.printer["configfile"]["settings"]["heater_fan heat_fan"][
            "heater_temp"] = 45.
        m.call(m.NAME, {"TEMP": "45"})
        self.assertEqual(m.vars["temp"], 45.)
        m = Machine()
        m.call(m.NAME)
        self.assertEqual(m.vars["temp"], 50.)


if __name__ == "__main__":
    sys.exit(not unittest.main(exit=False, verbosity=1).result.wasSuccessful())
