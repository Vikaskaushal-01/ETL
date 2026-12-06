"""
Versioned model registry on disk:

    models/<user>/<dataset_type>/v<N>.joblib   the fitted DataRepairModel
    models/<user>/<dataset_type>/v<N>.json     metadata (version, trained_at, rows used, accuracy, metrics)
    models/<user>/<dataset_type>/active.json   the version the pipeline uses (rollback = point it elsewhere)
    models/<user>/<dataset_type>/pool.csv      clean rows of earlier runs, the training data of the next version
    models/<user>/<dataset_type>/pool.json     pool size, rows added since the last training, drift flag
"""
from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime
from typing import Optional

import joblib
import pandas as pd

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
POOL_MAX_ROWS = int(os.getenv("ML_TRAIN_POOL_MAX_ROWS", "20000"))
_lock = threading.RLock()
_cache = {}  # (path, mtime) -> model


def models_root() -> str:
    return os.path.abspath(os.getenv("ML_MODELS_DIR") or os.path.join(PROJECT_ROOT, "models"))


def user_slug(owner: Optional[str]) -> str:
    return re.sub(r"[^a-z0-9_\-]", "_", owner.strip().lower()) if owner else "_shared"


def type_slug(dataset_type: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.\-]", "_", dataset_type or "dataset")[:120]


def model_dir(owner: Optional[str], dataset_type: str) -> str:
    path = os.path.join(models_root(), user_slug(owner), type_slug(dataset_type))
    os.makedirs(path, exist_ok=True)
    return path


def _read_json(path: str, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return default


def _write_json(path: str, data) -> None:
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, default=str)
    os.replace(tmp, path)


def versions(owner: Optional[str], dataset_type: str) -> list:
    """Metadata of every saved version, oldest first."""
    d = model_dir(owner, dataset_type)
    out = []
    for name in os.listdir(d):
        m = re.fullmatch(r"v(\d+)\.json", name)
        if m and os.path.isfile(os.path.join(d, f"v{m.group(1)}.joblib")):
            meta = _read_json(os.path.join(d, name), {})
            meta["version"] = int(m.group(1))
            out.append(meta)
    return sorted(out, key=lambda m: m["version"])


def active_version(owner: Optional[str], dataset_type: str) -> Optional[int]:
    d = model_dir(owner, dataset_type)
    known = [m["version"] for m in versions(owner, dataset_type)]
    active = _read_json(os.path.join(d, "active.json"), {}).get("active_version")
    if active in known:
        return active
    return known[-1] if known else None


def save(owner: Optional[str], dataset_type: str, model, metadata: dict, activate: bool = True) -> dict:
    with _lock:
        d = model_dir(owner, dataset_type)
        existing = [m["version"] for m in versions(owner, dataset_type)]
        version = (max(existing) + 1) if existing else 1
        joblib.dump(model, os.path.join(d, f"v{version}.joblib"), compress=3)
        meta = {**metadata, "version": version, "dataset_type": dataset_type, "owner": owner,
                "trained_at": metadata.get("trained_at") or datetime.utcnow().isoformat()}
        _write_json(os.path.join(d, f"v{version}.json"), meta)
        if activate:
            _write_json(os.path.join(d, "active.json"), {"active_version": version, "changed_at": datetime.utcnow().isoformat()})
        return meta


def load(owner: Optional[str], dataset_type: str, version: Optional[int] = None) -> tuple:
    """(model, metadata) of the active (or given) version, or (None, None) when none was trained."""
    version = version or active_version(owner, dataset_type)
    if not version:
        return None, None
    d = model_dir(owner, dataset_type)
    path = os.path.join(d, f"v{version}.joblib")
    if not os.path.isfile(path):
        return None, None
    key = (path, os.path.getmtime(path))
    with _lock:
        model = _cache.get(key)
        if model is None:
            model = joblib.load(path)
            _cache.clear() if len(_cache) > 16 else None
            _cache[key] = model
    meta = _read_json(os.path.join(d, f"v{version}.json"), {})
    meta["version"] = version
    return model, meta


def rollback(owner: Optional[str], dataset_type: str, version: int) -> dict:
    known = {m["version"]: m for m in versions(owner, dataset_type)}
    if version not in known:
        raise KeyError(f"Version {version} of '{dataset_type}' does not exist.")
    _write_json(os.path.join(model_dir(owner, dataset_type), "active.json"),
                {"active_version": version, "changed_at": datetime.utcnow().isoformat(), "rollback": True})
    return known[version]


def dataset_types(owner: Optional[str]) -> list:
    root = os.path.join(models_root(), user_slug(owner))
    if not os.path.isdir(root):
        return []
    return sorted(n for n in os.listdir(root) if os.path.isdir(os.path.join(root, n)))


def all_owners() -> list:
    root = models_root()
    if not os.path.isdir(root):
        return []
    return sorted(n for n in os.listdir(root) if os.path.isdir(os.path.join(root, n)))


# ---------------------------------------------------------------- training pool

def pool_meta(owner: Optional[str], dataset_type: str) -> dict:
    return _read_json(os.path.join(model_dir(owner, dataset_type), "pool.json"),
                      {"rows": 0, "new_rows_since_train": 0, "drift": None, "owner": owner})


def _save_pool_meta(owner, dataset_type, meta: dict) -> None:
    _write_json(os.path.join(model_dir(owner, dataset_type), "pool.json"), {**meta, "owner": owner})


def load_pool(owner: Optional[str], dataset_type: str) -> pd.DataFrame:
    path = os.path.join(model_dir(owner, dataset_type), "pool.csv")
    if not os.path.isfile(path):
        return pd.DataFrame()
    try:
        return pd.read_csv(path, dtype=str, keep_default_na=False, na_values=[""])
    except Exception:
        return pd.DataFrame()


def add_to_pool(owner: Optional[str], dataset_type: str, clean_rows: pd.DataFrame) -> dict:
    """Appends clean rows (newest kept when the pool is full) and counts them for automatic retraining."""
    with _lock:
        pool = load_pool(owner, dataset_type)
        new = clean_rows.astype(object).where(clean_rows.notna(), None).astype(str).replace({"None": None, "nan": None})
        before = len(pool)
        merged = pd.concat([pool, new], ignore_index=True) if len(pool) else new
        merged = merged.drop_duplicates().tail(POOL_MAX_ROWS)
        merged.to_csv(os.path.join(model_dir(owner, dataset_type), "pool.csv"), index=False)
        meta = pool_meta(owner, dataset_type)
        added = max(0, len(merged) - before) if len(merged) < POOL_MAX_ROWS else len(new)
        meta["rows"] = int(len(merged))
        meta["new_rows_since_train"] = int(meta.get("new_rows_since_train", 0)) + int(added)
        meta["updated_at"] = datetime.utcnow().isoformat()
        _save_pool_meta(owner, dataset_type, meta)
        return meta


def mark_trained(owner: Optional[str], dataset_type: str) -> None:
    with _lock:
        meta = pool_meta(owner, dataset_type)
        meta["new_rows_since_train"] = 0
        meta["drift"] = None
        meta["last_trained_at"] = datetime.utcnow().isoformat()
        _save_pool_meta(owner, dataset_type, meta)


def flag_drift(owner: Optional[str], dataset_type: str, reason: str) -> None:
    with _lock:
        meta = pool_meta(owner, dataset_type)
        meta["drift"] = {"reason": reason, "flagged_at": datetime.utcnow().isoformat()}
        _save_pool_meta(owner, dataset_type, meta)
