"""
ML data-repair model API: train versions, list them with their metrics, roll back, and inspect, export
or undo the repairs the model made in a run.
"""
import csv
import io
import logging
import os
from typing import List, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from backend.api.pipeline import _require_batch_access, _stage_output, read_pipeline_state
from backend.database.models import RawUpload, RepairLog
from backend.database.mysql import get_db
from ml import registry
from ml import runtime as ml_runtime
from ml import train as trainer

router = APIRouter(tags=["ML Repair Model"])
logger = logging.getLogger("etl_ml_api")

MAX_ENTRIES = 5000


class TrainRequest(BaseModel):
    dataset_type: Optional[str] = None   # a model key ('sales', 'dataset__inventory.csv'); empty with all=true
    all: bool = False                    # retrain every model of the caller
    batch_id: Optional[str] = None       # train on the cleaned data of this run (its clean rows join the pool)


class RollbackRequest(BaseModel):
    version: int


class UndoRequest(BaseModel):
    ids: Optional[List[int]] = None      # none: undo every active repair of the run


def _model_entry(owner: Optional[str], key: str) -> dict:
    versions = registry.versions(owner, key)
    pool = registry.pool_meta(owner, key)
    active = registry.active_version(owner, key)
    current = next((v for v in versions if v["version"] == active), None)
    return {
        "dataset_type": key,
        "active_version": active,
        "accuracy": (current or {}).get("accuracy"),
        "trained_at": (current or {}).get("trained_at"),
        "rows_used": (current or {}).get("rows_used"),
        "pool_rows": pool.get("rows", 0),
        "new_rows_since_train": pool.get("new_rows_since_train", 0),
        "retrain_after_rows": ml_runtime.retrain_min_rows(),
        "drift": pool.get("drift"),
        "versions": [{k: v.get(k) for k in ("version", "trained_at", "rows_used", "accuracy", "metrics", "reason", "source",
                                             "note", "columns", "summary", "training_seconds")} for v in reversed(versions)],
    }


@router.get("/ml/models")
def list_models(x_user_email: Optional[str] = Header(None)):
    """Every repair model of the caller with its versions, metrics, training pool and drift flag."""
    models = [_model_entry(x_user_email, key) for key in registry.dataset_types(x_user_email)]
    models = [m for m in models if m["versions"]]
    return {
        "enabled": ml_runtime.enabled(),
        "min_confidence": ml_runtime.min_confidence(),
        "models": models,
    }


@router.get("/ml/models/{dataset_type}")
def get_model(dataset_type: str, x_user_email: Optional[str] = Header(None)):
    if dataset_type not in registry.dataset_types(x_user_email):
        raise HTTPException(status_code=404, detail=f"No repair model for '{dataset_type}'.")
    return _model_entry(x_user_email, dataset_type)


@router.post("/ml/models/{dataset_type}/rollback")
def rollback_model(dataset_type: str, req: RollbackRequest, x_user_email: Optional[str] = Header(None)):
    try:
        meta = registry.rollback(x_user_email, dataset_type, req.version)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {"dataset_type": dataset_type, "active_version": req.version, "accuracy": meta.get("accuracy")}


@router.post("/ml/train")
def train_models(req: TrainRequest, db: Session = Depends(get_db), x_user_email: Optional[str] = Header(None)):
    """Trains a new version for one dataset (from its pool or from a run's cleaned data) or for all of them."""
    results, errors = [], []
    if req.batch_id:
        _require_batch_access(db, req.batch_id, x_user_email)
        from backend.utils.file_utils import read_dataset
        state = read_pipeline_state(f"pipe_{req.batch_id}")
        clean = _stage_output(state, "transformation").get("clean_dataset_path")
        if not clean or not os.path.isfile(clean):
            raise HTTPException(status_code=409, detail="This run has no cleaned data to train on.")
        upload = db.query(RawUpload).filter(RawUpload.batch_id == req.batch_id).first()
        df = read_dataset(clean)
        table, key = ml_runtime.model_key(list(df.columns), upload.filename if upload else None)
        if req.dataset_type and req.dataset_type != key:
            raise HTTPException(status_code=400, detail=f"The run's data belongs to '{key}', not '{req.dataset_type}'.")
        pk, fks = ml_runtime.keys_for(table, list(df.columns))
        try:
            results.append(trainer.train(x_user_email, key, df, pk, fks, reason="manual (from a run)", source=upload.filename if upload else None))
        except trainer.TrainingError as e:
            raise HTTPException(status_code=409, detail=str(e))
    else:
        keys = registry.dataset_types(x_user_email) if req.all or not req.dataset_type else [req.dataset_type]
        if not keys:
            raise HTTPException(status_code=409, detail="No training data yet: run a file through the pipeline first.")
        for key in keys:
            try:
                results.append(trainer.train(x_user_email, key, reason="manual"))
            except trainer.TrainingError as e:
                errors.append({"dataset_type": key, "error": str(e)})
        if not results and errors:
            raise HTTPException(status_code=409, detail=errors[0]["error"])
    return {"trained": [{k: r.get(k) for k in ("dataset_type", "version", "rows_used", "accuracy", "metrics", "training_seconds", "note")}
                        for r in results], "errors": errors}


# ---------------------------------------------------------------- repairs of a run

def _entries(db: Session, batch_id: str, limit: Optional[int] = None) -> list:
    query = db.query(RepairLog).filter(RepairLog.batch_id == batch_id).order_by(RepairLog.row_number, RepairLog.id)
    if limit:
        query = query.limit(limit)
    return [ml_runtime.entry_dict(r) for r in query.all()]


@router.get("/repairs/{batch_id}.csv")
def export_repairs(batch_id: str, db: Session = Depends(get_db), x_user_email: Optional[str] = Header(None)):
    """Every repair of a run: row, column, original value, repaired value, method and confidence."""
    _require_batch_access(db, batch_id, x_user_email)
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    fields = ["id", "row", "row_key", "column", "original", "repaired", "method", "action", "confidence",
              "needs_review", "stage", "model_version", "undone", "undone_at", "undone_by"]
    writer.writerow(fields)
    for e in _entries(db, batch_id):
        writer.writerow([e.get(f) for f in fields])
    return Response(buffer.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{batch_id}_repairs.csv"'})


@router.get("/ml/drift/{batch_id}")
def get_drift(batch_id: str, recompute: bool = False, db: Session = Depends(get_db), x_user_email: Optional[str] = Header(None)):
    """
    Per-column drift (PSI, KS test, unseen categories) of a run against its model's training data, and the domain
    classifier that says which columns give the new rows away. recompute=true compares the run's cleaned data with
    the model's current training pool.
    """
    from ml import drift as ml_drift
    from backend.utils.file_utils import read_dataset
    _require_batch_access(db, batch_id, x_user_email)
    state = read_pipeline_state(f"pipe_{batch_id}")
    summary = state.get("ml_repair") or {}
    report = summary.get("drift_report")
    if recompute or report is None:
        key = summary.get("model_key")
        stage = ((state.get("stages") or {}).get("ml_repair") or {})
        path = (stage.get("input") or {}).get("clean_file_path")
        if not key or not path or not os.path.isfile(path):
            raise HTTPException(status_code=404, detail="This run has no repair model or cleaned file to compare.")
        owner = db.query(RawUpload.uploaded_by).filter(RawUpload.batch_id == batch_id).scalar()
        reference = registry.load_pool(owner, key)
        model, _ = registry.load(owner, key)
        # the pool already holds this run's clean rows, so they are taken out of the reference side
        report = ml_drift.report(reference, read_dataset(path), getattr(model, "profiles", None), overlap="reference")
        if report is None:
            raise HTTPException(status_code=422, detail="Not enough rows on one side to measure drift (20 needed).")
    return {"batch_id": batch_id, "model_key": summary.get("model_key"), "report": report}


@router.get("/repairs/{batch_id}")
def get_repairs(batch_id: str, limit: int = Query(MAX_ENTRIES, ge=1, le=MAX_ENTRIES), db: Session = Depends(get_db),
                x_user_email: Optional[str] = Header(None)):
    _require_batch_access(db, batch_id, x_user_email)
    entries = _entries(db, batch_id, limit)
    total = db.query(RepairLog).filter(RepairLog.batch_id == batch_id).count()
    summary = {k: v for k, v in (read_pipeline_state(f"pipe_{batch_id}").get("ml_repair") or {}).items() if k != "owner"}
    return {
        "batch_id": batch_id,
        "summary": summary,
        "min_confidence": ml_runtime.min_confidence(),
        "total": total,
        "active": sum(1 for e in entries if not e["undone"]),
        "undone": sum(1 for e in entries if e["undone"]),
        "needs_review": sum(1 for e in entries if e["needs_review"] and not e["undone"]),
        "entries": entries,
    }


@router.post("/repairs/{batch_id}/undo")
def undo_repairs(batch_id: str, req: UndoRequest, db: Session = Depends(get_db), x_user_email: Optional[str] = Header(None)):
    """Restores the original values of the given repairs (or all active ones) in the file, staging and production."""
    _require_batch_access(db, batch_id, x_user_email)
    try:
        return ml_runtime.undo(batch_id, req.ids, by=x_user_email)
    except Exception as e:
        logger.exception(f"Undo of repairs in {batch_id} failed: {e}")
        raise HTTPException(status_code=500, detail=f"Undo failed: {e}")
