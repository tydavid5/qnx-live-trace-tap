"""Saved runs, comparison, export, alerts, and budget simulation.

A run is one parser snapshot stored as JSON. Snapshots describe a
bounded capture window. Nothing here streams live data, and exports
say so where a reader might otherwise assume otherwise.
"""

import csv
import io
import json
import math
import operator
import os

from .diagnose import diagnose_breaches

# Relative change below this fraction counts as no material change when
# compare_runs decides a verdict.
_MATERIAL_FRACTION = 0.05

_OPS = {
    ">": operator.gt,
    ">=": operator.ge,
    "<": operator.lt,
    "<=": operator.le,
    "==": operator.eq,
    "!=": operator.ne,
}


def save_run(snapshot, path):
    """Write one snapshot to path as JSON. Returns the path as text."""
    path = os.fspath(path)
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        # allow_nan=False: a saved run must be valid JSON, never
        # the Python-only NaN/Infinity tokens.
        json.dump(snapshot, handle, indent=2, sort_keys=True,
                  allow_nan=False)
        handle.write("\n")
    return path


def load_run(path):
    """Read a saved run JSON file and return the snapshot dict."""
    with open(os.fspath(path), "r", encoding="utf-8") as handle:
        try:
            data = json.load(handle)
        except json.JSONDecodeError as error:
            raise ValueError(
                f"{path} is not valid JSON ({error})") from error
    if not isinstance(data, dict):
        raise ValueError(
            f"saved run {path} must contain a JSON object")
    _validate_snapshot(data, str(path))
    return data


def _as_snapshot(run):
    if isinstance(run, dict):
        return run
    return load_run(run)


def _is_number(value):
    return (isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value))


def _validate_snapshot(snapshot, where="snapshot"):
    """Reject corrupt saved runs with a clear error instead of
    crashing deep inside compare/export on a wrong-typed field."""
    if not isinstance(snapshot, dict):
        raise ValueError(f"{where} must be a JSON object")
    for key in ("dispatch_us", "mutex_wait_us"):
        section = snapshot.get(key)
        if section is not None and not isinstance(section, dict):
            raise ValueError(f"{where}: {key} must be an object")
        if isinstance(section, dict):
            for field, value in section.items():
                if value is not None and not _is_number(value):
                    raise ValueError(
                        f"{where}: {key}.{field} must be a number")
    for key in ("breach_count", "threshold_us", "events_parsed"):
        value = snapshot.get(key)
        if value is not None and not _is_number(value):
            raise ValueError(f"{where}: {key} must be a number")
    per_thread = snapshot.get("per_thread_us")
    if per_thread is not None:
        if not isinstance(per_thread, dict) or any(
                not isinstance(v, dict) for v in per_thread.values()):
            raise ValueError(
                f"{where}: per_thread_us must map threads to objects")
    return snapshot


def _dispatch(snapshot):
    _validate_snapshot(snapshot)
    return snapshot.get("dispatch_us") or {}


def _breach_rate(snapshot):
    count = _dispatch(snapshot).get("count") or 0
    if not count:
        return None
    return (snapshot.get("breach_count") or 0) / count


def _delta(a_value, b_value):
    if a_value is None or b_value is None:
        return {"a": a_value, "b": b_value, "delta": None, "delta_pct": None}
    delta = b_value - a_value
    if a_value == 0:
        # A percentage change from zero is undefined. Report None and
        # let the verdict logic treat a move away from zero as material.
        delta_pct = None
    else:
        delta_pct = delta / abs(a_value) * 100.0
    return {"a": a_value, "b": b_value, "delta": delta, "delta_pct": delta_pct}


def compare_runs(a, b):
    """Compare baseline run a with candidate run b.

    Each argument is a snapshot dict or a path to a saved run. Lower
    latency and a lower breach rate are better. The verdict is
    regression when material moves are only worse, improvement when
    they are only better, and mixed when they go both ways or when no
    metric moved materially.
    """
    snap_a = _as_snapshot(a)
    snap_b = _as_snapshot(b)
    dispatch_a = _dispatch(snap_a)
    dispatch_b = _dispatch(snap_b)
    metrics = {}
    for key in ("p50_us", "p95_us", "p99_us", "max_us"):
        metrics[key] = _delta(dispatch_a.get(key), dispatch_b.get(key))
    metrics["breach_rate"] = _delta(_breach_rate(snap_a), _breach_rate(snap_b))

    improved = []
    regressed = []
    reasons = []
    for key, item in metrics.items():
        if item["delta"] is None:
            reasons.append(f"{key} could not be compared because a value is missing.")
            continue
        if item["a"] == 0:
            material = item["delta"] != 0
        else:
            material = abs(item["delta"]) > _MATERIAL_FRACTION * abs(item["a"])
        if not material:
            continue
        pct_text = (
            f"{item['delta_pct']:+.1f} percent"
            if item["delta_pct"] is not None
            else "from a zero baseline"
        )
        if item["delta"] > 0:
            regressed.append(key)
            reasons.append(f"{key} rose {pct_text}, from {item['a']} to {item['b']}.")
        else:
            improved.append(key)
            reasons.append(f"{key} fell {pct_text}, from {item['a']} to {item['b']}.")

    if regressed and not improved:
        verdict = "regression"
    elif improved and not regressed:
        verdict = "improvement"
    else:
        verdict = "mixed"
        if not improved and not regressed:
            reasons.append(
                "No compared metric moved by more than "
                f"{_MATERIAL_FRACTION * 100:.0f} percent, so there is "
                "no material change to call."
            )
    if snap_a.get("threshold_us") != snap_b.get("threshold_us"):
        reasons.append(
            "Breach thresholds differ between the runs, so the breach "
            "rate comparison is not like for like."
        )
    return {
        "verdict": verdict,
        "deltas": metrics,
        "improved": improved,
        "regressed": regressed,
        "reasons": reasons,
        "note": (
            "Comparison covers the bounded capture window of each run. "
            "It is not live streaming data."
        ),
    }


def export_csv(snapshot):
    """CSV text with one row for dispatch, one for mutex waits, and
    one row per thread."""
    output = io.StringIO()
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow([
        "scope", "pid", "tid", "count", "min_us", "p50_us", "p95_us",
        "p99_us", "max_us", "mean_us", "breach_count", "threshold_us",
    ])

    def row(scope, pid, tid, stats, breach_count=""):
        stats = stats or {}
        writer.writerow([
            scope, pid, tid,
            stats.get("count", ""),
            _cell(stats.get("min_us")),
            _cell(stats.get("p50_us")),
            _cell(stats.get("p95_us")),
            _cell(stats.get("p99_us")),
            _cell(stats.get("max_us")),
            _cell(stats.get("mean_us")),
            breach_count,
            _cell(snapshot.get("threshold_us")),
        ])

    row("dispatch", "", "", _dispatch(snapshot),
        breach_count=snapshot.get("breach_count", ""))
    row("mutex_wait", "", "", snapshot.get("mutex_wait_us"))
    per_thread = snapshot.get("per_thread_us") or {}
    for key in sorted(per_thread, key=_thread_sort_key):
        pid, _, tid = key.partition(":")
        row("thread", pid, tid, per_thread[key])
    return output.getvalue()


def _cell(value):
    return "" if value is None else value


def _thread_sort_key(key):
    pid, _, tid = str(key).partition(":")
    try:
        return (0, int(pid), int(tid))
    except ValueError:
        return (1, str(key), 0)


def _fmt(value, suffix=" us"):
    if value is None:
        return "unknown"
    if isinstance(value, float):
        return f"{value:.2f}{suffix}"
    return f"{value}{suffix}"


def _diagnosis(snapshot):
    diagnosis = snapshot.get("diagnosis")
    if isinstance(diagnosis, dict) and diagnosis:
        return diagnosis
    breaches = snapshot.get("breaches")
    return diagnose_breaches(
        breaches if isinstance(breaches, list) else [])


def export_markdown(snapshot):
    """Markdown report for one snapshot, using lists rather than
    tables so the text stays plain and portable."""
    dispatch = _dispatch(snapshot)
    mutex = snapshot.get("mutex_wait_us") or {}
    diagnosis = _diagnosis(snapshot)
    summary = diagnosis.get("summary") or {}
    counts = summary.get("counts_by_cause") or {}
    lines = [
        "# Live Trace Tap report",
        "",
        "Bounded capture analysis. This report describes the captured "
        "trace window only. It is not live streaming, and a breach is "
        "a diagnostic signal, not proof of a missed deadline.",
        "",
        "## Capture",
        "",
        f"* Events parsed: {snapshot.get('events_parsed', 'unknown')}",
        f"* Lines unparsed: {snapshot.get('lines_unparsed', 'unknown')}",
        f"* CPUs in header: {snapshot.get('cpu_count', 'unknown')}",
        f"* Breach threshold: {_fmt(snapshot.get('threshold_us'))}",
        f"* Breaches: {snapshot.get('breach_count', 0)}",
        "",
        "## Dispatch latency",
        "",
        f"* Count: {dispatch.get('count', 0)}",
        f"* Min: {_fmt(dispatch.get('min_us'))}",
        f"* p50: {_fmt(dispatch.get('p50_us'))}",
        f"* p95: {_fmt(dispatch.get('p95_us'))}",
        f"* p99: {_fmt(dispatch.get('p99_us'))}",
        f"* Max: {_fmt(dispatch.get('max_us'))}",
        f"* Mean: {_fmt(dispatch.get('mean_us'))}",
        "",
        "## Mutex waits",
        "",
        f"* Count: {mutex.get('count', 0)}",
        f"* p95: {_fmt(mutex.get('p95_us'))}",
        f"* Max: {_fmt(mutex.get('max_us'))}",
        "",
        "## Diagnosis",
        "",
        f"* Total breaches classified: {summary.get('total_breaches', 0)}",
        f"* Anomalous breaches: {summary.get('anomalous_count', 0)}",
    ]
    for cause in sorted(counts):
        lines.append(f"* {cause}: {counts[cause]}")
    lines.extend(["", "### Largest breaches", ""])
    top = diagnosis.get("top_breaches") or []
    if not top:
        lines.append("* None recorded in this capture.")
    for breach in top:
        lines.append(
            f"* Thread {breach.get('pid')}:{breach.get('tid')} waited "
            f"{_fmt(breach.get('latency_us'))}. Cause: "
            f"{breach.get('cause', 'unexplained')} with confidence "
            f"{breach.get('confidence', 'unknown')}. "
            f"Anomalous: {bool(breach.get('anomalous'))} "
            f"(robust z {breach.get('robust_z', 'unknown')})."
        )
        if breach.get("evidence"):
            lines.append(f"  Evidence: {breach['evidence']}")
        if breach.get("recommended_action"):
            lines.append(f"  Action: {breach['recommended_action']}")
        occupants = breach.get("occupants") or []
        if occupants:
            described = ", ".join(
                f"{item.get('pid')}:{item.get('tid')} on CPU "
                f"{item.get('cpu')} for "
                f"{(item.get('share') or 0) * 100:.0f} percent of the window"
                for item in occupants
            )
            lines.append(f"  Occupants: {described}.")
    budget = snapshot.get("budget_simulation")
    if budget:
        lines.extend([
            "",
            "## Budget simulation",
            "",
            f"* Budget: {_fmt(budget.get('budget_us'))}",
            f"* Execution allowance: {_fmt(budget.get('exec_us'))}",
            f"* Allowed dispatch latency: "
            f"{_fmt(budget.get('allowed_dispatch_us'))}",
            f"* Miss rate: {budget.get('estimated_miss_rate')} "
            f"({budget.get('miss_rate_method')})",
        ])
        for name, item in (budget.get("percentiles") or {}).items():
            lines.append(
                f"* Slack at {name}: {_fmt(item.get('slack_us'))}"
            )
    alerts = snapshot.get("alerts")
    if alerts:
        lines.extend(["", "## Alerts fired", ""])
        for alert in alerts:
            lines.append(f"* {alert.get('message')}")
    lines.append("")
    return "\n".join(lines)


def _metric_value(snapshot, metric):
    dispatch = _dispatch(snapshot)
    if metric == "breach_rate":
        return _breach_rate(snapshot)
    if metric in dispatch:
        return dispatch[metric]
    aliases = {
        "p50": "p50_us",
        "p95": "p95_us",
        "p99": "p99_us",
        "max": "max_us",
        "min": "min_us",
        "mean": "mean_us",
    }
    if metric in aliases:
        return dispatch.get(aliases[metric])
    if metric.startswith("mutex_"):
        mutex = snapshot.get("mutex_wait_us") or {}
        return mutex.get(metric[len("mutex_"):])
    value = snapshot.get(metric)
    if _is_number(value):
        return value
    return None


def evaluate_alerts(snapshot, rules):
    """Return the alerts that fire for rules such as
    {"metric": "p99_us", "op": ">", "value": 500}.

    Metrics resolve against dispatch latency first, then breach_rate,
    mutex values with a mutex prefix, and numeric snapshot fields. A
    rule whose metric has no value does not fire.
    """
    fired = []
    for rule in rules or []:
        if not isinstance(rule, dict) or not all(
                key in rule for key in ("metric", "op", "value")):
            raise ValueError(
                "alert rule must be an object with metric, op, "
                f"and value, got {rule!r}")
        metric = rule["metric"]
        op = rule["op"]
        value = rule["value"]
        if not isinstance(metric, str) or not metric:
            raise ValueError(f"alert metric must be a name, got {metric!r}")
        if op not in _OPS:
            raise ValueError(f"unsupported alert operator: {op}")
        if not _is_number(value):
            raise ValueError(
                f"alert value must be a finite number, got {value!r}")
        actual = _metric_value(snapshot, metric)
        if actual is None:
            continue
        if _OPS[op](actual, value):
            fired.append({
                "metric": metric,
                "op": op,
                "value": value,
                "actual": actual,
                "message": f"{metric} is {actual}, which is {op} {value}.",
            })
    return fired


def _interpolated_miss_rate(dispatch, allowed_us):
    points = []
    if dispatch.get("min_us") is not None:
        points.append((float(dispatch["min_us"]), 0.0))
    for key, pct in (("p50_us", 50.0), ("p95_us", 95.0),
                     ("p99_us", 99.0), ("max_us", 100.0)):
        if dispatch.get(key) is not None:
            points.append((float(dispatch[key]), pct))
    if not points:
        return None
    # Keep the highest percentile for any repeated latency value, then
    # walk the segments in latency order.
    best = {}
    for latency, pct in points:
        best[latency] = max(pct, best.get(latency, 0.0))
    ordered = sorted(best.items())
    if allowed_us >= ordered[-1][0]:
        return 0.0
    if allowed_us < ordered[0][0]:
        return 1.0
    for (low_latency, low_pct), (high_latency, high_pct) in zip(
            ordered, ordered[1:]):
        if low_latency <= allowed_us <= high_latency:
            if high_latency == low_latency:
                cdf = high_pct
            else:
                fraction = (allowed_us - low_latency) / (
                    high_latency - low_latency)
                cdf = low_pct + fraction * (high_pct - low_pct)
            return 1.0 - cdf / 100.0
    return 0.0


def budget_simulation(snapshot, budget_us, exec_us=0.0):
    """Slack and miss rate for a period budget.

    The thread must be dispatched and then run for exec_us inside
    budget_us, so allowed dispatch latency is budget minus execution.
    Slack at each percentile is allowed latency minus that percentile.
    The miss rate is exact, from breach_count over count, only when
    the allowed dispatch latency equals the breach threshold the
    snapshot was recorded with. That includes the plain case where
    budget equals threshold and execution is zero. Every other case
    interpolates between the recorded percentiles and is labelled as
    an estimate.
    """
    try:
        budget_us = float(budget_us)
        exec_us = float(exec_us)
    except (TypeError, ValueError) as error:
        raise ValueError(
            "budget and execution time must be numbers") from error
    if not math.isfinite(budget_us) or budget_us <= 0:
        raise ValueError(
            f"budget must be a finite number above 0, got {budget_us!r}")
    if not math.isfinite(exec_us) or exec_us < 0:
        raise ValueError(
            "execution time must be a finite number of at least 0, "
            f"got {exec_us!r}")
    allowed = budget_us - exec_us
    dispatch = _dispatch(snapshot)
    percentiles = {}
    slack = {}
    for name, key in (("p50", "p50_us"), ("p95", "p95_us"),
                      ("p99", "p99_us"), ("max", "max_us")):
        latency = dispatch.get(key)
        slack_us = None if latency is None else allowed - latency
        percentiles[name] = {
            "latency_us": latency,
            "slack_us": slack_us,
            "within_budget": None if slack_us is None else slack_us >= 0,
        }
        slack[name] = slack_us
    threshold = snapshot.get("threshold_us")
    count = dispatch.get("count") or 0
    if count and threshold is not None and allowed == float(threshold):
        miss_rate = (snapshot.get("breach_count") or 0) / count
        method = "exact_breach_rate"
        is_estimate = False
        note = (
            "Allowed dispatch latency equals the recorded breach "
            "threshold, so the miss rate is the exact breach rate "
            "for this capture."
        )
    elif count:
        miss_rate = _interpolated_miss_rate(dispatch, allowed)
        method = "percentile_interpolation_estimate"
        is_estimate = True
        note = (
            "Miss rate is an estimate from linear interpolation "
            "between recorded percentiles. It is not an exact count "
            "for this budget."
        )
    else:
        miss_rate = None
        method = "no_samples"
        is_estimate = True
        note = "No dispatch samples were recorded, so no miss rate can be estimated."
    return {
        "budget_us": budget_us,
        "exec_us": exec_us,
        "allowed_dispatch_us": allowed,
        "threshold_us": threshold,
        "percentiles": percentiles,
        "slack_us": slack,
        "estimated_miss_rate": miss_rate,
        "miss_rate_method": method,
        "miss_rate_is_estimate": is_estimate,
        "note": note,
    }
