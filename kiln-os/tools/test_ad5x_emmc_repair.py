#!/usr/bin/env python3
"""ad5x_emmc_repair.py on eMMC image files (no printer).

1. A printer with Kiln's generated layout: a fake release made with
   ad5x_emmc_image.py, a "disk" larger than the release's image with a
   usershare of its own, then check, damage, check, restore, check.
2. A printer on Flashforge's SPL (a made-up stock first MiB: no Flashforge
   bytes) with /data: the boot loader rules (no Kiln first MiB or Kiln 6.6
   without --install-boot-loader, the allowlist, --unsupported-board),
   boot.img saved to /data first, the first MiB built from boot.img as
   lib/bootloader.sh's bl_compose does it (checked with bootloader.sh's
   bl_spl_class, ad5x-bootloader-install's kiln_whole and
   ad5x-return-stock's diff_outside), a repair from /data's boot.img,
   Flashforge's first MiB back only with its kernels.
3. Refusals: a disk that isn't Kiln's ums, two of them, a loop device over
   a disk, a mounted partition, a usershare with another /MAC or no
   debugfs, a backup from an eMMC of another size; backups split for FAT;
   MANIFEST.txt as ad5x-return-stock reads it; the allowlist the same as
   lib/bootloader.sh's.

    python3 tools/test_ad5x_emmc_repair.py

Needs mksquashfs, mke2fs, debugfs, e2fsck and resize2fs (e2fsprogs,
squashfs-tools; Buildroot's host tools when they aren't on PATH) and a
POSIX shell with gzip, od and cmp for the bootloader.sh checks.
"""
import binascii
import io
import os
import random
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import contextlib

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE)
for _d in ("buildroot/output/host/bin", "buildroot/output/host/sbin",
           "buildroot/output-recovery/host/bin",
           "buildroot/output-recovery/host/sbin"):
    for _t in ("mksquashfs", "mke2fs", "debugfs"):
        if not shutil.which(_t) and os.path.exists(os.path.join(REPO, _d, _t)):
            os.environ["PATH"] += os.pathsep + os.path.join(REPO, _d)
import ad5x_emmc_image as img  # noqa: E402
import ad5x_emmc_repair as rep  # noqa: E402

SECTOR = 512
MIB = 1 << 20
MAC = "24:A1:0D:00:11:22"
SLIB = os.path.join(REPO, "buildroot/package/flashforge-x2600/lib")
INSTALLER = os.path.join(REPO,
                         "buildroot/package/flashforge-x2600-recovery/bin/"
                         "ad5x-bootloader-install")
RETURN = os.path.join(REPO,
                      "buildroot/package/flashforge-x2600-recovery/bin/ad5x-return-stock")
fails = 0
rnd = random.Random(5)


def rb(n):
    return bytes(rnd.getrandbits(8) for _ in range(n))


def check(name, cond):
    global fails
    print("%s  %s" % ("ok  " if cond else "FAIL", name))
    if not cond:
        fails += 1


def uimage(name, data, load=0x80010000, os_=5, type_=2):
    h = bytearray(struct.pack(">IIIIIIIBBBB32s", img.UIMAGE_MAGIC, 0, 0,
                              len(data), load, load,
                              binascii.crc32(data) & 0xffffffff, os_, 5,
                              type_, 0, name))
    struct.pack_into(">I", h, 4, binascii.crc32(bytes(h)) & 0xffffffff)
    return bytes(h) + data


def uboot_image(data):
    """A Kiln U-Boot uImage as u-boot/build.sh makes it (OS U-Boot, MIPS,
    load and entry 0x80100000)."""
    return uimage(b"Kiln U-Boot test", data, load=0x80100000, os_=17,
                  type_=5)


def kiln_spl():
    """spl-mmc.img: Kiln's SPL (its banner and KILNCLK record)."""
    return img.spl.spl_image(b"U-Boot SPL 2026.10 test\0" + bytes(200) +
                             b"KILNCLK\0" + bytes(3000))


def run(*args):
    return rep.main([a for a in args])


def quiet(*args):
    """run(), its output kept: (exit, text)."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        r = run(*args)
    return r, buf.getvalue()


def gpt_header(first, count, **fields):
    """The GPT header of @first with @fields changed, its entries CRC taken
    over @count entries (8 is right for stock's table)."""
    names = ("sig", "rev", "size", "crc", "zero", "my", "alt", "first",
             "last", "guid", "elba", "n", "esz", "ecrc")
    h = dict(zip(names, struct.unpack_from("<8sIIIIQQQQ16sQIII", first,
                                           SECTOR)))
    h.update(fields)
    o = 2 * SECTOR
    h["ecrc"] = binascii.crc32(first[o:o + count * 128]) & 0xffffffff
    h["crc"] = 0
    b = struct.pack("<8sIIIIQQQQ16sQIII", *(h[k] for k in names))
    h["crc"] = binascii.crc32(b) & 0xffffffff
    return struct.pack("<8sIIIIQQQQ16sQIII", *(h[k] for k in names))


def larger_gpt(td, backup):
    """Issue #68: a stock GPT made for a larger eMMC (8 entries at sector 2),
    its header then "repaired" with a CRC over 128 entries. The printer's
    own backup goes back; others don't."""
    disk = os.path.join(td, "larger.img")
    own = os.path.join(td, "larger-backup")
    end = img.PARTS[6][2] + 32 * MIB // SECTOR      # past userdata
    with open(os.path.join(backup, "boot.img"), "rb") as f:
        first = bytearray(f.read())
    elba = struct.unpack_from("<Q", first, SECTOR + 72)[0]
    ents = bytearray(first[elba * SECTOR:elba * SECTOR + 8 * 128])
    first[2 * SECTOR:34 * SECTOR] = bytes(32 * SECTOR)
    struct.pack_into("<Q", ents, 6 * 128 + 40,
                     img.PARTS[6][2] + 16 * MIB // SECTOR - 1)
    first[2 * SECTOR:2 * SECTOR + len(ents)] = ents
    good = dict(elba=2, n=8, alt=end + 122879, last=end + 122879)
    first[SECTOR:SECTOR + 92] = gpt_header(first, 8, **good)
    first = bytes(first)
    os.makedirs(own)
    for name, data in (("boot.img", first),
                       ("SHA256SUMS", ("%s  boot.img\n" %
                                       img.sha256(first)).encode())):
        with open(os.path.join(own, name), "wb") as o:
            o.write(data)

    def damaged():
        with open(disk, "wb") as o:
            o.truncate(end * SECTOR)
        put(disk, 0, first)
        put(disk, img.PARTS[6][2] * SECTOR, img.mkfs_data(16 * MIB))
        put(disk, SECTOR, gpt_header(first, 128, **dict(
            good, alt=end - 1, last=end - 34)))

    def restore(*more):
        return quiet("restore", "--disk", disk, "--backup", own, "--parts",
                     "first-mib", "--yes", *more)

    damaged()
    check("test setup: 8 entries, the header's CRC over 128",
          rep.parse_gpt(rep.Disk(disk), 1) == "entries CRC wrong" and
          rep.made_for_larger(img.first_gpt(first), rep.Disk(disk)))
    size, tail = os.path.getsize(disk), read(disk, (end - 40) * SECTOR,
                                             40 * SECTOR)
    data = read(disk, img.PARTS[6][2] * SECTOR, 16 * MIB)
    r, out = restore("--dry-run")
    check("a GPT made for a larger eMMC, own backup: dry run", r == 0 and
          "would be written" in out and read(disk, 0, MIB) != first)
    r, out = restore()
    check("... goes back as it is, nothing else changes", r == 0 and
          read(disk, 0, MIB) == first and os.path.getsize(disk) == size and
          read(disk, (end - 40) * SECTOR, 40 * SECTOR) == tail and
          read(disk, img.PARTS[6][2] * SECTOR, 16 * MIB) == data)
    r, out = quiet("check", "--disk", disk)
    check("... and check doesn't call its table bad", not re.search(
        r"^BAD +GPT", out, re.M) and "made for a larger eMMC" in out)
    damaged()
    put(disk, 2 * SECTOR + 128 + 16, rb(16))
    before = read(disk, 0, MIB)
    r, out = restore()
    check("... other partition entries on the disk: refused", r == 1 and
          "larger eMMC" in out and read(disk, 0, MIB) == before)
    damaged()
    put(disk, SECTOR + 56, rb(16))
    r, out = restore()
    check("... another disk GUID: refused", r == 1 and "larger eMMC" in out)
    damaged()
    with open(disk, "r+b") as o:
        o.truncate((img.PARTS[6][2] + 8 * MIB // SECTOR) * SECTOR)
    r, out = restore()
    check("... userdata past the end of the eMMC: refused", r == 1 and
          "larger eMMC" in out)
    os.remove(disk)
    shutil.rmtree(own)


def squash(tree, out):
    subprocess.run(["mksquashfs", tree, out, "-quiet", "-noappend"],
                   check=True, stdout=subprocess.DEVNULL)


def release(td, extra=()):
    src = os.path.join(td, "src")
    if not os.path.isdir(src):
        os.makedirs(os.path.join(src, "root", "etc"))
        with open(os.path.join(src, "root", "etc", "os-release"), "w") as f:
            f.write("NAME=test\n")
        files = {
            "spl": kiln_spl(),
            "uboot": uboot_image(b"KILN-RESCUE 1\n" + os.urandom(200000)),
            "kernel": uimage(b"Linux-6.6-ad5x", os.urandom(300000)),
        }
        for k, b in files.items():
            with open(os.path.join(src, k), "wb") as f:
                f.write(b)
        squash(os.path.join(src, "root"), os.path.join(src, "rootfs.squashfs"))
    out = os.path.join(td, "image" + ("-" + extra[-1].split("/")[-1].replace(
        ".", "") if extra else ""))
    rc = img.main(["--spl", os.path.join(src, "spl"), "--uboot",
                   os.path.join(src, "uboot"), "--kernel",
                   os.path.join(src, "kernel"), "--main",
                   os.path.join(src, "rootfs.squashfs"), "--recovery",
                   os.path.join(src, "rootfs.squashfs"), "--data-mib", "32",
                   "--test-image"] + list(extra) + [out])
    assert rc == 0, "ad5x_emmc_image.py failed"
    return out


def usershare(td, mac=MAC, name="usershare.img"):
    """An ext4 for p6 with a /MAC, as the factory leaves it."""
    seed = os.path.join(td, "us-" + name)
    os.makedirs(seed)
    with open(os.path.join(seed, "MAC"), "w") as f:
        f.write(mac + "\n")
    p = os.path.join(td, name)
    with open(p, "wb") as f:
        f.truncate(img.PARTS[5][3] * SECTOR)
    subprocess.run(["mke2fs", "-q", "-F", "-t", "ext4", "-d", seed, p],
                   check=True)
    return p


def zero(disk, off, n):
    with open(disk, "r+b") as f:
        f.seek(off)
        f.write(bytes(n))


def read(disk, off, n):
    with open(disk, "rb") as f:
        f.seek(off)
        return f.read(n)


def put(disk, off, data):
    """@data at @off, skipping whole MiBs of zeros (the file is sparse)."""
    with open(disk, "r+b") as f:
        for i in range(0, len(data), MIB):
            c = data[i:i + MIB]
            if c.count(0) != len(c):
                f.seek(off + i)
                f.write(c)


def copy(a, b):
    subprocess.run(["cp", "--reflink=auto", "--sparse=always", a, b],
                   check=True)


# ---- a made-up stock first MiB (Flashforge's layout, none of its bytes) ----

def gpt_crcs(m):
    lba, n, esz = struct.unpack_from("<QII", m, 0x248)
    struct.pack_into("<I", m, 0x258,
                     binascii.crc32(bytes(m[lba * 512:lba * 512 + n * esz])))
    hsz = struct.unpack_from("<I", m, 0x20c)[0]
    struct.pack_into("<I", m, 0x210, 0)
    struct.pack_into("<I", m, 0x210, binascii.crc32(bytes(m[0x200:0x200 +
                                                             hsz])))


def stock_mib(sectors, ddr=None):
    """A first MiB as Flashforge's: INGE params, protective MBR, a GPT of
    stock's layout to the end of @sectors, the 00190 SPL's shape (LPSM, the
    banner, a W634GU6QG-11 DDR table), a raw U-Boot at 0xA400, the last
    sector empty."""
    m = bytearray(MIB)
    m[0:4] = b"INGE"
    m[4:8] = struct.pack("<I", 0x4600)
    m[8:256] = rb(248)
    m[0x1be:0x200] = img.protective_mbr_entry(sectors)
    last = img.last_usable_lba(sectors)
    ents = bytearray(img.GPT_ENTRIES * img.GPT_ENTRY_SIZE)
    for num, name, start, count in img.PARTS:
        end = last if count == 0 else start + count - 1
        e = img.BASIC_DATA.bytes_le + rb(16) + \
            struct.pack("<QQQ", start, end, 0) + \
            name.encode("utf-16le").ljust(72, b"\0")
        ents[(num - 1) * 128:num * 128] = e
    m[0x400:0x400 + len(ents)] = ents
    h = struct.pack("<8sIIIIQQQQ16sQIII", b"EFI PART", 0x10000, 92, 0, 0, 1,
                    sectors - 1, 34, last, rb(16), 2, 8, 128, 0)
    m[0x200:0x200 + len(h)] = h
    gpt_crcs(m)
    s = bytearray(b"\xff" * 0x6000)
    s[0:8] = b"LPSM" + struct.pack("<I", 0x23)
    s[0x100:0x200] = bytes(m[0:256])
    s[0x800:0x3000] = rb(0x2800)
    banner = b"\0U-Boot SPL 2013.07-00190-gtest-dirty (Sep 26 2024)\0"
    s[0x2e00:0x2e00 + len(banner)] = banner
    s[0x2400:0x2400 + 188] = ddr or (b"W634GU6QG-11" + rb(176))
    m[0x4400:0xa400] = s
    m[0xa400:0x34000] = b"\x00\x00\x00\x10" + rb(0x34000 - 0xa404)
    return bytes(m)


def stock_disk(td, name, sectors, stock, data_boot=True):
    """A printer on Flashforge's SPL: @stock as its first MiB and backup
    GPT, Flashforge's 5.10 in both kernel slots, the recovery OS and Kiln
    OS in the root slots, the flag on B, a usershare, /data with
    ad5x/stock/boot.img (unless not @data_boot)."""
    d = os.path.join(td, name)
    with open(d, "wb") as f:
        f.truncate(sectors * SECTOR)
    put(d, 0, stock)
    off, tail = rep.backup_gpt_from_primary(stock, sectors)
    put(d, off, tail)
    k510 = uimage(b"Linux-5.10.186+", rb(70000))
    src = os.path.join(td, "src")
    root = open(os.path.join(src, "rootfs.squashfs"), "rb").read()
    for n, b in ((1, k510), (2, root), (3, k510), (4, root)):
        put(d, img.PARTS[n - 1][2] * SECTOR, b)
    put(d, img.PARTS[4][2] * SECTOR, b"ota:kernel2\n")
    us = os.path.join(td, "us-%s.img" % name)
    if not os.path.exists(us):
        us = usershare(td, name="us-%s.img" % name)
    put(d, img.PARTS[5][2] * SECTOR, open(us, "rb").read())
    data = img.mkfs_data(48 * MIB, stock if data_boot else None)
    put(d, img.PARTS[6][2] * SECTOR, data)
    return d, k510


def sh_check(script):
    shell = shutil.which("dash") or "/bin/sh"
    r = subprocess.run([shell, "-c", script], capture_output=True, text=True)
    return r.stdout.strip() + r.stderr.strip()


def bootloader_sh_checks(td, boot, final, why):
    """The first MiB @final against @boot (files), as the printer's tools
    see it: bootloader.sh's bl_compose (from the release's spl-mmc.img and
    u-boot-emmc.img) the same bytes, bl_loader, bl_spl_class (not "other":
    the installer's checks), the installer's kiln_whole (its upgrade path),
    the return's diff_outside (--flashforge-spl)."""
    bf, ff = os.path.join(td, "chk-boot.img"), os.path.join(td,
                                                            "chk-final.img")
    open(bf, "wb").write(boot)
    open(ff, "wb").write(final)
    size = struct.unpack(">I", final[img.UBOOT_OFF + 12:img.UBOOT_OFF + 16])[0]
    ub_end = img.UBOOT_OFF + (64 + size + 511) // 512 * 512
    t = os.path.join(td, "chk-t")
    os.makedirs(t, exist_ok=True)
    out = sh_check(
        ". '%s/slot.sh'; . '%s/bootloader.sh'\n"
        "eval \"$(sed -n '/^kiln_whole() {/,/^}/p' '%s')\"\n"
        "eval \"$(sed -n '/^diff_outside() {/,/^}/p' '%s')\"\n"
        "SPL_OFF=17408 T='%s' BOOT='%s'\n"
        "bl_compose '%s' '%s' '%s' \"$T/c.img\" && cmp -s \"$T/c.img\" '%s' "
        "&& echo compose-same\n"
        "echo \"loader $(bl_loader '%s')\"\n"
        "echo \"class $(bl_spl_class '%s' '%s' '%s')\"\n"
        "kiln_whole '%s' && echo whole\n"
        "diff_outside '%s' '%s' %d && echo outside-same\n" %
        (SLIB, SLIB, INSTALLER, RETURN, t, bf, bf,
         os.path.join(td, "src", "spl"), os.path.join(td, "src", "uboot"), ff,
         ff, ff, bf, bf, ff, bf, ff, ub_end))
    check("%s: bootloader.sh's bl_compose makes the same bytes" % why,
          "compose-same" in out.split())
    check("%s: bl_loader says kiln" % why, "loader kiln" in out)
    check("%s: bl_spl_class against boot.img: only Kiln's ranges differ "
          "(partial, not other)" % why, "class partial" in out)
    check("%s: kiln_whole (the installer's upgrade path) takes it" % why,
          "whole" in out.split())
    check("%s: ad5x-return-stock's diff_outside: boot.img's outside Kiln's "
          "ranges (--flashforge-spl)" % why, "outside-same" in out)
    return out


# ---- 1. Kiln's generated layout (the original drill) ----

def part_generated(td):
    image = release(td)
    # the "eMMC": the release's whole image, its own usershare, 96 MiB
    # more at the end than the release's userdata
    disk = os.path.join(td, "emmc.img")
    whole = os.path.join(image, "TEST-ONLY-whole-emmc-do-not-flash.img")
    size = os.path.getsize(whole) + 96 * MIB
    copy(whole, disk)
    with open(disk, "r+b") as d:
        d.truncate(size)
    us = open(usershare(td), "rb").read()
    p6 = img.PARTS[5][2] * SECTOR
    put(disk, p6, us)

    check("check: a fresh image is good",
          run("check", "--disk", disk, "--image", image) == 0)
    g = rep.parse_gpt(rep.Disk(disk), 1)
    check("usershare /MAC read", rep.usershare_mac(rep.Disk(disk), g) == MAC)

    bdir = os.path.join(td, "backups")
    os.makedirs(bdir)
    check("backup", run("backup", "--disk", disk, bdir) == 0)
    b = os.path.join(bdir, os.listdir(bdir)[0])
    check("backup has boot..usershare", sorted(os.listdir(b)) == sorted(
        ["SHA256SUMS", "MANIFEST.txt", "boot.img", "kernel.img",
         "rootfs.img", "kernel2.img", "rootfs2.img", "ota.img",
         "usershare.img"]))
    man = open(os.path.join(b, "MANIFEST.txt")).read()
    check("MANIFEST.txt: ad5x-return-stock's 'running root: ..., slot B'",
          re.search(r"^running root: .*, slot B$", man, re.M) is not None)
    check("MANIFEST.txt: ad5x-backup's rows (name device start bytes sha "
          "files)", re.search(r"^kernel2 \S+ %d %d [0-9a-f]{64} kernel2\.img$"
                              % (img.PARTS[2][2], img.PARTS[2][3] * SECTOR),
                              man, re.M) is not None)
    check("MANIFEST.txt: what the slots hold", "slot A holds: " in man and
          "slot B holds: " in man)

    # damage: the SPL header, the primary GPT, slot B's kernel header and
    # root superblock
    zero(disk, 0x4400, 512)
    zero(disk, 512, 512)
    zero(disk, img.PARTS[2][2] * SECTOR, 64)
    zero(disk, img.PARTS[3][2] * SECTOR, 4096)
    check("check: damage found", run("check", "--disk", disk) == 2)

    before = read(disk, 0, 2 * MIB)
    check("restore --dry-run", run("restore", "--disk", disk, "--image",
                                   image, "--dry-run") == 0)
    check("dry run wrote nothing", read(disk, 0, 2 * MIB) == before)
    r, out = quiet("restore", "--disk", disk, "--image", image, "--new-data",
                   "--yes")
    check("restore --image --new-data (no boot.img anywhere: the generated "
          "first MiB, said loudly)", r == 0 and "GENERATED" in out)
    check("check: good after restore",
          run("check", "--disk", disk, "--image", image) == 0)
    check("usershare untouched", read(disk, p6, len(us)) == us)

    # keep /data (the default): a GPT damaged again; userdata gets the
    # rest of the disk
    zero(disk, 512, 512)
    check("restore --image (keeps /data)", run(
        "restore", "--disk", disk, "--image", image, "--yes") == 0)
    d = rep.Disk(disk)
    g = rep.parse_gpt(d, 1)
    check("GPT: backup at the last sector", g["alt"] == d.sectors - 1)
    check("GPT: backup good", not isinstance(rep.parse_gpt(d, g["alt"]),
                                             str))
    p7 = g["parts"][7]
    check("GPT: userdata to the end", p7[2] >= g["last"] - 7)
    check("check: good with /data kept", run("check", "--disk", disk) == 0)
    # Kiln's SPL, a good GPT, no boot.img: the disk's own first MiB kept
    gpt_before = read(disk, 0x200, 0x4200)
    r, out = quiet("restore", "--disk", disk, "--image", image, "--yes")
    check("restore again: the disk's own first MiB kept (no boot.img)",
          r == 0 and "the disk's own first MiB" in out and
          read(disk, 0x200, 0x4200) == gpt_before)

    # a backup's first MiB from before /data grew: userdata keeps the
    # whole disk when the ext4 on it is larger than the backup's p7
    d = rep.Disk(disk)
    n7 = rep.p7_sectors_in(read(os.path.join(b, "boot.img"), 0, MIB))
    bigger = (d.sectors - img.PARTS[6][2] - 40) // 8 * 8
    subprocess.run(["e2fsck", "-fy", "-E", "offset=%d" % (img.PARTS[6][2] *
                    SECTOR), disk], capture_output=True)
    p7img = os.path.join(td, "p7.img")
    subprocess.run(["dd", "if=" + disk, "of=" + p7img, "bs=512",
                    "skip=%d" % img.PARTS[6][2], "count=%d" % bigger,
                    "status=none"], check=True)
    subprocess.run(["resize2fs", "-f", p7img], capture_output=True,
                   check=True)
    with open(p7img, "rb") as s_, open(disk, "r+b") as d_:
        d_.seek(img.PARTS[6][2] * SECTOR)
        d_.write(s_.read())
    os.remove(p7img)
    check("test setup: /data larger than the backup's p7",
          not rep.ext4_info(d, img.PARTS[6][2] * SECTOR,
                            n7 * SECTOR)[0])
    check("restore --backup over a grown /data", run(
        "restore", "--disk", disk, "--backup", b, "--parts", "first-mib",
        "--yes") == 0)
    check("check: /data mountable after it",
          run("check", "--disk", disk) == 0)

    # usershare from the backup: only with --usershare
    zero(disk, p6 + 1024, 1024)
    check("check: usershare damage found", run("check", "--disk", disk) == 2)
    run("restore", "--disk", disk, "--backup", b, "--yes")
    check("restore --backup alone leaves usershare",
          read(disk, p6 + 1024, 1024) == bytes(1024))
    check("restore --backup --usershare", run(
        "restore", "--disk", disk, "--backup", b, "--usershare",
        "--yes") == 0)
    check("usershare back", read(disk, p6, len(us)) == us)
    check("check: good at the end", run("check", "--disk", disk) == 0)

    # the MAC guard: another printer's usershare, and no debugfs
    other = os.path.join(td, "other-backup")
    shutil.copytree(b, other)
    ous = usershare(td, mac="24:A1:0D:99:99:99", name="other-us.img")
    shutil.copy(ous, os.path.join(other, "usershare.img"))
    sums = open(os.path.join(other, "SHA256SUMS")).read()
    sums = re.sub(r"^\S+  usershare\.img$", "%s  usershare.img" %
                  img.sha256(open(ous, "rb").read()), sums, flags=re.M)
    open(os.path.join(other, "SHA256SUMS"), "w").write(sums)
    before = read(disk, p6, 64 * 1024)
    r, out = quiet("restore", "--disk", disk, "--backup", other,
                   "--usershare", "--parts", "usershare", "--yes")
    check("another printer's usershare (/MAC differs): refused",
          r == 1 and "/MAC %s" % MAC in out and
          read(disk, p6, 64 * 1024) == before)
    which = shutil.which
    rep.shutil.which = lambda t: None if t == "debugfs" else which(t)
    try:
        r, out = quiet("restore", "--disk", disk, "--backup", b,
                       "--usershare", "--parts", "usershare", "--yes")
    finally:
        rep.shutil.which = which
    check("--usershare without debugfs: refused", r == 1 and
          "needs debugfs" in out)

    # a backup from an eMMC of another size: its GPT doesn't fit
    small = os.path.join(td, "small.img")
    with open(small, "wb") as f:
        f.truncate((img.PARTS[6][2] + 16 * MIB // SECTOR) * SECTOR)
    put(small, 0, read(disk, 0, 2 * MIB))
    r, out = quiet("restore", "--disk", small, "--backup", b, "--parts",
                   "first-mib", "--yes")
    check("a backup from a larger eMMC: refused", r == 1 and
          "larger eMMC" in out)
    big = os.path.join(td, "big.img")
    with open(big, "wb") as f:
        f.truncate(os.path.getsize(disk) + 64 * MIB)
    put(big, 0, read(disk, 0, 2 * MIB))
    put(big, img.PARTS[6][2] * SECTOR, img.mkfs_data(16 * MIB))
    zero(big, 512, 512)
    r, out = quiet("restore", "--disk", big, "--backup", b, "--parts",
                   "first-mib", "--yes")
    check("a backup from a smaller eMMC, no GPT of its own to agree: "
          "refused", r == 1 and "another size" in out)
    r, out = quiet("restore", "--disk", big, "--backup", b, "--parts",
                   "first-mib", "--grow-data", "--yes")
    g = rep.parse_gpt(rep.Disk(big), 1)
    check("... with --grow-data: fitted to this eMMC", r == 0 and
          g["alt"] == rep.Disk(big).sectors - 1)
    larger_gpt(td, b)
    os.remove(small)
    os.remove(big)
    os.remove(other + "/usershare.img")

    # a backup on FAT: pieces of FAT_PIECE, the whole one in SHA256SUMS
    fat = os.path.join(td, "fat")
    os.makedirs(fat)
    mounts = os.path.join(td, "mounts")
    open(mounts, "w").write("/dev/sdz1 %s vfat rw 0 0\n" % fat)
    old = rep.MOUNTS, rep.FAT_PIECE, rep.FAT_MAX
    rep.MOUNTS, rep.FAT_PIECE, rep.FAT_MAX = mounts, 3 * MIB, 4 * MIB
    try:
        r = run("backup", "--disk", disk, fat)
    finally:
        rep.MOUNTS, rep.FAT_PIECE, rep.FAT_MAX = old
    fb = os.path.join(fat, os.listdir(fat)[0])
    names = sorted(os.listdir(fb))
    check("backup on FAT: kernel.img in pieces (.000, .001, .002)",
          r == 0 and "kernel.img.000" in names and "kernel.img.002" in names
          and "kernel.img" not in names and "boot.img" in names)
    check("backup on FAT: the pieces read back as the whole",
          rep.file_sha(os.path.join(fb, "kernel.img")) ==
          rep.read_sums(fb)["kernel.img"])
    check("restore --backup from pieces", run(
        "restore", "--disk", disk, "--backup", fb, "--dry-run") == 0)
    shutil.rmtree(fat)

    check("a device that isn't a disk is refused",
          run("check", "--disk", "/dev/null") == 1)
    # a disk whose partition table isn't an AD5X eMMC's
    odd = os.path.join(td, "odd.img")
    copy(disk, odd)
    m = bytearray(read(odd, 0, MIB))
    struct.pack_into("<Q", m, 0x400 + 2 * 128 + 32, img.PARTS[2][2] + 8)
    gpt_crcs(m)
    put(odd, 0, bytes(m))
    zero(odd, (rep.Disk(odd).sectors - 1) * SECTOR, SECTOR)
    r, out = quiet("restore", "--disk", odd, "--image", image, "--yes")
    check("a partition table of another layout: refused", r == 1 and
          "isn't an AD5X eMMC's" in out)
    os.remove(odd)
    os.remove(disk)
    shutil.rmtree(bdir)


# ---- 2. a printer on Flashforge's SPL ----

def part_stock(td):
    sectors = img.PARTS[6][2] + 96 * MIB // SECTOR
    stock = stock_mib(sectors)
    image = release(td)
    spl_img, uboot = open(os.path.join(td, "src", "spl"), "rb").read(), \
        open(os.path.join(td, "src", "uboot"), "rb").read()
    want = img.compose_first_mib(stock, spl_img, uboot)
    disk, k510 = stock_disk(td, "ff.img", sectors, stock, data_boot=False)
    snap = os.path.join(td, "ff-snap.img")
    copy(disk, snap)

    def unchanged():
        return read(disk, 0, 16 * MIB) == read(snap, 0, 16 * MIB)

    r, out = quiet("check", "--disk", disk)
    check("check: Flashforge's SPL said, the disk's first MiB as stock",
          "Flashforge's" in out and "the disk's own first MiB" in out)
    r, out = quiet("restore", "--disk", disk, "--image", image, "--yes")
    check("Flashforge's SPL, no --install-boot-loader: refused, nothing "
          "written", r == 1 and "--install-boot-loader" in out and
          unchanged())
    r, out = quiet("restore", "--disk", disk, "--image", image, "--parts",
                   "p1", "--yes")
    check("--parts p1 (Kiln's 6.6 under Flashforge's SPL): refused",
          r == 1 and "needs Kiln's boot loader" in out and unchanged())
    r, out = quiet("restore", "--disk", disk, "--image", image, "--parts",
                   "first-mib", "--yes")
    check("--parts first-mib alone: refused too", r == 1 and unchanged())
    zero(disk, img.PARTS[3][2] * SECTOR, 4096)
    r, out = quiet("restore", "--disk", disk, "--image", image, "--parts",
                   "p2,p4,p5", "--yes")
    check("--parts p2,p4,p5: the system only, under Flashforge's SPL",
          r == 0 and read(disk, 0, MIB) == stock and
          read(disk, img.PARTS[2][2] * SECTOR, len(k510)) == k510 and
          read(disk, img.PARTS[3][2] * SECTOR, 4) == b"hsqs")

    r, out = quiet("restore", "--disk", disk, "--image", image,
                   "--install-boot-loader", "--yes")
    check("--install-boot-loader, a board not on the allowlist: refused",
          r == 1 and "not on the allowlist" in out and
          read(disk, 0, MIB) == stock)
    answers = []
    rep.ask = lambda prompt: answers.pop(0) if answers else ""
    r, out = quiet("restore", "--disk", disk, "--image", image,
                   "--install-boot-loader", "--unsupported-board", "--yes")
    check("--unsupported-board not confirmed: refused", r == 1 and
          read(disk, 0, MIB) == stock)
    fp = rep.fingerprint(stock)
    rep.ALLOWLIST[fp] = "the test board"
    r, out = quiet("restore", "--disk", disk, "--image", image,
                   "--install-boot-loader", "--yes")
    del rep.ALLOWLIST[fp]
    check("--install-boot-loader on an allowed board: done", r == 0)
    final = read(disk, 0, MIB)
    check("the first MiB: boot.img with Kiln's SPL and U-Boot, as "
          "bl_compose makes it", final == want)
    check("both kernel slots: Kiln's 6.6", all(
        img.kernel_kind(read(disk, img.PARTS[n - 1][2] * SECTOR, MIB)) ==
        "kiln" for n in (1, 3)))
    check("written in the install's order: the first MiB before the kernels",
          out.find("first-mib") < out.find("restore: p1 "))
    d = rep.Disk(disk)
    g = rep.parse_gpt(d, 1)
    check("step 0: boot.img saved to /data/ad5x/stock first", rep.part_file(
        d, g, 7, "/ad5x/stock/boot.img") == stock and img.sha256(stock) in
        rep.part_file(d, g, 7, "/ad5x/stock/boot.img.sha256").decode())
    check("... with boot.img.info naming Flashforge's SPL",
          rep.part_file(d, g, 7, "/ad5x/stock/boot.img.info").startswith(
              b"Flashforge's boot loader: U-Boot SPL 2013.07"))
    check("the GPT is stock's, untouched", final[0x200:0x4400] ==
          stock[0x200:0x4400])
    bootloader_sh_checks(td, stock, final, "installed from the PC")
    # the control: the generated first MiB (#78 as it was) fails them
    gen = open(os.path.join(image, "00-first-mib.bin"), "rb").read()
    gf = os.path.join(td, "chk-gen.img")
    open(gf, "wb").write(gen)
    out = sh_check(
        ". '%s/slot.sh'; . '%s/bootloader.sh'\n"
        "eval \"$(sed -n '/^kiln_whole() {/,/^}/p' '%s')\"\n"
        "T='%s' BOOT='%s'\n"
        "echo \"class $(bl_spl_class '%s' '%s' '%s')\"\n"
        "kiln_whole '%s' && echo whole\n" %
        (SLIB, SLIB, INSTALLER, os.path.join(td, "chk-t"),
         os.path.join(td, "chk-boot.img"), gf,
         os.path.join(td, "chk-boot.img"), os.path.join(td, "chk-boot.img"),
         gf))
    check("control: a generated first MiB is 'other' to bl_spl_class and "
          "not kiln_whole", "class other" in out and "whole" not in
          out.split())

    # a repair later: boot.img from /data, the first MiB rebuilt the same
    zero(disk, 0x4600, 4096)
    zero(disk, 512, 512)
    r, out = quiet("restore", "--disk", disk, "--image", image, "--yes")
    check("repair under Kiln's SPL: built from /data/ad5x/stock/boot.img",
          r == 0 and "/data/ad5x/stock/boot.img" in out and
          read(disk, 0, MIB) == want)
    # boot.img on usershare only (kiln-stock-backup), /data replaced
    r, out = quiet("restore", "--disk", disk, "--image", image,
                   "--new-data", "--yes")
    d = rep.Disk(disk)
    g = rep.parse_gpt(d, 1)
    check("--new-data: boot.img into the new /data", r == 0 and
          rep.part_file(d, g, 7, "/ad5x/stock/boot.img") == stock)
    check("--new-data: the GPT still stock's (p7 its partition, the ext4 "
          "grown only on a device)", read(disk, 0x200, 0x4200) ==
          stock[0x200:0x4400])

    # Flashforge's first MiB back: only with Flashforge's 5.10 in both slots
    bdir = os.path.join(td, "ffb")
    os.makedirs(bdir)
    run("backup", "--disk", snap, bdir)
    fb = os.path.join(bdir, os.listdir(bdir)[0])
    r, out = quiet("restore", "--disk", disk, "--backup", fb, "--parts",
                   "first-mib", "--yes")
    check("Flashforge's first MiB over Kiln's 6.6 in the slots: refused",
          r == 1 and "only over Flashforge's 5.10" in out and
          read(disk, 0, MIB) == want)
    r, out = quiet("restore", "--disk", disk, "--backup", fb, "--parts",
                   "first-mib,kernel,kernel2", "--yes")
    check("... with both kernels from the stock backup: done", r == 0 and
          read(disk, 0, MIB) == stock and img.kernel_kind(
              read(disk, img.PARTS[2][2] * SECTOR, MIB)) == "stock")
    shutil.rmtree(bdir)

    # a printer whose first MiB is gone, boot.img in its backup only
    zero(disk, 0, MIB)
    r, out = quiet("restore", "--disk", disk, "--image", image,
                   "--stock-mib", os.path.join(td, "chk-boot.img"),
                   "--yes")
    check("first MiB gone: refused without --install-boot-loader", r == 1)
    rep.ALLOWLIST[fp] = "the test board"
    r, out = quiet("restore", "--disk", disk, "--image", image,
                   "--stock-mib", os.path.join(td, "chk-boot.img"),
                   "--install-boot-loader", "--yes")
    del rep.ALLOWLIST[fp]
    check("... --stock-mib boot.img --install-boot-loader: built from it",
          r == 0 and read(disk, 0, MIB) == want)
    # another printer's boot.img: its GPT isn't this disk's
    other = stock_mib(sectors)
    op = os.path.join(td, "other-boot.img")
    open(op, "wb").write(other)
    r, out = quiet("restore", "--disk", disk, "--image", image,
                   "--stock-mib", op, "--dry-run")
    check("another printer's boot.img: not used", "not used" in out and
          "isn't the disk's" in out)
    # a stock first MiB from a 58 GiB layout (not to the end) on this disk
    os.remove(disk)
    os.remove(snap)

    # ad5x_emmc_image.py --stock-mib: the image's own first MiB is built
    # from it and /data carries boot.img
    sp = os.path.join(td, "chk-boot.img")
    image2 = release(td, ["--stock-mib", sp])
    first2 = open(os.path.join(image2, "00-first-mib.bin"), "rb").read()
    check("ad5x_emmc_image.py --stock-mib: 00-first-mib.bin = boot.img with "
          "Kiln's", first2 == want)
    check("... stock-boot.img in the set", open(os.path.join(
        image2, "stock-boot.img"), "rb").read() == stock)
    t = os.path.join(image2, "p7-userdata.img")
    check("... its /data has ad5x/stock/boot.img",
          rep.debugfs_file(t, "/ad5x/stock/boot.img") == stock)


# ---- 3. which disks ----

def part_disks(td):
    sysfs = os.path.join(td, "sys")

    def usbdev(name, vid, pid, man, prod):
        dev = os.path.join(sysfs, "devices", "usb1", "1-" + name)
        os.makedirs(os.path.join(dev, "1-%s:1.0" % name, "host0"))
        for f, v in (("idVendor", vid), ("idProduct", pid),
                     ("manufacturer", man), ("product", prod)):
            open(os.path.join(dev, f), "w").write(v + "\n")
        os.makedirs(os.path.join(sysfs, "block", name))
        os.symlink(os.path.join(dev, "1-%s:1.0" % name, "host0"),
                   os.path.join(sysfs, "block", name, "device"))
        open(os.path.join(sysfs, "block", name, "size"), "w").write("1000\n")

    usbdev("sdb", "1d6b", "0104", "Kiln OS", "USB download gadget")
    usbdev("sdc", "0781", "5583", "SanDisk", "Ultra Fit")
    usbdev("sdd", "1d6b", "0104", "Kiln OS", "a Linux gadget")
    os.makedirs(os.path.join(sysfs, "block", "sdb", "sdb7"))
    old = rep.SYSFS, rep.MOUNTS
    rep.SYSFS = sysfs
    try:
        check("Kiln's ums (U-Boot's product string) found", rep.kiln_disks()
              == ["/dev/sdb"])
        check("a USB stick: refused", "isn't an AD5X eMMC" in
              (rep.device_problem("/dev/sdc") or ""))
        check("Kiln's IDs with another product string (a gadget of the main "
              "OS): refused", rep.device_problem("/dev/sdd") is not None)
        check("an internal disk (no USB device): refused",
              rep.device_problem("/dev/nvme0n1") is not None)
        usbdev("sde", "1d6b", "0104", "Kiln OS", "USB download gadget")
        try:
            rep.open_disk(None)
            two = False
        except rep.RepairError as e:
            two = "more than one" in str(e)
        check("two printers' eMMCs: refused, --disk to choose", two)
        # loop devices: over an image file fine, over a disk judged as it
        lp = os.path.join(sysfs, "block", "loop7", "loop")
        os.makedirs(lp)
        f = os.path.join(td, "loopfile.img")
        open(f, "wb").write(bytes(4096))
        open(os.path.join(lp, "backing_file"), "w").write(f + "\n")
        check("a loop device over an image file: allowed",
              rep.device_problem("/dev/loop7") is None)
        blk = next((os.path.join("/dev", n) for n in sorted(os.listdir("/dev"))
                    if os.path.exists(os.path.join("/dev", n)) and
                    __import__("stat").S_ISBLK(os.stat(os.path.join(
                        "/dev", n)).st_mode)), None)
        if blk:
            open(os.path.join(lp, "backing_file"), "w").write(blk + "\n")
            check("a loop device over this PC's disk (%s): refused" % blk,
                  rep.device_problem("/dev/loop7") is not None)
        # mounts
        m = os.path.join(td, "mounts")
        open(m, "w").write("/dev/sdb7 /run/media/u/userdata ext4 "
                           "rw,nosuid 0 0\n/dev/sdc1 /mnt vfat rw 0 0\n")
        rep.MOUNTS = m
        used = rep.in_use("/dev/sdb")
        check("a mounted partition of the printer's eMMC is seen",
              used == [("/dev/sdb7", "/run/media/u/userdata", True)])
        os.makedirs(os.path.join(sysfs, "block", "sdb", "sdb6", "holders",
                                 "dm-0"))
        check("a held partition (device-mapper) is seen", any(
            u[1] == "held by dm-0" for u in rep.in_use("/dev/sdb")))
    finally:
        rep.SYSFS, rep.MOUNTS = old


def part_allowlist():
    s = open(os.path.join(SLIB, "bootloader.sh")).read()
    m = re.search(r'^BL_ALLOWLIST="([^"]*)"', s, re.M)
    pairs = {tuple(l.split()[:2]) for l in m.group(1).split("\n") if l}
    check("the allowlist is lib/bootloader.sh's", pairs ==
          set(rep.ALLOWLIST))


def main():
    os.makedirs(os.environ.get("TMPDIR", "/tmp"), exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        part_allowlist()
        part_disks(td)
        part_generated(td)
        part_stock(td)
    print("failures: %d" % fails)
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
