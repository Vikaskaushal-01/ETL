"""
Human Review queue: runs the Review Agent sends to a person because the file was not processed or a
problem needs a human decision, plus a data editor where the reviewer corrects the uploaded file
(by hand or with the agent's suggested fixes) before running it through the pipeline again.
"""
import json
import logging
import os
import shutil
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from sqlalchemy.orm import Session

from backend.api.pipeline import (
    _existing_raw_path, _require_batch_access, _stage_output, _user_batch_filter, read_pipeline_state, set_pipeline_review
)
from backend.database.models import PipelineLog, RawUpload, ReviewItem
from backend.database.mysql import SessionLocal, get_db
from backend.schemas.schemas import DataEditRequest, ReviewDecisionRequest
from backend.utils import data_editor
from backend.utils.account_utils import get_user_path
from backend.utils.text import plural, verb

router = APIRouter(prefix="/review", tags=["Human Review"])
logger = logging.getLogger("etl_review_api")

STAGE_NAMES = {"intake": "intake", "transformation": "cleaning", "ml_repair": "ML repair", "storage": "storage and load",
               "report": "reporting", "pbi": "Power BI export"}
MAX_PAGE_ROWS = 500


def _load_json(text: Optional[str]) -> list:
    try:
        return json.loads(text or "[]")
    except json.JSONDecodeError:
        return []


def _previous_profile(db: Session, upload: Optional[RawUpload]) -> Optional[dict]:
    """
    Columns, kinds of values and rows of the last earlier upload of the same file by the same owner, to
    compare this upload with. Runs from before profiles were kept only give their column names.
    """
    if not upload:
        return None
    earlier = (db.query(RawUpload)
               .filter(RawUpload.filename == upload.filename, RawUpload.uploaded_by == upload.uploaded_by,
                       RawUpload.id < upload.id, RawUpload.batch_id.isnot(None))
               .order_by(RawUpload.id.desc()).limit(10).all())
    from agents.transformation_agent.transformation_agent import standardize_column_name
    for prior in earlier:
        state = read_pipeline_state(f"pipe_{prior.batch_id}")
        when = prior.upload_time.strftime("%Y-%m-%d %H:%M UTC") if prior.upload_time else None
        profile = (state.get("review") or {}).get("profile")
        if profile and profile.get("schema"):
            return {**profile, "batch_id": prior.batch_id, "uploaded_at": when}
        preview = (((state.get("stages") or {}).get("intake") or {}).get("output") or {}).get("preview") or []
        if preview and isinstance(preview[0], dict):
            schema = {standardize_column_name(c): None for c in preview[0]}
            return {"schema": schema, "rows": None, "batch_id": prior.batch_id, "uploaded_at": when}
    return None


def _accepted_problems(db: Session, upload: Optional[RawUpload]) -> set:
    """
    (code, column) of the problems a person already accepted for earlier uploads of the same file: items
    they dismissed, or processed as they were without fixing anything.
    """
    if not upload or not upload.filename:
        return set()
    earlier = (db.query(ReviewItem)
               .filter(ReviewItem.filename == upload.filename, ReviewItem.user_email == upload.uploaded_by,
                       ReviewItem.batch_id != upload.batch_id, ReviewItem.status.in_(("dismissed", "resolved")))
               .order_by(ReviewItem.updated_at.desc()).limit(20).all())
    accepted = set()
    for item in earlier:
        if item.status == "resolved" and (item.resolved_by in (None, "Review Agent") or _load_json(item.edits_json)):
            continue
        accepted.update((i.get("code"), i.get("column")) for i in _load_json(item.issues_json))
    return accepted


def _skip_accepted_problems(db: Session, upload: Optional[RawUpload], review: dict):
    """
    Only files that still need a person go to Human Review: a high problem already accepted for this file
    stays in the process log as a note. Critical problems (the file was not processed) always go.
    """
    accepted = _accepted_problems(db, upload)
    if not accepted:
        return
    for issue in review["issues"]:
        if issue["severity"] == "high" and (issue.get("code"), issue.get("column")) in accepted:
            issue["accepted_before"] = True
    if review["kind"] == "needs_decision" and all(i.get("accepted_before") for i in review["issues"] if i["severity"] == "high"):
        review["required"], review["kind"] = False, "clear"


def review_run(batch_id: str, raw_path: Optional[str], final_state: Optional[dict] = None, error: Optional[str] = None) -> Optional[dict]:
    """
    Runs the Review Agent on a finished (or crashed) run and records the result in the run state, so
    the process log lists every problem. Only runs with a critical or high problem go to the review
    queue; a re-run without one closes the open review item of its batch.
    """
    from agents.review_agent.review_agent import ReviewAgent
    from backend.database.repository import log_agent_decision

    pipeline_id = f"pipe_{batch_id}"
    final_state = final_state or {}
    state = read_pipeline_state(pipeline_id)
    stages = state.get("stages") or {}
    failed_stage = next((STAGE_NAMES.get(sid, sid) for sid, s in stages.items() if s.get("status") == "failed"), None)
    clean_path = _stage_output(state, "transformation").get("clean_dataset_path")
    history = final_state.get("transformation_history") or \
        ((stages.get("transformation") or {}).get("metadata") or {}).get("transformation_history") or []

    db = SessionLocal()
    try:
        upload = db.query(RawUpload).filter(RawUpload.batch_id == batch_id).first()
        agent = ReviewAgent()
        review = agent.run(
            raw_path, clean_path,
            transformation_history=history,
            validation_results=final_state.get("validation_results") or {},
            pipeline_status=final_state.get("pipeline_status"),
            error=error or state.get("error"),
            failed_stage=failed_stage,
            previous=_previous_profile(db, upload),
            ml_repair=final_state.get("ml_repair") or state.get("ml_repair"),
        )
        review["checked_at"] = datetime.utcnow().isoformat()
        _skip_accepted_problems(db, upload, review)

        item = db.query(ReviewItem).filter(ReviewItem.batch_id == batch_id).first()
        # Edits made in the data editor before this run are written to its process log
        review["human_edits"] = _load_json(item.edits_json) if item else []
        set_pipeline_review(pipeline_id, review)

        issues = review["issues"]
        now = datetime.utcnow()
        approved_by = item.approved_by if item else None
        if item:
            item.approved_by = None
        if approved_by and review["kind"] != "not_processed":
            # The reviewer fixed what they wanted and sent the file to be processed: the run closes the item
            item.status = "resolved"
            item.kind = review["kind"]
            item.severity = review["severity"]
            item.issue_count = len(issues)
            item.issues_json = json.dumps(issues, default=str)
            item.resolved_by = approved_by
            item.resolved_at = now
            item.updated_at = now
            item.note = (f"Processed from Human Review on {now:%Y-%m-%d %H:%M} UTC"
                         + (f"; {plural(len(issues), 'remaining note')} {verb(len(issues))} in the process log." if issues else "."))
        elif review["required"]:
            if not item:
                item = ReviewItem(batch_id=batch_id)
                db.add(item)
            item.user_email = upload.uploaded_by if upload else None
            item.filename = upload.filename if upload else None
            item.status = "open"
            item.kind = review["kind"]
            item.severity = review["severity"]
            item.issue_count = len(issues)
            item.issues_json = json.dumps(issues, default=str)
            item.resolved_by = None
            item.resolved_at = None
            item.updated_at = now
        elif item and item.status == "open":
            item.status = "resolved"
            item.kind = "clear"
            item.severity = None
            item.issue_count = 0
            item.issues_json = "[]"
            item.resolved_by = agent.name
            item.resolved_at = now
            item.updated_at = now
            item.note = (f"Re-run on {now:%Y-%m-%d %H:%M} UTC no longer needs a human decision"
                         + (f" ({plural(len(issues), 'minor note')} {verb(len(issues))} in the process log)." if issues else "."))
        db.commit()

        if approved_by and review["kind"] != "not_processed":
            reasoning = f"Processed after Human Review, approved by {approved_by}; {plural(len(issues), 'note')} written to the process log."
        elif review["required"]:
            reasoning = (f"Sent to Human Review ({review['kind'].replace('_', ' ')}), {plural(len(issues), 'issue')}: "
                         + "; ".join(i["title"] for i in issues[:5]))
        elif issues:
            reasoning = f"No human decision needed; {plural(len(issues), 'minor note')} written to the process log."
        else:
            reasoning = "No problems found."
        log_agent_decision(db, batch_id=batch_id, agent_name=agent.name, task="Decide whether the run needs a human",
                           reasoning=reasoning, confidence=100.0, execution_time=review["execution_time"])
    finally:
        db.close()
    return review


def _hints(issues: list) -> list:
    """
    The AI's recommended fix for each problem that has one and needs no typed value, in the order they are
    safe to apply: fills and masks first, then row deletions, then removed columns. One fill per column.
    """
    hints, filled = [], set()
    for issue in issues:
        fix = next((f for f in issue.get("fixes") or [] if f.get("recommended") and not f.get("needs")), None)
        if not fix:
            continue
        op = fix["op"]
        if op.get("op") == "fill_missing":
            if op.get("column") in filled:
                continue
            filled.add(op.get("column"))
        hints.append({"label": fix["label"], "op": op, "issue": issue.get("title")})
    rank = {"delete_matching": 1, "drop_column": 2}
    return sorted(hints, key=lambda h: rank.get(h["op"].get("op"), 0))


def _serialize(item: ReviewItem, run_status: Optional[str], uploaded_at, raw_file: Optional[str]) -> dict:
    flagged_at = item.updated_at or item.created_at
    issues = _load_json(item.issues_json)
    return {
        "batch_id": item.batch_id,
        "filename": item.filename,
        "owner": item.user_email,
        "status": item.status,
        "kind": item.kind,
        "severity": item.severity,
        "issue_count": item.issue_count,
        "issues": issues,
        "hints": [{"label": h["label"], "issue": h["issue"]} for h in _hints(issues)],
        "edits": _load_json(item.edits_json),
        "note": item.note,
        "resolved_by": item.resolved_by,
        "resolved_at": item.resolved_at.isoformat() if item.resolved_at else None,
        "flagged_at": flagged_at.isoformat() if flagged_at else None,
        "uploaded_at": uploaded_at.isoformat() if uploaded_at else None,
        "run_status": run_status,
        "raw_file": raw_file,
        "editable": data_editor.is_editable(raw_file),
    }


def _items(db: Session, email: Optional[str], batch_ids: Optional[list] = None) -> list:
    """Review items visible to the caller (the administrator sees every account's), newest first."""
    query = db.query(ReviewItem)
    visible = _user_batch_filter(db, email)
    if visible is not None:
        query = query.filter(ReviewItem.batch_id.in_(visible or [""]))
    if batch_ids is not None:
        query = query.filter(ReviewItem.batch_id.in_(batch_ids or [""]))
    items = query.order_by(ReviewItem.updated_at.desc()).all()
    ids = [i.batch_id for i in items]
    statuses, uploads = {}, {}
    if ids:
        statuses = dict(db.query(PipelineLog.pipeline_id, PipelineLog.status)
                        .filter(PipelineLog.pipeline_id.in_([f"pipe_{b}" for b in ids])).all())
        uploads = {u.batch_id: u for u in db.query(RawUpload).filter(RawUpload.batch_id.in_(ids)).all()}
    out = []
    for item in items:
        upload = uploads.get(item.batch_id)
        out.append(_serialize(
            item, statuses.get(f"pipe_{item.batch_id}"), upload.upload_time if upload else None,
            _existing_raw_path(upload.uploaded_by, upload.filename) if upload else None,
        ))
    return out


@router.get("")
def list_review_items(status: str = Query("open", pattern="^(open|resolved|dismissed|all)$"), db: Session = Depends(get_db),
                      x_user_email: Optional[str] = Header(None)):
    """The review queue, filtered by status, with counts per status, kind and severity."""
    items = _items(db, x_user_email)
    open_items = [i for i in items if i["status"] == "open"]
    counts = {
        "open": len(open_items),
        "resolved": sum(i["status"] == "resolved" for i in items),
        "dismissed": sum(i["status"] == "dismissed" for i in items),
        "not_processed": sum(i["kind"] == "not_processed" for i in open_items),
        "needs_decision": sum(i["kind"] == "needs_decision" for i in open_items),
        "issues": sum(i["issue_count"] or 0 for i in open_items),
        "by_severity": {s: sum(i["severity"] == s for i in open_items) for s in ("critical", "high", "medium")},
    }
    return {"counts": counts, "items": items if status == "all" else [i for i in items if i["status"] == status]}


@router.get("/{batch_id}")
def get_review_item(batch_id: str, db: Session = Depends(get_db), x_user_email: Optional[str] = Header(None)):
    _require_batch_access(db, batch_id, x_user_email)
    items = _items(db, x_user_email, [batch_id])
    if not items:
        raise HTTPException(status_code=404, detail="This run has nothing waiting for review.")
    return items[0]


@router.post("/{batch_id}")
def decide_review_item(batch_id: str, req: ReviewDecisionRequest, db: Session = Depends(get_db),
                       x_user_email: Optional[str] = Header(None)):
    """Resolve (problem handled), dismiss (accept the data as it is) or reopen a review item, with an optional note."""
    _require_batch_access(db, batch_id, x_user_email)
    item = db.query(ReviewItem).filter(ReviewItem.batch_id == batch_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="This run has nothing waiting for review.")
    if req.action == "reopen":
        item.status, item.resolved_by, item.resolved_at = "open", None, None
    else:
        item.status = "resolved" if req.action == "resolve" else "dismissed"
        item.resolved_by = x_user_email
        item.resolved_at = datetime.utcnow()
    if req.note is not None:
        item.note = req.note.strip() or None
    db.commit()
    logger.info(f"Review item {batch_id} set to {item.status} by {x_user_email}")
    return _items(db, x_user_email, [batch_id])[0]


# ---------- Data editor ----------

def _original_path(owner: Optional[str], batch_id: str, filename: str) -> str:
    """Copy of the uploaded file taken before its first edit, so the reviewer can go back to it."""
    return get_user_path(owner, f"data/originals/{batch_id}_{filename}")


def _editable(db: Session, batch_id: str, email: Optional[str]) -> tuple:
    _require_batch_access(db, batch_id, email)
    item = db.query(ReviewItem).filter(ReviewItem.batch_id == batch_id).first()
    upload = db.query(RawUpload).filter(RawUpload.batch_id == batch_id).first()
    if not item or not upload:
        raise HTTPException(status_code=404, detail="Only files in Human Review can be edited here.")
    path = _existing_raw_path(upload.uploaded_by, upload.filename)
    if not path:
        raise HTTPException(status_code=404, detail="The uploaded file is no longer on disk. Upload it again.")
    return item, upload, path


def _refuse_while_running(db: Session, batch_id: str):
    if db.query(PipelineLog.status).filter(PipelineLog.pipeline_id == f"pipe_{batch_id}").scalar() == "Running":
        raise HTTPException(status_code=409, detail="The file is being processed right now. Edit it when the run has finished.")


def _load(path: str):
    try:
        return data_editor.load(path)
    except data_editor.EditError as e:
        raise HTTPException(status_code=422, detail=str(e))


@router.get("/{batch_id}/data")
def get_review_data(batch_id: str, offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=MAX_PAGE_ROWS),
                    filter: Optional[str] = None, db: Session = Depends(get_db), x_user_email: Optional[str] = Header(None)):
    """A page of the uploaded file's rows (optionally only those a problem refers to) with per-column counts."""
    item, upload, path = _editable(db, batch_id, x_user_email)
    df = _load(path)
    try:
        flt = json.loads(filter) if filter else None
        mask = data_editor.match_rows(df, flt)
    except (json.JSONDecodeError, KeyError, TypeError, data_editor.EditError) as e:
        raise HTTPException(status_code=400, detail=f"Invalid row filter: {e}")
    matched = df[mask]
    page = matched.iloc[offset:offset + limit]
    return {
        "batch_id": batch_id,
        "filename": upload.filename,
        "format": data_editor.file_kind(path),
        "version": data_editor.file_version(path),
        "columns": list(df.columns),
        "column_stats": data_editor.column_stats(df),
        "total": len(df),
        "matched": int(mask.sum()),
        "offset": offset,
        "limit": limit,
        "filter": flt,
        "filter_label": data_editor.describe_filter(flt),
        "rows": [{"row": int(i), "values": [str(v) for v in values]} for i, values in zip(page.index, page.values.tolist())],
        "has_original": os.path.isfile(_original_path(upload.uploaded_by, batch_id, upload.filename)),
        "edits": _load_json(item.edits_json),
    }


@router.post("/{batch_id}/data")
def edit_review_data(batch_id: str, req: DataEditRequest, db: Session = Depends(get_db), x_user_email: Optional[str] = Header(None)):
    """Applies the reviewer's edits to the uploaded file (a copy of the original is kept) and records them."""
    item, upload, path = _editable(db, batch_id, x_user_email)
    _refuse_while_running(db, batch_id)
    if req.version != data_editor.file_version(path):
        raise HTTPException(status_code=409, detail="The file changed since you opened it. Reload the data and make your change again.")
    df = _load(path)
    try:
        df, summaries = data_editor.apply_ops(df, req.ops)
    except (data_editor.EditError, KeyError, TypeError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not summaries:
        raise HTTPException(status_code=400, detail="There was nothing to change.")
    original = _original_path(upload.uploaded_by, batch_id, upload.filename)
    if not os.path.isfile(original):
        shutil.copy2(path, original)
    data_editor.save(df, path)

    edits = _load_json(item.edits_json)
    edits.append({"at": datetime.utcnow().isoformat(), "by": x_user_email, "changes": summaries})
    item.edits_json = json.dumps(edits)
    db.commit()
    logger.info(f"{x_user_email} edited {upload.filename} ({batch_id}): {'; '.join(summaries)}")
    return {"version": data_editor.file_version(path), "total": len(df), "changes": summaries, "edits": edits}


@router.post("/{batch_id}/accept-hints")
def accept_review_hints(batch_id: str, db: Session = Depends(get_db), x_user_email: Optional[str] = Header(None)):
    """
    Applies every fix the AI recommends to the uploaded file (a copy of the original is kept) and records
    them; the reviewer then processes the file so the pipeline cleans it. A hint that no longer applies
    (its column was removed by an earlier one) is skipped and reported.
    """
    item, upload, path = _editable(db, batch_id, x_user_email)
    _refuse_while_running(db, batch_id)
    hints = _hints(_load_json(item.issues_json))
    applied, skipped = [], []
    if hints:
        df = _load(path)
        for hint in hints:
            try:
                df, summaries = data_editor.apply_ops(df, [json.loads(json.dumps(hint["op"]))])
                applied.extend(summaries)
            except (data_editor.EditError, KeyError, TypeError, ValueError) as e:
                skipped.append(f"{hint['label']}: {e}")
        if applied:
            original = _original_path(upload.uploaded_by, batch_id, upload.filename)
            if not os.path.isfile(original):
                shutil.copy2(path, original)
            data_editor.save(df, path)
    edits = _load_json(item.edits_json)
    if applied:
        edits.append({"at": datetime.utcnow().isoformat(), "by": x_user_email, "changes": applied, "hints": True})
        item.edits_json = json.dumps(edits)
        db.commit()
        logger.info(f"{x_user_email} accepted the AI hints for {upload.filename} ({batch_id}): {'; '.join(applied)}")
    return {"applied": applied, "skipped": skipped, "version": data_editor.file_version(path), "edits": edits}


@router.post("/{batch_id}/data/revert")
def revert_review_data(batch_id: str, db: Session = Depends(get_db), x_user_email: Optional[str] = Header(None)):
    """Puts the file back as it was uploaded, before any edit."""
    item, upload, path = _editable(db, batch_id, x_user_email)
    _refuse_while_running(db, batch_id)
    original = _original_path(upload.uploaded_by, batch_id, upload.filename)
    if not os.path.isfile(original):
        raise HTTPException(status_code=404, detail="The file has not been edited, so there is nothing to undo.")
    shutil.copy2(original, path)
    os.remove(original)
    edits = _load_json(item.edits_json)
    edits.append({"at": datetime.utcnow().isoformat(), "by": x_user_email, "changes": ["Restored the file as it was uploaded"]})
    item.edits_json = json.dumps(edits)
    db.commit()
    return {"version": data_editor.file_version(path), "edits": edits}
