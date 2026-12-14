"""Generate the synthetic traceprinter fixtures used by the tests.

Every file is clearly labelled SYNTHETIC in its header: these are
hand-built traces in the documented traceprinter format, NOT captures
from a real QNX target. They exist so the parser can be tested before
the SDP is installed.

Cycle math: all fixtures use TRACE_CYCLES_PER_SEC 1000000000 (1 GHz),
so 1000 cycles = 1 microsecond. Intended latencies are listed in the
comments and asserted by tests/test_parser.py.
"""

import os

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")

HEADER = """TRACEPRINTER version 0.94
 -- HEADER FILE INFORMATION --
       TRACE_FILE_NAME:: /dev/shmem/tracebuffer.kev
            TRACE_DATE:: Fri Nov 13 10:00:00 2026
       TRACE_VER_MAJOR:: 0
       TRACE_VER_MINOR:: 96
   TRACE_LITTLE_ENDIAN:: TRUE
        TRACE_ENCODING:: 16 byte events
       TRACE_BOOT_DATE:: Fri Nov 13 09:59:00 2026
  TRACE_CYCLES_PER_SEC:: 1000000000
         TRACE_CPU_NUM:: 2
         TRACE_SYSNAME:: QNX
       TRACE_NODENAME:: qemu-x86_64
     TRACE_SYS_RELEASE:: 8.0.0
         TRACE_MACHINE:: x86_64
     TRACE_SYSPAGE_LEN:: 2440
 -- KERNEL EVENTS --
"""

SYNTHETIC_BANNER = (
    "# SYNTHETIC TRACE - hand-built in the documented traceprinter format.\n"
    "# NOT a capture from a real QNX target. For parser tests and demos only.\n"
)


def ev(cycles, cpu, cls, event, params=""):
    """One event line in the default traceprinter format."""
    return f"t:0x{cycles:08x} CPU:{cpu:02d} {cls:<16}:{event:<18}{params}\n"


def basic_events():
    lines = []
    # Unpaired THRUNNING (no prior THREADY): counted, not a sample.
    lines.append(ev(9000, 0, "THREAD", "THRUNNING", "pid:10 tid:1"))
    # Thread 10:1, dispatch 5000 cycles = 5 us.
    lines.append(ev(10000, 0, "THREAD", "THREADY", "pid:10 tid:1"))
    lines.append(ev(15000, 0, "THREAD", "THRUNNING", "pid:10 tid:1"))
    # Thread 10:1, dispatch 12000 cycles = 12 us.
    lines.append(ev(20000, 0, "THREAD", "THREADY", "pid:10 tid:1"))
    lines.append(ev(32000, 0, "THREAD", "THRUNNING", "pid:10 tid:1"))
    # Thread 10:2, mutex wait 6000 cycles = 6 us, dispatch 4 us.
    lines.append(ev(40000, 0, "THREAD", "THMUTEX", "pid:10 tid:2"))
    lines.append(ev(46000, 0, "THREAD", "THREADY", "pid:10 tid:2"))
    lines.append(ev(50000, 0, "THREAD", "THRUNNING", "pid:10 tid:2"))
    # Thread 10:3, ready cancelled by THRECEIVE, then an unpaired run.
    lines.append(ev(60000, 0, "THREAD", "THREADY", "pid:10 tid:3"))
    lines.append(ev(61000, 0, "THREAD", "THRECEIVE", "pid:10 tid:3"))
    lines.append(ev(70000, 0, "THREAD", "THRUNNING", "pid:10 tid:3"))
    # CONTROL TIME refreshes the msb to 1; later lsb values combine
    # with it. Thread 10:4, dispatch 4096 cycles = 4.096 us.
    lines.append(
        "t:0x0001f400 CPU:01 CONTROL :TIME msb:0x00000001, "
        "lsb(offset):0x0001f400\n")
    lines.append(ev(0x20000, 1, "THREAD", "THREADY", "pid:10 tid:4"))
    lines.append(ev(0x21000, 1, "THREAD", "THRUNNING", "pid:10 tid:4"))
    # Multi-line event: PROCCREATE_NAME with continuation lines.
    lines.append(ev(0x22000, 1, "PROCESS", "PROCCREATE_NAME"))
    lines.append("                      ppid:1\n")
    lines.append("                       pid:20\n")
    lines.append("                      name:./workload\n")
    # Wrapped pid/tid on continuation lines. Thread 10:5, 4.096 us.
    lines.append(ev(0x23000, 1, "THREAD", "THREADY"))
    lines.append("                      pid:10 tid:5\n")
    lines.append(ev(0x24000, 1, "THREAD", "THRUNNING", "pid:10 tid:5"))
    # Full 64-bit timestamp, shown at lsb rollover. Thread 10:6, 4.096 us.
    lines.append(
        "t:0x0000000200000000 CPU:00 THREAD  :THREADY       pid:10 tid:6\n")
    lines.append(
        "t:0x0000000200001000 CPU:00 THREAD  :THRUNNING     pid:10 tid:6\n")
    return lines


def multi_cpu_events():
    lines = []
    latencies = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 1500]  # microseconds
    threads = [(20, 1), (20, 2), (21, 1)]
    for k, lat_us in enumerate(latencies):
        pid, tid = threads[k % len(threads)]
        cpu = k % 2
        ready = 10000 + k * 20000
        lines.append(ev(ready, cpu, "THREAD", "THREADY",
                        f"pid:{pid} tid:{tid}"))
        lines.append(ev(ready + lat_us * 1000, cpu, "THREAD", "THRUNNING",
                        f"pid:{pid} tid:{tid}"))
    return lines


def main():
    os.makedirs(DATA, exist_ok=True)
    basic = basic_events()
    with open(os.path.join(DATA, "synth-basic.txt"), "w") as handle:
        handle.write(SYNTHETIC_BANNER)
        handle.write(HEADER)
        handle.writelines(basic)
    print(f"synth-basic.txt: {len(basic)} event lines, "
          f"intended dispatch samples (us): [5, 12, 4, 4.096, 4.096, 4.096], "
          f"mutex waits (us): [6]")

    multi = multi_cpu_events()
    with open(os.path.join(DATA, "synth-multi-cpu.txt"), "w") as handle:
        handle.write(SYNTHETIC_BANNER)
        handle.write(HEADER)
        handle.writelines(multi)
    print(f"synth-multi-cpu.txt: {len(multi)} event lines, "
          f"intended dispatch samples (us): "
          f"[1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 1500]")

    header_no_cps = HEADER.replace(
        "  TRACE_CYCLES_PER_SEC:: 1000000000\n", "")
    with open(os.path.join(DATA, "synth-no-cps.txt"), "w") as handle:
        handle.write(SYNTHETIC_BANNER)
        handle.write(header_no_cps)
        handle.writelines(basic)
    print("synth-no-cps.txt: same events as synth-basic.txt, "
          "no TRACE_CYCLES_PER_SEC header (cycle counts only)")


if __name__ == "__main__":
    main()
