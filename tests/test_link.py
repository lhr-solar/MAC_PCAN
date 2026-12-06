"""Hardware-free tests for the python-can side: error frames, the peakusb plugin, Link, SocketCAN
config. Run: python3 -m pytest tests/  (or python3 tests/test_link.py)"""
import queue
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import can  # noqa: E402

from peakusb import canbus, canerr, linux  # noqa: E402
from peakusb import protocol as P  # noqa: E402
from peakusb.bittiming import calc  # noqa: E402
from peakusb.link import Link  # noqa: E402


# ---- SocketCAN error frames ----------------------------------------------------------

def test_error_frame_roundtrip():
    for state in (P.ERROR_ACTIVE, P.ERROR_WARNING, P.ERROR_PASSIVE, P.BUS_OFF):
        can_id, data = canerr.state_frame(state, rx_err=130, tx_err=7)
        info = canerr.parse(can_id, data)
        assert info["state"] == state, (state, info)
        assert (info["rx_err"], info["tx_err"]) == (130, 7)
    assert canerr.parse(*canerr.overrun_frame())["overrun"]
    info = canerr.parse(*canerr.restarted_frame())
    assert info["restarted"] and info["state"] == P.ERROR_ACTIVE


def test_kernel_style_frames_without_counters():
    # what an older kernel sends: CAN_ERR_CRTL, tx passive, no CAN_ERR_CNT
    info = canerr.parse(canerr.CAN_ERR_CRTL, bytes((0, canerr.CAN_ERR_CRTL_TX_PASSIVE, 0, 0, 0, 0, 0, 0)))
    assert info["state"] == P.ERROR_PASSIVE and info["rx_err"] is None
    assert "no ACK" in canerr.parse(canerr.CAN_ERR_ACK, b"")["other"]


# ---- peakusb python-can interface, over a fake driver --------------------------------

class FakeDriver:
    """Stands in for PCANUSB: whatever is put in .q comes out of recv()."""
    instances = []

    def __init__(self, timing, listen_only=False, on_event=None, **kw):
        self.timing, self.listen_only, self.on_event = timing, listen_only, on_event
        self.serial, self.hw_rev = 0x1234ABCD, 4
        self.state, self.rx_errors, self.tx_errors = P.ERROR_ACTIVE, 0, 0
        self.connected, self.reconnects, self.dropped = True, 0, 0
        self.q, self.sent, self.closed = queue.Queue(), [], False
        FakeDriver.instances.append(self)

    def recv(self, timeout=None, events=True):
        try:
            return self.q.get(timeout=timeout if timeout is not None else 0.5)
        except queue.Empty:
            return None

    def send(self, arbitration_id, data=b"", **kw):
        self.sent.append((arbitration_id, bytes(data), kw))

    def close(self):
        self.closed = True


def _with_fake_driver(fn):
    def wrapper():
        real = canbus.PCANUSB
        canbus.PCANUSB = FakeDriver
        FakeDriver.instances.clear()
        try:
            fn()
        finally:
            canbus.PCANUSB = real
    wrapper.__name__ = fn.__name__
    return wrapper


@_with_fake_driver
def test_plugin_is_registered_and_converts_frames():
    timing = can.BitTiming(f_clock=8_000_000, brp=1, tseg1=13, tseg2=2, sjw=1)
    with can.Bus(interface="peakusb", timing=timing) as bus:
        drv = FakeDriver.instances[-1]
        assert (drv.timing.brp, drv.timing.tseg1, drv.timing.tseg2) == (1, 13, 2)
        assert bus.channel_info == "PCAN-USB 1234ABCD"
        now = time.time()
        drv.q.put(P.Message(0x18FF50E5, b"\x01\x02", is_extended=True, dlc=2, timestamp=5.0, host_time=now))
        drv.q.put(P.Message(0x123, b"\xAA", dlc=1, timestamp=5.25, host_time=now + 0.25))
        a, b = bus.recv(1), bus.recv(1)
        assert a.arbitration_id == 0x18FF50E5 and a.is_extended_id and bytes(a.data) == b"\x01\x02"
        assert abs(a.timestamp - now) < 1e-6 and abs((b.timestamp - a.timestamp) - 0.25) < 1e-6

        drv.q.put(P.Event("disconnected", "unplugged"))           # not a frame: skipped
        drv.q.put(P.Event("state", P.BUS_OFF, state=P.BUS_OFF, rx_err=0, tx_err=255, timestamp=6.0))
        err = bus.recv(1)
        assert err.is_error_frame and canerr.parse(err.arbitration_id, err.data)["state"] == P.BUS_OFF
        assert bus.state == can.BusState.ACTIVE                   # fake driver state unchanged

        bus.send(can.Message(arbitration_id=0x321, data=[1, 2, 3], is_extended_id=False))
        assert drv.sent[-1][:2] == (0x321, b"\x01\x02\x03")
    assert drv.closed


@_with_fake_driver
def test_plugin_listen_only_via_bus_state():
    with can.Bus(interface="peakusb", bitrate=250_000, state=can.BusState.PASSIVE) as bus:
        assert FakeDriver.instances[-1].listen_only and bus.state == can.BusState.PASSIVE
        assert FakeDriver.instances[-1].timing.bitrate == 250_000


# ---- Link over python-can's virtual bus ----------------------------------------------

def _drain(link, n, timeout=2.0):
    out, end = [], time.monotonic() + timeout
    while len(out) < n and time.monotonic() < end:
        item = link.recv(timeout=0.05)
        if item is not None:
            out.append(item)
    return out


def test_link_frames_state_and_send_over_virtual_bus():
    chan = f"t{time.monotonic_ns()}"
    peer = can.Bus(interface="virtual", channel=chan)
    link = Link(500_000, factory=lambda t, lo: can.Bus(interface="virtual", channel=chan))
    try:
        peer.send(can.Message(arbitration_id=0x100, data=b"\x01", is_extended_id=False))
        can_id, data = canerr.state_frame(P.ERROR_PASSIVE, rx_err=140, tx_err=3)
        peer.send(can.Message(arbitration_id=can_id, data=data, is_error_frame=True, is_extended_id=False))
        got = _drain(link, 2)
        assert isinstance(got[0], P.Message) and got[0].arbitration_id == 0x100
        assert 0 <= got[0].timestamp < 5
        assert isinstance(got[1], P.Event) and got[1].kind == "state" and got[1].state == P.ERROR_PASSIVE
        assert (link.state, link.rx_errors, link.tx_errors) == (P.ERROR_PASSIVE, 140, 3)

        link.send(0x7FF, b"\xDE\xAD")
        echo = peer.recv(1)
        assert echo.arbitration_id == 0x7FF and bytes(echo.data) == b"\xDE\xAD"
    finally:
        link.close()
        peer.shutdown()


class FlakyBus(can.BusABC):
    """Fails its first read, as SocketCAN does when the interface disappears."""
    opened = 0

    def __init__(self):
        FlakyBus.opened += 1
        self.fail = FlakyBus.opened == 1
        self.channel_info = f"flaky #{FlakyBus.opened}"
        super().__init__(channel="flaky")

    def _recv_internal(self, timeout):
        if self.fail:
            raise can.CanOperationError("No such device")
        time.sleep(timeout or 0)
        return None, False

    def send(self, msg, timeout=None):
        pass


def test_link_reconnects_after_read_failure():
    FlakyBus.opened = 0
    link = Link(500_000, factory=lambda t, lo: FlakyBus())
    try:
        kinds = [e.kind for e in _drain(link, 2, timeout=3)]
        assert kinds == ["disconnected", "reconnected"], kinds
        assert link.connected and link.reconnects == 1 and link.adapter == "flaky #2"
    finally:
        link.close()


def test_link_without_reconnect_stops():
    FlakyBus.opened = 0
    link = Link(500_000, factory=lambda t, lo: FlakyBus(), auto_reconnect=False)
    try:
        assert [e.kind for e in _drain(link, 1)] == ["disconnected"]
        time.sleep(0.3)
        assert not link.connected and FlakyBus.opened == 1
    finally:
        link.close()


# ---- bit-rate detection --------------------------------------------------------------

class RateBus(can.BusABC):
    """A bus that only decodes at one rate, like a real one: frames every 10 ms at `rate`, nothing
    at any other. Records the rates and modes it was opened with."""
    opened = []

    def __init__(self, timing, listen_only, rate=125_000):
        RateBus.opened.append((timing.bitrate, listen_only))
        self.ok = abs(timing.bitrate - rate) < 1
        self.channel_info = "rate bus"
        super().__init__(channel="rate")

    def _recv_internal(self, timeout):
        time.sleep(min(timeout or 0, 0.01))
        if self.ok:
            return can.Message(arbitration_id=0x123, data=b"\x01", timestamp=time.time()), False
        return None, False

    def send(self, msg, timeout=None):
        raise can.CanOperationError("not used")


def test_detect_finds_the_rate_listening_only():
    from peakusb.detect import COMMON_RATES, detect_bitrate
    RateBus.opened = []
    tried = []
    found = detect_bitrate(dwell=0.3, factory=lambda t, lo: RateBus(t, lo), on_try=tried.append)
    assert found.bitrate == 125_000, found
    assert tried == list(COMMON_RATES[:COMMON_RATES.index(125_000) + 1])      # stopped once found
    assert all(lo for _, lo in RateBus.opened), "detection must only ever listen"
    assert found.frames[500_000] == 0 and found.frames[125_000] >= 3
    assert "125,000 bit/s" in found.describe()


def test_detect_reports_a_silent_bus():
    from peakusb.detect import detect_bitrate
    found = detect_bitrate([500_000, 250_000], dwell=0.1,
                           factory=lambda t, lo: RateBus(t, lo, rate=1))   # never decodes
    assert found.bitrate is None and found.frames == {500_000: 0, 250_000: 0}
    assert "no frames at 500k, 250k" in found.describe()


def test_detect_can_be_cancelled():
    from peakusb.detect import detect_bitrate
    stop = threading.Event()
    stop.set()
    assert detect_bitrate(stop=stop, factory=lambda t, lo: RateBus(t, lo)).frames == {}


# ---- SocketCAN configuration ---------------------------------------------------------

# `ip -details -json link show can0` for a PCAN-USB on the kernel's peak_usb driver
PEAK_CAN0 = {
    "ifname": "can0", "flags": ["NOARP", "UP", "LOWER_UP", "ECHO"], "link_type": "can",
    "linkinfo": {"info_kind": "can", "info_data": {
        "ctrlmode": [], "state": "ERROR-ACTIVE", "berr_counter": {"tx": 0, "rx": 2}, "restart_ms": 100,
        "bittiming": {"bitrate": 500000, "sample_point": "0.875", "tq": 125, "prop_seg": 6,
                      "phase_seg1": 7, "phase_seg2": 2, "sjw": 1, "brp": 1},
        "bittiming_const": {"name": "pcan_usb", "tseg1": {"min": 1, "max": 16}},
        "clock": 8000000}},
}


def test_socketcan_parse_match_and_commands():
    iface = linux.describe(PEAK_CAN0)
    assert iface["name"] == "can0" and linux.is_peak(iface) and iface["up"]
    assert (iface["state"], iface["rx_err"], iface["tx_err"]) == ("error-active", 2, 0)
    t500 = calc(500_000)
    assert (t500.brp, t500.tseg1, t500.tseg2) == (1, 13, 2)
    assert linux.matches(iface, t500, listen_only=False, restart_ms=100)
    assert linux.matches(iface, t500, listen_only=False, restart_ms=50)    # any auto-restart is fine
    assert not linux.matches(iface, t500, listen_only=True, restart_ms=100)
    t250 = calc(250_000)
    assert not linux.matches(iface, t250, listen_only=False, restart_ms=100)
    cmds = linux.commands(iface, t250, listen_only=True, restart_ms=100)
    assert cmds[0][-1] == "down" and cmds[-1][-1] == "up"
    args = cmds[1]
    get = lambda k: args[args.index(k) + 1]  # noqa: E731
    assert int(get("tq")) == t250.brp * 125
    assert int(get("prop-seg")) + int(get("phase-seg1")) == t250.tseg1
    assert int(get("phase-seg2")) == t250.tseg2 and get("listen-only") == "on"


def test_vcan_needs_no_timing():
    vcan = {"ifname": "vcan0", "flags": ["NOARP"], "link_type": "can", "linkinfo": {"info_kind": "vcan"}}
    iface = linux.describe(vcan)
    assert not linux.is_peak(iface) and not linux.matches(iface, calc(500_000), False, 100)
    assert linux.commands(iface, calc(500_000), False, 100) == [["ip", "link", "set", "dev", "vcan0", "up"]]


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
    threading.Event().wait(0.1)
