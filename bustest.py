#!/usr/bin/env python3
"""Automated CAN bus test against a board running pcan_link_test.c (FDCAN3, 500 kbit/s).

    bustest              # full run, about 15 s
    bustest --quick      # skip the flood and burst load tests
    bustest --no-led     # don't blink the LED at the end

Close the CAN monitor first: only one program can open the PCAN-USB at a time.
Exit status is 0 when nothing failed, 1 otherwise.
"""
from __future__ import annotations

import argparse
import os
import random
import struct
import sys
import threading
import time
from dataclasses import dataclass, field

from peakusb import CanError, Event, Link, Message

HEARTBEAT, STATUS, LED_STATE = 0x100, 0x101, 0x102
ECHO_REQ, ECHO_REP, LED, BURST_REQ, BURST = 0x200, 0x201, 0x202, 0x203, 0x204
EXT_ECHO_REQ, EXT_ECHO_REP = 0x18FF0200, 0x18FF0201

TTY = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None
if TTY and os.name == "nt":
    os.system("")   # turns on ANSI colours in the Windows console
MARK = {"PASS": "\033[32mPASS\033[0m", "FAIL": "\033[31mFAIL\033[0m", "WARN": "\033[33mWARN\033[0m",
        "INFO": "\033[2mINFO\033[0m"} if TTY else {k: k for k in ("PASS", "FAIL", "WARN", "INFO")}


@dataclass
class Rx:
    """Collects everything the adapter receives on a background thread."""
    bus: Link
    frames: list[Message] = field(default_factory=list)
    events: list[Event] = field(default_factory=list)
    cond: threading.Condition = field(default_factory=threading.Condition)
    stop: threading.Event = field(default_factory=threading.Event)

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()
        return self

    def _run(self):
        while not self.stop.is_set():
            item = self.bus.recv(timeout=0.1)
            if item is None:
                continue
            with self.cond:
                (self.frames if isinstance(item, Message) else self.events).append(item)
                self.cond.notify_all()

    def mark(self) -> int:
        with self.cond:
            return len(self.frames)

    def since(self, start: int, can_id: int | None = None, ext: bool = False) -> list[Message]:
        with self.cond:
            out = self.frames[start:]
        if can_id is None:
            return out
        return [m for m in out if m.arbitration_id == can_id and m.is_extended == ext]

    def wait(self, start: int, pred, timeout: float) -> Message | None:
        """First frame after `start` matching pred, or None after timeout."""
        deadline = time.monotonic() + timeout
        i = start
        with self.cond:
            while True:
                while i < len(self.frames):
                    if pred(self.frames[i]):
                        return self.frames[i]
                    i += 1
                left = deadline - time.monotonic()
                if left <= 0:
                    return None
                self.cond.wait(left)


class Report:
    def __init__(self):
        self.counts = {"PASS": 0, "FAIL": 0, "WARN": 0, "INFO": 0}

    def __call__(self, verdict: str, name: str, detail: str = ""):
        self.counts[verdict] += 1
        print(f"  {MARK[verdict]}  {name:<34} {detail}", flush=True)

    def section(self, title: str):
        print(f"\n{title}", flush=True)


def status_of(m: Message) -> dict:
    tec, rec, flags, busoff, frames, echoes = struct.unpack("<BBBBHH", m.data)
    return {"tec": tec, "rec": rec, "passive": bool(flags & 1), "warning": bool(flags & 2),
            "busoff_seen": bool(flags & 4), "busoffs": busoff, "frames": frames, "echoes": echoes,
            "t": m.timestamp}


def latest_status(rx: Rx, after: int, timeout=1.6) -> dict | None:
    m = rx.wait(after, lambda f: f.arbitration_id == STATUS and not f.is_extended, timeout)
    return status_of(m) if m else None


def ms(x: float) -> str:
    return f"{x * 1000:.1f} ms"


# ---- checks -------------------------------------------------------------------------------

def check_heartbeat(rx: Rx, r: Report, window=3.0) -> list[Message]:
    r.section("1. Board to PC: heartbeat 0x100 every 100 ms")
    start = rx.mark()
    if rx.wait(start, lambda f: f.arbitration_id == HEARTBEAT and not f.is_extended, 1.5) is None:
        r("FAIL", "heartbeat received", "nothing in 1.5 s: board not running, wrong bit rate, "
          "or CAN_H/CAN_L not connected")
        return []
    time.sleep(window)
    beats = rx.since(start, HEARTBEAT)
    r("PASS", "heartbeat received", f"{len(beats)} frames in {window:.0f} s")
    counters = [struct.unpack_from("<I", b.data)[0] for b in beats]
    gaps = [(a, b) for a, b in zip(counters, counters[1:]) if b != a + 1]
    if gaps:
        r("FAIL", "counter climbs by 1", f"{len(gaps)} jumps, first {gaps[0][0]} -> {gaps[0][1]}")
    else:
        r("PASS", "counter climbs by 1", f"{counters[0]} to {counters[-1]}, no gaps")
    if counters and counters[0] < 50:
        r("INFO", "board uptime", f"counter {counters[0]}: the board was reset in the last few seconds")
    periods = [b.timestamp - a.timestamp for a, b in zip(beats, beats[1:])]
    if periods:
        mean = sum(periods) / len(periods)
        jitter = max(abs(p - mean) for p in periods)
        ok = abs(mean - 0.1) < 0.002
        r("PASS" if ok else "FAIL", "period", f"mean {ms(mean)}, worst jitter {ms(jitter)}")
    return beats


def check_status(rx: Rx, r: Report) -> dict | None:
    r.section("2. Board health: status 0x101")
    st = latest_status(rx, rx.mark())
    if st is None:
        r("FAIL", "status received", "no 0x101 within 1.6 s")
        return None
    r("PASS", "status received")
    errs = st["tec"] or st["rec"]
    r("PASS" if not errs else "WARN", "board error counters", f"TEC {st['tec']}, REC {st['rec']}"
      + ("  (falls by 1 per good frame; nonzero right after errors earlier)" if errs else ""))
    r("PASS" if not (st["passive"] or st["warning"]) else "FAIL", "board error state",
      "error passive" if st["passive"] else "error warning" if st["warning"] else "error active")
    r("PASS" if not st["busoff_seen"] else "FAIL", "bus-off since boot", f"{st['busoffs']} times")
    return st


def check_echo(rx: Rx, bus: Link, r: Report) -> int:
    """Returns the number of frames sent."""
    r.section("3. PC to board and back: echo 0x200 -> 0x201, 0x18FF0200 -> 0x18FF0201")
    sent = 0
    for ext, req, rep, label in ((False, ECHO_REQ, ECHO_REP, "11-bit"), (True, EXT_ECHO_REQ, EXT_ECHO_REP, "29-bit")):
        lat, bad = [], []
        for dlc in range(9):
            payload = bytes(random.randrange(256) for _ in range(dlc))
            start = rx.mark()
            t0 = time.monotonic()
            bus.send(req, payload, is_extended=ext)
            sent += 1
            m = rx.wait(start, lambda f, rep=rep, ext=ext: f.arbitration_id == rep and f.is_extended == ext, 0.25)
            if m is None:
                bad.append(f"DLC {dlc}: no reply")
            elif m.data != payload:
                bad.append(f"DLC {dlc}: sent {payload.hex()} got {m.data.hex()}")
            else:
                lat.append(time.monotonic() - t0)
        if bad:
            r("FAIL", f"echo {label}, DLC 0 to 8", "; ".join(bad[:3]))
        else:
            lat.sort()
            r("PASS", f"echo {label}, DLC 0 to 8", f"9/9 exact, round trip median {ms(lat[4])}, worst {ms(lat[-1])}")
    return sent


def check_flood(rx: Rx, bus: Link, r: Report, n=500, window=8) -> int:
    r.section(f"4. Sustained traffic: {n} echoes, {window} in flight")
    start = idx = rx.mark()
    t0 = time.monotonic()
    got = set()
    sent = 0
    deadline = t0 + 15
    while len(got) < n and time.monotonic() < deadline:
        while sent < n and sent - len(got) < window:  # a lost reply shrinks the window by one
            bus.send(ECHO_REQ, struct.pack("<II", sent, 0xC0FFEE), is_extended=False)
            sent += 1
        if rx.wait(idx, lambda f: True, 0.2) is None:
            continue
        new = rx.since(idx)
        idx += len(new)
        for m in new:
            if m.arbitration_id == ECHO_REP and not m.is_extended and len(m.data) == 8:
                seq, tag = struct.unpack("<II", m.data)
                if tag == 0xC0FFEE:
                    got.add(seq)
    dt = time.monotonic() - t0
    replies = [struct.unpack("<II", m.data)[0] for m in rx.since(start, ECHO_REP) if len(m.data) == 8]
    replies = [q for q in replies if q < n]
    in_order = replies == sorted(replies)
    lost = n - len(got)
    r("PASS" if lost == 0 else "FAIL", "every echo came back", f"{len(got)}/{n} in {dt:.2f} s "
      f"({2 * n / dt:,.0f} frames/s both ways)")
    r("PASS" if in_order else "WARN", "replies in order", "" if in_order else "reordered")
    return sent


def check_burst(rx: Rx, bus: Link, r: Report, n=2000) -> tuple[int, bool]:
    r.section(f"5. Full bus load: board sends {n} frames back to back")
    start = rx.mark()
    ev0 = len(rx.events)
    bus.send(BURST_REQ, struct.pack("<HB", n, 0), is_extended=False)
    deadline = time.monotonic() + 5
    last_count = -1
    while time.monotonic() < deadline:
        time.sleep(0.2)
        c = len(rx.since(start, BURST))
        if c >= n or (c == last_count and c > 0):
            break
        last_count = c
    frames = rx.since(start, BURST)
    seqs = [struct.unpack_from("<I", m.data)[0] for m in frames]
    got = set(seqs)
    if not frames:
        r("FAIL", "burst received", "no 0x204 frames: is the board running the newest pcan_link_test?")
        return 1, False
    dt = frames[-1].timestamp - frames[0].timestamp
    fps = (len(frames) - 1) / dt if dt > 0 else 0
    bits = 47 + 64 + 10  # 8-byte standard frame plus ~10 stuff bits; lower bound on wire use
    lost = n - len(got)
    r("PASS" if lost == 0 else "FAIL", "every frame arrived", f"{len(got)}/{n}" + (f", missing e.g. {sorted(set(range(n)) - got)[:5]}" if lost else ""))
    r("INFO", "throughput", f"{fps:,.0f} frames/s, about {fps * bits / 500_000:.0%} of the bus")
    in_order = seqs == sorted(seqs)
    r("PASS" if in_order else "WARN", "frames in order", "" if in_order else "reordered")
    overruns = [e for e in rx.events[ev0:] if e.kind == "overrun"]
    r("PASS" if not overruns else "FAIL", "PCAN-USB kept up", "no overruns" if not overruns else f"{len(overruns)} overruns")
    return 1, in_order


def check_clock(beats_first: Message | None, rx: Rx, r: Report):
    r.section("8. Board clock (HSI) against the PCAN-USB crystal")
    beats = rx.since(0, HEARTBEAT)
    if beats_first is None or len(beats) < 2:
        r("FAIL", "clock error", "not enough heartbeats")
        return
    a, b = beats[0], beats[-1]
    span = b.timestamp - a.timestamp
    ua, ub = struct.unpack_from("<I", a.data, 4)[0], struct.unpack_from("<I", b.data, 4)[0]
    err = ((ub - ua) / 1000 - span) / span
    res = 0.002 / span  # +-1 ms tick quantisation at each end
    verdict = "PASS" if abs(err) < 0.003 else "WARN" if abs(err) < 0.006 else "FAIL"
    r(verdict, "board clock error", f"{err * 1e6:+,.0f} ppm ({err:+.3%}) over {span:.1f} s, "
      f"+-{res * 1e6:,.0f} ppm; this link tolerates about 0.6%")


def check_counts(rx: Rx, before: dict | None, sent: int, echoes_expected: int, r: Report):
    r.section("7. Nothing lost on the way in")
    time.sleep(1.1)  # let a fresh status frame cover everything we sent
    after = latest_status(rx, rx.mark(), timeout=1.6)
    if before is None or after is None:
        r("FAIL", "board counted our frames", "no status frame")
        return
    got = (after["frames"] - before["frames"]) % 65536
    echoed = (after["echoes"] - before["echoes"]) % 65536
    r("PASS" if got == sent else "FAIL", "board counted our frames", f"sent {sent}, board saw {got}")
    r("PASS" if echoed == echoes_expected else "FAIL", "board echo count", f"expected {echoes_expected}, board sent {echoed}")
    r("PASS" if not (after["tec"] or after["rec"]) else "WARN", "board error counters after", f"TEC {after['tec']}, REC {after['rec']}")


def check_adapter(rx: Rx, bus: Link, r: Report):
    r.section("9. PCAN-USB side")
    states = [e for e in rx.events if e.kind == "state"]
    other = [e for e in rx.events if e.kind in ("overrun", "disconnected", "restarted", "warning")]
    r("PASS" if bus.state == "error-active" and not states else "FAIL", "adapter error state",
      f"{bus.state}, rx {bus.rx_errors}, tx {bus.tx_errors}" + (f", {len(states)} state changes" if states else ""))
    r("PASS" if not other else "FAIL", "no USB or bus events", ", ".join(f"{e.kind}: {e.detail}" for e in other[:3]))
    r("PASS" if bus.dropped == 0 else "FAIL", "host kept up", f"{bus.dropped} frames dropped in the host queue")


LED_NAMES = ("PB11 (D16, bottom)", "PB13 (D13, middle)", "PB15 (D15, top)")


def check_led(rx: Rx, bus: Link, r: Report) -> int:
    r.section("6. Status LEDs: pin read-back, then watch the board")
    steps = (((1, 2, 2), "PB11 only"), ((2, 1, 2), "PB13 only"), ((2, 2, 1), "PB15 only"),
             ((1, 1, 1), "all three on"), ((2, 2, 2), "all off"))
    faults = {}       # led index -> what went wrong
    readback = True
    for modes, label in steps:
        start = rx.mark()
        bus.send(LED, bytes(modes), is_extended=False)
        print(f"         {label}", flush=True)
        st = rx.wait(start, lambda f: f.arbitration_id == LED_STATE and not f.is_extended
                     and tuple(f.data[2:5]) == modes, 0.5)
        if st is None:
            readback = False
        else:
            out, pin = st.data[0], st.data[1]
            for i, mode in enumerate(modes):
                want = mode == 1
                o, p = bool(out >> i & 1), bool(pin >> i & 1)
                if o != want:
                    faults.setdefault(i, f"firmware drives it {'high' if o else 'low'} when told {'on' if want else 'off'}")
                elif p != o:
                    faults.setdefault(i, f"driven {'high' if o else 'low'} but the pin reads {'high' if p else 'low'}: "
                                         + ("something pulls it down (solder bridge or short)" if o else "something pulls it up"))
        time.sleep(0.8)
    bus.send(LED, bytes([0, 0, 0]), is_extended=False)
    if not readback:
        r("WARN", "LED pin read-back", "no 0x102 LedState: reflash with ./flash_board.sh for this check")
    else:
        for i, name in enumerate(LED_NAMES):
            if i in faults:
                r("FAIL", f"LED pin {name}", faults[i])
            else:
                r("PASS", f"LED pin {name}", "follows commands at the pin")
    r("INFO", "LEDs by eye", "each lit alone (bottom, middle, top), then all, then none. A pin that passes "
      "but stays dark points at the LED or its 1k resistor: orientation or solder")
    return len(steps) + 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bitrate", default="500k", help="must match the firmware (default 500k)")
    ap.add_argument("--quick", action="store_true", help="skip the flood and burst load tests")
    ap.add_argument("--no-led", action="store_true", help="leave the LED alone")
    ap.add_argument("--interface", default="auto", help="python-can interface (default: right one for this OS)")
    ap.add_argument("--channel", help="e.g. can0 or PCAN_USBBUS1; default: found automatically")
    args = ap.parse_args(argv)

    try:
        bus = Link(args.bitrate, interface=args.interface, channel=args.channel, auto_reconnect=False)
    except CanError as e:
        print(f"Could not open the PCAN-USB: {e}\nIs the CAN monitor (canui) still running? Close it first.")
        return 1
    r = Report()
    rx = Rx(bus).start()
    lossy = [False]
    try:
        print(f"{bus.adapter} at {bus.timing.bitrate:,.0f} bit/s, normal mode (it ACKs the board's frames)")
        beats = check_heartbeat(rx, r)
        if not beats:
            print("\nStopping: no heartbeat, so the rest cannot run. Check that the board's switch is in "
                  "normal mode (not boot), that it was reset after flashing, and the CAN wiring and 120 ohm termination.")
            return 1
        before = check_status(rx, r)
        sent = echoes = 0
        n = check_echo(rx, bus, r)
        sent += n
        echoes += n
        if not args.quick:
            n = check_flood(rx, bus, r)
            sent += n
            echoes += n
            n, in_order = check_burst(rx, bus, r)
            sent += n
        lossy[0] = r.counts["FAIL"] > 0
        if not args.no_led:
            sent += check_led(rx, bus, r)
        check_counts(rx, before, sent, echoes, r)
        check_clock(beats[0], rx, r)
        check_adapter(rx, bus, r)
    finally:
        rx.stop.set()
        bus.close()

    c = r.counts
    print(f"\n{c['PASS']} passed, {c['FAIL']} failed, {c['WARN']} warnings")
    if c["FAIL"] and lossy[0]:
        print("Hint: frames the board sent but the PC never saw, with no bus errors, usually mean the board's "
              "software send queue stalled (CAN_FD.c never enables TXBTIE). pcan_link_test.c works around it; "
              "reflash it with ./flash_board.sh if the board runs an older build.")
    return 1 if c["FAIL"] else 0


if __name__ == "__main__":
    sys.exit(main())
