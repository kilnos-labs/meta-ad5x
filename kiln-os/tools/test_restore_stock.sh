#!/bin/sh
# Tests the main OS's ad5x-restore-stock (buildroot/package/ad5x-system/bin,
# issue #35): the checks before it boots the recovery OS, and what it writes
# (the boot flag, and the request that makes the recovery OS open Return to
# Flashforge firmware; under Kiln's boot loader too, where no stock copy on
# /data is needed: the recovery OS also takes a Flashforge .tgz from a stick).
# Runs on the laptop as a normal user: slot.sh, mount, wget and reboot are
# fakes in a temp directory (AD5X_LIB, AD5X_DATA, AD5X_RUN, PATH). The
# printer test is a dry run and a real run to the recovery screen, back with
# "Boot main OS" (docs/install.md, "Going back to stock").
set -u
cd "$(dirname "$0")/.." || exit 1
TOOL=$PWD/buildroot/package/ad5x-system/bin/ad5x-restore-stock

T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
export AD5X_LIB=$T/lib AD5X_DATA=$T/data AD5X_RUN=$T/run
mkdir -p $T/lib $T/bin $T/run $T/data/ad5x/stock $T/data/ad5x/mcu $T/slotA

# slot.sh: SLOT from $FAKE_SLOT, the flag in a file
cat > $T/lib/slot.sh <<EOF
SLOT=\${FAKE_SLOT-B}
rootfs_of() { echo /dev/fake-rootfs-\$1; }
set_flag() { [ "\$1" = B ] && echo ota:kernel2 > $T/flag || echo ota:kernel > $T/flag; }
read_flag() { cat $T/flag; }
boot_loader() { echo \${FAKE_LOADER:-unknown}; }
EOF
# and the real pid_alive (the recovery OS write's lock)
sed -n '/^pid_alive() {$/,/^}$/p' "$PWD/buildroot/package/flashforge-x2600/lib/slot.sh" >> $T/lib/slot.sh
grep -q '^pid_alive() {$' $T/lib/slot.sh || { echo "test_restore_stock: no pid_alive in lib/slot.sh" >&2; exit 1; }
# the real stock-ifs.sh (the Klipper IFS check, issue #124)
cp "$PWD/buildroot/package/flashforge-x2600/lib/stock-ifs.sh" $T/lib/
# mount copies the fake slot A tree; wget answers the print state
cat > $T/bin/mount <<EOF
#!/bin/sh
[ -f $T/slotA.none ] && exit 32
eval "m=\\\${\$#}"
rm -rf "\$m"; cp -r $T/slotA "\$m"
EOF
cat > $T/bin/umount <<EOF
#!/bin/sh
rm -rf "\$1"; mkdir -p "\$1"
EOF
cat > $T/bin/wget <<EOF
#!/bin/sh
[ "\${FAKE_STATE:-}" = down ] && exit 4
echo '{"result": {"status": {"print_stats": {"state": "'"\${FAKE_STATE:-standby}"'"}}}}'
EOF
cat > $T/bin/reboot <<EOF
#!/bin/sh
echo rebooted > $T/rebooted
EOF
chmod 755 $T/bin/*
export PATH=$T/bin:$PATH
# AD5X_TEST_BB_ROOT=ROOT: the tool runs under a MIPS image root's BusyBox
# ash through qemu-mipsel-static
if [ -n "${AD5X_TEST_BB_ROOT:-}" ]; then
	printf '#!/bin/sh\nexec qemu-mipsel-static -L "%s" "%s/bin/busybox" sh "$@"\n' \
		"$AD5X_TEST_BB_ROOT" "$AD5X_TEST_BB_ROOT" > "$T/bin/sh"
	chmod +x "$T/bin/sh"
	echo "under BusyBox ash ($AD5X_TEST_BB_ROOT)"
fi

stock() {
	rm -rf $T/data/ad5x/stock; mkdir -p $T/data/ad5x/stock
	( cd $T/data/ad5x/stock && echo root > rootfs.squashfs && echo kern > kernel.img &&
	  sha256sum rootfs.squashfs kernel.img > SHA256SUMS )
}
slot_a() {	# recovery | stock | main | none
	rm -rf $T/slotA $T/slotA.none; mkdir -p $T/slotA/etc
	case $1 in
	recovery) touch $T/slotA/etc/ad5x-recovery ;;
	stock) mkdir -p $T/slotA/usr/prog ;;
	main) touch $T/slotA/etc/ad5x-release ;;
	none) touch $T/slotA.none ;;
	esac
}
reset() { echo ota:kernel2 > $T/flag; rm -f $T/rebooted; rm -rf $T/data/ad5x/return-stock; echo 1 > $T/data/ad5x/mcu/eboard; stock; slot_a recovery; }

pass=0 fail=0
t() {	# name want-rc want-text cmd...
	name=$1 want=$2 text=$3; shift 3
	out=$("$@" 2>&1 < /dev/null); rc=$?
	if [ $rc = $want ] && printf '%s' "$out" | grep -q -- "$text"; then
		pass=$((pass + 1)); echo "  ok   $name"
	else
		fail=$((fail + 1)); echo "  FAIL $name (rc $rc, want $want, text '$text')"; printf '%s\n' "$out" | sed 's/^/       /'
	fi
}
check() {	# name condition...
	name=$1; shift
	if "$@"; then pass=$((pass + 1)); echo "  ok   $name"; else fail=$((fail + 1)); echo "  FAIL $name"; fi
}

reset
t "dry run: recovery in A" 0 "opens Return to Flashforge firmware" sh $TOOL --dry-run
check "dry run: flag unchanged" grep -qx ota:kernel2 $T/flag
check "dry run: no reboot" test ! -f $T/rebooted

reset
t "real run: boots recovery" 0 "rebooting" sh $TOOL --yes
check "real run: flag on slot A" grep -qx ota:kernel $T/flag
check "real run: rebooted" test -f $T/rebooted
check "real run: eboard record kept (recovery's restore drops it)" test -f $T/data/ad5x/mcu/eboard
check "real run: the recovery OS is asked to open Return to Flashforge firmware" test -f $T/data/ad5x/return-stock/request
rm -rf $T/data/ad5x/return-stock

reset
t "no answer: asks, doesn't reboot" 1 "not rebooting" sh $TOOL
check "no answer: flag unchanged" grep -qx ota:kernel2 $T/flag

reset
t "answer y: reboots" 0 "rebooting" sh -c "echo y | sh $TOOL"
check "answer y: rebooted" test -f $T/rebooted

reset; slot_a stock
t "stock still in A: starts stock" 0 "starts stock directly" sh $TOOL --yes
check "stock in A: flag on slot A" grep -qx ota:kernel $T/flag
check "stock in A: eboard record dropped" test ! -f $T/data/ad5x/mcu/eboard
check "stock in A: no request for the recovery OS" test ! -e $T/data/ad5x/return-stock/request

reset; slot_a main
t "main OS in A: refused" 1 "neither the recovery OS nor stock" sh $TOOL --yes
check "main OS in A: flag unchanged" grep -qx ota:kernel2 $T/flag
reset; slot_a none
t "slot A doesn't mount: refused" 1 "neither the recovery OS nor stock" sh $TOOL --yes

reset
t "printing: refused" 1 "a print is printing" env FAKE_STATE=printing sh $TOOL --yes
t "paused: refused" 1 "a print is paused" env FAKE_STATE=paused sh $TOOL --yes
check "printing: no reboot" test ! -f $T/rebooted
# The IFS on Kiln's Klipper firmware: stock can't drive or replace it (#124)
reset; : > $T/data/ad5x/ifs-klipper.enable
t "Klipper IFS: refused" 1 "Settings > Devices > IFS firmware" sh $TOOL --yes
t "Klipper IFS: dry run says so too" 1 "Kiln's Klipper firmware" sh $TOOL --dry-run
check "Klipper IFS: flag unchanged, no reboot, no request" sh -c "grep -qx ota:kernel2 $T/flag && test ! -f $T/rebooted && test ! -e $T/data/ad5x/return-stock/request"
rm -f $T/data/ad5x/ifs-klipper.enable
t "Moonraker down: goes on" 0 "opens Return to Flashforge firmware" env FAKE_STATE=down sh $TOOL --dry-run

reset; rm $T/data/ad5x/stock/kernel.img
t "no stock copy: refused" 1 "no saved stock system" sh $TOOL --yes
reset; echo damaged > $T/data/ad5x/stock/rootfs.squashfs
t "damaged stock copy: refused" 1 "is damaged" sh $TOOL --yes
check "damaged: flag unchanged" grep -qx ota:kernel2 $T/flag

reset
cat > $T/lib/uboot.sh <<'EOF'
uboot_started() { [ -n "${FAKE_UBOOT:-}" ]; }
EOF
t "started by Kiln's U-Boot: the recovery OS's Return to Flashforge firmware" 0 "opens Return to Flashforge firmware" env FAKE_UBOOT=1 sh $TOOL --yes
check "Kiln's U-Boot: flag on slot A, request, rebooted" sh -c "grep -qx ota:kernel $T/flag && test -f $T/data/ad5x/return-stock/request && test -f $T/rebooted"
reset; rm -rf $T/data/ad5x/return-stock
t "Kiln's U-Boot: dry run goes on" 0 "opens Return to Flashforge firmware" env FAKE_UBOOT=1 sh $TOOL --dry-run
check "Kiln's U-Boot: dry run wrote nothing" sh -c "grep -qx ota:kernel2 $T/flag && test ! -e $T/data/ad5x/return-stock/request"
t "without it (lib/uboot.sh there): goes on" 0 "opens Return to Flashforge firmware" sh $TOOL --dry-run
t "Kiln's SPL in the first MiB (U-Boot gone): goes on" 0 "opens Return to Flashforge firmware" env FAKE_LOADER=kiln sh $TOOL --dry-run
t "Flashforge's SPL: goes on" 0 "opens Return to Flashforge firmware" env FAKE_LOADER=flashforge sh $TOOL --dry-run
reset; rm -f $T/data/ad5x/stock/kernel.img
t "Kiln's boot loader, no stock copy: goes on (a .tgz on a stick)" 0 "AD5X-\*.tgz" env FAKE_LOADER=kiln sh $TOOL --dry-run
reset; slot_a stock
t "Kiln's boot loader, stock in slot A: refused" 1 "not the recovery OS, under Kiln's boot loader" env FAKE_LOADER=kiln sh $TOOL --yes
check "stock in A under Kiln's: flag unchanged" grep -qx ota:kernel2 $T/flag
rm -f $T/lib/uboot.sh

reset
t "slot A system: refused" 1 "main OS from slot A" env FAKE_SLOT=A sh $TOOL --yes
t "no slot (USB test): refused" 1 "run from the main OS in slot B" env FAKE_SLOT= sh $TOOL --yes
t "unknown option" 2 "usage" sh $TOOL --bogus

# The recovery OS write's lock: an empty or garbled one is no write (no
# wait; BusyBox's kill -0 "" succeeds), a running writer is waited for
nowait() { ! printf '%s' "$out" | grep -q 'waiting for the recovery OS write'; }
for c in "" "x1" "-1"; do
	reset; printf '%s' "$c" > $T/run/ad5x-recovery-write.pid
	t "write lock '$c': no wait, boots recovery" 0 "rebooting" sh $TOOL --yes
	check "write lock '$c': not waited for" nowait
done
reset; sh -c "sleep 3 & echo \$! > $T/run/ad5x-recovery-write.pid"
t "a running write: waited for, then boots recovery" 0 "waiting for the recovery OS write to finish" sh $TOOL --yes
check "a running write: rebooted after it" test -f $T/rebooted
rm -f $T/run/ad5x-recovery-write.pid

echo "restore-stock: $pass passed, $fail failed"
[ $fail = 0 ]
