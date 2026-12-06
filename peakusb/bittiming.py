"""CAN bit-timing for the PCAN-USB (SJA1000-style controller, fixed 8 MHz CAN clock).

    bit rate     = CLOCK_HZ / (brp * nbt)
    nbt (tq/bit) = 1 (sync) + tseg1 + tseg2
    sample point = (1 + tseg1) / nbt
"""
from __future__ import annotations

import re
from dataclasses import dataclass

CLOCK_HZ = 8_000_000  # 16 MHz crystal / 2

BRP_MIN, BRP_MAX = 1, 64
TSEG1_MIN, TSEG1_MAX = 1, 16
TSEG2_MIN, TSEG2_MAX = 1, 8
SJW_MIN, SJW_MAX = 1, 4
NBT_MIN = 8   # fewer tq than this gives very coarse sample-point control
NBT_MAX = 1 + TSEG1_MAX + TSEG2_MAX  # 25


@dataclass(frozen=True)
class BitTiming:
    brp: int
    tseg1: int
    tseg2: int
    sjw: int = 1
    triple_sample: bool = False

    def __post_init__(self):
        for name, lo, hi in (("brp", BRP_MIN, BRP_MAX), ("tseg1", TSEG1_MIN, TSEG1_MAX),
                             ("tseg2", TSEG2_MIN, TSEG2_MAX), ("sjw", SJW_MIN, SJW_MAX)):
            v = getattr(self, name)
            if not lo <= v <= hi:
                raise ValueError(f"{name}={v} out of range [{lo}..{hi}] for PCAN-USB")
        if self.sjw > min(self.tseg1, self.tseg2):
            raise ValueError(f"sjw={self.sjw} must be <= min(tseg1, tseg2)")

    # ---- derived values ---------------------------------------------------------
    @property
    def nbt(self) -> int:
        return 1 + self.tseg1 + self.tseg2

    @property
    def bitrate(self) -> float:
        return CLOCK_HZ / (self.brp * self.nbt)

    @property
    def sample_point(self) -> float:
        return (1 + self.tseg1) / self.nbt

    @property
    def tolerance(self) -> float:
        """Max relative clock mismatch between two nodes this timing survives (ISO 11898-1).

        Conservative: tseg1 is treated as phase_seg1 (the SJA1000 doesn't split prop/phase1).
        Assumes the other node's timing is at least as tolerant.
        """
        ps = min(self.tseg1, self.tseg2)
        return min(self.sjw / (10 * self.nbt), ps / (13 * self.nbt - self.tseg2))

    @property
    def btr0(self) -> int:
        return ((self.brp - 1) & 0x3F) | (((self.sjw - 1) & 0x3) << 6)

    @property
    def btr1(self) -> int:
        return ((self.tseg1 - 1) & 0xF) | (((self.tseg2 - 1) & 0x7) << 4) | (0x80 if self.triple_sample else 0)

    @classmethod
    def from_btr(cls, btr0btr1: int) -> "BitTiming":
        """From a PCAN-Basic style 16-bit BTR0BTR1 value (e.g. 0x001C = 500k)."""
        btr0, btr1 = (btr0btr1 >> 8) & 0xFF, btr0btr1 & 0xFF
        return cls(brp=(btr0 & 0x3F) + 1, sjw=((btr0 >> 6) & 0x3) + 1,
                   tseg1=(btr1 & 0xF) + 1, tseg2=((btr1 >> 4) & 0x7) + 1,
                   triple_sample=bool(btr1 & 0x80))

    def error(self, target: float) -> float:
        return (self.bitrate - target) / target

    def describe(self, target: float | None = None) -> str:
        s = (f"{self.bitrate:,.0f} bit/s  BRP={self.brp} TSEG1={self.tseg1} TSEG2={self.tseg2} "
             f"SJW={self.sjw}  ({self.nbt} tq, sample point {self.sample_point:.1%}, "
             f"BTR0BTR1=0x{self.btr0:02X}{self.btr1:02X})")
        if target is not None and abs(self.error(target)) > 1e-9:
            s += f"\n  ! {self.error(target):+.3%} off the requested {target:,.0f} bit/s"
        s += f"\n  tolerates up to {self.tolerance:.2%} clock mismatch between nodes"
        return s


def default_sample_point(bitrate: float) -> float:
    """CiA 301 recommendations (same defaults the Linux CAN stack uses)."""
    if bitrate > 800_000:
        return 0.75
    if bitrate > 500_000:
        return 0.80
    return 0.875


def calc(bitrate: float, sample_point: float | None = None, sjw: int | None = None) -> BitTiming:
    """Best timing for a bit rate: smallest rate error, then closest sample point, then most tq."""
    if bitrate <= 0:
        raise ValueError("bitrate must be positive")
    sp = sample_point if sample_point is not None else default_sample_point(bitrate)
    if not 0.5 <= sp < 1.0:
        raise ValueError("sample point must be in [0.5, 1.0)")

    best, best_key = None, None
    for brp in range(BRP_MIN, BRP_MAX + 1):
        for nbt in range(NBT_MIN, NBT_MAX + 1):
            tseg2 = min(max(round(nbt * (1 - sp)), TSEG2_MIN), TSEG2_MAX)
            tseg1 = nbt - 1 - tseg2
            if not TSEG1_MIN <= tseg1 <= TSEG1_MAX:
                continue
            rate = CLOCK_HZ / (brp * nbt)
            key = (round(abs(rate - bitrate) / bitrate, 9), round(abs((1 + tseg1) / nbt - sp), 4), -nbt)
            if best_key is None or key < best_key:
                best_key, best = key, (brp, tseg1, tseg2)

    if best is None:
        raise ValueError(f"no PCAN-USB timing for {bitrate} bit/s")
    brp, tseg1, tseg2 = best
    if sjw is None:
        sjw = min(SJW_MAX, tseg1, tseg2)  # max SJW = max resync tolerance
    return BitTiming(brp=brp, tseg1=tseg1, tseg2=tseg2, sjw=sjw)


def exact_rates(lo: float, hi: float) -> list[float]:
    """All bit rates the PCAN-USB can produce exactly within [lo, hi]."""
    rates = {CLOCK_HZ / (brp * nbt)
             for brp in range(BRP_MIN, BRP_MAX + 1)
             for nbt in range(NBT_MIN, NBT_MAX + 1)}
    return sorted(r for r in rates if lo <= r <= hi)


def parse_bitrate(text: str | int | float) -> float:
    """'500k', '1M', '208333', '208.333k', 250000 -> bits/s."""
    if isinstance(text, (int, float)):
        return float(text)
    m = re.fullmatch(r"\s*([0-9]*\.?[0-9]+)\s*([kKmM]?)\s*(?:bit/?s|bps)?\s*", text)
    if not m:
        raise ValueError(f"can't parse bit rate {text!r}")
    return float(m.group(1)) * {"": 1, "k": 1e3, "K": 1e3, "m": 1e6, "M": 1e6}[m.group(2)]


def parse_timing(text: str) -> BitTiming:
    """'brp=2,tseg1=14,tseg2=4,sjw=4' -> BitTiming."""
    fields = {}
    for part in text.split(","):
        k, _, v = part.partition("=")
        fields[k.strip().lower()] = int(v.strip(), 0)
    unknown = set(fields) - {"brp", "tseg1", "tseg2", "sjw"}
    if unknown or not {"brp", "tseg1", "tseg2"} <= set(fields):
        raise ValueError("timing must look like brp=2,tseg1=14,tseg2=4[,sjw=4]")
    fields.setdefault("sjw", min(SJW_MAX, fields["tseg1"], fields["tseg2"]))
    return BitTiming(**fields)
