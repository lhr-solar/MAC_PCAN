"""A simulated bus (a python-can Bus), for trying the UI without hardware.

Frames follow demo.dbc. Sending PcCommand (0x300) with RequestMode changes the simulated
VCU state in VcuHeartbeat, so a round trip can be seen. After 20 s it goes error-warning for
3 s, reported the way real adapters report it: as SocketCAN error frames.

The simulated bus runs at 500 kbit/s. At any other rate nothing decodes, as on a real bus: no
frames, and (unless listen-only) the error counters climb to error-passive. So --bitrate auto and
the page's "Detect automatically" can be tried here too.
"""
from __future__ import annotations

import math
import queue
import random
import struct
import threading
import time
from pathlib import Path

import can

from peakusb import canerr
from peakusb.bittiming import calc

DBC_PATH = Path(__file__).with_name("demo.dbc")
RATE = 500_000


class DemoBus(can.BusABC):
    def __init__(self, channel="demo", timing=None, listen_only=False, **kwargs):
        self.timing = timing or calc(500_000)
        self.listen_only = listen_only
        self.channel_info = "Simulated bus, no hardware"
        self._q: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._t0 = time.monotonic()
        self._vcu_state = 1
        self._alive = 0
        super().__init__(channel=channel, **kwargs)
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _now(self) -> float:
        return time.monotonic() - self._t0

    def _put(self, can_id, data, ext=False, err=False):
        self._q.put(can.Message(timestamp=time.time(), arbitration_id=can_id, data=bytes(data),
                                is_extended_id=ext, is_error_frame=err, dlc=len(data)))

    def _state(self, state, rx_err):
        can_id, data = canerr.state_frame(state, rx_err, 0)
        self._put(can_id, data, err=True)

    def _run(self):
        if abs(self.timing.bitrate - RATE) > RATE * 0.01:     # wrong rate: nothing gets through
            if not self.listen_only and not self._stop.wait(0.3):
                self._state("error-passive", 135)
            return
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
                self._state("error-warning", 96)
                threading.Timer(3.0, self._state, ("error-active", 0)).start()
            time.sleep(0.002)

    def _recv_internal(self, timeout):
        try:
            return self._q.get(timeout=timeout), False
        except queue.Empty:
            return None, False

    def send(self, msg, timeout=None):
        if self.listen_only:
            raise can.CanOperationError("adapter is in listen-only mode")
        data = bytes(msg.data)
        if msg.arbitration_id == 0x300 and len(data) >= 4 and data[3] in (1, 2):
            self._vcu_state = data[3]

    def shutdown(self):
        super().shutdown()
        self._stop.set()
