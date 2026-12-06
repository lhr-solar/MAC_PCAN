#!/usr/bin/env bash
# One-step install for macOS and Linux (Windows: setup.ps1). Safe to run again (it updates in place).
#
#   ./setup.sh               # install: .venv in this folder + canui/canrecv/bustest in ~/.local/bin
#   ./setup.sh --uninstall   # remove both
#
# Uses the first python3 on your PATH (3.9 or newer). To pick another: PYTHON=python3.13 ./setup.sh
set -euo pipefail
cd "$(dirname "$0")"
HERE="$(pwd)"
VENV="$HERE/.venv"
BIN="$HOME/.local/bin"
CMDS=(canui canrecv bustest)

say() { printf '\033[1m==\033[0m %s\n' "$*"; }
die() { printf '\033[31mError:\033[0m %s\n' "$*" >&2; exit 1; }

if [[ "${1:-}" == "--uninstall" ]]; then
    for c in "${CMDS[@]}"; do
        if [[ -L "$BIN/$c" && "$(readlink "$BIN/$c")" == "$VENV/"* ]]; then rm "$BIN/$c"; echo "removed $BIN/$c"; fi
    done
    rm -rf "$VENV" && echo "removed $VENV"
    exit 0
fi
[[ $# -eq 0 ]] || { sed -n '2,7p' "$0" | sed 's/^# \{0,1\}//'; exit 1; }
OS="$(uname)"

# ---- Python ------------------------------------------------------------------------------
PY="${PYTHON:-python3}"
if [[ "$OS" == Darwin ]]; then
    hint="'xcode-select --install' or 'brew install python'"
else
    hint="your package manager, e.g. 'sudo apt install python3 python3-venv'"
fi
command -v "$PY" >/dev/null || die "$PY not found. Install Python with $hint."
if [[ "$OS" == Darwin && "$(command -v "$PY")" == /usr/bin/python3 ]] && ! xcode-select -p >/dev/null 2>&1; then
    die "Apple's python3 needs the Command Line Tools. Run 'xcode-select --install', then run this again."
fi
"$PY" -c 'import sys; sys.exit(sys.version_info < (3, 9))' \
    || die "$("$PY" --version 2>&1) is too old; need 3.9 or newer ($hint)."
say "Using $("$PY" --version 2>&1) ($(command -v "$PY"))"

# ---- virtual environment -----------------------------------------------------------------
# Rebuild it if it's broken or was made by another Python (e.g. after a Homebrew upgrade).
want="$("$PY" -c 'import sys; print(sys.version.split()[0])')"
have="$("$VENV/bin/python" -c 'import sys; print(sys.version.split()[0])' 2>/dev/null || true)"
if [[ "$have" != "$want" ]]; then
    if [[ -d "$VENV" ]]; then say "Rebuilding .venv (was ${have:-broken})"; fi
    rm -rf "$VENV"
    if ! "$PY" -m venv "$VENV" >/dev/null 2>&1; then
        rm -rf "$VENV"
        [[ "$OS" == Linux ]] && die "Python's venv module is missing. On Debian/Ubuntu: sudo apt install python3-venv"
        die "could not create a virtual environment with $PY"
    fi
fi

say "Installing (pyusb, libusb, cantools, python-can)"
LOG="$VENV/install.log"
pipq() {
    "$VENV/bin/python" -m pip install --disable-pip-version-check "$@" >>"$LOG" 2>&1 \
        || { tail -25 "$LOG"; die "install failed (full log: $LOG). Are you online?"; }
}
: >"$LOG"
pipq --upgrade pip                     # Apple's Python ships a pip too old for editable installs
pipq --editable "$HERE"

# ---- commands on PATH --------------------------------------------------------------------
mkdir -p "$BIN"
for c in "${CMDS[@]}"; do
    if [[ -e "$BIN/$c" && ! -L "$BIN/$c" ]]; then
        echo "   skipped $BIN/$c: a file that isn't ours is already there (use $VENV/bin/$c)"
    else
        ln -sfn "$VENV/bin/$c" "$BIN/$c"
    fi
done

on_path=0
case ":$PATH:" in *":$BIN:"*) on_path=1 ;; esac
if [[ $on_path -eq 0 ]]; then
    case "$OS:${SHELL:-}" in
        Darwin:*/bash) rc="$HOME/.bash_profile" ;;
        Darwin:*)      rc="$HOME/.zprofile" ;;
        *:*/zsh)       rc="$HOME/.zshrc" ;;
        *)             rc="$HOME/.bashrc" ;;
    esac
    line='export PATH="$HOME/.local/bin:$PATH"'
    if grep -qsF "$line" "$rc"; then
        :   # already added by an earlier run; this shell just hasn't picked it up
    elif [[ -t 0 ]]; then
        read -r -p "Add ~/.local/bin to your PATH (in $rc) so 'canui' works in any terminal? [Y/n] " ans
        if [[ ! "$ans" =~ ^[Nn] ]]; then
            printf '\n# canui / canrecv / bustest (MAC_PCAN)\n%s\n' "$line" >> "$rc"
            echo "   added to $rc"
        fi
    fi
fi

# ---- check -------------------------------------------------------------------------------
if [[ "$OS" == Linux ]]; then
    command -v ip >/dev/null || echo "   Note: the 'ip' command is missing; install iproute2 (needed for SocketCAN)."
    modinfo peak_usb >/dev/null 2>&1 || [[ -d /sys/module/peak_usb ]] \
        || echo "   Note: this kernel has no peak_usb driver; use --interface peakusb (libusb) instead."
fi
say "Looking for adapters"
if [[ "$OS" == Darwin ]]; then
    "$VENV/bin/python" -c 'from peakusb.bus import _backend; _backend()' || die "libusb failed to load"
fi
"$VENV/bin/canrecv" --list

echo
say "Done. Commands: canui (browser monitor), canrecv (command line), bustest (dev board test)"
if [[ $on_path -eq 0 ]]; then
    if grep -qsF 'export PATH="$HOME/.local/bin:$PATH"' "${rc:-/dev/null}"; then
        echo "   Open a new terminal tab first (this one doesn't have ~/.local/bin on its PATH yet)."
    else
        echo "   ~/.local/bin isn't on your PATH, so run them as $VENV/bin/canui etc."
    fi
fi
echo "   Try it without hardware:  canui --demo"
echo "   With your board:          cd <folder with your .dbc files> && canui --bitrate 500k"
