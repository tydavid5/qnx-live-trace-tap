"""Tests for breach diagnosis, saved runs, export, alerts, budget.

Run from the project root:  python3 -m unittest discover -s tests -v
All traces here are synthetic and hand built in the documented
traceprinter format at 1 GHz, so 1000 cycles equals 1 microsecond.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from livetap.diagnose import classify_breach, diagnose_breaches  # noqa: E402
from livetap.parser import StreamingParser  # noqa: E402
from livetap.runs import (  # noqa: E402
    budget_simulation,
    compare_runs,
    evaluate_alerts,
    export_csv,
    export_markdown,
    load_run,
    save_run,
)

ROOT = os.path.join(os.path.dirname(__file__), "..")


def header(cpu_count=2):
    return (
        "TRACEPRINTER version 0.94\n"
        "  TRACE_CYCLES_PER_SEC:: 1000000000\n"
        f"         TRACE_CPU_NUM:: {cpu_count}\n"
        " -- KERNEL EVENTS --\n"
    )


def ev(us, cpu, event, pid, tid):
    cycles = int(us * 1000)
    return (f"t:0x{cycles:08x} CPU:{cpu:02d} THREAD  :{event:<18}"
            f"pid:{pid} tid:{tid}\n")


def parse(lines, threshold_us=1000.0, cpu_count=2):
    parser = StreamingParser(threshold_us=threshold_us)
    parser.feed_text(header(cpu_count) + "".join(lines))
    return parser


def normal_samples(start_us=0, count=10, cpu=1):
    """Small 5 us dispatches so median and MAD have a real basis."""
    lines = []
    for index in range(count):
        ready = start_us + index * 100
        lines.append(ev(ready, cpu, "THREADY", 40, 1))
        lines.append(ev(ready + 5, cpu, "THRUNNING", 40, 1))
    return lines


def mutex_hog_parser():
    lines = normal_samples()
    lines.append(ev(1000, 1, "THRECEIVE", 40, 1))
    # Hog 30:1 takes CPU 0 at 2000 us and keeps it. Victim 30:2 waits
    # 2000 us on a mutex, becomes ready at 4020 us, and is only
    # dispatched at 5520 us, a 1500 us ready window over threshold.
    lines.append(ev(1900, 0, "THREADY", 30, 1))
    lines.append(ev(2000, 0, "THRUNNING", 30, 1))
    lines.append(ev(2020, 0, "THMUTEX", 30, 2))
    lines.append(ev(4020, 0, "THREADY", 30, 2))
    lines.append(ev(5520, 0, "THRUNNING", 30, 2))
    return parse(lines)


def cpu_saturation_parser():
    lines = normal_samples()
    # Victim 31:9 ready at 2000 us, dispatched at 4000 us. Four
    # occupants rotate on each CPU for 500 us each, so both CPUs are
    # busy for the whole window and nobody dominates.
    lines.append(ev(2000, 0, "THREADY", 31, 9))
    for step in range(4):
        at = 2000 + step * 500
        lines.append(ev(at, 0, "THRUNNING", 32, step + 1))
        lines.append(ev(at, 1, "THRUNNING", 33, step + 1))
    lines.append(ev(4000, 0, "THRUNNING", 31, 9))
    return parse(lines)


def fake_snapshot(p50=10.0, p95=100.0, p99=200.0, max_us=300.0,
                  count=100, breaches=2, threshold=1000.0):
    return {
        "dispatch_us": {
            "count": count,
            "min_us": 1.0,
            "p50_us": p50,
            "p95_us": p95,
            "p99_us": p99,
            "max_us": max_us,
            "mean_us": 20.0,
        },
        "mutex_wait_us": {"count": 3, "p95_us": 50.0, "max_us": 80.0},
        "per_thread_us": {
            "10:1": {
                "count": count, "min_us": 1.0, "p50_us": p50,
                "p95_us": p95, "p99_us": p99, "max_us": max_us,
                "mean_us": 20.0,
            },
        },
        "breach_count": breaches,
        "threshold_us": threshold,
        "events_parsed": 500,
        "lines_unparsed": 0,
        "cpu_count": 2,
        "breaches": [],
    }


class TestClassification(unittest.TestCase):
    def test_mutex_hog_classified_as_mutex_contention(self):
        snap = mutex_hog_parser().snapshot()
        self.assertEqual(snap["breach_count"], 1)
        top = snap["diagnosis"]["top_breaches"][0]
        self.assertEqual(top["cause"], "mutex_contention")
        self.assertGreater(top["confidence"], 0.7)
        self.assertAlmostEqual(top["preceding_mutex_wait_us"], 2000.0)
        self.assertEqual(top["occupants"][0]["pid"], 30)
        self.assertEqual(top["occupants"][0]["tid"], 1)
        self.assertAlmostEqual(top["occupants"][0]["share"], 1.0)
        self.assertIn("mutex", top["evidence"])
        self.assertTrue(top["recommended_action"])
        counts = snap["diagnosis"]["summary"]["counts_by_cause"]
        self.assertEqual(counts["mutex_contention"], 1)

    def test_blocking_counts_and_last_mutex_wait(self):
        snap = mutex_hog_parser().snapshot()
        self.assertEqual(snap["blocking_counts"],
                         {"THMUTEX": 1, "THRECEIVE": 1})
        self.assertEqual(
            snap["blocking_counts_per_thread"]["30:2"], {"THMUTEX": 1})
        self.assertAlmostEqual(snap["last_mutex_wait_us"]["30:2"], 2000.0)

    def test_cpu_saturation_classified(self):
        snap = cpu_saturation_parser().snapshot()
        self.assertEqual(snap["breach_count"], 1)
        top = snap["diagnosis"]["top_breaches"][0]
        self.assertEqual(top["cause"], "cpu_saturation")
        self.assertAlmostEqual(top["cpu_busy_share"], 1.0)
        self.assertEqual(top["occupant_count"], 8)
        self.assertAlmostEqual(top["occupants"][0]["share"], 0.25)
        self.assertIsNone(top["preceding_mutex_wait_us"])

    def test_single_occupant_and_unexplained(self):
        single = classify_breach({
            "latency_us": 2000.0,
            "preceding_mutex_wait_us": None,
            "occupants": [{"pid": 7, "tid": 1, "cpu": 0, "share": 0.9}],
            "occupant_count": 1,
            "cpu_busy_share": 0.45,
            "cpu_count": 2,
        })
        self.assertEqual(single["cause"], "single_occupant")
        unexplained = classify_breach({
            "latency_us": 2000.0,
            "preceding_mutex_wait_us": None,
            "occupants": [],
            "occupant_count": 0,
            "cpu_busy_share": 0.0,
            "cpu_count": 2,
        })
        self.assertEqual(unexplained["cause"], "unexplained")
        self.assertLess(unexplained["confidence"], 0.5)
        # Two occupants filling two CPUs for the whole window is
        # saturation, even though each share is 1.0 on its own CPU.
        saturated = classify_breach({
            "latency_us": 1500.0,
            "preceding_mutex_wait_us": None,
            "occupants": [
                {"pid": 7, "tid": 1, "cpu": 0, "share": 1.0},
                {"pid": 7, "tid": 2, "cpu": 1, "share": 1.0},
            ],
            "occupant_count": 2,
            "cpu_busy_share": 1.0,
            "cpu_count": 2,
        })
        self.assertEqual(saturated["cause"], "cpu_saturation")

    def test_anomaly_flag_uses_global_median_and_mad(self):
        snap = mutex_hog_parser().snapshot()
        summary = snap["diagnosis"]["summary"]
        self.assertEqual(summary["anomaly_basis"], "dispatch_samples")
        self.assertEqual(summary["anomalous_count"], 1)
        top = snap["diagnosis"]["top_breaches"][0]
        self.assertTrue(top["anomalous"])
        self.assertGreaterEqual(abs(top["robust_z"]), 3.5)

    def test_top_breaches_capped_at_ten_largest(self):
        breaches = [
            {"pid": 1, "tid": index, "latency_us": float(index * 100),
             "occupants": [], "occupant_count": 0}
            for index in range(1, 16)
        ]
        result = diagnose_breaches(breaches, dispatch_samples=[5.0] * 20)
        self.assertEqual(result["summary"]["total_breaches"], 15)
        self.assertEqual(len(result["top_breaches"]), 10)
        self.assertEqual(result["top_breaches"][0]["latency_us"], 1500.0)
        self.assertEqual(result["top_breaches"][-1]["latency_us"], 600.0)

    def test_running_intervals_are_bounded(self):
        parser = StreamingParser(running_interval_capacity=3)
        lines = []
        for index in range(10):
            lines.append(ev(index * 100, 0, "THRUNNING", 50, index + 1))
        parser.feed_text(header() + "".join(lines))
        snap = parser.snapshot()
        self.assertEqual(snap["running_intervals_retained"]["0"], 3)
        self.assertEqual(snap["running_interval_capacity"], 3)


class TestRuns(unittest.TestCase):
    def test_save_and_load_round_trip(self):
        snap = mutex_hog_parser().snapshot()
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "nested", "run.json")
            save_run(snap, path)
            loaded = load_run(path)
        self.assertEqual(loaded["breach_count"], 1)
        self.assertEqual(
            loaded["diagnosis"]["top_breaches"][0]["cause"],
            "mutex_contention")
        json.dumps(loaded)

    def test_compare_regression_improvement_mixed(self):
        base = fake_snapshot()
        worse = fake_snapshot(p50=20.0, p95=200.0, p99=400.0,
                              max_us=600.0, breaches=5)
        result = compare_runs(base, worse)
        self.assertEqual(result["verdict"], "regression")
        self.assertAlmostEqual(result["deltas"]["p99_us"]["delta"], 200.0)
        self.assertAlmostEqual(
            result["deltas"]["breach_rate"]["delta"], 0.03)
        self.assertTrue(result["reasons"])

        better = fake_snapshot(p50=5.0, p95=50.0, p99=100.0,
                               max_us=150.0, breaches=0)
        self.assertEqual(compare_runs(base, better)["verdict"], "improvement")

        mixed = fake_snapshot(p50=5.0, p95=50.0, p99=400.0,
                              max_us=600.0, breaches=2)
        result = compare_runs(base, mixed)
        self.assertEqual(result["verdict"], "mixed")
        self.assertIn("p50_us", result["improved"])
        self.assertIn("p99_us", result["regressed"])

        unchanged = compare_runs(base, fake_snapshot())
        self.assertEqual(unchanged["verdict"], "mixed")
        self.assertTrue(any("no material change" in reason
                            for reason in unchanged["reasons"]))

    def test_export_csv_and_markdown(self):
        snap = mutex_hog_parser().snapshot()
        csv_text = export_csv(snap)
        rows = csv_text.strip().splitlines()
        self.assertTrue(rows[0].startswith("scope,pid,tid,count"))
        self.assertTrue(any(row.startswith("dispatch,") for row in rows))
        self.assertTrue(any(row.startswith("thread,30,2,") for row in rows))

        md_text = export_markdown(snap)
        self.assertIn("Bounded capture", md_text)
        self.assertIn("not live streaming", md_text)
        self.assertIn("mutex_contention", md_text)
        self.assertIn("30:1", md_text)
        self.assertNotIn("—", md_text)
        self.assertNotIn("--", md_text)
        self.assertNotIn("--", csv_text)

    def test_alerts(self):
        snap = fake_snapshot(p99=200.0)
        fired = evaluate_alerts(snap, [
            {"metric": "p99_us", "op": ">", "value": 150},
            {"metric": "p50_us", "op": ">", "value": 150},
            {"metric": "breach_rate", "op": ">=", "value": 0.02},
            {"metric": "missing_metric", "op": ">", "value": 0},
        ])
        self.assertEqual([item["metric"] for item in fired],
                         ["p99_us", "breach_rate"])
        self.assertEqual(fired[0]["actual"], 200.0)
        with self.assertRaises(ValueError):
            evaluate_alerts(snap, [
                {"metric": "p99_us", "op": "contains", "value": 1}])

    def test_budget_exact_when_allowed_equals_threshold(self):
        snap = fake_snapshot(count=100, breaches=2, threshold=1000.0)
        result = budget_simulation(snap, budget_us=1100.0, exec_us=100.0)
        self.assertEqual(result["allowed_dispatch_us"], 1000.0)
        self.assertFalse(result["miss_rate_is_estimate"])
        self.assertEqual(result["miss_rate_method"], "exact_breach_rate")
        self.assertAlmostEqual(result["estimated_miss_rate"], 0.02)
        self.assertAlmostEqual(result["slack_us"]["p50"], 990.0)
        self.assertAlmostEqual(result["slack_us"]["max"], 700.0)
        self.assertTrue(result["percentiles"]["p99"]["within_budget"])

        plain = budget_simulation(snap, budget_us=1000.0, exec_us=0.0)
        self.assertEqual(plain["miss_rate_method"], "exact_breach_rate")

    def test_budget_interpolation_is_labelled_estimate(self):
        snap = fake_snapshot(p50=10.0, p95=100.0, p99=200.0,
                             max_us=300.0, threshold=1000.0)
        result = budget_simulation(snap, budget_us=150.0, exec_us=0.0)
        self.assertTrue(result["miss_rate_is_estimate"])
        self.assertEqual(result["miss_rate_method"],
                         "percentile_interpolation_estimate")
        # Allowed 150 sits halfway between p95 at 100 and p99 at 200,
        # so the interpolated CDF is 97 percent and the miss rate 3
        # percent.
        self.assertAlmostEqual(result["estimated_miss_rate"], 0.03)
        self.assertAlmostEqual(result["slack_us"]["p99"], -50.0)
        self.assertFalse(result["percentiles"]["p99"]["within_budget"])


class TestCli(unittest.TestCase):
    def run_cli(self, *argv):
        return subprocess.run(
            [sys.executable, "-m", "livetap", *argv],
            cwd=ROOT, capture_output=True, text=True, timeout=60)

    def test_sample_diagnose_and_export(self):
        result = self.run_cli("--sample", "--diagnose")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("diagnosis", result.stdout)
        self.assertIn("breaches over 1000.0 us: 1", result.stdout)

        result = self.run_cli("--sample", "--export", "csv")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.startswith("scope,pid,tid"))

        result = self.run_cli("--sample", "--budget-us", "2000",
                              "--exec-us", "500", "--alert-p99-us", "100")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("budget simulation", result.stdout)
        self.assertIn("alert fired", result.stdout)

    def test_save_and_compare_via_cli(self):
        with tempfile.TemporaryDirectory() as folder:
            run_a = os.path.join(folder, "a.json")
            run_b = os.path.join(folder, "b.json")
            exported = os.path.join(folder, "report.md")
            result = self.run_cli("--sample", "--save-run", run_a,
                                  "--export", "md",
                                  "--export-file", exported)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(os.path.exists(run_a))
            with open(exported, encoding="utf-8") as handle:
                self.assertIn("Bounded capture", handle.read())
            save_run(fake_snapshot(), run_b)
            result = self.run_cli("--compare", run_a, run_b)
            self.assertEqual(result.returncode, 0, result.stderr)
            compared = json.loads(result.stdout)
            self.assertIn(compared["verdict"],
                          ("regression", "improvement", "mixed"))


if __name__ == "__main__":
    unittest.main()
