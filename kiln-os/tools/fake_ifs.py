#!/usr/bin/env python3
"""Fake AD5X IFS controller on a pty, as docs/ad5x/ifs-protocol.md says.

usage: fake_ifs.py [--link PATH] [--move-time SECONDS] [--fail-load N]
                   [--fail-select N] [--fail-stop N] [--fail-unload N]
                   [--home-fail] [--silk MASK]
                   [--physics STATE_FILE [--sensor-dist MM] [--merge MM]
                    [--max-speed MM_MIN] [--tips A,B,C,D]
                    [--gears MM --extruder FILE]]
                   [--fw 3.0.6|3.0.7] [--units N [--report FILE]]
                   [--silk-file FILE]

Prints the pty path (and symlinks it to --link) and answers commands until
killed. Moves (F10/F11/F24/F39) hold a busy state for --move-time, then
return to READY. --fail-load N makes the first N F10 loads stall into the
fault state (0x7f) until F15, so the module's retry path can be tested.
--fail-select N: the first N F24 selects stall into the fault state the
same way (issue #133).
--fail-stop N: the first N F112 sent while a lane moves stop it into the
fault state and answer "F112 ok. error." (Discord report #17: the IFS
refused the stop at the toolhead sensor).
--fail-unload N: the first N F11 stall into the fault state at once, the
strand not moved (a strand the gears still grip).
--fw 3.0.6 answers like IFS firmware 3.0.6: F112 says only "F112 ok."
(3.0.7: "F112 ok. yes."), issue #72.
F112 stops any move and returns to READY, except while a fault is latched.
--home-fail leaves F24 stuck in the homing state (0x7e). --silk sets the
filament-present mask (silk_state, default 15 = all four).
--silk-file FILE: each F13 reads the mask from FILE (missing: unchanged), so
a test can take filament out and put it in (a slot going from empty to
present is flagged as inserted).

--units N (2-4) answers like an IFS splitter board (IFS Jacker, LaneTag
Hub) with N units behind it: channels 1-4N, F13 adds "channel_count: 4N",
a move's FFS_state is the unit's own (channel (c - 1) % 4 + 1 of its
unit), the masks are merged 4 bits per unit (--silk default: all set).
--report FILE: each F13 reads FILE for the count to report, a number or
empty for none (a reply without channel_count); missing: 4N.

--physics models the lanes for the swap tuning tests: each lane's strand
tip has a position in mm (0 = where it starts, --tips sets them), F10/F11
move it at S mm/min for L mm (F112 stops it there), and the toolhead
sensor sees filament when any tip is at or past --sensor-dist. The tips go
to STATE_FILE as JSON ({"tips": [...], "sensor": bool}) on every change,
for the test's sensor stub. --merge MM: the lanes merge MM before the
sensor; feeding a lane past that point while another lane's tip is past
it stalls (fault). --max-speed: moves faster than this stall (fault) after
20 mm, like a slipping drive.

--gears MM adds the toolhead's extruder: its gears sit MM along the path
(the sensor may be before them, --sensor-dist < MM, or after them, between
the gears and the cutter). A strand whose tip is past the gears is gripped:
extruder moves (mm per line, appended by the test to --extruder FILE, read
at every tick) move it, and a retract stops where the tip leaves the gears.
A lane can't pull a gripped strand back or push a tip into the gears on
its own: that stalls (fault).
"""
import json
import argparse
import os
import re
import select
import time
import tty

READY = 5
FAULT = 0x7f
HOMING = 0x7e

class FakeIfs:
    def __init__(self, move_time, fail_load, home_fail=False, silk=0b1111,
                 physics=None, sensor_dist=60., merge=None, max_speed=None,
                 tips=None, fw="3.0.7", gears=None, extruder=None,
                 units=0, report=None, fail_select=0, fail_stop=0,
                 fail_unload=0, silk_file=None):
        self.silk_file = silk_file
        self.units = units       # splitter: units behind it, 0 = plain IFS
        self.report = report
        self.channels = tuple(range(1, 4 * (units or 1) + 1))
        if units and silk == 0b1111:
            silk = (1 << len(self.channels)) - 1
        self.fw = fw             # 3.0.6 answers F112 without "yes." (#72)
        self.state = READY
        self.chan = 0
        self.silk = silk         # filament present per channel (bit0 = ch1)
        self.inserted = (1 << len(self.channels)) - 1  # 'newly inserted',
        # cleared by F23
        self.stall_state = 0
        self.busy_until = 0.
        self.after_move = READY
        self.move_time = move_time
        self.fail_load = fail_load
        self.fail_select = fail_select
        self.fail_stop = fail_stop
        self.fail_unload = fail_unload
        self.home_fail = home_fail
        self.log = []
        # Physical model (--physics)
        self.physics = physics
        self.sensor_dist = sensor_dist
        self.merge = merge
        self.max_speed = max_speed
        self.tips = list(tips or [0., 0., 0., 0.])
        self.gears = gears
        self.extruder = extruder
        self.ext_read = 0         # bytes of the extruder file applied
        self.motion = None     # [ch, mm/s signed, mm left, mm moved]
        self.last_tick = time.monotonic()
        self.write_state()

    def write_state(self):
        if not self.physics:
            return
        tmp = self.physics + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"tips": self.tips, "sensor": max(self.tips)
                       >= self.sensor_dist}, f)
        os.replace(tmp, self.physics)

    def extrude(self):
        """Apply the extruder moves the test appended since the last tick."""
        if not self.extruder or self.gears is None:
            return
        try:
            with open(self.extruder) as f:
                f.seek(self.ext_read)
                data = f.read()
        except OSError:
            return
        lines = data.split("\n")[:-1]        # complete lines only
        self.ext_read += sum(len(l) + 1 for l in lines)
        for line in lines:
            e = float(line)
            for i, t in enumerate(self.tips):
                if t > self.gears:
                    self.tips[i] = max(t + e, self.gears)
        if lines:
            self.write_state()

    def tick(self):
        self.extrude()
        now = time.monotonic()
        dt, self.last_tick = now - self.last_tick, now
        if self.motion:
            ch, v, left, moved = self.motion
            step = min(abs(v) * dt, left)
            i = ch - 1
            old = self.tips[i]
            self.tips[i] += step if v > 0 else -step
            self.motion[2] -= step
            self.motion[3] += step
            mp = (self.sensor_dist - self.merge
                  if self.merge is not None else None)
            g = self.gears
            if g is not None and (old > g or (v > 0 and self.tips[i] > g)):
                # The extruder gears hold it (or stop it): the lane stalls
                self.tips[i] = old if old > g else g
                self.fault(ch)
            elif (v > 0 and mp is not None and old < mp <= self.tips[i]
                    and any(t > mp for j, t in enumerate(self.tips)
                            if j != i)):
                # Another strand sits in the merge: this one jams there
                self.tips[i] = mp
                self.fault(ch)
            elif (self.max_speed and abs(v) * 60. > self.max_speed
                  and self.motion[3] >= 20.):
                self.fault(ch)
            elif self.motion[2] <= 1e-9:
                self.motion = None
                self.state = READY
            self.write_state()
            return
        if self.busy_until and now >= self.busy_until:
            self.busy_until = 0.
            self.state = self.after_move

    def fault(self, ch):
        self.motion = None
        self.busy_until = 0.
        self.state = FAULT
        self.stall_state = 1 << (ch - 1)

    def start_move(self, state, after=READY):
        self.state = state
        self.after_move = after
        self.busy_until = time.monotonic() + self.move_time

    def param(self, line, letter):
        m = re.search(letter + r"(-?[\d.]+)", line[1:])
        return m.group(1) if m else None

    def handle(self, line):
        self.log.append(line)
        m = re.search(r"F(\d+)", line)
        if not m:
            return None
        n = int(m.group(1))
        c = self.param(line, "C")
        ch = int(float(c)) if c is not None else None

        def move(verb, base, offset, direction=0):
            if ch is None:
                return "F%d ok. No channel selected. " % n
            if self.state != READY:
                return "F%d ok. FFS not ready. " % n
            if ch not in self.channels:
                return "F%d ok. FFS channel not exist. " % n
            self.chan = ch if self.units else self.chan
            self.start_move(base + 11 * ((ch - 1) % 4) + offset)
            if self.physics and direction:
                length = float(self.param(line, "L") or 0)
                speed = float(self.param(line, "S") or 600) / 60.
                self.busy_until = 0.
                self.motion = [ch, direction * speed, length, 0.]
                self.last_tick = time.monotonic()
            return "F%d ok. FFS channel %d %s. " % (n, ch, verb)

        if n == 10:
            reply = move("feeding", 10, 0, 1)
            if "feeding" in reply and self.fail_load > 0:
                # Simulate a jam: fault with a stall until F15.
                self.fail_load -= 1
                self.motion = None
                self.busy_until = 0.
                self.state = FAULT
                self.stall_state = 1 << (ch - 1)
            return reply
        if n == 11:
            reply = move("exiting", 10, 4, -1)
            if "exiting" in reply and self.fail_unload > 0:
                self.fail_unload -= 1
                self.fault(ch)
            return reply
        if n == 39:
            return move("release", 10, 2)
        if n == 13:
            if self.silk_file and os.path.exists(self.silk_file):
                with open(self.silk_file) as f:
                    silk = int(f.read())
                self.inserted |= silk & ~self.silk
                self.silk = silk
            reply = ("F13 ok. FFS_state: %d silk_state: %d chan: %d "
                     "ffs_channels_insert: %d stall_state: %d "
                     "jinsi_GCONF: 000001c0 qiehuan_GCONF: 000001c0"
                     % (self.state, self.silk, self.chan, self.inserted,
                        self.stall_state))
            if self.units:
                count = str(len(self.channels))
                if self.report and os.path.exists(self.report):
                    with open(self.report) as f:
                        count = f.read().strip()
                if count:
                    reply += " channel_count: %s" % (count,)
            return reply
        if n == 15:
            self.motion = None
            self.busy_until = 0.
            self.stall_state = 0
            self.state = READY
            return "F15 ok. "
        if n == 19:
            return "F19 ok. four color. version: %s " % self.fw
        if n == 20:
            return "F20 ok. "
        if n == 21:
            return "F21 ok. \r\n silk: 1 1 1 1 \r\n stall: 0 0 0 0 "
        if n == 22:
            return "F22 ok. ffs_channels_insert: %d " % self.inserted
        if n == 23:
            if ch in self.channels:
                self.inserted &= ~(1 << (ch - 1))
                return "F23 ok. chan %d. " % ch
            return "F23 ok. no chan. "
        if n == 24:
            if ch is None:
                return "F24 ok. No channel selected. "
            if ch not in self.channels:
                return "F24 ok. FFS channel not exist. "
            self.chan = ch
            if self.home_fail:
                self.state = HOMING
                return "F24 ok. chan %d. " % ch
            if self.fail_select > 0:
                # The selector stalls: fault until F15
                self.fail_select -= 1
                self.fault(ch)
                return "F24 ok. chan %d. " % ch
            self.start_move(1)
            return "F24 ok. chan %d. " % ch
        if n == 42:
            t, i = self.param(line, "T"), self.param(line, "I")
            return "F42 ok.stepper_motor: %s stepper_motor_irun: %s " % (t, i)
        if n == 112:
            if self.state == FAULT:
                return "F112 ok. error."
            if self.fail_stop > 0 and (self.motion or self.busy_until):
                self.fail_stop -= 1
                self.fault(self.motion[0] if self.motion else self.chan or 1)
                return "F112 ok. error."
            self.motion = None
            self.busy_until = 0.
            self.state = READY
            return "F112 ok." if self.fw == "3.0.6" else "F112 ok. yes."
        return None  # unimplemented: the real controller stays silent

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--link")
    ap.add_argument("--move-time", type=float, default=.3)
    ap.add_argument("--fail-load", type=int, default=0)
    ap.add_argument("--fail-select", type=int, default=0)
    ap.add_argument("--fail-stop", type=int, default=0)
    ap.add_argument("--fail-unload", type=int, default=0)
    ap.add_argument("--log")
    ap.add_argument("--home-fail", action="store_true")
    ap.add_argument("--silk", type=int, default=0b1111)
    ap.add_argument("--physics")
    ap.add_argument("--sensor-dist", type=float, default=60.)
    ap.add_argument("--merge", type=float)
    ap.add_argument("--max-speed", type=float)
    ap.add_argument("--tips")
    ap.add_argument("--fw", default="3.0.7", choices=("3.0.6", "3.0.7"))
    ap.add_argument("--gears", type=float)
    ap.add_argument("--extruder")
    ap.add_argument("--units", type=int, default=0)
    ap.add_argument("--report")
    ap.add_argument("--silk-file")
    args = ap.parse_args()
    master, slave = os.openpty()
    tty.setraw(master)
    path = os.ttyname(slave)
    if args.link:
        if os.path.lexists(args.link):
            os.unlink(args.link)
        os.symlink(path, args.link)
    print(path, flush=True)
    tips = [float(t) for t in args.tips.split(",")] if args.tips else None
    ifs = FakeIfs(args.move_time, args.fail_load, args.home_fail, args.silk,
                  args.physics, args.sensor_dist, args.merge, args.max_speed,
                  tips, args.fw, args.gears, args.extruder, args.units,
                  args.report, args.fail_select, args.fail_stop,
                  args.fail_unload, args.silk_file)
    buf = b""
    logf = open(args.log, "a") if args.log else None
    while True:
        r, _, _ = select.select([master], [], [], .05)
        ifs.tick()
        if not r:
            continue
        buf += os.read(master, 4096)
        # The controller frames on idle line; host lines end in \n.
        while b"\n" in buf:
            raw, buf = buf.split(b"\n", 1)
            line = raw.decode("ascii", "replace").strip()
            if not line:
                continue
            reply = ifs.handle(line)
            if logf:
                logf.write("%.3f -> %s\n%.3f <- %s\n" % (
                    time.monotonic(), line, time.monotonic(), reply))
                logf.flush()
            if reply is not None:
                # Like the real IFS (3.0.7): no line ending after a reply;
                # F21 has \r\n only between its lines.
                os.write(master, reply.encode("ascii"))

if __name__ == "__main__":
    main()
