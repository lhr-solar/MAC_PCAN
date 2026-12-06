"""PCAN-USB (USB PID 0x000C) wire protocol: command encoding and RX/TX packet codecs.

Pure functions/classes, no USB I/O, so they can be unit tested without hardware.

Protocol details were derived from the Linux kernel's peak_usb driver
(drivers/net/can/usb/peak_usb/pcan_usb.c, GPL-2.0, (C) PEAK-System Technik GmbH).
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field

VENDOR_ID = 0x0C72
PRODUCT_ID = 0x000C  # PCAN-USB (classic). FD family (0x0011..0x0014) uses a different protocol.

EP_CMD_OUT = 0x01
EP_CMD_IN = 0x81
EP_MSG_OUT = 0x02
EP_MSG_IN = 0x82

CMD_LEN = 16           # func, num, 14 arg bytes
CMD_ARGS_LEN = 14
RX_BUFFER_SIZE = 64
TX_BUFFER_SIZE = 64

# commands (func codes)
CMD_BITRATE = 1
CMD_SET_BUS = 3
CMD_DEVID = 4
CMD_SN = 6
CMD_REGISTER = 9
CMD_EXT_VCC = 10
CMD_ERR_FR = 11
CMD_LED = 12

# CMD_SET_BUS sub-numbers
BUS_XCVER = 2
BUS_SILENT_MODE = 3

# num field
GET = 1
SET = 2

SJA1000_MODE_NORMAL = 0x00
SJA1000_MODE_INIT = 0x01

# status/len byte of each RX record
SL_TIMESTAMP = 0x80
SL_INTERNAL = 0x40
SL_EXT_ID = 0x20
SL_RTR = 0x10
SL_DLC = 0x0F

TX_SRR = 0x01  # in the low bits of the shifted CAN id
TX_AT = 0x02   # single shot

# internal record types (func field)
REC_ERROR = 1
REC_ANALOG = 2
REC_BUSLOAD = 3
REC_TS = 4
REC_BUSEVT = 5

# REC_ERROR flags
ERR_TXFULL = 0x01
ERR_RXQOVR = 0x02
ERR_BUS_LIGHT = 0x04
ERR_BUS_HEAVY = 0x08
ERR_BUS_OFF = 0x10
ERR_RXQEMPTY = 0x20
ERR_QOVR = 0x40
ERR_TXQFULL = 0x80

# ask for rx/tx error counter notifications
ERR_FR_MASK = 0x02 | 0x04

MSG_TX_CAN = 2

TICK_S = 128 / 3 * 1e-6          # one timestamp tick = 42.667 us
WRAP_S = 0x10000 * TICK_S        # 16-bit counter wraps every ~2.796 s

# bus states
ERROR_ACTIVE = "error-active"
ERROR_WARNING = "error-warning"
ERROR_PASSIVE = "error-passive"
BUS_OFF = "bus-off"


class ProtocolError(Exception):
    pass


@dataclass(slots=True)
class Message:
    arbitration_id: int
    data: bytes = b""
    is_extended: bool = False
    is_remote: bool = False
    dlc: int = 0
    timestamp: float = 0.0   # adapter clock, seconds (continuous across reconnects)
    host_time: float = 0.0   # time.time() when the USB packet arrived

    def __str__(self) -> str:
        ident = f"{self.arbitration_id:08X}" if self.is_extended else f"     {self.arbitration_id:03X}"
        data = "RTR" if self.is_remote else " ".join(f"{b:02X}" for b in self.data)
        return f"{self.timestamp:12.6f}  {ident}  [{self.dlc}]  {data}"


@dataclass(slots=True)
class Event:
    """Non-frame notification: bus state change, overrun, disconnect, reconnect, restart."""
    kind: str                 # 'state' | 'overrun' | 'disconnected' | 'reconnected' | 'restarted' | 'warning'
    detail: str = ""
    state: str | None = None
    rx_err: int = 0
    tx_err: int = 0
    timestamp: float | None = None
    host_time: float = 0.0

    def __str__(self) -> str:
        ts = f"{self.timestamp:12.6f}" if self.timestamp is not None else " " * 12
        extra = f" (rx_err={self.rx_err}, tx_err={self.tx_err})" if self.kind == "state" else ""
        return f"{ts}  [{self.kind}] {self.detail}{extra}"


# ---- commands ------------------------------------------------------------------------

def encode_cmd(func: int, num: int, args: bytes = b"") -> bytes:
    if len(args) > CMD_ARGS_LEN:
        raise ValueError("command args too long")
    return bytes((func, num)) + args.ljust(CMD_ARGS_LEN, b"\0")


def cmd_set_bus(on: bool) -> bytes:
    return encode_cmd(CMD_SET_BUS, BUS_XCVER, bytes((1 if on else 0,)))


def cmd_set_silent(on: bool) -> bytes:
    return encode_cmd(CMD_SET_BUS, BUS_SILENT_MODE, bytes((1 if on else 0,)))


def cmd_sja1000_mode(mode: int) -> bytes:
    return encode_cmd(CMD_REGISTER, SET, bytes((0, mode)))


def cmd_bitrate(btr0: int, btr1: int) -> bytes:
    return encode_cmd(CMD_BITRATE, SET, bytes((btr1, btr0)))


def cmd_err_frames(mask: int) -> bytes:
    return encode_cmd(CMD_ERR_FR, SET, bytes((mask,)))


def cmd_ext_vcc(on: bool) -> bytes:
    return encode_cmd(CMD_EXT_VCC, SET, bytes((1 if on else 0,)))


def cmd_led(on: bool) -> bytes:
    return encode_cmd(CMD_LED, SET, bytes((1 if on else 0,)))


def cmd_get(func: int) -> bytes:
    return encode_cmd(func, GET)


# ---- TX ------------------------------------------------------------------------------

def encode_tx(arbitration_id: int, data: bytes = b"", *, is_extended: bool = False,
              is_remote: bool = False, dlc: int | None = None, single_shot: bool = False,
              counter: int = 0) -> bytes:
    if dlc is None:
        dlc = len(data)
    if not 0 <= dlc <= 8 or len(data) > 8:
        raise ValueError("classic CAN frames carry at most 8 data bytes")
    if is_extended and not 0 <= arbitration_id <= 0x1FFFFFFF:
        raise ValueError("extended id out of range")
    if not is_extended and not 0 <= arbitration_id <= 0x7FF:
        raise ValueError("standard id out of range (use is_extended=True for 29-bit ids)")

    buf = bytearray(TX_BUFFER_SIZE)
    buf[0] = MSG_TX_CAN
    buf[1] = 1  # one record
    sl = dlc & SL_DLC
    if is_remote:
        sl |= SL_RTR
    flags = TX_AT if single_shot else 0
    if is_extended:
        sl |= SL_EXT_ID
        struct.pack_into("<I", buf, 3, (arbitration_id << 3) | flags)
        p = 7
    else:
        struct.pack_into("<H", buf, 3, (arbitration_id << 5) | flags)
        p = 5
    buf[2] = sl
    if not is_remote:
        buf[p:p + len(data)] = data
    buf[TX_BUFFER_SIZE - 1] = counter & 0xFF
    return bytes(buf)


# ---- RX ------------------------------------------------------------------------------

@dataclass
class RxDecoder:
    """Stateful decoder for packets read from EP_MSG_IN.

    Keeps the 16-bit hardware timestamp unwrapped into a continuous clock. The host
    clock is used to count wraps the adapter can't tell us about (bus idle > 2.8 s).
    """
    time_offset: float = 0.0
    state: str = ERROR_ACTIVE
    rx_err: int = 0
    tx_err: int = 0
    _last16: int | None = field(default=None, repr=False)
    _last_host: float = field(default=0.0, repr=False)
    _ticks: int = field(default=0, repr=False)

    def reset(self, time_offset: float = 0.0) -> None:
        self.time_offset = time_offset
        self.state = ERROR_ACTIVE
        self.rx_err = self.tx_err = 0
        self._last16 = None
        self._ticks = 0

    @property
    def now(self) -> float:
        return self.time_offset + self._ticks * TICK_S

    def _unwrap(self, ts16: int, host: float) -> float:
        if self._last16 is None:
            self._ticks = 0
        else:
            d = (ts16 - self._last16) & 0xFFFF
            dt = host - self._last_host
            if d >= 0x8000 and dt < WRAP_S / 2:
                d -= 0x10000                       # small step backwards, not a ~1.4 s jump
            else:
                d += max(0, round((dt - d * TICK_S) / WRAP_S)) * 0x10000
            self._ticks += d
        self._last16 = ts16
        self._last_host = host
        return self.now

    def decode(self, buf: bytes, host_time: float) -> list[Message | Event]:
        n = len(buf)
        if n == 0:
            return []
        if n <= 2:
            raise ProtocolError(f"short USB packet ({n} bytes)")

        out: list[Message | Event] = []
        rec_cnt = buf[1]
        p = 2
        ts16 = 0
        prev8 = 0
        ts_idx = 0
        ts: float | None = None

        def need(k: int) -> None:
            if p + k > n:
                raise ProtocolError(f"truncated record at byte {p} (need {k}, have {n - p})")

        def read_ts() -> None:
            nonlocal p, ts16, prev8, ts_idx, ts
            if ts_idx == 0:                     # first record of the packet: 16-bit stamp
                need(2)
                ts16 = buf[p] | (buf[p + 1] << 8)
                prev8 = ts16 & 0xFF
                p += 2
            else:                               # following records: low byte only
                need(1)
                ts8 = buf[p]
                p += 1
                if ts8 < prev8:
                    ts16 = (ts16 + 0x100) & 0xFFFF
                ts16 = (ts16 & 0xFF00) | ts8
                prev8 = ts8
            ts_idx += 1
            ts = self._unwrap(ts16, host_time)

        for _ in range(rec_cnt):
            need(1)
            sl = buf[p]
            p += 1
            rec_len = sl & SL_DLC

            if sl & SL_INTERNAL:
                need(2)
                func, num = buf[p], buf[p + 1]
                p += 2
                ts = None
                if sl & SL_TIMESTAMP:
                    read_ts()

                if func == REC_ERROR:
                    out.extend(self._error(num, ts, host_time))
                elif func == REC_ANALOG:
                    rec_len = 2
                elif func == REC_BUSLOAD:
                    rec_len = 1
                elif func == REC_TS:
                    need(2)
                    self._unwrap(buf[p] | (buf[p + 1] << 8), host_time)
                elif func == REC_BUSEVT:
                    if num in (0x00, 0x80):     # error counters decreasing / increasing
                        need(3)
                        self.rx_err, self.tx_err = buf[p + 1], buf[p + 2]
                need(rec_len)
                p += rec_len
                continue

            # data frame
            if sl & SL_EXT_ID:
                need(4)
                raw = struct.unpack_from("<I", buf, p)[0]
                can_id = raw >> 3
                p += 4
            else:
                need(2)
                raw = struct.unpack_from("<H", buf, p)[0]
                can_id = raw >> 5
                p += 2
            read_ts()
            if sl & SL_RTR:
                data = b""
            else:
                need(rec_len)
                data = bytes(buf[p:p + min(rec_len, 8)])
                p += rec_len
                if raw & TX_SRR:
                    p += 1                       # self-reception carries a writer-id byte
            out.append(Message(arbitration_id=can_id, data=data, is_extended=bool(sl & SL_EXT_ID),
                               is_remote=bool(sl & SL_RTR), dlc=rec_len, timestamp=ts,
                               host_time=host_time))
        return out

    def _error(self, flags: int, ts: float | None, host: float) -> list[Event]:
        if flags == ERR_QOVR and self._last16 is None:
            return []                            # spurious before the first timestamp
        out = []
        if flags & ERR_RXQOVR:
            out.append(Event("overrun", "CAN controller RX overrun: frames were lost",
                             timestamp=ts, host_time=host))
        if flags & ERR_BUS_OFF:
            new = BUS_OFF
        elif flags & ERR_BUS_HEAVY:
            new = ERROR_PASSIVE if max(self.rx_err, self.tx_err) >= 128 else ERROR_WARNING
        elif flags & ERR_BUS_LIGHT:
            new = ERROR_WARNING
        else:
            new = ERROR_ACTIVE
        if new != self.state:
            self.state = new
            out.append(Event("state", new, state=new, rx_err=self.rx_err, tx_err=self.tx_err,
                             timestamp=ts, host_time=host))
        return out
