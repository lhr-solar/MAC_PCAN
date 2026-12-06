# PCAN-USB on macOS without MacCAN

`peakusb/` is a pure-Python driver for the **classic PCAN-USB** (USB id `0c72:000c`). It talks to
the adapter directly over libusb, so the MacCAN `libPCBUSB` library isn't needed.

## Setup

```sh
pip3 install pyusb libusb-package
```

Close any script still using PCBUSB first: only one program can hold the adapter.

## Command line

```sh
python3 canrecv.py                          # 500 kbit/s
python3 canrecv.py --bitrate 250k
python3 canrecv.py --bitrate 208333         # any rate; prints the error and tolerance
python3 canrecv.py --timing brp=2,tseg1=13,tseg2=5,sjw=4
python3 canrecv.py --btr 0x011F             # old PCAN-Basic BTR0BTR1 value
python3 canrecv.py --rates 150k:300k        # rates the PCAN-USB can hit exactly
python3 canrecv.py --listen-only --log run.csv
python3 canrecv.py --send 123#DEADBEEF
```

Events (bus state changes, overruns, disconnects, reconnects) go to stderr and the CSV log.

## Monitor UI

```sh
pip3 install cantools        # for DBC decoding; the UI works on raw frames without it
python3 -m canui --bitrate 500k
python3 -m canui --demo      # simulated bus, no hardware
```

Opens http://127.0.0.1:8710. It shows live frames by ID and as a trace, the bus state and
error counters, and lets you send frames, once or on a repeat, raw or encoded from the DBC.

**DBC files.** Every `*.dbc` in this folder is a candidate; the ones in use are ticked under the
**DBC** button and remembered in `.canui.json`. To move to a new DBC, do any one of:

- drag the `.dbc` onto the page (or pick it in the DBC dialog). It is copied into this folder;
- save it into this folder;
- edit the file in use, and it reloads within a second.

A file with a new name switches off any file that defines the same message IDs, so
`DAqCAN_v2.dbc` replaces `DAqCAN_FINAL.dbc` and `link_test.dbc` stays on. If a save does not
parse, the monitor keeps decoding with the last version that loaded and shows the error.

**Board test.** `link_test.dbc` describes the frames of
`2027-Firmware/firmware/platform/tests/Src/pcan_link_test.c` (FDCAN3, 500 kbit/s): a 0x100
heartbeat every 100 ms, 0x101 status every second, 0x200 echoed back as 0x201, and 0x202 to set
the LED.

## In your own code

```python
from peakusb import PCANUSB, Message

with PCANUSB(bitrate="500k") as bus:
    bus.send(0x123, b"\x01\x02")
    for item in bus:                 # Message or Event
        if isinstance(item, Message):
            print(item.arbitration_id, item.data, item.timestamp)
```

`bus.recv(timeout=1.0, events=False)` returns only frames.

## What it does differently from PCBUSB

- **Reconnects by itself.** If the adapter drops off USB, stops answering for 3 s, or the Mac
  sleeps, the driver re-opens it with the same settings. Timestamps continue from where they stopped.
- **Leaves bus-off by itself** after 100 ms (`auto_restart=None` turns this off).
- **Any bit timing.** Set BRP/TSEG1/TSEG2/SJW directly, or give a bit rate and the driver picks
  the timing with the maximum SJW (the most clock tolerance).

## Limits

- The PCAN-USB's CAN clock is fixed at 8 MHz, so a rate is exact only if
  8 MHz / (BRP × tq) equals it. **208.333 kbit/s is not achievable.** The closest is 210.526 kbit/s
  (+1.05%), which works only with SJW=4 and crystal oscillators on both ends. Set the STM32 to a
  rate from `--rates` instead (at an 80 MHz FDCAN clock: 500k = prescaler 10, 16 tq;
  250k = prescaler 20, 16 tq).
- Classic CAN only. The PCAN-USB FD / Pro FD use a different USB protocol.
- The USB protocol was taken from the Linux kernel's `peak_usb` driver (GPL-2.0).

## Tests

```sh
python3 tests/test_peakusb.py
```

These tests cover bit timing and packet encoding/decoding without hardware.
