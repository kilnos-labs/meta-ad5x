#!/bin/bash
# Test ad5x-mcu flash-ifs and the IFS lines of ad5x-mcu status on the
# laptop, with no printer: the image's own ad5x-mcu script run with its test
# overrides (AD5X_DATA, AD5X_DEV, AD5X_RUN, AD5X_MCU_FW, AD5X_USERSHARE).
# ad5x-flash-ifs is a stub in the test's PATH; ad5x-mcu-version is a stub too.
# Cases: the flasher fails (error, nothing recorded); the flasher succeeds
# (the IFS reports the version); no enable file with Kiln's own Klipper image
# (refused, nothing sent to the IFS); the flasher is missing (error); another
# Klipper image the IFS doesn't answer for (error, as before); Flashforge's
# image (stock ifs.hex, told by its F19 answer string) with no F19 answer
# (error, Klipper IFS off) and with a fake stock IFS on a pty answering F19
# (success, recorded as "flashforge 3.0.7", ifs-klipper.enable removed, no
# Klipper identify sent); Flashforge's image without the enable file
# (written all the same: going back to stock needs no Klipper opt-in);
# another Klipper image without it (refused). "ad5x-mcu status" without the
# enable file: a stock IFS (F19 answer, shown as "flashforge 3.0.7", no
# Klipper identify sent), a Klipper IFS (no F19 answer, then identify), and
# Klipper running (nothing sent to the IFS).
# The image checks before anything is sent (PR #41 review): a wrong start
# address, a bad checksum, no end record, a stack pointer the IFS
# bootloader refuses, a reset vector outside the image: refused, nothing
# sent. "flash-ifs stock": Flashforge's ifs.hex from stock's newest control
# directory on the usershare, written when its md5sum.list entry matches;
# refused (nothing sent) without the entry, with a wrong md5, or when it
# is not Flashforge's firmware. F37 on every try while the bootloader
# doesn't answer. With IFS_FW_STATUS (the agent's switch): the phases and
# the reason of a failure.
#
# usage: tools/test_ifs_flash.sh [WORKDIR]
set -uo pipefail
REPO=$(cd "$(dirname "$0")/.." && pwd)
MCU=${AD5X_MCU_SCRIPT:-$REPO/buildroot/package/ad5x-system/bin/ad5x-mcu}
# its lib/stock-ifs.sh (stock's IFS step off when it arms stock's update, #124)
export AD5X_LIB=${AD5X_LIB:-$REPO/buildroot/package/flashforge-x2600/lib}
WORK=${1:-/tmp/ad5x-ifsflash}
rm -rf "$WORK"
mkdir -p "$WORK/data/ad5x" "$WORK/fw" "$WORK/dev" "$WORK/run" "$WORK/bin" \
	"$WORK/us/PROGRAM/control/1.1.1"
pass=0 fail=0
ok() { echo "PASS: $1"; pass=$((pass + 1)); }
ko() { echo "FAIL: $1"; fail=$((fail + 1)); }

echo "v-test" > "$WORK/fw/VERSION"
# mkhex FILE [TEXT] [SP] [START] [RESET]: an Intel hex image as the IFS
# bootloader takes it (vector table at 0x08010000, then TEXT)
mkhex() {
	python3 - "$@" <<'EOF'
import struct, sys
path = sys.argv[1]
text = sys.argv[2].encode() if len(sys.argv) > 2 else b"klipper"
sp = int(sys.argv[3], 16) if len(sys.argv) > 3 else 0x20008000
start = int(sys.argv[4], 16) if len(sys.argv) > 4 else 0x08010000
reset = int(sys.argv[5], 16) if len(sys.argv) > 5 else start + 0x11
data = struct.pack("<II", sp, reset) + b"\x00" * 8 + text + b" \x00" + b"\xff" * 4
out = [":02000004%04X" % (start >> 16)]
out[0] += "%02X" % (-sum(bytes.fromhex(out[0][1:])) & 0xff)
for off in range(0, len(data), 16):
    chunk = data[off:off + 16]
    a = (start & 0xffff) + off
    rec = bytes([len(chunk), a >> 8, a & 0xff, 0]) + chunk
    out.append(":" + (rec + bytes([-sum(rec) & 0xff])).hex().upper())
out.append(":00000001FF")
open(path, "w").write("\n".join(out) + "\n")
EOF
}
mkhex "$WORK/fw/ifs.hex" "klipper v-test"
: > "$WORK/dev/ttyS4"
export CALLS=$WORK/calls FAILF=$WORK/flash-fails
cat > "$WORK/bin/ad5x-flash-ifs" <<'EOF'
#!/bin/sh
echo "ad5x-flash-ifs $*" >> "$CALLS"
[ -f "$FAILF" ] && { echo "erase error"; exit 1; }
echo "STM32Write: success."
echo "No start command sent (the board starts its application itself)."
exit 0
EOF
export SILENTF=$WORK/ifs-silent VERCALLS=$WORK/version-calls
cat > "$WORK/bin/ad5x-mcu-version" <<'EOF'
#!/bin/sh
echo "ad5x-mcu-version $*" >> "$VERCALLS"
[ -f "$SILENTF" ] && exit 1
cat "$AD5X_MCU_FW/VERSION"
EOF
chmod 755 "$WORK/bin/ad5x-flash-ifs" "$WORK/bin/ad5x-mcu-version"

run() {	# runs ad5x-mcu flash-ifs with the test overrides; PATH_EXTRA sets the tools' PATH
	env PATH="${PATH_EXTRA:-$WORK/bin:$PATH}" AD5X_DATA="$WORK/data" AD5X_DEV="$WORK/dev" \
		AD5X_RUN="$WORK/run" AD5X_MCU_FW="$WORK/fw" \
		AD5X_USERSHARE="$WORK/us" AD5X_SCREENS="$WORK/fw" \
		sh "$MCU" flash-ifs "$WORK/fw/ifs.hex"
}
calls() { cat "$CALLS" 2>/dev/null; }

# 1. The flasher fails: the error says so, nothing is recorded
rm -f "$CALLS"; touch "$FAILF"
touch "$WORK/data/ad5x/ifs-klipper.enable"
run > "$WORK/case1.out" 2>&1; rc=$?
if [ $rc -ne 0 ] && grep -q "ifs: flashing failed" "$WORK/case1.out" &&
	[ ! -f "$WORK/data/ad5x/mcu/ifs" ]; then
	ok "flasher fails: error, exit $rc, nothing recorded"
else
	ko "flasher fails: exit $rc, output $(cat "$WORK/case1.out")"
fi

# 2. The flasher succeeds: the version is recorded
rm -f "$CALLS" "$FAILF"
run > "$WORK/case2.out" 2>&1; rc=$?
if [ $rc -eq 0 ] && grep -q "^ad5x-flash-ifs" "$CALLS" &&
	[ "$(cat "$WORK/data/ad5x/mcu/ifs" 2>/dev/null)" = "v-test" ]; then
	ok "flasher succeeds: IFS reports v-test"
else
	ko "flasher succeeds: exit $rc, calls $(calls | tr '\n' ' ')"
fi

# 3. No enable file, Kiln's own (Klipper) image: refused, nothing is sent to the IFS
rm -f "$CALLS" "$WORK/data/ad5x/ifs-klipper.enable"
run > "$WORK/case3.out" 2>&1; rc=$?
if [ $rc -ne 0 ] && grep -q "ifs-klipper.enable" "$WORK/case3.out" && [ ! -s "$CALLS" ] 2>/dev/null; then
	ok "no enable file: refused, nothing sent"
else
	ko "no enable file: exit $rc, output $(cat "$WORK/case3.out")"
fi

# 4. The flasher is missing: the error says so, nothing is sent
rm -f "$CALLS"; touch "$WORK/data/ad5x/ifs-klipper.enable"
mkdir -p "$WORK/nobin"; cp "$WORK/bin/ad5x-mcu-version" "$WORK/nobin/"
run_nobin() { env PATH="$WORK/nobin:/usr/bin:/bin" AD5X_DATA="$WORK/data" AD5X_DEV="$WORK/dev" \
	AD5X_RUN="$WORK/run" AD5X_MCU_FW="$WORK/fw" AD5X_USERSHARE="$WORK/us" AD5X_SCREENS="$WORK/fw" \
	sh "$MCU" flash-ifs "$WORK/fw/ifs.hex"; }
run_nobin > "$WORK/case4.out" 2>&1; rc=$?
if [ $rc -ne 0 ] && grep -q "ad5x-flash-ifs missing" "$WORK/case4.out" && [ ! -s "$CALLS" ] 2>/dev/null; then
	ok "flasher missing: error, nothing sent"
else
	ko "flasher missing: exit $rc, output $(cat "$WORK/case4.out")"
fi

runhex() {	# HEX: ad5x-mcu flash-ifs HEX with the test overrides
	env PATH="$WORK/bin:$PATH" AD5X_DATA="$WORK/data" AD5X_DEV="$WORK/dev" \
		AD5X_RUN="$WORK/run" AD5X_MCU_FW="$WORK/fw" \
		AD5X_USERSHARE="$WORK/us" AD5X_SCREENS="$WORK/fw" \
		sh "$MCU" flash-ifs "$1"
}

# 5. Another Klipper image (no F19 answer string), the IFS doesn't answer as
# Klipper: the Klipper check fails as before, the enable file stays
mkhex "$WORK/klipper-other.hex" "another klipper build"
rm -f "$CALLS" "$VERCALLS"; touch "$SILENTF" "$WORK/data/ad5x/ifs-klipper.enable"
runhex "$WORK/klipper-other.hex" > "$WORK/case5.out" 2>&1; rc=$?
if [ $rc -ne 0 ] && grep -q "flashed, but it reports 'nothing'" "$WORK/case5.out" &&
	[ -s "$VERCALLS" ] && [ -f "$WORK/data/ad5x/ifs-klipper.enable" ]; then
	ok "other Klipper image, no answer: error, enable file kept"
else
	ko "other Klipper image, no answer: exit $rc, output $(cat "$WORK/case5.out")"
fi

# Flashforge's image: the F19 answer string split over two hex records
mkhex "$WORK/stock.hex" "F19 ok. four color. version: 3.0.7" 20007498

# 6. Flashforge's image, nothing answers F19 (ttyS4 is a plain file here):
# written, the error says so, Klipper IFS off, no Klipper identify sent
rm -f "$CALLS" "$VERCALLS" "$SILENTF" "$WORK/data/ad5x/mcu/ifs"
touch "$WORK/data/ad5x/ifs-klipper.enable"
runhex "$WORK/stock.hex" > "$WORK/case6.out" 2>&1; rc=$?
if [ $rc -ne 0 ] && grep -q "^ad5x-flash-ifs" "$CALLS" &&
	grep -q "Flashforge's firmware written, but it doesn't answer F19" "$WORK/case6.out" &&
	[ ! -f "$WORK/data/ad5x/ifs-klipper.enable" ] && [ ! -s "$VERCALLS" ] &&
	[ ! -f "$WORK/data/ad5x/mcu/ifs" ]; then
	ok "stock image, no F19 answer: error, Klipper IFS off"
else
	ko "stock image, no F19 answer: exit $rc, output $(cat "$WORK/case6.out")"
fi

fake_stock_ifs() {	# a stock IFS on a pty at $WORK/dev/ttyS4 answering F19; what it gets goes to $WORK/ifs-rx
	rm -f "$WORK/dev/ttyS4" "$WORK/ifs-up" "$WORK/ifs-rx"
	python3 - "$WORK/dev/ttyS4" "$WORK/ifs-up" "$WORK/ifs-rx" <<'EOF' &
import os, pty, select, sys, time
m, s = pty.openpty()
os.symlink(os.ttyname(s), sys.argv[1])
open(sys.argv[2], "w").close()
buf = b""
end = time.time() + 60
while time.time() < end:
    if select.select([m], [], [], 0.2)[0]:
        d = os.read(m, 256)
        with open(sys.argv[3], "ab") as f:
            f.write(d)
        buf += d
        if b"F19" in buf:
            buf = b""
            os.write(m, b"F19 ok. four color. version: 3.0.7 ")
EOF
	fake=$!
	for _ in $(seq 50); do [ -f "$WORK/ifs-up" ] && break; sleep 0.1; done
}
stop_fake() {	# back to a plain file on ttyS4: nothing answers
	kill $fake 2>/dev/null; wait $fake 2>/dev/null
	rm -f "$WORK/dev/ttyS4"; : > "$WORK/dev/ttyS4"
}

# 7. Flashforge's image, a fake stock IFS on a pty answers F19: success
rm -f "$CALLS" "$VERCALLS"
touch "$WORK/data/ad5x/ifs-klipper.enable"
fake_stock_ifs
runhex "$WORK/stock.hex" > "$WORK/case7.out" 2>&1; rc=$?
stop_fake
if [ $rc -eq 0 ] && grep -q "ifs: flashforge 3.0.7 (Flashforge's firmware, not Klipper)" "$WORK/case7.out" &&
	grep -q "Klipper IFS off" "$WORK/case7.out" &&
	[ "$(cat "$WORK/data/ad5x/mcu/ifs" 2>/dev/null)" = "flashforge 3.0.7" ] &&
	[ ! -f "$WORK/data/ad5x/ifs-klipper.enable" ] && [ ! -s "$VERCALLS" ]; then
	ok "stock image, F19 answers: success, recorded, Klipper IFS off"
else
	ko "stock image, F19 answers: exit $rc, output $(cat "$WORK/case7.out")"
fi

# 8. Flashforge's image without the enable file: written and checked with
# F19 all the same (going back to stock needs no Klipper opt-in)
rm -f "$CALLS" "$VERCALLS" "$WORK/data/ad5x/ifs-klipper.enable" "$WORK/data/ad5x/mcu/ifs"
fake_stock_ifs
runhex "$WORK/stock.hex" > "$WORK/case8.out" 2>&1; rc=$?
stop_fake
if [ $rc -eq 0 ] && grep -q "^ad5x-flash-ifs" "$CALLS" &&
	grep -q "ifs: flashforge 3.0.7 (Flashforge's firmware, not Klipper)" "$WORK/case8.out" &&
	! grep -q "Klipper IFS off" "$WORK/case8.out" &&
	[ "$(cat "$WORK/data/ad5x/mcu/ifs" 2>/dev/null)" = "flashforge 3.0.7" ] &&
	[ ! -f "$WORK/data/ad5x/ifs-klipper.enable" ] && [ ! -s "$VERCALLS" ]; then
	ok "stock image, no enable file: written, F19 answers, recorded"
else
	ko "stock image, no enable file: exit $rc, output $(cat "$WORK/case8.out")"
fi

# 9. Another Klipper image without the enable file: refused, nothing sent
rm -f "$CALLS" "$VERCALLS"
runhex "$WORK/klipper-other.hex" > "$WORK/case9.out" 2>&1; rc=$?
if [ $rc -ne 0 ] && grep -q "no Klipper on the IFS without" "$WORK/case9.out" &&
	[ ! -s "$CALLS" ] && [ ! -s "$VERCALLS" ]; then
	ok "other Klipper image, no enable file: refused, nothing sent"
else
	ko "other Klipper image, no enable file: exit $rc, output $(cat "$WORK/case9.out")"
fi

runstatus() {	# ad5x-mcu status with the test overrides; PATH_EXTRA goes before the stubs
	env PATH="${PATH_EXTRA:+$PATH_EXTRA:}$WORK/bin:$PATH" AD5X_DATA="$WORK/data" AD5X_DEV="$WORK/dev" \
		AD5X_RUN="$WORK/run" AD5X_MCU_FW="$WORK/fw" \
		AD5X_USERSHARE="$WORK/us" AD5X_SCREENS="$WORK/fw" \
		sh "$MCU" status
}

# 10. status, no enable file, a stock IFS: shown as Flashforge's firmware
# with its F19 version; no Klipper identify sent to it
rm -f "$VERCALLS"
fake_stock_ifs
runstatus > "$WORK/case10.out" 2>&1; rc=$?
stop_fake
if [ $rc -eq 0 ] && grep -qx "ifs=flashforge 3.0.7" "$WORK/case10.out" &&
	grep -qx "ifs_flashed=flashforge 3.0.7" "$WORK/case10.out" &&
	grep -qx "ifs_klipper_enabled=0" "$WORK/case10.out" &&
	grep -q "F19" "$WORK/ifs-rx" && ! grep -q "ttyS4" "$VERCALLS" 2>/dev/null; then
	ok "status, no enable file, stock IFS: ifs=flashforge 3.0.7, no identify sent"
else
	ko "status, no enable file, stock IFS: exit $rc, output $(cat "$WORK/case10.out")"
fi

# 11. status, no enable file, no F19 answer, the IFS answers as Klipper:
# identify asked after F19, its version shown
rm -f "$VERCALLS" "$SILENTF"
runstatus > "$WORK/case11.out" 2>&1; rc=$?
if [ $rc -eq 0 ] && grep -qx "ifs=v-test" "$WORK/case11.out" && grep -q "ttyS4" "$VERCALLS"; then
	ok "status, no enable file, Klipper IFS: ifs=v-test after identify"
else
	ko "status, no enable file, Klipper IFS: exit $rc, output $(cat "$WORK/case11.out")"
fi

# 12. status while Klipper runs: ttyS4 is Klipper's (ifs.py's serial link),
# nothing is sent to the IFS
mkdir -p "$WORK/klippybin"
printf '#!/bin/sh\necho "  123 klipper  python3 /usr/lib/klipper/klippy/klippy.py"\n' > "$WORK/klippybin/ps"
chmod 755 "$WORK/klippybin/ps"
rm -f "$VERCALLS"
fake_stock_ifs
PATH_EXTRA=$WORK/klippybin runstatus > "$WORK/case12.out" 2>&1; rc=$?
stop_fake
if [ $rc -eq 0 ] && grep -qx "ifs=(in use by Klipper)" "$WORK/case12.out" &&
	[ ! -s "$WORK/ifs-rx" ] && [ ! -s "$VERCALLS" ]; then
	ok "status while Klipper runs: ifs in use, nothing sent"
else
	ko "status while Klipper runs: exit $rc, output $(cat "$WORK/case12.out")"
fi

# 12b. the same while kiln-host runs (docs/kiln-host.md): it holds the
# boards' ports as klippy does
printf '#!/bin/sh\necho "  123 klipper  /usr/bin/kiln-host /home/klipper/printer_data/config/printer.cfg"\n' > "$WORK/klippybin/ps"
rm -f "$VERCALLS"
fake_stock_ifs
PATH_EXTRA=$WORK/klippybin runstatus > "$WORK/case12b.out" 2>&1; rc=$?
stop_fake
if [ $rc -eq 0 ] && grep -qx "ifs=(in use by Klipper)" "$WORK/case12b.out" &&
	[ ! -s "$WORK/ifs-rx" ] && [ ! -s "$VERCALLS" ]; then
	ok "status while kiln-host runs: ifs in use, nothing sent"
else
	ko "status while kiln-host runs: exit $rc, output $(cat "$WORK/case12b.out")"
fi

# 13-17. Images the IFS bootloader can't take: refused, nothing sent
touch "$WORK/data/ad5x/ifs-klipper.enable"
mkhex "$WORK/bad-start.hex" "klipper" 20008000 08000000
mkhex "$WORK/bad-sp.hex" "klipper" 20040000
mkhex "$WORK/bad-reset.hex" "klipper" 20008000 08010000 08090001
sed '$d' "$WORK/klipper-other.hex" > "$WORK/no-eof.hex"
sed '2s/.$/0/' "$WORK/klipper-other.hex" > "$WORK/bad-sum.hex"
[ "$(sed -n 2p "$WORK/bad-sum.hex")" != "$(sed -n 2p "$WORK/klipper-other.hex")" ] ||
	sed -i '2s/.$/1/' "$WORK/bad-sum.hex"
for c in "bad-start:starts at 0x08000000" "bad-sp:stack pointer 0x20040000" \
	"bad-reset:reset vector 0x08090001" "no-eof:no end-of-file record" "bad-sum:bad length or checksum"; do
	f=${c%%:*} why=${c#*:}
	rm -f "$CALLS" "$VERCALLS"
	runhex "$WORK/$f.hex" > "$WORK/case-$f.out" 2>&1; rc=$?
	if [ $rc -ne 0 ] && grep -q "not an IFS image ($why" "$WORK/case-$f.out" &&
		grep -q "nothing sent to the IFS" "$WORK/case-$f.out" && [ ! -s "$CALLS" ]; then
		ok "$f image: refused ($why), nothing sent"
	else
		ko "$f image: exit $rc, output $(cat "$WORK/case-$f.out"), calls $(calls)"
	fi
done

# 18. flash-ifs stock: Flashforge's ifs.hex from stock's newest control
# directory, its md5sum.list entry matching: written, F19 answers
C=$WORK/us/PROGRAM/control
mkdir -p "$C/1.0.9" "$C/1.1.1"
cp "$WORK/klipper-other.hex" "$C/1.0.9/ifs.hex"	# older: not used
cp "$WORK/stock.hex" "$C/1.1.1/ifs.hex"
setsum() { ( cd "$C/1.1.1" && echo "$(md5sum < ifs.hex | cut -d' ' -f1)  ./ifs.hex" > md5sum.list ); }
setsum
runstock() {	# ad5x-mcu flash-ifs stock with the test overrides
	env PATH="$WORK/bin:$PATH" AD5X_DATA="$WORK/data" AD5X_DEV="$WORK/dev" \
		AD5X_RUN="$WORK/run" AD5X_MCU_FW="$WORK/fw" \
		AD5X_USERSHARE="$WORK/us" AD5X_SCREENS="$WORK/fw" ${STATUSF:+IFS_FW_STATUS=$STATUSF} \
		sh "$MCU" flash-ifs stock
}
rm -f "$CALLS" "$VERCALLS" "$WORK/data/ad5x/mcu/ifs"
touch "$WORK/data/ad5x/ifs-klipper.enable"
fake_stock_ifs
runstock > "$WORK/case18.out" 2>&1; rc=$?
stop_fake
if [ $rc -eq 0 ] && grep -q -- "-w 20 $C/1.1.1/ifs.hex$" "$CALLS" &&
	[ "$(cat "$WORK/data/ad5x/mcu/ifs" 2>/dev/null)" = "flashforge 3.0.7" ] &&
	[ ! -f "$WORK/data/ad5x/ifs-klipper.enable" ] && [ ! -s "$VERCALLS" ]; then
	ok "flash-ifs stock: the control directory's ifs.hex, md5 checked, F19 answers"
else
	ko "flash-ifs stock: exit $rc, output $(cat "$WORK/case18.out"), calls $(calls)"
fi

# 19-21. flash-ifs stock refused, nothing sent: a wrong md5, no entry,
# not Flashforge's firmware (with a matching md5)
stock_refused() {	# NAME WANT
	rm -f "$CALLS"
	runstock > "$WORK/case-$1.out" 2>&1; rc=$?
	if [ $rc -ne 0 ] && grep -q "$2" "$WORK/case-$1.out" && [ ! -s "$CALLS" ]; then
		ok "flash-ifs stock, $1: refused, nothing sent"
	else
		ko "flash-ifs stock, $1: exit $rc, output $(cat "$WORK/case-$1.out"), calls $(calls)"
	fi
}
echo "00000000000000000000000000000000  ./ifs.hex" > "$C/1.1.1/md5sum.list"
stock_refused "wrong md5" "ifs.hex doesn't match md5sum.list"
echo "7ead35713526c3d79f83a1196676393e  ./other.bin" > "$C/1.1.1/md5sum.list"
stock_refused "no md5 entry" "has no ifs.hex with an md5sum.list entry"
cp "$WORK/klipper-other.hex" "$C/1.1.1/ifs.hex"; setsum
stock_refused "not Flashforge's" "is not Flashforge's IFS firmware"
cp "$WORK/stock.hex" "$C/1.1.1/ifs.hex"; setsum

# 22. F37 on every try: the bootloader doesn't answer twice (cable out),
# then does; every try sends F37
cat > "$WORK/bin/ad5x-flash-ifs" <<'EOF'
#!/bin/sh
echo "ad5x-flash-ifs $*" >> "$CALLS"
n=$(grep -c . "$CALLS")
[ "$n" -le 2 ] && { echo "Can not connect to board within 20s."; exit 1; }
echo "STM32Write: success."
exit 0
EOF
chmod 755 "$WORK/bin/ad5x-flash-ifs"
rm -f "$CALLS" "$VERCALLS" "$SILENTF"
touch "$WORK/data/ad5x/ifs-klipper.enable"
runhex "$WORK/fw/ifs.hex" > "$WORK/case22.out" 2>&1; rc=$?
if [ $rc -eq 0 ] && [ "$(grep -c . "$CALLS")" = 3 ] && [ "$(grep -c -- '--f37 ' "$CALLS")" = 3 ] &&
	! grep -q -- "--no-f37" "$CALLS" && grep -q "unplug the IFS cable" "$WORK/case22.out"; then
	ok "no bootloader twice, then written: F37 on all 3 tries"
else
	ko "F37 on every try: exit $rc, calls $(calls)"
fi

# 23-25. IFS_FW_STATUS: the phases, and the reason of a failure
STATUSF=$WORK/ifs-status
cat > "$WORK/bin/ad5x-flash-ifs" <<'EOF'
#!/bin/sh
echo "ad5x-flash-ifs $*" >> "$CALLS"
sed -n 's/^phase=//p' "$STATUSF" >> "$STATUSF.phases"
[ -f "$FAILF" ] && { echo "erase error"; exit 1; }
echo "STM32Write: success."
exit 0
EOF
chmod 755 "$WORK/bin/ad5x-flash-ifs"
export STATUSF
rm -f "$CALLS" "$STATUSF" "$STATUSF.phases"
touch "$WORK/data/ad5x/ifs-klipper.enable"
fake_stock_ifs
runstock > "$WORK/case23.out" 2>&1; rc=$?
stop_fake
if [ $rc -eq 0 ] && [ "$(cat "$STATUSF.phases")" = writing ] &&
	grep -qx "phase=verifying" "$STATUSF" && grep -qx "reason=" "$STATUSF"; then
	ok "status: writing while the flasher runs, then verifying, no reason"
else
	ko "status phases: exit $rc, $(cat "$STATUSF" "$STATUSF.phases" 2>&1)"
fi
rm -f "$STATUSF"; touch "$FAILF"
runstock > "$WORK/case24.out" 2>&1; rc=$?
rm -f "$FAILF"
if [ $rc -ne 0 ] && grep -qx "reason=flash_failed" "$STATUSF"; then
	ok "status: a failed write is flash_failed"
else
	ko "status flash_failed: exit $rc, $(cat "$STATUSF" 2>&1)"
fi
rm -f "$STATUSF"
echo "00000000000000000000000000000000  ./ifs.hex" > "$C/1.1.1/md5sum.list"
runstock > "$WORK/case25.out" 2>&1; rc=$?
if [ $rc -ne 0 ] && grep -qx "reason=no_stock_firmware" "$STATUSF"; then
	ok "status: no usable stock ifs.hex is no_stock_firmware"
else
	ko "status no_stock_firmware: exit $rc, $(cat "$STATUSF" 2>&1)"
fi
setsum

echo "pass=$pass fail=$fail"
[ $fail -eq 0 ]
