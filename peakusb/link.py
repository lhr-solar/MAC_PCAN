"""Open the PCAN-USB on any OS, through python-can.

    open_bus(...)  a plain python-can Bus, for your own scripts and other CAN libraries.
    Link(...)      what canui / canrecv / bustest use: a python-can Bus plus reconnecting,
                   bus state and error counters, yielding peakusb Message/Event like PCANUSB.

Which python-can interface "auto" picks:
    macOS    peakusb    this package's libusb driver
    Linux    socketcan  the kernel's peak_usb driver (bit timing set with `ip link`)
    Windows  pcan       PEAK's own driver (PCAN-Basic), else peakusb (needs WinUSB via Zadig)
"""
from __future__ import annotations

import logging
import platform
import queue
import threading
import time
from typing import Any, Callable, Iterator

import can

from . import canerr
from . import protocol as P
from .bittiming import BitTiming, calc, parse_bitrate
from .bus import CanError, DeviceNotFound
from .canbus import to_can_timing

INTERFACES = ("auto", "peakusb", "socketcan", "pcan")

# python-can's pcan warns on every start that, without the `uptime` package, timestamps count from
# boot. Link re-bases them anyway, and `uptime` needs a C compiler on Windows, so drop that warning.
logging.getLogger("can.pcan").addFilter(lambda record: "uptime" not in record.getMessage())
POLL_S = 1.0          # how often bus state is polled from SocketCAN / PCAN-Basic


def default_interface() -> str:
    system = platform.system()
    if system == "Linux":
        return "socketcan"
    if system == "Windows":
        return "pcan" if _pcan_basic_installed() else "peakusb"
    return "peakusb"


def _pcan_basic_installed() -> bool:
    try:
        import ctypes
        ctypes.WinDLL("PCANBasic")       # type: ignore[attr-defined]  # installed with PEAK's driver
        return True
    except (OSError, AttributeError):
        return False


def list_adapters() -> list[str]:
    """One line per PCAN-USB (or CAN interface) this machine can see, for every route."""
    lines = []
    system = platform.system()
    if system == "Linux":
        from . import linux
        try:
            for i in linux.interfaces():
                bt = (i["bittiming"] or {}).get("bitrate")
                lines.append(f"{i['name']}: SocketCAN ({i['driver'] or i['kind']}), "
                             f"{'up' if i['up'] else 'down'}" + (f", {bt:,} bit/s" if bt else "")
                             + (f", {i['state']}" if i["state"] else ""))
        except linux.SocketCanError as e:
            lines.append(f"SocketCAN: {e}")
    if system == "Windows":
        if _pcan_basic_installed():
            for c in can.detect_available_configs(interfaces=["pcan"]):
                lines.append(f"{c['channel']}: PEAK driver (interface pcan)")
        else:
            lines.append("PEAK's driver (PCAN-Basic) is not installed")
    try:
        from .bus import list_devices
        for d in list_devices():
            kind = "PCAN-USB" if d["supported"] else f"PEAK device 0x{d['product_id']:04x} (not supported)"
            lines.append(f"USB bus {d['bus']} address {d['address']}: {kind}, hw rev {d['hw_rev']}")
    except Exception as e:
        lines.append(f"USB: {e}")
    return lines


def resolve_timing(bitrate: Any = 500_000, timing: BitTiming | None = None,
                   sample_point: float | None = None) -> BitTiming:
    return timing if timing is not None else calc(parse_bitrate(bitrate), sample_point)


def _open(interface: str, channel: str | None, timing: BitTiming, listen_only: bool,
          **kwargs: Any) -> tuple[can.BusABC, str]:
    """(bus, human-readable adapter description)."""
    if interface == "socketcan":
        from . import linux
        try:
            iface = linux.find(channel)
            if iface is None:
                raise DeviceNotFound(f"no CAN interface {channel}" if channel else
                                     "no SocketCAN interface found (is the PCAN-USB plugged in?)")
            linux.configure(iface, timing, listen_only)
        except linux.SocketCanError as e:
            raise CanError(str(e)) from e
        bus = can.Bus(interface="socketcan", channel=iface["name"], **kwargs)
        via = f"SocketCAN, {iface['driver']}" if iface.get("driver") else "SocketCAN"
        return bus, f"{iface['name']} ({via})"
    if interface == "pcan":
        channel = channel or "PCAN_USBBUS1"
        try:
            bus = can.Bus(interface="pcan", channel=channel, timing=to_can_timing(timing), auto_reset=True,
                          state=can.BusState.PASSIVE if listen_only else can.BusState.ACTIVE, **kwargs)
        except can.CanError as e:
            raise CanError(f"{channel} through PEAK's driver: {e}. Is the PCAN-USB plugged in, and "
                           f"PEAK's driver installed?") from e
        return bus, f"{channel} (PEAK driver)"
    if interface == "peakusb":
        bus = can.Bus(interface="peakusb", timing=to_can_timing(timing), listen_only=listen_only,
                      **kwargs)
        drv = bus.driver
        return bus, f"PCAN-USB {drv.serial:08X}, hw rev {drv.hw_rev} (libusb)"
    # any other python-can interface (virtual, kvaser, vector, ...): it sets its own timing
    bus = can.Bus(interface=interface, channel=channel, bitrate=round(timing.bitrate), **kwargs)
    return bus, f"{bus.channel_info} ({interface})"


def open_bus(bitrate: Any = 500_000, *, timing: BitTiming | None = None,
             sample_point: float | None = None, listen_only: bool = False,
             interface: str = "auto", channel: str | None = None, **kwargs: Any) -> can.BusABC:
    """A python-can Bus on the PCAN-USB, using the right driver for this OS.

        import peakusb
        with peakusb.open_bus(500_000) as bus:      # a normal can.BusABC
            for msg in bus:
                print(msg)
    """
    t = resolve_timing(bitrate, timing, sample_point)
    name = default_interface() if interface in (None, "auto") else interface
    try:
        return _open(name, channel, t, listen_only, **kwargs)[0]
    except can.CanError as e:
        raise CanError(str(e)) from e


class Link:
    """A python-can bus with the extras the tools need. Same surface as PCANUSB:
    recv() / iteration give peakusb Message and Event objects, timestamps in seconds since open.

    Survives unplugging: the peakusb interface reconnects by itself; for the others the bus is
    reopened (and on Linux reconfigured) when the adapter comes back.
    """

    def __init__(self, bitrate: Any = 500_000, *, timing: BitTiming | None = None,
                 sample_point: float | None = None, listen_only: bool = False,
                 interface: str = "auto", channel: str | None = None,
                 auto_reconnect: bool = True, wait_for_device: bool = False,
                 factory: Callable[[BitTiming, bool], can.BusABC] | None = None,
                 rx_queue_size: int = 100_000, **bus_kwargs: Any):
        self.timing = resolve_timing(bitrate, timing, sample_point)
        self.requested_bitrate = self.timing.bitrate if timing is not None else parse_bitrate(bitrate)
        self.listen_only = listen_only
        self.interface = "custom" if factory is not None else self.resolve_interface(interface)
        self.channel = channel
        self.auto_reconnect = auto_reconnect
        self.factory = factory
        self.bus_kwargs = bus_kwargs             # passed to the python-can Bus (e.g. device_id)
        self.adapter: str | None = None          # e.g. "can0 (SocketCAN, peak_usb)"
        self.last_error: str | None = None
        self.rx_frames = 0
        self._reconnects = 0
        self._dropped = 0
        self._state = P.ERROR_ACTIVE
        self._rx_err = self._tx_err = 0
        self._bus: can.BusABC | None = None
        self._q: queue.Queue = queue.Queue(maxsize=rx_queue_size)
        self._stop = threading.Event()
        self._closed = False
        self._t0 = time.time()
        self._clock_offset: float | None = None  # for backends whose timestamps aren't Unix time
        self._next_poll = 0.0

        if wait_for_device:
            self._connect_loop(first=True)
        else:
            self._connect()
        self._thread = threading.Thread(target=self._run, name="can-link-rx", daemon=True)
        self._thread.start()

    @staticmethod
    def resolve_interface(interface: str | None) -> str:
        return default_interface() if interface in (None, "auto") else interface

    # ---- status ----------------------------------------------------------------------

    @property
    def driver(self):
        """The peakusb.PCANUSB underneath, when the interface is peakusb."""
        return getattr(self._bus, "driver", None)

    @property
    def connected(self) -> bool:
        drv = self.driver
        return self._bus is not None and (drv is None or drv.connected)

    @property
    def state(self) -> str:
        if self._bus is None:
            return "disconnected"
        drv = self.driver
        return drv.state if drv is not None else self._state

    @property
    def rx_errors(self) -> int:
        drv = self.driver
        return drv.rx_errors if drv is not None else self._rx_err

    @property
    def tx_errors(self) -> int:
        drv = self.driver
        return drv.tx_errors if drv is not None else self._tx_err

    @property
    def reconnects(self) -> int:
        drv = self.driver
        return self._reconnects + (drv.reconnects if drv is not None else 0)

    @property
    def dropped(self) -> int:
        drv = self.driver
        return self._dropped + (drv.dropped if drv is not None else 0)

    # ---- I/O -------------------------------------------------------------------------

    def recv(self, timeout: float | None = None, events: bool = True) -> P.Message | P.Event | None:
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
            try:
                item = self._q.get(timeout=remaining if remaining is not None else 0.5)
            except queue.Empty:
                if deadline is not None and time.monotonic() >= deadline:
                    return None
                if self._stop.is_set():
                    return None
                continue
            if events or isinstance(item, P.Message):
                return item

    def __iter__(self) -> Iterator[P.Message | P.Event]:
        while not (self._stop.is_set() and self._q.empty()):
            item = self.recv(timeout=0.5)
            if item is not None:
                yield item

    def send(self, arbitration_id: int, data: bytes | bytearray | list[int] = b"", *,
             is_extended: bool | None = None, is_remote: bool = False, dlc: int | None = None,
             single_shot: bool = False) -> None:
        if self.listen_only:
            raise CanError("adapter is in listen-only mode")
        bus = self._bus
        if bus is None:
            raise CanError("adapter disconnected")
        if is_extended is None:
            is_extended = arbitration_id > 0x7FF
        data = b"" if is_remote else bytes(data)
        try:
            msg = can.Message(arbitration_id=arbitration_id, data=data, is_extended_id=is_extended,
                              is_remote_frame=is_remote, dlc=dlc if dlc is not None else len(data))
            bus.send(msg, timeout=0.2)
        except (can.CanError, ValueError, OSError) as e:
            raise CanError(f"send failed: {e}") from e

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._stop.set()
        if self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=2)
        self._shutdown_bus()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # ---- internals -------------------------------------------------------------------

    def _put(self, item: P.Message | P.Event) -> None:
        try:
            self._q.put_nowait(item)
        except queue.Full:
            self._dropped += 1

    def _event(self, kind: str, detail: str, ts: float | None = None, state: str | None = None) -> None:
        self._put(P.Event(kind, detail, state=state or self.state, rx_err=self.rx_errors,
                          tx_err=self.tx_errors, timestamp=ts, host_time=time.time()))

    def _on_driver_event(self, ev: P.Event) -> None:
        # peakusb reports USB trouble here; bus state arrives as error frames instead
        if ev.kind in ("disconnected", "reconnected", "warning"):
            self._put(P.Event(ev.kind, ev.detail, state=ev.state, rx_err=ev.rx_err, tx_err=ev.tx_err,
                              timestamp=ev.host_time - self._t0, host_time=ev.host_time))

    def _connect(self) -> None:
        try:
            if self.factory is not None:
                bus = self.factory(self.timing, self.listen_only)
                adapter = bus.channel_info
            else:
                extra: dict = dict(self.bus_kwargs)
                if self.interface == "peakusb":
                    extra.update(on_event=self._on_driver_event, auto_reconnect=self.auto_reconnect)
                bus, adapter = _open(self.interface, self.channel, self.timing, self.listen_only, **extra)
        except can.CanError as e:
            raise CanError(str(e)) from e
        self._bus, self.adapter, self.last_error = bus, adapter, None
        self._state, self._rx_err, self._tx_err = P.ERROR_ACTIVE, 0, 0
        self._next_poll = 0.0

    def _connect_loop(self, first: bool = False) -> None:
        delay = 0.25
        while not self._stop.is_set():
            try:
                self._connect()
            except (CanError, OSError) as e:
                self.last_error = str(e)
                self._stop.wait(delay)
                delay = min(delay * 2, 2.0)
                continue
            if not first:
                self._reconnects += 1
                self._event("reconnected", f"{self.adapter} back online")
            return

    def _shutdown_bus(self) -> None:
        bus, self._bus = self._bus, None
        if bus is not None:
            try:
                bus.shutdown()
            except Exception:
                pass

    def _lost(self, why: str) -> None:
        self._shutdown_bus()
        self._event("disconnected", why, state="disconnected")
        if not self.auto_reconnect:
            self._stop.set()

    def _set_state(self, new: str, ts: float | None, rx: int | None = None, tx: int | None = None) -> None:
        if rx is not None:
            self._rx_err = rx
        if tx is not None:
            self._tx_err = tx
        if new != self._state:
            self._state = new
            self._put(P.Event("state", new, state=new, rx_err=self.rx_errors, tx_err=self.tx_errors,
                              timestamp=ts, host_time=time.time()))

    def _error_frame(self, msg: can.Message, ts: float) -> None:
        if self.interface == "pcan":
            return                      # PCAN-Basic error frames aren't SocketCAN-style; polled instead
        info = canerr.parse(msg.arbitration_id, bytes(msg.data))
        if info["overrun"]:
            self._put(P.Event("overrun", "CAN controller RX overrun: frames were lost",
                              state=self.state, timestamp=ts, host_time=time.time()))
        if info["state"] is not None:
            self._set_state(info["state"], ts, info["rx_err"], info["tx_err"])
        if info["restarted"]:
            self._put(P.Event("restarted", "left bus-off, back on the bus", state=self.state,
                              timestamp=ts, host_time=time.time()))

    def _poll(self) -> None:
        """Bus state and error counters from the OS, for interfaces that don't push them."""
        bus = self._bus
        if bus is None or self.driver is not None or self.factory is not None:
            return
        ts = time.time() - self._t0
        if self.interface == "socketcan":
            from . import linux
            st = linux.status(bus.channel)
            if st is None:
                self._lost(f"{bus.channel} disappeared (adapter unplugged?)")
                return
            if st["state"] in (P.ERROR_ACTIVE, P.ERROR_WARNING, P.ERROR_PASSIVE, P.BUS_OFF):
                self._set_state(st["state"], ts, st["rx_err"], st["tx_err"])
        elif self.interface == "pcan":
            try:
                code = int(getattr(bus.status(), "value", bus.status()))
            except Exception as e:
                self._lost(f"PCAN driver stopped answering ({e})")
                return
            if code & 0x10:
                new = P.BUS_OFF
            elif code & 0x40000:
                new = P.ERROR_PASSIVE
            elif code & (0x04 | 0x08):
                new = P.ERROR_WARNING
            elif code in (0, 0x01, 0x02, 0x20, 0x40):     # ok, or only queue conditions
                new = P.ERROR_ACTIVE
            else:
                self._lost(f"PCAN driver reports {bus.status_string() or hex(code)}")
                return
            self._set_state(new, ts)

    def _rel_time(self, stamp: float) -> float:
        """Seconds since open. pcan without the `uptime` package stamps from boot, not 1970."""
        now = time.time()
        if not stamp:
            return now - self._t0
        if self._clock_offset is None:
            self._clock_offset = 0.0 if abs(stamp - now) < 3600 else now - stamp
        return stamp + self._clock_offset - self._t0

    def _run(self) -> None:
        while not self._stop.is_set():
            bus = self._bus
            if bus is None:
                if self.auto_reconnect:
                    self._connect_loop()
                else:
                    self._stop.set()
                continue
            try:
                msg = bus.recv(timeout=0.1)
            except (can.CanError, OSError, ValueError) as e:
                self._lost(f"read failed: {e}")
                continue
            if msg is not None:
                ts = self._rel_time(msg.timestamp)
                if msg.is_error_frame:
                    self._error_frame(msg, ts)
                else:
                    self.rx_frames += 1
                    self._put(P.Message(arbitration_id=msg.arbitration_id, data=bytes(msg.data),
                                        is_extended=msg.is_extended_id, is_remote=msg.is_remote_frame,
                                        dlc=msg.dlc, timestamp=ts, host_time=time.time()))
            now = time.monotonic()
            if now >= self._next_poll:
                self._next_poll = now + POLL_S
                self._poll()
