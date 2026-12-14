#!/bin/sh
# stream-test.sh - live streaming test for Live Trace Tap (QNX target).
#
# RUNS ON THE QNX TARGET, as root. Tests the FIFO streaming path:
# tracelogger streams binary .kev events to a named FIFO, traceprinter
# reads the FIFO and prints text to the serial console as events
# arrive. The host parses that text live.
#
# THE FIFO LIVES ON /var (not a RAM disk): /var is a real mounted
# filesystem (/dev/fs9p0, type flash, RAM-backed devf-ram 16 MB, see
# `mount` output), fully writable, mkdir works, and mkfifo works on
# it (verified live 2026-11-13, probe round 4: MKFIFO_VAR_OK,
# prw-rw-rw- trace.fifo). The FIFO carries bytes through, nothing
# is stored, so the 16 MB size is no constraint.
#
# The RAM-disk path was ALSO made to work and is the fallback if the
# /var FIFO ever fails to pass data. Lessons from the live probes
# (2026-11-13, probe.log, rounds 1-4):
# - /tmp is /dev/shmem, which does not support FIFOs (mkfifo fails
#   with "Function not implemented"). The IFS root is read-only.
#   mkdir fails on both, so a mount point must already exist.
# - `nodinit` BREAKS devb-ram: "xpt_configure: ram SIM attach
#   failure", no device, driver exits. Never use it.
# - Without an explicit `disk name=ram`, devb-ram attaches at the
#   CAM level ("Direct-Access(0) - ram") but io-blk creates NO
#   /dev node. `disk name=ram` is REQUIRED for /dev/ram0 to appear.
# - mkqnx6fs needs -q or it stops at the interactive "Confirm
#   filesystem re-format (y) or (n)" prompt and hangs forever.
# - mount -t qnx6 on the RAM disk fails with "Read-only file
#   system" unless sync=optional is given: fs-qnx6 defaults to
#   sync=mandatory and the RAM disk does not support sync, so the
#   mount returns EROFS. Working form:
#   mount -t qnx6 -o sync=optional /dev/ram0 /home
#   (verified live: MOUNT_HOME_OK, MKFIFO_HOME_OK).
# - The shell's "[1] + Done" notice after starting devb-ram is the
#   daemon fork (parent exits 0), NOT a failure: pidin shows the
#   driver alive with 13 threads and slay finds it.
#
# Usage on the target:
#   sh stream-test.sh start    # create FIFO, start stream
#   sh stream-test.sh stop     # stop logger and printer, remove FIFO
#
# The FIFO carries binary .kev data; the text the host sees is
# traceprinter's stdout on the serial console. The serial link is
# slow (tens of KB/s observed), so the text lags real time when the
# event rate is high; that lag is part of what this test measures.

if [ "$(id -u)" != "0" ]; then
    echo "stream-test.sh: must run as root on the QNX target" >&2
    exit 1
fi

FIFO=/var/trace.fifo

if [ "$1" = "stop" ]; then
    slay tracelogger 2>/dev/null
    sleep 2
    slay traceprinter 2>/dev/null
    sleep 1
    rm -f $FIFO
    echo "stream stopped"
    exit 0
fi

if [ "$1" != "start" ]; then
    echo "usage: sh stream-test.sh start|stop" >&2
    exit 1
fi

# Clean start: stop any earlier stream first.
slay tracelogger 2>/dev/null
slay traceprinter 2>/dev/null
rm -f $FIFO

# The FIFO node lives on /var (flash fs, full POSIX, FIFO support
# verified). No RAM disk, no mkqnx6fs, no mount needed.
mkfifo $FIFO || { echo "stream-test.sh: mkfifo failed" >&2; exit 1; }
echo "fifo created"

# Reader first: traceprinter blocks opening the FIFO for read until
# the writer (tracelogger) opens it for write. Its stdout is the
# serial console, so its text goes straight to the host.
traceprinter -f $FIFO &
sleep 1
# Writer: tracelogger streams binary .kev events into the FIFO.
tracelogger -c -f $FIFO &
echo "stream started"
