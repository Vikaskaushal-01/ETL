"""
Glue between the trained repair model and the platform: which model a file uses, the parent keys its
foreign keys may point to, the repair log in the database (with undo) and automatic retraining.
The repair decisions themselves are all made by DataRepairModel.
"""
from __future__ import annotations

import json
import logging
import os
import threading
from collections import Counter, defaultdict
from datetime import datetime
from typing import Optional

import pandas as pd
from sqlalchemy import text

from ml import registry
from ml import train as trainer

logger = logging.getLogger("ml_runtime")

PRIMARY_KEYS = {"customers": "customer_id", "orders": "order_id", "sales": "sale_id"}
FOREIGN_KEYS = {"orders": ["customer_id"], "sales": ["order_id"]}
PARENT_TABLES = {"customer_id": ("customers", "customer_id"), "order_id": ("orders", "order_id")}
COMPATIBLE_SCHEMA = 0.6


def enabled() -> bool:
    return os.getenv("ML_REPAIR_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")


def min_confidence() -> float:
    try:
        return float(os.getenv("ML_REPAIR_MIN_CONFIDENCE", "0.7"))
    except ValueError:
        return 0.7


def max_rows() -> int:
    return int(os.getenv("ML_REPAIR_MAX_ROWS", "200000"))


def retrain_min_rows() -> int:
    return int(os.getenv("ML_RETRAIN_MIN_ROWS", "500"))


def drift_threshold() -> float:
    return float(os.getenv("ML_DRIFT_THRESHOLD", "0.10"))


# ---------------------------------------------------------------- which model

def model_key(columns: list, filename: Optional[str]) -> tuple:
    """(target table type, model key). Typed tables share a model; other files get one per dataset name."""
    from agents.storage_agent.storage_agent import detect_dataset_type
    from backend.utils.observability import dataset_key
    table = detect_dataset_type([str(c) for c in columns])
    if table != "dataset":
        return table, table
    return table, f"dataset__{dataset_key(filename or 'dataset')}"


def keys_for(table: str, columns: list) -> tuple:
    pk = PRIMARY_KEYS.get(table)
    fks = [c for c in FOREIGN_KEYS.get(table, []) if c in columns]
    return (pk if pk in columns else None), fks


def parent_keys(table: str, columns: list) -> dict:
    """Existing parent keys each foreign key may point to (read from the warehouse)."""
    from backend.database.mysql import SessionLocal
    out = {}
    db = SessionLocal()
    try:
        for fk in FOREIGN_KEYS.get(table, []):
            if fk not in columns or fk not in PARENT_TABLES:
                continue
            parent, col = PARENT_TABLES[fk]
            try:
                out[fk] = {str(r[0]) for r in db.execute(text(f"SELECT {col} FROM {parent}")).fetchall() if r[0] is not None}
            except Exception as e:
                logger.warning(f"Could not read parent keys {parent}.{col}: {e}")
    finally:
        db.close()
    return out


def get_model(owner: Optional[str], key: str, df: pd.DataFrame, pk: Optional[str], fks: list, filename: Optional[str] = None) -> tuple:
    """
    (model, metadata, trained_now). Without a trained model for this dataset, or when the file's columns no
    longer match it, a model is trained on the clean rows of this file first.
    """
    model, meta = registry.load(owner, key)
    if model is not None and model.compatible(df) >= COMPATIBLE_SCHEMA:
        return model, meta, False
    reason = "first run of this dataset" if model is None else "the file's columns changed"
    meta = trainer.train(owner, key, df, pk, fks, reason=f"auto: {reason}", source=filename)
    model, meta = registry.load(owner, key)
    return model, meta, True


# Model used by the current run, so the Storage Agent repairs rows with the same version
_batch_models = {}
_batch_lock = threading.Lock()


def remember(batch_id: str, model, meta: dict, key: str, table: str) -> None:
    with _batch_lock:
        _batch_models[batch_id] = {"model": model, "meta": meta, "key": key, "table": table}


def forget(batch_id: str) -> None:
    with _batch_lock:
        _batch_models.pop(batch_id, None)


def batch_model(batch_id: str) -> Optional[dict]:
    with _batch_lock:
        return _batch_models.get(batch_id)


# ---------------------------------------------------------------- repair log

def summarize(log: list, meta: Optional[dict] = None, rows_in: Optional[int] = None) -> dict:
    """Counts of a run's repairs for reports, run details, lineage and observability."""
    threshold = min_confidence()
    cells = [e for e in log if "auto_created" not in e["action"]]
    by_method = Counter(e["method"] for e in cells)
    by_column = defaultdict(lambda: {"count": 0, "methods": Counter()})
    for e in cells:
        by_column[e["column"]]["count"] += 1
        by_column[e["column"]]["methods"][e["method"]] += 1
    rows = {e["row"] for e in cells}
    low = [e for e in cells if e["confidence"] < threshold]
    return {
        "cells_repaired": len(cells),
        "rows_repaired": len(rows),
        "rows_in": rows_in,
        "by_method": dict(by_method),
        "by_column": {c: {"count": v["count"], "methods": dict(v["methods"])} for c, v in by_column.items()},
        "low_confidence": len(low),
        "low_confidence_rows": len({e["row"] for e in low}),
        "min_confidence": threshold,
        "average_confidence": round(sum(e["confidence"] for e in cells) / len(cells), 3) if cells else None,
        "merged_duplicates": sum(1 for e in log if e["action"].startswith("true duplicate")),
        "auto_created_parents": sorted({e["original"] for e in log if "auto_created" in e["action"] and e["original"]}),
        "model_version": (meta or {}).get("version"),
        "model_accuracy": (meta or {}).get("accuracy"),
        "suggestions": [{k: e[k] for k in ("row", "column", "original", "repaired", "confidence", "action")} for e in low[:20]],
    }


def save_log(batch_id: str, owner: Optional[str], key: str, version: Optional[int], log: list, stage: str = "ml_repair") -> int:
    from backend.database.models import RepairLog
    from backend.database.mysql import SessionLocal
    if not log:
        return 0
    threshold = min_confidence()
    db = SessionLocal()
    try:
        if stage == "ml_repair":  # a re-run of the batch replaces its earlier log
            db.query(RepairLog).filter(RepairLog.batch_id == batch_id).delete()
        db.bulk_save_objects([RepairLog(
            batch_id=batch_id, user_email=owner, dataset_type=key, model_version=version, stage=stage,
            row_number=int(e["row"]), row_key=(str(e.get("row_key"))[:255] if e.get("row_key") is not None else None),
            column_name=str(e["column"]), original_value=e["original"], repaired_value=e["repaired"],
            method=e["method"], action=e["action"], confidence=float(e["confidence"]),
            needs_review=float(e["confidence"]) < threshold, undone=False,
        ) for e in log])
        db.commit()
        return len(log)
    finally:
        db.close()


def row_repairs(batch_id: str) -> dict:
    """{row_number: lowest confidence} of the rows of a batch that have an active repair."""
    from backend.database.models import RepairLog
    from backend.database.mysql import SessionLocal
    db = SessionLocal()
    try:
        out = {}
        for row, conf, action in db.query(RepairLog.row_number, RepairLog.confidence, RepairLog.action).filter(
                RepairLog.batch_id == batch_id, RepairLog.undone == False).all():  # noqa: E712
            if "auto_created" in (action or ""):
                continue
            out[row] = min(conf, out.get(row, 1.0))
        return out
    except Exception as e:
        logger.warning(f"Could not read repairs of {batch_id}: {e}")
        return {}
    finally:
        db.close()


def entry_dict(r) -> dict:
    return {"id": r.id, "row": r.row_number, "row_key": r.row_key, "column": r.column_name, "original": r.original_value,
            "repaired": r.repaired_value, "method": r.method, "action": r.action, "confidence": r.confidence,
            "needs_review": bool(r.needs_review), "stage": r.stage, "model_version": r.model_version,
            "undone": bool(r.undone), "undone_at": r.undone_at.isoformat() if r.undone_at else None, "undone_by": r.undone_by}


# ---------------------------------------------------------------- undo

def _typed_value(table: str, column: str, value):
    """The original value converted for the production column; (value, note)."""
    from agents.storage_agent import storage_agent as sa
    if value is None:
        return None, None
    converters = {"total_amount": sa._to_float, "unit_price": sa._to_float, "total_price": sa._to_float,
                  "quantity": sa._to_int, "order_date": sa._to_datetime, "sale_date": sa._to_datetime}
    conv = converters.get(column)
    if not conv:
        return value, None
    converted, err = conv(value, column)
    return converted, ("the original value is not valid for the column, stored as NULL" if err else None)


def undo(batch_id: str, ids: Optional[list] = None, by: Optional[str] = None) -> dict:
    """
    Restores the original values of a batch's repairs (all active ones, or the given ids) in the cleaned
    file, the staging table and the production table. A repaired primary key cannot be restored in a
    keyed table, so its row leaves production and its staging row is marked Rejected.
    """
    from agents.storage_agent.storage_agent import TABLE_COLUMNS
    from backend.api.contracts import _write_like
    from backend.api.pipeline import read_pipeline_state
    from backend.database.models import RepairLog
    from backend.database.mysql import SessionLocal
    from backend.utils.file_utils import read_dataset, clear_read_cache

    db = SessionLocal()
    notes = []
    try:
        query = db.query(RepairLog).filter(RepairLog.batch_id == batch_id, RepairLog.undone == False)  # noqa: E712
        if ids:
            query = query.filter(RepairLog.id.in_([int(i) for i in ids]))
        entries = query.order_by(RepairLog.row_number, RepairLog.id).all()
        if not entries:
            return {"undone": 0, "notes": ["Nothing to undo."]}
        state = read_pipeline_state(f"pipe_{batch_id}")
        stages = state.get("stages") or {}
        clean_path = ((stages.get("transformation") or {}).get("output") or {}).get("clean_dataset_path")
        table = ((stages.get("storage") or {}).get("output") or {}).get("dataset_type") or \
            (state.get("ml_repair") or {}).get("table")
        pk = PRIMARY_KEYS.get(table or "")
        cols = TABLE_COLUMNS.get(table or "")

        # 1. the cleaned file
        if clean_path and os.path.isfile(clean_path):
            df = read_dataset(clean_path).astype(object)
            appended = []
            for e in entries:
                if e.action and e.action.startswith("true duplicate"):
                    try:
                        appended.append(json.loads(e.original_value or "{}"))
                    except json.JSONDecodeError:
                        pass
                elif "auto_created" in (e.action or ""):
                    continue
                elif e.column_name in df.columns and 1 <= e.row_number <= len(df):
                    df.at[e.row_number - 1, e.column_name] = e.original_value
            if appended:
                df = pd.concat([df, pd.DataFrame(appended)], ignore_index=True)
                notes.append(f"{len(appended)} merged duplicate row(s) restored at the end of the cleaned file.")
            _write_like(df, clean_path)
            clear_read_cache()

        # 2. staging and 3. production
        for e in entries:
            if "auto_created" in (e.action or "") or (e.action or "").startswith("true duplicate"):
                continue
            col = e.column_name
            if cols is not None:
                if col not in cols:
                    continue
                db.execute(text(f"UPDATE staging_{table} SET {col} = :v WHERE batch_id = :b AND `row_number` = :r"),
                           {"v": e.original_value, "b": batch_id, "r": e.row_number})
                if not e.row_key:
                    continue
                if col == pk:
                    db.execute(text(f"DELETE FROM {table} WHERE {pk} = :k"), {"k": e.row_key})
                    db.execute(text(f"UPDATE staging_{table} SET validation_status = 'Rejected' WHERE batch_id = :b AND `row_number` = :r"),
                               {"b": batch_id, "r": e.row_number})
                    notes.append(f"Row {e.row_number}: the repaired key {e.row_key} was removed from {table} (its original key is missing or duplicated).")
                    continue
                value, note = _typed_value(table, col, e.original_value)
                try:
                    with db.begin_nested():
                        db.execute(text(f"UPDATE {table} SET {col} = :v WHERE {pk} = :k"), {"v": value, "k": e.row_key})
                except Exception as err:
                    notes.append(f"Row {e.row_number} {col}: production value kept ({str(err)[:120]}).")
                    continue
                if note:
                    notes.append(f"Row {e.row_number} {col}: {note}.")
            else:
                for tbl, row_col in (("staging_dataset", "`row_number`"), ("production_dataset", "source_row")):
                    json_col = "data_json" if tbl == "staging_dataset" else "business_columns"
                    found = db.execute(text(f"SELECT id, {json_col} FROM {tbl} WHERE batch_id = :b AND {row_col} = :r"),
                                       {"b": batch_id, "r": e.row_number}).fetchall()
                    for rid, blob in found:
                        try:
                            data = json.loads(blob or "{}")
                        except json.JSONDecodeError:
                            continue
                        data[col] = e.original_value
                        db.execute(text(f"UPDATE {tbl} SET {json_col} = :j WHERE id = :i"), {"j": json.dumps(data, default=str), "i": rid})
            e.undone = True
            e.undone_at = datetime.utcnow()
            e.undone_by = by
        for e in entries:
            if not e.undone:
                e.undone, e.undone_at, e.undone_by = True, datetime.utcnow(), by
        db.flush()

        # 4. is_repaired / repair_confidence follow the repairs that remain
        rows = sorted({e.row_number for e in entries})
        remaining = {}
        for r in db.query(RepairLog).filter(RepairLog.batch_id == batch_id, RepairLog.undone == False,  # noqa: E712
                                            RepairLog.row_number.in_(rows)).all():
            if "auto_created" not in (r.action or ""):
                remaining[r.row_number] = min(r.confidence, remaining.get(r.row_number, 1.0))
        staging = f"staging_{table}" if cols is not None else "staging_dataset"
        for r in rows:
            conf = remaining.get(r)
            params = {"rep": conf is not None, "c": conf, "b": batch_id, "r": r}
            db.execute(text(f"UPDATE {staging} SET is_repaired = :rep, repair_confidence = :c WHERE batch_id = :b AND `row_number` = :r"), params)
            if cols is None:
                db.execute(text("UPDATE production_dataset SET is_repaired = :rep, repair_confidence = :c WHERE batch_id = :b AND source_row = :r"), params)
        if cols is not None:
            for e in entries:
                if e.row_key and e.column_name != pk:
                    conf = remaining.get(e.row_number)
                    db.execute(text(f"UPDATE {table} SET is_repaired = :rep, repair_confidence = :c WHERE {pk} = :k"),
                               {"rep": conf is not None, "c": conf, "k": e.row_key})
        db.commit()
        return {"undone": len(entries), "rows": rows, "notes": notes}
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


# ---------------------------------------------------------------- automatic retraining

_retrain_lock = threading.Lock()


def retrain_due() -> list:
    """Retrains every model with enough new clean rows or a drift flag. Returns what was retrained."""
    if not enabled() or not _retrain_lock.acquire(blocking=False):
        return []
    done = []
    try:
        for slug in registry.all_owners():
            root = os.path.join(registry.models_root(), slug)
            for key in sorted(os.listdir(root)):
                if not os.path.isdir(os.path.join(root, key)):
                    continue
                meta = registry._read_json(os.path.join(root, key, "pool.json"), {})
                owner = meta.get("owner")
                if registry.user_slug(owner) != slug:
                    continue
                reason = None
                if meta.get("drift"):
                    reason = f"auto: drift ({meta['drift'].get('reason')})"
                elif int(meta.get("new_rows_since_train") or 0) >= retrain_min_rows():
                    reason = f"auto: {meta['new_rows_since_train']} new clean rows"
                if not reason:
                    continue
                try:
                    result = trainer.train(owner, key, reason=reason)
                    done.append({"owner": owner, "dataset_type": key, "version": result["version"], "reason": reason})
                except Exception as e:
                    logger.warning(f"Automatic retraining of {key} failed: {e}")
                    registry.mark_trained(owner, key)  # do not retry the same failure every tick
    finally:
        _retrain_lock.release()
    return done
