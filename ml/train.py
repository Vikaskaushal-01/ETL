"""
Training: picks the clean, valid rows of a dataset, adds them to the dataset's training pool (rows of
earlier runs), evaluates a model on held-out rows with injected errors and registers the final model
(fitted on the whole pool) as a new version together with its metrics.
"""
from __future__ import annotations

import logging
import os
import time
from collections import Counter
from datetime import datetime
from typing import Optional

import numpy as np
import pandas as pd
from rapidfuzz import fuzz, process

from ml import features as F
from ml import registry
from ml.evaluate import evaluate
from ml.model import DataRepairModel

logger = logging.getLogger("ml_train")

MIN_TRAIN_ROWS = int(os.getenv("ML_MIN_TRAIN_ROWS", "20"))
HOLDOUT_SHARE = 0.2


class TrainingError(RuntimeError):
    pass


def select_clean_rows(df: pd.DataFrame, primary_key: Optional[str] = None, foreign_keys: Optional[list] = None) -> pd.Series:
    """
    True for rows with no visible problem: every (mostly filled) column filled, every value of the column's
    kind, numbers within a robust range, categories that are not a rare misspelling of a frequent one,
    a unique primary key and the numeric relations of the other rows respected.
    """
    df = df.reset_index(drop=True)
    mask = pd.Series(True, index=df.index)
    if not len(df):
        return mask
    fks = set(foreign_keys or [])
    for c in df.columns:
        kind = "id" if c == primary_key or c in fks else None
        prof = F.column_profile(df[c], c, kind)
        values = df[c].tolist()
        if prof["null_rate"] < 0.5:
            mask &= pd.Series([not F.is_null(v) for v in values])
        cache = {}
        ok = []
        for v in values:
            k = F.to_text(v)
            if k not in cache:
                cache[k] = F.conforms(prof, v) is not False
            ok.append(cache[k])
        mask &= pd.Series(ok)
        if prof["kind"] in ("numeric", "integer"):
            st = prof["numeric"]
            nums = [F.parse_number(v) for v in values]
            mask &= pd.Series([x is None or abs(x - st["median"]) / st["scale"] <= 6 for x in nums])
            # a clean number is written as a plain number ('$99' and '1,234.50 USD' parse, but are not clean)
            mask &= pd.Series([F.is_null(v) or not isinstance(v, str) or bool(F._NUMBER_RE.match(v.strip())) for v in values])
        if prof["kind"] == "date":
            fmt, dayfirst = prof["date"]["format"], prof["date"]["dayfirst"]
            mask &= pd.Series([F.is_null(v) or not isinstance(v, str) or F.date_format_of(v.strip(), dayfirst) == fmt for v in values])
        if prof["kind"] == "categorical":
            counts = Counter(t for t in (F.to_text(v) for v in values) if t is not None)
            frequent = [t.casefold() for t, n in counts.items() if n >= 3]
            suspicious = set()
            for t, n in counts.items():
                if n >= 3 or not frequent:
                    continue
                other_spelling = any(o != t and o.casefold() == t.casefold() and counts[o] > n for o in counts)
                if t != t.strip() or other_spelling:
                    suspicious.add(t)
                    continue
                best = process.extractOne(t.casefold(), [f for f in frequent if f != t.casefold()], scorer=fuzz.ratio)
                if best and best[1] >= 80:
                    suspicious.add(t)
            mask &= pd.Series([F.to_text(v) not in suspicious for v in values])
    if primary_key and primary_key in df.columns:
        keys = df[primary_key].map(F.to_text)
        mask &= keys.notna() & ~keys.duplicated(keep=False)
    numeric = [c for c in df.columns if F.infer_kind(df[c], c) in ("numeric", "integer")]
    if len(numeric) >= 3:
        nums = pd.DataFrame({c: [F.parse_number(v) for v in df[c].tolist()] for c in numeric}, dtype=float)
        for r in F.find_relations(nums[mask.to_numpy()] if mask.sum() >= 10 else nums, min_fit=0.9):
            t, a, b = nums[r["target"]], nums[r["a"]], nums[r["b"]]
            expected = a * b if r["op"] == "mul" else a + b
            broken = (t - expected).abs() > np.maximum(0.01 * t.abs(), 0.011)
            mask &= ~(broken.fillna(False))
    return mask


def train(owner: Optional[str], dataset_type: str, df: Optional[pd.DataFrame] = None, primary_key: Optional[str] = None,
          foreign_keys: Optional[list] = None, reason: str = "manual", source: Optional[str] = None) -> dict:
    """
    Trains a new version for (owner, dataset_type). df (optional) is a new file whose clean rows join the
    training pool first. Returns the registered version's metadata.
    """
    started = time.time()
    pool_info = registry.pool_meta(owner, dataset_type)
    primary_key = primary_key or pool_info.get("primary_key")
    foreign_keys = foreign_keys if foreign_keys is not None else pool_info.get("foreign_keys") or []
    note = None
    if df is not None and len(df):
        df = df.copy()
        df.columns = [str(c) for c in df.columns]
        clean = df[select_clean_rows(df, primary_key, foreign_keys).to_numpy()]
        if len(clean) < MIN_TRAIN_ROWS and len(registry.load_pool(owner, dataset_type)) < MIN_TRAIN_ROWS:
            # too few clean rows to learn from: the model learns from every row (it is robust to the few bad ones)
            note = f"only {len(clean)} clean rows; trained on all {len(df)} rows of the file"
            clean = df
        registry.add_to_pool(owner, dataset_type, clean)
        meta = registry.pool_meta(owner, dataset_type)
        meta.update({"primary_key": primary_key, "foreign_keys": foreign_keys})
        registry._save_pool_meta(owner, dataset_type, meta)
    pool = registry.load_pool(owner, dataset_type)
    if len(pool) < 5:
        raise TrainingError(f"Not enough training data for '{dataset_type}' ({len(pool)} rows). Run a file of this dataset first.")
    if df is not None and len(df):
        # the newest schema wins: columns that are not in the current file are not learned
        keep = [c for c in df.columns if c in pool.columns]
        pool = pool[keep] if keep else pool

    metrics = None
    if len(pool) >= 2 * MIN_TRAIN_ROWS:
        holdout = pool.sample(frac=HOLDOUT_SHARE, random_state=13)
        train_part = pool.drop(holdout.index)
        probe = DataRepairModel().fit(train_part, primary_key, foreign_keys, dataset_type)
        try:
            metrics = evaluate(probe, holdout)
        except Exception as e:
            logger.warning(f"Evaluation of '{dataset_type}' failed: {e}")
            metrics = {"error": str(e)}
    model = DataRepairModel().fit(pool, primary_key, foreign_keys, dataset_type)
    meta = registry.save(owner, dataset_type, model, {
        "trained_at": datetime.utcnow().isoformat(),
        "rows_used": int(len(pool)),
        "accuracy": (metrics or {}).get("accuracy"),
        "metrics": metrics,
        "reason": reason,
        "source": source,
        "note": note or (None if metrics else f"{len(pool)} rows: too few for a held-out evaluation"),
        "columns": list(pool.columns),
        "summary": model.summary(),
        "training_seconds": round(time.time() - started, 2),
    })
    registry.mark_trained(owner, dataset_type)
    logger.info(f"Trained repair model {dataset_type} v{meta['version']} for {owner or 'shared'} on {len(pool)} rows "
                f"(accuracy {meta.get('accuracy')})")
    return meta
