"""Live dashboard server for Live Trace Tap.

Standard library only. Serves the dashboard page, a server-sent
events (SSE) stream of parser snapshots, and a JSON stats snapshot.

Input sources:
- a traceprinter text file (--input FILE)
- standard input (--input -), e.g. a pipe from the QEMU link
- the bundled synthetic trace (--sample), clearly labelled synthetic,
  for demo and video use without a QNX target

The server never claims live data when it is replaying the sample:
the /stats payload carries "mode": "live" or "synthetic".
"""

import json
import os
import queue
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from .parser import StreamingParser

_HERE = os.path.dirname(os.path.abspath(__file__))
_DASHBOARD = os.path.join(_HERE, "..", "dashboard", "index.html")
_SAMPLE = os.path.join(_HERE, "..", "tests", "data", "synth-multi-cpu.txt")


class LiveFeed:
    """Owns one parser and broadcasts snapshots to SSE subscribers."""

    def __init__(self, threshold_us=1000.0, mode="live"):
        self.parser = StreamingParser(threshold_us=threshold_us)
        self.mode = mode
        self.subscribers = []
        self._lock = threading.Lock()
        self.finished = False
        self.error = None
        # A snapshot recomputes percentiles over all samples so far,
        # which is O(n log n) in the sample count. Broadcasting one
        # per input line is far too slow on a real trace (tens of
        # thousands of lines per second). Throttle to at most one
        # broadcast per _BROADCAST_INTERVAL seconds; flush() forces
        # the latest snapshot out when the feed ends.
        self._last_broadcast = 0.0
        self._pending = False

    _BROADCAST_INTERVAL = 0.25

    def _send_snapshot(self):
        snap = self.snapshot()
        payload = ("data: " + json.dumps(snap) + "\n\n").encode("utf-8")
        with self._lock:
            dead = []
            for q in self.subscribers:
                try:
                    q.put_nowait(payload)
                except queue.Full:
                    dead.append(q)
            for q in dead:
                self.subscribers.remove(q)

    def broadcast(self):
        now = time.monotonic()
        if now - self._last_broadcast < self._BROADCAST_INTERVAL:
            self._pending = True
            return
        self._pending = False
        self._send_snapshot()
        # Measure the throttle from when the snapshot FINISHED, not
        # when it started. A snapshot recomputes percentiles over
        # every sample so far (sorted() per percentile, per group),
        # so on a large real trace it takes longer than the 0.25 s
        # interval. Measuring from the start made every feed_line
        # trigger a full snapshot once that happened, and the feed
        # collapsed to ~2 lines/s (seen live 2026-11-13: the clean
        # 853k-line trace stalled at ~510k events, server at 99.9%
        # CPU). Measuring from completion gives the reader a full
        # interval of uninterrupted feeding between snapshots.
        self._last_broadcast = time.monotonic()

    def flush(self):
        """Force the latest snapshot out, even inside the throttle."""
        self._pending = False
        self._send_snapshot()
        self._last_broadcast = time.monotonic()

    def feed_line(self, line):
        self.parser.feed_line(line)
        self.broadcast()

    def feed_text(self, text):
        for line in text.splitlines():
            self.parser.feed_line(line)
        self.parser.flush()
        self.broadcast()

    def snapshot(self):
        snap = self.parser.snapshot()
        snap["mode"] = self.mode
        snap["finished"] = self.finished
        snap["error"] = self.error
        return snap

    def subscribe(self):
        q = queue.Queue(maxsize=50)
        with self._lock:
            self.subscribers.append(q)
        return q

    def unsubscribe(self, q):
        with self._lock:
            if q in self.subscribers:
                self.subscribers.remove(q)


def _read_source(feed, source):
    """Read traceprinter text from a file, stdin, or the sample file,
    feeding the parser line by line. Runs in its own thread."""
    try:
        if source == "sample":
            with open(_SAMPLE, "r", encoding="utf-8") as handle:
                for line in handle:
                    feed.feed_line(line)
        elif source == "-":
            import sys
            for line in sys.stdin:
                feed.feed_line(line)
        else:
            with open(source, "r", encoding="utf-8") as handle:
                for line in handle:
                    feed.feed_line(line)
    except (OSError, UnicodeDecodeError) as error:
        # Never die silently in this thread leaving an empty
        # dashboard that still claims to be live.
        feed.error = f"could not read source {source}: {error}"
    feed.parser.flush()
    feed.finished = True
    feed.flush()


def make_handler(feed):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # keep the console quiet
            pass

        def _send_json(self, payload, status=200):
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = urlsplit(self.path).path
            if path in ("/", "/index.html"):
                with open(_DASHBOARD, "rb") as handle:
                    body = handle.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif path == "/stats":
                self._send_json(feed.snapshot())
            elif path == "/events":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                sub = feed.subscribe()
                try:
                    # Send the current state immediately so the page
                    # never waits for the next event to render.
                    first = ("data: " + json.dumps(feed.snapshot())
                             + "\n\n").encode("utf-8")
                    self.wfile.write(first)
                    self.wfile.flush()
                    while True:
                        try:
                            payload = sub.get(timeout=15)
                        except queue.Empty:
                            # Heartbeat: a dead client surfaces here
                            # instead of leaking this thread forever.
                            payload = b": keepalive\n\n"
                        self.wfile.write(payload)
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                finally:
                    feed.unsubscribe(sub)
            elif path == "/sample":
                # Replay the synthetic trace as an SSE stream, one
                # event per chunk, for dashboard demo without QNX.
                if not os.path.isfile(_SAMPLE):
                    self._send_json(
                        {"error": "bundled synthetic sample is "
                                  "missing from this checkout"},
                        status=500)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                demo = StreamingParser(
                    threshold_us=feed.parser.threshold_us)
                with open(_SAMPLE, "r", encoding="utf-8") as handle:
                    for line in handle:
                        demo.feed_line(line)
                        snap = demo.snapshot()
                        snap["mode"] = "synthetic"
                        payload = ("data: " + json.dumps(snap)
                                   + "\n\n").encode("utf-8")
                        try:
                            self.wfile.write(payload)
                            self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError):
                            break
            else:
                self._send_json({"error": "not found", "path": path},
                                status=404)

    return Handler


def serve(port, source, threshold_us=1000.0, mode="live"):
    """Start the dashboard server. Returns (server, feed)."""
    feed = LiveFeed(threshold_us=threshold_us, mode=mode)
    reader = threading.Thread(
        target=_read_source, args=(feed, source), daemon=True)
    reader.start()
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(feed))
    return server, feed


def run_server(port, source, threshold_us=1000.0, mode="live"):
    server, feed = serve(port, source, threshold_us, mode)
    print(f"Live Trace Tap dashboard: http://127.0.0.1:{port}/ "
          f"(mode={mode}, source={source})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()
