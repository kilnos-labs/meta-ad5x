#!/usr/bin/env python3
"""ad5x_emmc_image.py --rescue, run without a printer: the script U-Boot
would source is carried out here against an eMMC image file (each piece
fetched from rescue/, its sha256 checked, written), starting from the first
MiB USBCloner writes. The result must be the release's eMMC with the
usershare asked for. With this printer's boot.img (--stock-mib, or an
ad5x-backup folder as --usershare) the normal first MiB is built from it
and /data carries it; --keep-data and --keep-usershare leave p7 and p6 out
of the script; RESCUE.txt binds the server to one address.

    python3 tools/test_ad5x_rescue.py
"""
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import ad5x_emmc_image as img  # noqa: E402
import test_ad5x_emmc_repair as t  # noqa: E402

fails = 0


def check(name, cond):
    global fails
    print("%s  %s" % ("ok  " if cond else "FAIL", name))
    if not cond:
        fails += 1


def record(first):
    r = first[img.RESCUE_LBA * 512:].split(b"\0")[0].decode()
    lines = r.split("\n")
    return lines[0], dict(l.split("=", 1) for l in lines[1:] if "=" in l)


def run_script(out, scr, disk):
    """What kr_piece does for each line of rescue.scr."""
    hdr = scr[:64]
    assert struct.unpack(">I", hdr[:4])[0] == img.UIMAGE_MAGIC
    assert hdr[30] == 6, "not a script image"
    n = struct.unpack(">I", scr[64:68])[0]
    text = scr[72:72 + n].decode()
    env, done = {}, 0
    with open(disk, "r+b") as d:
        for line in text.splitlines():
            for cmd in line.split("; "):
                m = re.fullmatch(r"setenv (\w+) (\S+)", cmd)
                if m:
                    env[m.group(1)] = m.group(2)
                elif cmd == "run kr_piece":
                    sz = int(env["sz"], 16)
                    if env["f"] == "-":
                        b = bytes(sz)
                    else:
                        b = open(os.path.join(out, env["f"][1:]), "rb").read()
                    if len(b) != sz or img.sha256(b) != env["sum"]:
                        raise AssertionError("piece %s: sha256" % env["f"])
                    if int(env["cnt"], 16) * 512 != sz:
                        raise AssertionError("piece %s: count" % env["f"])
                    d.seek(int(env["blk"], 16) * 512)
                    d.write(b)
                    done += 1
    return text, done


def main():
    with tempfile.TemporaryDirectory() as td:
        image = t.release(td)
        src = os.path.join(td, "src")
        mac = "02:AA:BB:CC:DD:EE"
        out = os.path.join(td, "rescue-set")
        rc = img.main(["--spl", os.path.join(src, "spl"), "--uboot",
                       os.path.join(src, "uboot"), "--kernel",
                       os.path.join(src, "kernel"), "--main",
                       os.path.join(src, "rootfs.squashfs"), "--recovery",
                       os.path.join(src, "rootfs.squashfs"), "--data-mib",
                       "32", "--mac", mac, "--rescue", "192.168.1.10:8000",
                       "--test-image", out])
        check("image with --rescue --mac", rc == 0)
        first = open(os.path.join(out, img.RESCUE_FIRST), "rb").read()
        magic, rec = record(first)
        scr = open(os.path.join(out, "rescue", "rescue.scr"), "rb").read()
        check("record: magic, server, port", magic == "KILN-RESCUE 1" and
              rec["server"] == "192.168.1.10" and rec["port"] == "8000")
        check("record: the script's sha256", rec["sha256"] == img.sha256(scr))
        check("record: the MAC chosen", rec.get("mac") == mac)
        normal = open(os.path.join(out, "00-first-mib.bin"), "rb").read()
        check("rescue first MiB = the normal one + the record",
              first[:img.RESCUE_LBA * 512] == normal[:img.RESCUE_LBA * 512]
              and not any(normal[img.RESCUE_LBA * 512:]))

        # a wrecked eMMC: random bytes, then USBCloner's first MiB
        whole = os.path.join(out, "TEST-ONLY-whole-emmc-do-not-flash.img")
        disk = os.path.join(td, "emmc.img")
        size = os.path.getsize(whole)
        with open(disk, "wb") as d:
            for _ in range(size // (1 << 20)):
                d.write(os.urandom(1 << 20))
            d.seek(0)
            d.write(first)
        text, done = run_script(out, scr, disk)
        check("script: %d pieces, the first MiB last" % done,
              text.rstrip().splitlines()[-3].find("00-first-mib") > 0)
        same = True
        sums = img_sums = open(os.path.join(out, "SHA256SUMS")).read()
        with open(disk, "rb") as d:
            for line in img_sums.splitlines():
                name = line.split()[1]
                key = "00-first-mib.bin" if name.startswith("00-") else \
                    name.split("-")[0]
                if key not in t.rep.IMAGE_FILES:
                    continue
                b = open(os.path.join(out, name), "rb").read()
                d.seek(t.rep.IMAGE_FILES[key][1])
                if d.read(len(b)) != b:
                    print("  differs: %s" % name)
                    same = False
        check("eMMC holds every piece of the release, usershare included",
              same and "p6-usershare.img" in sums)
        us = os.path.join(td, "p6.img")
        with open(disk, "rb") as d, open(us, "wb") as f:
            d.seek(img.PARTS[5][2] * 512)
            f.write(d.read(img.PARTS[5][3] * 512))
        r = subprocess.run(["debugfs", "-c", "-R", "cat /MAC", us],
                           capture_output=True, text=True)
        check("usershare /MAC is the one chosen", r.stdout.strip() == mac)

        # this printer's own usershare is preferred; a bad one falls back
        good = t.usershare(td)
        bad = os.path.join(td, "bad.img")
        with open(bad, "wb") as f:
            f.write(bytes(4096))
        out2 = os.path.join(td, "set2")
        rc = img.main(["--spl", os.path.join(src, "spl"), "--uboot",
                       os.path.join(src, "uboot"), "--kernel",
                       os.path.join(src, "kernel"), "--main",
                       os.path.join(src, "rootfs.squashfs"), "--recovery",
                       os.path.join(src, "rootfs.squashfs"), "--data-mib",
                       "32", "--usershare", bad, "--usershare", good,
                       "--mac", mac, "--rescue", "192.168.1.10", out2])
        _, rec2 = record(open(os.path.join(out2, img.RESCUE_FIRST),
                              "rb").read())
        check("the printer's own usershare used (its /MAC)",
              rc == 0 and rec2.get("mac") == t.MAC)
        out3 = os.path.join(td, "set3")
        rc = img.main(["--spl", os.path.join(src, "spl"), "--uboot",
                       os.path.join(src, "uboot"), "--kernel",
                       os.path.join(src, "kernel"), "--main",
                       os.path.join(src, "rootfs.squashfs"), "--recovery",
                       os.path.join(src, "rootfs.squashfs"), "--usershare",
                       bad, "--rescue", "192.168.1.10", out3])
        check("no good usershare and no --mac: refused", rc == 1)
        # --from-update: an update zip whose main OS carries the kernel and
        # the recovery OS, which carries the SPL and U-Boot
        def squash(tree, out):
            subprocess.run(["mksquashfs", tree, out, "-quiet", "-noappend"],
                           check=True, stdout=subprocess.DEVNULL)

        def update_zip(name, uboot):
            rt = os.path.join(td, name + "-rec")
            bl = os.path.join(rt, "usr/share/ad5x/bootloader")
            os.makedirs(bl)
            spl_b = open(os.path.join(src, "spl"), "rb").read()
            for n, b in (("spl-mmc.img", spl_b), ("u-boot-emmc.img", uboot)):
                open(os.path.join(bl, n), "wb").write(b)
            open(os.path.join(bl, "SHA256SUMS"), "w").write(
                "%s  spl-mmc.img\n%s  u-boot-emmc.img\n" %
                (img.sha256(spl_b), img.sha256(uboot)))
            rec = os.path.join(td, name + "-rec.squashfs")
            squash(rt, rec)
            mt = os.path.join(td, name + "-main")
            for d in ("usr/lib/ad5x/kernel66", "usr/share/ad5x/recovery"):
                os.makedirs(os.path.join(mt, d))
            kern = open(os.path.join(src, "kernel"), "rb").read()
            open(os.path.join(mt, img.MAIN_KERNEL), "wb").write(kern)
            rb = open(rec, "rb").read()
            open(os.path.join(mt, img.MAIN_RECOVERY), "wb").write(rb)
            open(os.path.join(mt, img.MAIN_RECOVERY_SHA), "w").write(
                img.sha256(rb) + "\n")
            main = os.path.join(td, name + "-main.squashfs")
            squash(mt, main)
            z = os.path.join(td, name + "-update.zip")
            import zipfile
            with zipfile.ZipFile(z, "w") as zf:
                zf.write(main, "rootfs.squashfs")
                zf.writestr("SHA256SUMS", "%s  rootfs.squashfs\n" %
                            img.sha256(open(main, "rb").read()))
            return z, kern, rb

        new_uboot = t.uboot_image(b"KILN-RESCUE 1\n" + os.urandom(100000))
        z, kern, rb = update_zip("new", new_uboot)
        z4 = z
        out4 = os.path.join(td, "set4")
        rc = img.main(["--from-update", z, "--mac", mac, "--rescue",
                       "192.168.1.10", out4])
        check("--from-update --rescue", rc == 0 and
              open(os.path.join(out4, "p1-kernel.img"), "rb").read() == kern
              and open(os.path.join(out4, "p2-rootfs-recovery.img"),
                       "rb").read() == rb)
        old_uboot = t.uboot_image(os.urandom(100000))
        z, _, _ = update_zip("old", old_uboot)
        rc = img.main(["--from-update", z, "--mac", mac, "--rescue",
                       "192.168.1.10", os.path.join(td, "set5")])
        check("a U-Boot without the rescue: refused", rc == 1 and
              not os.path.exists(os.path.join(td, "set5")))

        note = open(os.path.join(out, "RESCUE.txt")).read()
        check("RESCUE.txt: the server bound to one address, stopped and "
              "deleted afterwards", "--bind 192.168.1.10" in note and
              "delete this folder" in note)
        check("RESCUE.txt: says it installs Kiln's boot loader, and that the "
              "first MiB is a generated one", "installs Kiln's own boot "
              "loader" in note and "GENERATED" in note)
        check("RESCUE.txt: nothing of safe mode or ad5x-grow-data",
              "safe mode" not in note and "grow-data" not in note)

        # this printer's boot.img: in an ad5x-backup folder given as
        # --usershare (with its usershare.img)
        sectors = img.PARTS[6][2] + 96 * (1 << 20) // 512
        stock = t.stock_mib(sectors)
        bk = os.path.join(td, "ad5x-backup-1")
        os.makedirs(bk)
        open(os.path.join(bk, "boot.img"), "wb").write(stock)
        shutil.copy(good, os.path.join(bk, "usershare.img"))
        open(os.path.join(bk, "SHA256SUMS"), "w").write(
            "%s  boot.img\n%s  usershare.img\n" % (
                img.sha256(stock), img.sha256(open(good, "rb").read())))
        out6 = os.path.join(td, "set6")
        rc = img.main(["--from-update", z4, "--usershare", bk, "--rescue",
                       "192.168.1.10", out6])
        normal = open(os.path.join(out6, "00-first-mib.bin"), "rb").read()
        spl_b = open(os.path.join(src, "spl"), "rb").read()
        check("an ad5x-backup with boot.img: the normal first MiB is boot.img "
              "with Kiln's SPL and U-Boot", rc == 0 and normal ==
              img.compose_first_mib(stock, spl_b, new_uboot))
        first6 = open(os.path.join(out6, img.RESCUE_FIRST), "rb").read()
        check("... the rescue first MiB: the same + the record, stock's GPT",
              first6[:img.RESCUE_LBA * 512] == normal[:img.RESCUE_LBA * 512]
              and first6[0x200:0x4400] == stock[0x200:0x4400])
        r = subprocess.run(["debugfs", "-c", "-R",
                            "dump /ad5x/stock/boot.img " +
                            os.path.join(td, "b6"),
                            os.path.join(out6, "p7-userdata.img")],
                           capture_output=True)
        check("... the new /data carries boot.img (ad5x/stock)",
              open(os.path.join(td, "b6"), "rb").read() == stock)
        scr6 = open(os.path.join(out6, "rescue", "rescue.scr"), "rb").read()
        disk6 = os.path.join(td, "emmc6.img")
        with open(disk6, "wb") as d:
            d.truncate(sectors * 512)
            d.write(first6)
        text6, _ = run_script(out6, scr6, disk6)
        with open(disk6, "rb") as d:
            check("... the rescue leaves the normal first MiB",
                  d.read(1 << 20) == normal)
        note6 = open(os.path.join(out6, "RESCUE.txt")).read()
        check("... RESCUE.txt names this printer's first MiB and that "
              "boot.img is served", "this printer's own" in note6 and
              "boot.img" in note6.split("Anyone on that network")[1][:400])

        # --keep-data --keep-usershare: neither p6 nor p7 in the script
        out7 = os.path.join(td, "set7")
        rc = img.main(["--from-update", z4, "--stock-mib",
                       os.path.join(bk, "boot.img"), "--keep-data",
                       "--keep-usershare", "--rescue", "192.168.1.10:8088",
                       out7])
        scr7 = open(os.path.join(out7, "rescue", "rescue.scr"), "rb").read()
        text7 = scr7[72:].decode(errors="replace")
        check("--keep-data --keep-usershare: no p6 or p7 pieces",
              rc == 0 and "p7-userdata" not in text7 and
              "p6-usershare" not in text7 and "p4-rootfs2" in text7)
        _, rec7 = record(open(os.path.join(out7, img.RESCUE_FIRST),
                              "rb").read())
        check("... no MAC in the record (U-Boot reads the eMMC's usershare)",
              "mac" not in rec7 and rec7["port"] == "8088")
        rc = img.main(["--from-update", z4, "--keep-data", "--mac", mac,
                       "--rescue", "192.168.1.10", os.path.join(td, "set8")])
        check("--keep-data without this printer's boot.img: refused (the GPT "
              "must be the eMMC's)", rc == 1)
        rc = img.main(["--from-update", z4, "--keep-usershare", "--mac", mac,
                       "--rescue", "192.168.1.10", os.path.join(td, "set9")])
        check("--keep-usershare with --mac: refused", rc == 1)
        rc = img.main(["--from-update", z4, "--keep-data",
                       os.path.join(td, "set10")])
        check("--keep-data without --rescue: refused", rc == 1)
        # the record as U-Boot's parser takes it (bootlogic.c): the server a
        # unicast IPv4 address, the port 1-65535, room for its tries= line
        for bad in ("printer-pc.local", "224.0.0.5", "0.1.2.3",
                    "192.168.1.10:0", "192.168.1.10:99999"):
            rc = img.main(["--from-update", z4, "--mac", mac, "--rescue", bad,
                           os.path.join(td, "set-bad")])
            check("--rescue %s: refused, nothing made" % bad, rc == 1 and
                  not os.path.exists(os.path.join(td, "set-bad")))
        rc = img.main(["--from-update", z4, "--mac", mac, "--rescue",
                       "192.168.1.10", "--rescue-ip", "192.168.1.300",
                       os.path.join(td, "set-bad")])
        check("--rescue-ip that isn't an address: refused", rc == 1)
        _, rec1 = record(first)
        check("the record leaves room for U-Boot's tries= line",
              len(first[img.RESCUE_LBA * 512:].split(b"\0")[0]) + 10 < 512
              and "tries" not in rec1)
    print("failures: %d" % fails)
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
