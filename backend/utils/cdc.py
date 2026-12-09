"""
Change data capture for loads.

Every loaded row is fingerprinted (a hash of its business values) per owner, dataset and row key. A new delivery is
compared with the fingerprints, so each row is classified as inserted, updated (with the fields that changed) or
unchanged, and keys that were loaded before but are missing from this delivery are counted. In incremental mode
(CDC_MODE=incremental, the default) the Storage Agent writes only inserted and updated rows; CDC_MODE=full writes
every row as before and still reports the diff.

A high watermark is kept per dataset on its change-tracking column (updated_at, modified_at, ... or a date column):
rows older than the previous watermark are reported as late-arriving.
"""
from __future__ import annotations

import hashlib
import json
import logging
import numbers
import os
import re
from datetime import date, datetime
from functools import lru_cache
from typing import Iterable, Optional

from sqlalchemy import func

logger = logging.getLogger("etl_cdc")

MAX_CHANGES = 200  # field-level diffs kept per run
_CHUNK = 500  # keys per IN (...) query
_META_FIELDS = {"uploaded_by", "batch_id"}
_WATERMARK_NAMES = ("updated_at", "modified_at", "last_modified", "last_updated", "updated", "modified",
                    "changed_at", "event_time", "timestamp", "created_at")
_KEY_NAME_RE = re.compile(r"(^id$|_id$|^id_|_key$|^key$|_code$|_no$|_number$|^sku$|uuid)", re.I)
# Watermark formats, most specific first (month-first before day-first for ambiguous values such as 03/04/2024)
_DATE_FORMATS = (
    "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d", "%Y%m%d",
    "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %H:%M", "%m/%d/%Y", "%m-%d-%Y", "%m/%d/%y",
    "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d/%m/%y",
    "%d %b %Y", "%d %B %Y", "%d-%b-%Y", "%d-%b-%y", "%b %d %Y", "%B %d %Y", "%b %d, %Y", "%B %d, %Y",
)
_NULL_TOKENS = {"", "nan", "none", "null", "n/a", "na", "-", "--", "?", "missing", "#n/a", "nil", "undefined", "nat"}
_DIGIT_RE = re.compile(r"\d")
_WS_RE = re.compile(r"\s+")
_ORDINAL_RE = re.compile(r"(\d)(st|nd|rd|th)\b")


def mode() -> str:
    m = os.getenv("CDC_MODE", "incremental").strip().lower()
    return m if m in ("incremental", "full", "off") else "incremental"


def _norm(v):
    if v is None:
        return None
    if isinstance(v, float):
        if v != v:  # NaN
            return None
        return int(v) if v.is_integer() and abs(v) < 1e15 else round(v, 10)
    if isinstance(v, (datetime, date)):
        return v.isoformat(sep=" ") if isinstance(v, datetime) else v.isoformat()
    if isinstance(v, bool) or isinstance(v, int):
        return v
    s = str(v).strip()
    return s or None


def business_values(row: dict) -> dict:
    return {str(k): _norm(v) for k, v in row.items() if str(k) not in _META_FIELDS}


def row_hash(values: dict) -> str:
    payload = json.dumps(values, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


def detect_key(rows: list, preferred: Optional[str] = None) -> Optional[str]:
    """The row key: the table's primary key, else a column whose values are present and unique in every row."""
    if not rows:
        return None
    columns = list(rows[0].keys())
    if preferred and preferred in columns:
        return preferred
    candidates = sorted((c for c in columns if c not in _META_FIELDS),
                        key=lambda c: (not _KEY_NAME_RE.search(str(c)), columns.index(c)))
    for c in candidates:
        if not _KEY_NAME_RE.search(str(c)):
            break  # only id-like columns are trusted as keys; a unique price column is a coincidence
        seen = set()
        for r in rows:
            v = _norm(r.get(c))
            if v is None or v in seen:
                break
            seen.add(v)
        else:
            return c
    return None


def is_change_tracking(column: Optional[str]) -> bool:
    """updated_at-style columns move forward with every change; a business date (sale_date) does not."""
    return bool(column) and str(column).lower() in _WATERMARK_NAMES


def watermark_column(columns: Iterable) -> Optional[str]:
    cols = [str(c) for c in columns]
    lowered = {c.lower(): c for c in cols}
    for name in _WATERMARK_NAMES:
        if name in lowered:
            return lowered[name]
    for c in cols:
        if c.lower().endswith(("_date", "_at", "_time")):
            return c
    return None


def _wm_value(v) -> Optional[str]:
    """A sortable text for a watermark value: an ISO timestamp, or None when it is not a date."""
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.isoformat(sep=" ")
    if isinstance(v, date):
        return datetime(v.year, v.month, v.day).isoformat(sep=" ")
    if isinstance(v, numbers.Number):
        return None
    s = str(v).strip()
    if len(s) < 6 or s.lower() in _NULL_TOKENS or not _DIGIT_RE.search(s):
        return None
    d = _parse_date_text(_ORDINAL_RE.sub(r"\1", _WS_RE.sub(" ", s)))
    return d.isoformat(sep=" ") if d else None


@lru_cache(maxsize=65536)
def _parse_date_text(s: str) -> Optional[datetime]:
    # watermark columns repeat values, so each distinct text is tried against the formats once
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def _chunks(items: list, n: int = _CHUNK):
    for i in range(0, len(items), n):
        yield items[i:i + n]


def compare(db, owner: Optional[str], dataset_key: str, rows: list, key: Optional[str] = None) -> dict:
    """
    Classifies rows against the stored fingerprints. rows are dicts of business values (meta fields are ignored).
    Returns {"key", "statuses" (one per row: inserted/updated/unchanged/unkeyed), "summary", "changes", ...};
    nothing is written.
    """
    from backend.database.models import CdcRow, CdcWatermark
    owner = owner or ""
    key = detect_key(rows, key)
    result = {"dataset_key": dataset_key, "key": key, "mode": mode(), "statuses": [], "changes": [],
              "summary": {"inserted": 0, "updated": 0, "unchanged": 0, "unkeyed": 0, "not_in_delivery": 0,
                          "duplicate_keys": 0, "late_rows": 0},
              "_pending": {}, "_known": set()}
    if not rows:
        return result
    if not key:
        result["statuses"] = ["unkeyed"] * len(rows)
        result["summary"]["unkeyed"] = len(rows)
        result["reason"] = "No key column (a column named like *_id with a unique value in every row), so every row is loaded."
        return result

    values = [business_values(r) for r in rows]
    keys = [None if v.get(key) is None else str(v.get(key))[:255] for v in values]
    stored = {}
    distinct = sorted({k for k in keys if k is not None})
    for part in _chunks(distinct):
        for rk, h, js in (db.query(CdcRow.row_key, CdcRow.row_hash, CdcRow.row_json)
                          .filter(CdcRow.owner == owner, CdcRow.dataset_key == dataset_key, CdcRow.row_key.in_(part))):
            stored[rk] = (h, js)

    wm_col = watermark_column(values[0].keys())
    previous_wm = None
    if wm_col:
        wm = db.query(CdcWatermark).filter(CdcWatermark.owner == owner, CdcWatermark.dataset_key == dataset_key).first()
        previous_wm = wm.value if wm and wm.column_name == wm_col else None
    highest = previous_wm
    # rows older than the watermark are "late" only when the column records changes, not a business date
    track_late = is_change_tracking(wm_col)

    seen, pending, s = set(), {}, result["summary"]
    for i, (k, v) in enumerate(zip(keys, values)):
        if k is None:
            result["statuses"].append("unkeyed")
            s["unkeyed"] += 1
            continue
        if k in seen:  # a later row with the same key replaces the earlier one, as the upsert does
            s["duplicate_keys"] += 1
        seen.add(k)
        h = row_hash(v)
        old = stored.get(k)
        if old is None:
            status = "inserted"
        elif old[0] == h:
            status = "unchanged"
        else:
            status = "updated"
            if len(result["changes"]) < MAX_CHANGES:
                try:
                    before = json.loads(old[1]) if old[1] else {}
                except ValueError:
                    before = {}
                fields = {c: {"before": before.get(c), "after": v.get(c)}
                          for c in sorted(set(before) | set(v)) if before.get(c) != v.get(c)}
                result["changes"].append({"row": i + 1, "key": k, "fields": fields})
        result["statuses"].append(status)
        s[status] += 1
        if status != "unchanged":
            pending[k] = (h, v)
        if wm_col:
            wv = _wm_value(v.get(wm_col))
            if wv:
                if track_late and previous_wm and wv < previous_wm and status != "unchanged":
                    s["late_rows"] += 1
                if highest is None or wv > highest:
                    highest = wv

    # keys stored for this dataset that this delivery does not contain (deleted upstream, or a partial delivery)
    total_stored = db.query(func.count(CdcRow.id)).filter(CdcRow.owner == owner, CdcRow.dataset_key == dataset_key).scalar() or 0
    s["not_in_delivery"] = max(0, int(total_stored) - len(stored))
    result["watermark"] = {"column": wm_col, "previous": previous_wm, "current": highest,
                           "change_tracking": track_late} if wm_col else None
    result["_pending"] = pending
    # keys that already have a stored fingerprint; commit only looks these up again (the rest are new)
    result["_known"] = {k for k in pending if k in stored}
    return result


def commit(db, owner: Optional[str], dataset_key: str, diff: dict, batch_id: str) -> None:
    """Stores the fingerprints of the inserted and updated rows and the new watermark (in the caller's transaction)."""
    from backend.database.models import CdcRow, CdcWatermark
    owner = owner or ""
    pending = diff.get("_pending") or {}
    if pending:
        existing = {}
        known = diff.get("_known")
        for part in _chunks(sorted(pending if known is None else known)):
            for row in (db.query(CdcRow)
                        .filter(CdcRow.owner == owner, CdcRow.dataset_key == dataset_key, CdcRow.row_key.in_(part))):
                existing[row.row_key] = row
        new_rows = []
        for k, (h, v) in pending.items():
            js = json.dumps(v, sort_keys=True, default=str)
            row = existing.get(k)
            if row is None:
                new_rows.append({"owner": owner, "dataset_key": dataset_key, "row_key": k, "row_hash": h,
                                 "row_json": js, "first_batch": batch_id, "last_batch": batch_id})
            else:
                row.row_hash, row.row_json, row.last_batch = h, js, batch_id
        if new_rows:
            db.execute(CdcRow.__table__.insert(), new_rows)  # one executemany, no ORM bookkeeping
    wm = diff.get("watermark")
    if wm and wm.get("current") and wm.get("current") != wm.get("previous"):
        row = db.query(CdcWatermark).filter(CdcWatermark.owner == owner, CdcWatermark.dataset_key == dataset_key).first()
        if row is None:
            db.add(CdcWatermark(owner=owner, dataset_key=dataset_key, column_name=wm["column"], value=wm["current"], batch_id=batch_id))
        else:
            row.column_name, row.value, row.batch_id = wm["column"], wm["current"], batch_id


def public(diff: Optional[dict]) -> Optional[dict]:
    """The diff without per-row internals, as stored in the run state and returned by the API."""
    if not diff:
        return None
    return {k: v for k, v in diff.items() if k not in ("_pending", "_known", "statuses")}


def forget(db, owner: Optional[str], dataset_key: Optional[str] = None) -> int:
    """Drops stored fingerprints (all of an owner's, or one dataset's) so the next load is a full load."""
    from backend.database.models import CdcRow, CdcWatermark
    q = db.query(CdcRow).filter(CdcRow.owner == (owner or ""))
    w = db.query(CdcWatermark).filter(CdcWatermark.owner == (owner or ""))
    if dataset_key:
        q = q.filter(CdcRow.dataset_key == dataset_key)
        w = w.filter(CdcWatermark.dataset_key == dataset_key)
    n = q.delete(synchronize_session=False)
    w.delete(synchronize_session=False)
    return int(n)
