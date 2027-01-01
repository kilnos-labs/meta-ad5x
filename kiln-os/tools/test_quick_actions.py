#!/usr/bin/env python3
"""Test LOAD_FILAMENT, UNLOAD_FILAMENT, PURGE_FILAMENT,
CLEAR_NOZZLE and KILN_BED_MESH
(klipper/ad5x/macros/quick_actions.cfg): LOAD_FILAMENT refused while a print
runs (allowed paused); which unload it sends for the IFS's state (the
known slot, SLOT=, the slot search when the toolhead sensor sees filament
from an unknown slot, the 50 mm retract only with the sensor empty or no
IFS), and that a blocked tube stops it with the blocked message before
anything is sent. The IFS commands ask for HOME=1: ifs.py homes an idle
printer first, and refuses during a print or pause (tools/test_ifs.py).
CLEAR_NOZZLE never raises the bed.

usage: test_quick_actions.py

No Klipper needed: the template is read from the file and rendered with
jinja2 (sandboxed, Klipper's delimiters), as test_print_temps.py does.
"""
import ast
import os
import re
import sys
import unittest

from jinja2.sandbox import SandboxedEnvironment

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_print_temps import ActionError, KLIPPER, load_section, raise_error  # noqa: E402

PATH = os.path.join(KLIPPER, "ad5x", "macros", "quick_actions.cfg")


def render(ifs, params=None, head=False, state="standby", sensor=True):
    """The macro's commands, one per line (blank lines dropped). head: the
    toolhead sensor sees filament; sensor=False: no such object."""
    sec = load_section(PATH, "gcode_macro UNLOAD_FILAMENT")
    printer = {"extruder": {"target": 0.},
               "print_stats": {"state": state},
               "configfile": {"settings": {
                   "extruder": {"min_extrude_temp": 170.}}}}
    if sensor:
        printer["filament_switch_sensor toolhead"] = {
            "enabled": True, "filament_detected": head}
    if ifs is not None:
        printer["ifs"] = ifs
    ctx = {"params": params or {}, "printer": printer,
           "action_raise_error": raise_error,
           "action_respond_info": lambda msg: ""}
    env = SandboxedEnvironment('{%', '%}', '{', '}')
    out = env.from_string(sec["gcode"]).render(ctx)
    return [l.strip() for l in out.splitlines() if l.strip()]


def ifs(channel=0, active=0, loaded=(), blocked=False):
    return {"channel": channel, "active_channel": active,
            "loaded_channels": list(loaded), "tube_blocked": blocked}


class UnloadFilament(unittest.TestCase):
    def test_loaded_slot(self):
        self.assertEqual(render(ifs(channel=2, active=2, loaded=(1, 2))),
                         ["IFS_UNLOAD SLOT=2 HOME=1"])

    def test_selected_lane_not_recorded(self):
        # A load under zMod: the IFS's selected lane with filament
        self.assertEqual(render(ifs(active=3, loaded=(3,))),
                         ["IFS_UNLOAD SLOT=3 HOME=1"])

    def test_unload_homes_idle_printer(self):
        # The screen's Unload button on a printer not homed yet: HOME=1
        # lets IFS_UNLOAD home an idle printer first; the macro itself
        # sends no G28 (ifs.py checks the print state)
        out = render(ifs(channel=1, active=1, loaded=(1,)))
        self.assertTrue(out[0].endswith(" HOME=1"))
        self.assertNotIn("G28", out)

    def test_nothing_loaded_retracts(self):
        out = render(ifs(active=1, loaded=()))
        self.assertIn("G1 E-50 F600", out)
        self.assertFalse(any(l.startswith("IFS_") for l in out))

    def test_no_ifs_retracts(self):
        self.assertIn("G1 E-50 F600", render(None))

    def test_tube_blocked_refused(self):
        # Neither the selected lane (a guess) nor the 50 mm retract: the
        # blocked message, nothing sent
        for state in (ifs(active=2, loaded=(1, 2), blocked=True),
                      ifs(active=1, loaded=(), blocked=True)):
            with self.assertRaises(ActionError) as cm:
                render(state)
            msg = str(cm.exception)
            self.assertIn("sits in the tube above the toolhead sensor", msg)
            self.assertIn("IFS_FIND_HEAD_SLOT SLOT=n", msg)
            self.assertIn("IFS_SET_CHANNEL CHANNEL=0", msg)

    def test_tube_blocked_in_a_pause(self):
        # IFS_FIND_HEAD_SLOT is refused in a print and a pause: not named
        for state in ("printing", "paused"):
            with self.subTest(state=state), \
                    self.assertRaises(ActionError) as cm:
                render(ifs(active=1, loaded=(), blocked=True), state=state)
            msg = str(cm.exception)
            self.assertIn("sits in the tube above the toolhead sensor", msg)
            self.assertNotIn("IFS_FIND_HEAD_SLOT", msg)
            self.assertTrue(msg.endswith(
                "Pull it out by hand, then IFS_SET_CHANNEL CHANNEL=0"))

    def test_unknown_slot_filament_in_head_finds(self):
        # Nothing recorded, the IFS's selected lane empty, but the toolhead
        # sensor sees filament (loaded before the install, or by hand):
        # cut, find and unload, not a 50 mm retract into the tube
        out = render(ifs(active=1, loaded=()), head=True)
        self.assertEqual(out, ["IFS_FIND_HEAD_SLOT HOME=1"])

    def test_known_slot_wins_over_find(self):
        self.assertEqual(render(ifs(channel=4, active=4, loaded=(4,)),
                                head=True),
                         ["IFS_UNLOAD SLOT=4 HOME=1"])

    def test_empty_sensor_retracts(self):
        out = render(ifs(active=2, loaded=()), head=False)
        self.assertIn("G1 E-50 F600", out)
        self.assertFalse(any(l.startswith("IFS_") for l in out))

    def test_no_sensor_object_retracts(self):
        out = render(ifs(active=2, loaded=()), sensor=False)
        self.assertIn("G1 E-50 F600", out)

    def test_no_ifs_filament_in_head_retracts(self):
        # A plugin drives the IFS (or none): the plain retract, as before
        self.assertIn("G1 E-50 F600", render(None, head=True))

    def test_slot_passed_to_unload(self):
        for state in ("standby", "paused"):
            with self.subTest(state=state):
                self.assertEqual(
                    render(ifs(active=1, loaded=()), {"SLOT": "3"},
                           head=True, state=state),
                    ["IFS_UNLOAD SLOT=3 HOME=1"])
        # Named over the IFS's selected lane; a different recorded slot is
        # passed on too (IFS_UNLOAD refuses it with its own message)
        self.assertEqual(render(ifs(active=1, loaded=(1,)), {"SLOT": "2"}),
                         ["IFS_UNLOAD SLOT=2 HOME=1"])
        self.assertEqual(render(ifs(channel=1, active=1, loaded=(1,)),
                                {"SLOT": "2"}),
                         ["IFS_UNLOAD SLOT=2 HOME=1"])

    def test_bad_slot_refused(self):
        for bad in ("0", "5", "-1", "x", "", "2.0", "02",
                    "[initial_tool]"):
            with self.subTest(slot=bad):
                with self.assertRaises(ActionError) as cm:
                    render(ifs(), {"SLOT": bad}, head=True)
                self.assertIn("is not a slot (1 to 4)", str(cm.exception))

    def test_slot_without_ifs_refused(self):
        with self.assertRaises(ActionError) as cm:
            render(None, {"SLOT": "1"})
        self.assertIn("SLOT= needs Kiln's IFS module", str(cm.exception))

    def test_unknown_slot_during_print_asks_for_slot(self):
        # IFS_FIND_HEAD_SLOT refuses during a print or a pause; the macro
        # says what works there instead of retracting into the tube
        for state in ("printing", "paused"):
            with self.subTest(state=state):
                with self.assertRaises(ActionError) as cm:
                    render(ifs(active=1, loaded=()), head=True, state=state)
                self.assertIn("UNLOAD_FILAMENT SLOT=n", str(cm.exception))

    def test_tube_blocked_refused_with_slot_and_head(self):
        for params in ({}, {"SLOT": "2"}):
            with self.subTest(params=params):
                with self.assertRaises(ActionError) as cm:
                    render(ifs(active=1, loaded=(), blocked=True), params,
                           head=True)
                self.assertIn("sits in the tube above the toolhead sensor",
                              str(cm.exception))

    def test_older_status_without_field(self):
        # printer.ifs without tube_blocked (a plugin's or an older module)
        state = ifs(channel=1, active=1, loaded=(1,))
        del state["tube_blocked"]
        self.assertEqual(render(state), ["IFS_UNLOAD SLOT=1 HOME=1"])



def render_macro(name, printer, params=None):
    sec = load_section(PATH, "gcode_macro " + name)
    ctx = {"params": params or {}, "printer": printer,
           "action_raise_error": raise_error,
           "action_respond_info": lambda msg: ""}
    # The macro's own variable_* by name, as Klipper gives them
    ctx.update((k[len("variable_"):], ast.literal_eval(v))
               for k, v in sec.items() if k.startswith("variable_"))
    env = SandboxedEnvironment('{%', '%}', '{', '}')
    out = env.from_string(sec["gcode"]).render(ctx)
    return [l.strip() for l in out.splitlines() if l.strip()]


class LoadFilament(unittest.TestCase):
    """What LOAD_FILAMENT hands to PURGE_FILAMENT; its moves in a pause:
    tools/test_pause_park.py"""

    def render(self, state, params=None, y=100., homed="xyz", target=0.):
        return render_macro("LOAD_FILAMENT", {
            "print_stats": {"state": state},
            "toolhead": {"homed_axes": homed, "position": {"y": y}},
            "extruder": {"target": target},
            "configfile": {"settings": {"extruder": {
                "min_extrude_temp": 170.}}},
            "gcode_macro _PURGE_BOX_POS": {"dx": 0., "dy": 0.}}, params)

    def test_refused_while_printing(self):
        with self.assertRaises(ActionError) as cm:
            self.render("printing")
        self.assertIn("LOAD_FILAMENT: not while a print is running",
                      str(cm.exception))

    def test_idle_at_the_box(self):
        for state in ("standby", "complete", "cancelled", "error"):
            for homed in ("xyz", ""):
                with self.subTest(state=state, homed=homed):
                    self.assertEqual(self.render(state, homed=homed),
                                     ["_HOME_ASK_RESUME NAME=LOAD_FILAMENT",
                          "PURGE_FILAMENT MM=30 TEMP=220.0"])

    def test_temperature(self):
        # TEMP= only when the nozzle has no target to extrude at, as before
        self.assertEqual(self.render("standby", {"TEMP": "240"}),
                         ["_HOME_ASK_RESUME NAME=LOAD_FILAMENT",
                          "PURGE_FILAMENT MM=30 TEMP=240.0"])
        self.assertEqual(self.render("standby", {"TEMP": "240"}, target=215.),
                         ["_HOME_ASK_RESUME NAME=LOAD_FILAMENT",
                          "PURGE_FILAMENT MM=30 TEMP=215.0"])

    def test_paused(self):
        self.assertEqual(self.render("paused", y=229., target=215.),
                         ["_HOME_ASK_RESUME NAME=LOAD_FILAMENT",
                          "PURGE_FILAMENT MM=30 TEMP=215.0"])
        for y, homed in ((100., "xyz"), (229., "")):
            with self.subTest(y=y, homed=homed):
                out = self.render("paused", {"TEMP": "240"}, y=y, homed=homed)
                self.assertEqual(out[1:], [
                    "_HEAT_FOR_FILAMENT TEMP=240",
                    "SAVE_GCODE_STATE NAME=load_filament", "M83",
                    "G1 E30 F300",
                    "RESTORE_GCODE_STATE NAME=load_filament MOVE=0"])


class LiftAfterHoming(unittest.TestCase):
    """After G28 the bed is at the bottom switch (Z 215): the 205 mm up to
    Z10 is its own move at 10 mm/s, X/Y follow (one G1 X Y Z F6000 ran
    Z at max_z_velocity; the Z motor skipped, Discord report v1.1.0)."""

    PRINTER = {
        "toolhead": {"homed_axes": "", "position": {"y": 0.}},
        "print_stats": {"state": "standby"},
        "configfile": {"settings": {"heater_bed": {"max_temp": 110.},
                                    "extruder": {"max_temp": 300.}}},
        "gcode_macro _PURGE_BOX_POS": {"dx": 0., "dy": 0.},
    }

    def check_lift(self, out):
        i = out.index("G28")
        moves = [l for l in out[i:] if l.startswith("G1 ")]
        self.assertEqual(moves[:2], ["G1 Z10 F600", "G1 X107.5 Y107.5 F6000"])
        self.assertFalse(any(l.startswith("G1 X") and " Z" in l
                             for l in out), out)

    def test_auto_full_bed_level(self):
        self.check_lift(render_macro("AUTO_FULL_BED_LEVEL", self.PRINTER))

    def test_bed_level_screws_tune(self):
        self.check_lift(render_macro("BED_LEVEL_SCREWS_TUNE", self.PRINTER))


class InterruptedPrint(unittest.TestCase):
    """Homing would lose an interrupted print's place: every macro here
    that homes asks first, before it heats or moves"""
    MACROS = ("LOAD_FILAMENT", "PURGE_FILAMENT", "CLEAR_NOZZLE",
              "AUTO_FULL_BED_LEVEL", "KILN_BED_MESH",
              "BED_LEVEL_SCREWS_TUNE")

    def ask(self, homed="", **resume):
        printer = {"toolhead": {"homed_axes": homed}}
        if resume:
            printer["ad5x_resume"] = dict({"file": "part.gcode"}, **resume)
        return render_macro("_HOME_ASK_RESUME", printer, {"NAME": "X"})

    def test_stops(self):
        for homed in ("", "xy"):
            with self.assertRaises(ActionError) as cm:
                self.ask(homed, available=True)
            for words in ("X: this would home", "part.gcode",
                          "RESUME_INTERRUPTED CONFIRM=1",
                          "CLEAR_INTERRUPTED"):
                self.assertIn(words, str(cm.exception))

    def test_goes_on(self):
        self.assertEqual(self.ask("xyz", available=True), [])
        self.assertEqual(self.ask(available=False, blocked="Z was homed"), [])
        self.assertEqual(self.ask(), [])

    def test_every_macro_asks_first(self):
        first = re.compile(r"^(G\d|M\d|TEMPERATURE_WAIT|BED_MESH|_PURGE_AT)")
        for name in self.MACROS:
            with self.subTest(name=name):
                lines = [l.strip() for l in load_section(
                    PATH, "gcode_macro " + name)["gcode"].splitlines()]
                ask = lines.index("_HOME_ASK_RESUME NAME=" + name)
                before = [l for l in lines[:ask] if first.match(l)]
                # (LOAD_FILAMENT's other branch, a pause away from the box)
                self.assertEqual([l for l in before if l not in (
                    "M83",) and not l.startswith("G1 E30")], [])

    def test_all_homing_macros_listed(self):
        with open(PATH) as f:
            text = f.read()
        homing = [m.group(1) for m in re.finditer(
            r"^\[gcode_macro (\w+)\]\n(.*?)(?=^\[|\Z)", text, re.M | re.S)
            if re.search(r"^\s+G28$", m.group(2), re.M)]
        # _PURGE_AT_BOX: LOAD_FILAMENT and PURGE_FILAMENT ask for it
        self.assertEqual(sorted(homing), sorted(
            set(self.MACROS) - {"LOAD_FILAMENT", "PURGE_FILAMENT"}
            | {"_PURGE_AT_BOX"}))


class PurgeFilament(unittest.TestCase):
    """PURGE_FILAMENT (Discord report #19): the strand cools and is pulled
    off over the box, before the head moves."""

    def render(self, params=None, state="standby", homed="xyz", y=100.,
               z=20., target=0., slot=None, fan=0., dy=0.):
        printer = {
            "toolhead": {"homed_axes": homed, "position": {"y": y, "z": z},
                         "max_velocity": 600, "max_accel": 20000,
                         "square_corner_velocity": 9,
                         "minimum_cruise_ratio": 0.75},
            "print_stats": {"state": state},
            "extruder": {"target": target},
            "configfile": {"settings": {"extruder": {
                "min_extrude_temp": 170., "max_temp": 350.}}},
            "gcode_macro _PURGE_BOX_POS": {"dx": 0., "dy": dy,
                                           "y": 229. + dy},
            "fan_generic fanM106": {"speed": fan},
            "ifs_materials": {"loaded": slot},
        }
        out = render_macro("PURGE_FILAMENT", printer, params)
        # Asks about an interrupted print, then its one line, run:
        # _PURGE_AT_BOX with those parameters
        self.assertEqual(out[0], "_HOME_ASK_RESUME NAME=PURGE_FILAMENT")
        self.assertEqual(len(out), 2, out)
        name, *words = out[1].split()
        self.assertEqual(name, "_PURGE_AT_BOX")
        return render_macro(name, printer, dict(w.split("=") for w in words))

    def refused(self, words, *args, **kw):
        with self.assertRaises(ActionError) as cm:
            self.render(*args, **kw)
        self.assertIn(words, str(cm.exception))

    def test_whole_sequence(self):
        self.assertEqual(self.render(), [
            "SAVE_GCODE_STATE NAME=_purge_at_box", "M220 S100",
            "M221 S100", "G90", "_KILN_PAUSE_TO_BOX", "M106 S0",
            "M109 S220.0", "M83", "G1 E30.0 F300", "M400", "M106 S125",
            "G4 P5000", "G1 E-3 F300", "G4 P1000", "_PURGE_WIPE",
            "_KILN_BOX_MOTION", "G1 Y229.0 F3000",
            "SET_VELOCITY_LIMIT VELOCITY=600 ACCEL=20000 "
            "SQUARE_CORNER_VELOCITY=9 MINIMUM_CRUISE_RATIO=0.75",
            "G1 E2 F300", "M400",
            "RESTORE_GCODE_STATE NAME=_purge_at_box MOVE=0", "M106 S0"])

    def test_cool_by_material(self):
        for mtype, ms in (("PLA", 5000), ("", 5000), (None, 5000),
                          ("petg", 7000), ("PETG-CF", 7000), ("TPU", 9000)):
            with self.subTest(type=mtype):
                self.assertIn("G4 P%d" % ms,
                              self.render(slot={"type": mtype, "temp": 0}))
        self.assertIn("G4 P12000", self.render({"COOL": "12"},
                                               slot={"type": "PETG"}))
        self.assertIn("G4 P5000", self.render({"COOL": ""}))

    def test_temperature(self):
        slot = {"type": "PETG", "temp": 245.}
        self.assertIn("M109 S245.0", self.render(slot=slot))
        self.assertIn("M109 S230.0", self.render(slot=slot, target=230.))
        self.assertIn("M109 S245.0", self.render(slot=slot, target=140.))
        self.assertIn("M109 S250.0", self.render({"TEMP": "250"}, slot=slot))

    def test_homes_and_lifts(self):
        out = self.render(homed="", z=0.)
        self.assertEqual(out[:2], ["G28",
                                   "SAVE_GCODE_STATE NAME=_purge_at_box"])
        self.assertNotIn("G1 Z5 F600", out)
        out = self.render(z=0.3)
        self.assertEqual(out[out.index("_KILN_PAUSE_TO_BOX") - 1],
                         "G1 Z5 F600")
        self.assertIn("G1 Y224.5 F3000", self.render(dy=-4.5))

    def test_paused_at_the_box(self):
        out = self.render(state="paused", y=229., z=3., target=215., fan=.5)
        self.assertNotIn("_KILN_PAUSE_TO_BOX", out)
        self.assertFalse(any(" Z" in l for l in out))
        self.assertEqual(out[-2:], ["M106 S128", "M104 S215.0"])

    def test_paused_elsewhere_refused(self):
        self.refused("not at the purge box", state="paused", y=100.)
        self.refused("not at the purge box", state="paused", y=229.,
                     homed="")

    def test_refused_while_printing(self):
        self.refused("not while a print is running", state="printing", y=229.)

    def test_bad_values(self):
        for key, bad in (("MM", "0"), ("MM", "151"), ("MM", "x"),
                         ("TEMP", "160"), ("TEMP", "351"), ("TEMP", "nan"),
                         ("COOL", "-1"), ("COOL", "31"), ("COOL", "x")):
            with self.subTest(key=key, value=bad):
                self.refused("%s=%s is not" % (key, bad), {key: bad})


class BedMesh(unittest.TestCase):
    """KILN_BED_MESH (Discord idea #10): heat, home, mesh, save; an
    adaptive mesh never goes into the saved "default" profile."""

    OBJECTS = [{"name": "A", "polygon": [[10, 10], [20, 10], [20, 20]]}]

    def render(self, params=None, objects=(), state="standby", homed="xyz",
               y=100., last=None):
        printer = {
            "toolhead": {"homed_axes": homed, "position": {"y": y}},
            "print_stats": {"state": state},
            "configfile": {"settings": {
                "heater_bed": {"max_temp": 110.},
                "stepper_z": {"position_endstop": 220.}}},
            "gcode_macro _PURGE_BOX_POS": {"dx": 0., "dy": 0.},
            "exclude_object": {"objects": list(objects)},
        }
        if last is not None:
            printer["gcode_macro _KILN_PRINT_TOP"] = {"last": last,
                                                      "clearance": 10.}
        return render_macro("KILN_BED_MESH", printer, params)

    @staticmethod
    def meshes(out):
        return [l for l in out if l.startswith("BED_MESH_")]

    def refused(self, words, *args, **kw):
        with self.assertRaises(ActionError) as cm:
            self.render(*args, **kw)
        self.assertIn(words, str(cm.exception))

    def test_default_as_auto_full_bed_level(self):
        # The same commands as AUTO_FULL_BED_LEVEL, plus the console lines
        out = [l for l in self.render(homed="")
               if not l.startswith(("RESPOND", "_HOME_ASK"))]
        old = [l for l in render_macro("AUTO_FULL_BED_LEVEL",
                                       LiftAfterHoming.PRINTER)
               if not l.startswith(("_HOME_ASK", "_KILN_LEAVE_BOX"))]
        self.assertEqual(sorted(out), sorted(old))
        self.assertEqual(out[-4:], ["BED_MESH_CALIBRATE", "M104 S0",
                                    "M140 S0", "SAVE_CONFIG"])

    def test_waits_for_the_heat_before_the_mesh(self):
        out = self.render({"BED_TEMP": "80"})
        self.assertIn("M140 S80.0", out)
        i = out.index("BED_MESH_CALIBRATE")
        self.assertEqual(out[i - 2:i], [
            "TEMPERATURE_WAIT SENSOR=heater_bed MINIMUM=79.0", "M109 S140"])

    def test_crosses_above_the_last_print(self):
        # Its top plus the clearance on the way to the centre, down to 10
        # once hot; 5 mm under the bottom switch at most; no print: 10
        for last, z in ((60., 70.), (0.2, 10.2), (212., 215.)):
            with self.subTest(last=last):
                out = self.render(last=last)
                i = out.index("G1 X107.5 Y107.5 F6000")
                self.assertEqual(out[i - 1], "G1 Z%s F600" % z)
                j = out.index("BED_MESH_CALIBRATE")
                self.assertEqual(out[j - 2:j], ["M109 S140", "G1 Z10 F600"])
        for last in (-1., None):
            self.assertEqual([l for l in self.render(last=last) if " Z" in l],
                             ["G1 Z10 F600"])

    def test_says_take_the_print_off(self):
        self.assertTrue(any("Take the print off the plate first" in l
                            for l in self.render()))
        self.assertIn("Take the print off the plate first", load_section(
            PATH, "gcode_macro KILN_BED_MESH")["description"])

    def test_bed_off(self):
        out = self.render({"BED_TEMP": "0"})
        self.assertFalse(any("TEMPERATURE_WAIT" in l for l in out))

    def test_homing_and_box(self):
        LiftAfterHoming.check_lift(self, self.render(homed=""))
        self.assertNotIn("G28", self.render())
        out = self.render(y=229.)
        self.assertLess(out.index("G1 Y220.0 F3000"),
                        out.index("G1 X107.5 Y107.5 F6000"))

    def test_named_profile_leaves_default(self):
        out = self.render({"PROFILE": "textured_80"})
        self.assertEqual(self.meshes(out),
                         ["BED_MESH_CALIBRATE PROFILE=textured_80"])
        self.assertEqual(out[-1], "SAVE_CONFIG")

    def test_default_in_any_form(self):
        for p in ("default", "Default", "", " "):
            with self.subTest(profile=p):
                self.assertEqual(self.meshes(self.render({"PROFILE": p})),
                                 ["BED_MESH_CALIBRATE"])

    def test_adaptive_not_saved(self):
        out = self.render({"ADAPTIVE": "1", "PROFILE": "default"},
                          self.OBJECTS)
        self.assertEqual(self.meshes(out), ["BED_MESH_CALIBRATE ADAPTIVE=1"])
        self.assertNotIn("SAVE_CONFIG", out)
        self.assertIn("M140 S0", out)
        self.assertIn("not saved", out[-1])

    def test_adaptive_named(self):
        out = self.render({"ADAPTIVE": "1", "PROFILE": "part"}, self.OBJECTS)
        self.assertEqual(self.meshes(out), ["BED_MESH_CALIBRATE ADAPTIVE=1",
                                            "BED_MESH_PROFILE SAVE=part"])
        self.assertEqual(out[-1], "SAVE_CONFIG")

    def test_adaptive_without_area(self):
        # Klipper would mesh the whole bed into "default", and Kiln's
        # BED_MESH_CALIBRATE saves no centre with ADAPTIVE=1
        self.refused("no print area to mesh", {"ADAPTIVE": "1"})
        self.refused("no print area to mesh", {"ADAPTIVE": "1",
                                               "PROFILE": "part"})

    def test_refused_in_a_print(self):
        for state in ("printing", "paused"):
            for adaptive in ("0", "1"):
                with self.subTest(state=state, adaptive=adaptive):
                    self.refused("not during a print", {"ADAPTIVE": adaptive},
                                 self.OBJECTS, state=state)

    def test_bad_values(self):
        for bad in ("-1", "111", "x", "", "nan", "[bed]"):
            with self.subTest(bed=bad):
                self.refused("is not a bed temperature", {"BED_TEMP": bad})
        for bad in ("2", "yes", "", "1.0"):
            with self.subTest(adaptive=bad):
                self.refused("is not 0 (whole bed) or 1", {"ADAPTIVE": bad})
        for bad in ("a b", "a=b", "a;b", "a]", "--", "\u00e9"):
            with self.subTest(profile=bad):
                self.refused("letters, digits", {"PROFILE": bad})


class ClearNozzle(unittest.TestCase):
    """Never raises the bed: Z5 only when the nozzle is below it, before
    the move to the box; after a G28 (bed at the bottom) no Z move."""

    def render(self, z, homed="xyz"):
        printer = {"toolhead": {"homed_axes": homed,
                                "position": {"x": 100., "y": 100., "z": z}}}
        out = render_macro("CLEAR_NOZZLE", printer)
        self.assertEqual(out[0], "_HOME_ASK_RESUME NAME=CLEAR_NOZZLE")
        return out[1:]

    def test_low_nozzle_lifts_first(self):
        out = self.render(0.4)
        self.assertEqual(out, ["G90", "G1 Z5 F600", "_PURGE_BOX",
                               "_NOZZLE_BRUSH", "_NOZZLE_BRUSH"])

    def test_high_nozzle_stays(self):
        for z in (5., 10., 215.):
            with self.subTest(z=z):
                out = self.render(z)
                self.assertEqual(out, ["G90", "_PURGE_BOX", "_NOZZLE_BRUSH",
                                       "_NOZZLE_BRUSH"])

    def test_not_homed_homes_no_lift(self):
        # The Z read here is from before the G28 (0 when unhomed): homing
        # leaves the bed at the bottom, a G1 Z5 would bring it up
        for homed in ("", "xy"):
            with self.subTest(homed=homed):
                out = self.render(0., homed)
                self.assertEqual(out, ["G90", "G28", "_PURGE_BOX",
                                       "_NOZZLE_BRUSH", "_NOZZLE_BRUSH"])

if __name__ == "__main__":
    sys.exit(not unittest.main(exit=False, verbosity=1).result.wasSuccessful())
