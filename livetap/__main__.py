"""Command line for Live Trace Tap.

Usage:
  python -m livetap --input trace.txt        parse a file, print a summary
  python -m livetap --input -                parse stdin, print a summary
  python -m livetap --sample                 parse the bundled synthetic trace
  python -m livetap --serve --port 8765      dashboard, reading stdin
  python -m livetap --serve --sample         dashboard, synthetic replay
  python -m livetap --input trace.txt --json print the full snapshot as JSON

--threshold-us sets the dispatch-latency breach line (default 1000 us).
A breach is a diagnostic signal only, not proof of a missed deadline.
"""

import argparse
import json
import sys

from .parser import StreamingParser
from .server import run_server

_SAMPLE = "sample"


def parse_stream(stream, threshold_us):
    parser = StreamingParser(threshold_us=threshold_us)
    for line in stream:
        parser.feed_line(line)
    parser.flush()
    return parser


def main(argv=None):
    args = argparse.ArgumentParser(
        prog="livetap",
        description="Live QNX 8.0 kernel-trace dispatch-latency monitor.")
    args.add_argument("--input", metavar="FILE",
                      help="traceprinter text file, or - for stdin")
    args.add_argument("--sample", action="store_true",
                      help="use the bundled synthetic trace")
    args.add_argument("--serve", action="store_true",
                      help="start the live dashboard server")
    args.add_argument("--port", type=int, default=8765,
                      help="dashboard port (default 8765)")
    args.add_argument("--threshold-us", type=float, default=1000.0,
                      help="dispatch-latency breach line in us (default 1000)")
    args.add_argument("--json", action="store_true",
                      help="print the full snapshot as JSON")
    opts = args.parse_args(argv)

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
        run_server(opts.port, source, opts.threshold_us, mode)
        return 0

    if source == _SAMPLE:
        import os
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "..", "tests", "data", "synth-multi-cpu.txt")
        with open(path, "r", encoding="utf-8") as handle:
            parser = parse_stream(handle, opts.threshold_us)
    elif source == "-":
        parser = parse_stream(sys.stdin, opts.threshold_us)
    else:
        with open(source, "r", encoding="utf-8") as handle:
            parser = parse_stream(handle, opts.threshold_us)

    snap = parser.snapshot()
    snap["mode"] = mode
    if opts.json:
        print(json.dumps(snap, indent=2))
    else:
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
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
