# MAC_PCAN

Read and send CAN frames with a **PCAN-USB** adapter on **macOS, Linux or Windows**.

You get:

- **A CAN monitor in your browser** (`canui`): live frames, decoding with DBC files, bus health,
  and a form to send frames.
- **`canrecv`**: the same thing on the command line, with CSV logging.
- **`bustest`**: a pass/fail test of the CAN link to a dev board.
- **A [python-can](https://python-can.readthedocs.io) interface**, so any Python CAN library or
  script can use the adapter (see [Using it in your own Python code](#using-it-in-your-own-python-code)).

Each OS reaches the adapter its own way. The tools pick the right one for you:

| OS | How it talks to the PCAN-USB | What you install |
|---|---|---|
| macOS | Directly over USB (this repo's own driver, `peakusb`) | Nothing extra |
| Linux | SocketCAN: the kernel's built-in `peak_usb` driver (`can0`) | Nothing extra |
| Windows | PEAK's own driver (python-can's `pcan` interface) | PEAK's driver |

> Works with the **classic PCAN-USB** (the grey one, USB id `0c72:000c`). It does **not** work with
> the PCAN-USB FD or Pro FD, and it can't read CAN FD frames.

---

## 1. Wire it up

| PCAN-USB (DB9) | Your board |
|---|---|
| pin 7 | CAN_H |
| pin 2 | CAN_L |
| pin 3 | GND |

The bus needs a **120 Ω resistor at each end** (60 Ω between CAN_H and CAN_L with the power
off). On a bench with just the adapter and one board, that means one at the board and one at the
adapter end.

## 2. Start reading CAN

You need [Git](https://git-scm.com/downloads) and Python 3.9 or newer (see
[Before the first run](#before-the-first-run) if you don't have them). Then:

```sh
git clone https://github.com/lhr-solar/MAC_PCAN.git
cd MAC_PCAN
python3 start.py --bitrate 500k          # Windows: py start.py --bitrate 500k
```

That's the only script. The first time, it:

1. installs everything into a `.venv` folder inside `MAC_PCAN`, so it never touches your other
   Python setups,
2. offers to add the `canui`, `canrecv` and `bustest` commands to your PATH (say yes, and they
   work in any new terminal),
3. looks for the adapter, then
4. opens the CAN monitor in your browser at http://127.0.0.1:8710.

After that, the same command opens the monitor straight away. It reinstalls only when it needs
to, for example after a `git pull` that changes the dependencies, or after a Python upgrade.

Set `--bitrate` to whatever the bus runs at (default 500k), or let it find out: `--bitrate auto`
listens at each common rate (500k, 250k, 1M, 125k, 800k, 100k, 50k, 20k, 10k) and connects at the
one where frames arrive. It listens in listen-only mode, so it never disturbs the bus, but a node
has to be transmitting. Every node on the bus must use the same rate, or nothing will decode.

In the monitor, the **Bit rate** button does the same: pick a common rate from the list,
**Detect automatically**, or **Custom…** to type any rate (83.333k, 33333, …).

| Command | What it does |
|---|---|
| `python3 start.py --demo` | Simulated bus, to try the monitor without hardware |
| `python3 start.py --bitrate auto` | Find the bus's bit rate by listening, then connect at it |
| `python3 start.py --bitrate 250k --listen-only` | Any monitor option (`canui --help` lists them) |
| `python3 start.py canrecv --bitrate 500k` | The command-line tool instead of the monitor (also `bustest`) |
| `python3 start.py --setup-only` | Install or update, then stop |
| `python3 start.py --uninstall` | Remove what it installed |

Once the commands are on your PATH, `canui`, `canrecv` and `bustest` work directly too.

The monitor works on the folder you start it in: it loads the `.dbc` files there and saves
recordings to `logs/` inside it. Use `--dir <folder>` to pick another folder.

To use something other than the default for your OS, add `--interface` (`peakusb`, `socketcan`,
`pcan`, or any other [python-can interface](https://python-can.readthedocs.io/en/stable/interfaces.html))
and, if there is more than one adapter, `--channel` (e.g. `can1` or `PCAN_USBBUS2`). The same
options work for `canrecv` and `bustest`.

### Before the first run

**macOS:** nothing to install. If Python is missing, the first `python3` asks to install the
Command Line Tools. Accept, then run `start.py` again.

**Linux:** Python and Git from your package manager. On Debian or Ubuntu also
`sudo apt install python3-venv` (the script tells you if it's missing). The adapter appears as
`can0`. Its bit rate can only be set by an admin, so the tools set it for you and **ask for your
sudo password** when it needs to change. To skip that, set the rate once and for all with
systemd-networkd:

```ini
# /etc/systemd/network/80-can.network     then: sudo systemctl enable --now systemd-networkd
[Match]
Name=can*

[CAN]
BitRate=500K
RestartSec=100ms
```

**Windows:**

- Install Python from [python.org](https://www.python.org/downloads/). Use `py` to run it, as
  shown above; plain `python` may only open the Microsoft Store.
- Install PEAK's driver, "PEAK-System Driver Setup", from
  [PEAK's driver page](https://www.peak-system.com/support/downloads/drivers/). `start.py` checks
  for it and offers to open that page.
- If `canrecv --list` then says PCAN-Basic is missing, also install the PCAN-Basic API from PEAK's
  site.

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

Every `.dbc` file in the folder the monitor runs in is loaded. Choose which ones are in use with
the **DBC files** button. To add or update one:

- drag the `.dbc` onto the page, **or**
- save it into that folder.

If you edit a DBC that's in use, the monitor reloads it within a second, without a restart. If a
new file defines the same IDs as an old one, the new one replaces it.

The car's own DBC isn't kept in this repo. Copy it into `MAC_PCAN`, or start `canui` from the
folder where it lives.

`link_test.dbc` decodes the dev board test firmware (see section 4).

---

## 3. Command line

```sh
canrecv --bitrate 500k                 # print every frame
canrecv --bitrate auto                 # find the rate first (a node must be transmitting)
canrecv --bitrate 500k --log run1.csv  # also save to CSV
canrecv --send 123#DEADBEEF            # send a frame (ID 0x123), then keep listening
canrecv --rates 150k:600k              # list the bit rates the adapter can hit exactly
canrecv --help                         # everything else
```

Press Ctrl-C to stop. Without the commands on your PATH, put `python3 start.py` in front instead:
`python3 start.py canrecv --bitrate 500k`.

---

## 4. Testing a dev board (STM32 + 2027-Firmware)

You only need this to check a board's CAN hardware. Flashing works on macOS and Linux (on Windows,
use WSL). It needs the [2027-Firmware](https://github.com/lhr-solar/2027-Firmware) repo cloned
**next to** this one (the folder layout has to be `…/2027-Firmware` and `…/MAC_PCAN`), and Nix
installed for its build tools.

1. Flash the test firmware:
   ```sh
   ./flash_board.sh
   ```
   When it asks: flip the board's boot switch to **BOOT** and press **reset**. When it's done, flip
   the switch back to **NORMAL** (otherwise the next reset starts the bootloader instead).
2. Close the monitor if it's open (see the troubleshooting table), then run the test:
   ```sh
   bustest
   ```
   It takes about 15 seconds and prints PASS/FAIL for each check: heartbeat, echo, full bus load,
   error counters, LEDs and the board's clock.

Other tests: `./flash_board.sh can_fd` flashes `can_fd_test.c`, which sends `CAN_FD_Test` (ID
0x002) every 100 ms at 208.333 kbit/s. Watch it with `canui --bitrate 208333`.

---

## Troubleshooting

| Problem | Fix |
|---|---|
| `command not found: canui` (or "not recognized" on Windows) | Open a new terminal. If you said no to the PATH question, run `python3 start.py --add-to-path`, or just use `python3 start.py` instead of `canui`. |
| `pyusb is not installed for this Python` | You ran a script like `python3 canrecv.py` directly. Use `python3 start.py` (or the `canui` / `canrecv` / `bustest` commands) instead. |
| `PCAN-USB is in use by another program` | Only one program can use the adapter at a time. Close the other monitor, `canrecv`, `bustest` or old PCBUSB script. |
| `no PCAN-USB found` / `no SocketCAN interface found` | Plug it in (try another port or cable), then run `canrecv --list`. |
| `libusb not found` | `python3 start.py --reinstall` |
| A command broke after a Python or Homebrew update | Run `python3 start.py`. It notices and rebuilds. |
| Linux: `could not configure the interface` | The bit rate needs admin rights. Run the `sudo` command it prints once, or set up systemd-networkd (see [Before the first run](#before-the-first-run)). |
| Linux: the PCAN-USB is plugged in but there is no `can0` | Check `lsmod \| grep peak_usb`. If your kernel has no `peak_usb`, use `--interface peakusb` (needs a udev rule giving you access to USB device `0c72:000c`). |
| Windows: `PCAN-USB is not usable through libusb` | Install PEAK's driver (see [Before the first run](#before-the-first-run)). The tools then use it automatically. |
| Nothing shows up | Is the board powered and running? Is the bit rate right? Are CAN_H and CAN_L swapped? Is there termination? |
| Error counters keep climbing | Usually the wrong bit rate or missing termination. |
| Auto-detect never finds a rate | Nothing is transmitting, the bus runs at an uncommon rate (use **Custom…**), or CAN_H and CAN_L are swapped. |
| "Lost the connection to the UI server" on the page | The monitor program stopped. Run `python3 start.py` again and reload the page. |
| The board sends the same frame thousands of times a second | You're in `--listen-only` mode with no other node on the bus. Listen-only doesn't acknowledge frames, so the board keeps resending. Run without it. |
| Warning that the bit rate is "% off" | The adapter can't hit that rate exactly (see below). |

### Bit rates

The PCAN-USB's clock is fixed at 8 MHz on every OS, so it can only hit some rates exactly: 1M, 800k,
500k, 250k, 125k, 100k, 50k and many others (`canrecv --rates 200k:220k` lists the exact rates in a
range). Ask for any other rate and it picks the closest it can and shows how far off it is. Up to
about 1% usually still works on a bench. For a real network, pick an exact rate.

Auto-detect only tries the common rates listed above. For anything else (83.333k, 33.333k, …),
choose **Custom…** or pass the rate to `--bitrate`. From Python:
`peakusb.detect.detect_bitrate().bitrate` gives the rate, or `None` if nothing was heard.

---

## Using it in your own Python code

Run your script with the Python in `.venv` that `start.py` made (`MAC_PCAN/.venv/bin/python myscript.py`, on
Windows `MAC_PCAN\.venv\Scripts\python.exe myscript.py`), or add the package to your own project's
environment with `pip install -e /path/to/MAC_PCAN`.

### With python-can (works with every other CAN library)

`peakusb.open_bus()` gives you a normal [python-can](https://python-can.readthedocs.io) `Bus` using
the right driver for the OS (on Linux it also sets the bit rate):

```python
import can
import peakusb

with peakusb.open_bus(500_000) as bus:           # peakusb on macOS, socketcan on Linux, pcan on Windows
    bus.send(can.Message(arbitration_id=0x123, data=[1, 2], is_extended_id=False))
    for msg in bus:                              # can.Message objects
        print(msg)
```

This repo's USB driver is also registered with python-can as the interface **`peakusb`**, so anything
that takes a python-can interface name can use it, without importing this package:

```python
bus = can.Bus(interface="peakusb", bitrate=500_000)
```

```sh
python -m can.logger -i peakusb -b 500000        # python-can's own command-line tools
python -m can.viewer -i peakusb -b 500000
```

That also means [cantools](https://cantools.readthedocs.io) decoding, `can.Notifier` listeners,
`can.Logger` (BLF, ASC, CSV and more) and periodic sending all work as usual. Bus-state changes
arrive as error frames (`msg.is_error_frame`) in SocketCAN format, the same as on Linux. Pass
`timing=can.BitTiming(f_clock=8_000_000, brp=…, tseg1=…, tseg2=…, sjw=…)` for exact bit timing.

### The driver directly (macOS)

```python
from peakusb import PCANUSB

with PCANUSB(bitrate="500k") as bus:
    bus.send(0x123, b"\x01\x02")
    while True:
        msg = bus.recv(timeout=1.0, events=False)  # a Message, or None after 1 s
        if msg:
            print(hex(msg.arbitration_id), msg.data.hex(" "), msg.timestamp)
```

The driver reconnects on its own if the adapter drops off USB or the Mac sleeps, and leaves bus-off
by itself after 100 ms (`auto_restart=None` turns that off). It also runs on Linux (it detaches
the kernel driver) and on Windows (with the adapter switched to WinUSB using Zadig, which stops
PEAK's own tools from seeing it).

## What's in here

| Path | What it is |
|---|---|
| `peakusb/bus.py`, `protocol.py`, `bittiming.py` | The USB driver |
| `peakusb/canbus.py` | The `peakusb` python-can interface |
| `peakusb/link.py` | Picks the interface for the OS; reconnecting wrapper the tools use |
| `peakusb/linux.py`, `canerr.py` | SocketCAN setup, and the error-frame format |
| `canui/` | The browser monitor |
| `canrecv.py` | Command-line receiver and sender (`canrecv`) |
| `bustest.py`, `flash_board.sh` | Dev board flashing and test (`bustest`) |
| `start.py` | The one script to run: sets everything up, then starts the monitor |
| `pyproject.toml` | Package definition (dependencies, commands, python-can plugin) |
| `link_test.dbc` | Decodes the board test firmware |
| `tests/` | Tests that run without hardware: `.venv/bin/python tests/test_peakusb.py` and `tests/test_link.py` |

## License

GPL-2.0. The USB protocol comes from the Linux kernel's `peak_usb` driver, which is GPL-2.0.
