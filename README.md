# MAC_PCAN

Read and send CAN frames on a Mac with a **PCAN-USB** adapter. No MacCAN, no PCBUSB, no driver to
install: it talks to the adapter directly over USB.

You get:

- **A CAN monitor in your browser**: live frames, decoding with DBC files, bus health, and a form
  to send frames.
- **`canrecv.py`**: the same thing on the command line, with CSV logging.
- **`bustest.py`**: a pass/fail test of the CAN link to a dev board.

> Works with the **classic PCAN-USB** (the grey one, USB id `0c72:000c`). It does **not** work with
> the PCAN-USB FD or Pro FD, and it can't read CAN FD frames.

---

## 1. Set up (once)

You need a Mac with Python 3.9 or newer (`python3 --version`).

```sh
git clone https://github.com/lhr-solar/MAC_PCAN.git
cd MAC_PCAN
pip3 install -r requirements.txt
```

## 2. Wire it up

| PCAN-USB (DB9) | Your board |
|---|---|
| pin 7 | CAN_H |
| pin 2 | CAN_L |
| pin 3 | GND |

The bus needs a **120 Ω resistor at each end** (60 Ω between CAN_H and CAN_L with the power
off). On a bench with just the adapter and one board, that means one at the board and one at the
adapter end.

Plug the PCAN-USB into the Mac and check that it's found:

```sh
python3 canrecv.py --list
```

## 3. Open the monitor

```sh
python3 -m canui --bitrate 500k
```

Your browser opens http://127.0.0.1:8710. Set `--bitrate` to whatever the bus runs at. Every node on
the bus must use the same rate, or nothing will decode.

No hardware with you? `python3 -m canui --demo` runs a simulated bus so you can try the page.

### Reading the screen

**Top bar**

| Item | What it tells you |
|---|---|
| **Bus** | Health of the connection; see the table below. |
| **Bit rate** | The rate the adapter is actually running at, and how far it is from the one you asked for. |
| **Frames per second** / **Bus load** | How busy the bus is. |
| **Error counters** | The adapter's receive (rx) and transmit (tx) error counts. Both should stay at 0. |

**Bus state**

| Shows | Meaning | What to do |
|---|---|---|
| **OK · error active** (green) | Healthy. ("Error active" is the official CAN name for the normal state.) | Nothing. |
| **Error warning** | 96 or more errors counted. | Check the bit rate, wiring and termination. |
| **Error passive** | 128 or more errors. | Same as above. |
| **Bus-off** | Too many errors; the adapter left the bus. It rejoins on its own after 100 ms. | Usually the wrong bit rate or no termination. |
| **Disconnected** | The adapter dropped off USB. It reconnects on its own. | Check the cable. |

A board resetting or being flashed in the middle of a frame also adds a few errors. That's normal
and they count back down.

**Tabs**

- **By ID**: one row per CAN ID with the latest data, decoded signals, period and count. Click a
  row to expand it.
- **Trace**: every frame in order.
- **Bus events**: state changes, adapter drop-outs and reconnects.

**Sending:** use the panel on the right. Enter raw bytes, or pick a message from the DBC and fill in
its signals. Send once, or repeat every N ms.

**Record** saves everything to a CSV in `logs/`.

### DBC files (decoding)

Every `.dbc` file in this folder is loaded. Choose which ones are in use with the **DBC files**
button. To add or update one:

- drag the `.dbc` onto the page, **or**
- save it into this folder.

If you edit a DBC that's in use, the monitor reloads it within a second, without a restart. If a
new file defines the same IDs as an old one, the new one replaces it.

The car's own DBC isn't kept in this repo. Copy it into this folder.

`link_test.dbc` decodes the dev board test firmware (see section 5).

---

## 4. Command line

```sh
python3 canrecv.py --bitrate 500k                 # print every frame
python3 canrecv.py --bitrate 500k --log run1.csv  # also save to CSV
python3 canrecv.py --send 123#DEADBEEF            # send a frame (ID 0x123), then keep listening
python3 canrecv.py --rates 150k:600k              # list the bit rates the adapter can hit exactly
python3 canrecv.py --help                         # everything else
```

Press Ctrl-C to stop.

---

## 5. Testing a dev board (STM32 + 2027-Firmware)

You only need this to check a board's CAN hardware. It needs the
[2027-Firmware](https://github.com/lhr-solar/2027-Firmware) repo cloned **next to** this one (the folder layout
has to be `…/2027-Firmware` and `…/MAC_PCAN`), and Nix installed for its build tools.

1. Flash the test firmware:
   ```sh
   ./flash_board.sh
   ```
   When it asks: flip the board's boot switch to **BOOT** and press **reset**. When it's done, flip
   the switch back to **NORMAL** (otherwise the next reset starts the bootloader instead).
2. Close the monitor if it's open (see the first troubleshooting row), then run the test:
   ```sh
   python3 bustest.py
   ```
   It takes about 15 seconds and prints PASS/FAIL for each check: heartbeat, echo, full bus load,
   error counters, LEDs and the board's clock.

Other tests: `./flash_board.sh can_fd` flashes `can_fd_test.c`, which sends `CAN_FD_Test` (ID
0x002) every 100 ms at 208.333 kbit/s. Watch it with `python3 -m canui --bitrate 208333`.

---

## Troubleshooting

| Problem | Fix |
|---|---|
| `PCAN-USB is in use by another program` | Only one program can use the adapter at a time. Close the other monitor, `canrecv.py`, `bustest.py` or old PCBUSB script. |
| `no PCAN-USB found` | Plug it in (try another port or cable), then run `python3 canrecv.py --list`. |
| `libusb not found` | `pip3 install libusb-package`, or `brew install libusb`. |
| Nothing shows up | Is the board powered and running? Is the bit rate right? Are CAN_H and CAN_L swapped? Is there termination? |
| Error counters keep climbing | Usually the wrong bit rate or missing termination. |
| "Lost the connection to the UI server" on the page | The monitor program stopped. Run `python3 -m canui` again and reload the page. |
| The board sends the same frame thousands of times a second | You're in `--listen-only` mode with no other node on the bus. Listen-only doesn't acknowledge frames, so the board keeps resending. Run without it. |
| Warning that the bit rate is "% off" | The adapter can't hit that rate exactly (see below). |

### Bit rates

The PCAN-USB's clock is fixed at 8 MHz, so it can only hit some rates exactly: 1M, 800k, 500k,
250k, 125k, 100k, 50k and many others (`python3 canrecv.py --rates 200k:220k` lists the exact
rates in a range). Ask for any
other rate and it picks the closest it can and shows how far off it is. Up to about 1% usually
still works on a bench. For a real network, pick an exact rate.

---

## Using it in your own Python code

```python
from peakusb import PCANUSB, Message

with PCANUSB(bitrate="500k") as bus:
    bus.send(0x123, b"\x01\x02")
    while True:
        msg = bus.recv(timeout=1.0, events=False)  # a Message, or None after 1 s
        if msg:
            print(hex(msg.arbitration_id), msg.data.hex(" "), msg.timestamp)
```

The driver reconnects on its own if the adapter drops off USB or the Mac sleeps, and leaves bus-off
by itself after 100 ms (`auto_restart=None` turns that off). Pass `timing=` to set BRP/TSEG1/
TSEG2/SJW directly.

## What's in here

| Path | What it is |
|---|---|
| `peakusb/` | The driver |
| `canui/` | The browser monitor |
| `canrecv.py` | Command-line receiver and sender |
| `bustest.py`, `flash_board.sh` | Dev board flashing and test |
| `link_test.dbc` | Decodes the board test firmware |
| `tests/` | Driver tests that run without hardware: `python3 tests/test_peakusb.py` |

## License

GPL-2.0. The USB protocol comes from the Linux kernel's `peak_usb` driver, which is GPL-2.0.
