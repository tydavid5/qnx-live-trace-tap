# Live Trace Tap, spec

## 1. The problem

When a QNX thread misses its timing, the developer finds out after the run, by opening a saved `.kev` trace in the System Profiler or by reading `traceprinter` output after the fact. The kernel knows the moment a thread became ready and the moment it finally ran; the developer sees it minutes later. Live Trace Tap closes that gap: dispatch latency, live, while the system runs.

## 2. What it does

A Linux host tool with four parts:

1. **Live capture** (target side): `tracelogger` streams kernel events, `traceprinter` turns them into text, the text travels back to the host over the QEMU link.
2. **Streaming parser** (host side): reads traceprinter text line by line, pairs `THREADY` to `THRUNNING` per (pid, tid), computes dispatch latency, and keeps running p50/p95/p99/max plus a per-thread breakdown.
3. **Dashboard** (host side): plain HTML/JS page served by the tool, updated over server-sent events as samples arrive. Shows overall stats, per-thread table, and breaches over a threshold.
4. **Deploy helper** (host side): builds the demo workload, builds the QEMU boot image, boots it, starts tracing, runs the workload. One command from cold start to live trace.

## 3. Grounding (sources read 2026-11-13)

- Devpost hackathon page: https://qnx.devpost.com/
- Official rules: https://qnx.devpost.com/rules
  - Submission period Nov 2, 2026 11:00 ET to Dec 15, 2026 14:00 ET (20:00 WAT). Category: Developer Tooling and Host Tools. Host-based tool on Linux is explicitly eligible. Public repo with open-source licence, build/run instructions with QNX version, target and toolchain, demo video under 3 minutes, public on YouTube. Evidence of QNX use for host tools: output or functionality specifically intended to build, analyze, test, deploy, debug, or manage software for QNX 8.0.
- QNX 8.0 `traceprinter` reference: https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.utilities/topic/t/traceprinter.html
  - Syntax `traceprinter [-nv] [-f file] [-o out_file] [-p fmt]`; runs on QNX OS, Linux, Windows; needs a valid QNX licence key.
  - Default format `t:0x%08c CPU:%02C %-16Z:%-18z`.
  - Line shape `t:<clk_time> CPU:<cpu> [<class>: <event>: [<P1>: ...]]`.
  - `clk_time` is a 64-bit cycle count in msb/lsb; only the lsb is normally shown, except at trace start and lsb rollover. CONTROL TIME events carry `msb` and `lsb(offset)`.
  - Header fields include `TRACE_CYCLES_PER_SEC`, `TRACE_CPU_NUM`, `TRACE_SYSNAME`, `TRACE_SYS_RELEASE`, `TRACE_MACHINE`.
  - THREAD events carry P1 = PID, P2 = thread ID. Events include THREADY, THRUNNING, THMUTEX, THRECEIVE, THSEND, THREPLY, THNANOSLEEP, THCONDVAR, THJOIN, THINTR, THSEM, THSTOPPED, THDEAD, THCREATE, THDESTROY.
  - Some events span lines (PROCCREATE_NAME: ppid, pid, name on continuation lines); pid/tid can wrap onto continuation lines.
- QNX 8.0 `tracelogger` reference: https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.utilities/topic/t/tracelogger.html
  - Runs on the QNX target only, must be root, needs an instrumented procnto (all shipped versions are instrumented).
  - `-f file`: output path, default `/dev/shmem/tracebuffer.kev`. If the file is `-`, events stream to stdout. If it names an existing FIFO, events stream to the FIFO.
  - `-c` continuous mode (until terminated); `-s` seconds; `-n` buffers (default 32, 0 = unlimited); `-r` ring mode (flush on SIGINT); `-d1` daemon mode; `-E` enable events; `-F` class filters; `-w` wide events (default fast); `-D` periodic flush.
  - Only one tracelogger at a time; do not run it together with qconn tracing.
- QNX Everywhere introduction: https://www.qnx.com/developers/docs/qnxeverywhere/introduction.html
  - Free non-commercial licence for QNX SDP 8.0 at https://www.qnx.com/getqnx (verified live 2026-11-13: the page asks for a myQNX account, then licence acceptance).
  - QNX Everywhere overview: https://qnx.software/en/developers/get-started/qnx-everywhere

## 4. Streaming parser

Module: `livetap/parser.py`. Standard library only.

### Input

Default-format `traceprinter` text only. Custom `-p` formats are not supported; lines that do not match are counted in `lines_unparsed`, never guessed at.

### Header

Lines of the form `TRACE_<NAME>:: <value>` are read before `-- KERNEL EVENTS --`. `TRACE_CYCLES_PER_SEC` sets the cycle-to-microsecond conversion (`us = cycles * 1,000,000 / cycles_per_sec`). `TRACE_CPU_NUM` is recorded. If the header has no cycles-per-second, latencies are reported in cycles only and microsecond fields are null.

### Timestamps

- `t:0x...` is hex. More than 8 digits means a full 64-bit value (shown at trace start and lsb rollover); it sets the current msb.
- Otherwise it is the 32-bit lsb. A drop in the lsb of more than 2^31 from the previous value is treated as a rollover and the msb is carried forward.
- CONTROL TIME events refresh the msb from their `msb:` parameter.
- Latency is a difference of reconstructed cycle counts, so it is correct across rollovers as long as the msb tracking above holds.

### Pairing rules

- `THREADY` for (pid, tid) records a pending ready timestamp. A second `THREADY` replaces the pending one.
- `THRUNNING` for the same (pid, tid) with a pending ready completes a sample: `latency = running_cycles - ready_cycles`. Negative latencies (clock disorder) are dropped and counted as stale.
- `THRUNNING` with no pending ready is counted as `unpaired_running`, not a sample.
- Any other THREAD event for that (pid, tid) while a ready is pending (THMUTEX, THRECEIVE, THSEND, THREPLY, THNANOSLEEP, THCONDVAR, THJOIN, THINTR, THSEM, THSTOPPED, THDEAD, THCREATE, THDESTROY, THWAITPAGE, THSIGSUSPEND, THSIGWAITINFO, THNET_SEND, THNET_REPLY) drops the pending ready and counts `stale_ready_dropped`. Rationale: the thread changed state before it was dispatched, so the ready interval is not a dispatch wait.
- `THMUTEX` also records a mutex start. The next `THREADY` for the same thread records a mutex-wait sample (`ready_cycles - mutex_cycles`). A mutex wait is a diagnostic signal only, not proof of priority inversion.

### Statistics

Nearest-rank percentiles (p50, p95, p99), plus count, min, max, mean, for: all dispatch samples (microseconds and cycles), mutex waits, and per (pid, tid). A breach is any dispatch sample over `--threshold-us` (default 1000 us). A breach is a diagnostic signal, not proof of a missed application deadline.

## 5. Live capture path (RAN FOR REAL 2026-11-13, partial)

This section was the plan for the first real QNX run. The run happened on 2026-11-13; the full record, including the two boot hangs and the FIFO failure, is in `TEST_RESULTS.md` section 7. Summary of what each step became:

### Step 1: install the SDP (DONE)

Five created the myQNX account and licence (serial [licence serial kept private]); SDP 8.0.0.00141 and generic x86_64 BSP 0.5.0.00836 installed at $HOME/qnx800 and $HOME/qnx-bsp-x86_64. The Ubuntu 24.04 host risk did not bite: the install worked.

### Step 2: build the image (DONE)

`target/deploy.sh` (host, guarded: refuses to run without `QNX_HOST`/`QNX_TARGET` from `qnxsdp-env.sh`):
1. `qcc -Vgcc_ntox86_64 -o build/workload target/workload.c`
2. Copy the BSP's shipped buildfile (`generic-uefi/x86_64-generic-uefi.build`), append the workload, `start-trace.sh` and traceprinter, then `mkifs` to `build/livetap.efi` (a UEFI .efi, not an .ifs). Two buildfile edits: the `/sbin/devb-sdmmc` line is deleted (SDP 8.0 does not ship it), and the `-D8250` debug channel is dropped from startup-x86 (tried for the boot hang, did not fix it, kept because it is not needed).

### Step 3: boot QEMU and drive the target console (DONE)

`qemu-system-x86_64 -machine q35 -cpu max -m 512 -smp 2` with OVMF pflash, a FAT drive holding `EFI/BOOT/BOOTX64.EFI`, `-display none`, serial and monitor on unix sockets. `-cpu max` is required: the default `qemu64` model lacks XSAVE, which QNX 8.0 startup requires (it halts deliberately without it), and procnto then stalls on a CR4 write for features qemu64 lacks. The console driver is `target/drive-console.exp` (expect + socat): it waits for the root ksh prompt, starts tracing, runs the workload, prints the trace, and logs the whole serial session. QEMU 8.2.2 and OVMF were installed by apt on 2026-11-13; an earlier note saying QEMU was installed was wrong.

### Step 4: stream the trace to the host (CHANGED: .kev print, not FIFO; FIFO tested and fails)

Primary path as designed did NOT work: `mkfifo` on /tmp fails with "Function not implemented" because /tmp is /dev/shmem, which does not support FIFOs. What ran instead: `tracelogger -c -f /dev/shmem/tracebuffer.kev` captures live while the workload runs; afterwards `traceprinter -f /dev/shmem/tracebuffer.kev` prints the whole trace to stdout, which the driver carries back over the serial link. This is a bounded capture printed after the run, not a live stream.

The FIFO path was then tested end to end (2026-11-13, late evening, `TEST_RESULTS.md` section 8.2) and it fails at a different layer: a FIFO on `/var` (flash fs, FIFO support verified) carries the .kev bytes fine, but `traceprinter` cannot parse a pipe: `TRACEPARSER: function call traceparser() failed, internal error code(16)`, zero events, no header. The traceparser library needs a seekable regular file. A RAM-disk qnx6 mount was also made to work as the FIFO host (`devb-ram disk name=ram`, `mkqnx6fs -q`, `mount -t qnx6 -o sync=optional`), but it hits the same traceprinter failure, so the mount does not help. The live stream needs a custom streaming .kev-to-text reader on the target, or host-side binary .kev parsing over a second serial link; neither is built.

Fallback path (from the original plan): the .kev print IS the fallback, and it is what ran. Near-live is not demonstrated either; the dashboard has been fed the real captured trace (see step 5), but that is a replay, not a live stream.

### Step 5: verify and record (DONE)

Recorded in `TEST_RESULTS.md` section 7: SDP/BSP versions, the QEMU command, the FIFO failure and the .kev path used, 329,394 events parsed, real dispatch latencies (p50 21.75 us, p95 194.49 us, p99 1163.55 us). The capture is partial (the print outran the driver's 300 s timeout; the driver now allows 900 s), so a clean complete capture is still to do. "Verified on QNX" now applies to the parser, the workload, the boot and the .kev capture path, and to nothing else.

Update 2026-11-13 late evening (`TEST_RESULTS.md` section 8): the clean complete capture is DONE (816,668 events, p50 21.04 us, p95 170.24 us, p99 615.13 us, trace ends with BUFFER_END), the FIFO live path was tested and fails at traceprinter (error 16), and the dashboard was fed the real clean trace with `/stats` matching the CLI parser on every field, mode live. A server broadcast-throttle bug found during that check (feed stalled at ~510k events) was fixed in `livetap/server.py` by measuring the throttle from snapshot completion. "Verified on QNX" now also covers the clean capture and the dashboard on real data. Live streaming is still not verified and is blocked on the traceprinter limitation above.

## 6. Dashboard

`dashboard/index.html`, plain HTML/JS, no build step, no external assets. Served by `livetap/server.py` at `/`. Data comes from `/events` (server-sent events, one snapshot per parser update) and `/stats` (JSON snapshot). `/sample` replays the bundled synthetic trace as SSE for demo use; the page shows a SYNTHETIC DEMO badge in that mode and a LIVE badge otherwise. The page also states the honest labels: a breach is not proof of a missed deadline, a mutex wait is not proof of priority inversion. Verified on real data 2026-11-13: fed the clean 816,668-event trace, `/stats` matched the CLI parser on every field, mode live. One fix was needed for that check: the broadcast throttle in `server.py` measured from snapshot start, so on the large trace every feed line triggered a full percentile recomputation and the feed stalled; it now measures from snapshot completion.

## 7. Deploy helper

`target/deploy.sh` is written to fail cleanly without the SDP and to print the exact next step. The console-automation piece is `target/drive-console.exp`, written during the first real run and proven end to end: it waits for the root ksh prompt, starts tracing, runs the workload, prints the trace, and logs the serial session to `build/serial-capture.log`. Lessons baked in: attach promptly (QEMU drops serial output with no client), never open a second client mid-run (the shell dies on SIGHUP when a client disconnects), and the trace print needs a long timeout (900 s) because a full capture is tens of MB.

## 8. Demo workload

`target/workload.c`: POSIX only, no QNX headers. Four worker threads at SCHED_FIFO priorities 10/20/30/40 sharing one mutex, plus a hog thread that holds the mutex ~5 ms every ~45 ms. Expected trace shape: workers go THREADY, wait, then THRUNNING; the lower-priority workers show larger dispatch latencies while the hog holds the mutex. Verified on real QNX 2026-11-13: ran 20 s on the target, workers 4009-4399 rounds each, and the workload process (pid 450582) shows in the parsed trace with per-thread p50 19-35 us (see TEST_RESULTS.md section 7.8). The QNX build with `qcc` is done.

## 9. Testing

- `tests/gen_synth.py` generates the fixtures from stated intended latencies.
- `tests/test_parser.py` asserts hand-computed p50/p95/p99/mean, per-thread breakdowns, mutex waits, stale-ready drops, unpaired runs, msb/rollover handling, continuation lines, and the no-cycles-per-second case.
- All fixtures are labelled SYNTHETIC in their headers and are not real QNX captures.

## 10. What is deliberately out of scope

- No offline report mode (that is PulseGuard's job, and it already does it well).
- No message-architecture contracts (that is qnx-blueprint's job).
- No certification or safety claims of any kind. This is a diagnostic aid.
- No `.kev` binary parsing. The parser reads `traceprinter` text only, which is the documented, stable interface.
