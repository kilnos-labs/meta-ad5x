#!/bin/sh
# Tests the touch calibration seed and units, and the recovery OS's touch
# calibration (issue #47), on the laptop:
# - the HelixScreen settings seed has the stock range but no valid affine,
#   so HelixScreen's calibration step runs on a fresh install (issue #90);
#   ad5x-touch-units carries the Y flip in the range then (own units
#   Y 3482..649) and converts back to the same stock numbers, converts a
#   valid affine as before, and changes nothing when run twice;
# - without the tag it takes the units from the values: an own range is
#   tagged own, not converted; a range that fits neither units or not its
#   tag (the reporter's, converted twice) gets the seed's range in the
#   kernel's units with the affine not valid, as a fresh install starts,
#   and input.force_calibration set so HelixScreen opens its touch
#   calibration; once a calibration is saved (also an affine-only one,
#   range not valid) the record goes and the flag stays off (#90);
#   a stock range on the margin's edges fits own once converted; swapped
#   axes check and convert x as the device's Y axis;
# - the main OS's ad5x-touch-units --recovery-cal writes HelixScreen's
#   touch range as "min_x min_y max_x max_y" in stock-kernel units, from
#   settings in stock units (as is) and in our kernel's units (converted
#   back), only when it changes, and leaves the file alone without a
#   calibration;
# - S80ad5x-recovery-ui touch-cal (the recovery's reader) passes a usable
#   file and refuses non-numbers, a min not below its max, values out of
#   the stock range, spans that are too small and odd lines;
# - the UI's own parser (recovery-ui/src/touch_cal.c) takes the variable
#   and falls back to the seed range 60 72 723 404 without it;
# - on our 6.6 kernel (raw 0-4095, Y not flipped): S80 tells the UI
#   AD5X_RUI_TOUCH_UNITS=raw (stock on the stock kernel or without
#   kernel.sh), and touch_cal_to_raw converts the file's range and the
#   default edge for edge; ad5x-touch-units' own conversion (recovery_cal)
#   turns the result back into the file's line.
# No printer, no LVGL.
set -u
cd "$(dirname "$0")/.." || exit 1
UNITS=buildroot/package/ad5x-system/bin/ad5x-touch-units
S80=buildroot/package/kiln-recovery/init.d/S80ad5x-recovery-ui
SEED=buildroot/board/ad5x/rootfs-overlay/usr/share/ad5x/helixscreen-settings.json
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
# ad5x-touch-units does nothing off the AD5X (os-release VERSION_CODENAME):
# no os-release = the AD5X, whatever the computer's own says
export AD5X_OS_RELEASE=$T/no-os-release

fails=0
pass() { echo "  ok   $1"; }
fail() { echo "  FAIL $1"; fails=$((fails + 1)); }
is() {	# name want have
	if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (want '$2', have '$3')"; fi
}

j() {	# file python-expression-on-input: a value from the settings' input
	python3 -c 'import json,sys; i=json.load(open(sys.argv[1]))["input"]; print(eval(sys.argv[2]))' "$1" "$2"
}
RANGE='"%s %s %s %s" % tuple(i["touch_range"][k] for k in ("min_x","max_x","min_y","max_y"))'
AFFINE='" ".join("%.6f" % i["calibration"][k] for k in "abcdef") + " %s" % i["calibration"]["valid"]'

echo "== seed and ad5x-touch-units (issue #90)"
# The seed asks for a calibration on the first start: no valid affine, so
# HelixScreen's touch calibration step runs; the stock range maps meanwhile
is "seed: affine not valid (the wizard's calibration step runs)" False "$(j $SEED 'i["calibration"]["valid"]')"
is "seed: range valid" True "$(j $SEED 'i["touch_range"]["valid"]')"
is "seed: stock range" "60 723 72 404" "$(j $SEED "$RANGE")"
cp $SEED $T/s.json
python3 $UNITS $T/s.json --kernel own >/dev/null
# x * 4096 / 800; Y flipped edge for edge in the range: (480 - y) * 4096 / 480
is "seed to own: Y flip in the range (top 3482, bottom 649)" "307 3702 3482 649" "$(j $T/s.json "$RANGE")"
is "seed to own: affine untouched and still not valid" "$(j $SEED "$AFFINE")" "$(j $T/s.json "$AFFINE")"
is "seed to own: tagged own" own "$(j $T/s.json 'i["ad5x_touch_units"]')"
cp $T/s.json $T/s1.json
python3 $UNITS $T/s.json --kernel own >/dev/null
cmp -s $T/s.json $T/s1.json && pass "own again: nothing changes" || fail "own again: nothing changes"
python3 $UNITS $T/s.json --kernel stock >/dev/null
is "back to stock: the seed's numbers" "60 723 72 404" "$(j $T/s.json "$RANGE")"
is "back to stock: tagged stock" stock "$(j $T/s.json 'i["ad5x_touch_units"]')"
cp $T/s.json $T/s1.json
python3 $UNITS $T/s.json --kernel stock >/dev/null
cmp -s $T/s.json $T/s1.json && pass "stock again: nothing changes" || fail "stock again: nothing changes"
# a calibration with a valid affine (installs from before issue #90): the
# flip stays in the affine, the range keeps min below max, as before
python3 - $T/aff.json <<'EOF'
import json, sys
json.dump({"input": {
    "calibration": {"a": 1.0, "b": -0.023826099932193756, "c": -2.4921393394470215,
                    "d": -0.023209648206830025, "e": 1.0, "f": -1.6879432201385498,
                    "rotation": 0, "valid": True},
    "touch_range": {"min_x": 60, "max_x": 723, "min_y": 72, "max_y": 404,
                    "rotation": 0, "swap_axes": False, "valid": True}}},
    open(sys.argv[1], "w"))
EOF
cp $T/aff.json $T/aff0.json
python3 $UNITS $T/aff.json --kernel own >/dev/null
# min_y (480 - 404) * 4096 / 480 = 648.5, max_y (480 - 72) * 4096 / 480 =
# 3481.6; b, e negated, c + 480 b, f + 480 e
is "valid affine to own: range as before" "307 3702 649 3482" "$(j $T/aff.json "$RANGE")"
is "valid affine to own: flip in the affine as before" \
	"1.000000 0.023826 -13.928667 -0.023210 -1.000000 478.312057 True" \
	"$(j $T/aff.json "$AFFINE")"
cp $T/aff.json $T/aff1.json
python3 $UNITS $T/aff.json --kernel own >/dev/null
cmp -s $T/aff.json $T/aff1.json && pass "valid affine, own again: nothing changes" || fail "valid affine, own again: nothing changes"
python3 $UNITS $T/aff.json --kernel stock >/dev/null
is "valid affine back to stock: range" "60 723 72 404" "$(j $T/aff.json "$RANGE")"
is "valid affine back to stock: affine" "$(j $T/aff0.json "$AFFINE")" "$(j $T/aff.json "$AFFINE")"
# own units, no valid affine, flip in the range (a calibration on our kernel
# that left no residual): to stock the range turns the right way round (the
# stock driver flips Y), edge for edge; back to own gives it back
python3 - $T/nores.json <<'EOF'
import json, sys
json.dump({"input": {"ad5x_touch_units": "own",
    "calibration": {"a": 1.0, "b": 0.0, "c": 0.0, "d": 0.0, "e": 1.0, "f": 0.0,
                    "rotation": 0, "valid": False},
    "touch_range": {"min_x": 271, "max_x": 3779, "min_y": 3456, "max_y": 486,
                    "valid": True}}},
    open(sys.argv[1], "w"))
EOF
python3 $UNITS $T/nores.json --kernel stock >/dev/null
# 271 * 800 / 4096 = 52.9, 3779 * 800 / 4096 = 738.1; 480 - 3456 * 480 /
# 4096 = 75, 480 - 486 * 480 / 4096 = 423
is "own range flip, no affine, to stock: top 75, bottom 423" "53 738 75 423" "$(j $T/nores.json "$RANGE")"
python3 $UNITS $T/nores.json --kernel own >/dev/null
is "and back to own: the range flip again (rounded)" "271 3779 3456 486" "$(j $T/nores.json "$RANGE")"

echo "== ad5x-touch-units: units from the values (issue #90)"
# mk FILE TAG-or-"" min_x max_x min_y max_y a b c d e f [swap]: a
# settings.json with a valid range and affine
mk() {
	python3 - "$@" <<'EOF'
import json, sys
f, tag = sys.argv[1], sys.argv[2]
x0, x1, y0, y1 = map(int, sys.argv[3:7])
a, b, c, d, e, ff = map(float, sys.argv[7:13])
inp = {"calibration": {"a": a, "b": b, "c": c, "d": d, "e": e, "f": ff,
                       "rotation": 0, "valid": True},
       "touch_range": {"min_x": x0, "max_x": x1, "min_y": y0, "max_y": y1,
                       "rotation": 0, "swap_axes": sys.argv[13:] == ["swap"],
                       "valid": True}}
if tag:
    inp["ad5x_touch_units"] = tag
json.dump({"input": inp}, open(f, "w"), indent=2)
EOF
}
VALID='"%s %s" % (i["touch_range"]["valid"], i["calibration"]["valid"])'
FORCE='"%s %s" % (i.get("force_calibration"), i.get("ad5x_touch_forced"))'
# the reporter's calibration on our kernel before the damage: own units,
# no tag (saved before patch 0071)
GOOD="138 3793 3608 591 1.0 0.046 -26.4 -0.005 1.0 -0.15"
# and after ad5x-touch-units took it for stock units: 138 * 4096 / 800 =
# 707, (480 - 3608) * 4096 / 480 = -26692, the affine flipped
BAD="707 19420 -947 -26692 1.0 -0.04601394757628441 -4.272006869316101 -0.0048210714012384415 -1.0 479.8546559661627"
mk $T/u.json "" $GOOD
cp $T/u.json $T/u0.json
out=$(python3 $UNITS $T/u.json --kernel own)
is "untagged own file: tagged own" own "$(j $T/u.json 'i["ad5x_touch_units"]')"
is "untagged own file: range not converted" "$(j $T/u0.json "$RANGE")" "$(j $T/u.json "$RANGE")"
is "untagged own file: affine not converted" "$(j $T/u0.json "$AFFINE")" "$(j $T/u.json "$AFFINE")"
is "untagged own file: says so in one line" 1 "$(echo "$out" | wc -l | tr -d ' ')"
cp $T/u.json $T/u1.json
python3 $UNITS $T/u.json --kernel own >/dev/null
cmp -s $T/u.json $T/u1.json && pass "untagged own file, own again: nothing changes" || fail "untagged own file, own again: nothing changes"
mk $T/u.json "" $GOOD
python3 $UNITS $T/u.json --kernel stock >/dev/null
# 138 * 800 / 4096 = 27, 3793 * 800 / 4096 = 741; valid affine (to_stock):
# min_y 480 - 591 * 480 / 4096 = 411, max_y 480 - 3608 * 480 / 4096 = 57
is "untagged own file on the stock kernel: converted from own" "27 741 411 57" "$(j $T/u.json "$RANGE")"
is "untagged own file on the stock kernel: tagged stock" stock "$(j $T/u.json 'i["ad5x_touch_units"]')"
CAL=$T/recovery/touch-cal
mkdir -p $T/recovery
echo "53 75 738 423" > $CAL
# a range that fits no units: the seed's range in the running kernel's
# units (as a fresh install starts), valid, the seed's affine not valid,
# force_calibration set and the range written noted
tu() { python3 $UNITS --seed $SEED "$@"; }
SEED_OWN="307 3702 3482 649"
SEED_STOCK="60 723 72 404"
edit() {	# FILE PYTHON: change the settings' input i as HelixScreen would
	python3 -c 'import json,sys; s=json.load(open(sys.argv[1])); i=s["input"]; exec(sys.argv[2]); json.dump(s, open(sys.argv[1], "w"), indent=2)' "$1" "$2"
}
mk $T/bad.json own $BAD
out=$(tu $T/bad.json --kernel own --recovery-cal $CAL)
is "damaged file tagged own: the seed's range in own units" "$SEED_OWN" "$(j $T/bad.json "$RANGE")"
is "damaged file tagged own: range valid, affine not" "True False" "$(j $T/bad.json "$VALID")"
is "damaged file tagged own: the seed's affine" "$(j $SEED "$AFFINE")" "$(j $T/bad.json "$AFFINE")"
is "damaged file tagged own: tagged own" own "$(j $T/bad.json 'i["ad5x_touch_units"]')"
is "damaged file tagged own: force_calibration set, the range written noted" \
	"True [307, 3702, 3482, 649]" "$(j $T/bad.json "$FORCE")"
is "damaged file tagged own: says so in one line" 1 "$(echo "$out" | wc -l | tr -d ' ')"
case $out in *"fits no units"*"seed"*"opens its touch calibration"*) pass "damaged file: says what it did" ;; *) fail "damaged file: says what it did ($out)" ;; esac
is "damaged file: recovery file left as it was" "53 75 738 423" "$(cat $CAL)"
# next start, the calibration cancelled or not done yet: the flag stays
cp $T/bad.json $T/bad1.json
tu $T/bad.json --kernel own >/dev/null
cmp -s $T/bad.json $T/bad1.json && pass "seed in, next start: nothing changes, flag kept" || fail "seed in, next start: nothing changes, flag kept"
# the kernel changes with the seed still in: the note follows the range
tu $T/bad.json --kernel stock >/dev/null
is "seed in, stock kernel: the seed's stock range" "$SEED_STOCK" "$(j $T/bad.json "$RANGE")"
is "seed in, stock kernel: flag kept, note converted" "True [60, 723, 72, 404]" "$(j $T/bad.json "$FORCE")"
tu $T/bad.json --kernel own >/dev/null
is "seed in, back on own: flag kept, note converted back" "True [307, 3702, 3482, 649]" "$(j $T/bad.json "$FORCE")"
cmp -s $T/bad.json $T/bad1.json && pass "seed in, there and back: the same file" || fail "seed in, there and back: the same file"
# the wizard's touch step saved a calibration but left the flag set: the
# next start clears it, and the new calibration stays as it is
edit $T/bad.json 'i["touch_range"].update(min_x=138, max_x=3793, min_y=3608, max_y=591); i["calibration"]["valid"] = True'
tu $T/bad.json --kernel own >/dev/null
is "calibration after the wizard: flag cleared, note gone" "False None" "$(j $T/bad.json "$FORCE")"
is "calibration after the wizard: range kept" "138 3793 3608 591" "$(j $T/bad.json "$RANGE")"
is "calibration after the wizard: valid" "True True" "$(j $T/bad.json "$VALID")"
cp $T/bad.json $T/bad1.json
tu $T/bad.json --kernel own >/dev/null
cmp -s $T/bad.json $T/bad1.json && pass "after the calibration, next start: nothing changes" || fail "after the calibration, next start: nothing changes"
# a calibration that needed no residual affine (range changed, affine not valid)
mk $T/bad.json own $BAD
tu $T/bad.json --kernel own >/dev/null
edit $T/bad.json 'i["touch_range"].update(min_x=271, max_x=3779, min_y=3456, max_y=486)'
tu $T/bad.json --kernel own >/dev/null
is "calibration without a residual affine: flag cleared" "False None" "$(j $T/bad.json "$FORCE")"
# a calibration that landed on the seed's range but with a valid affine
mk $T/bad.json own $BAD
tu $T/bad.json --kernel own >/dev/null
edit $T/bad.json 'i["calibration"]["valid"] = True'
tu $T/bad.json --kernel own >/dev/null
is "seed's range, affine valid again: flag cleared" "False None" "$(j $T/bad.json "$FORCE")"
# the overlay cleared the flag itself: only the note goes
mk $T/bad.json own $BAD
tu $T/bad.json --kernel own >/dev/null
edit $T/bad.json 'i["touch_range"].update(min_x=271, max_x=3779, min_y=3456, max_y=486); i["calibration"]["valid"] = True; i["force_calibration"] = False'
tu $T/bad.json --kernel own >/dev/null
is "flag cleared by the overlay: note gone" "False None" "$(j $T/bad.json "$FORCE")"
# an affine-only calibration after the seed (no range fit): HelixScreen
# saves the range not valid and the affine valid; the flag left set (the
# wizard's step) or cleared (the overlay, and 0093 on every commit)
mk $T/bad.json own $BAD
tu $T/bad.json --kernel own >/dev/null
edit $T/bad.json 'i["touch_range"]["valid"] = False; i["calibration"]["valid"] = True'
out=$(tu $T/bad.json --kernel own)
is "affine-only save, flag left set: flag cleared, note gone" "False None" "$(j $T/bad.json "$FORCE")"
is "affine-only save: range not valid, affine valid, as saved" "False True" "$(j $T/bad.json "$VALID")"
is "affine-only save: nothing to convert" "ad5x-touch-units: no touch calibration, nothing to do" "$out"
cp $T/bad.json $T/bad1.json
tu $T/bad.json --kernel own >/dev/null
tu $T/bad.json --kernel stock >/dev/null
cmp -s $T/bad.json $T/bad1.json && pass "affine-only save, next starts (both kernels): flag not set again" || fail "affine-only save, next starts (both kernels): flag not set again"
mk $T/bad.json own $BAD
tu $T/bad.json --kernel own >/dev/null
edit $T/bad.json 'i["touch_range"]["valid"] = False; i["calibration"]["valid"] = True; i["force_calibration"] = False'
tu $T/bad.json --kernel own >/dev/null
is "affine-only save, flag cleared by HelixScreen: note gone" "False None" "$(j $T/bad.json "$FORCE")"
# HelixScreen cleared the flag, the record still there and the range the
# seed's (a calibration that came out as the seed): the record goes, the
# flag isn't set again
mk $T/bad.json own $BAD
tu $T/bad.json --kernel own >/dev/null
edit $T/bad.json 'i["force_calibration"] = False'
tu $T/bad.json --kernel own >/dev/null
is "flag cleared by HelixScreen, seed range kept: note gone, flag off" "False None" "$(j $T/bad.json "$FORCE")"
is "flag cleared by HelixScreen, seed range kept: range as it is" "$SEED_OWN True False" "$(j $T/bad.json "$RANGE + ' ' + $VALID")"
cp $T/bad.json $T/bad1.json
tu $T/bad.json --kernel own >/dev/null
cmp -s $T/bad.json $T/bad1.json && pass "flag cleared by HelixScreen, next start: nothing changes" || fail "flag cleared by HelixScreen, next start: nothing changes"
mk $T/bad.json "" $BAD
tu $T/bad.json --kernel own >/dev/null
is "damaged file untagged: the seed's range, not converted again" "$SEED_OWN" "$(j $T/bad.json "$RANGE")"
is "damaged file untagged: range valid, affine not" "True False" "$(j $T/bad.json "$VALID")"
is "damaged file untagged: force_calibration set" "True [307, 3702, 3482, 649]" "$(j $T/bad.json "$FORCE")"
mk $T/bad.json "" $BAD
tu $T/bad.json --kernel stock >/dev/null
is "damaged file untagged, stock kernel: the seed as it is" "$SEED_STOCK" "$(j $T/bad.json "$RANGE")"
is "damaged file untagged, stock kernel: tagged stock, flag set" "stock True" \
	"$(j $T/bad.json 'i["ad5x_touch_units"] + " " + str(i["force_calibration"])')"
mk $T/bad.json own $BAD
cp $T/bad.json $T/bad0.json
tu $T/bad.json --kernel own --dry-run >/dev/null
cmp -s $T/bad.json $T/bad0.json && pass "damaged file, --dry-run: file not written" || fail "damaged file, --dry-run: file not written"
# without a usable seed: the range marked not valid, the flag set
mk $T/bad.json own $BAD
err=$(python3 $UNITS $T/bad.json --kernel own --seed $T/missing.json 2>&1 >/dev/null)
is "no seed: range and affine marked not valid" "False False" "$(j $T/bad.json "$VALID")"
is "no seed: force_calibration set, nothing noted" "True None" "$(j $T/bad.json "$FORCE")"
cp $T/bad.json $T/bad1.json
python3 $UNITS $T/bad.json --kernel own --seed $T/missing.json >/dev/null 2>&1
cmp -s $T/bad.json $T/bad1.json && pass "no seed, next start with nothing saved: flag kept" || fail "no seed, next start with nothing saved: flag kept"
case $err in *"seed $T/missing.json"*) pass "no seed: says so" ;; *) fail "no seed: says so ($err)" ;; esac
edit $T/bad.json 'i["touch_range"].update(min_x=138, max_x=3793, min_y=3608, max_y=591, valid=True)'
python3 $UNITS $T/bad.json --kernel own --seed $T/missing.json >/dev/null
is "no seed, then a calibration: flag cleared" "False None" "$(j $T/bad.json "$FORCE")"
# a valid stock file without a tag (as above): converted as before
cp $T/aff0.json $T/st.json
python3 $UNITS $T/st.json --kernel own >/dev/null
is "valid stock file: converted as before" "307 3702 649 3482" "$(j $T/st.json "$RANGE")"
is "valid stock file: tagged own" own "$(j $T/st.json 'i["ad5x_touch_units"]')"
is "valid stock file: still valid" "True True" "$(j $T/st.json "$VALID")"
# a stock range a little past the panel (a calibration that extrapolates
# the edges): still stock. Valid affine: Y (480 - max_y), (480 - min_y)
mk $T/st.json "" -20 815 -10 490 1.0 0.0 0.0 0.0 1.0 0.0
python3 $UNITS $T/st.json --kernel own >/dev/null
is "stock range within the margin: converted" "-102 4173 -85 4181" "$(j $T/st.json "$RANGE")"
# a stock range on the margin's edges: converted to own and still fitting
# own at the next start (-40 * 4096 / 800 = -204.8, rounded -205), and back
mk $T/edge.json "" -40 840 -24 504 1.0 0.0 0.0 0.0 1.0 0.0
python3 $UNITS $T/edge.json --kernel own >/dev/null
is "stock range on the margin's edges: converted" "-205 4301 -205 4301" "$(j $T/edge.json "$RANGE")"
cp $T/edge.json $T/edge1.json
python3 $UNITS $T/edge.json --kernel own >/dev/null
is "margin's edges, second start: still valid" "True True" "$(j $T/edge.json "$VALID")"
cmp -s $T/edge.json $T/edge1.json && pass "margin's edges, second start: nothing changes" || fail "margin's edges, second start: nothing changes"
python3 $UNITS $T/edge.json --kernel stock >/dev/null
is "margin's edges back to stock: the same numbers" "-40 840 -24 504" "$(j $T/edge.json "$RANGE")"
# swapped axes: x is the device's Y (stock 0-480), y its X (stock 0-800)
mk $T/sw.json stock 60 420 50 750 1.0 0.02 -3.0 0.01 1.0 2.0 swap
cp $T/sw.json $T/sw0.json
python3 $UNITS $T/sw.json --kernel stock >/dev/null
cmp -s $T/sw.json $T/sw0.json && pass "swapped stock file on the stock kernel: untouched" || fail "swapped stock file on the stock kernel: untouched"
echo "53 75 738 423" > $CAL
out=$(python3 $UNITS $T/sw.json --kernel own --recovery-cal $CAL)
# x: (480 - 60) * 4096 / 480 = 3584, (480 - 420) * 4096 / 480 = 512;
# y: 50 * 4096 / 800 = 256, 750 * 4096 / 800 = 3840
is "swapped stock file to own: x as the device's Y, edge for edge" "3584 512 256 3840" "$(j $T/sw.json "$RANGE")"
is "swapped stock file to own: affine as it is" "$(j $T/sw0.json "$AFFINE")" "$(j $T/sw.json "$AFFINE")"
is "swapped stock file to own: valid" "True True" "$(j $T/sw.json "$VALID")"
is "swapped: recovery file left as it was" "53 75 738 423" "$(cat $CAL)"
cp $T/sw.json $T/sw1.json
python3 $UNITS $T/sw.json --kernel own >/dev/null
cmp -s $T/sw.json $T/sw1.json && pass "swapped, own again: nothing changes" || fail "swapped, own again: nothing changes"
python3 $UNITS $T/sw.json --kernel stock >/dev/null
is "swapped back to stock: the same numbers" "60 420 50 750" "$(j $T/sw.json "$RANGE")"
is "swapped back to stock: affine as it was" "$(j $T/sw0.json "$AFFINE")" "$(j $T/sw.json "$AFFINE")"
# a valid own file (this printer's): untouched
mk $T/ow.json own 271 3779 3456 486 1.0 0.0004 -0.23 0.013 1.0 0.83
cp $T/ow.json $T/ow0.json
python3 $UNITS $T/ow.json --kernel own >/dev/null
cmp -s $T/ow.json $T/ow0.json && pass "valid own file: untouched" || fail "valid own file: untouched"
# ranges the tag or both units don't fit
mk $T/x.json stock $GOOD
tu $T/x.json --kernel own >/dev/null
is "own values tagged stock: the seed put in" "$SEED_OWN True False" "$(j $T/x.json "$RANGE + ' ' + $VALID")"
mk $T/x.json "" 300 3700 2000 2400 1.0 0.0 0.0 0.0 1.0 0.0
tu $T/x.json --kernel own >/dev/null
is "own range with a Y span under a quarter: the seed put in" "$SEED_OWN True False" "$(j $T/x.json "$RANGE + ' ' + $VALID")"

echo "== ad5x-touch-units --recovery-cal"
CAL=$T/recovery/touch-cal
cp $SEED $T/s.json
python3 $UNITS $T/s.json --kernel stock --recovery-cal $CAL >/dev/null
is "seed (stock units, stock kernel): as is, dir made" "60 72 723 404" "$(cat $CAL 2>/dev/null)"
python3 $UNITS $T/s.json --kernel own --recovery-cal $CAL >/dev/null
is "settings now in own units" own "$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["input"]["ad5x_touch_units"])' $T/s.json)"
is "converted to own: the file still in stock units" "60 72 723 404" "$(cat $CAL)"
touch -d '2020-01-01' $CAL
out=$(python3 $UNITS $T/s.json --kernel own --recovery-cal $CAL)
is "already in own units: the same line, not rewritten" "2020-01-01" "$(date -r $CAL +%F)"
case $out in *"recovery touch calibration"*) fail "no write message when unchanged" ;; *) pass "no write message when unchanged" ;; esac
python3 - $T/own.json <<'EOF'
import json, sys
# this printer's HelixScreen calibration on our kernel (2026-11-10): Y runs
# from 3456 at the top to 486 at the bottom, the affine has no flip
json.dump({"input": {"ad5x_touch_units": "own",
    "calibration": {"a": 1.0, "b": 0.0004, "c": -0.23, "d": 0.013, "e": 1.0,
                    "f": 0.83, "rotation": 0, "valid": True},
    "touch_range": {"min_x": 271, "max_x": 3779, "min_y": 3456, "max_y": 486,
                    "valid": True}}},
    open(sys.argv[1], "w"))
EOF
python3 $UNITS $T/own.json --kernel own --recovery-cal $CAL >/dev/null
# x: 271*800/4096 = 52.9, 3779*800/4096 = 738.1; y: top 480 - 3456*480/4096
# = 75, bottom 480 - 486*480/4096 = 423
is "own units, flip in the range: screen edges in stock units" "53 75 738 423" "$(cat $CAL)"
is "and the recovery reader takes it" "53 75 738 423" "$(AD5X_RUI_TOUCH_CAL_FILE=$CAL sh $S80 touch-cal 2>/dev/null)"
python3 $UNITS $T/own.json --kernel stock --recovery-cal $CAL >/dev/null
is "moved to stock units (flip now in the affine): the same line" "53 75 738 423" "$(cat $CAL)"
echo '{"input": {"touch_range": {"valid": false}}}' > $T/none.json
python3 $UNITS $T/none.json --kernel own --recovery-cal $CAL >/dev/null
is "no calibration: file left as it was" "53 75 738 423" "$(cat $CAL)"
rm -f $CAL
cp $SEED $T/d.json
python3 $UNITS $T/d.json --kernel own --dry-run --recovery-cal $CAL >/dev/null
[ -e $CAL ] && fail "--dry-run writes no file" || pass "--dry-run writes no file"

echo "== S80ad5x-recovery-ui touch-cal"
cal() {	# file contents (printf format) -> what S80 passes on, "-" for nothing
	printf "%b" "$1" > $T/cal
	r=$(AD5X_RUI_TOUCH_CAL_FILE=$T/cal sh $S80 touch-cal 2>/dev/null) || r=-
	echo "$r"
}
is "written by the main OS" "60 72 723 404" "$(cal '60 72 723 404\n')"
is "no newline at the end" "60 72 723 404" "$(cal '60 72 723 404')"
is "the full stock range" "0 0 800 480" "$(cal '0 0 800 480\n')"
is "a second line is ignored" "60 72 723 404" "$(cal '60 72 723 404\njunk\n')"
is "not numbers" - "$(cal 'a b c d\n')"
is "a negative number" - "$(cal '-5 72 723 404\n')"
is "a fraction" - "$(cal '60.5 72 723 404\n')"
is "three numbers" - "$(cal '60 72 723\n')"
is "five numbers" - "$(cal '60 72 723 404 1\n')"
is "a leading zero" - "$(cal '060 72 723 404\n')"
is "min_x not below max_x" - "$(cal '723 72 60 404\n')"
is "min_y equal to max_y" - "$(cal '60 404 723 404\n')"
is "max_x above 800" - "$(cal '60 72 801 404\n')"
is "max_y above 480" - "$(cal '60 72 723 481\n')"
is "raw 0-4095 units" - "$(cal '307 649 3702 3482\n')"
is "X span too small" - "$(cal '300 72 450 404\n')"
is "Y span too small" - "$(cal '60 200 723 300\n')"
is "empty file" - "$(cal '')"
rm -f $T/cal
r=$(AD5X_RUI_TOUCH_CAL_FILE=$T/cal sh $S80 touch-cal 2>&1) && fail "missing file refused" || pass "missing file refused"
case $r in *"no $T/cal"*) pass "says why" ;; *) fail "says why ($r)" ;; esac

echo "== S80ad5x-recovery-ui touch-units"
units() {	# kernel.sh dir, kernel -> what S80 tells the UI
	AD5X_LIB=$1 AD5X_KERNEL=$2 sh $S80 touch-units 2>&1
}
is "our kernel: raw" raw "$(units buildroot/package/flashforge-x2600/lib own)"
is "stock kernel: stock" stock "$(units buildroot/package/flashforge-x2600/lib stock)"
is "a 6.6 release string: raw" raw "$(units buildroot/package/flashforge-x2600/lib 6.6.0-ad5x)"
is "a 5.10 release string: stock" stock "$(units buildroot/package/flashforge-x2600/lib 5.10.186)"
mkdir -p $T/nolib
is "no kernel.sh: stock (as before)" stock "$(units $T/nolib own)"
if grep -q 'export AD5X_RUI_TOUCH_UNITS=\$UNITS' $S80; then
	pass "start exports AD5X_RUI_TOUCH_UNITS"
else
	fail "start exports AD5X_RUI_TOUCH_UNITS"
fi
if grep -q '"AD5X_RUI_TOUCH_UNITS"' recovery-ui/src/main.c && grep -q 'touch_cal_to_raw(v)' recovery-ui/src/main.c; then
	pass "the UI reads it and converts with touch_cal_to_raw"
else
	fail "the UI reads it and converts with touch_cal_to_raw"
fi

echo "== recovery-ui touch_cal.c"
cat > $T/t.c <<'EOF'
#include "touch_cal.h"
#include <stdio.h>
#include <string.h>
/* t [ENV [raw]]: what the UI sets, in stock or raw units */
int main(int argc, char **argv)
{
	int v[4];
	const char *env = argc > 1 && *argv[1] ? argv[1] : NULL;
	bool from = touch_cal_from_env(env, v);
	if (argc > 2 && !strcmp(argv[2], "raw"))
		touch_cal_to_raw(v);
	printf("%s %d %d %d %d\n", from ? "env" : "default", v[0], v[1], v[2], v[3]);
	return 0;
}
EOF
# back.py UNITS X0 Y0 X1 Y1: raw edges through the main OS's own
# conversion (recovery_cal, own units, no affine), as the file's line
cat > $T/back.py <<'EOF'
import sys, importlib.machinery, importlib.util
sys.dont_write_bytecode = True
loader = importlib.machinery.SourceFileLoader("tu", sys.argv[1])
tu = importlib.util.module_from_spec(importlib.util.spec_from_loader("tu", loader))
loader.exec_module(tu)
x0, y0, x1, y1 = map(int, sys.argv[2:6])
print(tu.recovery_cal({"min_x": x0, "min_y": y0, "max_x": x1, "max_y": y1}, None, "own"))
EOF
if cc -Wall -Wextra -Irecovery-ui/src -o $T/t $T/t.c recovery-ui/src/touch_cal.c; then
	is "no variable: the seed range" "default 60 72 723 404" "$($T/t)"
	is "the variable" "env 80 60 720 420" "$($T/t '80 60 720 420')"
	is "a swapped pair (inverts)" "env 723 72 60 404" "$($T/t '723 72 60 404')"
	is "junk: the seed range" "default 60 72 723 404" "$($T/t 'a b c d')"
	is "trailing junk: the seed range" "default 60 72 723 404" "$($T/t '1 2 3 4 x')"
	is "min = max: the seed range" "default 60 72 723 404" "$($T/t '60 72 60 404')"
	# raw: x * 4096 / 800, (480 - y) * 4096 / 480, edge for edge
	is "raw: the seed range (Y top 3482 to bottom 649)" "default 307 3482 3702 649" "$($T/t '' raw)"
	# this printer's HelixScreen range on our kernel (above): X 271..3779,
	# Y 3456 at the top to 486 at the bottom
	is "raw: the file from our kernel's calibration gives its range back" \
		"env 271 3456 3779 486" "$($T/t '53 75 738 423' raw)"
	is "raw: the full stock range" "env 0 4096 4096 0" "$($T/t '0 0 800 480' raw)"
	is "raw: a swapped X pair stays swapped" "env 3702 3482 307 649" "$($T/t '723 72 60 404' raw)"
	is "raw: negative and beyond the edge, rounded away from zero" \
		"env -51 4181 4147 -85" "$($T/t '-10 -10 810 490' raw)"
	is "raw: junk gives the seed range in raw units" "default 307 3482 3702 649" "$($T/t 'a b c d' raw)"
	is "units other than raw: stock" "env 53 75 738 423" "$($T/t '53 75 738 423' stock)"
	for line in "60 72 723 404" "53 75 738 423" "0 0 800 480" "100 50 700 430"; do
		set -- $($T/t "$line" raw)
		is "raw '$line' back through ad5x-touch-units' recovery_cal" \
			"$line" "$(python3 $T/back.py $UNITS $2 $3 $4 $5)"
	done
else
	fail "touch_cal.c compiles"
fi

if [ $fails = 0 ]; then echo "all touch calibration tests passed"; else echo "$fails failed"; fi
[ $fails = 0 ]
