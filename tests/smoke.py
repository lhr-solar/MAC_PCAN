"""End-to-end checks that need no CAN hardware. CI runs them on Windows, Linux and macOS.

Run with the Python in .venv (made by start.py), so the installed commands are found next to it:

    .venv/bin/python tests/smoke.py canui        canui --demo: page, API, DBC send, recording, state events
    .venv/bin/python tests/smoke.py no-adapter   every route fails cleanly with no adapter plugged in
                                                 (EXPECT_INTERFACE=pcan|peakusb|socketcan checks the default)
    .venv/bin/python tests/smoke.py socketcan    Linux, vcan0 created and down: setup through sudo,
                                                 frames both ways, error frames, unplug and replug
    .venv/bin/python tests/smoke.py start        start.py --demo opens a working monitor
    .venv/bin/python tests/smoke.py detect       canui --bitrate auto, a wrong rate, detecting again
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

BIN = Path(sys.executable).parent
ENV = dict(os.environ, PYTHONUNBUFFERED="1", NO_COLOR="1")


def exe(name: str) -> str:
    found = shutil.which(name, path=str(BIN))
    assert found, f"{name} is not installed next to {sys.executable}"
    return found


def check(cond: bool, what: str, detail: str = "") -> None:
    print(("PASS " if cond else "FAIL ") + what + (f": {detail}" if detail and not cond else ""), flush=True)
    if not cond:
        raise SystemExit(1)


def run(args: list[str], timeout: float = 60) -> tuple[int, str]:
    r = subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=ENV)
    return r.returncode, r.stdout + r.stderr


# ---- canui -------------------------------------------------------------------------------

def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _http(url: str, body: dict | None = None, timeout: float = 5):
    req = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(),
                                 headers={"X-CAN-UI": "1", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read()


def _stream_until(url: str, pred, timeout: float):
    """Read the server-sent event stream until pred(message) is true; returns that message."""
    deadline = time.monotonic() + timeout
    with urllib.request.urlopen(url, timeout=timeout) as r:
        while time.monotonic() < deadline:
            line = r.readline().decode().strip()
            if line.startswith("data: "):
                msg = json.loads(line[6:])
                if pred(msg):
                    return msg
    return None


def check_canui() -> None:
    port, folder = _free_port(), tempfile.mkdtemp()
    proc = subprocess.Popen([exe("canui"), "--demo", "--no-browser", "--port", str(port), "--dir", folder],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=ENV)
    base = f"http://127.0.0.1:{port}"
    started = time.monotonic()
    try:
        for _ in range(60):
            try:
                _http(base + "/api/status")
                break
            except OSError:
                time.sleep(0.5)
        else:
            raise AssertionError("canui never answered")
        for path in ("/", "/app.js", "/app.css", "/tokens.css", "/fonts/host-grotesk-latin.woff2"):
            check(_http(base + path)[0] == 200, f"serves {path}")
        time.sleep(2)
        st = json.loads(_http(base + "/api/status")[1])
        check(st["connected"] and st["adapter"] == "Simulated bus, no hardware", "demo bus connected", str(st))
        check(st["fps"] > 50, "frames flowing", f"{st['fps']} fps")

        sent = json.loads(_http(base + "/api/send", {"message": "PcCommand",
                                                     "signals": {"RequestMode": 2}})[1])["sent"]
        check(sent["id"] == 0x300 and sent["dec"]["m"] == "PcCommand", "sends a DBC-encoded frame", str(sent))
        hb = _stream_until(base + "/api/stream", lambda m: m.get("type") == "frames" and any(
            f["id"] == 0x18FF50E5 and f["d"][2:4] == "02" for f in m["frames"]), 10)   # VcuState byte = Drive
        check(hb is not None, "simulated VCU answered the command (round trip)")

        path = json.loads(_http(base + "/api/record", {"on": True})[1])["path"]
        time.sleep(1.5)
        _http(base + "/api/record", {"on": False})
        rows = Path(path).read_text().splitlines()
        check(len(rows) > 50 and rows[0].startswith("wall_time"), "records to CSV", f"{len(rows)} rows in {path}")

        left = max(5.0, 40 - (time.monotonic() - started))      # the demo warns ~20 s after start
        ev = _stream_until(base + "/api/stream", lambda m: (m.get("type") == "event" and m["event"]["kind"] == "state"
                                                            and m["event"]["detail"] == "error-warning")
                           or (m.get("type") == "snapshot" and any(e["kind"] == "state" and e["detail"] == "error-warning"
                                                                   for e in m["events"])), left)
        check(ev is not None, "bus-state change (error frame) reaches the page")
    finally:
        proc.terminate()
        try:
            out = proc.communicate(timeout=10)[0]
        except subprocess.TimeoutExpired:
            proc.kill()
            out = proc.communicate()[0]
    check("Traceback" not in out, "canui logged no errors", out)


def _wait_status(base: str, pred, timeout: float) -> dict:
    deadline, st = time.monotonic() + timeout, {}
    while time.monotonic() < deadline:
        try:
            st = json.loads(_http(base + "/api/status")[1])
            if pred(st):
                return st
        except OSError:
            pass
        time.sleep(0.3)
    return st


def check_detect() -> None:
    port, folder = _free_port(), tempfile.mkdtemp()
    proc = subprocess.Popen([exe("canui"), "--demo", "--bitrate", "auto", "--no-browser", "--port", str(port),
                             "--dir", folder], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=ENV)
    base = f"http://127.0.0.1:{port}"
    try:
        st = _wait_status(base, lambda st: st["detected"] and st["fps"] > 0, 30)
        check(st.get("detected") and st["bitrate"] == 500_000 and st["detecting"] is None,
              "--bitrate auto found the simulated bus's 500 kbit/s", str(st))

        _http(base + "/api/config", {"bitrate": "250k", "listen_only": False})
        st = _wait_status(base, lambda st: st["state"] == "error-passive", 10)
        time.sleep(1.5)
        st = json.loads(_http(base + "/api/status")[1])
        check(st["bitrate"] == 250_000 and not st["detected"] and st["fps"] == 0 and st["state"] == "error-passive",
              "at the wrong rate: no frames, error-passive", str(st))

        seen = None
        with urllib.request.urlopen(base + "/api/stream", timeout=10) as stream:   # subscribe first: on a
            while not stream.readline().startswith(b"data: "):                     # simulated bus detection
                pass                                                                # can finish in ~10 ms
            _http(base + "/api/config", {"bitrate": "auto", "listen_only": True})
            deadline = time.monotonic() + 5
            while seen is None and time.monotonic() < deadline:
                line = stream.readline().decode().strip()
                if line.startswith("data: "):
                    m = json.loads(line[6:])
                    if m.get("type") == "status" and m["status"]["detecting"] is not None:
                        seen = m["status"]
        check(seen is not None and not seen["waiting"], "status shows detection running", str(seen))
        st = _wait_status(base, lambda st: st["detected"] and st["fps"] > 0, 30)
        check(st.get("bitrate") == 500_000 and st.get("listen_only"), "detected again from the page, kept listen-only",
              str(st))
        snap = _stream_until(base + "/api/stream", lambda m: m.get("type") == "snapshot", 5)
        kinds = [e["kind"] for e in snap["events"]]
        check("detected" in kinds and "detecting" in kinds, "detection shows in the event log", str(kinds))
    finally:
        proc.terminate()
        try:
            out = proc.communicate(timeout=10)[0]
        except subprocess.TimeoutExpired:
            proc.kill()
            out = proc.communicate()[0]
    check("Detecting the bit rate" in out and "Traceback" not in out, "canui output is clean", out)


def _stop_tree(proc: subprocess.Popen) -> str:
    """Stop a process and anything it started (start.py runs canui as a child on Windows)."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
    else:
        proc.terminate()
    try:
        return proc.communicate(timeout=10)[0]
    except subprocess.TimeoutExpired:
        proc.kill()
        return proc.communicate()[0]


def check_start() -> None:
    port = _free_port()
    start = Path(__file__).resolve().parents[1] / "start.py"
    proc = subprocess.Popen([sys.executable, str(start), "--demo", "--no-browser", "--port", str(port)],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=ENV)
    try:
        st = None
        for _ in range(60):
            try:
                st = json.loads(_http(f"http://127.0.0.1:{port}/api/status")[1])
                if st["fps"] > 0:
                    break
            except OSError:
                pass
            time.sleep(0.5)
        check(st is not None and st["connected"] and st["fps"] > 0, "start.py --demo opened a working monitor",
              str(st))
    finally:
        out = _stop_tree(proc)
    print(out.rstrip())
    check("Starting canui" in out and "Traceback" not in out, "start.py output is clean", out)
    time.sleep(1)
    try:
        _http(f"http://127.0.0.1:{port}/api/status", timeout=2)
        check(False, "monitor stopped with start.py")
    except OSError:
        check(True, "monitor stopped with start.py")


# ---- no adapter --------------------------------------------------------------------------

def check_no_adapter() -> None:
    import can

    import peakusb
    got = peakusb.default_interface()
    want = os.environ.get("EXPECT_INTERFACE")
    check(want is None or got == want, f"default interface is {got}", f"expected {want}")

    rc, out = run([exe("canrecv"), "--list"])
    print(out.rstrip())
    check(rc == 0 and f"Default interface here: {got}" in out and "Traceback" not in out, "canrecv --list", out)

    rc, out = run([exe("canrecv"), "--no-reconnect"])
    check(rc == 1 and "Open failed:" in out and "Traceback" not in out, "canrecv reports the missing adapter", out)
    print("     " + next(line for line in out.splitlines() if "Open failed:" in line))
    check("uptime" not in out, "no python-can noise in the output", out)

    rc, out = run([exe("bustest"), "--quick"])
    check(rc == 1 and "Could not open" in out and "Traceback" not in out, "bustest reports the missing adapter", out)

    try:
        peakusb.open_bus(500_000).shutdown()
        check(False, "open_bus fails without an adapter")
    except peakusb.CanError as e:
        check(True, f"open_bus raises peakusb.CanError ({e})")

    try:
        can.Bus(interface="peakusb", bitrate=500_000).shutdown()
        check(False, "can.Bus(interface='peakusb') fails without an adapter")
    except can.CanInitializationError as e:
        check(True, f"can.Bus(interface='peakusb') raises CanInitializationError ({e})")


# ---- SocketCAN ---------------------------------------------------------------------------

def _wait_up(name: str, timeout: float = 20) -> bool:
    from peakusb import linux
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        st = linux.status(name)
        if st and st["up"]:
            return True
        time.sleep(0.2)
    return False


def check_socketcan() -> None:
    import can

    from peakusb import canerr, linux
    st = linux.status("vcan0")
    check(st is not None and not st["up"], "vcan0 exists and is down (like a freshly plugged adapter)")
    proc = subprocess.Popen([exe("canrecv"), "--channel", "vcan0"], stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, env=ENV)
    try:
        check(_wait_up("vcan0"), "canrecv brought vcan0 up through sudo")
        time.sleep(0.5)
        with can.Bus(interface="socketcan", channel="vcan0") as peer:
            peer.send(can.Message(arbitration_id=0x123, data=b"\xde\xad\xbe\xef", is_extended_id=False))
            peer.send(can.Message(arbitration_id=0x18FF0001, data=b"\x01\x02", is_extended_id=True))
            i, d = canerr.state_frame("bus-off", 0, 255)
            peer.send(can.Message(arbitration_id=i, data=d, is_error_frame=True, is_extended_id=False))
        time.sleep(1)
        subprocess.run(["sudo", "ip", "link", "del", "vcan0"], check=True)
        time.sleep(2)
        subprocess.run(["sudo", "ip", "link", "add", "dev", "vcan0", "type", "vcan"], check=True)
        check(_wait_up("vcan0"), "after replug, canrecv set vcan0 up again")
        time.sleep(1.5)
        with can.Bus(interface="socketcan", channel="vcan0") as peer:
            peer.send(can.Message(arbitration_id=0x456, data=b"\x01", is_extended_id=False))
        time.sleep(1)
    finally:
        proc.send_signal(signal.SIGINT)
        out = proc.communicate(timeout=10)[0]
    print(out.rstrip())
    for text, what in (("DE AD BE EF", "standard frame"), ("18FF0001", "extended frame"),
                       ("[state] bus-off", "error frame -> bus state"), ("[disconnected]", "unplug noticed"),
                       ("[reconnected]", "replug noticed"), ("456", "frames after replug")):
        check(text in out, what)

    with can.Bus(interface="socketcan", channel="vcan0") as peer:
        sender = subprocess.Popen([exe("canrecv"), "--channel", "vcan0", "--send", "7FF#CAFE", "--quiet"],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=ENV)
        msg = peer.recv(10)
        sender.send_signal(signal.SIGINT)
        sender.wait(10)
    check(msg is not None and msg.arbitration_id == 0x7FF and bytes(msg.data) == b"\xca\xfe", "canrecv --send reaches the bus")

    # vcan has no bit rate, so any rate "works": this covers the plumbing (listen-only setup through
    # ip link, then reconnecting at the found rate), not the choice of rate (see tests/test_link.py)
    with can.Bus(interface="socketcan", channel="vcan0") as peer:
        det = subprocess.Popen([exe("canrecv"), "--channel", "vcan0", "--bitrate", "auto"], stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, text=True, env=ENV)
        for _ in range(100):
            peer.send(can.Message(arbitration_id=0x321, data=b"\x01", is_extended_id=False))
            time.sleep(0.05)
        det.send_signal(signal.SIGINT)
        out = det.communicate(timeout=10)[0]
    print(out.rstrip()[-600:])
    check("Found 500,000 bit/s" in out and "321" in out, "canrecv --bitrate auto over SocketCAN", out)


if __name__ == "__main__":
    what = sys.argv[1] if len(sys.argv) > 1 else ""
    {"canui": check_canui, "no-adapter": check_no_adapter, "socketcan": check_socketcan,
     "start": check_start, "detect": check_detect}.get(
        what, lambda: sys.exit(__doc__))()
