# Live Trace Tap

QNX developers cannot see why a thread was late until after the fact, because the kernel trace that explains it only exists as a file you inspect once the run is over.

Live Trace Tap is a Linux host tool that captures a kernel trace from a QNX 8.0 target running in QEMU, then parses that capture and shows thread dispatch delays in a dashboard, with a deploy helper that starts the traced workload. The capture is a bounded print after the run, not a live stream: live streaming through traceprinter was tested end to end and does not work, see Status below.

## What it is

- **Real capture.** On the QNX target, `tracelogger` captures kernel events to the default `.kev` file on `/dev/shmem` and `traceprinter` prints them as text. The text comes back to the host over the QEMU serial link. (The FIFO bridge originally planned does not work: `/dev/shmem` does not support FIFOs, see `TEST_RESULTS.md` section 7.6. A FIFO on `/var` was then tested end to end and traceprinter cannot parse a pipe at all: `TRACEPARSER: function call traceparser() failed, internal error code(16)`, see `TEST_RESULTS.md` section 8.2. The capture that ran is a bounded print after the run; true live streaming needs a custom streaming reader and is not built.)
- **Streaming parser.** `livetap` reads traceprinter text line by line and pairs `THREADY` to `THRUNNING` for the same (pid, tid). The difference is the dispatch latency: how long a ready thread waited for the CPU. It also records `THMUTEX` to next `THREADY` as a mutex-wait signal.
- **Root cause diagnosis.** Every breach over the threshold is classified from trace evidence: which threads occupied each CPU during the ready window, how much of total CPU capacity was busy, and whether a long mutex wait immediately preceded the ready window. Causes are CPU saturation, single occupant, mutex contention, or unexplained, each with a confidence, one evidence sentence, and a recommended action. A robust median and MAD anomaly score flags breaches that are extreme for this run. This is evidence based diagnosis, not a black box model, and a classified cause is a lead, not proof.
- **Deadline budget simulator.** Give a loop budget and execution time, for example a 1 ms automotive control loop with 600 us of execution. The tool reports slack at p50, p95, p99, and max, plus an estimated miss rate. The estimate is labelled as an estimate unless the allowed dispatch latency equals the recorded threshold, where the exact breach rate is used.
- **Saved runs, comparison, export, alerts.** Save a run as JSON, compare two runs for regression or improvement across p50, p95, p99, max, and breach rate, export CSV or a Markdown report for a review or CI artifact, and evaluate alert rules such as p99 over 500 us as a CI gate.
- **Dashboard.** A plain HTML/JS page (no build step) served by the tool itself: latency river scrubber, thread lanes, clickable breach spikes, diagnosis cards, budget simulator with automotive, medical, and robotics presets, saved run comparison, export, and alert rules. Hosted copy showing the clean captured run, labelled as captured data, not a live stream: https://qnx-live-trace-tap.vercel.app
- **Deploy helper.** `target/deploy.sh` builds the demo workload with `qcc`, builds a QEMU boot image with `mkifs` from the BSP's own buildfile, boots it, and starts tracing. One command from a cold start to a traced run.

## How it is different from the existing entries

- **PulseGuard RT** analyses saved traceprinter text offline, from synthetic data, with no live capture. Live Trace Tap is a real capture from a running QNX target plus a streaming parser, dashboard and deploy helper, which PulseGuard itself lists as future work. Different tool, different moment in the workflow.
- **qnx-blueprint** checks a QNX system against a message-architecture contract in CI. Live Trace Tap does not check contracts; it shows dispatch latency from a real target capture.
- Nothing here is copied from either project. The parser was written from the public QNX 8.0 `traceprinter` and `tracelogger` documentation (see `spec.md` for the exact URLs).

## Status (2026-11-13, late evening)

First real QNX run done, plus a clean complete capture, a tested
live-streaming path, and the dashboard verified on real data. See
`TEST_RESULTS.md` sections 7 and 8 for the full record.

- QNX SDP 8.0 (8.0.0.00141) and the generic x86_64 BSP (0.5.0.00836) are installed. Licence serial [licence serial kept private], free non-commercial.
- QEMU 8.2.2 and OVMF installed by apt. The image builds with `mkifs`, QNX 8.0 boots in QEMU (needs `-cpu max`: the default `qemu64` model lacks XSAVE, which QNX 8.0 startup requires), and the workload ran on the target for 20 seconds (workers 4032-4424 rounds each in the clean run).
- Clean complete capture done: 816,668 events parsed, 171,373 dispatch samples, p50 21.04 us, p95 170.24 us, p99 615.13 us, max 46,683.56 us, 1,126 breaches over 1000 us. The trace ends with BUFFER_END, no mid-line cut. The numbers are TCG-emulated, not real hardware.
- Live streaming TESTED and does NOT work: traceprinter cannot parse a FIFO (`TRACEPARSER: function call traceparser() failed, internal error code(16)`), so the designed live path is a documented dead end. A true live stream needs a custom streaming `.kev` reader or host-side binary parsing, neither built.
- Dashboard verified on real data: fed the clean trace, `/stats` matches the CLI parser output on every field (0 mismatches), mode live. A server broadcast-throttle bug that stalled the feed on the large trace was found and fixed (measure the throttle from snapshot completion).
- Diagnosis run on the clean capture on Dec 14, 2026: all 1,126 breaches classified. CPU saturation 1,072, single occupant 40, mutex contention 6, unexplained 8. The worst breach, thread 1:1 at 46,683.56 us, waited while CPUs were busy for 98 percent of total capacity across 24 occupants. That changes the fix: the main problem in this run is runnable load on 2 emulated CPUs, not the mutex, even though mutex waits are long in aggregate (p50 925.07 us). Aggregate stats alone would have pointed at the wrong fix.
- Not yet done: live streaming (see above), demo video, Devpost submission (deadline Dec 15, 2026 20:00 WAT). GitHub repo is live at https://github.com/tydavid5/qnx-live-trace-tap and the dashboard is hosted at https://qnx-live-trace-tap.vercel.app showing the clean capture, labelled captured data.

## Who uses this, and for what

The buyer is a real time engineer shipping QNX in automotive, medical, or robotics products, where a thread that starts late can mean a missed control loop, a stale sensor reading, or a safety case that fails review. Today that engineer gets a trace file and hours of manual inspection, or a percentile chart that says latency is bad without saying why or what to change.

The workflow Live Trace Tap supports, end to end:

1. Capture on the bench with one deploy command, from a QNX target in QEMU today and the same traceprinter format on hardware.
2. Diagnose: every late thread classified by cause with the occupants that held the CPUs, so the first fix is aimed at load, locking, or priority based on evidence.
3. Budget check: does this run fit a 1 ms automotive loop, a 5 ms medical monitor cycle, or a 2 ms robotics loop, with slack at p99, not just the average.
4. Regression compare in CI: save each run, compare against the last good run, and fail the build when p99 or breach rate regresses.
5. Alert gate: a rule such as p99 over 500 us fires before a timing regression reaches a vehicle, a device, or a robot.

## Evidence pointers for reviewers

- QNX capture path: `target/deploy.sh` (qcc build, mkifs image, QEMU boot), `target/start-trace.sh` (tracelogger on target, traceprinter print), `target/workload.c` (workers at priorities 10 to 40 plus a mutex hog).
- Parser and diagnosis: `livetap/parser.py` (streaming traceprinter parser, occupant tracking), `livetap/diagnose.py` (cause classification, anomaly score), `livetap/runs.py` (save, compare, export, alerts, budget simulation).
- Measured record: `TEST_RESULTS.md`, including the live streaming dead end and the clean capture numbers.
- Tests: `tests/test_parser.py`, `tests/test_diagnose_runs.py`, `tests/test_dashboard.py`, and `tests/test_audit_regressions.py` (Dec 14 audit: CLI bad inputs, corrupt saved runs, localStorage sanitising, XSS in run names), 58 tests.

## Quick start (host only, no QNX needed)

```sh
python3 -m livetap --sample          # parse the bundled synthetic trace
python3 -m livetap --serve --sample  # dashboard at http://127.0.0.1:8765/
python3 -m livetap --input trace.txt # parse a real traceprinter text file
cat trace.txt | python3 -m livetap --input - --json
python3 -m livetap --input trace.txt --diagnose --save-run run-a.json
python3 -m livetap --input trace.txt --budget-us 1000 --exec-us 600 --alert-p99-us 500
python3 -m livetap --compare run-a.json run-b.json
python3 -m livetap --input trace.txt --export md --export-file report.md
```

Run the tests:

```sh
python3 tests/gen_synth.py
python3 -m unittest discover -s tests -v
```

## Getting the QNX SDP 8.0

Already installed for this project (SDP 8.0.0.00141, BSP 0.5.0.00836, licence serial [licence serial kept private], free non-commercial). The free licence is at **https://www.qnx.com/getqnx**; the QNX Everywhere overview page is https://qnx.software/en/developers/get-started/qnx-everywhere.

## Honest limits

- A dispatch-latency breach is a diagnostic signal, not proof of a missed application deadline.
- A mutex wait is a signal only, not proof of priority inversion.
- Only the **default** traceprinter format is parsed (`t:0x%08c CPU:%02C %-16Z:%-18z`). Custom `-p` formats are counted as unparsed, not guessed at.
- Timestamps are cycle counts converted with `TRACE_CYCLES_PER_SEC` from the trace header. Without that header, latencies are reported in cycles only.
- The live capture path ran on real QNX, but as a bounded `.kev` print after the run, not a live stream (see `TEST_RESULTS.md` sections 7.6 and 8.2). Live streaming through a traceprinter FIFO was tested end to end and fails: the traceparser library cannot parse a pipe (internal error code 16).
- The dashboard was verified on the real clean capture: `/stats` matches the CLI parser output on every field. The hosted page was click tested in a browser at desktop and mobile widths, including the scrubber, thread toggle, diagnosis, simulator, comparison, export, and alerts. It shows captured data, not a live stream.
- Dispatch latencies measured here are from a TCG-emulated target, so absolute values reflect emulation, not real hardware.

## Hackathon

QNX Global Hackathon 2026, $50,000 cash, category **Developer Tooling and Host Tools**. Submission period Nov 2 to Dec 15, 2026, 2:00 pm Eastern Time. Rules: https://qnx.devpost.com/rules. This project was created during the submission period.

## Layout

- `livetap/`, the host tool (Python 3.10+, standard library only)
  - `parser.py`, streaming traceprinter parser, latency stats, occupant tracking
  - `diagnose.py`, breach cause classification and anomaly scoring
  - `runs.py`, saved runs, comparison, export, alerts, budget simulation
  - `server.py`, dashboard server (SSE)
  - `__main__.py`, CLI
- `dashboard/index.html`, the live dashboard, plain HTML/JS
- `target/`, QNX-side pieces: `workload.c`, `start-trace.sh`, `stream-test.sh`, `deploy.sh`, `drive-console.exp`, `drive-stream.exp`, `drive-probe.exp`
- `tests/`, synthetic fixtures (labelled SYNTHETIC), generator, unit tests
- `spec.md`, the full spec, including the live path as it actually ran (see section 5)
- `TEST_RESULTS.md`, what was tested and what the numbers were

## Licence

MIT. See `LICENSE`.
