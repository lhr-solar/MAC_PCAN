"""Local web UI for the PCAN-USB: live monitor, bus status and transmit.

    canui                     # real adapter, 500 kbit/s, http://127.0.0.1:8710
    canui --bitrate 250k
    canui --bitrate auto      # find the rate by listening (a node must be transmitting)
    canui --demo              # simulated bus, no hardware

It works on a folder: the one you run it in, or --dir. DBC files (*.dbc) there are loaded
automatically; add more with --dbc. Drop a new version into the folder, edit one in place, or
upload one from the page (DBC button) and the monitor switches to it without a restart. The choice
of active files is kept in .canui.json and recordings go to logs/, both in that folder.
"""
from __future__ import annotations

import argparse
import csv
import json
import mimetypes
import queue
import threading
import time
import webbrowser
from collections import deque
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"

from peakusb import CanError, Event, Link, Message, calc, exact_rates, parse_bitrate
from peakusb.bittiming import BitTiming, parse_timing
from peakusb.detect import detect_bitrate, is_auto, short_rate

from .dbc import Dbc, DbcLibrary

BATCH_S = 0.05          # push frames to browsers every 50 ms
STATUS_S = 1.0
DBC_POLL_S = 1.0       # how often the DBC folder is checked for new or edited files
DBC_MAX_BYTES = 8 << 20
TRACE_KEEP = 500        # rows replayed to a newly opened tab
EVENTS_KEEP = 200


def frame_bits(ext: bool, dlc: int, rtr: bool) -> int:
    """Bits on the wire without stuffing (SOF..IFS); a lower bound used for the load estimate."""
    return (67 if ext else 47) + (0 if rtr else 8 * min(dlc, 8))


class Hub:
    def __init__(self, args):
        self.args = args
        self.demo = args.demo
        self.folder = Path(args.dir).expanduser().resolve()   # DBC files, saved choices, logs/
        self.library = self._load_dbc()
        auto = is_auto(args.bitrate) and not args.timing
        self.timing: BitTiming = (parse_timing(args.timing) if args.timing
                                  else calc(500_000 if auto else parse_bitrate(args.bitrate), args.sample_point))
        self.requested_bitrate = self.timing.bitrate if args.timing or auto else parse_bitrate(args.bitrate)
        self.listen_only = args.listen_only
        self.detecting: dict | None = None                  # while the bit rate is being detected
        self.detected = False                               # the current rate came from detection
        self._detect_cancel = threading.Event()
        self.interface = "demo" if self.demo else Link.resolve_interface(args.interface)
        self.bus = None
        self.bus_error: str | None = None
        self.bus_lock = threading.Lock()
        self.generation = 0                                 # bumps on every reconfigure
        self.data_lock = threading.Lock()                   # latest + trace

        self.clients: set[queue.Queue] = set()
        self.clients_lock = threading.Lock()
        self.pending: list = []
        self.pending_lock = threading.Lock()

        self.latest: dict[tuple[int, bool], dict] = {}   # last frame per id, replayed to new tabs
        self.trace: deque = deque(maxlen=TRACE_KEEP)
        self.events: deque = deque(maxlen=EVENTS_KEEP)
        self.fps = 0.0
        self.load = 0.0
        self._win_frames = 0
        self._win_bits = 0
        self._ts_offset: float | None = None              # host_time - adapter timestamp

        self.jobs: dict[int, dict] = {}
        self.jobs_lock = threading.Lock()
        self.jobs_wake = threading.Event()
        self._job_seq = 0

        self.rec_file = None
        self.rec_writer = None
        self.rec_path: Path | None = None
        self.rec_rows = 0
        self.rec_lock = threading.Lock()

        self.stop = threading.Event()
        if auto:
            self.start_detect(self.listen_only)
        else:
            threading.Thread(target=self._open_loop, daemon=True).start()
        threading.Thread(target=self._rx_loop, daemon=True).start()
        threading.Thread(target=self._push_loop, daemon=True).start()
        threading.Thread(target=self._job_loop, daemon=True).start()
        threading.Thread(target=self._dbc_loop, daemon=True).start()

    # ---- DBC -------------------------------------------------------------------------
    def _load_dbc(self) -> DbcLibrary:
        extra = list(self.args.dbc or [])
        if self.demo:  # demo: start on the demo DBC, don't touch the saved choice
            from .demo import DBC_PATH
            return DbcLibrary(self.folder, extra + [DBC_PATH], state=None, default_active=[DBC_PATH])
        return DbcLibrary(self.folder, extra, state=self.folder / ".canui.json")

    @property
    def dbc(self) -> Dbc:
        return self.library.dbc

    def _dbc_loop(self):
        while not self.stop.wait(DBC_POLL_S):
            try:
                note = self.library.poll()
            except Exception as e:  # a half-written file mid-save; next poll gets it
                note = None
                self.library.problem = str(e)
            if note:
                self.dbc_changed(note)

    def dbc_changed(self, note: str):
        """Re-decode what is on screen with the new DBC and tell every tab."""
        dbc = self.dbc
        with self.data_lock:
            for rows in (self.latest.values(), self.trace):
                for row in rows:
                    row.pop("dec", None)
                    if dbc.loaded and not row["r"]:
                        dec = dbc.decode(row["id"], bool(row["x"]), bytes.fromhex(row["d"]))
                        if dec:
                            row["dec"] = dec
            latest, trace = list(self.latest.values()), list(self.trace)
        self._event("dbc-error" if self.library.problem else "dbc", note)
        self._broadcast({"type": "dbc", "dbc": self.library.describe(), "latest": latest, "trace": trace})

    # ---- bus lifecycle ---------------------------------------------------------------
    def _bus_options(self) -> dict:
        if self.demo:
            from .demo import DemoBus
            return {"factory": lambda t, lo: DemoBus(timing=t, listen_only=lo)}
        return {"interface": self.args.interface, "channel": self.args.channel}

    def _make_bus(self) -> Link:
        return Link(timing=self.timing, listen_only=self.listen_only, **self._bus_options())

    def _open_loop(self):
        """Open the adapter in the background so the UI comes up even before it is plugged in."""
        gen = self.generation
        while not self.stop.is_set() and self.bus is None and gen == self.generation:
            try:
                bus = self._make_bus()
                with self.bus_lock:
                    if gen != self.generation:          # settings changed while we waited
                        bus.close()
                        return
                    self.bus, self.bus_error = bus, None
                self._ts_offset = None
                self._event("reconnected", f"{bus.adapter} on the bus at {self.timing.bitrate:,.0f} bit/s")
                self._push_status()
            except CanError as e:
                self.bus_error = str(e)
                time.sleep(1.0)

    def _take_bus(self) -> int:
        """Close the bus and cancel any detection; callers then start what replaces them."""
        with self.bus_lock:
            old, self.bus = self.bus, None
            self.generation += 1
            self._detect_cancel.set()
            self._detect_cancel = threading.Event()
            self.detecting = None
            gen = self.generation
        if old is not None:
            old.close()
        self.clear()
        self._win_frames = self._win_bits = 0        # rates shown are for the new connection only
        self.fps = self.load = 0.0
        return gen

    def reconfigure(self, timing: BitTiming, requested: float, listen_only: bool, detected: bool = False):
        self._take_bus()
        self.timing, self.requested_bitrate, self.listen_only = timing, requested, listen_only
        self.detected = detected
        threading.Thread(target=self._open_loop, daemon=True).start()

    def start_detect(self, listen_only: bool):
        """Find the bit rate by listening at each common rate, then connect at it. Retries until a
        node transmits, the adapter shows up, or the user picks a rate."""
        gen = self._take_bus()
        cancel = self._detect_cancel
        self.listen_only, self.detected = listen_only, False
        self.detecting = {"trying": None, "round": 0, "note": None}
        self._push_status()
        threading.Thread(target=self._detect_loop, args=(gen, cancel), daemon=True).start()

    def _detect_loop(self, gen: int, cancel: threading.Event):
        self._event("detecting", "Listening at each common bit rate. The adapter sends nothing while it does.")
        told = False
        while not cancel.is_set() and not self.stop.is_set():
            info = self.detecting
            if info is None:
                return
            info["round"] += 1
            try:
                found = detect_bitrate(on_try=lambda r: (info.update(trying=r), self._push_status()),
                                       stop=cancel, **self._bus_options())
            except CanError as e:
                self.bus_error, info["trying"] = str(e), None
                info["note"] = "Waiting for the adapter"
                cancel.wait(1.0)
                continue
            self.bus_error = None
            if cancel.is_set() or gen != self.generation:
                return
            if found.bitrate is not None:
                self._event("detected", f"The bus runs at {found.describe()}")
                with self.bus_lock:
                    if gen != self.generation:
                        return
                self.reconfigure(calc(found.bitrate), found.bitrate, self.listen_only, detected=True)
                return
            info["trying"], info["note"] = None, "No frames at any common rate yet. Is a node transmitting?"
            if not told:
                told = True
                self._event("detect-failed", "Nothing heard at " + ", ".join(short_rate(r) for r in found.frames)
                            + ". Still listening; is a node transmitting, and is the wiring right?")
            cancel.wait(1.0)

    # ---- receive + stats -------------------------------------------------------------
    def _ts_for_tx(self) -> float:
        now = time.time()
        if self._ts_offset is None:
            return 0.0
        return now - self._ts_offset

    def frame_row(self, m: Message, direction: str) -> dict:
        row = {"t": round(m.timestamp, 6), "id": m.arbitration_id, "x": int(m.is_extended),
               "r": int(m.is_remote), "n": m.dlc, "d": m.data.hex().upper(), "dir": direction}
        dec = self.dbc.decode(m.arbitration_id, m.is_extended, m.data) if self.dbc.loaded and not m.is_remote else None
        if dec:
            row["dec"] = dec
        return row

    def _ingest(self, row: dict):
        key = (row["id"], bool(row["x"]))
        with self.data_lock:
            if row["dir"] == "rx":
                self.latest[key] = row
            self.trace.append(row)
        self._win_frames += 1
        self._win_bits += frame_bits(bool(row["x"]), row["n"], bool(row["r"]))
        with self.pending_lock:
            self.pending.append(row)
        self._record(row)

    def _event(self, kind: str, detail: str, state: str | None = None, rx=0, tx=0, ts=None):
        ev = {"kind": kind, "detail": detail, "state": state, "rx": rx, "tx": tx,
              "t": ts, "wall": time.time()}
        self.events.append(ev)
        self._broadcast({"type": "event", "event": ev})
        self._record_event(ev)

    def _rx_loop(self):
        last_stat = time.monotonic()
        while not self.stop.is_set():
            bus = self.bus
            if bus is None:
                time.sleep(0.05)
                continue
            try:
                item = bus.recv(timeout=0.1)
            except Exception:
                item = None
            if bus is not self.bus:          # replaced while we waited (rate change): drop its leftovers
                continue
            if isinstance(item, Message):
                self._ts_offset = item.host_time - item.timestamp
                self._ingest(self.frame_row(item, "rx"))
            elif isinstance(item, Event):
                self._event(item.kind, item.detail, item.state, item.rx_err, item.tx_err, item.timestamp)
            now = time.monotonic()
            if now - last_stat >= STATUS_S:
                dt = now - last_stat
                self.fps = self._win_frames / dt
                self.load = min(1.0, self._win_bits / dt / self.timing.bitrate)
                self._win_frames = self._win_bits = 0
                last_stat = now

    def _push_loop(self):
        last_status = 0.0
        while not self.stop.is_set():
            time.sleep(BATCH_S)
            with self.pending_lock:
                batch, self.pending = self.pending, []
            if batch:
                self._broadcast({"type": "frames", "frames": batch})
            if time.monotonic() - last_status >= STATUS_S:
                last_status = time.monotonic()
                self._broadcast({"type": "status", "status": self.status()})
                if any(j["running"] for j in self.jobs.values()):
                    self._broadcast({"type": "jobs", "jobs": self.job_list()})  # live sent counts

    # ---- clients ---------------------------------------------------------------------
    def _push_status(self):
        """Send the status now rather than at the next tick, after a connection change."""
        self._broadcast({"type": "status", "status": self.status()})

    def _broadcast(self, msg: dict):
        data = json.dumps(msg, separators=(",", ":"))
        with self.clients_lock:
            for q in list(self.clients):
                try:
                    q.put_nowait(data)
                except queue.Full:
                    pass  # slow tab: it skips a batch rather than stalling everyone

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=400)
        with self.data_lock:
            latest, trace = list(self.latest.values()), list(self.trace)
        snapshot = {"type": "snapshot", "status": self.status(), "dbc": self.library.describe(),
                    "latest": latest, "trace": trace,
                    "events": list(self.events), "jobs": self.job_list()}
        q.put(json.dumps(snapshot, separators=(",", ":")))
        with self.clients_lock:
            self.clients.add(q)
        return q

    def clear(self):
        with self.data_lock:
            self.latest.clear()
            self.trace.clear()

    def unsubscribe(self, q):
        with self.clients_lock:
            self.clients.discard(q)

    def status(self) -> dict:
        bus = self.bus
        t = self.timing
        return {
            "source": "demo" if self.demo else "pcan-usb",
            "connected": bool(bus is not None and getattr(bus, "connected", True)),
            "waiting": bus is None and self.detecting is None,
            "detecting": dict(self.detecting) if self.detecting else None,
            "detected": self.detected,
            "error": self.bus_error,
            "state": getattr(bus, "state", None) if bus else None,
            "rx_err": getattr(bus, "rx_errors", 0) if bus else 0,
            "tx_err": getattr(bus, "tx_errors", 0) if bus else 0,
            "adapter": bus.adapter if bus is not None else None,
            "reconnects": getattr(bus, "reconnects", 0) if bus else 0,
            "dropped": getattr(bus, "dropped", 0) if bus else 0,
            "fps": round(self.fps, 1), "load": round(self.load, 4),
            "bitrate": t.bitrate, "requested": self.requested_bitrate, "listen_only": self.listen_only,
            "timing": timing_info(t, self.requested_bitrate),
            "recording": str(self.rec_path.name) if self.rec_path else None, "rec_rows": self.rec_rows,
        }

    # ---- transmit --------------------------------------------------------------------
    def send(self, req: dict) -> dict:
        can_id, ext, rtr, data = parse_send(req, self.dbc)
        bus = self.bus
        if bus is None:
            raise CanError("the adapter is not connected")
        bus.send(can_id, data, is_extended=ext, is_remote=rtr, dlc=len(data) if not rtr else req.get("dlc", 0))
        m = Message(can_id, data, is_extended=ext, is_remote=rtr, dlc=len(data) if not rtr else int(req.get("dlc", 0)),
                    timestamp=self._ts_for_tx(), host_time=time.time())
        row = self.frame_row(m, "tx")
        self._ingest(row)
        return row

    def job_list(self) -> list[dict]:
        with self.jobs_lock:
            return [{k: v for k, v in j.items() if not k.startswith("_")} for j in self.jobs.values()]

    def job_action(self, req: dict) -> list[dict]:
        action = req.get("action")
        with self.jobs_lock:
            if action == "add":
                period = float(req["period_ms"])
                if not 1 <= period <= 60_000:
                    raise ValueError("period must be between 1 and 60000 ms")
                frame = req["frame"]
                can_id, ext, rtr, data = parse_send(frame, self.dbc)  # validate now, not on first tick
                self._job_seq += 1
                self.jobs[self._job_seq] = {
                    "job": self._job_seq, "frame": frame, "period_ms": period, "running": True, "sent": 0,
                    "label": frame.get("message") or f"0x{can_id:X}", "id": can_id, "x": int(ext),
                    "d": data.hex().upper(), "error": None, "_due": time.monotonic(),
                }
            elif action in ("pause", "resume"):
                j = self.jobs[int(req["job"])]
                j["running"] = action == "resume"
                j["error"] = None
                j["_due"] = time.monotonic()
            elif action == "remove":
                self.jobs.pop(int(req["job"]), None)
            else:
                raise ValueError(f"unknown action {action!r}")
        self.jobs_wake.set()
        jobs = self.job_list()
        self._broadcast({"type": "jobs", "jobs": jobs})
        return jobs

    def _job_loop(self):
        while not self.stop.is_set():
            now = time.monotonic()
            next_due = now + 0.5
            fire = []
            with self.jobs_lock:
                for j in self.jobs.values():
                    if not j["running"]:
                        continue
                    if j["_due"] <= now:
                        fire.append(j)
                        # keep the schedule anchored; skip missed slots instead of bursting
                        period = j["period_ms"] / 1000
                        j["_due"] += period * max(1, int((now - j["_due"]) / period) + 1)
                    next_due = min(next_due, j["_due"])
            changed = False
            for j in fire:
                try:
                    self.send(j["frame"])
                    j["sent"] += 1
                except Exception as e:
                    j["running"], j["error"] = False, str(e)
                    changed = True
            if changed:
                self._broadcast({"type": "jobs", "jobs": self.job_list()})
            self.jobs_wake.wait(timeout=max(0.0, next_due - time.monotonic()))
            self.jobs_wake.clear()

    # ---- recording -------------------------------------------------------------------
    def record(self, on: bool) -> dict:
        with self.rec_lock:
            if on and self.rec_file is None:
                logs = self.folder / "logs"
                logs.mkdir(exist_ok=True)
                self.rec_path = logs / f"can-{datetime.now():%Y%m%d-%H%M%S}.csv"
                self.rec_file = open(self.rec_path, "w", newline="")
                self.rec_writer = csv.writer(self.rec_file)
                self.rec_writer.writerow(["wall_time", "timestamp", "dir", "id", "extended", "remote",
                                          "dlc", "data", "message", "signals"])
                self.rec_rows = 0
            elif not on and self.rec_file is not None:
                self.rec_file.close()
                self.rec_file = self.rec_writer = None
                self.rec_path = None
        st = self.status()
        self._broadcast({"type": "status", "status": st})
        return {"path": str(self.folder / "logs" / st["recording"]) if st["recording"] else None}

    def _record(self, row: dict):
        if self.rec_writer is None:
            return
        dec = row.get("dec") or {}
        with self.rec_lock:
            if self.rec_writer is None:
                return
            self.rec_writer.writerow([f"{time.time():.6f}", f"{row['t']:.6f}", row["dir"], f"{row['id']:X}",
                                      row["x"], row["r"], row["n"], row["d"], dec.get("m", ""),
                                      json.dumps(dec["s"]) if "s" in dec else ""])
            self.rec_rows += 1

    def _record_event(self, ev: dict):
        if self.rec_writer is None:
            return
        with self.rec_lock:
            if self.rec_writer is not None:
                self.rec_writer.writerow([f"{ev['wall']:.6f}", "" if ev["t"] is None else f"{ev['t']:.6f}",
                                          "event", "", "", "", "", "", ev["kind"], ev["detail"]])

    def close(self):
        self.stop.set()
        self._detect_cancel.set()
        self.record(False)
        if self.bus is not None:
            self.bus.close()


EXACT = 1e-4      # within 0.01 %: "83.333k" asks for 83,333 and gets 83,333.3, which is exact enough


def timing_info(t: BitTiming, requested: float) -> dict:
    err = t.error(requested)
    exact = abs(err) < EXACT
    return {"brp": t.brp, "tseg1": t.tseg1, "tseg2": t.tseg2, "sjw": t.sjw, "tq": t.nbt,
            "bitrate": t.bitrate, "sample_point": t.sample_point, "btr": f"0x{t.btr0:02X}{t.btr1:02X}",
            "error": err, "tolerance": t.tolerance, "exact": exact,
            "nearby": [] if exact else exact_rates(requested * 0.9, requested * 1.1)}


def resolve_timing(req: dict) -> tuple[BitTiming, float]:
    if req.get("timing"):
        t = parse_timing(req["timing"])
        return t, t.bitrate
    target = parse_bitrate(str(req.get("bitrate", "500k")))
    sp = req.get("sample_point")
    sp = float(sp) if sp not in (None, "", "auto") else None
    t = calc(target, sp)
    if sp is None and abs(t.error(target)) > 1e-9:
        t = max((calc(target, s) for s in (0.875, 0.8, 0.75)), key=lambda c: c.tolerance - abs(c.error(target)))
    return t, target


def parse_send(req: dict, dbc: Dbc) -> tuple[int, bool, bool, bytes]:
    if req.get("message"):
        if not dbc.loaded:
            raise ValueError("no DBC loaded")
        can_id, ext, data = dbc.encode(req["message"], req.get("signals") or {})
        return can_id, ext, False, data
    raw_id = str(req.get("id", "")).strip().lower().removeprefix("0x")
    if not raw_id:
        raise ValueError("enter a CAN id")
    try:
        can_id = int(raw_id, 16)
    except ValueError:
        raise ValueError(f"{req.get('id')!r} is not a hex CAN id") from None
    ext = bool(req.get("ext")) or can_id > 0x7FF
    if can_id > (0x1FFFFFFF if ext else 0x7FF):
        raise ValueError("CAN id is larger than 29 bits")
    rtr = bool(req.get("rtr"))
    hexdata = "".join(str(req.get("data", "")).split())
    try:
        data = bytes.fromhex(hexdata)
    except ValueError:
        raise ValueError("data must be hex bytes, for example DE AD BE EF") from None
    if len(data) > 8:
        raise ValueError("classic CAN carries at most 8 data bytes")
    return can_id, ext, rtr, data


# ---- HTTP ------------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    hub: Hub = None
    server_version = "canui"
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").split(":")[0]
        return host in ("127.0.0.1", "localhost", "[::1]") or self.server.allow_remote  # DNS-rebinding guard

    def _json(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self._host_ok():
            return self._json({"error": "forbidden host"}, 403)
        url = urlparse(self.path)
        if url.path == "/api/stream":
            return self._stream()
        if url.path == "/api/status":
            return self._json(self.hub.status())
        if url.path == "/api/timing":
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            try:
                t, target = resolve_timing(q)
                return self._json(timing_info(t, target))
            except ValueError as e:
                return self._json({"error": str(e)}, 400)
        path = "index.html" if url.path in ("/", "") else url.path.lstrip("/")
        f = (STATIC / path).resolve()
        if STATIC not in f.parents or not f.is_file():
            return self._json({"error": "not found"}, 404)
        body = f.read_bytes()
        self.send_response(200)
        ctype = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if ctype.startswith("text/") else ""))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        # Browsers can't send this header cross-origin without a CORS preflight we never answer,
        # so another website can't make this page put frames on the car's bus.
        if not self._host_ok() or self.headers.get("X-CAN-UI") != "1":
            return self._json({"error": "forbidden"}, 403)
        if urlparse(self.path).path == "/api/dbc/upload":
            return self._dbc_upload()
        try:
            n = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(n) or b"{}")
        except (ValueError, json.JSONDecodeError):
            return self._json({"error": "bad request body"}, 400)
        hub = self.hub
        try:
            path = urlparse(self.path).path
            if path == "/api/send":
                return self._json({"sent": hub.send(req)})
            if path == "/api/jobs":
                return self._json({"jobs": hub.job_action(req)})
            if path == "/api/record":
                return self._json(hub.record(bool(req.get("on"))))
            if path == "/api/config":
                if not req.get("timing") and is_auto(str(req.get("bitrate", ""))):
                    hub.start_detect(bool(req.get("listen_only")))
                    return self._json({"detecting": True})
                t, target = resolve_timing(req)
                hub.reconfigure(t, target, bool(req.get("listen_only")))
                return self._json({"timing": timing_info(t, target)})
            if path == "/api/dbc":
                note = hub.library.set_active([str(n) for n in req.get("active", [])])
                hub.dbc_changed(note)
                return self._json({"dbc": hub.library.describe()})
            if path == "/api/clear":
                hub.clear()
                return self._json({"ok": True})
            return self._json({"error": "not found"}, 404)
        except (ValueError, KeyError, CanError) as e:
            return self._json({"error": str(e)}, 400)

    def _dbc_upload(self):
        """Raw .dbc bytes in the body, the file name in X-Filename (URL-encoded)."""
        n = int(self.headers.get("Content-Length") or 0)
        if not 0 < n <= DBC_MAX_BYTES:
            return self._json({"error": "send a .dbc file under 8 MB"}, 400)
        raw = self.rfile.read(n)
        try:
            note = self.hub.library.upload(unquote(self.headers.get("X-Filename") or ""), raw)
        except (ValueError, OSError) as e:
            return self._json({"error": str(e)}, 400)
        self.hub.dbc_changed(note)
        return self._json({"note": note, "dbc": self.hub.library.describe()})

    def _stream(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        q = self.hub.subscribe()
        try:
            while not self.hub.stop.is_set():
                try:
                    data = q.get(timeout=15)
                    self.wfile.write(f"data: {data}\n\n".encode())
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            self.hub.unsubscribe(q)
            self.close_connection = True


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bitrate", default="500k", help="any rate (500k, 1M, 83.333k, ...), or auto to "
                    "detect it by listening (default 500k)")
    ap.add_argument("--sample-point", type=float)
    ap.add_argument("--timing", help="brp=N,tseg1=N,tseg2=N[,sjw=N]")
    ap.add_argument("--listen-only", action="store_true")
    ap.add_argument("--interface", default="auto", help="python-can interface: auto (default: peakusb on "
                    "macOS, socketcan on Linux, pcan on Windows), or any other python-can knows")
    ap.add_argument("--channel", help="e.g. can0 (socketcan) or PCAN_USBBUS2 (pcan); default: found automatically")
    ap.add_argument("--dir", default=".", help="folder with your .dbc files; logs/ goes here too "
                    "(default: the current folder)")
    ap.add_argument("--dbc", action="append", type=Path, help="extra DBC file(s)")
    ap.add_argument("--demo", action="store_true", help="simulated bus, no hardware needed")
    ap.add_argument("--port", type=int, default=8710)
    ap.add_argument("--host", default="127.0.0.1",
                    help="0.0.0.0 to allow other machines (they can then SEND on your bus)")
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args(argv)

    hub = Hub(args)
    Handler.hub = hub
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.daemon_threads = True
    server.allow_remote = args.host not in ("127.0.0.1", "localhost", "::1")
    url = f"http://127.0.0.1:{args.port}/"
    print(f"CAN monitor on {url}  ({'simulated bus' if args.demo else 'PCAN-USB via ' + hub.interface}; "
          "Ctrl+C to stop)")
    if is_auto(args.bitrate) and not args.timing:
        print("Detecting the bit rate: listening at each common rate (nothing is sent)")
    if hub.dbc.paths:
        print("DBC:", ", ".join(p.name for p in hub.dbc.paths), f"(watching {hub.folder} for new versions)")
    else:
        print(f"No .dbc files in {hub.folder}: frames show as raw bytes. Put a DBC there, drag one onto "
              "the page, or run canui from the folder that has yours (or pass --dir).")
    if hub.library.problem:
        print("DBC problem:", hub.library.problem)
    if not args.no_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        hub.close()
        server.server_close()
