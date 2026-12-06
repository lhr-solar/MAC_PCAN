"""Hardware-free tests for peakusb. Run: python3 -m pytest tests/  (or python3 tests/test_peakusb.py)"""
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from peakusb import protocol as P  # noqa: E402
from peakusb.bittiming import BitTiming, calc, exact_rates, parse_bitrate, parse_timing  # noqa: E402


# ---- bit timing ----------------------------------------------------------------------

def test_standard_rates_are_exact_and_match_pcan_basic():
    # PCAN-Basic constants: 1M=0x0014, 500k=0x001C, 250k=0x011C, 125k=0x031C
    for rate, btr in ((1_000_000, 0x0014), (500_000, 0x001C), (250_000, 0x011C), (125_000, 0x031C)):
        ref = BitTiming.from_btr(btr)
        assert ref.bitrate == rate
        t = calc(rate)
        assert t.bitrate == rate, (rate, t)


def test_btr_roundtrip():
    t = BitTiming.from_btr(0x011F)
    assert (t.brp, t.tseg1, t.tseg2, t.sjw) == (2, 16, 2, 1)
    assert (t.btr0 << 8 | t.btr1) == 0x011F
    assert round(t.bitrate) == 210526


def test_208k_is_not_exact_and_old_setting_is_out_of_tolerance():
    old = BitTiming.from_btr(0x011F)
    assert abs(old.error(208_333.33)) > old.tolerance      # the original script's setting
    t = calc(208_333.33, sample_point=0.75)
    assert abs(t.error(208_333.33)) < t.tolerance          # best effort with max SJW fits the budget
    assert 208_333.33 not in [round(r, 2) for r in exact_rates(200e3, 220e3)]


def test_custom_timing_and_parsing():
    assert parse_bitrate("500k") == 500_000
    assert parse_bitrate("1M") == 1_000_000
    assert parse_bitrate("208.333k") == 208_333
    t = parse_timing("brp=2,tseg1=14,tseg2=4,sjw=4")
    assert t.nbt == 19 and t.sjw == 4


def test_timing_validation():
    for bad in (dict(brp=0, tseg1=1, tseg2=1), dict(brp=1, tseg1=17, tseg2=1),
                dict(brp=1, tseg1=4, tseg2=2, sjw=3)):
        try:
            BitTiming(**bad)
        except ValueError:
            continue
        raise AssertionError(f"accepted {bad}")


# ---- RX decoding ---------------------------------------------------------------------

def std_rec(can_id, data, ts=None, ts8=None):
    rec = bytes((len(data),)) + struct.pack("<H", can_id << 5)
    rec += struct.pack("<H", ts) if ts is not None else bytes((ts8,))
    return rec + bytes(data)


def ext_rec(can_id, data, ts8):
    return bytes((P.SL_EXT_ID | len(data),)) + struct.pack("<I", can_id << 3) + bytes((ts8,)) + bytes(data)


def test_decode_std_and_ext_with_8bit_timestamps():
    pkt = bytes((0, 3)) + std_rec(0x123, b"\xDE\xAD", ts=0x10F0) + ext_rec(0x18FF0001, b"\x01", ts8=0xF8) \
        + std_rec(0x7FF, b"", ts8=0x02)  # 0x02 < 0xF8 -> carries into 0x1102
    d = P.RxDecoder()
    out = d.decode(pkt, host_time=100.0)
    assert [m.arbitration_id for m in out] == [0x123, 0x18FF0001, 0x7FF]
    assert out[0].data == b"\xDE\xAD" and not out[0].is_extended
    assert out[1].is_extended and out[1].data == b"\x01"
    assert out[0].timestamp == 0.0
    assert abs(out[1].timestamp - 8 * P.TICK_S) < 1e-12
    assert abs(out[2].timestamp - (0x1102 - 0x10F0) * P.TICK_S) < 1e-12


def test_remote_frame():
    pkt = bytes((0, 1, P.SL_RTR | 4)) + struct.pack("<H", 0x55 << 5) + struct.pack("<H", 0)
    (m,) = P.RxDecoder().decode(pkt, 0.0)
    assert m.is_remote and m.dlc == 4 and m.data == b""


def test_timestamp_wrap_tracked_with_host_clock():
    d = P.RxDecoder()
    d.decode(bytes((0, 1)) + std_rec(1, b"", ts=0xFF00), 0.0)
    # 0x200 ticks later but after one extra full 16-bit wrap (host saw ~2.82 s pass)
    later = (0x200 + 0x10000) * P.TICK_S
    (m,) = d.decode(bytes((0, 1)) + std_rec(1, b"", ts=0x0100), later)
    assert abs(m.timestamp - later) < 1e-6


def test_error_records_and_counters():
    d = P.RxDecoder()
    d.decode(bytes((0, 1)) + std_rec(1, b"", ts=0), 0.0)  # first timestamp
    busevt = bytes((P.SL_INTERNAL | 3, P.REC_BUSEVT, 0x80, 0, 200, 140))  # rx=200 tx=140
    heavy = bytes((P.SL_INTERNAL, P.REC_ERROR, P.ERR_BUS_HEAVY))
    off = bytes((P.SL_INTERNAL, P.REC_ERROR, P.ERR_BUS_OFF | P.ERR_RXQOVR))
    out = d.decode(bytes((0, 3)) + busevt + heavy + off, 0.1)
    kinds = [(e.kind, e.state) for e in out]
    assert ("state", P.ERROR_PASSIVE) in kinds
    assert ("overrun", None) in kinds
    assert ("state", P.BUS_OFF) in kinds
    assert d.rx_err == 200 and d.tx_err == 140
    ok = bytes((P.SL_INTERNAL, P.REC_ERROR, 0))
    (e,) = d.decode(bytes((0, 1)) + ok, 0.2)
    assert e.state == P.ERROR_ACTIVE


def test_truncated_packet_raises():
    pkt = bytes((0, 1)) + std_rec(0x123, b"\x01\x02\x03", ts=0)[:-2]
    try:
        P.RxDecoder().decode(pkt, 0.0)
    except P.ProtocolError:
        return
    raise AssertionError("no ProtocolError")


# ---- TX encoding ---------------------------------------------------------------------

def test_encode_tx_matches_rx_layout():
    pkt = P.encode_tx(0x123, b"\x11\x22", counter=7)
    assert len(pkt) == 64 and pkt[0] == P.MSG_TX_CAN and pkt[1] == 1
    assert pkt[2] == 2 and struct.unpack_from("<H", pkt, 3)[0] >> 5 == 0x123
    assert pkt[5:7] == b"\x11\x22" and pkt[63] == 7
    ext = P.encode_tx(0x18FF0001, b"\xAA", is_extended=True)
    assert ext[2] == P.SL_EXT_ID | 1 and struct.unpack_from("<I", ext, 3)[0] >> 3 == 0x18FF0001
    assert ext[7] == 0xAA


def test_commands():
    assert P.cmd_bitrate(0x01, 0x1F) == bytes((1, 2, 0x1F, 0x01)) + bytes(12)
    assert P.cmd_set_bus(True)[:3] == bytes((3, 2, 1))
    assert len(P.cmd_get(P.CMD_SN)) == 16


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
