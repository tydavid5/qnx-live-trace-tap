"""Cause classification for dispatch latency breaches.

Input breaches are dicts as recorded by the parser. Each breach may
carry context gathered over its ready window: the threads that occupied
a CPU while it waited, the mutex wait that immediately preceded it
becoming ready, and the share of total CPU capacity that was busy.

Classification is a heuristic over that bounded capture context. It is
not proof of a root cause, and it is not live streaming analysis. A
preceding mutex wait, for example, suggests contention but does not
identify the holder or prove priority inversion.
"""

import heapq
import math

CAUSES = (
    "mutex_contention",
    "cpu_saturation",
    "single_occupant",
    "unexplained",
)

_ACTIONS = {
    "mutex_contention": (
        "Find the mutex holder during the wait and check hold time, "
        "lock ordering, and priority inheritance settings."
    ),
    "cpu_saturation": (
        "Reduce runnable load, spread work across CPUs, or raise the "
        "priority of the waiting thread after checking for starvation."
    ),
    "single_occupant": (
        "Inspect the dominant occupant for a long nonpreemptible "
        "section, a busy loop, or a priority that is too high."
    ),
    "unexplained": (
        "Capture a longer trace with more context around this window "
        "before changing priorities or locking."
    ),
}

# Robust z score at or above this value flags a breach as anomalous
# relative to the global dispatch latency distribution.
ANOMALY_Z_THRESHOLD = 3.5


def _median(values):
    ordered = sorted(values)
    count = len(ordered)
    if count == 0:
        return None
    mid = count // 2
    if count % 2:
        return float(ordered[mid])
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def _mad(values, median):
    if not values or median is None:
        return None
    return _median([abs(value - median) for value in values])


def _robust_z(value, median, mad):
    if median is None or mad is None:
        return None
    if mad == 0:
        if value == median:
            return 0.0
        # A zero MAD means at least half the samples sit exactly on the
        # median. Any deviation is extreme relative to that spread, so
        # report a capped score rather than an infinite one, which
        # would not survive JSON encoding.
        return 999.0 if value > median else -999.0
    return 0.6745 * (value - median) / mad


def _num(value, default=None):
    """Float value or default; corrupt fields never crash diagnosis."""
    if isinstance(value, bool):
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def _fmt(value):
    if value is None:
        return "unknown"
    return f"{value:.1f}"


def classify_breach(breach):
    """Classify one breach dict.

    Returns a dict with cause, confidence in the range 0 to 1, one
    evidence sentence, and a recommended action. The breach dict itself
    is not modified.
    """
    if not isinstance(breach, dict):
        breach = {}
    latency = _num(breach.get("latency_us"), 0.0)
    mutex_wait = _num(breach.get("preceding_mutex_wait_us"))
    raw_occupants = breach.get("occupants")
    occupants = ([item for item in raw_occupants
                  if isinstance(item, dict)]
                 if isinstance(raw_occupants, list) else [])
    busy_share = _num(breach.get("cpu_busy_share"))
    cpu_count = breach.get("cpu_count")
    occupant_count = _num(breach.get("occupant_count"),
                          len(occupants))

    top = occupants[0] if occupants else None
    top_share = _num(top.get("share"), 0.0) if top else 0.0
    second_share = (
        _num(occupants[1].get("share"), 0.0)
        if len(occupants) > 1 else 0.0
    )

    # A long mutex wait immediately before the ready window is the most
    # specific signal available, so it wins over occupancy patterns.
    if mutex_wait is not None and latency > 0 and mutex_wait >= 0.5 * latency:
        ratio = min(1.0, mutex_wait / latency)
        confidence = 0.55 + 0.4 * ratio
        evidence = (
            f"The thread waited {_fmt(mutex_wait)} us on a mutex "
            f"immediately before a {_fmt(latency)} us ready window, "
            "which suggests mutex contention ahead of dispatch."
        )
        cause = "mutex_contention"
    elif top is not None and top_share >= 0.7 and (
        cpu_count == 1 or occupant_count <= 1 or second_share < 0.3
    ):
        confidence = 0.55 + 0.4 * min(1.0, top_share)
        evidence = (
            f"Thread {top.get('pid')}:{top.get('tid')} occupied a CPU "
            f"for {top_share * 100:.0f} percent of the "
            f"{_fmt(latency)} us ready window."
        )
        cause = "single_occupant"
    elif (
        busy_share is not None
        and busy_share >= 0.85
        and occupant_count >= 2
    ):
        confidence = 0.5 + 0.45 * min(1.0, busy_share)
        evidence = (
            f"CPUs were busy for {busy_share * 100:.0f} percent of "
            f"total capacity across {occupant_count} occupants during "
            f"the {_fmt(latency)} us ready window."
        )
        cause = "cpu_saturation"
    elif top is not None and top_share >= 0.6:
        confidence = 0.5 + 0.4 * min(1.0, top_share)
        evidence = (
            f"Thread {top.get('pid')}:{top.get('tid')} occupied a CPU "
            f"for {top_share * 100:.0f} percent of the "
            f"{_fmt(latency)} us ready window."
        )
        cause = "single_occupant"
    else:
        confidence = 0.3
        if top is None:
            evidence = (
                f"No CPU occupant overlapped the {_fmt(latency)} us "
                "ready window in the retained capture context."
            )
        else:
            evidence = (
                f"The largest occupant covered only "
                f"{top_share * 100:.0f} percent of the "
                f"{_fmt(latency)} us ready window and no long preceding "
                "mutex wait was recorded."
            )
        cause = "unexplained"

    return {
        "cause": cause,
        "confidence": round(min(0.95, confidence), 3),
        "evidence": evidence,
        "recommended_action": _ACTIONS[cause],
    }


def diagnose_breaches(breaches, dispatch_samples=None, top_limit=10):
    """Classify every breach and summarise the result.

    dispatch_samples, when given, is the global list of dispatch
    latencies in microseconds and is the basis for the robust median
    and MAD anomaly score. Without it, breach latencies alone are the
    basis and the summary says so. Only the largest top_limit breaches
    are returned in full, so a snapshot stays bounded no matter how
    many breaches the capture contained. Summary counts still cover
    every breach passed in.
    """
    breaches = [b if isinstance(b, dict) else {}
                for b in (breaches or [])]
    if dispatch_samples:
        basis = "dispatch_samples"
        basis_values = [value for value in
                        (_num(item) for item in dispatch_samples)
                        if value is not None]
    else:
        basis = "breach_latencies"
        basis_values = [_num(b.get("latency_us"), 0.0) for b in breaches]
    median = _median(basis_values)
    mad = _mad(basis_values, median)

    counts = {cause: 0 for cause in CAUSES}
    anomalous_count = 0
    classified = []
    for breach in breaches:
        result = classify_breach(breach)
        counts[result["cause"]] += 1
        latency = _num(breach.get("latency_us"), 0.0)
        z_score = _robust_z(latency, median, mad)
        anomalous = bool(
            z_score is not None
            and math.isfinite(z_score)
            and abs(z_score) >= ANOMALY_Z_THRESHOLD
        )
        if anomalous:
            anomalous_count += 1
        entry = dict(breach)
        entry.update(result)
        entry["robust_z"] = (
            round(z_score, 3) if z_score is not None else None
        )
        entry["anomalous"] = anomalous
        classified.append(entry)

    top = heapq.nlargest(
        max(0, top_limit),
        classified,
        key=lambda entry: _num(entry.get("latency_us"), 0.0),
    )
    return {
        "summary": {
            "total_breaches": len(breaches),
            "counts_by_cause": counts,
            "anomalous_count": anomalous_count,
            "anomaly_basis": basis,
            "median_us": median,
            "mad_us": mad,
            "anomaly_z_threshold": ANOMALY_Z_THRESHOLD,
        },
        "top_breaches": top,
        "note": (
            "Diagnosis uses bounded capture context from the retained "
            "trace window. It is not live streaming and a classified "
            "cause is a lead to verify, not proof."
        ),
    }
