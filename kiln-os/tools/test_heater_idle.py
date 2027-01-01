#!/usr/bin/env python3
"""Test the idle timeout macros in klipper/ad5x/ad5x.cfg (_IDLE_HEATERS_OFF,
_HEATER_IDLE_TICK, HEATER_IDLE_TIMEOUT).

usage: test_heater_idle.py

No Klipper needed: the sections are read from ad5x.cfg, the Jinja is rendered
with jinja2 (sandboxed, as Klipper does), and the commands are run by a small
model of the parts that matter: a macro's template is rendered whole before
its commands run, a macro call renders the called template at call time, a
delayed_gcode repeats for the duration it sets from inside its own run, and
SAVE_VARIABLE, SET_IDLE_TIMEOUT and the heater targets are kept in memory.
The model does not show the G-code mutex; both paths run one at a time here,
as they do under the mutex in Klipper.
"""
import ast
import os
import re
import sys
import unittest

from jinja2.sandbox import SandboxedEnvironment

HERE = os.path.dirname(os.path.abspath(__file__))
CFG = os.path.join(os.path.dirname(HERE), "klipper", "ad5x", "ad5x.cfg")


def load_sections(path):
    """name -> {key: text}; top-level comments skipped, indented lines are
    the continuation of the key above (Klipper's config layout)."""
    secs = {}
    cur = key = None
    with open(path) as f:
        for raw in f:
            line = raw.rstrip("\n")
            if line.startswith("["):
                cur = line.strip()[1:-1].strip()
                secs[cur] = {}
                key = None
            elif not line.strip() or line.startswith("#") or cur is None:
                continue
            elif line[0].isspace():
                if key is not None:
                    secs[cur][key] += "\n" + line.strip()
            else:
                m = re.match(r"([A-Za-z_]\w*):\s?(.*)$", line)
                if m:
                    key = m.group(1)
                    secs[cur][key] = m.group(2).strip()
    for sec in secs.values():
        for key in sec:
            sec[key] = sec[key].strip()
    return secs


class ActionError(Exception):
    pass


class Sim:
    def __init__(self, secs):
        self.secs = secs
        # Klipper's delimiters (gcode_macro.py): {% %} blocks, { } values
        self.env = SandboxedEnvironment('{%', '%}', '{', '}')
        self.env.globals["action_raise_error"] = self._raise
        self.now = 0.
        self.commands = []          # what the printer did, in order
        self.messages = []          # RESPOND MSG texts
        self.macros = {}            # name -> variables
        self.templates_all = [n.partition(" ")[2] for n in secs
                              if n.startswith("gcode_macro ")]
        self.templates = {}         # name -> gcode template
        self.delayed = {}           # name -> dict
        self.saved = {}             # save_variables
        self.print_state = "standby"
        self.ifs_busy = False
        self.idle = {"state": "Ready", "idle_timeout": 1800.}
        self.heaters = {"extruder": 0., "heater_bed": 0.}
        for name, s in secs.items():
            kind, _, ident = name.partition(" ")
            if kind == "gcode_macro":
                self.templates[ident] = s.get("gcode", "")
                self.macros[ident] = {k[9:]: ast.literal_eval(v)
                                      for k, v in s.items()
                                      if k.startswith("variable_")}
            elif kind == "delayed_gcode" and ident == "_HEATER_IDLE_TICK":
                # only the timer under test; the others are not modelled
                self.templates[ident] = s.get("gcode", "")
                self.delayed[ident] = {
                    "duration": float(s.get("initial_duration", 0)),
                    "next": None, "inside": False, "repeat": False}
        # Klipper starts the delayed_gcodes with initial_duration at ready
        for d in self.delayed.values():
            if d["duration"]:
                d["next"] = self.now + d["duration"]

    @staticmethod
    def _raise(msg):
        raise ActionError(msg)

    def context(self):
        p = {
            "print_stats": {"state": self.print_state},
            "idle_timeout": dict(self.idle),
            "extruder": {"target": self.heaters["extruder"]},
            "heater_bed": {"target": self.heaters["heater_bed"]},
            "ifs": {"busy": self.ifs_busy},
            "save_variables": {"variables": dict(self.saved)},
        }
        for name in self.templates_all:
            p["gcode_macro " + name] = dict(self.macros.get(name, {}))
        return p

    def render(self, template, params=None):
        return self.env.from_string(template).render(
            printer=self.context(), params=params or {})

    @staticmethod
    def _args(text):
        return {k: v.strip('"') for k, v in
                re.findall(r'(\w+)=("[^"]*"|\S*)', text)}

    def run(self, script):
        """Render the whole script, then run its lines (as Klipper does)."""
        for line in self.render(script).split("\n"):
            line = line.strip()
            if line:
                self.command(line)

    def command(self, line):
        name, _, rest = line.partition(" ")
        args = self._args(rest)
        self.commands.append(name)
        if name == "SET_GCODE_VARIABLE":
            self.macros[args["MACRO"]][args["VARIABLE"]] = \
                ast.literal_eval(args["VALUE"])
        elif name == "SAVE_VARIABLE":
            self.saved[args["VARIABLE"]] = ast.literal_eval(args["VALUE"])
        elif name == "SET_IDLE_TIMEOUT":
            self.idle["idle_timeout"] = float(args["TIMEOUT"])
        elif name == "SET_HEATER_TEMPERATURE":
            self.heaters[args["HEATER"]] = float(args["TARGET"])
        elif name == "TURN_OFF_HEATERS":
            self.heaters = {k: 0. for k in self.heaters}
        elif name == "UPDATE_DELAYED_GCODE":
            d = self.delayed[args["ID"]]
            d["duration"] = float(args["DURATION"])
            if d["inside"]:
                d["repeat"] = d["duration"] != 0.
            else:
                d["next"] = self.now + d["duration"] if d["duration"] else None
        elif name == "RESPOND":
            self.messages.append(args["MSG"])
        elif name in ("M18", "M84"):
            pass
        elif name in self.templates:
            self.run_macro(name, rest)
        else:
            raise AssertionError("unknown command: %s" % (line,))

    def run_macro(self, name, rest=""):
        self.commands.append("macro:" + name)
        self.run(self._template_for(name, rest))

    def _template_for(self, name, rest):
        params = {k.upper(): v for k, v in self._args(rest).items()}
        return self.render(self.templates[name], params)

    def advance(self, t):
        """Run the delayed_gcodes due up to time t, as the reactor does."""
        while True:
            due = [(d["next"], n) for n, d in self.delayed.items()
                   if d["next"] is not None and d["next"] <= t]
            if not due:
                break
            when, name = min(due)
            d = self.delayed[name]
            self.now = when
            d["inside"], d["repeat"] = True, False
            try:
                self.run(self.render(self.templates[name]))
            finally:
                d["inside"] = False
            d["next"] = self.now + d["duration"] if d["repeat"] else None
        self.now = t

    def idle_fire(self, t):
        """Klipper's idle_timeout firing: state Printing while its gcode runs."""
        self.advance(t)
        self.idle["state"] = "Printing"
        try:
            self.run_macro("_IDLE_HEATERS_OFF")
        finally:
            self.idle["state"] = "Idle"


SECS = load_sections(CFG)


def new_sim(saved=None):
    sim = Sim(SECS)
    if saved is not None:
        sim.saved = dict(saved)
    return sim


class HeaterIdleTest(unittest.TestCase):

    def test_default_is_stock(self):
        """Default: 30 min (1800 s), and the stock action only gets the
        print/IFS/heater checks in front of TURN_OFF_HEATERS and M18."""
        self.assertEqual(SECS["idle_timeout"]["timeout"], "1800")
        self.assertEqual(SECS["idle_timeout"]["gcode"], "_IDLE_HEATERS_OFF")
        sim = new_sim()
        sim.advance(100.)
        self.assertEqual(sim.idle["idle_timeout"], 1800.)
        self.assertNotIn("SET_IDLE_TIMEOUT", sim.commands)

    def test_idle_heaters_go_off_and_say_so(self):
        sim = new_sim()
        sim.advance(1.)
        sim.run("SET_HEATER_TEMPERATURE HEATER=extruder TARGET=220\n"
                "SET_HEATER_TEMPERATURE HEATER=heater_bed TARGET=60")
        sim.idle_fire(1800.)
        self.assertEqual(sim.heaters, {"extruder": 0., "heater_bed": 0.})
        self.assertIn("M18", sim.commands)
        self.assertTrue(any(m.startswith("Heaters off") for m in sim.messages))

    def test_print_running_or_paused_keeps_heaters(self):
        for state in ("printing", "paused"):
            sim = new_sim()
            sim.advance(1.)
            sim.run("SET_HEATER_TEMPERATURE HEATER=extruder TARGET=220")
            sim.print_state = state
            sim.idle_fire(1800.)
            self.assertEqual(sim.heaters["extruder"], 220., state)
            self.assertNotIn("M18", sim.commands, state)

    def test_ifs_busy_keeps_heaters(self):
        sim = new_sim()
        sim.advance(1.)
        sim.run("SET_HEATER_TEMPERATURE HEATER=extruder TARGET=220")
        sim.ifs_busy = True
        sim.idle_fire(1800.)
        self.assertEqual(sim.heaters["extruder"], 220.)

    def test_target_set_just_before_is_kept(self):
        """A target set 10 s before the check: the tick has not seen it yet,
        so the compare with the last tick fails."""
        sim = new_sim()
        sim.advance(1.)
        sim.run("SET_HEATER_TEMPERATURE HEATER=extruder TARGET=220")
        sim.advance(1790.)
        sim.run("SET_HEATER_TEMPERATURE HEATER=extruder TARGET=230")
        sim.idle_fire(1800.)
        self.assertEqual(sim.heaters["extruder"], 230.)

    def test_target_set_within_last_minute_is_kept(self):
        """Set at 1740 s, seen by the tick at 1745 s; at 1800 s only one
        tick has passed since the change (needs three)."""
        sim = new_sim()
        sim.advance(1.)
        sim.advance(1740.)
        sim.run("SET_HEATER_TEMPERATURE HEATER=extruder TARGET=220")
        sim.idle_fire(1800.)
        self.assertEqual(sim.heaters["extruder"], 220.)

    def test_target_set_long_ago_is_turned_off(self):
        sim = new_sim()
        sim.advance(1.)
        sim.run("SET_HEATER_TEMPERATURE HEATER=extruder TARGET=220")
        sim.idle_fire(1800.)
        self.assertEqual(sim.heaters["extruder"], 0.)

    def test_set_minutes_saves_and_applies(self):
        sim = new_sim()
        sim.advance(1.)
        sim.run("HEATER_IDLE_TIMEOUT MINUTES=10")
        self.assertEqual(sim.saved["heater_idle_minutes"], 10.)
        self.assertEqual(sim.idle["idle_timeout"], 600.)

    def test_bad_minutes_are_refused(self):
        for bad in ("[initial_x]", "2", "", "abc"):
            sim = new_sim()
            with self.assertRaises(ActionError, msg=bad):
                sim.run("HEATER_IDLE_TIMEOUT MINUTES=%s" % (bad,))
            self.assertNotIn("heater_idle_minutes", sim.saved, bad)
            self.assertEqual(sim.idle["idle_timeout"], 1800., bad)

    def test_saved_value_applied_at_boot(self):
        """A saved 12 min comes into force at the first tick after start."""
        sim = new_sim(saved={"heater_idle_minutes": 12.})
        sim.advance(5.)
        self.assertEqual(sim.idle["idle_timeout"], 720.)

    def test_show_current_value(self):
        sim = new_sim()
        sim.run("HEATER_IDLE_TIMEOUT")
        self.assertIn("Heater idle timeout: 30.0 min", sim.messages[-1])

    def test_tick_keeps_running(self):
        sim = new_sim()
        sim.advance(300.)
        self.assertEqual(sim.macros["_HEATER_IDLE_STATE"]["tick"], 10)


if __name__ == "__main__":
    unittest.main()
