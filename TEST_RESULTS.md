# Test results, Live Trace Tap groundwork

Recorded 2026-11-13. All fixtures are synthetic, labelled SYNTHETIC in
their headers, and are NOT captures from a real QNX target.

## 1. Parser unit tests

Command: `python3 -m unittest discover -s tests -v`

Result: **13 tests, all passing.**

What is asserted (hand-computed expected values, from the intended
latencies in `tests/gen_synth.py`):

- `synth-basic.txt` (1 GHz cycles-per-second, 2 CPUs, 19 events):
  - dispatch samples (us): [5, 12, 4, 4.096, 4.096, 4.096]
  - count 6, min 4.0, max 12.0, mean 5.548, p50 4.096, p95 12.0, p99 12.0
  - per-thread: 10:1 count 2 mean 8.5; 10:2, 10:4, 10:5, 10:6 count 1 each;
    10:3 absent (ready cancelled, run unpaired)
  - mutex waits: count 1, max 6.0 us
  - stale ready dropped: 1; unpaired THRUNNING: 2
  - exercises: CONTROL TIME msb refresh, full 64-bit timestamp at lsb
    rollover, multi-line PROCCREATE_NAME, wrapped pid/tid continuation
- `synth-multi-cpu.txt` (11 samples, 1..10 us plus 1500 us, 3 threads,
  2 CPUs):
  - count 11, min 1.0, max 1500.0, mean 141.3636, p50 6.0, p95 1500.0,
    p99 1500.0
  - 1 breach over the 1000 us threshold (pid 20 tid 2, 1500 us)
  - per-thread: 20:1 count 4 mean 5.5; 20:2 count 4; 21:1 count 3
- `synth-no-cps.txt` (same events as basic, no TRACE_CYCLES_PER_SEC):
  - cycle counts still reported (6 dispatch samples in cycles);
    microsecond fields are null, as designed
- Streaming behaviour: line-by-line feeding equals whole-text feeding;
  unknown lines are counted, not fatal; a custom `-p` format line is
  not parsed and is counted as unparsed.

The 2 "lines unparsed" in the basic fixture are the two `# SYNTHETIC
TRACE` banner comment lines at the top of the file, not traceprinter
output. The parser counts them honestly instead of treating comments
as events.

## 2. CLI

- `python3 -m livetap --input tests/data/synth-multi-cpu.txt`
  - events parsed: 22; dispatch count 11, min 1.0, p50 6.0, p95 1500.0,
    p99 1500.0, max 1500.0, mean 141.3636; breaches over 1000 us: 1
- `python3 -m livetap --sample --json` prints the full snapshot as JSON
  (mode: synthetic, cycles_per_sec 1000000000, cpu_count 2).
- `python3 -m livetap --input tests/data/synth-basic.txt`
  - events parsed: 19; dispatch count 6, min 4.0, p50 4.096, p95 12.0,
    max 12.0, mean 5.548; mutex waits count 1 max 6.0; unpaired
    THRUNNING 2, stale ready dropped 1.

## 3. Dashboard server (smoke test, synthetic mode)

Command: `python3 -m livetap --serve --sample --port 8765`

- `GET /stats` returns mode synthetic, 22 events parsed, dispatch
  p50 6.0 / p95 1500.0 / max 1500.0, breach_count 1.
- `GET /` returns the dashboard HTML.
- `GET /events` streams SSE snapshots (verified with curl).
- `GET /sample` replays the synthetic trace as SSE, one snapshot per
  line, labelled synthetic.
- Server stopped cleanly afterwards; port 8765 confirmed free.

The dashboard was verified at the HTTP level, not in a browser.
The SYNTHETIC DEMO badge path was verified through the served JSON
(mode field), not by looking at a rendered page.

## 4. Demo workload (host check, then real QNX run)

- `gcc -Wall -Wextra -o /tmp/workload-host target/workload.c -lpthread`
  compiles with no warnings.
- Running the real file on the Linux host fails at the first
  `pthread_create` with "Operation not permitted": SCHED_FIFO
  priorities need root / CAP_SYS_NICE, which this VM's shell does
  not have. This is expected. The QNX target runs as root.
- A throwaway copy with SCHED_FIFO replaced by SCHED_OTHER (in /tmp
  only, not in the repo) ran 2 seconds cleanly: 4 workers plus the
  hog, rounds 1247 / 927 / 736 / 620, clean exit. The thread and
  mutex logic is sound.
- The QNX build with `qcc` is DONE (see section 7): `qcc
  -Vgcc_ntox86_64` builds `target/workload.c` with no errors, and
  the binary ran on the real QNX target for 20 seconds.

## 5. Shell scripts

- `sh -n target/start-trace.sh` and `sh -n target/deploy.sh` both
  parse cleanly.
- Both have now been EXECUTED for real (see section 7): `deploy.sh`
  built the image and booted QEMU; `start-trace.sh` ran on the
  target (the FIFO version failed, the .kev version worked);
  `target/drive-console.exp` drove the serial console end to end.

## 6. Now verified on real QNX (see sections 7 and 8)

- Live capture: the tracelogger-to-.kev-to-traceprinter path ran
  for real. The FIFO bridge did NOT work (see section 7).
- QEMU boot of the image built by `deploy.sh`: done, QNX 8.0
  reached a root shell on the serial console.
- `qcc` build of `workload.c` for the QNX target: done, and the
  binary ran on the target.
- The parser ran on real QNX traceprinter text: 329,394 events
  parsed in the first (partial) run, 816,668 events in the clean
  complete capture; real dispatch latencies recorded in
  sections 7 and 8.
- Clean complete capture: done (section 8.1), trace ends with
  BUFFER_END, no mid-line cut.
- Live streaming via a traceprinter FIFO: TESTED and does NOT
  work (traceparser internal error code 16 on a pipe, section
  8.2). Documented blocker, not a success.
- Dashboard on real data: done (section 8.3). `/stats` matches
  the CLI parser output on every field, mode live.

## 7. First real QNX run, 2026-11-13 (evening WAT)

### 7.1 Environment that ran

- QNX SDP 8.0 baseline com.qnx.qnx800 8.0.0.00141 at
  $HOME/qnx800; generic x86_64 BSP
  com.qnx.qnx800.bsp.hw.x86_64 0.5.0.00836 at
  $HOME/qnx-bsp-x86_64. Licence serial [licence serial kept private]
  (QNX SDP 8.0 Perpetual Developer License, Non-Commercial
  Single-User).
- QEMU 8.2.2 and OVMF 2024.02 installed by apt on 2026-11-13.
  QEMU was NOT present in the VM when the run started despite an
  earlier note saying it was installed: `find / -name
  qemu-system-x86_64` returned nothing and `dpkg -l | grep qemu`
  was empty. Installed with `apt-get install -y qemu-system-x86
  qemu-utils ovmf` after a full `apt-get update` (which took about
  4 minutes on this VM's slow egress).
- Guest: 512 MB RAM, 2 vCPUs, q35 machine, OVMF 4M firmware,
  `-cpu max` (required, see 7.4). No KVM; pure TCG emulation,
  so the whole boot is slow (OVMF alone takes about 60 s).

### 7.2 Build (ran for real)

```
cd ~/workspace/qnx-live-trace-tap
source $HOME/qnx800/qnxsdp-env.sh
BSP_ROOT=$HOME/qnx-bsp-x86_64 ./target/deploy.sh --build-only
```

- Workload built cleanly with `qcc -Vgcc_ntox86_64`
  (Toolchain 12.2.0), binary 14,176 bytes.
- `mkifs` first failed: `Host file 'devb-sdmmc' not available`
  (line 186 of the copied buildfile). SDP 8.0 ships no
  devb-sdmmc, and QEMU has no such device, so `deploy.sh` now
  deletes that line from the copied buildfile. Only that one
  file was missing; a verbose mkifs run confirmed the rest
  resolve.
- `mkifs` warns `The 'data=' attribute is no longer supported`
  at the appended section, but the files ARE in the image:
  `dumpifs` shows proc/boot/workload, proc/boot/start-trace.sh,
  usr/bin/traceprinter, usr/sbin/tracelogger.
- Image built: build/livetap.efi, 16,096,768 bytes, PE32+ EFI
  application. Verified with `dumpifs -v`.

### 7.3 Boot (ran for real, after two hangs)

```
BSP_ROOT=$HOME/qnx-bsp-x86_64 ./target/deploy.sh 20
./target/drive-console.exp 20
```

- OVMF loads the image: the guest display shows `BdsDxe:
  loading Boot0001 "UEFI QEMU HARDDISK QM00001"` then
  `starting Boot0001` (seen via QEMU monitor `screendump`).
- The serial console reaches a root ksh `#` prompt. The
  `Welcome to QNX` banner line is printed by a background ksh
  and sometimes never reaches the serial port; the driver
  accepts the prompt alone.
- Boot timing under TCG: OVMF about 60 s, QNX startup plus
  drivers about 60-90 s, shell prompt at roughly 100-150 s
  after QEMU start.

### 7.4 The two boot hangs, root-caused

Hang 1, startup: the first two boots spun at 100% CPU with RIP
frozen at 0x20020e4 and zero serial output. Disassembly of the
uncompressed image (`dumpifs -u`) showed 0x20020e4 is `jmp
0x20020e4`, an intentional halt loop, reached when the function
at 0x2004c51 returns 0. That function is `cpuid` with EAX=1
followed by `test $0x4000000, %ecx`, which is CPUID.1:ECX bit
26, XSAVE. QEMU's default `qemu64` CPU model has no XSAVE, so
QNX 8.0 startup halts deliberately. Removing the `-D8250`
debug channel from startup-x86 was tried first and did NOT
fix it.

Hang 2, kernel: with `+xsave`, startup passed but the kernel
stalled with CPU0 frozen at RIP 0xffff800000049b9d. The bytes
there (read via the QEMU monitor) are `mov %rax, %cr4; call;
hlt`, a CR4 write for a CPU feature the default qemu64 model
does not have. Fix: `-cpu max`, which gives TCG's full feature
set (XSAVE, SMEP, SMAP, FSGSBASE and friends). With `-cpu
max` the kernel boots. Both fixes are in `target/deploy.sh`.

### 7.5 Serial console behaviour (learned the hard way)

- QEMU discards serial output while no client is connected to
  the unix socket, so boot messages printed before the driver
  attaches are lost. The driver must attach promptly.
- If a serial client disconnects, the target ksh session gets
  SIGHUP and dies: after a probe connection closed, the shell
  was dead and later connections got silence. The driver must
  stay connected for the whole session; do not open a second
  client mid-run.
- `pkill -f qemu-system-x86_64` and `pgrep -x
  qemu-system-x86_64` do not work reliably here: the pattern
  matches the operator's own shell (self-kill), and process
  names truncate at 15 characters. One stale QEMU was left
  running alongside the new one. `deploy.sh` now writes the
  QEMU pid to build/qemu.pid; kill by that pid.

### 7.6 The FIFO bridge does NOT work; the .kev path does

The original `start-trace.sh` used a named FIFO at
/tmp/livetap-trace.fifo. On the target it failed:

```
mkfifo: /tmp/livetap-trace.fifo: Function not implemented
```

/tmp is a link to /dev/shmem, and /dev/shmem does not support
FIFOs. No trace was captured on that attempt (the workload
still ran: 4 workers, 4009-4399 rounds each in 20 s).

The working path, now in `target/start-trace.sh`, uses the
default .kev file, a regular file on /dev/shmem:

```
tracelogger -c -f /dev/shmem/tracebuffer.kev &   # capture live
sh start-trace.sh print                          # slay logger, run traceprinter
```

`tracelogger -f -` (stdout streaming) is supported per the
binary's own usage strings, but `traceprinter -f -` is not
documented to read stdin, so the .kev print is the path that
ran. This is a bounded capture printed after the run, not a
live stream; the live FIFO stream needs a RAM-disk mount and
is future work. `spec.md` section 5 is updated to say so.

### 7.7 The workload ran on real QNX

Target shell transcript (from build/serial-capture.log):

```
# sh /proc/boot/start-trace.sh
tracing started
# /proc/boot/workload 20
workload: 4 workers + hog, running 20 seconds
worker 3: 4397 rounds
worker 2: 4235 rounds
worker 1: 4399 rounds
worker 0: 4009 rounds
workload: done
```

### 7.8 Real trace captured and parsed

Capture: build/serial-capture.log (25,879,018 bytes at the
cutoff, raw serial session). Extracted traceprinter text:
build/real-trace-20261113.txt (27,260,350 bytes, 355,268
lines, 329,395 lines starting `t:0x`). Header from the real
trace:

```
TRACEPRINTER version 1.02
TRACE_DATE:: Fri Nov 13 20:03:57 2026
TRACE_BOOT_DATE:: Fri Nov 13 20:03:28 2026
TRACE_CYCLES_PER_SEC:: 1493507305
TRACE_CPU_NUM:: 2
TRACE_SYSNAME:: QNX
```

Parser run (full output in build/real-parser-output.json,
summary in build/real-parser-summary.txt):

```
python3 -m livetap --input build/real-trace-20261113.txt
events parsed: 329394 (1 lines unparsed)
dispatch latency (us): count=64684 min=1.486 p50=21.754 p95=194.492 p99=1163.546 max=35353.255 mean=76.963
mutex waits (us): count=5019 max=48360.306
breaches over 1000.0 us: 748
unpaired THRUNNING: 6798, stale ready dropped: 54
```

Dispatch latency, all threads (us): count 64,684, min 1.49,
p50 21.75, p95 194.49, p99 1,163.55, max 35,353.26,
mean 76.96. Mutex waits (us): count 5,019, min 1.72,
p50 915.25, p95 6,908.82, p99 9,961.12, max 48,360.31.
80 threads tracked. The workload process is pid 450582
(5 threads: the 4 workers plus the hog; thread 450582:5 has
exactly 4,399 dispatch pairs, matching worker 1's 4,399
rounds):

| thread | pairs | p50 (us) | p95 (us) | p99 (us) | max (us) |
| --- | --- | --- | --- | --- | --- |
| 450582:2 | 5,655 | 27.94 | 131.52 | 271.32 | 3,222.20 |
| 450582:3 | 5,371 | 25.98 | 86.20 | 159.56 | 2,901.64 |
| 450582:5 | 4,399 | 18.89 | 43.84 | 68.90 | 372.14 |
| 450582:4 | 4,027 | 22.91 | 65.65 | 122.88 | 377.34 |
| 450582:6 | 577 | 34.86 | 141.77 | 300.22 | 809.18 |

These are real dispatch latencies from real QNX 8.0 kernel
events, converted with the real TRACE_CYCLES_PER_SEC
(1,493,507,305). They are TCG-emulated numbers, so absolute
values reflect emulation, not real hardware.

### 7.9 What is still unverified or incomplete

- The capture is PARTIAL. The trace print ran past the
  driver's 300 s timeout (a full 20 s capture with all event
  classes is tens of MB; the print was still going at 25.8 MB
  when the driver gave up), so the capture ends mid-line and
  the tail of the trace is missing. The workload's events are
  all in the captured portion (it ran before the print), and
  the parser numbers above are real, but the run was not a
  clean end-to-end capture. The driver now gives the print
  step a 900 s timeout; a future run should complete it.
  The 6,798 unpaired THRUNNING and 54 stale THREADY dropped
  are consistent with the truncated tail.
- Live streaming (trace text as it is produced) is NOT
  demonstrated: the .kev path prints after the run. The
  dashboard has still only shown synthetic data; no screenshot
  of the dashboard with live data exists yet.
- The dashboard server has not been fed this real trace
  (only the CLI parser ran on it). Feeding
  build/real-trace-20261113.txt to `--serve` is a quick next
  check, but it replays a file, it is not live.
- The trace was captured with all event classes on; the
  volume (329k events for a 20 s run) is mostly system
  activity, not the workload. A future run should consider
  filtering classes or a shorter window for the demo video.
- No GitHub repo, no demo video, no Devpost submission yet.
  Deadline: Dec 15, 2026 20:00 WAT.

## 8. Clean capture, live streaming test, dashboard on real data (2026-11-13, late evening WAT)

### 8.1 Clean complete capture (22:24-22:41 UTC)

Runner: `/tmp/run-clean-capture.sh`. It archived the first run to
`build/archive-20261113-first/`, then ran `./target/deploy.sh 20`
and `./target/drive-console.exp 20` with the 900 s print timeout.
Driver exit 0, elapsed 973 s.

```
# sh /proc/boot/start-trace.sh
tracing started
# /proc/boot/workload 20
worker 2: 4242 rounds
worker 3: 4424 rounds
worker 1: 4416 rounds
worker 0: 4032 rounds
workload: done
# sh /proc/boot/start-trace.sh print
trace printed
```

Extracted trace: `build/real-trace-20261113-clean.txt`
(68,667,048 bytes, 853,404 lines, 816,669 lines starting `t:0x`).
It ends with the `CONTROL :BUFFER_END` marker and clean
`\r\r\n` line endings, no mid-line cut. This capture is COMPLETE,
unlike the first run, which was cut off at 300 s.

Parser run (full output in `build/real-parser-output-clean.json`,
summary in `build/real-parser-summary-clean.txt`):

```
python3 -m livetap --input build/real-trace-20261113-clean.txt
events parsed: 816668 (1 lines unparsed)
dispatch latency (us): count=171373 min=0.9235820279257635 p50=21.04160794056957 p95=170.24026119092497 p99=615.1257084687307 max=46683.55788436719 mean=62.21863983012268
mutex waits (us): count=14507 max=33311.25463647213
breaches over 1000.0 us: 1126
unpaired THRUNNING: 12998, stale ready dropped: 84
```

Dispatch latency, all threads (us): count 171,373, min 0.92,
p50 21.04, p95 170.24, p99 615.13, max 46,683.56, mean 62.22.
Mutex waits (us): count 14,507, min 1.53, p50 925.07,
p95 6,846.70, p99 9,963.15, max 33,311.25, mean 1,349.85.
90 threads tracked, pending_ready 3. TRACE_CYCLES_PER_SEC
1,494,182,388, 2 CPUs, mode live. `lines_total` in the JSON is
1,706,807 because the parser counts `\r` and `\n` separately;
the file has 853,404 `\n`-terminated lines.

Comparison with the first run (section 7.8): the first run
captured only about 40% of the trace (329,394 of ~816,668
events), so the clean counts are about 2.5x larger. The
percentiles are close (p50 21.04 vs 21.75 us, p95 170.24 vs
194.49 us); p99 is lower in the full capture (615.13 vs
1,163.55 us) and the maximum higher (46,683.56 vs 35,353.26
us), which is what a complete tail looks like. All latencies
are TCG-emulated, not real hardware.

### 8.2 Live streaming: the FIFO path was tested and does NOT work

The designed live path was traceprinter reading a FIFO while
tracelogger writes .kev events into it. `deploy.sh` now adds
`mkqnx6fs` and `target/stream-test.sh` to the boot image
(`[data=copy]`), and `target/drive-stream.exp` drives the test:
start the stream, run the workload 20 s, poll the capture every
5 s for `t:0x` lines arriving BEFORE `workload: done`. That
poll is the live-streaming proof; lines arriving only after the
run would not count.

Attempt 1 (22:43 UTC): host-side failure, `drive-stream.exp`
was not executable (exit 126, permission denied). Fixed with
`chmod +x target/drive-stream.exp` (and `drive-console.exp`).

Attempt 2 (22:43 UTC): the RAM-disk form of `stream-test.sh`
failed on the target, driver exit 3, 0 trace lines
(`build/stream-capture.log`):

```
mkdir: '/ramdisk': Function not implemented
xpt_configure:  ram SIM attach failure
stream-test.sh: /dev/ram0 did not appear
```

Four live probe rounds followed (`target/drive-probe.exp`,
log in `build/probe.log`). Round 1 found two driver bugs of
its own: sends from inside a Tcl proc produce no output at all
on the serial line (spawn_id scoping), and an expect marker
matches the shell's echo of the command line, so it fires
before the command runs. The probe driver was rewritten with
top-level sends and prompt expects. Findings, all from the
live target:

- mkdir is IMPOSSIBLE at runtime: the IFS root is read-only
  and /dev/shmem rejects mkdir too, both with `Function not
  implemented`. A mount point must be a directory that already
  exists in the image. `/home` exists and holds only an empty
  `qnxuser` dir.
- `nodinit` BREAKS devb-ram: `xpt_configure: ram SIM attach
  failure`, no device, driver exits. It is the poison, with or
  without `blk cache=1m`. The plain documented form
  `devb-ram ram capacity=8192 &` works: `Direct-Access(0) -
  ram` printed, driver alive with 13 threads (pidin).
- Without an explicit `disk name=ram`, devb-ram attaches at
  the CAM level but io-blk creates NO `/dev` node.
  `devb-ram disk name=ram ram capacity=8192 blk cache=1m &`
  creates `/dev/ram0` (brw-------, major 8).
- `mount` on the target shows `ifs on / type ifs`,
  `/dev/fs9p0 on /var type flash`, `/dev/shmem on /dev/shmem
  type shmem`. `/var` IS a mounted writable filesystem
  (devf-ram 16 MB RAM flash): touch OK, mkdir OK, and
  **`mkfifo /var/trace.fifo` OK** (`prw-rw-rw-`). The flash
  filesystem supports FIFOs.
- The RAM-disk path was also made to work, as the fallback:
  mkqnx6fs needs `-q`, without it the run hangs forever at
  the interactive `Confirm filesystem re-format (y) or (n)`
  prompt (seen live; that run was killed). `mount -t qnx6`
  on the RAM disk fails with `Read-only file system` unless
  `sync=optional` is given: fs-qnx6 defaults to
  sync=mandatory and the RAM disk does not support sync, so
  the mount returns EROFS (QNX fs-qnx6.so docs). With
  `mount -t qnx6 -o sync=optional /dev/ram0 /home`:
  MOUNT_HOME_OK, MKFIFO_HOME_OK.
- The shell's `[1] + Done` notice after starting devb-ram is
  the daemon fork (parent exits 0), NOT a failure: pidin
  shows the driver alive and slay finds it.
- The `/var` path was chosen for the stream test (no devb-ram,
  no mkqnx6fs, no mount). The RAM-disk lessons are recorded in
  `target/stream-test.sh` comments.

Attempt 3 (23:02 UTC, `/var` FIFO, `build/stream-capture.log`,
1,762 bytes): the FIFO was created, traceprinter started
(banner `TRACEPRINTER version 1.02` / `TRACEPARSER LIBRARY
version 1.02`), tracelogger started, the workload ran 20 s
(4123 / 4298 / 4487 / 4514 rounds, `workload: done`). **Result:
0 `t:0x` lines.** traceprinter failed immediately at startup,
before any event arrived:

```
TRACEPARSER: function call traceparser() failed, internal error code(16)
```

No `TRACE_FILE_NAME` / `TRACE_DATE` header block, no events.
The traceparser library cannot parse a FIFO: it needs a
seekable regular file and fails reading the header on a pipe.
The QNX docs describe traceprinter as parsing "the linearly
ordered trace events stored in the named trace file", and the
QNX knowledge base documents the same failure class
(`traceprinter returns "TRACEPARSER: function call
traceparser() failed, internal error code(15)"`, 2024-03-06).

**Verdict: live streaming through traceprinter on a FIFO does
NOT work. This is a documented blocker, not a claim of
success.** The .kev file path (section 7.6, 8.1) remains the
working capture. A true live path needs a custom streaming
.kev-to-text reader on the target, or host-side binary .kev
parsing over a second serial link (`/dev/ser2` exists on the
target; the host traceprinter binary exists at
`$HOME/qnx800/host/linux/x86_64/usr/bin/traceprinter`).
Neither is built. The demo video must show the dashboard on
the captured clean trace and label it as captured data, not a
live stream.

Driver bug found and fixed in this run: `drive-stream.exp`
reported `live_seen=1` falsely. `grep -c` exits 1 on zero
matches, so the caught value was the string `0\nchild
process exited abnormally`, which compares `> 0` as a string
in Tcl. The driver now extracts the leading digits with
regexp, so a zero count stays zero. The true live count in
the run was 0.

### 8.3 Dashboard on real data: verified, exact match (after a server fix)

Command: `python3 -m livetap --serve --input
build/real-trace-20261113-clean.txt` (port 8765).

First attempt: the feed STALLED at ~510,000 of 816,668
events, server at 99.9% CPU. Root cause in
`livetap/server.py`: `LiveFeed.broadcast()` set
`_last_broadcast` BEFORE `_send_snapshot()`. A snapshot
recomputes percentiles with `sorted()` per group
(`livetap/stats.py`), so on the large clean trace a snapshot
takes longer than the 0.25 s broadcast interval; once that
happened, every `feed_line` triggered a full snapshot and the
feed collapsed to about 2 lines/s. (The earlier "fed the whole
real trace in under 3 seconds" was the smaller 329k-line first
trace, where snapshots stayed under the interval.)

Fix in `livetap/server.py`: measure the throttle from snapshot
COMPLETION, setting `_last_broadcast` after `_send_snapshot()`
returns, in both `broadcast()` and `flush()`. The 13 parser
unit tests still pass (`python3 -m unittest discover -s
tests`, OK).

After the fix the full feed completed in about 25 s.
`/stats` is stable at events_parsed 816,668, mode live, and
matches `build/real-parser-output-clean.json` on EVERY field,
0 mismatches: events_parsed, lines_total 1,706,807,
lines_unparsed 1, breach_count 1,126, unpaired_running
12,998, stale_ready_dropped 84, pending_ready 3,
threshold_us 1000.0, cycles_per_sec 1,494,182,388, cpu_count
2, dispatch count/min/p50/p95/p99/max/mean, mutex
count/min/p50/p95/p99/max/mean, all 90 per-thread entries
identical, breaches list identical.

Dashboard page: `GET /` returns HTTP 200, 6,025 bytes. The
page carries both badge styles (LIVE green, SYNTHETIC DEMO
amber) and the served `/stats` mode is `live`, so the badge
shows LIVE. Verified at the HTTP level, not in a browser.
The server was stopped afterwards; no server or QEMU left
running.

### 8.4 What is still unverified or incomplete

- Live streaming end to end (needs a custom streaming .kev
  reader or host-side binary parsing; the traceprinter FIFO
  path is a documented dead end, see 8.2).
- The trace was captured with all event classes on; the
  volume (816,668 events for a 20 s run) is mostly system
  activity, not the workload. A future run should consider
  filtering classes or a shorter window for the demo video.
- No GitHub repo, no demo video, no Devpost submission yet.
  Deadline: Dec 15, 2026 20:00 WAT.

## 9. NOT tested (remaining)

- Live streaming end to end (see 8.2 for the blocker and the
  two candidate paths).
- Demo video under 3 minutes and Devpost submission.
