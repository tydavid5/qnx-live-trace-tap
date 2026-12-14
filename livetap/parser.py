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

Only the DEFAULT traceprinter format is supported. Custom formats are
not parsed; the parser counts and reports lines it cannot parse
instead of guessing.

Diagnosis context: the parser keeps a bounded deque of recent running
intervals per CPU, the last mutex wait per thread, and blocking counts
per event and per thread. When a dispatch latency breaches the
threshold, the breach record carries the occupants that overlapped the
ready window, the mutex wait that immediately preceded that ready
window, and the busy share of total CPU capacity over the window. The
snapshot classifies each breach through livetap.diagnose. This is
bounded capture analysis over the retained window, not live streaming.
"""

import math
import re
from collections import Counter, defaultdict, deque

from .diagnose import diagnose_breaches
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

# Events counted as blocking. THCREATE and THDESTROY sit in
# _BLOCKING_EVENTS because they cancel a pending ready, but they are
# lifecycle events rather than blocking, so they are not counted here.
_COUNTED_BLOCKING_EVENTS = _BLOCKING_EVENTS - {"THCREATE", "THDESTROY"}

# Occupants kept on one breach record, largest overlap first. The full
# occupant count is recorded separately.
_MAX_OCCUPANTS_PER_BREACH = 10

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

    def __init__(self, threshold_us=1000.0, running_interval_capacity=512):
        self.threshold_us = float(threshold_us)
        if not math.isfinite(self.threshold_us) or self.threshold_us < 0:
            raise ValueError(
                "threshold_us must be a finite number of at least 0, "
                f"got {threshold_us!r}")
        self.running_interval_capacity = int(running_interval_capacity)
        if self.running_interval_capacity < 1:
            raise ValueError("running_interval_capacity must be at least 1")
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
        # Context for the current pending ready of each thread. The
        # preceding mutex wait belongs to that ready window only, so a
        # stale wait from an earlier dispatch never leaks into a breach.
        self._ready_context = {}
        self._last_mutex_wait_us = {}   # (pid, tid) -> microseconds
        self._last_mutex_wait_cycles = {}
        self.blocking_counts = Counter()
        self.blocking_counts_per_thread = defaultdict(Counter)
        # Running intervals per CPU, bounded so a long capture cannot
        # grow this without limit. Each interval is
        # (pid, tid, start_cycles, end_cycles).
        self._running_intervals = defaultdict(
            lambda: deque(maxlen=self.running_interval_capacity))
        self._running_evicted = Counter()
        self._cpu_current = {}          # cpu -> (pid, tid, start cycles)
        self._thread_cpu = {}           # (pid, tid) -> cpu
        self._cpus_seen = set()

        self.dispatch = LatencyStats()          # all samples, microseconds
        self.dispatch_cycles = LatencyStats()   # all samples, cycles
        self.mutex_wait = LatencyStats()        # microseconds
        self.mutex_wait_cycles = LatencyStats()
        self.per_thread = defaultdict(LatencyStats)
        self.per_thread_cycles = defaultdict(LatencyStats)
        self.breaches = []              # (pid, tid, latency_us, ready_cycles)
        self.breach_records = []        # breach dicts with window context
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
                    cycles = int(value)
                except ValueError:
                    cycles = 0
                if cycles > 0:
                    self.cycles_per_sec = cycles
                else:
                    # A zero/negative/garbled rate would divide by
                    # zero or invert every latency. Count it as
                    # unparsed and keep latencies in cycles only.
                    self.lines_unparsed += 1
            elif key == "TRACE_CPU_NUM":
                try:
                    cpu_count = int(value)
                except ValueError:
                    cpu_count = 0
                if cpu_count > 0:
                    self.cpu_count = cpu_count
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

    def _close_running(self, cpu, end_cycles):
        """End the open running interval on one CPU, if any."""
        current = self._cpu_current.pop(cpu, None)
        if current is None:
            return
        pid, tid, start = current
        if self._thread_cpu.get((pid, tid)) == cpu:
            del self._thread_cpu[(pid, tid)]
        if end_cycles > start:
            intervals = self._running_intervals[cpu]
            if (self.running_interval_capacity > 0
                    and len(intervals) == self.running_interval_capacity):
                self._running_evicted[cpu] += 1
            intervals.append((pid, tid, start, end_cycles))

    def _close_thread_running(self, key, end_cycles):
        """End the open running interval of one thread, if any."""
        cpu = self._thread_cpu.get(key)
        if cpu is not None:
            self._close_running(cpu, end_cycles)

    def _breach_context(self, key, ready_cycles, running_cycles, cpu):
        """Occupants and CPU busy share over one ready window.

        Closed intervals come from the bounded per CPU deques. A thread
        still running on another CPU counts as an occupant up to the
        end of the window without closing its interval. Share is the
        overlap divided by the window length, per occupant, so shares
        across CPUs can add to more than one.
        """
        window = running_cycles - ready_cycles
        overlaps = {}
        busy_cycles = 0
        context_complete = True
        cpus = set(self._running_intervals) | set(self._cpu_current)
        for interval_cpu in cpus:
            intervals = self._running_intervals.get(interval_cpu, ())
            if (self._running_evicted[interval_cpu]
                    and intervals
                    and intervals[0][2] > ready_cycles):
                # Older intervals that may have overlapped this window
                # were evicted from the bounded deque.
                context_complete = False
            candidates = list(intervals)
            current = self._cpu_current.get(interval_cpu)
            if current is not None:
                candidates.append(
                    (current[0], current[1], current[2], running_cycles))
            for pid, tid, start, end in candidates:
                if (pid, tid) == key:
                    continue
                overlap = min(end, running_cycles) - max(start, ready_cycles)
                if overlap <= 0:
                    continue
                busy_cycles += overlap
                slot = overlaps.setdefault((pid, tid, interval_cpu), 0)
                overlaps[(pid, tid, interval_cpu)] = slot + overlap
        occupants = []
        for (pid, tid, interval_cpu), overlap in overlaps.items():
            occupants.append({
                "pid": pid,
                "tid": tid,
                "cpu": interval_cpu,
                "overlap_us": self.cycles_to_us(overlap),
                "overlap_cycles": overlap,
                "share": overlap / window if window > 0 else 0.0,
            })
        occupants.sort(key=lambda item: (
            -item["overlap_cycles"], item["pid"], item["tid"], item["cpu"]))
        if self.cpu_count:
            cpu_count = self.cpu_count
        elif self._cpus_seen:
            cpu_count = max(self._cpus_seen) + 1
        else:
            cpu_count = 1
        busy_share = None
        if window > 0 and cpu_count > 0:
            busy_share = min(1.0, busy_cycles / (cpu_count * window))
        return {
            "occupants": occupants[:_MAX_OCCUPANTS_PER_BREACH],
            "occupant_count": len(occupants),
            "cpu_busy_share": busy_share,
            "cpu_count": cpu_count,
            "cpu": cpu,
            "context_complete": context_complete,
        }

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
        self._cpus_seen.add(ev.cpu)
        if ev.event == "THREADY":
            # A thread that becomes ready again is no longer running.
            self._close_thread_running(key, ev.cycles)
            preceding_mutex_us = None
            preceding_mutex_cycles = None
            if key in self._pending_mutex:
                wait_cycles = ev.cycles - self._pending_mutex.pop(key)
                if wait_cycles >= 0:
                    self.mutex_wait_cycles.add(wait_cycles)
                    self._last_mutex_wait_cycles[key] = wait_cycles
                    preceding_mutex_cycles = wait_cycles
                    us = self.cycles_to_us(wait_cycles)
                    if us is not None:
                        self.mutex_wait.add(us)
                        self._last_mutex_wait_us[key] = us
                        preceding_mutex_us = us
            # A second THREADY replaces a stale pending one.
            self._pending_ready[key] = ev.cycles
            self._ready_context[key] = {
                "preceding_mutex_wait_us": preceding_mutex_us,
                "preceding_mutex_wait_cycles": preceding_mutex_cycles,
            }
        elif ev.event == "THRUNNING":
            # The previous occupant of this CPU stops here. The same
            # thread may also hold an open interval on another CPU.
            self._close_thread_running(key, ev.cycles)
            self._close_running(ev.cpu, ev.cycles)
            if key in self._pending_ready:
                ready = self._pending_ready.pop(key)
                context = self._ready_context.pop(key, {})
                latency = ev.cycles - ready
                if latency >= 0:
                    self.dispatch_cycles.add(latency)
                    us = self.cycles_to_us(latency)
                    if us is not None:
                        self.dispatch.add(us)
                        self.per_thread[key].add(us)
                        if us > self.threshold_us:
                            self.breaches.append((pid, tid, us, ready))
                            record = {
                                "pid": pid,
                                "tid": tid,
                                "latency_us": us,
                                "ready_cycles": ready,
                                "running_cycles": ev.cycles,
                                "preceding_mutex_wait_us": context.get(
                                    "preceding_mutex_wait_us"),
                                "preceding_mutex_wait_cycles": context.get(
                                    "preceding_mutex_wait_cycles"),
                            }
                            record.update(self._breach_context(
                                key, ready, ev.cycles, ev.cpu))
                            self.breach_records.append(record)
                    self.per_thread_cycles[key].add(latency)
                else:
                    self.stale_ready_dropped += 1
            else:
                self.unpaired_running += 1
            self._pending_mutex.pop(key, None)
            self._cpu_current[ev.cpu] = (pid, tid, ev.cycles)
            self._thread_cpu[key] = ev.cpu
        elif ev.event in _BLOCKING_EVENTS:
            self._close_thread_running(key, ev.cycles)
            if ev.event in _COUNTED_BLOCKING_EVENTS:
                self.blocking_counts[ev.event] += 1
                self.blocking_counts_per_thread[key][ev.event] += 1
            if key in self._pending_ready:
                self._pending_ready.pop(key)
                self._ready_context.pop(key, None)
                self.stale_ready_dropped += 1
            if ev.event == "THMUTEX":
                self._pending_mutex[key] = ev.cycles

    # -- reporting ---------------------------------------------------------

    def snapshot(self):
        """JSON-friendly snapshot of everything the dashboard shows.

        The diagnosis classifies every recorded breach, but only the
        ten largest are returned in full, and the breaches list keeps
        its previous last twenty shape with context added.
        """
        per_thread = {}
        for (pid, tid), stats in sorted(self.per_thread.items()):
            per_thread[f"{pid}:{tid}"] = stats.summary()
        blocking_per_thread = {}
        for (pid, tid), counts in sorted(
                self.blocking_counts_per_thread.items()):
            blocking_per_thread[f"{pid}:{tid}"] = dict(sorted(counts.items()))
        last_mutex = {}
        for (pid, tid), us in sorted(self._last_mutex_wait_us.items()):
            last_mutex[f"{pid}:{tid}"] = us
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
            "breaches": [dict(record) for record in self.breach_records[-20:]],
            "diagnosis": diagnose_breaches(
                self.breach_records,
                dispatch_samples=self.dispatch.samples,
            ),
            "blocking_counts": dict(sorted(self.blocking_counts.items())),
            "blocking_counts_per_thread": blocking_per_thread,
            "last_mutex_wait_us": last_mutex,
            "running_interval_capacity": self.running_interval_capacity,
            "running_intervals_retained": {
                str(cpu): len(intervals)
                for cpu, intervals in sorted(self._running_intervals.items())
            },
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
