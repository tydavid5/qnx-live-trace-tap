#!/bin/sh
# deploy.sh - deploy helper for Live Trace Tap (HOST side, Linux).
#
# Builds the demo workload with the QNX toolchain, puts it into a
# QNX 8.0 UEFI boot image for QEMU, boots the image with OVMF, and
# leaves the target serial console on a unix socket for the expect
# driver (target/drive-console.exp), which starts live tracing,
# runs the workload, and captures the traceprinter text back to
# the host.
#
# STATUS: UPDATED 2026-11-13. SDP 8.0 is installed at $HOME/qnx800
# and the generic x86_64 BSP at $HOME/qnx-bsp-x86_64. The image
# build (steps 1-2), the OVMF boot (step 3) and the console driver
# (step 4, target/drive-console.exp) all RAN FOR REAL on 2026-11-13:
# QNX 8.0 booted in QEMU, the workload ran on the target, and real
# traceprinter text was captured and parsed (see TEST_RESULTS.md).
# QEMU and OVMF were installed by apt on 2026-11-13 (they were absent
# from the VM despite an earlier install note).
#
# Prerequisites:
#   source $HOME/qnx800/qnxsdp-env.sh
#   export BSP_ROOT=$HOME/qnx-bsp-x86_64
#   OVMF firmware installed (apt install ovmf)
#
# Usage:
#   ./target/deploy.sh [seconds]     # default run: 20 seconds
#   ./target/deploy.sh --build-only  # build image, do not boot QEMU

set -e

SECONDS_RUN="${1:-20}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"

if [ "$1" = "--build-only" ]; then
    SECONDS_RUN=20
    BUILD_ONLY=1
fi

# --- Guard: the SDP must be installed and sourced -----------------------
if [ -z "$QNX_HOST" ] || [ -z "$QNX_TARGET" ]; then
    echo "deploy.sh: QNX SDP 8.0 is not installed or not sourced." >&2
    echo "  Run: source $HOME/qnx800/qnxsdp-env.sh" >&2
    exit 2
fi

command -v qcc >/dev/null || { echo "deploy.sh: qcc not found" >&2; exit 2; }
command -v mkifs >/dev/null || { echo "deploy.sh: mkifs not found" >&2; exit 2; }
command -v qemu-system-x86_64 >/dev/null || {
    echo "deploy.sh: qemu-system-x86_64 not found" >&2; exit 2; }

BSP_ROOT="${BSP_ROOT:-$HOME/qnx-bsp-x86_64}"
BUILD_DIR="$PROJECT_DIR/build"
mkdir -p "$BUILD_DIR"

# --- 1. Build the workload for the QNX target ---------------------------
echo "[1/5] building workload with qcc..."
qcc -Vgcc_ntox86_64 -o "$BUILD_DIR/workload" "$PROJECT_DIR/target/workload.c"

# --- 2. Build the UEFI boot image --------------------------------------
# The generic x86_64 BSP ships its own buildfile
# (generic-uefi/x86_64-generic-uefi.build). We copy it and append the
# workload, the trace script and traceprinter, instead of inventing a
# buildfile. mkifs writes a UEFI .efi directly from this buildfile
# (see the BSP Makefile: mkifs -r install buildfile.efi).
echo "[2/5] building boot image with mkifs..."
BSP_BUILD="$BSP_ROOT/images/generic-uefi/x86_64-generic-uefi.build"
if [ ! -f "$BSP_BUILD" ]; then
    echo "deploy.sh: BSP buildfile not found at $BSP_BUILD" >&2
    echo "  Set BSP_ROOT to the unzipped generic x86_64 BSP." >&2
    exit 2
fi
cp "$BSP_BUILD" "$BUILD_DIR/livetap.build"
# The BSP buildfile lists /sbin/devb-sdmmc, which SDP 8.0 does not ship
# (no devb-sdmmc in $QNX_TARGET/x86_64/sbin). QEMU has no SDMMC device
# with the PCI ID blk-start.sh looks for, so dropping the entry is safe.
sed -i '/^\/sbin\/devb-sdmmc=devb-sdmmc$/d' "$BUILD_DIR/livetap.build"
# Drop the serial debug channel from startup-x86. This was tried
# first for the 2026-11-13 boot hang and did NOT fix it; the real
# cause was the missing XSAVE feature (see the -cpu max note below).
# The sed is kept because the debug channel is not needed: the
# shell still comes up on /dev/ser1 via devc-ser8250, and the
# startup script's display_msg lines reach the console anyway.
sed -i 's/startup-x86 -D8250\.\.115200/startup-x86/' "$BUILD_DIR/livetap.build"
cat >> "$BUILD_DIR/livetap.build" <<EOF
# Live Trace Tap additions: demo workload, trace scripts, traceprinter.
# Files land in /proc/boot/ on the target.
[data=copy]
workload=$BUILD_DIR/workload
start-trace.sh=$PROJECT_DIR/target/start-trace.sh
stream-test.sh=$PROJECT_DIR/target/stream-test.sh
mkqnx6fs=$QNX_TARGET/x86_64/sbin/mkqnx6fs
/usr/bin/traceprinter=traceprinter
EOF
mkifs -r "$BSP_ROOT/install" "$BUILD_DIR/livetap.build" "$BUILD_DIR/livetap.efi"
ls -l "$BUILD_DIR/livetap.efi"

if [ -n "$BUILD_ONLY" ]; then
    echo "build only: image at $BUILD_DIR/livetap.efi"
    exit 0
fi

# --- 3. Boot QEMU with OVMF ---------------------------------------------
echo "[3/5] booting QEMU with the Live Trace Tap image..."
OVMF_CODE=/usr/share/OVMF/OVMF_CODE_4M.fd
OVMF_VARS_SRC=/usr/share/OVMF/OVMF_VARS_4M.fd
if [ ! -f "$OVMF_CODE" ]; then
    echo "deploy.sh: OVMF firmware not found at $OVMF_CODE" >&2
    echo "  Install it: apt-get install -y ovmf" >&2
    exit 2
fi
# OVMF vars must be writable: use a private copy per boot.
cp "$OVMF_VARS_SRC" "$BUILD_DIR/OVMF_VARS.fd"
# FAT drive holding the EFI binary; OVMF boots EFI/BOOT/BOOTX64.EFI.
EFIDIR="$BUILD_DIR/efidir"
mkdir -p "$EFIDIR/EFI/BOOT"
cp "$BUILD_DIR/livetap.efi" "$EFIDIR/EFI/BOOT/BOOTX64.EFI"

# Serial console on a unix socket (driven by target/drive-console.exp),
# monitor on a second socket. Host is short on RAM: 512 MB guest.
# -cpu max is REQUIRED: QNX 8.0 startup halts deliberately (infinite
# jmp at the CPUID check) when the CPU lacks XSAVE (CPUID.1:ECX bit
# 26), and procnto then stalls writing CR4 bits for features the
# default qemu64 model does not have. -cpu max gives TCG's full
# feature set (XSAVE, SMEP, SMAP, FSGSBASE and friends).
qemu-system-x86_64 -machine q35 -cpu max -m 512 -smp 2 \
    -drive if=pflash,format=raw,readonly=on,file="$OVMF_CODE" \
    -drive if=pflash,format=raw,file="$BUILD_DIR/OVMF_VARS.fd" \
    -drive file=fat:rw:"$EFIDIR",format=raw \
    -display none \
    -serial unix:"$BUILD_DIR/serial.sock",server,nowait \
    -monitor unix:"$BUILD_DIR/mon.sock",server,nowait > "$BUILD_DIR/qemu.log" 2>&1 &
QEMU_PID=$!
echo "$QEMU_PID" > "$BUILD_DIR/qemu.pid"
trap 'kill $QEMU_PID 2>/dev/null; exit' INT TERM

# --- 4. Target console: driven by target/drive-console.exp -------------
echo "[4/5] QEMU running (pid $QEMU_PID)."
echo "      Serial socket: $BUILD_DIR/serial.sock"
echo "      Monitor socket: $BUILD_DIR/mon.sock"
echo "      Run the console driver to start tracing and the workload:"
echo "        ./target/drive-console.exp $SECONDS_RUN"
echo "      Or connect by hand:"
echo "        socat - UNIX-CONNECT:$BUILD_DIR/serial.sock"

# --- 5. Keep QEMU up until the operator stops it -------------------------
wait $QEMU_PID
