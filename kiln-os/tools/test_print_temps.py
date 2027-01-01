#!/usr/bin/env python3
"""Test the temperature checks at the top of the print start macros:
zmod-compat's START_PRINT (klipper/plugins/zmod-compat/ad5x.cfg), the
user's PRINT_START (klipper/ad5x/macros/print_start.cfg) and the factory
PRINT_START (klipper/ad5x/ad5x.cfg).

usage: test_print_temps.py

No Klipper needed: the template is read from the file and rendered with
jinja2 (sandboxed, Klipper's delimiters). An error from action_raise_error
during the render stops the macro before any of its commands run, as in
Klipper. A good render must heat to the given numbers.
"""
import ast
import os
import re
import sys
import unittest

from jinja2.sandbox import SandboxedEnvironment

HERE = os.path.dirname(os.path.abspath(__file__))
KLIPPER = os.path.join(os.path.dirname(HERE), "klipper")
FILES = {
    "zmod": (os.path.join(KLIPPER, "plugins", "zmod-compat", "ad5x.cfg"),
             "gcode_macro START_PRINT"),
    "user": (os.path.join(KLIPPER, "ad5x", "macros", "print_start.cfg"),
             "gcode_macro PRINT_START"),
    "factory": (os.path.join(KLIPPER, "ad5x", "ad5x.cfg"), "gcode_macro PRINT_START"),  # noqa: E501
}


# ad5x.cfg's "[include kiln-print.cfg]": the print macros every printer
# shares (PR #123), installed next to it
AD5X_CFG = os.path.join(KLIPPER, "ad5x", "ad5x.cfg")
KILN_PRINT_CFG = os.path.join(KLIPPER, "common", "kiln-print.cfg")


def config_lines(path):
    """The file's lines; ad5x.cfg's with kiln-print.cfg's in place of its
    include line, as Klipper reads them."""
    with open(path) as f:
        for raw in f:
            if path == AD5X_CFG and raw.strip() == "[include kiln-print.cfg]":
                with open(KILN_PRINT_CFG) as inc:
                    yield from inc
                yield "\n"
            else:
                yield raw


def load_section(path, name):
    """{key: text} of one section; comment lines dropped as Klipper does."""
    sec, cur, key = {}, None, None
    for raw in config_lines(path):
        line = raw.rstrip("\n")
        if line.startswith("["):
            cur = line.strip()[1:-1].strip()
            key = None
        elif cur != name or not line.strip() \
                or line.lstrip().startswith("#"):
            continue
        elif line[0].isspace():
            if key is not None:
                sec[key] += "\n" + line.strip()
        else:
            m = re.match(r"([A-Za-z_]\w*):\s?(.*)$", line)
            if m:
                key = m.group(1)
                sec[key] = m.group(2).strip()
    assert sec, "%s not in %s" % (name, path)
    return sec


class ActionError(Exception):
    pass


def raise_error(msg):
    raise ActionError(msg)


def render(which, params, nozzle_target=0., bed_target=0.):
    path, name = FILES[which]
    sec = load_section(path, name)
    ctx = {k[9:]: ast.literal_eval(v) for k, v in sec.items()
           if k.startswith("variable_")}
    ctx.update({
        "params": params,
        "rawparams": " ".join("%s=%s" % kv for kv in params.items()),
        "printer": {
            "extruder": {"target": nozzle_target, "temperature": 25.},
            "heater_bed": {"target": bed_target, "temperature": 25.},
            "configfile": {"settings": {
                "extruder": {"min_extrude_temp": 170., "max_temp": 350.},
                "heater_bed": {"max_temp": 130.},
                "ifs": {"purge_mode_variable": "use_trash_on_print"}}},
            "ifs": {"channel": 0, "tool_map": [1, 2, 3, 4]},
            "save_variables": {"variables": {}},
            "toolhead": {"homed_axes": ""},
            "gcode_macro _PURGE_BOX_POS": {"dx": 0., "dy": 0., "x": 52.5,
                                           "y": 229.},
        },
        "action_raise_error": raise_error,
        "action_respond_info": lambda msg: "",
    })
    env = SandboxedEnvironment('{%', '%}', '{', '}')
    return env.from_string(sec["gcode"]).render(ctx)


class Temps(unittest.TestCase):
    def ok(self, which, params, want, **kw):
        out = render(which, params, **kw)
        for line in want:
            self.assertIn(line, out, "%s %s" % (which, params))

    def bad(self, which, params, words, **kw):
        with self.assertRaises(ActionError) as cm:
            render(which, params, **kw)
        for w in words:
            self.assertIn(w, str(cm.exception))

    # zmod-compat START_PRINT
    def test_zmod_numbers(self):
        self.ok("zmod", {"EXTRUDER_TEMP": "235", "BED_TEMP": "60"},
                ["PRINT_START BED=60.0 EXTRUDER=235.0"])

    def test_zmod_bed_off(self):
        self.ok("zmod", {"EXTRUDER_TEMP": "215", "BED_TEMP": "0"},
                ["PRINT_START BED=0.0 EXTRUDER=215.0"])

    def test_zmod_missing_uses_file_or_default(self):
        self.ok("zmod", {}, ["PRINT_START BED=80.0 EXTRUDER=245.0"])
        self.ok("zmod", {}, ["PRINT_START BED=55.0 EXTRUDER=225.0"],
                nozzle_target=225., bed_target=55.)

    def test_zmod_placeholders(self):
        for p in ("[nozzle_temperature_initial_layer]",
                  "{first_layer_temperature[0]}", ""):
            self.bad("zmod", {"EXTRUDER_TEMP": p, "BED_TEMP": "60"},
                     ["EXTRUDER_TEMP=" + p + " is not a temperature"])
            self.bad("zmod", {"EXTRUDER_TEMP": "235", "BED_TEMP": p},
                     ["BED_TEMP=" + p + " is not a temperature"])

    def test_zmod_range(self):
        for t in ("0", "0.0", "100", "351"):
            self.bad("zmod", {"EXTRUDER_TEMP": t, "BED_TEMP": "60"},
                     ["EXTRUDER_TEMP=" + t, "outside 170-350"])
        self.bad("zmod", {"EXTRUDER_TEMP": "235", "BED_TEMP": "131"},
                 ["BED_TEMP=131", "above 130"])
        self.bad("zmod", {"EXTRUDER_TEMP": "-5", "BED_TEMP": "60"},
                 ["EXTRUDER_TEMP=-5"])

    # PRINT_START, both versions
    def test_print_start(self):
        for which in ("user", "factory"):
            self.ok(which, {"EXTRUDER": "235.0", "BED": "60.0"},
                    ["M104 S235.0", "M140 S60.0"])
            self.ok(which, {"EXTRUDER": "220", "BED": "0"},
                    ["M104 S220.0", "M140 S0.0"])
            self.ok(which, {}, ["M104 S220", "M140 S60"])
            self.bad(which, {"EXTRUDER": "[nozzle_temperature_initial_layer]",
                             "BED": "60"}, ["EXTRUDER=[nozzle", "not a"])
            self.bad(which, {"EXTRUDER": "235",
                             "BED": "[bed_temperature_initial_layer_single]"},
                     ["BED=[bed", "not a"])
            # START_PRINT before this check passed 0.0 for a placeholder
            self.bad(which, {"EXTRUDER": "0.0", "BED": "60"},
                     ["EXTRUDER=0.0", "outside 170-350"])
            self.bad(which, {"EXTRUDER": "235", "BED": "150"},
                     ["BED=150", "above 130"])


if __name__ == "__main__":
    sys.exit(not unittest.main(exit=False, verbosity=1).result.wasSuccessful())
