"""DBC loading, decoding and encoding (optional: needs `pip3 install cantools`)."""
from __future__ import annotations

import json
import re
import threading
from pathlib import Path

try:
    import cantools
except ImportError:  # the UI still works with raw frames
    cantools = None


def _num(v):
    if isinstance(v, float):
        return float(f"{v:.6g}")
    return v


class Dbc:
    def __init__(self, paths: list[Path]):
        self.paths = [Path(p) for p in paths]
        self.error: str | None = None
        self.db = None
        self._by_id: dict[tuple[int, bool], object] = {}
        self._by_name = {}
        self.dbs = []
        if not self.paths:
            return
        if cantools is None:
            self.error = "DBC found but cantools is not installed: run pip3 install cantools"
            return
        # one database per file: cantools refuses to merge files whose attribute definitions
        # differ (e.g. two tools defining GenMsgCycleTime), so only the message lookup is merged
        self.dbs = []
        loaded = []
        for p in self.paths:
            try:
                db = cantools.database.load_file(str(p), database_format="dbc", encoding="cp1252",
                                                 strict=False)  # a DBC in progress may overlap signals
                self.dbs.append(db)
                loaded.append(p)
            except Exception as e:  # keep going with the files that parse
                self.error = f"{p.name}: {e}"
        self.paths = loaded
        self.db = self.dbs[0] if self.dbs else None
        self._by_name: dict[str, object] = {}
        for db in self.dbs:  # later files win on a clash, like cantools' own merge
            for m in db.messages:
                self._by_id[(m.frame_id, bool(m.is_extended_frame))] = m
                self._by_name[m.name] = m

    @property
    def loaded(self) -> bool:
        return bool(self._by_id)

    def message(self, can_id: int, ext: bool):
        return self._by_id.get((can_id, ext)) or self._by_id.get((can_id, not ext))

    def by_name(self, name: str):
        m = self._by_name.get(name)
        if m is None:
            raise ValueError(f"{name} is not in the DBC in use")
        return m

    def decode(self, can_id: int, ext: bool, data: bytes) -> dict | None:
        m = self.message(can_id, ext)
        if m is None:
            return None
        try:
            values = m.decode(data, decode_choices=True, scaling=True, allow_truncated=True)
        except Exception as e:
            return {"m": m.name, "err": str(e)}
        return {"m": m.name, "s": {k: (str(v) if not isinstance(v, (int, float)) else _num(v))
                                   for k, v in values.items()}}

    def encode(self, name: str, signals: dict) -> tuple[int, bool, bytes]:
        m = self.by_name(name)
        values = {}
        for s in m.signals:
            v = signals.get(s.name, s.initial if s.initial is not None else 0)
            if isinstance(v, str) and s.choices:
                lookup = {str(n): k for k, n in s.choices.items()}
                if v not in lookup:
                    raise ValueError(f"{s.name}: {v!r} is not one of {', '.join(lookup)}")
                v = lookup[v]
            elif isinstance(v, str):
                v = float(v)
            values[s.name] = v
        data = m.encode(values, scaling=True, strict=True)
        return m.frame_id, bool(m.is_extended_frame), bytes(data)

    def describe(self) -> dict:
        msgs = []
        for m in sorted(self._by_id.values(), key=lambda m: m.frame_id):
            msgs.append({
                "name": m.name, "id": m.frame_id, "ext": bool(m.is_extended_frame), "dlc": m.length,
                "cycle": m.cycle_time, "senders": list(m.senders or []),
                "signals": [{
                    "name": s.name, "unit": s.unit or "", "min": _num(s.minimum), "max": _num(s.maximum),
                    "scale": _num(s.scale), "offset": _num(s.offset),
                    "initial": _num(s.initial) if s.initial is not None else None,
                    "choices": {str(k): str(v) for k, v in (s.choices or {}).items()} or None,
                } for s in m.signals],
            })
        return {"files": [p.name for p in self.paths], "error": self.error, "messages": msgs}


# ---- library: which DBC files exist, which are in use, and swapping them at runtime ----------

SAFE_NAME = re.compile(r"^[\w .()+-]{1,120}\.dbc$", re.IGNORECASE)


def parse_text(raw: bytes) -> tuple[set[tuple[int, bool]], int]:
    """Parse DBC bytes the way cantools reads files (cp1252); returns its ids. Raises on error."""
    if cantools is None:
        raise ValueError("cantools is not installed: run pip3 install cantools")
    db = cantools.database.load_string(raw.decode("cp1252", errors="replace"), database_format="dbc",
                                       strict=False)
    return {(m.frame_id, bool(m.is_extended_frame)) for m in db.messages}, len(db.messages)


class DbcLibrary:
    """The .dbc files in a folder (plus any given on the command line), which of them are
    active, and the merged Dbc built from the active ones.

    A file that appears or is uploaded under a new name becomes active and switches off any
    active file that defines the same IDs (an older version of the same DBC). A file that is
    edited in place is reloaded. If a file stops parsing, the last good Dbc stays in use and the
    error is reported until the file is fixed.
    """

    def __init__(self, folder: Path, extra: list[Path] | None = None, state: Path | None = None,
                 default_active: list[Path] | None = None):
        self.folder = folder
        self.extra = [Path(p).resolve() for p in (extra or [])]
        self.state = state
        self.lock = threading.RLock()
        self._info: dict[Path, dict] = {}       # path -> {sig, ids, count, error}
        self.problem: str | None = None         # parse error in an active file, last good still in use
        saved = self._read_state()
        files = self.files()
        if saved is not None:
            self.active = [p for p in files if p.name in saved]
        elif default_active is not None:
            self.active = [Path(p).resolve() for p in default_active]
        else:
            self.active = list(files)
        self._sig = self._signature()
        self._scan()
        self.dbc = Dbc(self.active)
        self.problem = self.dbc.error

    # -- files --
    def files(self) -> list[Path]:
        found = sorted(p.resolve() for p in self.folder.glob("*.dbc") if p.is_file())
        return found + [p for p in self.extra if p not in found and p.is_file()]

    def _signature(self):
        out = []
        for p in self.files():
            try:
                st = p.stat()
                out.append((str(p), st.st_mtime_ns, st.st_size))
            except OSError:
                pass
        return tuple(out)

    def _scan(self):
        for p in self.files():
            st = p.stat()
            sig = (st.st_mtime_ns, st.st_size)
            if self._info.get(p, {}).get("sig") == sig:
                continue
            try:
                ids, count = parse_text(p.read_bytes())
                self._info[p] = {"sig": sig, "ids": ids, "count": count, "error": None}
            except Exception as e:
                self._info[p] = {"sig": sig, "ids": set(), "count": 0, "error": f"{p.name}: {e}"}
        for p in list(self._info):
            if not p.exists():
                del self._info[p]

    def _read_state(self):
        if not self.state or not self.state.exists():
            return None
        try:
            return set(json.loads(self.state.read_text()).get("active_dbc", []))
        except (OSError, ValueError):
            return None

    def _write_state(self):
        if not self.state:
            return
        try:
            data = json.loads(self.state.read_text()) if self.state.exists() else {}
        except (OSError, ValueError):
            data = {}
        data["active_dbc"] = [p.name for p in self.active]
        self.state.write_text(json.dumps(data, indent=2) + "\n")

    # -- changes --
    def _activate_new(self, path: Path) -> list[str]:
        """Make `path` active; switch off active files it supersedes (shared IDs)."""
        ids = self._info.get(path, {}).get("ids", set())
        off = [p for p in self.active if p != path and ids & self._info.get(p, {}).get("ids", set())]
        self.active = [p for p in self.active if p not in off]
        if path not in self.active:
            self.active.append(path)
        return [p.name for p in off]

    def _rebuild(self) -> bool:
        """Rebuild the merged Dbc; keep the old one if an active file no longer parses."""
        self.active = [p for p in self.active if p.exists()]
        new = Dbc(self.active)
        if new.error and self.dbc.loaded:
            self.problem = new.error + " (still decoding with the last version that loaded)"
            return False
        self.dbc, self.problem = new, new.error
        return True

    def poll(self) -> str | None:
        """Pick up files added, edited or removed on disk. Returns a note if anything changed."""
        with self.lock:
            sig = self._signature()
            if sig == self._sig:
                return None
            old = {s[0]: s[1:] for s in self._sig}
            self._sig = sig
            self._scan()
            notes = []
            for path_str, *rest in sig:
                p = Path(path_str)
                if path_str not in old and self._info[p]["error"]:
                    notes.append(f"Found {p.name} but it does not parse: {self._info[p]['error']}")
                elif path_str not in old:
                    off = self._activate_new(p)
                    notes.append(f"Found {p.name}" + (f", replacing {', '.join(off)}" if off else ""))
                elif path_str in old and old[path_str] != tuple(rest) and p in self.active:
                    notes.append(f"Reloaded {p.name}")
            gone = [p.name for p in self.active if not p.exists()]
            if gone:
                notes.append(f"{', '.join(gone)} was removed")
            if not notes:
                return None
            ok = self._rebuild()
            self._write_state()
            return "; ".join(notes) + ("" if ok else f". {self.problem}")

    def upload(self, name: str, raw: bytes) -> str:
        name = Path(name).name
        if not SAFE_NAME.match(name):
            raise ValueError("the file name must end in .dbc and use letters, digits, spaces, . _ - ( ) +")
        try:
            parse_text(raw)
        except Exception as e:
            raise ValueError(f"{name} does not parse as a DBC: {e}") from None
        with self.lock:
            path = (self.folder / name).resolve()
            existed = path.exists()
            path.write_bytes(raw)
            self._sig = self._signature()
            self._scan()
            off = self._activate_new(path)
            self._rebuild()
            self._write_state()
        note = f"{'Updated' if existed else 'Loaded'} {name}"
        return note + (f", replacing {', '.join(off)}" if off else "")

    def set_active(self, names: list[str]) -> str:
        with self.lock:
            by_name = {p.name: p for p in self.files()}
            unknown = [n for n in names if n not in by_name]
            if unknown:
                raise ValueError(f"no such DBC: {', '.join(unknown)}")
            self.active = [by_name[n] for n in names]
            self._rebuild()
            self._write_state()
        return "Using " + (", ".join(names) if names else "no DBC")

    def describe(self) -> dict:
        with self.lock:
            d = self.dbc.describe()
            d["error"] = self.problem
            d["library"] = [{
                "name": p.name, "active": p in self.active,
                "messages": self._info.get(p, {}).get("count", 0),
                "error": self._info.get(p, {}).get("error"),
                "modified": p.stat().st_mtime if p.exists() else None,
                "folder": str(p.parent),
            } for p in self.files()]
            d["folder"] = str(self.folder)
            return d
