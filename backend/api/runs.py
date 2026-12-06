"""
Run management on top of the History: compare two runs, export the history as CSV,
preview and profile a run's dataset, and delete a run with its artifacts.
"""
import csv
import io
import json
import logging
import os
from collections import Counter
from typing import Optional

import pandas as pd
from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import Response
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.api.pipeline import (
    PROJECT_ROOT, _require_batch_access, _stage_output, get_pipeline_state_path, list_runs, read_pipeline_state
)
from backend.database.models import STAGING_TABLES, GeneratedReport, PipelineLog, RawUpload
from backend.database.mysql import get_db
from backend.utils.account_utils import get_user_path, is_path_accessible
from backend.utils.file_utils import read_dataset

router = APIRouter(prefix="/history", tags=["Run Management"])
logger = logging.getLogger("etl_runs_api")

# Metrics shown side by side when comparing two runs: (key, label, higher is better)
COMPARE_METRICS = [
    ("rows", "Input rows", None),
    ("columns", "Columns", None),
    ("rows_loaded", "Rows loaded", True),
    ("rows_rejected", "Rows rejected", False),
    ("rows_repaired", "Rows repaired by the ML model", None),
    ("quality_before", "Quality before (%)", True),
    ("quality_after", "Quality after (%)", True),
    ("execution_time", "Runtime (s)", False),
]
EXPORT_COLUMNS = [
    "batch_id", "filename", "source", "status", "uploaded_at", "started_at", "ended_at", "execution_time",
    "rows", "columns", "rows_loaded", "rows_rejected", "rows_repaired", "cells_repaired", "quality_before", "quality_after", "format_selected",
]
PROFILE_SAMPLE_ROWS = 5000
REJECTED_SAMPLE_ROWS = 200


def _dataset_path(run: dict) -> Optional[str]:
    """The cleaned dataset of a run, or its raw upload when cleaning has not produced one."""
    for path in (run.get("clean_file"), run.get("raw_file")):
        if path and os.path.isfile(path):
            return path
    return None


def _get_run(db: Session, batch_id: str, email: Optional[str]) -> dict:
    _require_batch_access(db, batch_id, email)
    owner = db.query(RawUpload.uploaded_by).filter(RawUpload.batch_id == batch_id).scalar()
    runs = list_runs(db, owner, batch_ids=[batch_id])
    if not runs:
        raise HTTPException(status_code=404, detail=f"Batch not found: {batch_id}")
    return runs[0]


def _column_profile(df: pd.DataFrame) -> list:
    profile = []
    for col in df.columns:
        series = df[col]
        non_null = int(series.notna().sum())
        entry = {
            "name": str(col),
            "dtype": str(series.dtype),
            "non_null": non_null,
            "null_pct": round(100 * (1 - non_null / len(df)), 1) if len(df) else 0.0,
            "unique": int(series.nunique(dropna=True)),
        }
        if pd.api.types.is_numeric_dtype(series) and non_null:
            entry.update(min=float(series.min()), max=float(series.max()), mean=round(float(series.mean()), 4))
        elif non_null:
            top = series.astype(str).value_counts().head(1)
            entry["top"] = {"value": top.index[0], "count": int(top.iloc[0])}
        profile.append(entry)
    return profile


def _load_report(db: Session, batch_id: str) -> dict:
    """The JSON report written by the report agent for this batch, or {} when the run never reached it."""
    candidates = [r.json_path for r in db.query(GeneratedReport).filter(GeneratedReport.batch_id == batch_id)
                  .order_by(GeneratedReport.created_at.desc()).all()]
    candidates.append(_stage_output(read_pipeline_state(f"pipe_{batch_id}"), "report").get("json_path"))
    for path in candidates:
        if path and os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except (OSError, json.JSONDecodeError) as e:
                logger.warning(f"Unreadable report {path}: {e}")
    return {}


def _rejection_reasons(rejected: list) -> list:
    """Individual reasons ("a; b") counted across rejected rows, most frequent first."""
    counts = Counter(part.strip() for r in rejected for part in str(r.get("reason") or "Unknown").split(";") if part.strip())
    return [{"reason": reason, "rows": n} for reason, n in counts.most_common()]


@router.get("/{batch_id}/details")
def run_details(batch_id: str, db: Session = Depends(get_db), x_user_email: Optional[str] = Header(None)):
    """Everything a run recorded: summary, quality, missing values, applied changes, rejected rows, root causes."""
    run = _get_run(db, batch_id, x_user_email)
    report = _load_report(db, batch_id)
    metadata = report.get("metadata") or {}
    validation = report.get("validation_results") or {}
    rejected = validation.get("rejected_records") or []
    state = read_pipeline_state(f"pipe_{batch_id}")
    return {
        "run": run,
        "contracts": state.get("contracts"),
        "observability": state.get("observability"),
        "has_report": bool(report),
        "summary": report.get("business_summary"),
        "quality_score": report.get("quality_score", run.get("quality_after")),
        "dataset_type": validation.get("dataset_type"),
        "duplicate_rows": report.get("duplicate_rows", metadata.get("duplicate_rows")),
        "missing_values": report.get("missing_values") or metadata.get("missing_values") or {},
        "column_types": report.get("column_types") or metadata.get("column_types") or {},
        "transformations": report.get("transformation_history") or [],
        "storage": {
            "format": report.get("format_selected") or run.get("format_selected"),
            "reason": report.get("storage_reason"),
            "staging_status": validation.get("staging_status"),
            "production_status": validation.get("production_status"),
        },
        "rejected": {
            "count": validation.get("rows_rejected", run.get("rows_rejected")) or 0,
            "reasons": _rejection_reasons(rejected),
            "sample": rejected[:REJECTED_SAMPLE_ROWS],
        },
        "repairs": _repair_overview(db, batch_id, state),
        "cdc": validation.get("cdc"),
        "root_causes": report.get("root_cause_report") or [],
        "insights": report.get("business_insights") or [],
        "recommendations": report.get("recommendations") or [],
        "observations": _observations(batch_id),
    }


def _repair_overview(db: Session, batch_id: str, state: dict) -> dict:
    """The ML repair step of a run: its summary plus how many repairs are still active, undone or need review."""
    from backend.database.models import RepairLog
    summary = state.get("ml_repair") or {}
    counts = {"total": 0, "active": 0, "undone": 0, "needs_review": 0}
    try:
        # counted in the database: a large run has one repair_log row per changed cell
        from sqlalchemy import func
        grouped = (db.query(RepairLog.undone, RepairLog.needs_review, func.count())
                   .filter(RepairLog.batch_id == batch_id)
                   .group_by(RepairLog.undone, RepairLog.needs_review).all())
        for undone, review, n in grouped:
            counts["total"] += n
            counts["undone" if undone else "active"] += n
            counts["needs_review"] += n if (bool(review) and not undone) else 0
    except Exception as e:
        logger.warning(f"Could not count the repairs of {batch_id}: {e}")
    return {"summary": {k: v for k, v in summary.items() if k != "owner"}, "counts": counts}


# Review Agent findings about what arrived, shown with the run whatever their severity
OBSERVED_CATEGORIES = ("Sensitive data", "Schema drift", "Volume")


def _observations(batch_id: str) -> list:
    issues = (read_pipeline_state(f"pipe_{batch_id}").get("review") or {}).get("issues") or []
    return [{k: i.get(k) for k in ("severity", "category", "column", "title", "problem", "action")}
            for i in issues if i.get("category") in OBSERVED_CATEGORIES]


@router.get("/{batch_id}/rejected.csv")
def export_rejected_rows(batch_id: str, db: Session = Depends(get_db), x_user_email: Optional[str] = Header(None)):
    """Every rejected row of a run with its row number and rejection reason."""
    run = _get_run(db, batch_id, x_user_email)
    rejected = (_load_report(db, batch_id).get("validation_results") or {}).get("rejected_records") or []
    fields = list(dict.fromkeys(k for r in rejected for k in (r.get("record") or {})))
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["row_number", "rejection_reason", *fields])
    for r in rejected:
        record = r.get("record") or {}
        writer.writerow([r.get("row_number"), r.get("reason"), *[record.get(f) for f in fields]])
    stem = os.path.splitext(run.get("filename") or batch_id)[0]
    return Response(buffer.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{stem}_rejected_rows.csv"'})


@router.get("/compare")
def compare_runs(a: str, b: str, db: Session = Depends(get_db), x_user_email: Optional[str] = Header(None)):
    """Side-by-side metrics of two runs plus the columns that differ between their datasets."""
    if a == b:
        raise HTTPException(status_code=400, detail="Pick two different runs to compare.")
    run_a, run_b = _get_run(db, a, x_user_email), _get_run(db, b, x_user_email)

    metrics = []
    for key, label, higher_is_better in COMPARE_METRICS:
        va, vb = run_a.get(key), run_b.get(key)
        delta = round(vb - va, 4) if isinstance(va, (int, float)) and isinstance(vb, (int, float)) else None
        better = None
        if delta and higher_is_better is not None:
            better = "b" if (delta > 0) == higher_is_better else "a"
        metrics.append({"key": key, "label": label, "a": va, "b": vb, "delta": delta, "better": better})

    def columns_of(run):
        path = _dataset_path(run)
        try:
            return [str(c) for c in read_dataset(path, nrows=1).columns] if path else []
        except Exception as e:
            logger.warning(f"Could not read columns of {path}: {e}")
            return []

    cols_a, cols_b = columns_of(run_a), columns_of(run_b)
    summary = lambda r: {k: r.get(k) for k in ("batch_id", "filename", "status", "started_at")}
    return {
        "a": summary(run_a),
        "b": summary(run_b),
        "metrics": metrics,
        "schema": {
            "shared": [c for c in cols_a if c in cols_b],
            "only_in_a": [c for c in cols_a if c not in cols_b],
            "only_in_b": [c for c in cols_b if c not in cols_a],
        },
    }


@router.get("/export")
def export_history(db: Session = Depends(get_db), x_user_email: Optional[str] = Header(None)):
    """The caller's run history as a CSV file."""
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=EXPORT_COLUMNS, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(list_runs(db, x_user_email, limit=1000))
    return Response(
        buffer.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="pipeline_run_history.csv"'},
    )


@router.get("/{batch_id}/preview")
def preview_run_dataset(batch_id: str, rows: int = Query(50, ge=1, le=500), db: Session = Depends(get_db),
                        x_user_email: Optional[str] = Header(None)):
    """First rows of a run's dataset plus a per-column profile (types, nulls, distinct values, ranges)."""
    run = _get_run(db, batch_id, x_user_email)
    path = _dataset_path(run)
    if not path:
        raise HTTPException(status_code=404, detail="This run has no dataset file on disk.")
    try:
        df = read_dataset(path, nrows=PROFILE_SAMPLE_ROWS)
    except Exception as e:
        raise HTTPException(status_code=422, detail=f"Could not read the dataset: {e}")
    return {
        "batch_id": batch_id,
        "filename": run.get("filename"),
        "source": "cleaned" if path == run.get("clean_file") else "raw",
        "total_rows": run.get("rows") or len(df),
        "profiled_rows": len(df),
        "columns": _column_profile(df),
        # to_json turns NaN/NaT/numpy values into plain JSON
        "rows": json.loads(df.head(rows).to_json(orient="records", date_format="iso", default_handler=str)),
    }


@router.delete("/{batch_id}")
def delete_run(batch_id: str, db: Session = Depends(get_db), x_user_email: Optional[str] = Header(None)):
    """
    Deletes a run: its database records, staging rows, state and log files and generated reports.
    Output files are named after the uploaded file, so the raw upload, cleaned dataset and process log
    are only removed when no other run of the same file remains. Production rows are kept because
    they are upserted by business key and may be shared with other runs.
    """
    run = _get_run(db, batch_id, x_user_email)
    pipeline_id = f"pipe_{batch_id}"
    if db.query(PipelineLog.status).filter(PipelineLog.pipeline_id == pipeline_id).scalar() == "Running":
        raise HTTPException(status_code=409, detail="This run is still in progress. Wait for it to finish first.")

    owner = db.query(RawUpload.uploaded_by).filter(RawUpload.batch_id == batch_id).scalar()
    filename = run.get("filename")
    state_path = get_pipeline_state_path(pipeline_id)
    state = read_pipeline_state(pipeline_id) if os.path.isfile(state_path) else {}
    report_output = _stage_output(state, "report")
    files = [state_path, os.path.join(PROJECT_ROOT, "logs", f"{batch_id}.log")]
    files += [report_output.get(k) for k in ("pdf_path", "docx_path", "markdown_path", "json_path")]
    for report in db.query(GeneratedReport).filter(GeneratedReport.batch_id == batch_id).all():
        files += [report.pdf_path, report.docx_path, report.markdown_path, report.json_path, report.txt_path]

    if filename:
        # The copy of the upload kept before it was edited in Human Review
        files.append(get_user_path(owner, f"data/originals/{batch_id}_{filename}"))

    same_file_runs = db.query(RawUpload).filter(
        RawUpload.uploaded_by == owner, RawUpload.filename == filename, RawUpload.batch_id != batch_id
    ).count()
    if filename and not same_file_runs:
        files += [
            run.get("raw_file"), run.get("clean_file"),
            _stage_output(state, "storage").get("formatted_file_path"),
            os.path.join(PROJECT_ROOT, "logs", f"{filename}.log"),
        ]
        if owner:
            files.append(get_user_path(owner, f"logs/{filename}.log"))

    for table in ["agent_logs", "quality_reports", "root_cause_reports", "generated_reports", "review_items", *STAGING_TABLES, "raw_uploads"]:
        db.execute(text(f"DELETE FROM {table} WHERE batch_id = :b"), {"b": batch_id})
    db.execute(text("DELETE FROM pipeline_logs WHERE pipeline_id = :p"), {"p": pipeline_id})
    db.commit()

    removed = 0
    for path in {os.path.abspath(p) for p in files if p}:
        # Only the owner's workspace and the shared data folders are touched, whatever a stored path says
        if (is_path_accessible(path, owner) or is_path_accessible(path, None)) and os.path.isfile(path):
            try:
                os.remove(path)
                removed += 1
            except OSError as e:
                logger.warning(f"Could not remove {path}: {e}")
    logger.info(f"Deleted run {batch_id} ({filename}) and {removed} file(s)")
    return {"status": "Deleted", "batch_id": batch_id, "files_removed": removed}
