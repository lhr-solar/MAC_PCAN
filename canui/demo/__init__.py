"""A simulated bus with the same interface as peakusb.PCANUSB, for trying the UI without hardware.

Frames follow demo.dbc. Sending PcCommand (0x300) with RequestMode changes the simulated
VCU state in VcuHeartbeat, so a round trip can be seen.
"""
from __future__ import annotations

import math
import queue
import random
import struct
import threading
import time
from pathlib import Path

from peakusb import Event, Message
from peakusb.bittiming import calc

DBC_PATH = Path(__file__).with_name("demo.dbc")


class DemoBus:
    def __init__(self, bitrate=500_000, *, timing=None, listen_only=False, **_):
        self.timing = timing or calc(bitrate)
        self.requested_bitrate = self.timing.bitrate
        self.listen_only = listen_only
        self.serial, self.hw_rev = 0x00D3_0000, 0
        self.reconnects = self.rx_frames = self.dropped = 0
        self.state, self.rx_errors, self.tx_errors = "error-active", 0, 0
        self.connected = True
        self._q: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._t0 = time.monotonic()
        self._vcu_state = 1
        self._alive = 0
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _now(self) -> float:
        return time.monotonic() - self._t0

    def _put(self, can_id, data, ext=False):
        self.rx_frames += 1
        self._q.put(Message(can_id, bytes(data), is_extended=ext, dlc=len(data),
                            timestamp=self._now(), host_time=time.time()))

    def _run(self):
        next_due = {"motor": 0.0, "pack": 0.0, "temps": 0.0, "hb": 0.0}
        warned = False
        while not self._stop.is_set():
            t = self._now()
            if t >= next_due["motor"]:
                next_due["motor"] = t + 0.010
                rpm = int(4200 + 2600 * math.sin(t / 3.1) + random.randint(-20, 20))
                torque = int(10 * (60 + 45 * math.sin(t / 3.1 + 0.6)))
                state = 2 if self._vcu_state == 2 else 1
                self._put(0x0A0, struct.pack("<HhBB", max(rpm, 0), torque, 40 + 52, state) + b"\0\0")
            if t >= next_due["pack"]:
                next_due["pack"] = t + 0.100
                v = int(100 * (398.0 - 6 * math.sin(t / 3.1)))
                a = int(10 * (85 + 60 * math.sin(t / 3.1 + 0.6)))
                soc = int(2 * max(20.0, 86.0 - t / 60))
                self._put(0x0B1, struct.pack("<HhB", v, a, soc) + b"\0\0\0")
            if t >= next_due["temps"]:
                next_due["temps"] = t + 0.500
                self._put(0x1F0, bytes((40 + 41, 40 + 33, 40 + 28, 40 + 35)))
            if t >= next_due["hb"]:
                next_due["hb"] = t + 1.000
                self._alive = (self._alive + 1) & 0xFF
                self._put(0x18FF50E5, bytes((self._alive, self._vcu_state)), ext=True)
            if not warned and t > 20:
                warned = True
                self.rx_errors = 96
                self.state = "error-warning"
                self._q.put(Event("state", "error-warning", state=self.state, rx_err=96, tx_err=0,
                                  timestamp=t, host_time=time.time()))
                threading.Timer(3.0, self._recover).start()
            time.sleep(0.002)

    def _recover(self):
        self.rx_errors, self.state = 0, "error-active"
        self._q.put(Event("state", "error-active", state=self.state, timestamp=self._now(), host_time=time.time()))

    # ---- PCANUSB interface ----
    def recv(self, timeout=None, events=True):
        try:
            item = self._q.get(timeout=timeout)
        except queue.Empty:
            return None
        if not events and isinstance(item, Event):
            return None
        return item

    def send(self, arbitration_id, data=b"", *, is_extended=None, is_remote=False, dlc=None, single_shot=False):
        if self.listen_only:
            from peakusb import CanError
            raise CanError("adapter is in listen-only mode")
        if arbitration_id == 0x300 and len(data) >= 4 and data[3] in (1, 2):
            self._vcu_state = data[3]

    @property
    def now(self) -> float:
        return self._now()

    def close(self):
        self._stop.set()
