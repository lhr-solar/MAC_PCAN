#!/usr/bin/env bash
# Build a platform test from 2027-Firmware and flash it to the dev board.
#
#   ./flash_board.sh                 # pcan_link test over USB (boot switch)
#   ./flash_board.sh --stlink        # same, through an ST-Link (no switch needed)
#   ./flash_board.sh blinky          # any test in firmware/platform/tests/Src/<name>_test.c
#
# Then run: bustest
set -euo pipefail

TEST=pcan_link
METHOD=usb
for arg in "$@"; do
    case "$arg" in
        --stlink) METHOD=stlink ;;
        -h|--help) sed -n '2,8p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        -*) echo "Unknown option $arg (try --help)"; exit 1 ;;
        *) TEST="$arg" ;;
    esac
done

REPO="$(cd "$(dirname "$0")/../2027-Firmware" && pwd)"
SRC="$REPO/firmware/platform/tests/Src/${TEST}_test.c"
PROG="$(command -v STM32_Programmer_CLI || echo /Applications/STMicroelectronics/STM32Cube/STM32CubeProgrammer/STM32CubeProgrammer.app/Contents/Resources/bin/STM32_Programmer_CLI)"
[[ -f "$SRC" ]] || { echo "No test called $TEST ($SRC not found)"; exit 1; }

dfu_present() {   # STM32 bootloader, USB 0483:df11
    if command -v ioreg >/dev/null; then
        ioreg -p IOUSB -l -w0 | grep -q '"USB Product Name" = "DFU in FS Mode"'
    else
        for d in /sys/bus/usb/devices/*; do
            [[ "$(cat "$d/idVendor" 2>/dev/null)" == 0483 && "$(cat "$d/idProduct" 2>/dev/null)" == df11 ]] && return 0
        done
        return 1
    fi
}
in_shell() { (cd "$REPO" && nix develop -c bash -c "cd firmware/platform && $1" 2>&1 \
    | grep -v -E "^warning: Git tree|nix_hook|^Dev environment|^ARM cross"); }

echo "== Building $TEST"
in_shell "make TEST=$TEST" | grep -E "error|warning:|Linking" || true
[[ -f "$REPO/firmware/platform/build/App.bin" ]] || { echo "Build failed"; exit 1; }

if [[ "$METHOD" == stlink ]]; then
    echo "== Flashing through the ST-Link"
    in_shell "make flash" | tail -5
    echo
    echo "Done. The board resets and runs the test."
    exit 0
fi

if ! dfu_present; then
    echo
    echo "== Put the board in boot mode:"
    echo "   1. Flip the boot switch to BOOT."
    echo "   2. Press reset (or unplug and replug the board's USB)."
    echo "   Waiting for it to appear..."
    until dfu_present; do sleep 0.5; done
fi

echo "== Flashing over USB"
in_shell "make flash-usb" | grep -E "Device name|File download complete|verified|ERROR|Error|✅|❌" || true

# Start it now so it can be tested right away; this lasts until the next reset.
"$PROG" -c port=usb1 -s 0x08000000 >/dev/null 2>&1 || true

echo
echo "== Flashed and running."
echo "   Now flip the boot switch back to NORMAL. Otherwise the next reset or power cycle"
echo "   starts the bootloader instead of the test."
echo
echo "   Then: bustest"
