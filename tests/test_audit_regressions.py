"""Regression tests from the Dec 14 2026 audit.

Each test pins a flaw that was reproduced before the fix: CLI
tracebacks and silent flag conflicts, nan/negative/huge numeric
flags, corrupt saved runs, a zero cycles-per-second header, wrong
typed diagnosis fields, server query strings and dead sources, and
dashboard localStorage/XSS handling (static checks; the interactive
behaviour is click tested in headless Chromium).
"""

import io
import json
import os
import pathlib
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

from livetap.__main__ import main
from livetap.diagnose import classify_breach, diagnose_breaches
from livetap.parser import StreamingParser
from livetap.runs import (
    budget_simulation,
    compare_runs,
    evaluate_alerts,
    load_run,
    save_run,
)
from livetap.server import LiveFeed, _read_source

HTML = (pathlib.Path(__file__).parent.parent
        / "dashboard" / "index.html").read_text()


def run_cli(argv, stdin_text=""):
    out, err = io.StringIO(), io.StringIO()
    old_stdin = None
    import sys
    old_stdin = sys.stdin
    sys.stdin = io.StringIO(stdin_text)
    try:
        with redirect_stdout(out), redirect_stderr(err):
            code = main(argv)
    except SystemExit as exit_error:  # argparse errors
        code = exit_error.code
    finally:
        sys.stdin = old_stdin
    return code, out.getvalue(), err.getvalue()


class TestCliBadInputs(unittest.TestCase):
    def test_missing_input_file_is_clean_error_not_traceback(self):
        code, _, err = run_cli(["--input", "/no/such/trace.txt"])
        self.assertEqual(code, 1)
        self.assertIn("livetap: error:", err)
        self.assertNotIn("Traceback", err)

    def test_directory_as_input_is_clean_error(self):
        code, _, err = run_cli(["--input", tempfile.gettempdir()])
        self.assertEqual(code, 1)
        self.assertNotIn("Traceback", err)

    def test_empty_input_flag_does_not_hang_on_stdin(self):
        code, _, err = run_cli(["--input", ""])
        self.assertEqual(code, 2)
        self.assertIn("--input", err)

    def test_sample_and_input_conflict(self):
        code, _, err = run_cli(
            ["--sample", "--input", "trace.txt"])
        self.assertEqual(code, 2)
        self.assertIn("pick one", err)

    def test_serve_rejects_ignored_flags(self):
        for argv in (["--serve", "--sample", "--json"],
                     ["--serve", "--sample", "--export", "csv"],
                     ["--serve", "--sample", "--budget-us", "1000"],
                     ["--serve", "--sample", "--diagnose"]):
            code, _, _ = run_cli(argv)
            self.assertEqual(code, 2, argv)

    def test_port_needs_serve_and_valid_range(self):
        self.assertEqual(run_cli(["--sample", "--port", "8765"])[0], 2)
        self.assertEqual(
            run_cli(["--serve", "--sample", "--port", "99999"])[0], 2)
        self.assertEqual(
            run_cli(["--serve", "--sample", "--port", "-1"])[0], 2)

    def test_serve_missing_source_fails_fast(self):
        code, _, err = run_cli(
            ["--serve", "--input", "/no/such/trace.txt"])
        self.assertEqual(code, 1)
        self.assertIn("not found", err)

    def test_nan_negative_huge_numbers_rejected(self):
        for argv in (["--sample", "--budget-us", "nan"],
                     ["--sample", "--budget-us", "-5"],
                     ["--sample", "--budget-us", "0"],
                     ["--sample", "--budget-us", "inf"],
                     ["--sample", "--budget-us", "1000",
                      "--exec-us", "-1"],
                     ["--sample", "--threshold-us", "-1"],
                     ["--sample", "--threshold-us", "nan"],
                     ["--sample", "--alert-p99-us", "nan"],
                     ["--sample", "--alert-p99-us", "-3"]):
            code, out, _ = run_cli(argv)
            self.assertEqual(code, 2, argv)
            self.assertNotIn("nan", out)

    def test_binary_input_is_clean_error(self):
        with tempfile.NamedTemporaryFile(
                "wb", suffix=".txt", delete=False) as handle:
            handle.write(b"\xff\xfe\x00binary")
            path = handle.name
        try:
            code, _, err = run_cli(["--input", path])
        finally:
            os.unlink(path)
        self.assertEqual(code, 1)
        self.assertNotIn("Traceback", err)

    def test_empty_stdin_is_a_valid_empty_capture(self):
        code, out, _ = run_cli(
            ["--input", "-", "--diagnose", "--budget-us", "1000",
             "--alert-p99-us", "5"], stdin_text="")
        self.assertEqual(code, 0)
        self.assertIn("count=0", out)
        self.assertIn("no_samples", out)

    def test_export_file_creates_parent_and_rejects_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "nested", "report.csv")
            code, _, _ = run_cli(
                ["--sample", "--export", "csv",
                 "--export-file", target])
            self.assertEqual(code, 0)
            self.assertTrue(os.path.isfile(target))
            code, _, err = run_cli(
                ["--sample", "--export", "csv",
                 "--export-file", tmp])
            self.assertEqual(code, 1)
            self.assertNotIn("Traceback", err)

    def test_save_run_to_directory_is_clean_error(self):
        code, _, err = run_cli(
            ["--sample", "--save-run", tempfile.gettempdir()])
        self.assertEqual(code, 1)
        self.assertNotIn("Traceback", err)

    def test_json_output_is_strict_json(self):
        code, out, _ = run_cli(["--sample", "--json"])
        self.assertEqual(code, 0)
        json.loads(out)  # must parse
        self.assertNotIn("NaN", out)


class TestCorruptRuns(unittest.TestCase):
    def _write(self, tmp, name, text):
        path = os.path.join(tmp, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        return path

    def test_compare_rejects_non_json_and_wrong_shapes(self):
        with tempfile.TemporaryDirectory() as tmp:
            good = self._write(tmp, "good.json", json.dumps(
                {"dispatch_us": {"count": 2, "p50_us": 1.0},
                 "breach_count": 0}))
            for bad_text in ("not json", "[1,2]",
                             '{"dispatch_us": "x"}',
                             '{"dispatch_us": {"p50_us": "a"}}',
                             '{"breach_count": "y"}'):
                bad = self._write(tmp, "bad.json", bad_text)
                with self.assertRaises(ValueError, msg=bad_text):
                    load_run(bad)
                code, _, err = run_cli(["--compare", bad, good])
                self.assertEqual(code, 1, bad_text)
                self.assertNotIn("Traceback", err)

    def test_compare_runs_rejects_wrong_typed_dicts(self):
        with self.assertRaises(ValueError):
            compare_runs({"dispatch_us": [1]}, {})

    def test_save_run_refuses_nan(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                save_run({"p99_us": float("nan")},
                         os.path.join(tmp, "run.json"))

    def test_budget_simulation_validation(self):
        snap = {"dispatch_us": {"count": 1, "p50_us": 1.0},
                "breach_count": 0, "threshold_us": 1000.0}
        for budget, exec_us in ((-1, 0), (0, 0), (float("nan"), 0),
                                (float("inf"), 0), (1000, -1),
                                (1000, float("inf")), ("x", 0)):
            with self.assertRaises(ValueError):
                budget_simulation(snap, budget, exec_us)
        # Execution larger than the budget is honest, not an error:
        # allowed dispatch goes negative and slack shows it.
        result = budget_simulation(snap, 100, 500)
        self.assertEqual(result["allowed_dispatch_us"], -400)

    def test_evaluate_alerts_validation(self):
        snap = {"dispatch_us": {"count": 1, "p99_us": 10.0}}
        for rule in ({}, {"metric": "p99", "op": ">"}, None,
                     {"metric": "p99", "op": "~~", "value": 1},
                     {"metric": "p99", "op": ">", "value": "x"},
                     {"metric": "p99", "op": ">",
                      "value": float("nan")}):
            with self.assertRaises(ValueError, msg=repr(rule)):
                evaluate_alerts(snap, [rule])
        self.assertEqual(
            len(evaluate_alerts(
                snap, [{"metric": "p99", "op": ">", "value": 5}])), 1)


class TestParserAndDiagnosisGuards(unittest.TestCase):
    def test_zero_cycles_per_sec_does_not_divide_by_zero(self):
        parser = StreamingParser()
        parser.feed_text(
            "TRACE_CYCLES_PER_SEC:: 0\n"
            "TRACE_CPU_NUM:: -2\n"
            "t:0x00000010 CPU:00 THREAD:THREADY pid:1 tid:1\n"
            "t:0x00000020 CPU:00 THREAD:THRUNNING pid:1 tid:1\n")
        snap = parser.snapshot()
        self.assertIsNone(snap["cycles_per_sec"])
        self.assertIsNone(snap["cpu_count"])
        self.assertEqual(snap["dispatch_cycles"]["count"], 1)
        self.assertGreaterEqual(snap["lines_unparsed"], 1)

    def test_bad_threshold_rejected(self):
        for value in (-1, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                StreamingParser(threshold_us=value)

    def test_diagnosis_tolerates_wrong_typed_fields(self):
        result = classify_breach({
            "latency_us": "soon",
            "preceding_mutex_wait_us": "ages",
            "occupants": [{"pid": 1, "tid": 1, "share": "most"},
                          "junk", None],
            "cpu_busy_share": "busy",
            "occupant_count": "many",
        })
        self.assertIn(result["cause"],
                      ("mutex_contention", "cpu_saturation",
                       "single_occupant", "unexplained"))
        summary = diagnose_breaches(
            [{"latency_us": "x"}, None, {"latency_us": 2000.0}],
            dispatch_samples=[1.0, "x", None, 5.0])
        self.assertEqual(summary["summary"]["total_breaches"], 3)


class TestServerGuards(unittest.TestCase):
    def test_dead_source_sets_error_instead_of_silent_empty(self):
        feed = LiveFeed(mode="live")
        _read_source(feed, "/no/such/trace.txt")
        snap = feed.snapshot()
        self.assertTrue(snap["finished"])
        self.assertIn("could not read source", snap["error"])
        self.assertEqual(snap["events_parsed"], 0)

    def test_query_strings_do_not_404(self):
        # The handler strips the query before routing.
        self.assertIn("urlsplit(self.path).path",
                      pathlib.Path("livetap/server.py").read_text()
                      if os.path.exists("livetap/server.py") else
                      (pathlib.Path(__file__).parent.parent
                       / "livetap" / "server.py").read_text())


class TestDashboardGuards(unittest.TestCase):
    def test_diagnosis_action_field_is_read(self):
        # Captured data carries recommended_action; reading only
        # action/recommendation rendered "Not recorded" for every card.
        self.assertIn("b.recommended_action", HTML)

    def test_localstorage_is_sanitised_on_load(self):
        self.assertIn("cleanRuns(lsGet('livetap.savedRuns.v1'",
                      HTML)
        self.assertIn("cleanAlerts(lsGet('livetap.alertRules.v1'",
                      HTML)

    def test_run_names_are_escaped_and_capped(self):
        self.assertIn('maxlength="80"', HTML)
        self.assertIn("esc(r.name)", HTML)
        self.assertIn("esc(name)", HTML)
        # No raw interpolation of a run name into innerHTML.
        self.assertNotIn("'<b>'+r.name", HTML)
        self.assertNotIn("'+name+'", HTML.replace("esc(name)", ""))

    def test_empty_alert_threshold_is_not_zero(self):
        self.assertIn("raw.trim()===''?NaN:Number(raw)", HTML)

    def test_captured_labels_stay_honest(self):
        self.assertIn("CAPTURED DATA", HTML)
        self.assertIn("Not a live stream", HTML)
        self.assertIn("TCG-emulated", HTML)
        self.assertIn("localBanner", HTML)


if __name__ == "__main__":
    unittest.main()
