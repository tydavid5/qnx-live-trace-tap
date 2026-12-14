"""Command line for Live Trace Tap.

Usage:
  python -m livetap --input trace.txt        parse a file, print a summary
  python -m livetap --input -                parse stdin, print a summary
  python -m livetap --sample                 parse the bundled synthetic trace
  python -m livetap --serve --port 8765      dashboard, reading stdin
  python -m livetap --serve --sample         dashboard, synthetic replay
  python -m livetap --input trace.txt --json print the full snapshot as JSON
  python -m livetap --sample --diagnose      summary plus breach diagnosis
  python -m livetap --sample --export md     print a Markdown report
  python -m livetap --sample --save-run run.json
  python -m livetap --compare old.json new.json

The threshold flag sets the dispatch latency breach line, default
1000 us. A breach is a diagnostic signal only, not proof of a missed
deadline. Analysis covers a bounded capture window. It is not live
streaming.
"""

import argparse
import json
import math
import os
import sys

from .parser import StreamingParser
from .runs import (
    budget_simulation,
    compare_runs,
    evaluate_alerts,
    export_csv,
    export_markdown,
    load_run,
    save_run,
)
from .server import run_server

_SAMPLE = "sample"


def parse_stream(stream, threshold_us):
    parser = StreamingParser(threshold_us=threshold_us)
    for line in stream:
        parser.feed_line(line)
    parser.flush()
    return parser


def _print_diagnosis(snapshot, stream=None):
    stream = stream or sys.stdout
    diagnosis = snapshot.get("diagnosis") or {}
    summary = diagnosis.get("summary") or {}
    counts = summary.get("counts_by_cause") or {}
    print("diagnosis (bounded capture context, not live streaming):",
          file=stream)
    print(f"  breaches classified: {summary.get('total_breaches', 0)}, "
          f"anomalous: {summary.get('anomalous_count', 0)}", file=stream)
    for cause in sorted(counts):
        print(f"  {cause}: {counts[cause]}", file=stream)
    for breach in diagnosis.get("top_breaches") or []:
        print(f"  thread {breach.get('pid')}:{breach.get('tid')} "
              f"latency {breach.get('latency_us')} us, "
              f"cause {breach.get('cause')} "
              f"(confidence {breach.get('confidence')}), "
              f"anomalous {bool(breach.get('anomalous'))} "
              f"(robust z {breach.get('robust_z')})", file=stream)
        if breach.get("evidence"):
            print(f"    evidence: {breach['evidence']}", file=stream)
        if breach.get("recommended_action"):
            print(f"    action: {breach['recommended_action']}", file=stream)
        occupants = breach.get("occupants") or []
        if occupants:
            described = ", ".join(
                f"{item.get('pid')}:{item.get('tid')} on CPU "
                f"{item.get('cpu')} "
                f"{(item.get('share') or 0) * 100:.0f} percent"
                for item in occupants)
            print(f"    occupants: {described}", file=stream)


def _print_budget(budget):
    print(f"budget simulation: budget {budget['budget_us']} us, "
          f"execution {budget['exec_us']} us, allowed dispatch "
          f"{budget['allowed_dispatch_us']} us")
    for name in ("p50", "p95", "p99", "max"):
        item = budget["percentiles"][name]
        print(f"  slack at {name}: {item['slack_us']} us "
              f"(latency {item['latency_us']} us)")
    print(f"  miss rate: {budget['estimated_miss_rate']} "
          f"({budget['miss_rate_method']})")
    print(f"  {budget['note']}")


def _write_output(text, export_file):
    if export_file:
        parent = os.path.dirname(os.path.abspath(export_file))
        os.makedirs(parent, exist_ok=True)
        with open(export_file, "w", encoding="utf-8") as handle:
            handle.write(text)
            if not text.endswith("\n"):
                handle.write("\n")
    else:
        sys.stdout.write(text)
        if not text.endswith("\n"):
            sys.stdout.write("\n")


def main(argv=None):
    args = argparse.ArgumentParser(
        prog="livetap",
        description="QNX 8.0 kernel trace dispatch latency monitor "
                    "for bounded captures.")
    args.add_argument("--input", metavar="FILE",
                      help="traceprinter text file, or - for stdin")
    args.add_argument("--sample", action="store_true",
                      help="use the bundled synthetic trace")
    args.add_argument("--serve", action="store_true",
                      help="start the dashboard server")
    args.add_argument("--port", type=int, default=None,
                      help="dashboard port (default 8765, needs --serve)")
    args.add_argument("--threshold-us", type=float, default=1000.0,
                      help="dispatch latency breach line in us (default 1000)")
    args.add_argument("--json", action="store_true",
                      help="print the full snapshot as JSON")
    args.add_argument("--save-run", metavar="FILE",
                      help="save the snapshot as a run JSON file")
    args.add_argument("--compare", nargs=2, metavar=("A", "B"),
                      help="compare two saved run files and print JSON")
    args.add_argument("--export", choices=("csv", "md", "json"),
                      help="export the snapshot in this format")
    args.add_argument("--export-file", metavar="FILE",
                      help="write the export to this file instead of stdout")
    args.add_argument("--budget-us", type=float, default=None,
                      help="period budget in us for budget simulation")
    args.add_argument("--exec-us", type=float, default=None,
                      help="execution time in us inside the budget")
    args.add_argument("--alert-p99-us", type=float, default=None,
                      help="fire an alert when p99 dispatch latency "
                           "exceeds this value in us")
    args.add_argument("--diagnose", action="store_true",
                      help="print the breach diagnosis")
    opts = args.parse_args(argv)

    # Numeric flags must be finite and in range. argparse happily
    # accepts nan/inf/negative floats, which used to produce nonsense
    # output (and invalid JSON) instead of an error.
    def _check_number(flag, value, minimum, exclusive=False):
        if value is None:
            return
        bad = not math.isfinite(value) or (
            value <= minimum if exclusive else value < minimum)
        if bad:
            bound = "greater than" if exclusive else "at least"
            args.error(f"{flag} must be a finite number {bound} "
                       f"{minimum:g}, got {value!r}")

    _check_number("--threshold-us", opts.threshold_us, 0)
    _check_number("--budget-us", opts.budget_us, 0, exclusive=True)
    _check_number("--exec-us", opts.exec_us, 0)
    _check_number("--alert-p99-us", opts.alert_p99_us, 0)
    if opts.port is not None:
        if not opts.serve:
            args.error("the port flag needs --serve")
        if not 1 <= opts.port <= 65535:
            args.error(f"--port must be between 1 and 65535, "
                       f"got {opts.port}")
    if opts.input is not None and not opts.input.strip():
        args.error("--input needs a file path, or - for stdin")
    if opts.sample and opts.input is not None:
        args.error("--sample and --input are different sources, "
                   "pick one")
    if opts.compare and (opts.sample or opts.input is not None):
        args.error("comparison reads two saved runs, it takes no "
                   "trace source")
    if opts.serve and (opts.json or opts.export or opts.export_file
                       or opts.save_run or opts.diagnose
                       or opts.budget_us is not None
                       or opts.alert_p99_us is not None):
        args.error("the dashboard server takes only a source, "
                   "--port, and --threshold-us")
    if opts.export_file and not opts.export and not opts.compare:
        args.error("the export file flag needs an export format")
    if opts.exec_us is not None and opts.budget_us is None:
        args.error("the execution flag needs a budget value")
    if opts.compare and opts.export not in (None, "json"):
        args.error("comparison output is JSON, so only a JSON export fits")
    if opts.compare and opts.serve:
        args.error("comparison cannot run with the dashboard server")
    if opts.compare and (opts.save_run or opts.diagnose
                         or opts.budget_us is not None
                         or opts.alert_p99_us is not None):
        args.error("comparison only takes an optional JSON export")

    try:
        return _run(opts)
    except BrokenPipeError:
        return 1
    except (OSError, UnicodeDecodeError, ValueError) as error:
        # Bad paths, directories, binary input, corrupt saved runs:
        # one clean line and a nonzero exit, never a traceback.
        print(f"livetap: error: {error}", file=sys.stderr)
        return 1


def _run(opts):
    if opts.compare:
        result = compare_runs(load_run(opts.compare[0]),
                              load_run(opts.compare[1]))
        _write_output(json.dumps(result, indent=2, allow_nan=False),
                      opts.export_file)
        return 0

    if opts.sample:
        source = _SAMPLE
        mode = "synthetic"
    elif opts.input:
        source = opts.input
        mode = "live"
    else:
        source = "-"
        mode = "live"

    if opts.serve:
        # Fail fast on a bad source instead of serving an empty
        # dashboard that still claims to be live.
        if source not in (_SAMPLE, "-") and not os.path.isfile(source):
            raise ValueError(f"input file not found: {source}")
        run_server(opts.port or 8765, source, opts.threshold_us, mode)
        return 0

    if source == _SAMPLE:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "..", "tests", "data", "synth-multi-cpu.txt")
        if not os.path.isfile(path):
            raise ValueError(
                "bundled synthetic sample is missing "
                f"({os.path.normpath(path)}); run from a full "
                "checkout or pass --input")
        with open(path, "r", encoding="utf-8") as handle:
            parser = parse_stream(handle, opts.threshold_us)
    elif source == "-":
        parser = parse_stream(sys.stdin, opts.threshold_us)
    else:
        with open(source, "r", encoding="utf-8") as handle:
            parser = parse_stream(handle, opts.threshold_us)

    snap = parser.snapshot()
    snap["mode"] = mode
    if opts.budget_us is not None:
        snap["budget_simulation"] = budget_simulation(
            snap, opts.budget_us,
            opts.exec_us if opts.exec_us is not None else 0.0)
    if opts.alert_p99_us is not None:
        snap["alerts"] = evaluate_alerts(snap, [{
            "metric": "p99_us",
            "op": ">",
            "value": opts.alert_p99_us,
        }])
    if opts.save_run:
        save_run(snap, opts.save_run)
        # Keep machine readable stdout clean when an export or JSON
        # snapshot is going there.
        stream = sys.stderr if (opts.json or (opts.export
                                              and not opts.export_file)) \
            else sys.stdout
        print(f"saved run: {opts.save_run}", file=stream)

    if opts.export:
        if opts.export == "csv":
            text = export_csv(snap)
        elif opts.export == "md":
            text = export_markdown(snap)
        else:
            text = json.dumps(snap, indent=2, allow_nan=False)
        _write_output(text, opts.export_file)
        if opts.diagnose:
            # Keep a stdout export machine readable.
            _print_diagnosis(
                snap, stream=sys.stdout if opts.export_file else sys.stderr)
        return 0

    if opts.json:
        print(json.dumps(snap, indent=2, allow_nan=False))
        return 0

    d = snap["dispatch_us"]
    print(f"events parsed: {snap['events_parsed']} "
          f"({snap['lines_unparsed']} lines unparsed)")
    print(f"dispatch latency (us): count={d['count']} "
          f"min={d['min_us']} p50={d['p50_us']} p95={d['p95_us']} "
          f"p99={d['p99_us']} max={d['max_us']} mean={d['mean_us']}")
    print(f"mutex waits (us): count={snap['mutex_wait_us']['count']} "
          f"max={snap['mutex_wait_us']['max_us']}")
    print(f"breaches over {opts.threshold_us} us: {snap['breach_count']}")
    print(f"unpaired THRUNNING: {snap['unpaired_running']}, "
          f"stale ready dropped: {snap['stale_ready_dropped']}")
    if opts.diagnose:
        _print_diagnosis(snap)
    if opts.budget_us is not None:
        _print_budget(snap["budget_simulation"])
    if opts.alert_p99_us is not None:
        if snap["alerts"]:
            for alert in snap["alerts"]:
                print(f"alert fired: {alert['message']}")
        else:
            print(f"alert p99 over {opts.alert_p99_us} us: not fired")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
