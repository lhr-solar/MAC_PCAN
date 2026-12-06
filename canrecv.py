#!/usr/bin/env python3
"""Receive (and optionally send) classic CAN frames with a PCAN-USB on macOS, Linux or Windows.

macOS: talks to the adapter directly over libusb. Linux: SocketCAN. Windows: PEAK's driver.
Reconnects by itself if the adapter drops off USB, and recovers from bus-off.

Examples:
    canrecv                                  # 500 kbit/s
    canrecv --bitrate 250k
    canrecv --bitrate auto                   # find the rate by listening (a node must be transmitting)
    canrecv --bitrate 208333 --sample-point 0.75
    canrecv --timing brp=2,tseg1=14,tseg2=4,sjw=4
    canrecv --btr 0x011F                     # PCAN-Basic BTR0BTR1 value
    canrecv --rates 190k:230k                # bit rates the PCAN-USB hits exactly
    canrecv --listen-only --log run1.csv
    canrecv --send 123#DEADBEEF --send 18FF0001#0102
"""
import argparse
import csv
import signal
import sys
import time

from peakusb import (BitTiming, CanError, Event, Link, Message, calc, exact_rates, parse_bitrate,
                     parse_timing)
from peakusb.detect import detect_bitrate, is_auto, short_rate
from peakusb.link import list_adapters


def parse_frame(text: str):
    """'123#DEADBEEF', '18FF0001#01.02', '123#R' -> (id, data, extended, remote)."""
    ident, _, payload = text.partition("#")
    can_id = int(ident, 16)
    extended = len(ident) > 3 or can_id > 0x7FF
    if payload.upper().startswith("R"):
        return can_id, b"", extended, True
    return can_id, bytes.fromhex(payload.replace(".", "")), extended, False


def detect(args) -> float:
    """Listen at each common rate until frames arrive; Ctrl+C gives up."""
    extra = {"device_id": args.device_id} if args.device_id is not None else {}
    print("Detecting the bit rate (listen-only, nothing is sent):", end=" ", flush=True)
    told = False
    try:
        while True:
            try:
                found = detect_bitrate(interface=args.interface, channel=args.channel,
                                       on_try=lambda r: print(short_rate(r), end=" ", flush=True), **extra)
            except CanError as e:
                if not told:
                    print(f"\n  {e}; waiting for it", end=" ", flush=True)
                    told = True
                time.sleep(1.0)
                continue
            if found.bitrate is not None:
                print(f"\nFound {found.describe()}")
                return found.bitrate
            if not told:
                print("\n  nothing heard yet. Is a node transmitting? Still listening (Ctrl+C to stop):",
                      end=" ", flush=True)
                told = True
    except KeyboardInterrupt:
        print("\nNo bit rate found.")
        sys.exit(1)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bitrate", default="500k", help="any rate, e.g. 500k, 1M, 208333, or auto to detect "
                    "it by listening (default 500k)")
    ap.add_argument("--sample-point", type=float, help="e.g. 0.875 (default per CiA)")
    ap.add_argument("--timing", help="explicit timing: brp=N,tseg1=N,tseg2=N[,sjw=N] (8 MHz clock)")
    ap.add_argument("--btr", help="explicit BTR0BTR1 value, e.g. 0x011F")
    ap.add_argument("--listen-only", action="store_true", help="passive mode, no ACKs")
    ap.add_argument("--device-id", type=int, help="pick adapter by PCAN device id")
    ap.add_argument("--send", action="append", default=[], metavar="ID#DATA", help="send frame(s) at start")
    ap.add_argument("--log", metavar="FILE.csv", help="also write frames/events to CSV")
    ap.add_argument("--quiet", action="store_true", help="don't print frames (use with --log)")
    ap.add_argument("--no-reconnect", action="store_true", help="exit instead of reconnecting on USB loss")
    ap.add_argument("--rates", metavar="LO:HI", help="list exactly achievable bit rates and exit")
    ap.add_argument("--list", action="store_true", help="list connected adapters and exit")
    ap.add_argument("--interface", default="auto", help="python-can interface: auto (default: peakusb on "
                    "macOS, socketcan on Linux, pcan on Windows), or any other python-can knows")
    ap.add_argument("--channel", help="e.g. can0 (socketcan) or PCAN_USBBUS2 (pcan); default: found automatically")
    args = ap.parse_args()

    if args.rates:
        lo, hi = (parse_bitrate(x) for x in args.rates.split(":"))
        for r in exact_rates(lo, hi):
            t = calc(r)
            print(f"{r:12,.1f} bit/s   BRP={t.brp:<2} {t.nbt} tq")
        return

    if args.list:
        print(f"Default interface here: {Link.resolve_interface('auto')}")
        lines = list_adapters()
        print("\n".join(lines) if lines else "no PEAK adapters found")
        return

    if args.btr:
        timing = BitTiming.from_btr(int(args.btr, 0))
        target = timing.bitrate
    elif args.timing:
        timing = parse_timing(args.timing)
        target = timing.bitrate
    else:
        target = detect(args) if is_auto(args.bitrate) else parse_bitrate(args.bitrate)
        timing = calc(target, args.sample_point)
        if args.sample_point is None and abs(timing.error(target)) > 1e-9:
            # rate can't be hit exactly: favour the sample point that leaves the most resync margin
            timing = max((calc(target, sp) for sp in (0.875, 0.8, 0.75)),
                         key=lambda t: t.tolerance - abs(t.error(target)))

    print("Bit timing:", timing.describe(target))
    err = abs(timing.error(target))
    if err > 1e-9:
        near = exact_rates(target * 0.9, target * 1.1)
        print(f"  ! the PCAN-USB (8 MHz) can't produce {target:,.0f} bit/s exactly; nearby exact rates: "
              + ", ".join(f"{r:,.0f}" for r in near))
        if err > timing.tolerance:
            print("  ! WARNING: rate error exceeds the timing tolerance -> expect error frames / bus-off.")
        elif err > timing.tolerance / 2:
            print("  ! Marginal: rate error uses over half the tolerance budget. Reliable only with\n"
                  "    crystal oscillators on every node. Best fix: set the other node to an exact rate above.")

    try:
        extra = {"device_id": args.device_id} if args.device_id is not None else {}
        bus = Link(timing=timing, listen_only=args.listen_only, interface=args.interface,
                   channel=args.channel, auto_reconnect=not args.no_reconnect, **extra)
    except CanError as e:
        print("Open failed:", e)
        sys.exit(1)

    writer = None
    if args.log:
        f = open(args.log, "w", newline="")
        writer = csv.writer(f)
        writer.writerow(["host_time", "timestamp", "kind", "id", "extended", "remote", "dlc", "data"])

    def stop(*_):
        bus.close()
        if writer:
            f.close()
        print(f"\n{bus.rx_frames} frames, {bus.reconnects} reconnects, {bus.dropped} dropped (host queue)")
        sys.exit(0)

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)

    mode = "listen-only" if args.listen_only else "active"
    print(f"{bus.adapter}, {mode}. Ctrl+C to stop.")

    for text in args.send:
        can_id, data, ext, rtr = parse_frame(text)
        try:
            bus.send(can_id, data, is_extended=ext, is_remote=rtr)
            print(f"sent {text}")
        except CanError as e:
            print(f"send {text} failed: {e}")

    for item in bus:
        if isinstance(item, Message):
            if not args.quiet:
                print(item)
            if writer:
                writer.writerow([f"{item.host_time:.6f}", f"{item.timestamp:.6f}", "frame",
                                 f"{item.arbitration_id:X}", int(item.is_extended), int(item.is_remote),
                                 item.dlc, item.data.hex()])
        elif isinstance(item, Event):
            print(item, file=sys.stderr)
            if writer:
                writer.writerow([f"{item.host_time:.6f}",
                                 "" if item.timestamp is None else f"{item.timestamp:.6f}",
                                 item.kind, "", "", "", "", item.detail])
    stop()


if __name__ == "__main__":
    main()
