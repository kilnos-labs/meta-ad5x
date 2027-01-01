#!/usr/bin/env python3
"""The loaded-slot map's colour matching (klipper/ad5x/extras/ifs.py:
_map_loaded, color_oklab, bounded_assignment), without Klipper.

usage: test_ifs_matching.py
       test_ifs_matching.py --cases N FILE [SEED]

tools/test_ifs_matching.json has cases kiln-host's Rust test reads too
(kiln-host PR #3). --cases writes N random ones with the slots ifs.py
chooses and the bits of a colour's Oklab values, one JSON object a line, for
kiln-host's own check (file_scan.rs, python_random_cases):

    test_ifs_matching.py --cases 200000 /tmp/cases.jsonl
    KILN_IFS_MATCH_CASES=/tmp/cases.jsonl cargo test --release -p kiln-host \\
        python_random_cases -- --ignored
"""
import itertools
import json
import math
import os
import random
import struct
import sys
import types

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
extras = types.ModuleType("extras")
extras.__path__ = [os.path.join(REPO, "klipper", _layer, "extras")
                   for _layer in ("ad5x", "common")]
sys.modules["extras"] = extras
from extras import ifs  # noqa: E402

def check(what, good):
    print("%-68s %s" % (what, "PASS" if good else "FAIL"))
    return bool(good)

class Printer(ifs.IFS):
    """An IFS with these slots loaded and this file printing."""
    picks = print_picks = {}        # (slots picked before the print)
    def __init__(self, case):
        slots = list(zip(case["slot_types"], case["slot_colours"]))
        self.materials = [{"type": t or None, "color": c} for t, c in slots]
        self.channels = tuple(range(1, len(slots) + 1))
        self.tools = tuple(range(len(slots)))
        self.tool_map = list(self.channels)
        loaded = case.get("loaded", self.channels)
        self.last_status = {"silk_state": sum(1 << (c - 1) for c in loaded)}
        self.file = (case.get("types", []), case.get("colours", []),
                     case.get("used", []), {})
    def _file_filaments(self):
        return self.file
    def _mask(self, mask):
        return ifs.mask_channels(mask, len(self.channels))

def run(case):
    """(tool map, whether distinct slots were given up)"""
    said = []
    real = ifs.bounded_assignment
    def noted(costs):
        res = real(costs)
        said.append(res is None)
        return res
    ifs.bounded_assignment = noted
    try:
        printer = Printer(case)
        printer._map_loaded()
    finally:
        ifs.bounded_assignment = real
    return printer.tool_map, said == [True]

# Colours people load and slice with, and some that are close to each other
PALETTE = ("#FFFFFF #F5F5F5 #FEFEFE #F0F0F0 #000000 #0A0A0A #161616 #808080 "
           "#C0C0C0 #FF0000 #8B0000 #C12E1F #FF8000 #FFFF00 #FFEB3B #00FF00 "
           "#00AE42 #0000FF #0A2989 #00C8FF #89DCF8 #FF00FF #FF80FF #5E43B7 "
           "#9D432C #F7E6DE").split()

def random_case(rnd):
    n = rnd.choice((1, 2, 3, 4, 4, 4, 4, 8, 12, 16))
    materials = rnd.choice((["PLA"], ["PLA", "PETG"],
                            ["PLA", "PETG", "PLA+", "?", ""]))
    close = [rnd.randrange(256) for _ in range(3)]
    def color():
        kind = rnd.random()
        if kind < .4:
            return rnd.choice(PALETTE)
        if kind < .6:
            return "#%02X%02X%02X" % tuple(
                min(max(x + rnd.randint(-12, 12), 0), 255) for x in close)
        if kind < .65:
            return rnd.choice(("", "bad", "#F0F", "ff00ff"))
        return "#%06X" % (rnd.randrange(1 << 24),)
    filaments = rnd.choice((n, n, n, rnd.randint(0, n), n + 3))
    case = {
        "slot_types": [rnd.choice(materials).strip("?") for _ in range(n)],
        "slot_colours": [color() for _ in range(n)],
        "loaded": sorted(rnd.sample(range(1, n + 1), rnd.randint(1, n)))
                  if rnd.random() < .3 else list(range(1, n + 1)),
        "types": [rnd.choice(materials) for _ in range(filaments)],
        "colours": [color() for _ in range(
            filaments if rnd.random() < .9 else rnd.randint(0, filaments))],
        "used": [] if rnd.random() < .3 else [
            rnd.choice(("0.00", "12.5", "3", "x")) for _ in range(filaments)]}
    case["rgb"] = [rnd.randrange(256) for _ in range(3)]
    return case

def write_cases(count, path, seed):
    rnd = random.Random(seed)
    with open(path, "w") as f:
        for _ in range(count):
            case = random_case(rnd)
            case["expected"], case["shared"] = run(case)
            case["oklab"] = [struct.pack(">d", x).hex()
                             for x in ifs.color_oklab(case["rgb"])]
            f.write(json.dumps(case) + "\n")

def brute(costs):
    """The lowest total of all distinct choices (inf: none)"""
    return min((sum(row[j] for row, j in zip(costs, choice)) for choice in
                itertools.permutations(range(len(costs[0])), len(costs))),
               default=math.inf)

def main():
    ok = True
    with open(os.path.join(HERE, "test_ifs_matching.json")) as f:
        cases = json.load(f)
    for case in cases:
        got, shared = run(case)
        want = case["expected"]
        ok &= check(case["name"], shared == case.get("shared", False)
                    and all(w is None or g == w for g, w in zip(got, want)))
    for rgb, want in (((0, 0, 0), (0., 0., 0.)),
                      ((255, 255, 255), (1., 0., 0.)),
                      ((255, 0, 0), (.62795536, .22486306, .12584630)),
                      ((0, 0, 255), (.45201372, -.03245698, -.31152815))):
        ok &= check("Oklab of %s" % (rgb,), all(
            abs(a - b) < 5e-8 for a, b in zip(ifs.color_oklab(rgb), want)))
    # Every known pair is nearer than an unknown colour
    corners = [ifs.color_oklab(c)
               for c in itertools.product((0, 255), repeat=3)]
    ok &= check("no two colours as far apart as an unknown one", all(
        math.dist(a, b) < ifs.UNKNOWN_COLOR_DISTANCE
        for a in corners for b in corners))
    limit, inf = ifs.MAX_EXTRA_DISTANCE, math.inf
    for what, costs, want in (
            ("no tools", [], []),
            ("just within the bound", [[0., limit]] * 2, [0, 1]),
            ("just past it", [[0., limit + 1e-6]] * 2, None),
            ("more filaments than slots", [[0.], [0.]], None),
            ("equal costs: in slot order", [[0.] * 16] * 16, list(range(16))),
            ("a material each", [[0., inf], [inf, 0.]], [0, 1])):
        ok &= check("assignment: " + what,
                    ifs.bounded_assignment(costs) == want)
    rnd = random.Random(3)
    good = True
    for _ in range(500):
        columns = rnd.randint(1, 6)
        costs = [[inf if rnd.random() < .2 else rnd.randrange(100) / 37.
                  for _ in range(columns)]
                 for _ in range(rnd.randint(1, 4))]
        got, best = ifs.minimum_assignment(costs), brute(costs)
        if got is None:
            good &= best == inf
        else:
            good &= (len(set(got)) == len(costs) and abs(best - sum(
                row[j] for row, j in zip(costs, got))) < 1e-9)
    ok &= check("assignment: as trying every choice (500 random)", good)
    # T1's slot picked before the print: it keeps no slot from T0, which
    # takes its nearest (2) instead of leaving it to T1
    picked = Printer({"slot_types": ["PLA"] * 3,
                      "slot_colours": ["#F0F0F0", "#F8F8F8", "#FF0000"],
                      "types": ["PLA"] * 2,
                      "colours": ["#F5F5F5", "#F6F6F6"], "used": [1, 1]})
    picked._map_loaded()
    ok &= check("two grays: a slot each", picked.tool_map[:2] == [1, 2])
    picked.picks = {1: 3}
    picked._map_loaded()
    ok &= check("one of them picked: the other its nearest",
                picked.tool_map[:2] == [2, 3])
    empty = Printer({"slot_types": ["PLA"], "slot_colours": ["#FFFFFF"],
                     "loaded": []})
    empty.tool_map = [7]
    ok &= check("nothing loaded: the map stays",
                empty._map_loaded() == [] and empty.tool_map == [7])
    print("ALL OK" if ok else "FAILED")
    sys.exit(0 if ok else 1)

if __name__ == "__main__":
    if sys.argv[1:2] == ["--cases"]:
        write_cases(int(sys.argv[2]), sys.argv[3],
                    int((sys.argv[4:] or ["1"])[0]))
    else:
        main()
