#!/usr/bin/env python3
"""Run klipper/ad5x/extras/ad5x_weight.py on Klipper's reactor against a pty.

usage: test_ad5x_weight.py <path to klipper/klippy>

The simulated board is tools/pty_logger.py with reply rules, answering the
way the stock app needs (over 12 bytes, containing "ok", reading in the
fifth field). Needs greenlet and cffi.
"""
import os
import tempfile
import subprocess
import sys
import time

sys.path.insert(0, sys.argv[1])
import reactor  # noqa: E402  (Klipper)
HERE = os.path.dirname(os.path.abspath(__file__))
# klippy/extras on the printer: Kiln's shared modules and the AD5X's
for _layer in ("common", "ad5x"):
    sys.path.insert(0, os.path.join(os.path.dirname(HERE), "klipper", _layer,
                                    "extras"))
import ad5x_weight  # noqa: E402

class CommandError(Exception):
    pass

class Gcode:
    error = CommandError
    def __init__(self):
        self.commands = {}
    def register_command(self, name, func, desc=None):
        self.commands[name] = func

class Toolhead:
    def wait_moves(self):
        pass

class Printer:
    def __init__(self, react):
        self.react = react
        self.objects = {"gcode": Gcode(), "toolhead": Toolhead()}
        self.handlers = {}
        self.events = []
    def send_event(self, event, *args):
        self.events.append((event,) + args)
    def get_reactor(self):
        return self.react
    def lookup_object(self, name, default=None):
        return self.objects.get(name, default)
    def register_event_handler(self, event, cb):
        self.handlers[event] = cb

class Config:
    def __init__(self, printer, opts):
        self.printer, self.opts = printer, opts
    def get_printer(self):
        return self.printer
    def get(self, name, default=None):
        return self.opts.get(name, default)
    def getint(self, name, default=None, **kw):
        return int(self.opts.get(name, default))
    def getfloat(self, name, default=None, **kw):
        return float(self.opts.get(name, default))
    def error(self, msg):
        return Exception(msg)

class GCmd:
    def __init__(self, log, **params):
        self.params, self.log = params, log
    def get(self, name, default=None):
        return self.params.get(name, default)
    def get_int(self, name, default=None, **kw):
        v = self.params.get(name, default)
        return None if v is None else int(v)
    def get_float(self, name, default=None, **kw):
        v = self.params.get(name, default)
        return None if v is None else float(v)
    def respond_info(self, msg):
        self.log.append(("info", msg))
    def error(self, msg):
        return CommandError(msg)

def run_case(replies, steps, opts=None, port=None, attrs=None):
    link = os.path.join(tempfile.gettempdir(), "fake-weight-%d" % os.getpid())
    trace = link + ".log"
    if os.path.exists(trace):
        os.unlink(trace)
    args = [sys.executable, os.path.join(HERE, "pty_logger.py"),
            "--link", link, "--log", trace]
    for r in replies:
        args += ["--reply", r]

    def start_board():
        p = subprocess.Popen(args, stdout=subprocess.PIPE, text=True)
        p.stdout.readline()
        return p
    procs = [start_board()]
    log, result = [], {}
    react = reactor.Reactor()
    printer = Printer(react)
    cfg = {"serial": port or link, "reply_timeout": .2}
    cfg.update(opts or {})
    mod = ad5x_weight.AD5XWeight(Config(printer, cfg))
    for k, v in (attrs or {}).items():
        setattr(mod, k, v)
    reads = [0]
    handle_read = mod._handle_read

    def counted_read(eventtime):
        reads[0] += 1
        return handle_read(eventtime)
    mod._handle_read = counted_read
    gcode = printer.objects["gcode"]

    def body(eventtime):
        try:
            printer.handlers["klippy:connect"]()
            for cmd, params in steps:
                if cmd == "_sleep":
                    react.pause(react.monotonic() + params["T"])
                    continue
                if cmd == "_hangup":
                    # The board's side of the link goes away (EIO here)
                    procs[-1].terminate()
                    procs[-1].wait()
                    # Its pty's number is free now: a program next to this
                    # test can get it, and the link would lead there
                    if os.path.lexists(link):
                        os.unlink(link)
                    reads[0] = 0
                    continue
                if cmd == "_reads":
                    result.setdefault("reads", []).append(reads[0])
                    continue
                if cmd == "_restart":
                    procs.append(start_board())
                    continue
                if cmd == "_status":
                    result.setdefault("mid", []).append(
                        mod.get_status(react.monotonic()))
                    continue
                try:
                    gcode.commands[cmd](GCmd(log, **params))
                    log.append(("ok", cmd))
                except CommandError as e:
                    log.append(("error", cmd, str(e)))
            result["status"] = mod.get_status(react.monotonic())
        finally:
            printer.handlers["klippy:disconnect"]()
            react.end()
    react.register_callback(body)
    react.run()
    for proc in procs:
        proc.terminate()
        proc.wait()
    sent = [l.split("<- ", 1)[1].strip("'") for l in
            open(trace).read().splitlines() if "<- " in l] \
        if os.path.exists(trace) else []
    result["events"] = printer.events
    run_case.last = result
    return log, result.get("status"), sent

def check(name, cond):
    print("%-58s %s" % (name, "PASS" if cond else "FAIL"))
    return cond

GOOD = ["H1=>H1 ok. tare done", "H7=>command H7 ok. 8596371 5 g "]

def main():
    ok = True
    t0 = time.time()
    log, st, sent = run_case(GOOD, [("WEIGHT_TARE", {}), ("WEIGHT_READ", {})])
    ok &= check("tare: H1 then H7, once", sent[:2] == ["H1", "H7"]
                and sent.count("H1") == 1)
    ok &= check("tare succeeds, reading in status",
                ("ok", "WEIGHT_TARE") in log and st["weight"] == 5)
    ok &= check("read reports the fifth field",
                ("info", "Bed weight reading 5") in log)

    log, st, sent = run_case(["H1=>H1 ok. tare done",
                              "H7=>command H7 ok. 8596335 -40 g "],
                             [("WEIGHT_TARE", {})])
    ok &= check("never settles: 10 tries, then stock's error",
                sent.count("H1") == 10 and any(
                    e[0] == "error" and "cannot be cleared" in e[2]
                    for e in log))

    log, st, sent = run_case(["H1=>H1 ok.", "H7=>command H7 ok. 8596371 5 g "],
                             [("WEIGHT_TARE", {})])
    ok &= check("short reply (<13 bytes): H1 resent 5 times, then error",
                sent.count("H1") == 5 and any(
                    e[0] == "error" and "no reply to H1" in e[2]
                    for e in log))

    log, st, sent = run_case(["H1=>H1 ok. tare done",
                              "H7=>command H7 ok. 8<pause>596371 5 g "],
                             [("WEIGHT_TARE", {})])
    ok &= check("reply in two pieces: waits for the line end",
                ("ok", "WEIGHT_TARE") in log and st["weight"] == 5
                and sent.count("H1") == 1)

    log, st, sent = run_case(["H7=>H7 ok. weight"], [("WEIGHT_READ", {})])
    ok &= check("reply without a reading: error", any(
        e[0] == "error" and "bad H7 reply" in e[2] for e in log))

    log, st, sent = run_case(["H2 S(\\d+)=>H2 ok. calibrated \\1"],
                             [("WEIGHT_SEND", {"CMD": "H2 S500"}),
                              ("WEIGHT_SEND", {"CMD": "M112"})])
    ok &= check("raw send returns the reply; non-H refused",
                ("info", "H2 ok. calibrated 500") in log
                and any(e[:2] == ("error", "WEIGHT_SEND") for e in log))

    # Background reading (API 1.10)
    log, st, sent = run_case(GOOD, [("WEIGHT_MONITOR", {"START": 1, "RATE": 5}),
                                    ("_sleep", {"T": 1.1}), ("_status", {}),
                                    ("WEIGHT_TARE", {}),
                                    ("_sleep", {"T": .5}),
                                    ("WEIGHT_MONITOR", {"START": 0}),
                                    ("_sleep", {"T": .5})])
    mid = run_case.last["mid"][0]
    ev = [e for e in run_case.last["events"] if e[0] == "ad5x_weight:sample"]
    ok &= check("monitor: ~5 readings/s, raw count, force 0",
                mid["monitor"] and 4 <= mid["samples"] <= 7
                and mid["raw"] == 8596371 and mid["force"] == 0.
                and mid["errors"] == 0)
    ok &= check("monitor: a tare meanwhile still works",
                ("ok", "WEIGHT_TARE") in log and sent.count("H1") == 1)
    ok &= check("monitor: sample events; stops on START=0",
                len(ev) == st["samples"] and not st["monitor"]
                and ev[0][2] == 8596371
                and any("off" in m[1] for m in log if m[0] == "info"))
    n_after = len(sent)
    log, st, sent = run_case(["H1=>H1 ok. tare done"],
                             [("WEIGHT_MONITOR", {"START": 1, "RATE": 10}),
                              ("_sleep", {"T": 1.}),
                              ("WEIGHT_TARE", {})], opts={"monitor_timeout": .1})
    ok &= check("monitor: no reply -> one attempt per reading, errors counted",
                st["errors"] >= 3 and st["samples"] == 0)

    # Baseline and force, without a board
    import types
    react = reactor.Reactor()
    pr = Printer(react)
    m = ad5x_weight.AD5XWeight(Config(pr, {"counts_per_gram": 56,
                                           "baseline_tc": 10}))
    t = 0.
    for i in range(100):                       # 20 s of slow drift
        t += .2
        m._monitor_sample(t, 8600000 + i * 10, 0)
    drift_force = m.mon_force
    m._monitor_sample(t + .2, 8600000 + 1000 + 56 * 400, 0)   # a 400 g push
    push = m.mon_force
    base_after = m.mon_baseline
    m._monitor_sample(t + .4, 8600000 + 1000 + 56 * 400, 0)
    # 50 counts/s with a 10 s time constant: the baseline lags by about
    # 500 counts (9 g), far below any guard threshold
    ok &= check("baseline follows slow drift (force stays small)",
                abs(drift_force) < 12)
    ok &= check("a 400 g push shows as ~400 g and doesn't move the baseline",
                390 < push < 410 and m.mon_baseline == base_after
                and m.mon_peak >= push)
    m._monitor_sample(t + .6, 8600000 + 1000 - 56 * 300, 0)
    ok &= check("a pull counts in the peak too (absolute)", m.mon_peak >= push
                and m.mon_force < -290)

    # The link hangs up (the fd reads EIO and stays readable): closed,
    # not read again and again (klippy spun at 100 % CPU), commands say
    # "not connected", and it is opened again once the port is back
    log, st, sent = run_case(GOOD, [("WEIGHT_MONITOR", {"START": 1}),
                                    ("WEIGHT_READ", {}),
                                    ("_hangup", {}), ("_sleep", {"T": .5}),
                                    ("_reads", {}), ("_status", {}),
                                    ("WEIGHT_READ", {}),
                                    ("_restart", {}), ("_sleep", {"T": .8}),
                                    ("_status", {}),
                                    ("WEIGHT_READ", {})],
                             attrs={"reconnect_time": .3})
    reads = run_case.last["reads"][0]
    down, back = run_case.last["mid"]
    print("    (reads in the 0.5 s after the hang-up: %d)" % (reads,))
    ok &= check("hang-up: the fd isn't read again and again", reads <= 3)
    ok &= check("hang-up: not connected, a read says so",
                not down["connected"] and any(
                    e[0] == "error" and "not connected" in e[2]
                    for e in log))
    ok &= check("hang-up: open again once the port is back, reads work",
                back["connected"] and log[-2:] == [
                    ("info", "Bed weight reading 5"), ("ok", "WEIGHT_READ")])

    log, st, sent = run_case([], [("WEIGHT_TARE", {})],
                             port="/nonexistent/ttyS7")
    ok &= check("no board: not connected, tare errors",
                not st["connected"] and any(e[0] == "error" for e in log))

    print("%s in %.1fs" % ("ALL PASS" if ok else "FAILURES", time.time() - t0))
    sys.exit(0 if ok else 1)

if __name__ == "__main__":
    main()
