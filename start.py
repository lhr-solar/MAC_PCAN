#!/usr/bin/env python3
"""Set up the PCAN-USB tools and start reading CAN. The only script you need to run.

    python3 start.py                        macOS and Linux (Windows: py start.py)
    python3 start.py --bitrate 250k         options go to the CAN monitor (see: canui --help)
    python3 start.py --bitrate auto         find the bus's bit rate by listening
    python3 start.py --demo                 try the monitor without hardware
    python3 start.py canrecv --bitrate 1M   run another tool instead: canrecv or bustest

    python3 start.py --setup-only           install or update, then stop
    python3 start.py --add-to-path          put the commands on PATH without asking
    python3 start.py --reinstall            reinstall everything
    python3 start.py --uninstall            remove what this script installed

The first run makes a .venv folder here, installs everything into it, offers to put canui,
canrecv and bustest on your PATH, looks for the adapter, and opens the CAN monitor in your
browser. Later runs go straight to the monitor.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
VENV = HERE / ".venv"
WINDOWS = os.name == "nt"
SYSTEM = platform.system()                       # "Darwin", "Linux" or "Windows"
SCRIPTS = VENV / ("Scripts" if WINDOWS else "bin")
VPY = SCRIPTS / ("python.exe" if WINDOWS else "python")
STATE = VENV / "start-state.json"
LOG = VENV / "install.log"
BIN = Path.home() / ".local" / "bin"
TOOLS = ("canui", "canrecv", "bustest")
OWN_FLAGS = {"--setup-only", "--add-to-path", "--reinstall", "--uninstall", "-h", "--help"}
PEAK_DRIVERS_URL = "https://www.peak-system.com/support/downloads/drivers/"

INTERACTIVE = sys.stdin.isatty() and sys.stdout.isatty()
if WINDOWS:
    os.system("")                                # lets the Windows console show colours
BOLD, RED, YELLOW, RESET = (("\033[1m", "\033[31m", "\033[33m", "\033[0m")
                            if sys.stdout.isatty() and not os.environ.get("NO_COLOR") else ("",) * 4)


def say(msg: str) -> None:
    print(f"{BOLD}=={RESET} {msg}", flush=True)


def note(msg: str) -> None:
    print(f"{YELLOW}   {msg}{RESET}", flush=True)


def die(msg: str) -> None:
    print(f"{RED}Error:{RESET} {msg}", file=sys.stderr, flush=True)
    sys.exit(1)


def ask(question: str, default: bool = True) -> bool | None:
    """True/False for a typed answer; None when there is nobody to answer."""
    if not INTERACTIVE:
        return None
    hint = "[Y/n]" if default else "[y/N]"
    try:
        ans = input(f"   {question} {hint} ").strip().lower()
    except EOFError:
        print()
        return None
    return default if not ans else ans.startswith("y")


def tool_path(tool: str) -> Path:
    return SCRIPTS / (tool + ".exe" if WINDOWS else tool)


def load_state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    STATE.write_text(json.dumps(state, indent=1))


# ---- Python and the virtual environment -----------------------------------------------------

def check_python() -> None:
    if sys.version_info < (3, 9):
        hint = {"Darwin": "brew install python, or https://www.python.org/downloads/",
                "Windows": "https://www.python.org/downloads/"}.get(SYSTEM, "your package manager")
        die(f"Python {platform.python_version()} is too old; 3.9 or newer is needed ({hint}).")


def venv_works() -> bool:
    if not VPY.exists():
        return False
    try:
        r = subprocess.run([str(VPY), "-c", "import sys; sys.exit(sys.version_info < (3, 9))"],
                           capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


def make_venv() -> None:
    if venv_works():
        return
    if VENV.exists():
        say("Rebuilding .venv (the Python it was made with has changed or gone)")
        shutil.rmtree(VENV, ignore_errors=True)
    say(f"Using Python {platform.python_version()} ({sys.executable})")
    r = subprocess.run([sys.executable, "-m", "venv", str(VENV)], capture_output=True, text=True)
    if r.returncode != 0:
        shutil.rmtree(VENV, ignore_errors=True)
        if SYSTEM == "Linux":
            die("Python's venv module is missing. On Debian/Ubuntu: sudo apt install python3-venv\n"
                + r.stderr.strip())
        die("could not create a virtual environment:\n" + (r.stderr or r.stdout).strip())


def installed_ok() -> bool:
    if not all(tool_path(t).exists() for t in TOOLS):
        return False
    r = subprocess.run([str(VPY), "-c", "import peakusb, can, usb, cantools, libusb_package"],
                       capture_output=True)
    return r.returncode == 0


def install(state: dict, force: bool) -> bool:
    """Install or update the package into .venv. Returns True if anything was installed."""
    stamp = hashlib.sha256((HERE / "pyproject.toml").read_bytes()).hexdigest()
    if not force and state.get("stamp") == stamp and installed_ok():
        return False
    say("Installing (pyusb, libusb, python-can, cantools). The first time takes a minute")
    with open(LOG, "w") as log:
        for args in (["--upgrade", "pip"], ["--editable", str(HERE)]):   # Apple's pip is too old for -e
            r = subprocess.run([str(VPY), "-m", "pip", "install", "--disable-pip-version-check", *args],
                               stdout=log, stderr=subprocess.STDOUT)
            if r.returncode != 0:
                log.flush()
                print("\n".join(LOG.read_text(errors="replace").splitlines()[-25:]))
                die(f"install failed (full log: {LOG}). Are you online?")
    state["stamp"] = stamp
    save_state(state)
    return True


# ---- commands on PATH -----------------------------------------------------------------------

def on_path(folder: Path) -> bool:
    norm = (lambda p: os.path.normcase(os.path.normpath(p))) if WINDOWS else os.path.normpath
    return norm(str(folder)) in {norm(p) for p in os.environ.get("PATH", "").split(os.pathsep) if p}


def link_commands() -> None:
    BIN.mkdir(parents=True, exist_ok=True)
    for t in TOOLS:
        target = tool_path(t)
        if WINDOWS:
            shim = BIN / f"{t}.cmd"
            if shim.exists() and str(SCRIPTS) not in shim.read_text(errors="replace"):
                note(f"left {shim} alone: it isn't ours")
                continue
            shim.write_bytes(f'@"{target}" %*\r\n'.encode("oem", errors="replace"))
        else:
            link = BIN / t
            if link.is_symlink() or link.exists():
                if not link.is_symlink():
                    note(f"left {link} alone: it isn't ours")
                    continue
                link.unlink()
            link.symlink_to(target)


def _rc_file() -> Path:
    shell = os.environ.get("SHELL", "")
    if SYSTEM == "Darwin":
        return Path.home() / (".bash_profile" if shell.endswith("bash") else ".zprofile")
    return Path.home() / (".zshrc" if shell.endswith("zsh") else ".bashrc")


def _windows_user_path() -> str:
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
        try:
            return winreg.QueryValueEx(key, "Path")[0]
        except FileNotFoundError:
            return ""


def _windows_add_to_user_path() -> None:
    import ctypes
    import winreg
    current = _windows_user_path()
    new = f"{current.rstrip(';')};{BIN}" if current else str(BIN)
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, "Path", 0, winreg.REG_EXPAND_SZ, new)
    # tell Explorer, so terminals opened from now on see it
    ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, "Environment", 0x0002, 5000, None)


def add_to_path(state: dict, force: bool) -> str:
    """Returns how the user reaches the commands: 'path', 'new-terminal' or 'venv'."""
    if on_path(BIN):
        return "path"
    if WINDOWS:
        if str(BIN).lower() in _windows_user_path().lower():
            return "new-terminal"
    else:
        line = 'export PATH="$HOME/.local/bin:$PATH"'
        rc = _rc_file()
        if rc.exists() and line in rc.read_text(errors="replace"):
            return "new-terminal"
    if not force:
        if state.get("path_answer") == "no":
            return "venv"
        yes = ask(f"Add the canui, canrecv and bustest commands to your PATH ({BIN}) so they "
                  "work in any terminal?")
        if not yes:
            if yes is False:                     # a real "no": don't ask on every run
                state["path_answer"] = "no"
                save_state(state)
            return "venv"
    if WINDOWS:
        _windows_add_to_user_path()
        print("   added to your user PATH")
    else:
        with open(rc, "a") as f:
            f.write(f"\n# canui / canrecv / bustest (MAC_PCAN)\n{line}\n")
        print(f"   added to {rc}")
    return "new-terminal"


# ---- per-OS checks --------------------------------------------------------------------------

def check_platform(state: dict) -> None:
    if SYSTEM == "Linux":
        if not shutil.which("ip"):
            note("The 'ip' command is missing; install iproute2 (needed for SocketCAN).")
        has_driver = Path("/sys/module/peak_usb").exists()
        if not has_driver and shutil.which("modinfo"):
            has_driver = subprocess.run(["modinfo", "peak_usb"], capture_output=True).returncode == 0
        if not has_driver:
            note("This kernel has no peak_usb driver; the tools will need --interface peakusb.")
    elif WINDOWS:
        if not (Path(os.environ.get("WINDIR", r"C:\Windows")) / "System32" / "PCANBasic.dll").exists():
            note("PEAK's driver isn't installed. It's the easiest way to use the PCAN-USB on Windows:")
            note("install 'PEAK-System Driver Setup' (and the PCAN-Basic API if it's offered separately).")
            note(PEAK_DRIVERS_URL)
            if not state.get("peak_page_offered"):
                answer = ask("Open that page now?")
                if answer:
                    import webbrowser
                    webbrowser.open(PEAK_DRIVERS_URL)
                if answer is not None:
                    state["peak_page_offered"] = True
                    save_state(state)


def list_adapters() -> bool:
    r = subprocess.run([str(tool_path("canrecv")), "--list"], capture_output=True, text=True)
    out = (r.stdout + r.stderr).strip()
    lines = [ln for ln in out.splitlines() if ln and not ln.startswith("Default interface")]
    found = [ln for ln in lines if ": PCAN-USB" in ln or ": SocketCAN (" in ln or ": PEAK driver" in ln]
    for ln in lines:
        print(f"   {ln}")
    return bool(found)


# ---- uninstall and main ---------------------------------------------------------------------

def uninstall() -> None:
    for t in TOOLS:
        p = BIN / (f"{t}.cmd" if WINDOWS else t)
        ours = (p.is_symlink() and str(os.readlink(p)).startswith(str(VENV))) if not WINDOWS else \
            (p.exists() and str(SCRIPTS) in p.read_text(errors="replace"))
        if ours:
            p.unlink()
            print(f"removed {p}")
    if VENV.exists():
        shutil.rmtree(VENV)
        print(f"removed {VENV}")
    print(f"(The PATH entry for {BIN} was left in place; it does no harm.)")


def main(argv: list[str]) -> None:
    flags = {a for a in argv if a in OWN_FLAGS}
    rest = [a for a in argv if a not in OWN_FLAGS]
    if flags & {"-h", "--help"} and not rest:
        print(__doc__)
        return
    if "--uninstall" in flags:
        uninstall()
        return

    check_python()
    first_time = not VPY.exists()
    make_venv()
    state = load_state()
    installed = install(state, force="--reinstall" in flags)
    link_commands()
    reach = add_to_path(state, force="--add-to-path" in flags)
    if installed or first_time:
        check_platform(state)
        say("Ready. Commands: canui (browser monitor), canrecv (command line), bustest (dev board test)")
        if reach == "new-terminal":
            print("   In a new terminal you can run them directly, e.g. canui --bitrate 250k")
        elif reach == "venv":
            print(f"   Run them as {tool_path('canui')} etc., or always through this script.")

    if "--setup-only" in flags:
        return

    tool, args = "canui", rest
    if rest and rest[0] in TOOLS:
        tool, args = rest[0], rest[1:]
    if tool == "canui" and "--demo" not in args and not any(a in ("-h", "--help") for a in args):
        say("Looking for the adapter")
        if not list_adapters():
            note("No adapter found yet. The monitor will connect as soon as you plug it in.")
            note("No hardware with you? Stop with Ctrl+C and run: start.py --demo")
    exe = str(tool_path(tool))
    say(f"Starting {tool}" + (" (Ctrl+C to stop)" if tool != "bustest" else ""))
    if WINDOWS:                                    # os.exec* misbehaves in the Windows console
        try:
            sys.exit(subprocess.call([exe, *args]))
        except KeyboardInterrupt:
            sys.exit(130)
    os.execv(exe, [exe, *args])


if __name__ == "__main__":
    main(sys.argv[1:])
