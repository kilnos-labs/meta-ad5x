#!/bin/bash
# Tests the "something is happening" indicators of the long screens on the
# laptop: the board update (ad5x-mcu, ad5x-fb-progress) and the install
# stick (ad5x-install.sh, flashforge_init.sh).
# - make_install_screens.py: eight frames for every step and for
#   mcu-updating (the ring turns), differing only inside the ring's box;
#   progress/ for ad5x-fb-progress, its ring frames cut from the decoded
#   JPEGs (the same bits as the frames), its parts on the panel and on
#   8-pixel rows; the screens without frames (done, failed, refused,
#   retry, restart, installed, ...) there and without frames;
# - ad5x-fb-progress on a fake framebuffer (a file and a sysfs directory)
#   at 32 bpp (stride 3200 and a padded 3328) and 16 bpp (1600, 1664):
#   only its four parts change (ring box, label line, bar, time), padding
#   and frames 1-2 untouched; the ring box is one of ring.png's frames;
#   the label line is label-STEP.png with the log's last "NN%" and the bar
#   filled to it, both computed here; a log older than the state file
#   counts as no percentage (moving bar); it ends on SIGTERM and by
#   itself when its parent is gone; a bad framebuffer or assets: exit 1,
#   nothing written; its CPU time over 10 s (printed). Shots of what it
#   drew go to SHOTS (default ~/.cache/kiln-tmp/progress-shots).
# - ad5x-mcu's progress_start/progress/progress_stop/show() as shipped:
#   on Kiln's kernel the helper draws, and after show() the framebuffer is
#   exactly the next screen (nothing drawn after it), no helper left; on
#   the stock kernel the frames are cycled with cmd_jpeg_display (a fake
#   that takes 0.3 s a picture), the next screen comes last, never a cut
#   picture, no loop left; ad5x-mcu killed (TERM, KILL): nothing left
#   drawing within 2 s.
# - ad5x-install.sh's and flashforge_init.sh's show()/screen() loops the
#   same way, plus the screens without frames (done, failed) shown once,
#   and the installer's refuse() showing its REFUSE_SCREEN (retry.jpg),
#   refused.jpg without one or for one the stick doesn't have.
# The shell parts run in bash's sh and, when there, in the image's busybox
# (buildroot/output/images/rootfs.tar or AD5X_TEST_ROOTFS_TAR) and stock's
# BusyBox 1.31 (firmware/ff-repo/stock5x) under qemu-user.
#
# usage: tools/test_progress.sh [WORKDIR]
set -u
REPO=$(cd "$(dirname "$0")/.." && pwd)
cd "$REPO" || exit 1
BIN=$REPO/buildroot/package/ad5x-system/bin
KBIN=$REPO/buildroot/package/kiln-system/bin
MCU=$BIN/ad5x-mcu
INST=$REPO/tools/install/ad5x-install.sh
FFI=$REPO/tools/install/flashforge_init.sh
WORK=${1:-$(mktemp -d)}
[ $# -ge 1 ] || trap 'rm -rf "$WORK"' EXIT
SHOTS=${SHOTS:-$HOME/.cache/kiln-tmp/progress-shots}
mkdir -p "$WORK" "$SHOTS"
T=$WORK
fails=0
pass() { echo "  ok   $1"; }
fail() { echo "  FAIL $1"; fails=$((fails + 1)); }
check() { if eval "$2"; then pass "$1"; else fail "$1"; fi; }

echo "== screens (make_install_screens.py)"
S=$T/screens
python3 tools/make_install_screens.py "$S" >/dev/null &&
	python3 tools/make_install_screens.py --boards "$S" >/dev/null || { echo "make_install_screens.py failed"; exit 1; }
out=$(python3 - "$S" <<'EOF'
import json, os, sys
from PIL import Image, ImageChops
sys.path.insert(0, "tools")
import make_install_screens as m
s = sys.argv[1]
bad = []
x, y, w, h = m.RING_BOX
for name in ["step%d" % i for i in range(1, 7)] + ["mcu-updating"]:
    frames = [os.path.join(s, name + ".jpg")] + [os.path.join(s, "%s-%d.jpg" % (name, i)) for i in range(1, 8)]
    if not all(os.path.isfile(f) for f in frames) or os.path.exists(os.path.join(s, name + "-8.jpg")):
        bad.append("%s: not 8 frames" % name); continue
    base = Image.open(frames[0]).convert("RGB")
    for f in frames[1:]:
        box = ImageChops.difference(base, Image.open(f).convert("RGB")).getbbox()
        if not box or box[0] < x or box[1] < y or box[2] > x + w or box[3] > y + h:
            bad.append("%s: differs outside the ring box %s" % (os.path.basename(f), box))
for name in ("done", "powercycle", "failed", "refused", "retry", "restart", "installed",
             "mcu-powercycle", "mcu-failed"):
    if not os.path.isfile(os.path.join(s, name + ".jpg")):
        bad.append("%s.jpg missing" % name)
    if os.path.exists(os.path.join(s, name + "-1.jpg")):
        bad.append("%s has frames" % name)
p = os.path.join(s, "progress")
lay = json.load(open(os.path.join(p, "layout.json")))
ring = Image.open(os.path.join(p, lay["ring"]["file"])).convert("RGB")
if ring.size != (w * 16, h) or lay["ring"]["frames"] != 16:
    bad.append("ring.png is %s" % (ring.size,))
for k in range(8):
    f = os.path.join(s, "mcu-updating.jpg" if k == 0 else "mcu-updating-%d.jpg" % k)
    want = Image.open(f).convert("RGB").crop((x, y, x + w, y + h))
    have = ring.crop((w * 2 * k, 0, w * (2 * k + 1), h))
    if ImageChops.difference(want, have).getbbox():
        bad.append("ring.png frame %d is not mcu-updating frame %d's box" % (2 * k, k))
for part in ("ring", "label", "bar", "time"):
    q = lay[part]
    if q["y"] % 8 or q["h"] % 8 or q["y"] + q["h"] > 480 or q["y"] < 0:
        bad.append("%s: rows %d+%d not 8-pixel aligned on the panel" % (part, q["y"], q["h"]))
if x % 8 or w % 8:
    bad.append("ring box not 8-pixel aligned")
for n, f in lay["label"]["files"].items():
    if Image.open(os.path.join(p, f)).height != lay["label"]["h"]:
        bad.append("label-%s.png height" % n)
for c in "0123456789%: ":
    if c not in lay["label"]["index"]:
        bad.append("label glyph %r missing" % c)
for c in "0123456789:":
    if c not in lay["time"]["index"]:
        bad.append("time glyph %r missing" % c)
# the bands meet the screen without a seam: plain ground around them
base = Image.open(os.path.join(s, "mcu-updating.jpg")).convert("RGB")
g = tuple(lay["ground"])
for part in ("label", "bar", "time"):
    q = lay[part]
    for yy in (q["y"] - 1, q["y"] + q["h"]):
        if part == "label" and yy == q["y"] - 1:
            continue    # the title's descenders may reach near it
        if base.getpixel((4, yy)) != g:
            bad.append("%s: row %d is not plain ground" % (part, yy))
print("\n".join(bad))
EOF
)
check "8 frames for step1..6 and mcu-updating, only the ring box differs; progress/ matches the JPEGs" '[ -z "$out" ]'
[ -z "$out" ] || echo "$out" | sed 's/^/    /'

# fake BPP STRIDE: sysfs dir $T/sys, a framebuffer $T/fb0 of three frames of 0xAA
fake() {
	rm -rf "$T/sys"; mkdir -p "$T/sys"
	echo "$1" > "$T/sys/bits_per_pixel"; echo "$2" > "$T/sys/stride"
	python3 -c 'import sys; open(sys.argv[1], "wb").write(b"\xaa" * int(sys.argv[2]) * 480 * 3)' "$T/fb0" "$2"
}
# fbcheck BPP STRIDE BEFORE STEP PCT SHOT: what the helper drew, checked
# against the screen it drew over (BEFORE: the fb file then); PCT -1: no
# percentage (moving bar); SHOT: PNG name in $SHOTS
fbcheck() {
	python3 - "$S/progress" "$T/fb0" "$@" "$SHOTS" <<'EOF'
import json, os, sys
from PIL import Image
assets, fb, bpp, stride, before, step, pct, shot, shots = sys.argv[1:]
bpp, stride, pct = int(bpp), int(stride), int(pct)
lay = json.load(open(os.path.join(assets, "layout.json")))
px = bpp // 8
have, old = open(fb, "rb").read(), open(before, "rb").read()
frame = stride * 480
bad = []
if len(have) != 3 * frame or have[frame:] != old[frame:]:
    bad.append("frames 1-2 changed")
def pack(im):        # computed here, not with ad5x-fb-show's code
    out = bytearray()
    d = im.tobytes()
    for i in range(0, len(d), 3):
        r, g, b = d[i], d[i + 1], d[i + 2]
        if bpp == 32:
            out += bytes((b, g, r, 0))
        else:
            out += ((r >> 3) << 11 | (g >> 2) << 5 | b >> 3).to_bytes(2, "little")
    return bytes(out)
def region(x, y, w, h):
    return b"".join(have[(y + i) * stride + x * px:(y + i) * stride + (x + w) * px] for i in range(h))
def unpack(data, w, h):
    im = Image.new("RGB", (w, h))
    pix = []
    for i in range(0, len(data), px):
        if bpp == 32:
            b, g, r = data[i], data[i + 1], data[i + 2]
        else:
            v = data[i] | data[i + 1] << 8
            r, g, b = (v >> 11) << 3, ((v >> 5) & 63) << 2, (v & 31) << 3
        pix.append((r, g, b))
    im.putdata(pix)
    return im
rg = lay["ring"]
parts = [(rg["x"], rg["y"], rg["w"], rg["h"])] + [(0, lay[k]["y"], 800, lay[k]["h"]) for k in ("label", "bar", "time")]
# everything else, padding included, as before
for y in range(480):
    row, orow = have[y * stride:(y + 1) * stride], old[y * stride:(y + 1) * stride]
    if row == orow:
        continue
    cols = [i // px for i in range(0, stride, px) if row[i:i + px] != orow[i:i + px]]
    for c in cols:
        if not any(x <= c < x + w and yy <= y < yy + h for x, yy, w, h in parts):
            bad.append("pixel %d,%d changed outside the parts" % (c, y)); break
    if bad:
        break
ring = Image.open(os.path.join(assets, rg["file"])).convert("RGB")
got = region(rg["x"], rg["y"], rg["w"], rg["h"])
if not any(got == pack(ring.crop((rg["w"] * i, 0, rg["w"] * (i + 1), rg["h"]))) for i in range(rg["frames"])):
    bad.append("the ring box is none of ring.png's frames")
lb = lay["label"]
want = Image.new("RGB", (800, lb["h"]), tuple(lay["ground"]))
pieces = [Image.open(os.path.join(assets, lb["files"][step])).convert("RGB")]
if pct >= 0:
    sheet = Image.open(os.path.join(assets, lb["glyphs"])).convert("RGB")
    for ch in ": %d%%" % pct:
        x, w = lb["index"][ch]
        pieces.append(sheet.crop((x, 0, x + w, lb["h"])))
x = (800 - sum(p.width for p in pieces)) // 2
for p in pieces:
    want.paste(p, (x, 0)); x += p.width
if region(0, lb["y"], 800, lb["h"]) != pack(want):
    bad.append("label line is not label-%s.png%s" % (step, " with %d%%" % pct if pct >= 0 else ""))
bb = lay["bar"]
bar = unpack(region(0, bb["y"], 800, bb["h"]), 800, bb["h"])
mid = bb["top"] - bb["y"] + bb["thick"] // 2
fillc, trackc = tuple(lay["fill"]), tuple(lay["track"])
def near(a, b):
    return all(abs(i - j) <= 8 for i, j in zip(a, b))
if pct >= 0:
    edge = bb["x0"] + (bb["x1"] - bb["x0"]) * pct // 100
    if pct > 5 and not near(bar.getpixel((bb["x0"] + 10, mid)), fillc):
        bad.append("bar not filled at its start")
    if pct < 95 and not near(bar.getpixel((bb["x1"] - 10, mid)), trackc):
        bad.append("bar filled at its end")
    if 10 < pct < 90 and not (near(bar.getpixel((edge - 8, mid)), fillc) and near(bar.getpixel((edge + 8, mid)), trackc)):
        bad.append("bar not filled to %d%%" % pct)
else:
    row = [bar.getpixel((x, mid)) for x in range(bb["x0"] + 8, bb["x1"] - 8)]
    if not any(near(c, fillc) for c in row) or not any(near(c, trackc) for c in row):
        bad.append("no moving segment on the track")
tm = lay["time"]
t = unpack(region(0, tm["y"], 800, tm["h"]), 800, tm["h"])
if len(t.getcolors(1 << 20) or []) < 3:
    bad.append("no elapsed time")
unpack(region(0, 0, 800, 480), 800, 480).save(os.path.join(shots, shot))
print("\n".join(bad))
EOF
}

# As installed, in one folder: ad5x-fb-progress loads ad5x-fb-show (its
# packing code) from next to itself, and the two are in different packages
# since PR #123 (ad5x-system, kiln-system)
mkdir -p "$T/hbin"
cp "$BIN/ad5x-fb-progress" "$KBIN/ad5x-fb-show" "$T/hbin/"
HELPER=$T/hbin/ad5x-fb-progress
gone() {	# PID [SECONDS]: the process has ended within SECONDS (2)
	local n=0
	while kill -0 "$1" 2>/dev/null; do
		[ $n -ge $((${2:-2} * 10)) ] && return 1
		sleep 0.1; n=$((n + 1))
	done
}

echo "== ad5x-fb-progress ($(python3 -c 'import PIL; print("Pillow", PIL.__version__)'))"
LOGF=$T/nations.log
for c in "32 3200" "32 3328" "16 1600" "16 1664"; do
	set -- $c; B=$1 ST=$2
	fake "$B" "$ST"
	"$KBIN/ad5x-fb-show" "$S/mcu-updating.jpg" "$T/fb0" "$T/sys"
	cp "$T/fb0" "$T/fb0.before"
	echo check > "$T/state"
	"$HELPER" --state "$T/state" "$S/progress" "$T/fb0" "$T/sys" 2> "$T/err" & hp=$!
	sleep 1.2
	out=$(fbcheck "$B" "$ST" "$T/fb0.before" check -1 "fb$B-$ST-checking.png")
	check "$B bpp, stride $ST, checking: only its parts drawn, moving bar" '[ -z "$out" ]'
	[ -z "$out" ] || echo "$out" | sed 's/^/    /'
	# the flasher's log after the state file (as ad5x-mcu writes them)
	echo "mainboard $LOGF" > "$T/state"; sleep 0.05
	printf 'Connect the device at baudrate 9600 ... Connected!\nWriting: 12%% (5000/41432 bytes)\rWriting: 63%% (26112/41432 bytes)' > "$LOGF"
	sleep 0.8
	out=$(fbcheck "$B" "$ST" "$T/fb0.before" mainboard 63 "fb$B-$ST-mainboard-63.png")
	check "$B bpp, stride $ST, mainboard at 63%: label with 63%, bar to 63%" '[ -z "$out" ]'
	[ -z "$out" ] || echo "$out" | sed 's/^/    /'
	printf 'Transmitted frame 41/41 (100%%)\nAll frames transmitted. Sending EOT...\nSTM32Write: success.\n' > "$T/iap.log"
	sleep 0.05; echo "eboard $T/iap.log" > "$T/state"	# a log older than the state: no percentage yet
	sleep 0.8
	out=$(fbcheck "$B" "$ST" "$T/fb0.before" eboard -1 "fb$B-$ST-eboard-oldlog.png")
	check "$B bpp, stride $ST, a log older than the step: no percentage" '[ -z "$out" ]'
	[ -z "$out" ] || echo "$out" | sed 's/^/    /'
	touch "$T/iap.log"; sleep 0.8
	out=$(fbcheck "$B" "$ST" "$T/fb0.before" eboard 100 "fb$B-$ST-eboard-100.png")
	check "$B bpp, stride $ST, toolhead board at 100%" '[ -z "$out" ]'
	[ -z "$out" ] || echo "$out" | sed 's/^/    /'
	kill "$hp"; wait "$hp" 2>/dev/null; rc=$?
	check "$B bpp, stride $ST: SIGTERM ends it, quiet" '[ $rc = 143 ] && ! kill -0 $hp 2>/dev/null && [ ! -s "$T/err" ]'
done
fake 32 3200; "$KBIN/ad5x-fb-show" "$S/mcu-updating.jpg" "$T/fb0" "$T/sys"
echo "ifs $T/ifs.log" > "$T/state"; sleep 0.05; printf 'Writing 41000 bytes (41 frames)...\n\rTransmitted frame 15/41 (36%%)' > "$T/ifs.log"
cp "$T/fb0" "$T/fb0.before"
"$HELPER" --state "$T/state" "$S/progress" "$T/fb0" "$T/sys" & hp=$!; sleep 1.2; kill $hp; wait $hp 2>/dev/null
out=$(fbcheck 32 3200 "$T/fb0.before" ifs 36 "fb32-3200-ifs-36.png")
check "filament unit at 36%" '[ -z "$out" ]'
[ -z "$out" ] || echo "$out" | sed 's/^/    /'
echo start > "$T/state"
"$HELPER" --state "$T/state" "$S/progress" "$T/fb0" "$T/sys" & hp=$!; sleep 1.2; kill $hp; wait $hp 2>/dev/null
out=$(fbcheck 32 3200 "$T/fb0.before" start -1 "fb32-3200-starting.png")
check "starting the toolhead board: no percentage" '[ -z "$out" ]'

# its parent gone (ad5x-mcu killed): it ends by itself
echo check > "$T/state"
sh -c '"$1" --state "$2" "$3" "$4" "$5" & echo $! > "$6"; sleep 1' sh "$HELPER" "$T/state" "$S/progress" "$T/fb0" "$T/sys" "$T/hpid"
hp=$(cat "$T/hpid")
check "its parent gone: it ends within 1 s" 'gone $hp 1'

echo "== ad5x-fb-progress: nothing written"
for c in "24 2400" "32 3196" "16 1500"; do
	set -- $c
	fake "$1" "$2"; cp "$T/fb0" "$T/fb0.before"
	out=$("$HELPER" --state "$T/state" "$S/progress" "$T/fb0" "$T/sys" 2>&1); rc=$?
	check "$1 bpp, stride $2: exit 1, fb untouched, a message" '[ $rc = 1 ] && cmp -s "$T/fb0" "$T/fb0.before" && [ -n "$out" ]'
done
fake 32 3200; cp "$T/fb0" "$T/fb0.before"
mkdir -p "$T/badassets"; echo '{"ring": 1}' > "$T/badassets/layout.json"
out=$("$HELPER" --state "$T/state" "$T/badassets" "$T/fb0" "$T/sys" 2>&1); rc=$?
check "broken layout.json: exit 1, fb untouched" '[ $rc = 1 ] && cmp -s "$T/fb0" "$T/fb0.before" && [ -n "$out" ]'
out=$("$HELPER" --state "$T/state" "$T/none" "$T/fb0" "$T/sys" 2>&1); rc=$?
check "no assets: exit 1, fb untouched" '[ $rc = 1 ] && cmp -s "$T/fb0" "$T/fb0.before" && [ -n "$out" ]'
rm -f "$T/fb0"
out=$("$HELPER" --state "$T/state" "$S/progress" "$T/fb0" "$T/sys" 2>&1); rc=$?
check "no framebuffer: exit 1, no file made" '[ $rc = 1 ] && [ ! -e "$T/fb0" ]'
"$HELPER" >/dev/null 2>&1; rc=$?
check "no arguments: usage, exit 2" '[ $rc = 2 ]'

echo "== ad5x-fb-progress: CPU time (laptop, 10 s, a flasher's log growing)"
for c in "32 3200" "16 1600"; do
	set -- $c
	fake "$1" "$2"; "$KBIN/ad5x-fb-show" "$S/mcu-updating.jpg" "$T/fb0" "$T/sys"
	: > "$LOGF"; echo "mainboard $LOGF" > "$T/state"
	"$HELPER" --state "$T/state" "$S/progress" "$T/fb0" "$T/sys" & hp=$!
	( i=0; while [ $i -lt 100 ]; do printf '\rWriting: %d%% (%d/41432 bytes)' $i $((i * 414)) >> "$LOGF"; sleep 0.1; i=$((i + 1)); done ) &
	lp=$!
	sleep 1; t0=$(awk '{print $14 + $15}' /proc/$hp/stat)
	sleep 10; t1=$(awk '{print $14 + $15}' /proc/$hp/stat)
	kill $hp $lp 2>/dev/null; wait $hp $lp 2>/dev/null
	hz=$(getconf CLK_TCK)
	pct=$(awk -v a="$t0" -v b="$t1" -v hz="$hz" 'BEGIN { printf "%.1f", (b - a) / hz / 10 * 100 }')
	echo "  $1 bpp: $pct% of one core over 10 s (5 ticks a second)"
	echo "$1 $pct" >> "$T/cpu"
	check "$1 bpp: under 5% of one laptop core" 'awk -v p=$pct "BEGIN { exit !(p < 5) }"'
done
t0=$(date +%s.%N)
echo check > "$T/state"; fake 32 3200
"$HELPER" --state "$T/state" "$S/progress" "$T/fb0" "$T/sys" & hp=$!
# its first drawing: the time band's glyphs appear
until python3 -c 'import sys; d=open(sys.argv[1],"rb").read(); sys.exit(0 if d[3200*360:3200*392].count(b"\xaa") < 3200*32 else 1)' "$T/fb0" 2>/dev/null; do sleep 0.02; done
t1=$(date +%s.%N); kill $hp; wait $hp 2>/dev/null
echo "  start-up to its first drawing: $(awk -v a=$t0 -v b=$t1 'BEGIN { printf "%.2f s", b - a }') (Python, Pillow, the pieces packed)"

# ---------------------------------------------------------------- shells
# The shells the scripts run in: bash's sh here, the image's busybox and
# stock's BusyBox 1.31 under qemu-user when they are there
SHELLS=("sh")
NAMES=("sh (bash)")
ROOTTAR=${AD5X_TEST_ROOTFS_TAR:-$REPO/buildroot/output/images/rootfs.tar}
QEMU=$(command -v qemu-mipsel-static || command -v qemu-mipsel || true)
if [ -n "$QEMU" ] && [ -f "$ROOTTAR" ]; then
	mkdir -p "$T/img"
	tar -xf "$ROOTTAR" -C "$T/img" ./bin/busybox ./lib 2>/dev/null
	[ -x "$T/img/bin/busybox" ] && { SHELLS+=("$QEMU -L $T/img $T/img/bin/busybox sh"); NAMES+=("image busybox"); }
fi
STOCK5X=$REPO/firmware/ff-repo/stock5x
if [ -n "$QEMU" ] && [ -x "$STOCK5X/bin/busybox" ]; then
	SHELLS+=("$QEMU -L $STOCK5X $STOCK5X/bin/busybox sh"); NAMES+=("stock BusyBox 1.31")
fi

# A fake cmd_jpeg_display: 0.3 s a picture, logged at its start and end
mkdir -p "$T/shim"
cat > "$T/shim/cmd_jpeg_display" <<'EOF'
#!/bin/sh
echo "begin ${1##*/}" >> "$FAKELOG"
sleep 0.3
echo "end ${1##*/}" >> "$FAKELOG"
EOF
chmod 755 "$T/shim/cmd_jpeg_display"
# The helper as the image has it: ad5x-fb-show next to it
mkdir -p "$T/ubin"
cp "$BIN/ad5x-fb-progress" "$KBIN/ad5x-fb-show" "$T/ubin/"
export PATH="$T/shim:$T/ubin:$PATH"

# loops_ok LOG LAST: frames were cycled, LAST came last and was not cut,
# every picture begun was finished, and nothing after LAST
loops_ok() {
	awk -v last="$2" '
		/^begin/ { if (open) bad = 1; open = $2; n++; if ($2 ~ /-[0-9]+\.jpg$/) frames++; lastb = $2 }
		/^end/ { if ($2 != open) bad = 1; open = "" }
		END { exit !(!bad && open == "" && frames >= 1 && lastb == last) }' "$1"
}
settled() {	# LOG: nothing added within 2 s (no loop or helper left)
	local a b
	a=$(wc -l < "$1"); sleep 2; b=$(wc -l < "$1")
	[ "$a" = "$b" ]
}
# The functions as shipped, cut out of the scripts
sed -n '/^kernel() {/,/^}/p; /^show() {/,/^}/p; /^# Something moving on the board update screen/,/^klippy_running() {/p' "$MCU" |
	grep -v '^klippy_running() {' > "$T/mcu-fns.sh"
sed -n '/^ANIM=$/,/^trap anim_stop EXIT$/p' "$INST" > "$T/inst-fns.sh"
sed -n '/^refuse() {$/,/^}$/p' "$INST" > "$T/inst-refuse.sh"
sed -n '/^ANIM=$/,/^trap anim_stop EXIT$/p' "$FFI" > "$T/ffi-fns.sh"

for i in "${!SHELLS[@]}"; do
	SH=${SHELLS[$i]}
	echo "== ad5x-mcu's progress, stock kernel: frames with cmd_jpeg_display (${NAMES[$i]})"
	mkdir -p "$T/dev" "$T/run" "$T/data"; : > "$T/dev/fb0"
	export FAKELOG=$T/jpeg.log
	cat > "$T/drv-mcu.sh" <<EOF
AD5X_KERNEL=stock AD5X_DEV=$T/dev AD5X_SYS=$T/sys AD5X_RUN=$T/run AD5X_SCREENS=$S LOG=$T/mcu.log
. $T/mcu-fns.sh
show mcu-updating; progress_start
progress mainboard $T/nations.log
sleep \${1:-3}
show mcu-failed
EOF
	: > "$FAKELOG"; : > "$T/mcu.log"
	$SH "$T/drv-mcu.sh" 3; rc=$?
	check "frames cycled, then mcu-failed last and whole, exit 0" '[ $rc = 0 ] && loops_ok "$FAKELOG" mcu-failed.jpg'
	check "nothing drawn afterwards, no loop left" 'settled "$FAKELOG" && ! pgrep -f "$T/drv-mcu.sh" >/dev/null'
	check "the state file removed" '[ ! -e "$T/run/mcu-progress" ]'
	for sig in TERM KILL; do
		: > "$FAKELOG"
		$SH "$T/drv-mcu.sh" 30 & dp=$!
		sleep 2.2; kill -$sig $dp; wait $dp 2>/dev/null
		check "ad5x-mcu killed ($sig): nothing drawing within 2 s" 'sleep 2 && settled "$FAKELOG" && ! pgrep -f "$T/drv-mcu.sh" >/dev/null'
	done

	echo "== ad5x-install.sh's show() (${NAMES[$i]})"
	cat > "$T/drv-inst.sh" <<EOF
usb=1 SCREENS=$S AD5X_DEV=$T/dev
. $T/inst-fns.sh
show step2
sleep \${1:-3}
show step3
sleep 2.5
show \${2:-done}
EOF
	: > "$FAKELOG"
	$SH "$T/drv-inst.sh" 3; rc=$?
	check "step2's and step3's frames, then done last and whole" '[ $rc = 0 ] && loops_ok "$FAKELOG" done.jpg && grep -q "begin step3-1.jpg" "$FAKELOG"'
	check "done shown once, nothing afterwards, no loop left" '[ $(grep -c "begin done.jpg" "$FAKELOG") = 1 ] && settled "$FAKELOG" && ! pgrep -f "$T/drv-inst.sh" >/dev/null'
	: > "$FAKELOG"
	$SH "$T/drv-inst.sh" 1.5 failed
	check "a failure: failed last and whole" 'loops_ok "$FAKELOG" failed.jpg && settled "$FAKELOG"'
	# refuse(): the refusal's own screen (REFUSE_SCREEN), refused.jpg
	# without one and for one the stick doesn't have; exit 3
	for rs in retry "" nosuch; do
		want=${rs:-refused}; [ "$rs" = nosuch ] && want=refused
		printf '%s\n' "usb=1 SCREENS=$S AD5X_DEV=$T/dev" ". $T/inst-fns.sh" "log() { :; }" ". $T/inst-refuse.sh" \
			"show step1" "sleep 1.5" "REFUSE_SCREEN=$rs" "refuse test" "exit 0" > "$T/drv-inst4.sh"
		: > "$FAKELOG"
		$SH "$T/drv-inst4.sh"; rc=$?
		check "refuse() with REFUSE_SCREEN='$rs': $want last and whole, exit 3" '[ $rc = 3 ] && [ -s "$T/inst-refuse.sh" ] && loops_ok "$FAKELOG" $want.jpg && settled "$FAKELOG"'
	done
	# exit in the middle of a step (fail(): show failed, exit 1): the exit trap
	printf '%s\n' "usb=1 SCREENS=$S AD5X_DEV=$T/dev" ". $T/inst-fns.sh" "show step4" "sleep 2" "exit 1" > "$T/drv-inst2.sh"
	: > "$FAKELOG"
	$SH "$T/drv-inst2.sh"; rc=$?
	check "exit during a step: the loop stopped by the exit trap, exit 1 kept" '[ $rc = 1 ] && settled "$FAKELOG" && ! grep -q "^begin" <(tail -1 "$FAKELOG") && ! pgrep -f "$T/drv-inst2.sh" >/dev/null'
	for sig in TERM KILL; do
		: > "$FAKELOG"
		$SH "$T/drv-inst.sh" 30 & dp=$!
		sleep 2.2; kill -$sig $dp; wait $dp 2>/dev/null
		check "installer killed ($sig): nothing drawing within 2 s" 'sleep 2 && settled "$FAKELOG" && ! pgrep -f "$T/drv-inst.sh" >/dev/null'
	done
	# without --usb (SSH): no screens at all
	printf '%s\n' "usb= SCREENS=$S AD5X_DEV=$T/dev" ". $T/inst-fns.sh" "show step2" "sleep 1.5" "show done" > "$T/drv-inst3.sh"
	: > "$FAKELOG"; $SH "$T/drv-inst3.sh"
	check "over SSH (no --usb): nothing shown" '[ ! -s "$FAKELOG" ]'

	echo "== flashforge_init.sh's screen() (${NAMES[$i]})"
	mkdir -p "$T/stick/ad5x-install"; rm -rf "$T/stick/ad5x-install/screens"; ln -s "$S" "$T/stick/ad5x-install/screens"
	printf '%s\n' "B=$T/stick/ad5x-install" ". $T/ffi-fns.sh" "screen step1" "sleep 2.5" "anim_stop" "screen failed" > "$T/drv-ffi.sh"
	: > "$FAKELOG"; $SH "$T/drv-ffi.sh"
	check "step1's frames while the stick is checked, then failed last and whole" 'loops_ok "$FAKELOG" failed.jpg && settled "$FAKELOG"'
done

echo "== ad5x-mcu's progress, Kiln's kernel: ad5x-fb-progress (sh)"
for c in "32 3200" "16 1664"; do
	set -- $c; B=$1 ST=$2
	fake "$B" "$ST"; rm -rf "$T/sysroot"; mkdir -p "$T/sysroot/class/graphics"
	ln -s "$T/sys" "$T/sysroot/class/graphics/fb0"; ln -sf "$T/fb0" "$T/dev/fb0"
	cat > "$T/drv-own.sh" <<EOF
AD5X_KERNEL=own AD5X_DEV=$T/dev AD5X_SYS=$T/sysroot AD5X_RUN=$T/run AD5X_SCREENS=$S LOG=$T/mcu.log
. $T/mcu-fns.sh
show mcu-updating; progress_start
echo \$PROG > $T/hpid
progress eboard $T/iap.log
printf 'Writing 41000 bytes (41 frames)...\rTransmitted frame 20/41 (48%%)' > $T/iap.log
sleep \${1:-2.5}
cp $T/fb0 $T/fb0.during
show \${2:-mcu-powercycle}
EOF
	: > "$T/mcu.log"
	sh "$T/drv-own.sh" 2.5; rc=$?
	hp=$(cat "$T/hpid")
	python3 -c 'import sys; open(sys.argv[1], "wb").write(b"\xaa" * int(sys.argv[2]) * 480 * 3)' "$T/want" "$ST"
	"$KBIN/ad5x-fb-show" "$S/mcu-powercycle.jpg" "$T/want" "$T/sys"
	check "$B bpp: the helper drew while it ran (toolhead board at 48%)" \
		'[ -n "$hp" ] && ! cmp -s <(head -c $((ST * 480)) "$T/fb0.during") <(head -c $((ST * 480)) "$T/want")'
	python3 - "$T/fb0.during" "$B" "$ST" "$SHOTS/mcu-$B-$ST-eboard-48.png" <<'EOF'
import sys
from PIL import Image
d, bpp, stride, out = open(sys.argv[1], "rb").read(), int(sys.argv[2]), int(sys.argv[3]), sys.argv[4]
px = []
for y in range(480):
    row = d[y * stride:y * stride + 800 * bpp // 8]
    for i in range(0, len(row), bpp // 8):
        if bpp == 32:
            px.append((row[i + 2], row[i + 1], row[i]))
        else:
            v = row[i] | row[i + 1] << 8
            px.append(((v >> 11) << 3, ((v >> 5) & 63) << 2, (v & 31) << 3))
im = Image.new("RGB", (800, 480))
im.putdata(px)
im.save(out)
EOF
	sleep 1
	check "$B bpp: afterwards exactly mcu-powercycle.jpg (nothing drawn after show())" 'cmp -s "$T/fb0" "$T/want"'
	check "$B bpp: the helper gone, exit 0, the start logged" '[ $rc = 0 ] && ! kill -0 $hp 2>/dev/null && grep -q "progress shown (pid $hp)" "$T/mcu.log"'
done
fake 32 3200; ln -sf "$T/fb0" "$T/dev/fb0"
sh "$T/drv-own.sh" 30 & dp=$!
sleep 2.5; hp=$(cat "$T/hpid"); kill -KILL $dp; wait $dp 2>/dev/null
check "ad5x-mcu killed (KILL): the helper ends by itself within 1 s" 'gone $hp 1'
# no ad5x-fb-progress: the board update goes on without it, quietly
mkdir -p "$T/nohelper"; ln -sf "$KBIN/ad5x-fb-show" "$T/nohelper/ad5x-fb-show"
fake 32 3200; : > "$T/mcu.log"
PATH="$T/shim:$T/nohelper:/usr/bin:/bin" sh "$T/drv-own.sh" 0.5 > "$T/err" 2>&1; rc=$?
check "no helper installed: exit 0, quiet, no progress started" '[ $rc = 0 ] && [ ! -s "$T/err" ] && ! grep -q "progress shown" "$T/mcu.log" && [ -z "$(cat "$T/hpid")" ]'

echo "== shots in $SHOTS"
ls "$SHOTS" | sed 's/^/    /'
[ $fails = 0 ] && echo "all passed" || echo "$fails failed"
[ $fails = 0 ]
