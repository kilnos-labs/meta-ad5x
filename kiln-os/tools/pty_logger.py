#!/usr/bin/env python3
"""A pty that logs what a program writes to it, and can answer.

usage: pty_logger.py --link PATH --log FILE [--reply 'REGEX=>TEXT']...

Prints the pty path (and symlinks it to --link). Each line the program
sends (ending in \\n or \\r) is logged; the first --reply whose REGEX
matches the line is written back with \\r\\n. TEXT may use \\1-style groups.
For finding which port a stock program talks on, and what it expects.
"""
import argparse
import os
import re
import select
import time
import tty

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--link", required=True)
    ap.add_argument("--log", required=True)
    ap.add_argument("--reply", action="append", default=[])
    a = ap.parse_args()
    replies = []
    for r in a.reply:
        pat, text = r.split("=>", 1)
        replies.append((re.compile(pat), text))
    master, slave = os.openpty()
    tty.setraw(master)
    path = os.ttyname(slave)
    if os.path.lexists(a.link):
        os.unlink(a.link)
    os.symlink(path, a.link)
    print(path, flush=True)
    log = open(a.log, "a")
    t0 = time.monotonic()
    buf = b""
    while True:
        r, _, _ = select.select([master], [], [], .5)
        if not r:
            continue
        buf += os.read(master, 4096)
        while True:
            m = re.search(rb"[\r\n]", buf)
            if not m:
                break
            raw, buf = buf[:m.start()], buf[m.end():]
            line = raw.decode("ascii", "replace").strip()
            if not line:
                continue
            log.write("%8.3f <- %r\n" % (time.monotonic() - t0, line))
            for pat, text in replies:
                mm = pat.fullmatch(line)
                if mm:
                    out = mm.expand(text)
                    # "<pause>" in a reply: send it in two pieces, 50 ms
                    # apart, as a slow board does
                    parts = (out + "\r\n").split("<pause>")
                    for n, part in enumerate(parts):
                        if n:
                            time.sleep(.05)
                        os.write(master, part.encode())
                    out = out.replace("<pause>", "")
                    log.write("%8.3f -> %r\n" % (time.monotonic() - t0, out))
                    break
            log.flush()

if __name__ == "__main__":
    main()
