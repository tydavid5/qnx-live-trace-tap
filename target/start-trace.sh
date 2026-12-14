#!/bin/sh
# start-trace.sh - start live kernel tracing on the QNX 8.0 target.
#
# RUNS ON THE QNX TARGET, as root. Needs an instrumented procnto
# (all shipped QNX 8.0 images are instrumented).
#
# HOW IT WORKS (2026-11-13, after the first real QNX run):
# The FIFO bridge in the original design does NOT work: /tmp is a
# link to /dev/shmem, and /dev/shmem does not support FIFOs, so
# mkfifo fails with "Function not implemented". A RAM-disk mount
# would fix that, but the simple path that works today is the
# default .kev file, which is a regular file on /dev/shmem:
#   tracelogger -c -f /dev/shmem/tracebuffer.kev &
# captures live while the workload runs; afterwards traceprinter
# prints the whole .kev to stdout, which the deploy helper carries
# back to the host over the QEMU serial link for the parser.
# That is a bounded capture printed after the run, not a live
# stream; the live FIFO stream is future work (RAM disk).
#
# tracelogger options used:
#   -c   continuous mode, capture until terminated
#   -f   output path; the .kev file on /dev/shmem
#   -F4  would disable the Thread class, so it is NOT used here;
#        the Thread class is exactly what we need.
#
# Usage on the target:
#   sh start-trace.sh          # start capturing (returns at once)
#   sh start-trace.sh print    # stop capturing, print the trace
#   sh start-trace.sh stop     # stop capturing, discard the trace

if [ "$(id -u)" != "0" ]; then
    echo "start-trace.sh: must run as root on the QNX target" >&2
    exit 1
fi

KEV=/dev/shmem/tracebuffer.kev

if [ "$1" = "stop" ]; then
    slay tracelogger 2>/dev/null
    slay traceprinter 2>/dev/null
    rm -f "$KEV"
    echo "tracing stopped"
    exit 0
fi

if [ "$1" = "print" ]; then
    slay tracelogger 2>/dev/null
    sleep 1
    traceprinter -f "$KEV"
    echo "trace printed"
    exit 0
fi

# Clean start: stop any earlier tracing session first.
slay tracelogger 2>/dev/null
slay traceprinter 2>/dev/null
rm -f "$KEV"

# tracelogger in continuous mode, writing .kev events to the file.
# Runs in the background; this script returns at once.
tracelogger -c -f "$KEV" &
echo "tracing started"
