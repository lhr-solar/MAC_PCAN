"""SocketCAN helpers for Linux, where the kernel's peak_usb driver already runs the PCAN-USB.

The adapter shows up as a network interface (can0, can1, ...). Its bit timing has to be set
with `ip link` while it is down, which needs root, so `configure` only touches it when the
current settings differ, and falls back to sudo when it has to.
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

from .bittiming import BitTiming

PEAK_DRIVERS = ("peak_usb",)


class SocketCanError(Exception):
    pass


def _ip_json(*args: str) -> list[dict]:
    try:
        out = subprocess.run(["ip", "-details", "-json", "link", "show", *args],
                             capture_output=True, text=True, timeout=5)
    except FileNotFoundError:
        raise SocketCanError("the `ip` command is missing (install iproute2)") from None
    if out.returncode != 0:
        raise SocketCanError(out.stderr.strip() or f"ip link show {' '.join(args)} failed")
    return json.loads(out.stdout or "[]")


def _driver(name: str) -> str | None:
    link = Path("/sys/class/net") / name / "device" / "driver"
    try:
        return os.path.basename(os.readlink(link))
    except OSError:
        return None


def describe(entry: dict) -> dict:
    """The parts of one `ip -details -json link show` entry that matter here."""
    info = entry.get("linkinfo", {})
    data = info.get("info_data") or {}
    bt = data.get("bittiming") or {}
    berr = data.get("berr_counter") or {}
    const = data.get("bittiming_const") or {}
    name = entry.get("ifname", "")
    return {
        "name": name,
        "kind": info.get("info_kind"),                      # "can" (real) or "vcan"
        "driver": _driver(name) or const.get("name"),
        "up": "UP" in entry.get("flags", []),
        "state": (data.get("state") or "").lower() or None,  # error-active, error-passive, bus-off...
        "rx_err": berr.get("rx"), "tx_err": berr.get("tx"),
        "listen_only": "LISTEN-ONLY" in (data.get("ctrlmode") or []),
        "restart_ms": data.get("restart_ms"),
        "clock": (data.get("clock") or {}).get("freq") if isinstance(data.get("clock"), dict)
        else data.get("clock"),
        "bittiming": {k: bt.get(k) for k in ("bitrate", "brp", "prop_seg", "phase_seg1",
                                             "phase_seg2", "sjw")} if bt else None,
    }


def interfaces() -> list[dict]:
    return [describe(e) for e in _ip_json() if e.get("link_type") == "can"]


def is_peak(iface: dict) -> bool:
    d = iface.get("driver") or ""
    return d in PEAK_DRIVERS or d.startswith("pcan_usb")


def find(channel: str | None = None) -> dict | None:
    """The named interface, or the first PEAK one, or the first real CAN interface."""
    found = interfaces()
    if channel:
        return next((i for i in found if i["name"] == channel), None)
    return (next((i for i in found if is_peak(i)), None)
            or next((i for i in found if i["kind"] == "can"), None))


def status(name: str) -> dict | None:
    try:
        entries = _ip_json("dev", name)
    except SocketCanError:
        return None
    return describe(entries[0]) if entries else None


def matches(iface: dict, timing: BitTiming, listen_only: bool, restart_ms: int) -> bool:
    if iface["kind"] != "can":
        return iface["up"]                                   # vcan: nothing to set
    bt = iface["bittiming"] or {}
    if not (iface["up"] and bt.get("brp") and bt.get("phase_seg2")):
        return False
    # Same bit rate and a sample point within one tq counts as a match: an interface set up some
    # other way (systemd-networkd, by hand) at the right speed is left alone, without sudo.
    tseg1 = (bt.get("prop_seg") or 0) + (bt.get("phase_seg1") or 0)
    nbt = 1 + tseg1 + bt["phase_seg2"]
    return (bt["brp"] * nbt == timing.brp * timing.nbt
            and abs((1 + tseg1) / nbt - timing.sample_point) <= 1 / nbt + 1e-9
            and iface["listen_only"] == listen_only
            and bool(iface["restart_ms"]) == bool(restart_ms))   # any auto-restart delay will do


def commands(iface: dict, timing: BitTiming, listen_only: bool, restart_ms: int) -> list[list[str]]:
    """`ip link` commands that apply this timing (exactly, as tq + segments) and bring it up."""
    name = iface["name"]
    if iface["kind"] != "can":
        return [["ip", "link", "set", "dev", name, "up"]]
    clock = iface.get("clock") or 8_000_000
    tq_ns = round(timing.brp * 1e9 / clock)
    prop = timing.tseg1 // 2
    return [
        ["ip", "link", "set", "dev", name, "down"],
        ["ip", "link", "set", "dev", name, "type", "can",
         "tq", str(tq_ns), "prop-seg", str(prop), "phase-seg1", str(timing.tseg1 - prop),
         "phase-seg2", str(timing.tseg2), "sjw", str(timing.sjw),
         "restart-ms", str(restart_ms), "listen-only", "on" if listen_only else "off"],
        ["ip", "link", "set", "dev", name, "up"],
    ]


def _run_privileged(cmds: list[list[str]]) -> None:
    script = " && ".join(shlex.join(c) for c in cmds)
    attempts = [["sh", "-c", script]]
    if os.geteuid() != 0:
        attempts.append(["sudo", "-n", "sh", "-c", script])           # cached sudo, no prompt
        if sys.stdin.isatty():
            attempts.append(["sudo", "sh", "-c", script])
    last = ""
    for i, cmd in enumerate(attempts):
        try:
            if cmd[:2] == ["sudo", "sh"]:
                print(f"Setting up the CAN interface needs admin rights:\n  sudo sh -c '{script}'",
                      file=sys.stderr, flush=True)
                out = subprocess.run(cmd, text=True, stderr=subprocess.PIPE)
            else:
                out = subprocess.run(cmd, capture_output=True, text=True)
        except FileNotFoundError:                                     # no sudo on this system
            continue
        if out.returncode == 0:
            return
        last = (out.stderr or "").strip()
        if i == 0 and "Operation not permitted" not in last and "RTNETLINK" not in last:
            break                                                     # a real error, not rights
    raise SocketCanError(f"could not configure the interface ({last or 'permission denied'}). "
                         f"Run this once yourself:\n  sudo sh -c '{script}'")


def configure(iface: dict, timing: BitTiming, listen_only: bool = False, restart_ms: int = 100) -> bool:
    """Apply settings if they differ. Returns True if anything had to change."""
    if matches(iface, timing, listen_only, restart_ms):
        return False
    _run_privileged(commands(iface, timing, listen_only, restart_ms))
    return True
