"""Unit tests for the Live Trace Tap streaming parser.

Run from the project root:  python3 -m unittest discover -s tests -v
All expected numbers are hand-computed from the intended latencies in
tests/gen_synth.py. The fixtures are synthetic, labelled as such.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from livetap.parser import StreamingParser  # noqa: E402

DATA = os.path.join(os.path.dirname(__file__), "data")


def parse_file(name, threshold_us=1000.0):
    parser = StreamingParser(threshold_us=threshold_us)
    with open(os.path.join(DATA, name), "r", encoding="utf-8") as handle:
        for line in handle:
            parser.feed_line(line)
    parser.flush()
    return parser


class TestBasicFixture(unittest.TestCase):
    def test_counts(self):
        p = parse_file("synth-basic.txt")
        self.assertEqual(p.events_parsed, 19)
        # The 2 unparsed lines are the "# SYNTHETIC TRACE" banner
        # comments at the top of the fixture, not traceprinter output.
        self.assertEqual(p.lines_unparsed, 2)
        self.assertEqual(p.cycles_per_sec, 1000000000)
        self.assertEqual(p.cpu_count, 2)

    def test_dispatch_summary(self):
        p = parse_file("synth-basic.txt")
        d = p.dispatch.summary()
        # Samples (us): [5, 12, 4, 4.096, 4.096, 4.096]
        self.assertEqual(d["count"], 6)
        self.assertAlmostEqual(d["min_us"], 4.0)
        self.assertAlmostEqual(d["max_us"], 12.0)
        self.assertAlmostEqual(d["mean_us"], 33.288 / 6, places=6)
        self.assertAlmostEqual(d["p50_us"], 4.096)
        self.assertAlmostEqual(d["p95_us"], 12.0)
        self.assertAlmostEqual(d["p99_us"], 12.0)

    def test_dispatch_cycles(self):
        p = parse_file("synth-basic.txt")
        d = p.dispatch_cycles.summary()
        self.assertEqual(d["count"], 6)
        self.assertEqual(d["min_us"], 4000)
        self.assertEqual(d["max_us"], 12000)

    def test_per_thread(self):
        p = parse_file("synth-basic.txt")
        snap = p.snapshot()
        per = snap["per_thread_us"]
        self.assertEqual(per["10:1"]["count"], 2)
        self.assertAlmostEqual(per["10:1"]["mean_us"], 8.5)
        self.assertEqual(per["10:2"]["count"], 1)
        self.assertAlmostEqual(per["10:2"]["max_us"], 4.0)
        self.assertEqual(per["10:4"]["count"], 1)
        self.assertAlmostEqual(per["10:4"]["max_us"], 4.096)
        self.assertEqual(per["10:5"]["count"], 1)
        self.assertEqual(per["10:6"]["count"], 1)
        self.assertNotIn("10:3", per)  # ready cancelled, run unpaired

    def test_mutex_wait(self):
        p = parse_file("synth-basic.txt")
        m = p.mutex_wait.summary()
        self.assertEqual(m["count"], 1)
        self.assertAlmostEqual(m["max_us"], 6.0)

    def test_stale_and_unpaired(self):
        p = parse_file("synth-basic.txt")
        self.assertEqual(p.stale_ready_dropped, 1)
        self.assertEqual(p.unpaired_running, 2)


class TestMultiCpuFixture(unittest.TestCase):
    def test_summary(self):
        p = parse_file("synth-multi-cpu.txt")
        d = p.dispatch.summary()
        # Samples (us): 1..10 plus 1500
        self.assertEqual(d["count"], 11)
        self.assertAlmostEqual(d["min_us"], 1.0)
        self.assertAlmostEqual(d["max_us"], 1500.0)
        self.assertAlmostEqual(d["mean_us"], 1555 / 11, places=6)
        self.assertAlmostEqual(d["p50_us"], 6.0)
        self.assertAlmostEqual(d["p95_us"], 1500.0)
        self.assertAlmostEqual(d["p99_us"], 1500.0)

    def test_breach(self):
        p = parse_file("synth-multi-cpu.txt", threshold_us=1000.0)
        self.assertEqual(p.snapshot()["breach_count"], 1)
        pid, tid, us, _ready = p.breaches[0]
        self.assertEqual((pid, tid), (20, 2))
        self.assertAlmostEqual(us, 1500.0)

    def test_per_thread(self):
        p = parse_file("synth-multi-cpu.txt")
        per = p.snapshot()["per_thread_us"]
        self.assertEqual(per["20:1"]["count"], 4)   # 1, 4, 7, 10
        self.assertAlmostEqual(per["20:1"]["mean_us"], 5.5)
        self.assertEqual(per["20:2"]["count"], 4)   # 2, 5, 8, 1500
        self.assertEqual(per["21:1"]["count"], 3)   # 3, 6, 9


class TestNoCpsFixture(unittest.TestCase):
    def test_cycles_without_us(self):
        p = parse_file("synth-no-cps.txt")
        self.assertIsNone(p.cycles_per_sec)
        self.assertIsNone(p.cycles_to_us(1000))
        self.assertEqual(p.dispatch_cycles.summary()["count"], 6)
        self.assertEqual(p.dispatch.summary()["count"], 0)


class TestStreamingBehaviour(unittest.TestCase):
    def test_line_by_line_equals_whole_text(self):
        with open(os.path.join(DATA, "synth-basic.txt")) as handle:
            text = handle.read()
        a = StreamingParser()
        a.feed_text(text)
        b = StreamingParser()
        for line in text.splitlines():
            b.feed_line(line)
        b.flush()
        self.assertEqual(a.snapshot(), b.snapshot())

    def test_unknown_lines_counted_not_crash(self):
        p = StreamingParser()
        p.feed_text("this is not a trace line\n"
                    "t:0x00002710 CPU:00 THREAD  :THREADY       pid:1 tid:1\n"
                    "t:0x00003a98 CPU:00 THREAD  :THRUNNING     pid:1 tid:1\n")
        self.assertEqual(p.lines_unparsed, 1)
        self.assertEqual(p.dispatch.summary()["count"], 0)  # no cps header

    def test_custom_format_line_not_parsed(self):
        # A custom -p format line does not match the default shape.
        p = StreamingParser()
        p.feed_text("e:0000000010 t:0.000.016us c:0x004be9a514 CPU:01 SYSTEM :\n")
        self.assertEqual(p.events_parsed, 0)
        self.assertEqual(p.lines_unparsed, 1)


if __name__ == "__main__":
    unittest.main()
