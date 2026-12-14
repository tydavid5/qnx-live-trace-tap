"""Streaming parser for QNX traceprinter text output.

Grounding (QNX SDP 8.0 docs, read 2026-11-13):
- traceprinter: https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.utilities/topic/t/traceprinter.html
- tracelogger:  https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.utilities/topic/t/tracelogger.html

Documented facts the parser relies on:
- Default traceprinter format string is "t:0x%08c CPU:%02C %-16Z:%-18z",
  giving lines like:  t:0x1310eee4 CPU:00 THREAD  :THCREATE      pid:1 tid:1
- Line shape: t:<clk_time> CPU:<cpu> [<class>: <event>: [<P1>: [<P2>: ...]]]
- clk_time is a 64-bit cycle count, broken into msb and lsb. Apart from
  at the start of the trace and when the lsb rolls over, only the lsb
  number is shown. CONTROL TIME events carry msb and lsb(offset).
- Header block lines look like:  TRACE_CYCLES_PER_SEC:: 400181900
  and  TRACE_CPU_NUM:: 4. Cycles per second converts cycles to time.
- THREAD events carry P1 = PID, P2 = thread ID. Relevant events:
  THREADY, THRUNNING, THMUTEX, THRECEIVE, THSEND, THREPLY, THNANOSLEEP,
  THCONDVAR, THJOIN, THINTR, THSEM, THSTOPPED, THDEAD, THCREATE,
  THDESTROY, THWAITPAGE, THSIGSUSPEND, THSIGWAITINFO, THNET_SEND,
  THNET_REPLY.
- Some events span several lines (e.g. PROCESS PROCCREATE_NAME has
  ppid, pid and name on continuation lines), and pid/tid parameters
  can wrap onto continuation lines. Lines that do not start with "t:"
  belong to the previous event.
- traceprinter runs on QNX OS, Linux and Windows; tracelogger runs on
  the QNX target only and needs root plus an instrumented procnto
  (all shipped versions are instrumented).

What the parser does:
- Feeds lines one at a time (streaming, no need for the whole file).
- Reconstructs full 64-bit cycle timestamps from the lsb shown in t:
  plus the msb tracked from CONTROL TIME events and from full-width
  values shown at trace start and lsb rollover.
- Pairs THREADY -> THRUNNING for the same (pid, tid). The difference
  is the dispatch latency: how long a ready thread waited for the CPU.
- Drops a pending ready when any other THREAD event for that thread
  arrives first (the thread blocked or changed state before it was
  dispatched, so the ready interval is stale).
- Records THMUTEX -> next THREADY for the same thread as a mutex-wait
  signal. This is a diagnostic signal only: mutex waiting alone does
  NOT prove priority inversion, and a dispatch-latency breach is NOT
  necessarily an application deadline miss.

Only the DEFAULT traceprinter format is supported. Custom -p formats
are not parsed; the parser counts and reports lines it cannot parse
instead of guessing.
"""

import re
from collections import defaultdict

from .stats import LatencyStats

# t:0x1310eee4 CPU:00 THREAD  :THCREATE      pid:1 tid:1
_EVENT_RE = re.compile(
    r"^t:0x([0-9a-fA-F]+)\s+CPU:(\d+)\s+([A-Za-z_][A-Za-z0-9_]*)\s*:([A-Za-z0-9_]*)\s*(.*)$"
)
#   TRACE_CYCLES_PER_SEC:: 400181900
_HEADER_RE = re.compile(r"^\s*(TRACE_[A-Z_]+)::\s*(.+?)\s*$")
# pid:1   tid:1   msb:0x0000000f,   lsb(offset):0x1310d81c
_PARAM_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_()]*):([^\s,]+)")

# THREAD events that mean "this thread is no longer just waiting to be
# dispatched", so a pending THREADY for it is stale.
_BLOCKING_EVENTS = {
    "THMUTEX", "THRECEIVE", "THSEND", "THREPLY", "THNANOSLEEP",
    "THCONDVAR", "THJOIN", "THINTR", "THSEM", "THSTOPPED", "THDEAD",
    "THCREATE", "THDESTROY", "THWAITPAGE", "THSIGSUSPEND",
    "THSIGWAITINFO", "THNET_SEND", "THNET_REPLY",
}

_MASK_32 = (1 << 32) - 1


class TraceEvent:
    """One parsed traceprinter event line (plus its continuations)."""

    __slots__ = ("cycles", "cpu", "cls", "event", "params", "raw")

    def __init__(self, cycles, cpu, cls, event, params, raw):
        self.cycles = cycles
        self.cpu = cpu
        self.cls = cls
        self.event = event
        self.params = params
        self.raw = raw

    def __repr__(self):
        return (
            f"TraceEvent(cycles={self.cycles}, cpu={self.cpu}, "
            f"{self.cls}:{self.event}, params={self.params})"
        )


class StreamingParser:
    """Feed traceprinter text line by line; read live latency stats."""

    def __init__(self, threshold_us=1000.0):
        self.threshold_us = float(threshold_us)
        self.cycles_per_sec = None
        self.cpu_count = None
        self.header = {}
        self.events_parsed = 0
        self.lines_unparsed = 0
        self.lines_total = 0
        self.in_kernel_events = False

        self._msb = 0
        self._prev_lsb = None
        self._pending_event = None      # (cycles, cpu, cls, event, [param text])
        self._pending_ready = {}        # (pid, tid) -> ready cycles
        self._pending_mutex = {}        # (pid, tid) -> mutex cycles

        self.dispatch = LatencyStats()          # all samples, microseconds
        self.dispatch_cycles = LatencyStats()   # all samples, cycles
        self.mutex_wait = LatencyStats()        # microseconds
        self.mutex_wait_cycles = LatencyStats()
        self.per_thread = defaultdict(LatencyStats)
        self.per_thread_cycles = defaultdict(LatencyStats)
        self.breaches = []              # (pid, tid, latency_us, ready_cycles)
        self.unpaired_running = 0
        self.stale_ready_dropped = 0

    # -- time conversion -------------------------------------------------

    def cycles_to_us(self, cycles):
        """Convert a cycle count to microseconds, or None if the trace
        header never gave TRACE_CYCLES_PER_SEC."""
        if self.cycles_per_sec is None:
            return None
        return cycles * 1_000_000.0 / self.cycles_per_sec

    # -- feeding ----------------------------------------------------------

    def feed_line(self, line):
        """Feed one line of traceprinter text. Returns the parsed
        TraceEvent when a complete event is flushed, else None."""
        line = line.rstrip("\n")
        self.lines_total += 1

        header = _HEADER_RE.match(line)
        if header:
            key, value = header.group(1), header.group(2)
            self.header[key] = value
            if key == "TRACE_CYCLES_PER_SEC":
                try:
                    self.cycles_per_sec = int(value)
                except ValueError:
                    self.lines_unparsed += 1
            elif key == "TRACE_CPU_NUM":
                try:
                    self.cpu_count = int(value)
                except ValueError:
                    pass
            return None

        if line.strip() == "-- KERNEL EVENTS --":
            self.in_kernel_events = True
            return None

        match = _EVENT_RE.match(line)
        if match:
            flushed = self._flush_pending()
            self._start_event(match, line)
            return flushed

        # Not a header, not an event line: a continuation of the
        # previous event (wrapped pid/tid, PROCCREATE_NAME fields, ...),
        # or blank / banner text.
        if self._pending_event is not None and line.strip():
            self._pending_event[4].append(line.strip())
            return None
        if (line.strip() and not line.startswith("TRACEPRINTER")
                and not line.startswith(" --")):
            self.lines_unparsed += 1
        return None

    def feed_text(self, text):
        """Feed a whole block of traceprinter text."""
        for line in text.splitlines():
            self.feed_line(line)
        return self.flush()

    def flush(self):
        """Flush any pending event and return it (or None)."""
        return self._flush_pending()

    # -- event handling ----------------------------------------------------

    def _start_event(self, match, raw_line):
        hex_time, cpu, cls, event, params_text = match.groups()
        hex_time = hex_time.strip()
        if len(hex_time) > 8:
            # Full 64-bit value, shown at trace start and lsb rollover.
            full = int(hex_time, 16)
            self._msb = full >> 32
            cycles = full
            self._prev_lsb = full & _MASK_32
        else:
            lsb = int(hex_time, 16)
            if self._prev_lsb is not None and lsb < self._prev_lsb:
                # lsb wrapped past 2^32; the next full value has not
                # been printed yet, so carry the msb forward ourselves.
                if self._prev_lsb - lsb > (1 << 31):
                    self._msb += 1
            self._prev_lsb = lsb
            cycles = (self._msb << 32) | lsb
        self._pending_event = [
            cycles, int(cpu), cls, event,
            [params_text.strip()] if params_text.strip() else [],
        ]
        self._pending_event_raw = raw_line

    def _flush_pending(self):
        if self._pending_event is None:
            return None
        cycles, cpu, cls, event, param_parts = self._pending_event
        raw = getattr(self, "_pending_event_raw", "")
        self._pending_event = None
        params = {}
        for part in param_parts:
            for key, value in _PARAM_RE.findall(part):
                params[key] = value
        ev = TraceEvent(cycles, cpu, cls, event, params, raw)
        self.events_parsed += 1
        self._handle_event(ev)
        return ev

    def _handle_event(self, ev):
        if ev.cls == "CONTROL" and ev.event == "TIME":
            msb = ev.params.get("msb")
            if msb is not None:
                try:
                    self._msb = int(msb, 16)
                except ValueError:
                    pass
            return
        if ev.cls != "THREAD":
            return
        pid = _int_param(ev.params, "pid")
        tid = _int_param(ev.params, "tid")
        if pid is None or tid is None:
            return
        key = (pid, tid)
        if ev.event == "THREADY":
            if key in self._pending_mutex:
                wait_cycles = ev.cycles - self._pending_mutex.pop(key)
                if wait_cycles >= 0:
                    self.mutex_wait_cycles.add(wait_cycles)
                    us = self.cycles_to_us(wait_cycles)
                    if us is not None:
                        self.mutex_wait.add(us)
            # A second THREADY replaces a stale pending one.
            self._pending_ready[key] = ev.cycles
        elif ev.event == "THRUNNING":
            if key in self._pending_ready:
                ready = self._pending_ready.pop(key)
                latency = ev.cycles - ready
                if latency >= 0:
                    self.dispatch_cycles.add(latency)
                    us = self.cycles_to_us(latency)
                    if us is not None:
                        self.dispatch.add(us)
                        self.per_thread[key].add(us)
                        if us > self.threshold_us:
                            self.breaches.append((pid, tid, us, ready))
                    self.per_thread_cycles[key].add(latency)
                else:
                    self.stale_ready_dropped += 1
            else:
                self.unpaired_running += 1
            self._pending_mutex.pop(key, None)
        elif ev.event in _BLOCKING_EVENTS:
            if key in self._pending_ready:
                self._pending_ready.pop(key)
                self.stale_ready_dropped += 1
            if ev.event == "THMUTEX":
                self._pending_mutex[key] = ev.cycles

    # -- reporting ---------------------------------------------------------

    def snapshot(self):
        """JSON-friendly snapshot of everything the dashboard shows."""
        per_thread = {}
        for (pid, tid), stats in sorted(self.per_thread.items()):
            per_thread[f"{pid}:{tid}"] = stats.summary()
        return {
            "cycles_per_sec": self.cycles_per_sec,
            "cpu_count": self.cpu_count,
            "events_parsed": self.events_parsed,
            "lines_total": self.lines_total,
            "lines_unparsed": self.lines_unparsed,
            "dispatch_us": self.dispatch.summary(),
            "dispatch_cycles": self.dispatch_cycles.summary(),
            "mutex_wait_us": self.mutex_wait.summary(),
            "mutex_wait_cycles": self.mutex_wait_cycles.summary(),
            "per_thread_us": per_thread,
            "breach_count": len(self.breaches),
            "breaches": [
                {"pid": pid, "tid": tid, "latency_us": us,
                 "ready_cycles": ready}
                for pid, tid, us, ready in self.breaches[-20:]
            ],
            "unpaired_running": self.unpaired_running,
            "stale_ready_dropped": self.stale_ready_dropped,
            "pending_ready": len(self._pending_ready),
            "threshold_us": self.threshold_us,
        }


def _int_param(params, name):
    value = params.get(name)
    if value is None:
        return None
    try:
        return int(value, 0)
    except ValueError:
        return None
