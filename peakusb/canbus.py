"""python-can interface for the PCAN-USB over libusb: ``can.Bus(interface="peakusb")``.

Registered as a python-can plugin (entry point "can.interface"), so anything built on python-can
can use it: can.Notifier, can.Logger, cantools, can.viewer, your own scripts.

    import can
    with can.Bus(interface="peakusb", bitrate=500_000) as bus:
        bus.send(can.Message(arbitration_id=0x123, data=[1, 2, 3], is_extended_id=False))
        for msg in bus:
            print(msg)

Bus-state changes, controller overruns and bus-off restarts arrive as error frames
(msg.is_error_frame) in SocketCAN format, like on Linux. USB unplug and replug is handled
inside: the bus reconnects by itself. Pass on_event=callback to hear about it.

Timestamps come from the adapter's clock, offset so they read as Unix time.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Callable

import can

from . import canerr
from . import protocol as P
from .bittiming import BitTiming, calc, parse_bitrate
from .bus import PCANUSB, CanError, DeviceNotFound

log = logging.getLogger("can.peakusb")


def to_peak_timing(timing: Any) -> BitTiming:
    """A python-can BitTiming (8 MHz clock) or a peakusb BitTiming -> peakusb BitTiming."""
    if isinstance(timing, BitTiming):
        return timing
    if isinstance(timing, can.BitTimingFd):
        raise can.CanInterfaceNotImplementedError("the classic PCAN-USB cannot do CAN FD")
    if isinstance(timing, can.BitTiming):
        if timing.f_clock != 8_000_000:
            raise ValueError(f"PCAN-USB timing needs f_clock=8000000, got {timing.f_clock}")
        return BitTiming(brp=timing.brp, tseg1=timing.tseg1, tseg2=timing.tseg2, sjw=timing.sjw,
                         triple_sample=timing.nof_samples == 3)
    raise TypeError(f"unsupported timing {timing!r}")


def to_can_timing(t: BitTiming) -> can.BitTiming:
    return can.BitTiming(f_clock=8_000_000, brp=t.brp, tseg1=t.tseg1, tseg2=t.tseg2, sjw=t.sjw,
                         nof_samples=3 if t.triple_sample else 1)


class PeakUsbBus(can.BusABC):
    """Classic PCAN-USB (0c72:000c) through libusb. Works on macOS, Linux and Windows.

    Args:
        channel:      only used as a label; pick an adapter with device_id.
        bitrate:      e.g. 500000 or "500k". Rates the 8 MHz clock can't hit exactly are
                      rounded to the nearest it can (see peakusb.exact_rates).
        timing:       can.BitTiming(f_clock=8_000_000, ...) for exact control (overrides bitrate).
        sample_point: e.g. 0.875; default per CiA.
        listen_only:  never ACK or transmit. state=can.BusState.PASSIVE does the same.
        device_id:    PCAN device id, when several adapters are plugged in.
        auto_reconnect, auto_restart, wait_for_device, on_event: see peakusb.PCANUSB.
    """

    def __init__(self, channel: Any = None, can_filters=None, bitrate: Any = None,
                 timing: Any = None, sample_point: float | None = None, listen_only: bool = False,
                 device_id: int | None = None, auto_reconnect: bool = True,
                 auto_restart: float | None = 0.1, wait_for_device: bool = False,
                 on_event: Callable[[P.Event], None] | None = None, **kwargs: Any):
        if kwargs.pop("fd", False):
            raise can.CanInterfaceNotImplementedError("the classic PCAN-USB cannot do CAN FD")
        if kwargs.pop("state", None) is can.BusState.PASSIVE:
            listen_only = True
        if kwargs.pop("receive_own_messages", False):
            log.warning("peakusb: receive_own_messages is not supported; ignoring it")
        if timing is not None:
            t = to_peak_timing(timing)
        else:
            t = calc(parse_bitrate(bitrate if bitrate is not None else 500_000), sample_point)
        try:
            self.driver = PCANUSB(timing=t, listen_only=listen_only, device_id=device_id,
                                  auto_reconnect=auto_reconnect, auto_restart=auto_restart,
                                  wait_for_device=wait_for_device, on_event=on_event)
        except DeviceNotFound as e:
            raise can.CanInitializationError(str(e)) from e
        except CanError as e:
            raise can.CanInitializationError(str(e)) from e
        self.listen_only = listen_only
        self._offset: float | None = None    # Unix time minus adapter time
        self.channel_info = f"PCAN-USB {self.driver.serial:08X}" if self.driver.serial is not None \
            else "PCAN-USB"
        self.channel = channel if channel is not None else "peakusb"
        super().__init__(channel=self.channel, can_filters=can_filters, **kwargs)

    # ---- python-can API --------------------------------------------------------------

    @property
    def state(self) -> can.BusState:
        if self.driver.state == P.BUS_OFF:
            return can.BusState.ERROR
        return can.BusState.PASSIVE if self.listen_only else can.BusState.ACTIVE

    @property
    def protocol(self) -> can.CanProtocol:
        return can.CanProtocol.CAN_20

    def _unix_time(self, adapter_ts: float | None, host_time: float) -> float:
        if adapter_ts is None:
            return host_time
        if self._offset is None:
            self._offset = host_time - adapter_ts
        return self._offset + adapter_ts

    def _recv_internal(self, timeout: float | None):
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
            item = self.driver.recv(timeout=remaining)
            if item is None:
                return None, False
            if isinstance(item, P.Message):
                return can.Message(
                    timestamp=self._unix_time(item.timestamp, item.host_time),
                    arbitration_id=item.arbitration_id, is_extended_id=item.is_extended,
                    is_remote_frame=item.is_remote, dlc=item.dlc, data=item.data,
                    channel=self.channel, is_rx=True), False
            frame = None
            if item.kind == "state":
                frame = canerr.state_frame(item.state, item.rx_err, item.tx_err)
            elif item.kind == "overrun":
                frame = canerr.overrun_frame()
            elif item.kind == "restarted":
                frame = canerr.restarted_frame()
            if frame is not None:
                can_id, data = frame
                return can.Message(timestamp=self._unix_time(item.timestamp, item.host_time),
                                   arbitration_id=can_id, is_extended_id=False,
                                   is_error_frame=True, dlc=8, data=data, channel=self.channel), False
            log.info("peakusb: %s: %s", item.kind, item.detail)   # USB disconnects and the like
            if deadline is not None and time.monotonic() >= deadline:
                return None, False

    def send(self, msg: can.Message, timeout: float | None = None) -> None:
        if msg.is_error_frame:
            raise can.CanOperationError("the PCAN-USB cannot send error frames")
        if msg.is_fd:
            raise can.CanOperationError("the classic PCAN-USB cannot send CAN FD frames")
        try:
            self.driver.send(msg.arbitration_id, bytes(msg.data), is_extended=msg.is_extended_id,
                             is_remote=msg.is_remote_frame, dlc=msg.dlc)
        except CanError as e:
            raise can.CanOperationError(str(e)) from e
        except ValueError as e:
            raise can.CanOperationError(str(e)) from e

    def shutdown(self) -> None:
        if self._is_shutdown:
            return
        super().shutdown()
        self.driver.close()

    @staticmethod
    def _detect_available_configs():
        try:
            from .bus import list_devices
            devs = [d for d in list_devices() if d["supported"]]
        except Exception:
            return []
        return [{"interface": "peakusb", "channel": f"usb{i}"} for i, _ in enumerate(devs)]
