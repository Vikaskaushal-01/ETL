"""
Audit trail of who did what.

Every state-changing API call (POST, PUT, PATCH, DELETE) and every data download or export is recorded with the
account, how it authenticated, the route, the resource it touched, the outcome, the client address and how long
it took. Entries are queued and written in batches by a background thread, so a request never waits for the
audit insert. Entries older than AUDIT_RETENTION_DAYS (default 180) are deleted.
"""
from __future__ import annotations

import logging
import os
import queue
import re
import threading
import time
from datetime import datetime, timedelta
from typing import Optional

logger = logging.getLogger("etl_audit")

_WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
_EXPORT_RE = re.compile(r"(download|export|\.csv$|/rejected|openlineage)", re.I)
_ID_RE = re.compile(r"^(batch_|pipe_|sched|cai_)|^[0-9a-f]{8,}$|^\d+$|^[0-9a-f-]{32,36}$", re.I)
_queue: "queue.Queue[dict]" = queue.Queue(maxsize=10000)
_thread: Optional[threading.Thread] = None
_thread_lock = threading.Lock()
_last_prune = 0.0


def enabled() -> bool:
    return os.getenv("AUDIT_LOG_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")


def should_audit(method: str, path: str) -> bool:
    if not enabled() or not path.startswith("/api/v1/") or method == "OPTIONS":
        return False
    if method in _WRITE_METHODS:
        return True
    return method == "GET" and bool(_EXPORT_RE.search(path))


def describe(method: str, path: str, route_path: Optional[str] = None) -> tuple:
    """(action, resource): the route template ("DELETE /history/{batch_id}") and the first id in the path."""
    rel = path[len("/api/v1"):] if path.startswith("/api/v1") else path
    segments = [s for s in rel.split("/") if s]
    resource = next((s for s in segments if _ID_RE.search(s)), None)
    if route_path:
        template = route_path[len("/api/v1"):] if route_path.startswith("/api/v1") else route_path
    else:
        template = "/" + "/".join("{id}" if _ID_RE.search(s) else s for s in segments)
    return f"{method} {template}"[:80], (resource or None) and resource[:255]


def record(entry: dict) -> None:
    """Queues one entry (never blocks the request: a full queue drops the entry with a warning)."""
    _ensure_writer()
    try:
        _queue.put_nowait(entry)
    except queue.Full:
        logger.warning("Audit queue full; an audit entry was dropped")


def _ensure_writer() -> None:
    global _thread
    if _thread is not None and _thread.is_alive():
        return
    with _thread_lock:
        if _thread is None or not _thread.is_alive():
            _thread = threading.Thread(target=_writer_loop, name="audit-writer", daemon=True)
            _thread.start()


def _drain(max_items: int = 500) -> list:
    items = []
    while len(items) < max_items:
        try:
            items.append(_queue.get_nowait())
        except queue.Empty:
            break
    return items


def _write(items: list) -> None:
    if not items:
        return
    from backend.database.models import AuditLog
    from backend.database.mysql import SessionLocal
    db = SessionLocal()
    try:
        db.bulk_insert_mappings(AuditLog, items)
        db.commit()
    except Exception as e:
        db.rollback()
        logger.warning(f"Could not write {len(items)} audit entries: {e}")
    finally:
        db.close()


def _prune() -> None:
    global _last_prune
    days = int(os.getenv("AUDIT_RETENTION_DAYS", "180") or 0)
    if days <= 0 or time.time() - _last_prune < 3600:
        return
    _last_prune = time.time()
    from backend.database.models import AuditLog
    from backend.database.mysql import SessionLocal
    db = SessionLocal()
    try:
        n = db.query(AuditLog).filter(AuditLog.created_at < datetime.utcnow() - timedelta(days=days)).delete(synchronize_session=False)
        db.commit()
        if n:
            logger.info(f"Deleted {n} audit entries older than {days} days")
    except Exception as e:
        db.rollback()
        logger.warning(f"Audit retention cleanup failed: {e}")
    finally:
        db.close()


def _writer_loop() -> None:
    while True:
        try:
            first = _queue.get(timeout=5)
        except queue.Empty:
            _prune()
            continue
        time.sleep(0.2)  # let a burst of requests collect into one insert
        _write([first] + _drain())
        _prune()


def flush() -> None:
    """Writes everything queued now (tests, shutdown)."""
    while True:
        items = _drain()
        if not items:
            return
        _write(items)
