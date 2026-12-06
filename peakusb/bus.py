"""User-space PCAN-USB driver for macOS (libusb via pyusb). No MacCAN / PCBUSB needed.

    from peakusb import PCANUSB
    with PCANUSB(bitrate="500k") as bus:
        for msg in bus:
            print(msg)

A background thread reads the adapter. If the USB link drops or the adapter stops
answering (unplug, hub glitch, sleep/wake), the driver re-opens it and restores the
same configuration, then carries on. Bus-off is recovered automatically.
"""
from __future__ import annotations

import errno
import queue
import sys
import threading
import time
from typing import Callable, Iterator

try:
    import usb.core
    import usb.util
except ImportError as e:  # most often: a script run with a Python other than the one in .venv
    raise ImportError("pyusb is not installed for this Python. Run `python3 start.py` (Windows: "
                      "`py start.py`) in the MAC_PCAN folder; it sets everything up.") from e

from . import protocol as P
from .bittiming import BitTiming, calc, parse_bitrate

# libusb error codes (pyusb exposes them as USBError.backend_error_code)
LIBUSB_ERROR_IO = -1
LIBUSB_ERROR_ACCESS = -3
LIBUSB_ERROR_NO_DEVICE = -4
LIBUSB_ERROR_NOT_FOUND = -5
LIBUSB_ERROR_BUSY = -6
LIBUSB_ERROR_OVERFLOW = -8
LIBUSB_ERROR_PIPE = -9
LIBUSB_ERROR_NOT_SUPPORTED = -12   # Windows: another driver (PEAK's) owns the device

USB_TIMEOUT_MS = 1000
READ_POLL_MS = 100


class CanError(Exception):
    pass


class DeviceNotFound(CanError):
    pass


def _backend():
    """libusb backend: system/Homebrew libusb, else the copy bundled by `libusb-package`."""
    import usb.backend.libusb1 as libusb1
    be = libusb1.get_backend()
    if be is not None:
        return be
    for path in ("/opt/homebrew/lib/libusb-1.0.dylib", "/usr/local/lib/libusb-1.0.dylib"):
        be = libusb1.get_backend(find_library=lambda _n, p=path: p)
        if be is not None:
            return be
    try:
        import libusb_package
        be = libusb_package.get_libusb1_backend()
    except ImportError:
        be = None
    if be is None:
        raise CanError("libusb not found: run `python3 start.py --reinstall` (or `brew install libusb`)")
    return be


def list_devices() -> list[dict]:
    """PCAN-USB adapters currently on the bus (does not open them)."""
    out = []
    for d in usb.core.find(find_all=True, idVendor=P.VENDOR_ID, backend=_backend()):
        out.append({"product_id": d.idProduct, "bus": d.bus, "address": d.address,
                    "hw_rev": d.bcdDevice >> 8, "supported": d.idProduct == P.PRODUCT_ID})
    return out


class PCANUSB:
    """One PCAN-USB adapter (classic CAN).

    Args:
        bitrate:      e.g. 500000, "500k", "208333". Ignored if `timing` is given.
        sample_point: e.g. 0.875. Default follows CiA recommendations.
        timing:       explicit BitTiming (or BitTiming.from_btr(0x011F)) for full control.
        listen_only:  don't ACK or transmit (needs hw rev > 3).
        device_id:    pick the adapter whose PCAN device id matches (when several are plugged in).
        auto_reconnect: re-open the adapter after a USB failure instead of giving up.
        auto_restart: seconds to wait before leaving bus-off; None to stay bus-off.
        watchdog:     seconds without any USB traffic before the adapter is probed.
        on_event:     callback(Event), called from the reader thread.
    """

    def __init__(self, bitrate: int | float | str = 500_000, *, sample_point: float | None = None,
                 timing: BitTiming | None = None, listen_only: bool = False,
                 device_id: int | None = None, auto_reconnect: bool = True,
                 auto_restart: float | None = 0.1, watchdog: float = 3.0,
                 rx_queue_size: int = 100_000, wait_for_device: bool = False,
                 on_event: Callable[[P.Event], None] | None = None):
        self.requested_bitrate = parse_bitrate(bitrate) if timing is None else timing.bitrate
        self.timing = timing or calc(self.requested_bitrate, sample_point)
        self.listen_only = listen_only
        self.device_id = device_id
        self.auto_reconnect = auto_reconnect
        self.auto_restart = auto_restart
        self.watchdog = watchdog
        self.on_event = on_event

        self.serial: int | None = None
        self.hw_rev: int | None = None
        self.reconnects = 0
        self.rx_frames = 0
        self.dropped = 0

        self._backend = _backend()
        self._dev: usb.core.Device | None = None
        self._decoder = P.RxDecoder()
        self._q: queue.Queue = queue.Queue(maxsize=rx_queue_size)
        self._cmd_lock = threading.Lock()   # command OUT/IN pairs
        self._tx_lock = threading.Lock()    # message OUT + device teardown
        self._tx_counter = 0
        self._stop = threading.Event()
        self._closed = False
        self._restart_at: float | None = None
        self._last_ts = 0.0
        self._last_host = time.time()

        if wait_for_device:
            self._reconnect_loop(first=True)
        else:
            self._connect()
        self._thread = threading.Thread(target=self._run, name="pcan-usb-rx", daemon=True)
        self._thread.start()

    # ---- public API ------------------------------------------------------------------

    @property
    def state(self) -> str:
        return self._decoder.state if self._dev is not None else "disconnected"

    @property
    def rx_errors(self) -> int:
        return self._decoder.rx_err

    @property
    def tx_errors(self) -> int:
        return self._decoder.tx_err

    @property
    def connected(self) -> bool:
        return self._dev is not None

    def recv(self, timeout: float | None = None, events: bool = True) -> P.Message | P.Event | None:
        """Next frame (or Event, if events=True). None on timeout."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
            try:
                item = self._q.get(timeout=remaining if remaining is not None else 0.5)
            except queue.Empty:
                if deadline is not None and time.monotonic() >= deadline:
                    return None
                if self._stop.is_set() and self._q.empty():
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
        if is_extended is None:
            is_extended = arbitration_id > 0x7FF
        with self._tx_lock:
            if self._dev is None:
                raise CanError("adapter disconnected")
            pkt = P.encode_tx(arbitration_id, bytes(data), is_extended=is_extended,
                              is_remote=is_remote, dlc=dlc, single_shot=single_shot,
                              counter=self._tx_counter)
            self._tx_counter += 1
            try:
                self._dev.write(P.EP_MSG_OUT, pkt, timeout=USB_TIMEOUT_MS)
            except usb.core.USBError as e:
                raise CanError(f"send failed: {e}") from e

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._stop.set()
        if self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=2)
        with self._tx_lock:
            self._teardown(go_off_bus=True)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    # ---- device setup ----------------------------------------------------------------

    def _find(self) -> list[usb.core.Device]:
        devs = list(usb.core.find(find_all=True, idVendor=P.VENDOR_ID, backend=self._backend))
        ours = [d for d in devs if d.idProduct == P.PRODUCT_ID]
        if not ours:
            if devs:
                raise DeviceNotFound(f"found PEAK device(s) with product id "
                                     f"{', '.join(hex(d.idProduct) for d in devs)}, but only the "
                                     f"classic PCAN-USB (0x000c) is supported")
            raise DeviceNotFound("no PCAN-USB found (is it plugged in?)")
        return ours

    def _connect(self) -> None:
        last_err: Exception | None = None
        for dev in self._find():
            try:
                self._open(dev)
                return
            except (usb.core.USBError, CanError) as e:
                last_err = e
                self._dispose(dev)
        if isinstance(last_err, usb.core.USBError) and last_err.backend_error_code in (
                LIBUSB_ERROR_ACCESS, LIBUSB_ERROR_BUSY, LIBUSB_ERROR_NOT_SUPPORTED):
            if sys.platform == "win32":
                raise CanError("PCAN-USB is not usable through libusb: PEAK's Windows driver owns it. "
                               "Use interface 'pcan' (the default when PEAK's driver is installed), or "
                               "switch the adapter to WinUSB with Zadig")
            if sys.platform.startswith("linux"):
                raise CanError("no permission for the PCAN-USB, or another program has it. On Linux the "
                               "usual way is SocketCAN (interface 'socketcan'); for libusb, add a udev rule")
            raise CanError("PCAN-USB is in use by another program (old PCBUSB script still running?)")
        if isinstance(last_err, usb.core.USBError):
            raise CanError(f"could not open the PCAN-USB: {last_err}") from last_err
        raise last_err if last_err else DeviceNotFound("no matching PCAN-USB")

    def _open(self, dev: usb.core.Device) -> None:
        try:
            if dev.is_kernel_driver_active(0):   # Linux: peak_usb owns it (SocketCAN is the usual way)
                dev.detach_kernel_driver(0)
        except (NotImplementedError, usb.core.USBError):
            pass                                 # macOS / Windows: nothing to detach
        try:
            dev.get_active_configuration()
        except usb.core.USBError:
            dev.set_configuration()
        usb.util.claim_interface(dev, 0)
        for ep in (P.EP_CMD_OUT, P.EP_CMD_IN, P.EP_MSG_OUT, P.EP_MSG_IN):
            try:
                dev.clear_halt(ep)           # recover endpoints left stalled by a crashed session
            except usb.core.USBError:
                pass
        self._drain(dev, P.EP_CMD_IN)

        serial = int.from_bytes(self._query(dev, P.CMD_SN)[:4], "little")
        if self.device_id is not None:
            devid = self._query(dev, P.CMD_DEVID)[0]
            if devid != self.device_id:
                raise CanError(f"device id {devid} != wanted {self.device_id}")
        hw_rev = dev.bcdDevice >> 8
        if self.listen_only and hw_rev <= 3:
            raise CanError(f"listen-only needs PCAN-USB hw rev > 3 (this one is {hw_rev})")

        t = self.timing
        cmd = lambda c: self._cmd(dev, c)  # noqa: E731
        cmd(P.cmd_set_bus(False))
        cmd(P.cmd_sja1000_mode(P.SJA1000_MODE_INIT))
        cmd(P.cmd_bitrate(t.btr0, t.btr1))
        cmd(P.cmd_err_frames(P.ERR_FR_MASK))
        if hw_rev > 3:
            cmd(P.cmd_set_silent(self.listen_only))
        cmd(P.cmd_ext_vcc(False))
        self._drain(dev, P.EP_MSG_IN)        # discard frames buffered from a previous session
        cmd(P.cmd_set_bus(True))
        time.sleep(0.01)                     # adapter needs ~10 ms to come up

        gap = time.time() - self._last_host
        self._decoder.reset(time_offset=self._last_ts + gap if self._last_ts else 0.0)
        self._restart_at = None
        self.serial, self.hw_rev = serial, hw_rev
        self._dev = dev

    def _cmd(self, dev: usb.core.Device, pkt: bytes) -> None:
        with self._cmd_lock:
            dev.write(P.EP_CMD_OUT, pkt, timeout=USB_TIMEOUT_MS)

    def _query(self, dev: usb.core.Device, func: int) -> bytes:
        with self._cmd_lock:
            dev.write(P.EP_CMD_OUT, P.cmd_get(func), timeout=USB_TIMEOUT_MS)
            rsp = bytes(dev.read(P.EP_CMD_IN, P.CMD_LEN, timeout=USB_TIMEOUT_MS))
        if len(rsp) < P.CMD_LEN:
            raise CanError(f"short response to command {func}")
        return rsp[2:]

    @staticmethod
    def _drain(dev: usb.core.Device, ep: int) -> None:
        for _ in range(64):
            try:
                dev.read(ep, P.RX_BUFFER_SIZE, timeout=5)
            except usb.core.USBError:
                return

    def _dispose(self, dev: usb.core.Device) -> None:
        try:
            usb.util.release_interface(dev, 0)
        except Exception:
            pass
        try:
            usb.util.dispose_resources(dev)
        except Exception:
            pass

    def _teardown(self, go_off_bus: bool) -> None:
        dev, self._dev = self._dev, None
        if dev is None:
            return
        if go_off_bus:
            try:
                self._cmd(dev, P.cmd_set_bus(False))
                self._cmd(dev, P.cmd_sja1000_mode(P.SJA1000_MODE_INIT))
            except usb.core.USBError:
                pass
        self._dispose(dev)

    # ---- reader thread ---------------------------------------------------------------

    def _emit(self, item: P.Message | P.Event) -> None:
        if isinstance(item, P.Message):
            self.rx_frames += 1
        elif self.on_event is not None:
            try:
                self.on_event(item)
            except Exception:
                pass
        try:
            self._q.put_nowait(item)
        except queue.Full:
            self.dropped += 1

    def _event(self, kind: str, detail: str) -> None:
        self._emit(P.Event(kind, detail, state=self.state, timestamp=self._decoder.now if self._dev else None,
                           host_time=time.time()))

    def _lost(self, why: str) -> None:
        self._last_ts, self._last_host = self._decoder.now, time.time()
        with self._tx_lock:
            self._teardown(go_off_bus=False)
        self._event("disconnected", why)
        if not self.auto_reconnect:
            self._stop.set()

    def _reconnect_loop(self, first: bool = False) -> None:
        delay = 0.25
        while not self._stop.is_set():
            try:
                with self._tx_lock:
                    self._connect()
                if not first:
                    self.reconnects += 1
                    self._event("reconnected", f"PCAN-USB back online (serial {self.serial:08X})")
                return
            except (DeviceNotFound, CanError, usb.core.USBError):
                time.sleep(delay)
                delay = min(delay * 2, 2.0)

    def _run(self) -> None:
        buf = usb.util.create_buffer(P.RX_BUFFER_SIZE)
        last_rx = time.monotonic()
        io_errors = 0
        while not self._stop.is_set():
            dev = self._dev
            if dev is None:
                self._reconnect_loop()
                last_rx = time.monotonic()
                continue

            n = 0
            try:
                n = dev.read(P.EP_MSG_IN, buf, timeout=READ_POLL_MS)
                io_errors = 0
            except usb.core.USBTimeoutError:
                pass
            except usb.core.USBError as e:
                code = e.backend_error_code
                if code in (LIBUSB_ERROR_NO_DEVICE, LIBUSB_ERROR_NOT_FOUND) or e.errno == errno.ENODEV:
                    self._lost(f"USB device gone ({e})")
                    continue
                if code == LIBUSB_ERROR_PIPE:
                    try:
                        dev.clear_halt(P.EP_MSG_IN)
                    except usb.core.USBError:
                        self._lost(f"endpoint stalled and could not be cleared ({e})")
                    continue
                if code == LIBUSB_ERROR_OVERFLOW:
                    self._event("warning", "USB overflow: a packet was lost")
                    continue
                io_errors += 1
                if io_errors >= 3:
                    self._lost(f"repeated USB I/O errors ({e})")
                else:
                    time.sleep(0.01)
                continue

            now = time.time()
            if n:
                last_rx = time.monotonic()
                try:
                    items = self._decoder.decode(bytes(buf[:n]), now)
                except P.ProtocolError as e:
                    self._event("warning", f"malformed USB packet dropped: {e}")
                    items = []
                for item in items:
                    self._emit(item)
                    if isinstance(item, P.Event) and item.state == P.BUS_OFF and self.auto_restart is not None:
                        self._restart_at = time.monotonic() + self.auto_restart

            if self._restart_at is not None and time.monotonic() >= self._restart_at:
                self._restart_at = None
                try:
                    self._cmd(dev, P.cmd_set_bus(True))
                    time.sleep(0.01)
                    self._event("restarted", "left bus-off, back on the bus")
                except usb.core.USBError as e:
                    self._lost(f"bus-off restart failed ({e})")
                    continue

            if self.watchdog and time.monotonic() - last_rx > self.watchdog:
                try:
                    self._query(dev, P.CMD_SN)       # adapter still answering?
                    last_rx = time.monotonic()
                except (usb.core.USBError, CanError) as e:
                    self._lost(f"adapter stopped responding ({e})")
