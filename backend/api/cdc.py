"""
Change data capture API: what a run inserted, updated or left unchanged, every dataset's tracked keys and
watermark, and a reset that makes the next load of a dataset a full load.
"""
import logging
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

from backend.api.pipeline import _require_batch_access, _stage_output, read_pipeline_state
from backend.database.models import CdcRow, CdcWatermark
from backend.database.mysql import get_db
from backend.utils import cdc

router = APIRouter(prefix="/cdc", tags=["Change Data Capture"])
logger = logging.getLogger("etl_cdc_api")


def run_cdc(db: Session, batch_id: str) -> Optional[dict]:
    """The CDC result a run's Storage Agent recorded (from its report, else its pipeline state)."""
    from backend.api.runs import _load_report
    found = (_load_report(db, batch_id).get("validation_results") or {}).get("cdc")
    if found is None:
        found = _stage_output(read_pipeline_state(f"pipe_{batch_id}"), "storage").get("cdc")
    return found


@router.get("/datasets")
def cdc_datasets(db: Session = Depends(get_db), x_user_email: Optional[str] = Header(None)):
    """Every dataset whose rows are tracked: number of keys, last change and the high watermark."""
    owner = x_user_email or ""
    rows = (db.query(CdcRow.dataset_key, func.count(CdcRow.id), func.max(CdcRow.updated_at))
            .filter(CdcRow.owner == owner).group_by(CdcRow.dataset_key).all())
    marks = {w.dataset_key: w for w in db.query(CdcWatermark).filter(CdcWatermark.owner == owner)}
    out = []
    for key, n, last in rows:
        w = marks.get(key)
        out.append({"dataset_key": key, "tracked_rows": int(n), "last_change": last.isoformat() if last else None,
                    "watermark": {"column": w.column_name, "value": w.value, "batch_id": w.batch_id} if w else None})
    out.sort(key=lambda d: d["last_change"] or "", reverse=True)
    return {"mode": cdc.mode(), "datasets": out}


@router.delete("/datasets/{dataset_key}")
def reset_dataset(dataset_key: str, db: Session = Depends(get_db), x_user_email: Optional[str] = Header(None)):
    """Forgets a dataset's fingerprints and watermark: its next delivery is loaded in full and counts as inserted."""
    n = cdc.forget(db, x_user_email, dataset_key)
    db.commit()
    if not n:
        raise HTTPException(status_code=404, detail=f"No tracked rows for dataset '{dataset_key}'")
    return {"dataset_key": dataset_key, "forgotten_rows": n}


@router.get("/runs/{batch_id}")
def cdc_for_run(batch_id: str, db: Session = Depends(get_db), x_user_email: Optional[str] = Header(None)):
    """Inserted / updated / unchanged rows of a run, with field-level before and after values of updated rows."""
    _require_batch_access(db, batch_id, x_user_email)
    result = run_cdc(db, batch_id)
    if result is None:
        raise HTTPException(status_code=404, detail="This run has no change-capture result (it loaded nothing, or ran before CDC existed).")
    return result
