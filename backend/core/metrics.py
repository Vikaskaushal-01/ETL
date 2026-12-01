"""
Prometheus metrics in the text exposition format (no client library needed).

HTTP metrics are counted in this process by the request middleware. Pipeline, data-quality, review, ML repair and
CDC metrics are read from the database when Prometheus scrapes, cached for METRICS_CACHE_SECONDS (default 15) so
frequent scrapes stay cheap. Set METRICS_TOKEN to require "Authorization: Bearer <token>" on /metrics.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from collections import defaultdict

logger = logging.getLogger("etl_metrics")

BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0)
_lock = threading.Lock()
_requests = defaultdict(int)  # (method, route, status) -> count
_latency = defaultdict(lambda: [0] * (len(BUCKETS) + 1))  # (method, route) -> bucket counts (+Inf last)
_latency_sum = defaultdict(float)
_in_flight = 0
_started = time.time()
_db_cache = {"at": 0.0, "lines": []}


def request_started() -> None:
    global _in_flight
    with _lock:
        _in_flight += 1


def request_finished(method: str, route: str, status: int, seconds: float) -> None:
    global _in_flight
    key = (method, route)
    with _lock:
        _in_flight -= 1
        _requests[(method, route, str(status))] += 1
        _latency_sum[key] += seconds
        counts = _latency[key]
        for i, b in enumerate(BUCKETS):
            if seconds <= b:
                counts[i] += 1
        counts[-1] += 1


def _esc(v) -> str:
    return str(v).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _labels(**kw) -> str:
    return "{" + ",".join(f'{k}="{_esc(v)}"' for k, v in kw.items()) + "}" if kw else ""


def _http_lines() -> list:
    from backend.core import ratelimit
    out = ["# HELP etl_http_requests_total HTTP requests handled, by route template and status.",
           "# TYPE etl_http_requests_total counter"]
    with _lock:
        requests = dict(_requests)
        latency = {k: list(v) for k, v in _latency.items()}
        sums = dict(_latency_sum)
        in_flight = _in_flight
    for (m, r, s), n in sorted(requests.items()):
        out.append(f"etl_http_requests_total{_labels(method=m, route=r, status=s)} {n}")
    out += ["# HELP etl_http_request_duration_seconds Time to handle a request.",
            "# TYPE etl_http_request_duration_seconds histogram"]
    for (m, r), counts in sorted(latency.items()):
        for b, n in zip(BUCKETS, counts):
            out.append(f"etl_http_request_duration_seconds_bucket{_labels(method=m, route=r, le=b)} {n}")
        out.append(f"etl_http_request_duration_seconds_bucket{_labels(method=m, route=r, le='+Inf')} {counts[-1]}")
        out.append(f"etl_http_request_duration_seconds_sum{_labels(method=m, route=r)} {sums.get((m, r), 0.0):.6f}")
        out.append(f"etl_http_request_duration_seconds_count{_labels(method=m, route=r)} {counts[-1]}")
    out += ["# HELP etl_http_requests_in_flight Requests being handled now.", "# TYPE etl_http_requests_in_flight gauge",
            f"etl_http_requests_in_flight {in_flight}",
            "# HELP etl_rate_limited_total Requests refused with 429 by the rate limiter.", "# TYPE etl_rate_limited_total counter",
            f"etl_rate_limited_total {ratelimit.limiter.rejected}",
            "# HELP etl_process_uptime_seconds Seconds since this process started.", "# TYPE etl_process_uptime_seconds gauge",
            f"etl_process_uptime_seconds {time.time() - _started:.0f}"]
    return out


def _gauge(out: list, name: str, help_text: str, kind: str = "gauge") -> None:
    out += [f"# HELP {name} {help_text}", f"# TYPE {name} {kind}"]


def _db_lines() -> list:
    from sqlalchemy import func, text
    from backend.database.models import CdcRow, PipelineLog, QualityReport, RepairLog, ReviewItem
    from backend.database.mysql import SessionLocal
    out = []
    db = SessionLocal()
    try:
        _gauge(out, "etl_pipeline_runs", "Pipeline runs recorded, by status.")
        for status, n in db.query(PipelineLog.status, func.count()).group_by(PipelineLog.status):
            out.append(f"etl_pipeline_runs{_labels(status=status or 'unknown')} {n}")
        _gauge(out, "etl_pipeline_run_seconds_avg", "Average runtime of finished runs.")
        avg = db.query(func.avg(PipelineLog.execution_time)).filter(PipelineLog.execution_time.isnot(None)).scalar()
        out.append(f"etl_pipeline_run_seconds_avg {float(avg or 0):.3f}")
        _gauge(out, "etl_data_quality_score_avg", "Average data-quality score of runs (0-100).")
        q = db.query(func.avg(QualityReport.quality_score)).scalar()
        out.append(f"etl_data_quality_score_avg {float(q or 0):.3f}")

        _gauge(out, "etl_rows", "Rows in the staging tables, by validation status.")
        totals = defaultdict(int)
        from backend.database.models import STAGING_TABLES
        for table in STAGING_TABLES:
            try:
                for status, n in db.execute(text(f"SELECT validation_status, COUNT(*) FROM {table} GROUP BY validation_status")):
                    totals[status or "unknown"] += int(n)
            except Exception:
                continue
        for status, n in sorted(totals.items()):
            out.append(f"etl_rows{_labels(status=status)} {n}")

        _gauge(out, "etl_review_items", "Human Review items, by status.")
        for status, n in db.query(ReviewItem.status, func.count()).group_by(ReviewItem.status):
            out.append(f"etl_review_items{_labels(status=status)} {n}")
        _gauge(out, "etl_ml_repairs", "Values changed by the ML repair model, by method and whether they were undone.")
        for method, undone, n in db.query(RepairLog.method, RepairLog.undone, func.count()).group_by(RepairLog.method, RepairLog.undone):
            out.append(f"etl_ml_repairs{_labels(method=method or 'unknown', undone=str(bool(undone)).lower())} {n}")
        _gauge(out, "etl_cdc_tracked_rows", "Row fingerprints kept for incremental loads, by dataset.")
        for key, n in db.query(CdcRow.dataset_key, func.count()).group_by(CdcRow.dataset_key):
            out.append(f"etl_cdc_tracked_rows{_labels(dataset=key)} {n}")
    finally:
        db.close()

    try:
        out += _model_lines()
    except Exception as e:
        logger.debug(f"Model metrics unavailable: {e}")
    return out


def _model_lines() -> list:
    """Accuracy and drift flag of every active repair model (from the model registry on disk)."""
    import json
    from ml import registry
    root = registry.models_root()
    out = []
    _gauge(out, "etl_ml_model_accuracy", "Held-out repair accuracy of the active model version (0-1).")
    drift_lines = []
    if os.path.isdir(root):
        for owner_dir in os.listdir(root):
            base = os.path.join(root, owner_dir)
            if not os.path.isdir(base):
                continue
            for dataset in os.listdir(base):
                d = os.path.join(base, dataset)
                if not os.path.isdir(d):
                    continue
                try:
                    with open(os.path.join(d, "active.json"), encoding="utf-8") as f:
                        active = json.load(f).get("active_version")
                    with open(os.path.join(d, f"v{active}.json"), encoding="utf-8") as f:
                        version = json.load(f)
                except (OSError, ValueError):
                    version = None
                if version and version.get("accuracy") is not None:
                    out.append(f"etl_ml_model_accuracy{_labels(dataset=dataset, version=active)} {float(version['accuracy']):.4f}")
                try:
                    with open(os.path.join(d, "pool.json"), encoding="utf-8") as f:
                        drift_lines.append(f"etl_ml_model_drift_flagged{_labels(dataset=dataset)} {int(bool(json.load(f).get('drift')))}")
                except (OSError, ValueError):
                    pass
    _gauge(out, "etl_ml_model_drift_flagged", "1 when a model is flagged for retraining because its data drifted.")
    return out + drift_lines


def render() -> str:
    ttl = float(os.getenv("METRICS_CACHE_SECONDS", "15"))
    now = time.time()
    if now - _db_cache["at"] > ttl:
        try:
            _db_cache["lines"] = _db_lines()
        except Exception as e:
            logger.warning(f"Database metrics unavailable: {e}")
            _db_cache["lines"] = []
        _db_cache["at"] = now
    return "\n".join(_http_lines() + _db_lines_cached()) + "\n"


def _db_lines_cached() -> list:
    return _db_cache["lines"]


def reset() -> None:
    """Clears the in-process counters (tests)."""
    global _in_flight
    with _lock:
        _requests.clear()
        _latency.clear()
        _latency_sum.clear()
        _in_flight = 0
    _db_cache["at"] = 0.0
