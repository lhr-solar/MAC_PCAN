"""SocketCAN-format error frames (linux/can/error.h), the de facto standard in python-can.

The Linux kernel reports bus-state changes this way, and the peakusb python-can interface
produces the same frames, so one parser covers both.
"""
from __future__ import annotations

from .protocol import BUS_OFF, ERROR_ACTIVE, ERROR_PASSIVE, ERROR_WARNING

# error class, in the arbitration id
CAN_ERR_TX_TIMEOUT = 0x001
CAN_ERR_LOSTARB = 0x002
CAN_ERR_CRTL = 0x004
CAN_ERR_PROT = 0x008
CAN_ERR_TRX = 0x010
CAN_ERR_ACK = 0x020
CAN_ERR_BUSOFF = 0x040
CAN_ERR_BUSERROR = 0x080
CAN_ERR_RESTARTED = 0x100
CAN_ERR_CNT = 0x200            # data[6]/data[7] hold the tx/rx error counters (Linux 6.2+)

# controller status, data[1]
CAN_ERR_CRTL_RX_OVERFLOW = 0x01
CAN_ERR_CRTL_TX_OVERFLOW = 0x02
CAN_ERR_CRTL_RX_WARNING = 0x04
CAN_ERR_CRTL_TX_WARNING = 0x08
CAN_ERR_CRTL_RX_PASSIVE = 0x10
CAN_ERR_CRTL_TX_PASSIVE = 0x20
CAN_ERR_CRTL_ACTIVE = 0x40


def state_frame(state: str, rx_err: int, tx_err: int) -> tuple[int, bytes]:
    """(arbitration id, 8 data bytes) of the error frame announcing a new bus state."""
    data = bytearray(8)
    data[6], data[7] = min(tx_err, 255), min(rx_err, 255)
    if state == BUS_OFF:
        return CAN_ERR_BUSOFF | CAN_ERR_CNT, bytes(data)
    rx_side = rx_err >= tx_err
    if state == ERROR_PASSIVE:
        data[1] = CAN_ERR_CRTL_RX_PASSIVE if rx_side else CAN_ERR_CRTL_TX_PASSIVE
    elif state == ERROR_WARNING:
        data[1] = CAN_ERR_CRTL_RX_WARNING if rx_side else CAN_ERR_CRTL_TX_WARNING
    else:
        data[1] = CAN_ERR_CRTL_ACTIVE
    return CAN_ERR_CRTL | CAN_ERR_CNT, bytes(data)


def overrun_frame() -> tuple[int, bytes]:
    return CAN_ERR_CRTL, bytes((0, CAN_ERR_CRTL_RX_OVERFLOW, 0, 0, 0, 0, 0, 0))


def restarted_frame() -> tuple[int, bytes]:
    return CAN_ERR_RESTARTED, bytes(8)


def parse(can_id: int, data: bytes) -> dict:
    """What an error frame says: {'state', 'rx_err', 'tx_err', 'overrun', 'restarted', 'other'}.

    'state' is None when the frame doesn't announce a state; counters are None when absent.
    """
    d = bytes(data).ljust(8, b"\0")
    out = {"state": None, "rx_err": None, "tx_err": None, "overrun": False, "restarted": False,
           "other": []}
    if can_id & CAN_ERR_CNT:
        out["tx_err"], out["rx_err"] = d[6], d[7]
    if can_id & CAN_ERR_BUSOFF:
        out["state"] = BUS_OFF
    elif can_id & CAN_ERR_CRTL:
        ctrl = d[1]
        if ctrl & (CAN_ERR_CRTL_RX_PASSIVE | CAN_ERR_CRTL_TX_PASSIVE):
            out["state"] = ERROR_PASSIVE
        elif ctrl & (CAN_ERR_CRTL_RX_WARNING | CAN_ERR_CRTL_TX_WARNING):
            out["state"] = ERROR_WARNING
        elif ctrl & CAN_ERR_CRTL_ACTIVE:
            out["state"] = ERROR_ACTIVE
        out["overrun"] = bool(ctrl & (CAN_ERR_CRTL_RX_OVERFLOW | CAN_ERR_CRTL_TX_OVERFLOW))
    if can_id & CAN_ERR_RESTARTED:
        out["restarted"] = True
        out["state"] = out["state"] or ERROR_ACTIVE
    for bit, name in ((CAN_ERR_TX_TIMEOUT, "tx timeout"), (CAN_ERR_LOSTARB, "lost arbitration"),
                      (CAN_ERR_PROT, "protocol error"), (CAN_ERR_TRX, "transceiver error"),
                      (CAN_ERR_ACK, "no ACK"), (CAN_ERR_BUSERROR, "bus error")):
        if can_id & bit:
            out["other"].append(name)
    return out
