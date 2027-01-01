#!/bin/sh
# shellcheck disable=SC2016 # checks are eval'd later
# Test the recovery OS's S06ad5x-early-pins (pins held in recovery, issue #98)
# against a fake /sys/class/gpio. Runs it with sh and, when there is one,
# busybox sh (the printer's shell).
#   tools/test_recovery_pins.sh
REPO=$(cd "$(dirname "$0")/.." && pwd)
SRC=$REPO/buildroot/board/ad5x-recovery/rootfs-overlay/etc/init.d/S06ad5x-early-pins
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
fails=0

check() {	# NAME CONDITION
	if eval "$2"; then echo "PASS  $1"; else echo "FAIL  $1"; fails=$((fails + 1)); fi
}

shells="sh"
command -v busybox >/dev/null && busybox sh -c true 2>/dev/null && shells="sh busybox_sh"
busybox_sh() { busybox sh "$@"; }

for shell in $shells; do
echo "== $shell"
# chip GPB at base 32 (6.6), PB0 already exported, PB1 not
fake() {
	rm -rf "$T/sys"; mkdir -p "$T/sys/class/gpio/gpiochip32" "$T/sys/class/gpio/gpio32"
	echo GPB > "$T/sys/class/gpio/gpiochip32/label"; echo 32 > "$T/sys/class/gpio/gpiochip32/base"
	: > "$T/sys/class/gpio/export"
}
run() {	# file content in $T/pins
	AD5X_PINS_FILE=$T/pins AD5X_SYS=$T/sys AD5X_PINS_UID=$(id -u) AD5X_PINS_LOG=$T/log $shell "$SRC" start > "$T/out" 2>&1
	echo $? > "$T/rc"
}
dir() { cat "$T/sys/class/gpio/gpio$1/direction" 2>/dev/null; }

fake; rm -f "$T/pins" "$T/log"; run
check "no file: nothing done, nothing said, exit 0" '[ ! -s "$T/out" ] && [ ! -e "$T/log" ] && [ "$(cat $T/rc)" = 0 ] && [ -z "$(dir 32)" ]'

fake; printf '# relay\nPB0 high\n' > "$T/pins"; chmod 644 "$T/pins"; run
check "PB0 high: gpio32 (GPB base 32) direction high, logged" \
	'[ "$(dir 32)" = high ] && grep -q "pins: PB0 (gpio32) held high" "$T/out" && [ ! -s "$T/sys/class/gpio/export" ]'
check "the same line in the log file" 'grep -qx "pins: PB0 (gpio32) held high" "$T/log"'

fake; printf 'PB1 low' > "$T/pins"; run
check "PB1 not exported: 33 written to export; no directory: 'could not be set', exit 0" \
	'[ "$(cat $T/sys/class/gpio/export)" = 33 ] && grep -q "PB1 (gpio33) could not be set" "$T/out" && [ "$(cat $T/rc)" = 0 ]'

fake; rm -rf "$T/sys/class/gpio/gpiochip32"; mkdir -p "$T/sys/class/gpio/gpiochip480" "$T/sys/class/gpio/gpio483"
echo GPIOB > "$T/sys/class/gpio/gpiochip480/label"; echo 480 > "$T/sys/class/gpio/gpiochip480/base"
printf 'PB3 low   # mainline\n' > "$T/pins"; run
check "mainline chip GPIOB base 480: PB3 is gpio483, low, a comment after it" '[ "$(dir 483)" = low ]'

fake; rm -rf "$T/sys/class/gpio/gpiochip32"; printf 'PB0 high\n' > "$T/pins"; run
check "no labelled chip: 32 per port, PB0 = gpio32" '[ "$(dir 32)" = high ]'

fake; printf 'PA0 high\nPB4 high\nPC11 low\nPB0 on\nPB0 high now\n* high\n' > "$T/pins"; run
check "refused: other pins (PA0, PB4, PC11), not high/low, extra words, a glob" \
	'[ -z "$(dir 32)" ] && [ "$(grep -c refused "$T/out")" = 6 ] && [ "$(cat $T/rc)" = 0 ]'

fake; printf 'PB0 high\nPB0 low\n' > "$T/pins"; run
check "a pin twice: the first kept" '[ "$(dir 32)" = high ] && grep -q "PB0 given twice" "$T/out"'

fake; for g in 33 34 35; do mkdir -p "$T/sys/class/gpio/gpio$g"; done
printf 'PB0 low\nPB1 high\nPB2 high\nPB3 low\n' > "$T/pins"; run
check "all four J19 pins" '[ "$(dir 32)$(dir 33)$(dir 34)$(dir 35)" = lowhighhighlow ]'

fake; printf 'PB0 high\n' > "$T/real"; rm -f "$T/pins"; ln -s "$T/real" "$T/pins"; run
check "a link: ignored" '[ -z "$(dir 32)" ] && grep -q "not a regular file" "$T/out"'
rm -f "$T/pins"

fake; printf 'PB0 high\n' > "$T/pins"; chmod 664 "$T/pins"; run
check "group-writable: ignored" '[ -z "$(dir 32)" ] && grep -q "writable by others" "$T/out"'
chmod 646 "$T/pins"; run
check "others-writable: ignored" '[ -z "$(dir 32)" ] && grep -q "writable by others" "$T/out"'
chmod 644 "$T/pins"

fake; AD5X_PINS_FILE=$T/pins AD5X_SYS=$T/sys AD5X_PINS_UID=4242 $shell "$SRC" start > "$T/out" 2>&1
check "not root's (another owner): ignored" '[ -z "$(dir 32)" ] && grep -q "not root.s" "$T/out"'

rm -rf "$T/sys"; mkdir -p "$T/sys"; run
check "no /sys/class/gpio (another kernel): says so, exit 0" \
	'grep -q "no /sys/class/gpio" "$T/out" && [ "$(cat $T/rc)" = 0 ]'

fake; mkdir -p "$T/pinsdir"; AD5X_PINS_FILE=$T/pinsdir AD5X_SYS=$T/sys AD5X_PINS_UID=$(id -u) $shell "$SRC" start > "$T/out" 2>&1
check "a folder in its place: ignored" 'grep -q "not a regular file" "$T/out"'
done

if [ "$fails" = 0 ]; then echo "ALL PASS"; else echo "$fails FAILED"; exit 1; fi
