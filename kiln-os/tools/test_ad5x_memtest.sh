#!/bin/sh
# Laptop test for Extended memory mode's one-time high-bank test
# (buildroot/package/ad5x-memtest, docs/memory.md). No printer, no root:
#   sh tools/test_ad5x_memtest.sh
# - ad5x-memtest-high built with this machine's cc (-Werror; also -m32,
#   the target's word size, when the compiler can), in --self-test mode:
#   a fake pagemap file keeps only present, unswapped pages with PFN
#   0x30000-0x3ffff (coverage N/65536); the 4 passes find a flipped bit
#   (in the pass that writes it), a stuck address line (--alias: only the
#   address passes see it), not one in a page outside the bank; the
#   record line "memtest: 0x3xxxxxxx reads X, Y written" from the PFN;
#   the time limit (exit 3); a page that moved (--pagemap-after), no
#   page in the bank, PFNs hidden (not root), bad arguments: not run
#   (exit 2). A whole bank (65536 pages) once. --plan: the buffer from a
#   fake /proc/zoneinfo (HighMem free less its high mark; the pagesets'
#   "high:" lines and other zones ignored) and MemFree less 48 MiB.
# - S05ad5x-memtest with a fake root and a fake program: runs only in
#   extended mode on the data partition, without tested/failed records,
#   not in USB test mode or the recovery OS; the testing marker while it
#   runs; pass and time limit -> extended-memory-tested; a fault ->
#   extended-memory-failed and a reboot; not run or killed -> nothing
#   kept; a leftover marker -> failed "start did not finish" and a reboot
#   only in extended mode; dates from lib/memory.sh's mem_when. Once
#   end to end with the real program.
# - Packaging: main OS only, after S05ad5x-data and before
#   S05ad5x-watchdog, static, the kernel options it needs.
set -u
here=$(cd "$(dirname "$0")/.." && pwd)
pkg=$here/buildroot/package/ad5x-memtest
src=$pkg/src/ad5x-memtest-high.c
script=$pkg/S05ad5x-memtest
command -v cc >/dev/null || { echo "test_ad5x_memtest: needs cc; skipped"; exit 0; }
command -v python3 >/dev/null || { echo "test_ad5x_memtest: needs python3" >&2; exit 1; }
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
pass=0; fail=0
check() {	# name, expected, actual
	if [ "$2" = "$3" ]; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $1: want [$2] got [$3]"; fi
}
has() {	# name, needle (grep -E), file
	if grep -qE -e "$2" "$3" 2>/dev/null; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $1: no [$2] in ${3#"$here"/}"; fi
}
hasnt() {	# name, needle (grep -E), file
	if grep -qE -e "$2" "$3" 2>/dev/null; then fail=$((fail+1)); echo "FAIL: $1: [$2] in ${3#"$here"/}"; else pass=$((pass+1)); fi
}

# ---- build
bins=$tmp/mt
cc -Wall -Wextra -Werror -O2 -o "$tmp/mt" "$src" || { echo "FAIL: build"; exit 1; }
if cc -m32 -Wall -Wextra -Werror -O2 -o "$tmp/mt32" "$src" 2>/dev/null; then
	bins="$bins $tmp/mt32"
else
	echo "note: no -m32 here, the 32-bit build is not tested"
fi

# pagemap FILE ENTRY...: a fake pagemap; ENTRY is a PFN (present),
# s:PFN (swapped), - (not present) or z (present, PFN hidden)
pagemap() {
	python3 - "$@" <<'EOF'
import struct, sys
out = open(sys.argv[1], "wb")
for e in sys.argv[2:]:
    if e == "-":
        v = 0
    elif e == "z":
        v = 1 << 63
    elif e.startswith("s:"):
        v = (1 << 63) | (1 << 62) | int(e[2:], 0)
    else:
        v = (1 << 63) | int(e, 0)
    out.write(struct.pack("<Q", v))
EOF
}
# st NAME ARGS...: run the program; exit code in $rc, output in $tmp/out,
# its last line in $last
st() {
	"$bin" "$@" > "$tmp/out" 2>&1
	rc=$?
	last=$(sed -n '$p' "$tmp/out")
}

# buffer pages: 0 0x30000, 1 0x30001, 2 0x2ffff (below), 3 not present,
# 4 0x30003 swapped, 5 0x3ffff (last), 6 0x40000 (above), 7 0x1000 (low),
# 8 0x3abcd
pagemap "$tmp/pm" 0x30000 0x30001 0x2ffff - s:0x30003 0x3ffff 0x40000 0x1000 0x3abcd
for bin in $bins; do
	b=${bin##*/}
	st --self-test --pagemap "$tmp/pm"
	check "$b: pass" 0 "$rc"
	check "$b: pass line" "memtest: 4/65536 high-bank pages tested, 4 passes" "${last%, * ms}"
	has "$b: pages counted" "^memtest: 9 pages mapped, 4 in the high bank$" "$tmp/out"
	# a flipped bit in page 1 (0x30001000), word 3: the first pass sees it
	st --self-test --pagemap "$tmp/pm" --fault 1:3:0x100
	check "$b: fault" 1 "$rc"
	check "$b: fault line" "memtest: 0x3000100c reads 0x3000110c, 0x3000100c written" "$last"
	has "$b: fault pass named" "fault in pass 1/4 \(address\), page 2 of 4" "$tmp/out"
	# only in the 0x55555555 pass, in the last page of the bank
	st --self-test --pagemap "$tmp/pm" --fault 5:1023:0x80000000:3
	check "$b: fault pass 3" 1 "$rc"
	check "$b: fault pass 3 line" "memtest: 0x3ffffffc reads 0xd5555555, 0x55555555 written" "$last"
	st --self-test --pagemap "$tmp/pm" --fault 8:0:1:4
	check "$b: fault pass 4 line" "memtest: 0x3abcd000 reads 0xaaaaaaab, 0xaaaaaaaa written" "$last"
	st --self-test --pagemap "$tmp/pm" --fault 8:0:1:2
	check "$b: fault pass 2 line" "memtest: 0x3abcd000 reads 0xc5432ffe, 0xc5432fff written" "$last"
	# outside the bank, not present, swapped: not tested
	for p in 2 3 4 6 7; do
		st --self-test --pagemap "$tmp/pm" --fault $p:0:0xffffffff
		check "$b: page $p not tested" 0 "$rc"
	done
	# page 0 reads what page 1 holds (an address line stuck)
	st --self-test --pagemap "$tmp/pm" --alias 0:1
	check "$b: alias found" 1 "$rc"
	check "$b: alias line" "memtest: 0x30000000 reads 0x30001000, 0x30000000 written" "$last"
	has "$b: alias in the address pass" "fault in pass 1/4" "$tmp/out"
	# the time limit
	st --self-test --pagemap "$tmp/pm" --delay-us 20000 --limit-ms 100
	check "$b: time limit" 3 "$rc"
	case "$last" in "memtest: time limit 100 ms after "[0-3]"/4 passes, 4/65536 high-bank pages, "*" ms") r=ok ;; *) r=$last ;; esac
	check "$b: time limit line" ok "$r"
	# a page moved between the start and the end
	pagemap "$tmp/pm2" 0x30000 0x30002 0x2ffff - s:0x30003 0x3ffff 0x40000 0x1000 0x3abcd
	st --self-test --pagemap "$tmp/pm" --pagemap-after "$tmp/pm2"
	check "$b: moved" 2 "$rc"
	check "$b: moved line" "memtest: not run: 1 of 4 pages moved during the test" "$last"
	# a fault still counts when pages moved
	st --self-test --pagemap "$tmp/pm" --pagemap-after "$tmp/pm2" --fault 0:0:1
	check "$b: fault and moved" 1 "$rc"
	# nothing in the bank
	pagemap "$tmp/pm3" 0x1000 0x2ffff 0x40000 -
	st --self-test --pagemap "$tmp/pm3"
	check "$b: no bank pages" 2 "$rc"
	check "$b: no bank pages line" "memtest: not run: none of the mapped pages are in the high bank" "$last"
	# PFNs hidden (not root)
	pagemap "$tmp/pm4" z z z
	st --self-test --pagemap "$tmp/pm4"
	check "$b: no PFNs" "memtest: not run: pagemap shows no page frame numbers (needs root)" "$last"
	# bad arguments
	st --self-test --pagemap "$tmp/pm" --fault 1:1024:1
	check "$b: word out of range" 2 "$rc"
	st --self-test --pagemap "$tmp/pm" --fault 99:0:1
	check "$b: page out of range" 2 "$rc"
	st --self-test --pagemap "$tmp/pm" --fault 1:0:1:5
	check "$b: pass out of range" 2 "$rc"
	st --self-test
	check "$b: no pagemap" 2 "$rc"
	st --bogus
	check "$b: unknown option" 2 "$rc"
done
bin=$tmp/mt

# a whole bank, plus pages around it
python3 - "$tmp/pmfull" <<'EOF'
import struct, sys
with open(sys.argv[1], "wb") as f:
    for pfn in [0x2fff0 + i for i in range(16)] + list(range(0x30000, 0x40000)) + [0x40000]:
        f.write(struct.pack("<Q", (1 << 63) | pfn))
EOF
st --self-test --pagemap "$tmp/pmfull"
check "whole bank" 0 "$rc"
check "whole bank line" "memtest: 65536/65536 high-bank pages tested, 4 passes" "${last%, * ms}"
st --self-test --pagemap "$tmp/pmfull" --fault 40000:17:0x10:1
check "whole bank fault" "memtest: 0x39c30044 reads 0x39c30054, 0x39c30044 written" "$last"

# ---- --plan: the buffer size
proc=$tmp/proc
mkdir -p "$proc"
zoneinfo() {	# HighMem free, its high mark (or none: no HighMem zone)
	{
		cat <<'EOF'
Node 0, zone   Normal
  pages free     50000
        boost    0
        min      700
        low      875
        high     1050
        spanned  64512
        present  64512
        managed  60000
  pagesets
    cpu: 0
              count: 10
              high:  186
              batch: 31
EOF
		[ "$1" = none ] || cat <<EOF
Node 0, zone  HighMem
  per-node stats
      nr_inactive_anon 0
  pages free     $1
        boost    0
        min      32
        low      $(($2 / 2))
        high     $2
        spanned  65536
        present  65536
        managed  65536
  pagesets
    cpu: 0
              count: 3
              high:  999999
              batch: 63
EOF
	} > "$proc/zoneinfo"
}
meminfo() { printf 'MemTotal:       490000 kB\nMemFree:        %s kB\nMemAvailable:   %s kB\n' "$1" "$1" > "$proc/meminfo"; }
zoneinfo 64000 300; meminfo 470000
st --plan --proc "$proc"
check "plan: HighMem free less its high mark" "memtest: would test up to 63700 pages (248 MiB)" "$last"
has "plan: says what it found" "HighMem 64000 pages free \(high mark 300\), MemFree 470000 kB, 48 MiB kept free: 63700 pages" "$tmp/out"
meminfo 100000
st --plan --proc "$proc"
check "plan: 48 MiB of MemFree kept" "memtest: would test up to 12712 pages (49 MiB)" "$last"
meminfo 470000
st --plan --proc "$proc" --max-mib 16
check "plan: --max-mib" "memtest: would test up to 4096 pages (16 MiB)" "$last"
st --plan --proc "$proc" --reserve-mib 460
check "plan: too little" 2 "$rc"
check "plan: too little line" "memtest: not run: too little free memory (0 pages; at least 256)" "$last"
zoneinfo none; st --plan --proc "$proc"
check "plan: no HighMem" "memtest: not run: no HighMem zone (the high bank is not in use)" "$last"
rm -f "$proc/zoneinfo"; st --plan --proc "$proc"
check "plan: no zoneinfo" 2 "$rc"

# ---- S05ad5x-memtest with a fake root
mkdir -p "$tmp/bin"
cat > "$tmp/bin/ad5x-bootlog" <<'EOF'
#!/bin/sh
echo "KEPT $*" >> "$AD5X_BOOT_LOG"
EOF
cat > "$tmp/fake-reboot" <<'EOF'
#!/bin/sh
echo reboot >> "$T/reboot"
EOF
# the program: records that it ran and whether the marker was there
cat > "$tmp/fake-memtest" <<'EOF'
#!/bin/sh
[ -e "$AD5X_DATA/ad5x/kernel/extended-memory-testing" ] && echo marker >> "$T/ran" || echo nomarker >> "$T/ran"
[ -n "${FAKE_OUT:-}" ] && printf '%s\n' "$FAKE_OUT"
exit "${FAKE_RC:-0}"
EOF
chmod 755 "$tmp/bin"/* "$tmp/fake-reboot" "$tmp/fake-memtest"
K=$tmp/root/data/ad5x/kernel
# froot MODE [FS]: a fresh fake root, /data on FS (ext4)
froot() {
	R=$tmp/root; rm -rf "$R"; mkdir -p "$R/proc" "$R/run" "$R/data/ad5x"
	printf 'MEM_KB=480000\nLOW_MEM=0\nHW_MEM_MIB=512\nMEM_MODE=%s\n' "$1" > "$R/run/ad5x-memory.conf"
	printf '/dev/root / squashfs ro 0 0\n/dev/mmcblk0p7 /data %s rw,noatime 0 0\n' "${2:-ext4}" > "$R/proc/mounts"
	echo "7.89 1.00" > "$R/proc/uptime"
	: > "$R/run/ad5x-boot.log"
	rm -f "$tmp/ran" "$tmp/reboot"
}
# srun [VAR=VALUE...]: S05 start; console in $tmp/con
srun() {
	env T="$tmp" PATH="$tmp/bin:$PATH" AD5X_DATA="$R/data" AD5X_LIB="${LIBDIR:-$tmp/nolib}" \
		AD5X_MEMORY_CONF="$R/run/ad5x-memory.conf" AD5X_BOOT_LOG="$R/run/ad5x-boot.log" \
		AD5X_MEMTEST_PROC="$R/proc" AD5X_MEMTEST_BIN="${MTBIN:-$tmp/fake-memtest}" \
		AD5X_MEMTEST_REBOOT="$tmp/fake-reboot" AD5X_RECOVERY_MARK="$R/etc/ad5x-recovery" \
		AD5X_USB= "$@" sh "$script" start > "$tmp/con" 2>&1
}
ran() { cat "$tmp/ran" 2>/dev/null || echo no; }
rebooted() { cat "$tmp/reboot" 2>/dev/null || echo no; }
ok_line="memtest: 64990/65536 high-bank pages tested, 4 passes, 4321 ms"
bad_line="memtest: 0x3000100c reads 0x3000110c, 0x3000100c written"

# standard mode: nothing
froot standard; srun FAKE_OUT="$ok_line"
check "standard: not run" no "$(ran)"
check "standard: nothing in kernel/" "" "$(ls "$K" 2>/dev/null)"

# extended, first start, pass
froot extended; srun FAKE_OUT="$ok_line" FAKE_RC=0
check "pass: run with the marker there" marker "$(ran)"
case "$(cat "$K/extended-memory-tested" 2>/dev/null)" in "$ok_line, "*UTC) r=ok ;; *) r=$(cat "$K/extended-memory-tested" 2>/dev/null) ;; esac
check "pass: tested record with the date" ok "$r"
check "pass: one line" 1 "$(wc -l < "$K/extended-memory-tested" | tr -d ' ')"
check "pass: marker removed" no "$([ -e "$K/extended-memory-testing" ] && echo yes || echo no)"
check "pass: no failure" no "$([ -e "$K/extended-memory-failed" ] && echo yes || echo no)"
check "pass: no reboot" no "$(rebooted)"
has "pass: boot log" "^7\.89   $ok_line$" "$R/run/ad5x-boot.log"
has "pass: console" "testing the high memory bank once" "$tmp/con"
check "pass: record readable by all" "-rw-r--r--" "$(ls -l "$K/extended-memory-tested" | cut -c1-10)"
# the next start: not again
rm -f "$tmp/ran"; srun FAKE_OUT="$ok_line"
check "tested: not run again" no "$(ran)"

# a failure record (the boot paths' or ours): not run
froot extended; mkdir -p "$K"; echo "x, y" > "$K/extended-memory-failed"; srun
check "failed: not run" no "$(ran)"
check "failed: record kept" "x, y" "$(cat "$K/extended-memory-failed")"

# a fault
froot extended; srun FAKE_OUT="$(printf 'memtest: fault in pass 1/4\n%s' "$bad_line")" FAKE_RC=1
case "$(cat "$K/extended-memory-failed" 2>/dev/null)" in "$bad_line, "*UTC) r=ok ;; *) r=$(cat "$K/extended-memory-failed" 2>/dev/null) ;; esac
check "fault: failure record" ok "$r"
check "fault: marker removed" no "$([ -e "$K/extended-memory-testing" ] && echo yes || echo no)"
check "fault: not marked tested" no "$([ -e "$K/extended-memory-tested" ] && echo yes || echo no)"
check "fault: reboot" reboot "$(rebooted)"
has "fault: kept in the boot trace" "^KEPT   $bad_line$" "$R/run/ad5x-boot.log"
has "fault: says why it reboots" "^KEPT   memtest: high bank fault: extended memory off" "$R/run/ad5x-boot.log"
has "fault: program output on the console" "fault in pass 1/4" "$tmp/con"

# the time limit: counts as tested
froot extended; tl="memtest: time limit 60 s after 3/4 passes, 64990/65536 high-bank pages, 60001 ms"
srun FAKE_OUT="$tl" FAKE_RC=3
case "$(cat "$K/extended-memory-tested" 2>/dev/null)" in "$tl, "*) r=ok ;; *) r=no ;; esac
check "time limit: tested" ok "$r"
check "time limit: no reboot" no "$(rebooted)"

# not run: nothing kept, tried again next time
froot extended; srun FAKE_OUT="memtest: not run: no HighMem zone (the high bank is not in use)" FAKE_RC=2
check "not run: nothing kept" "" "$(ls "$K" 2>/dev/null)"
check "not run: no reboot" no "$(rebooted)"
has "not run: logged" "   memtest: not run: no HighMem zone" "$R/run/ad5x-boot.log"
# killed (OOM), no output
froot extended; srun FAKE_RC=137
check "killed: nothing kept" "" "$(ls "$K" 2>/dev/null)"
has "killed: logged" "   memtest: not run: exit 137$" "$R/run/ad5x-boot.log"
# an odd exit with a result-like line: still not counted
froot extended; srun FAKE_OUT="$ok_line" FAKE_RC=139
check "crash: not tested" "" "$(ls "$K" 2>/dev/null)"

# a test that never finished (hang, reset): failure, reboot when extended
froot extended; mkdir -p "$K"; : > "$K/extended-memory-testing"; srun FAKE_OUT="$ok_line"
case "$(cat "$K/extended-memory-failed" 2>/dev/null)" in "memtest: start did not finish, "*UTC) r=ok ;; *) r=$(cat "$K/extended-memory-failed" 2>/dev/null) ;; esac
check "leftover: failure record" ok "$r"
check "leftover: marker removed" no "$([ -e "$K/extended-memory-testing" ] && echo yes || echo no)"
check "leftover: not run again" no "$(ran)"
check "leftover: reboot" reboot "$(rebooted)"
has "leftover: kept in the boot trace" "^KEPT   memtest: the last high-bank test didn't finish" "$R/run/ad5x-boot.log"
# the boot path already started standard: recorded, no reboot
froot standard; mkdir -p "$K"; : > "$K/extended-memory-testing"; srun
has "leftover, standard: failure record" "^memtest: start did not finish, " "$K/extended-memory-failed"
check "leftover, standard: no reboot" no "$(rebooted)"
# cut off after a pass was recorded: no failure
froot extended; mkdir -p "$K"; : > "$K/extended-memory-testing"; echo "$ok_line, d" > "$K/extended-memory-tested"; srun
check "leftover after pass: no failure" no "$([ -e "$K/extended-memory-failed" ] && echo yes || echo no)"
check "leftover after pass: marker removed" no "$([ -e "$K/extended-memory-testing" ] && echo yes || echo no)"
check "leftover after pass: no reboot" no "$(rebooted)"

# /data on a tmpfs, USB test mode, the recovery OS, no program: nothing
froot extended tmpfs; srun; check "tmpfs /data: not run" no "$(ran)"
froot extended; srun AD5X_USB=1; check "USB test mode: not run" no "$(ran)"
froot extended; mkdir -p "$R/etc"; : > "$R/etc/ad5x-recovery"; srun; check "recovery: not run" no "$(ran)"
froot extended; MTBIN=$tmp/none srun
check "no program: nothing kept" "" "$(ls "$K" 2>/dev/null)"
has "no program: said" "memtest: no .*none; high bank not tested" "$tmp/con"

# dates from lib/memory.sh's mem_when (when it is there)
lib=$here/buildroot/package/flashforge-x2600/lib
if [ -r "$lib/memory.sh" ] && grep -q '^mem_when()' "$lib/memory.sh"; then
	froot extended; LIBDIR=$lib srun FAKE_OUT="$ok_line"
	case "$(cat "$K/extended-memory-tested")" in "$ok_line, "*" UTC"|"$ok_line, "*"(last saved clock)"|"$ok_line, date unknown") r=ok ;; *) r=$(cat "$K/extended-memory-tested") ;; esac
	check "mem_when date" ok "$r"
else
	echo "note: no mem_when in lib/memory.sh yet, the fallback date only"
fi

# end to end with the real program (self-test mode behind a wrapper)
printf '#!/bin/sh\nexec %s --self-test --pagemap %s "$@"\n' "$tmp/mt" "$tmp/pm" > "$tmp/real-ok"
printf '#!/bin/sh\nexec %s --self-test --pagemap %s --fault 8:2:0x4\n' "$tmp/mt" "$tmp/pm" > "$tmp/real-bad"
chmod 755 "$tmp/real-ok" "$tmp/real-bad"
froot extended; MTBIN=$tmp/real-ok srun
has "real pass: record" "^memtest: 4/65536 high-bank pages tested, 4 passes, [0-9]+ ms, .*UTC$" "$K/extended-memory-tested"
froot extended; MTBIN=$tmp/real-bad srun
has "real fault: record" "^memtest: 0x3abcd008 reads 0x3abcd00c, 0x3abcd008 written, .*UTC$" "$K/extended-memory-failed"
check "real fault: reboot" reboot "$(rebooted)"

# ---- packaging and order
check "S05ad5x-data, then the test, then S05ad5x-watchdog" \
	"S04ad5x-memory S05ad5x-data S05ad5x-memtest S05ad5x-watchdog" \
	"$(printf '%s\n' S05ad5x-watchdog S05ad5x-memtest S04ad5x-memory S05ad5x-data | LC_ALL=C sort | tr '\n' ' ' | sed 's/ $//')"
has "package in the external tree" '^source "\$BR2_EXTERNAL_AD5X_PATH/package/ad5x-memtest/Config.in"$' "$here/buildroot/Config.in"
has "main OS has it" "^BR2_PACKAGE_AD5X_MEMTEST=y$" "$here/buildroot/configs/ad5x_defconfig"
hasnt "recovery OS doesn't (the platform's line turned off)" "^BR2_PACKAGE_AD5X_MEMTEST=" "$here/buildroot/configs/ad5x_recovery_defconfig"
for rmk in kiln-recovery flashforge-x2600-recovery; do
	hasnt "recovery doesn't install the script ($rmk.mk)" "S05ad5x-memtest" "$here/buildroot/package/$rmk/$rmk.mk"
done
has "static build" '-static' "$pkg/ad5x-memtest.mk"
has "installs the program" 'TARGET_DIR\)/usr/sbin/ad5x-memtest-high$' "$pkg/ad5x-memtest.mk"
has "installs the script" 'TARGET_DIR\)/etc/init.d/S05ad5x-memtest$' "$pkg/ad5x-memtest.mk"
check "script starts with umask 022" "umask 022" \
	"$(awk 'NR > 1 && !/^[[:space:]]*#/ && !/^[[:space:]]*$/ { print; exit }' "$script")"
check "script runs as sh" 0 "$(sh -n "$script"; echo $?)"
# the kernels: highmem, and /proc/self/pagemap (6.6's SDK defconfig turns
# it off: the fragment must turn it on; 7.3 has it by default)
has "6.6: HIGHMEM" "^CONFIG_HIGHMEM=y$" "$here/kernel-ingenic66/ad5x.config"
has "6.6: PROC_PAGE_MONITOR (pagemap)" "^CONFIG_PROC_PAGE_MONITOR=y$" "$here/kernel-ingenic66/ad5x.config"
hasnt "7.3: PROC_PAGE_MONITOR not turned off" "^# CONFIG_PROC_PAGE_MONITOR is not set" "$here/kernel-mainline/kiln.config"

echo "test_ad5x_memtest: $pass passed, $fail failed"
[ "$fail" -eq 0 ]
