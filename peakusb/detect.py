"""Find a bus's bit rate by listening to it.

    from peakusb.detect import detect_bitrate
    found = detect_bitrate()            # tries 500k, 250k, 1M, 125k, ... ; found.bitrate or None

Each rate is tried in listen-only mode, where the adapter never transmits, acknowledges or sends
error flags, so this is safe on a running bus. At the wrong rate no frame survives the CRC check;
at the right one, frames arrive. Some node has to be transmitting for this to work.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from . import protocol as P
from .bittiming import calc
from .bus import CanError
from .link import Link

# The CiA 301 rates, most likely first, so a typical bus is found on the first or second try.
COMMON_RATES = (500_000, 250_000, 1_000_000, 125_000, 800_000, 100_000, 50_000, 20_000, 10_000)
ENOUGH = 3              # this many valid frames at one rate settles it
DWELL_S = 1.0           # how long to listen at each rate before moving on


@dataclass
class Detection:
    bitrate: float | None                                   # None: no frames at any rate
    frames: dict[float, int] = field(default_factory=dict)  # rate tried -> valid frames heard
    adapter: str | None = None

    def describe(self) -> str:
        if self.bitrate is not None:
            return f"{self.bitrate:,.0f} bit/s ({self.frames[self.bitrate]} frames heard)"
        return ("no frames at " + ", ".join(short_rate(r) for r in self.frames)
                + ". Is a node on the bus transmitting, and are CAN_H and CAN_L the right way round?")


def short_rate(rate: float) -> str:
    if rate % 1_000_000 == 0:
        return f"{rate / 1e6:g}M"
    return f"{rate / 1e3:g}k" if rate % 1000 == 0 else f"{rate:,.0f}"


def is_auto(bitrate: Any) -> bool:
    return isinstance(bitrate, str) and bitrate.strip().lower() in ("auto", "detect")


def detect_bitrate(rates: Iterable[float] = COMMON_RATES, *, dwell: float = DWELL_S,
                   interface: str = "auto", channel: str | None = None,
                   factory: Callable | None = None,
                   on_try: Callable[[float], None] | None = None,
                   stop: threading.Event | None = None, **bus_kwargs: Any) -> Detection:
    """Listen at each rate in turn; stop at the first with ENOUGH frames, else take the rate with
    the most. Raises CanError (e.g. DeviceNotFound) if the adapter can't be opened."""
    result = Detection(None)
    for rate in rates:
        if stop is not None and stop.is_set():
            break
        link = Link(timing=calc(rate), listen_only=True, interface=interface, channel=channel,
                    factory=factory, auto_reconnect=False, **bus_kwargs)
        result.adapter = link.adapter
        if on_try is not None:                      # open and listening at this rate
            on_try(rate)
        frames = 0
        try:
            deadline = time.monotonic() + dwell
            while frames < ENOUGH and not (stop is not None and stop.is_set()):
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                item = link.recv(timeout=min(left, 0.1))
                if isinstance(item, P.Message):
                    frames += 1
                elif isinstance(item, P.Event) and item.kind == "disconnected":
                    raise CanError(f"lost the adapter while detecting the bit rate: {item.detail}")
        finally:
            link.close()
        result.frames[rate] = frames
        if frames >= ENOUGH:
            result.bitrate = rate
            return result
    heard = {r: n for r, n in result.frames.items() if n}
    if heard:
        result.bitrate = max(heard, key=heard.__getitem__)
    return result
