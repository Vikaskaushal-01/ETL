"""
Audit log API: who did what and when. Accounts see their own entries; the administrator sees everyone's.
"""
import csv
import io
from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, Header, Query
from fastapi.responses import Response
from sqlalchemy import func
from sqlalchemy.orm import Session

from backend.core import audit as audit_trail
from backend.core.security import DEFAULT_ADMIN_EMAIL
from backend.database.models import AuditLog
from backend.database.mysql import get_db

router = APIRouter(prefix="/audit", tags=["Audit Log"])

EXPORT_LIMIT = 50000


def _query(db: Session, email: Optional[str], actor: Optional[str], action: Optional[str], status: Optional[str],
           days: Optional[int]):
    q = db.query(AuditLog)
    if email != DEFAULT_ADMIN_EMAIL:
        q = q.filter(AuditLog.actor == email)
    elif actor:
        q = q.filter(AuditLog.actor == actor)
    if action:
        q = q.filter(AuditLog.action.like(f"%{action}%"))
    if status == "failed":
        q = q.filter(AuditLog.status_code >= 400)
    elif status == "ok":
        q = q.filter(AuditLog.status_code < 400)
    if days:
        q = q.filter(AuditLog.created_at >= datetime.utcnow() - timedelta(days=days))
    return q


def _row(e: AuditLog) -> dict:
    return {"id": e.id, "at": e.created_at.isoformat() if e.created_at else None, "actor": e.actor,
            "auth_method": e.auth_method, "action": e.action, "method": e.method, "path": e.path,
            "resource": e.resource, "status": e.status_code, "ip": e.ip, "user_agent": e.user_agent,
            "duration_ms": e.duration_ms}


@router.get("")
def list_audit(limit: int = Query(100, ge=1, le=1000), offset: int = Query(0, ge=0),
               actor: Optional[str] = None, action: Optional[str] = None,
               status: Optional[str] = Query(None, pattern="^(ok|failed)$"), days: Optional[int] = Query(None, ge=1, le=3650),
               db: Session = Depends(get_db), x_user_email: Optional[str] = Header(None)):
    """Newest entries first, filtered by account (administrator only), action text, outcome and age."""
    audit_trail.flush()  # include the calls made a moment ago
    q = _query(db, x_user_email, actor, action, status, days)
    total = q.count()
    entries = q.order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).offset(offset).limit(limit).all()
    top = (_query(db, x_user_email, actor, None, None, days)
           .with_entities(AuditLog.action, func.count()).group_by(AuditLog.action)
           .order_by(func.count().desc()).limit(8).all())
    return {"total": total, "offset": offset, "entries": [_row(e) for e in entries],
            "top_actions": [{"action": a, "count": n} for a, n in top],
            "scope": "all accounts" if x_user_email == DEFAULT_ADMIN_EMAIL else "your account"}


@router.get("/export.csv")
def export_audit(actor: Optional[str] = None, action: Optional[str] = None,
                 status: Optional[str] = Query(None, pattern="^(ok|failed)$"), days: Optional[int] = Query(None, ge=1, le=3650),
                 db: Session = Depends(get_db), x_user_email: Optional[str] = Header(None)):
    audit_trail.flush()
    buf = io.StringIO()
    writer = csv.writer(buf)
    fields = ["id", "at", "actor", "auth_method", "action", "method", "path", "resource", "status", "ip", "user_agent", "duration_ms"]
    writer.writerow(fields)
    q = _query(db, x_user_email, actor, action, status, days).order_by(AuditLog.created_at.desc()).limit(EXPORT_LIMIT)
    for e in q:
        r = _row(e)
        writer.writerow([r[f] for f in fields])
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="audit_log.csv"'})
