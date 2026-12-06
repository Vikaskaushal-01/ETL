"""
Tests of the incremental (CDC) load, Parquet input and output, the Prometheus metrics endpoint, rate limiting,
the audit log and the drift report.
"""
import pandas as pd
import pytest

from backend.utils import cdc
from ml_samples import clean_sales
from test_ml_repair import _run_pipeline, _state, pipeline_env  # noqa: F401 - shared pipeline fixture


def _storage(batch_id):
    return _state(batch_id)["stages"]["storage"]["output"]


# ---------------------------------------------------------------- change data capture (unit)

def test_detect_key_prefers_given_key_and_id_like_unique_columns():
    rows = [{"price": 1, "item_id": "a"}, {"price": 2, "item_id": "b"}]
    assert cdc.detect_key(rows) == "item_id"
    assert cdc.detect_key(rows, "price") == "price"
    assert cdc.detect_key([{"item_id": "a"}, {"item_id": "a"}]) is None  # not unique
    assert cdc.detect_key([{"price": 1}, {"price": 2}]) is None  # unique but not id-like


def test_row_hash_ignores_meta_fields_and_number_formatting():
    a = cdc.business_values({"id": "1", "qty": 2.0, "uploaded_by": "x", "is_repaired": True})
    b = cdc.business_values({"id": "1", "qty": 2, "uploaded_by": "y", "is_repaired": False})
    assert cdc.row_hash(a) == cdc.row_hash(b)
    assert cdc.watermark_column(["id", "sale_date", "updated_at"]) == "updated_at"
    assert cdc.watermark_column(["id", "sale_date"]) == "sale_date"


# ---------------------------------------------------------------- change data capture (pipeline)

def test_incremental_load_skips_unchanged_rows_and_reports_updates(pipeline_env):
    from fastapi.testclient import TestClient
    from backend.core.security import create_token
    from backend.main import app

    email = "cdc@example.com"
    first_df = clean_sales(80, seed=31, start_id=60001)
    first = _run_pipeline(email, first_df, "cdc_sales.csv")
    s1 = _storage(first)["cdc"]["summary"]
    assert s1["inserted"] == 80 and s1["updated"] == 0 and s1["unchanged"] == 0

    # same rows again: nothing changed, nothing is written
    again = _run_pipeline(email, first_df, "cdc_sales.csv")
    out = _storage(again)
    s2 = out["cdc"]["summary"]
    assert s2["unchanged"] == 80 and s2["inserted"] == 0 and s2["updated"] == 0
    assert out["rows_loaded"] == 80  # every row is still valid and staged
    sql_logs = (_state(again)["stages"]["storage"].get("metadata") or {}).get("sql_logs") or []
    assert any("80 unchanged rows skipped" in line for line in sql_logs), sql_logs

    # 3 rows change quantity (and total), 10 new rows arrive, 5 earlier rows are missing
    changed = first_df.iloc[5:].copy().reset_index(drop=True)
    for i in range(3):
        changed.at[i, "quantity"] = int(changed.at[i, "quantity"]) + 1
        changed.at[i, "total_price"] = round(changed.at[i, "quantity"] * changed.at[i, "unit_price"], 2)
    delta = pd.concat([changed, clean_sales(10, seed=32, start_id=61001)], ignore_index=True)
    third = _run_pipeline(email, delta, "cdc_sales.csv")
    diff = _storage(third)["cdc"]
    s3 = diff["summary"]
    assert (s3["inserted"], s3["updated"], s3["unchanged"], s3["not_in_delivery"]) == (10, 3, 72, 5)
    fields = diff["changes"][0]["fields"]
    assert set(fields) == {"quantity", "total_price"}
    assert fields["quantity"]["after"] == fields["quantity"]["before"] + 1
    assert diff["watermark"]["column"] == "sale_date" and diff["watermark"]["current"]

    client = TestClient(app)
    headers = {"Authorization": f"Bearer {create_token(email)}"}
    assert client.get(f"/api/v1/cdc/runs/{third}", headers=headers).json()["summary"]["updated"] == 3
    assert client.get(f"/api/v1/history/{third}/details", headers=headers).json()["cdc"]["summary"]["inserted"] == 10
    datasets = client.get("/api/v1/cdc/datasets", headers=headers).json()["datasets"]
    sales = next(d for d in datasets if d["dataset_key"] == "sales")
    assert sales["tracked_rows"] == 90 and sales["watermark"]["column"] == "sale_date"
    other = {"Authorization": f"Bearer {create_token('nobody@example.com')}"}
    assert client.get(f"/api/v1/cdc/runs/{third}", headers=other).status_code in (403, 404)
    assert client.delete("/api/v1/cdc/datasets/sales", headers=headers).json()["forgotten_rows"] == 90


# ---------------------------------------------------------------- drift report

def test_drift_report_is_stable_for_the_same_distribution():
    from ml import drift
    rep = drift.report(clean_sales(300, seed=1), clean_sales(300, seed=2))
    assert rep["level"] == "stable", rep["summary"]
    assert rep["domain_classifier"]["auc"] < drift.AUC_MODERATE
    assert {c["column"] for c in rep["columns"]} >= {"quantity", "unit_price", "city", "status"}
    assert "sale_id" not in {c["column"] for c in rep["columns"]}  # identifiers are not compared


def test_drift_report_explains_a_shift():
    from ml import drift
    cur = clean_sales(300, seed=3)
    cur["unit_price"] = cur["unit_price"] * 3
    cur["total_price"] = cur["quantity"] * cur["unit_price"]
    cur["city"] = "Atlantis"
    rep = drift.report(clean_sales(300, seed=1), cur)
    assert rep["level"] == "major"
    cols = {c["column"]: c for c in rep["columns"]}
    assert cols["unit_price"]["level"] == "major" and cols["unit_price"]["ks_pvalue"] < 0.001
    assert cols["city"]["unseen_share"] == 1.0 and cols["city"]["unseen_examples"] == ["Atlantis"]
    assert rep["domain_classifier"]["auc"] > drift.AUC_MAJOR
    assert rep["domain_classifier"]["drivers"][0]["column"] in ("unit_price", "total_price", "city")
    assert drift.report(cur.head(5), cur) is None  # too few rows to compare


def test_pipeline_records_a_drift_report_and_serves_it(pipeline_env):
    from fastapi.testclient import TestClient
    from backend.core.security import create_token
    from backend.main import app
    email = "drift@example.com"
    _run_pipeline(email, clean_sales(120, seed=41, start_id=70001), "drift_sales.csv")
    shifted = clean_sales(120, seed=42, start_id=71001)
    shifted["quantity"] = shifted["quantity"] + 20
    shifted["total_price"] = (shifted["quantity"] * shifted["unit_price"]).round(2)
    batch = _run_pipeline(email, shifted, "drift_sales.csv")
    rep = _state(batch)["ml_repair"]["drift_report"]
    assert rep["level"] == "major" and "quantity" in rep["summary"]
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {create_token(email)}"}
    served = client.get(f"/api/v1/ml/drift/{batch}", headers=headers).json()
    assert served["report"]["level"] == "major"
    recomputed = client.get(f"/api/v1/ml/drift/{batch}?recompute=true", headers=headers)
    assert recomputed.status_code == 200 and recomputed.json()["report"]["columns"]


# ---------------------------------------------------------------- parquet

def test_parquet_upload_runs_and_writes_a_parquet_copy(pipeline_env):
    import os
    import uuid
    from backend.api.pipeline import run_langgraph_pipeline
    from backend.database.mysql import SessionLocal
    from backend.database.repository import create_raw_upload
    from backend.utils.account_utils import get_user_path
    from backend.utils.file_utils import read_dataset
    email = "parquet@example.com"
    batch_id = f"batch_{uuid.uuid4().hex[:8]}"
    raw = get_user_path(email, "data/raw/pq_sales.parquet")
    clean_sales(60, seed=51, start_id=80001).to_parquet(raw, index=False)
    assert len(read_dataset(raw, nrows=10)) == 10
    db = SessionLocal()
    try:
        create_raw_upload(db, "pq_sales.parquet", "test", "parquet", batch_id=batch_id, uploaded_by=email)
    finally:
        db.close()
    run_langgraph_pipeline(raw, batch_id, f"pipe_{batch_id}")
    assert _storage(batch_id)["rows_loaded"] == 60
    clean_dir = os.path.dirname(get_user_path(email, "cleaned data/x.txt"))
    copies = [f for f in os.listdir(clean_dir) if f.endswith(".parquet")]
    assert copies, os.listdir(clean_dir)
    assert len(pd.read_parquet(os.path.join(clean_dir, copies[0]))) == 60


# ---------------------------------------------------------------- metrics, rate limiting, audit log

@pytest.fixture()
def api(pipeline_env):
    from fastapi.testclient import TestClient
    from backend.core import metrics, ratelimit
    from backend.main import app
    ratelimit.limiter.reset()
    metrics.reset()
    return TestClient(app)


def _auth(email):
    from backend.core.security import create_token
    return {"Authorization": f"Bearer {create_token(email)}"}


def test_prometheus_metrics(api, monkeypatch):
    h = _auth("metrics@example.com")
    assert api.get("/api/v1/history", headers=h).status_code == 200
    api.get("/api/v1/history/batch_doesnotexist/details", headers=h)
    text = api.get("/metrics").text
    assert "# TYPE etl_http_requests_total counter" in text
    assert 'etl_http_requests_total{method="GET",route="/api/v1/history",status="200"} 1' in text
    # path parameters stay templates: ids never become label values
    assert "batch_doesnotexist" not in text and "/api/v1/history/{batch_id}/details" in text
    assert 'etl_http_request_duration_seconds_bucket{method="GET",route="/api/v1/history",le="+Inf"} 1' in text
    assert "# TYPE etl_pipeline_runs gauge" in text and "etl_data_quality_score_avg" in text
    monkeypatch.setenv("METRICS_TOKEN", "s3cret")
    assert api.get("/metrics").status_code == 401
    assert api.get("/metrics", headers={"Authorization": "Bearer s3cret"}).status_code == 200


def test_rate_limit_returns_429_with_retry_after(api, monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_PER_MINUTE", "5")
    h = _auth("limited@example.com")
    codes = [api.get("/api/v1/history", headers=h).status_code for _ in range(7)]
    assert codes[:5] == [200] * 5 and codes[5:] == [429, 429]
    r = api.get("/api/v1/history", headers=h)
    assert r.status_code == 429 and int(r.headers["retry-after"]) >= 1 and r.headers["x-ratelimit-remaining"] == "0"
    # buckets are per account: someone else is not affected
    assert api.get("/api/v1/history", headers=_auth("other@example.com")).status_code == 200
    assert "etl_rate_limited_total 3" in api.get("/metrics").text


def test_login_attempts_are_limited_per_address(api, monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_AUTH_PER_MINUTE", "3")
    codes = [api.post("/api/v1/auth/login", json={"username": "nobody@example.com", "password": "wrong"}).status_code
             for _ in range(4)]
    assert codes[:3] == [401] * 3 or all(c in (400, 401, 403) for c in codes[:3]), codes
    assert codes[3] == 429


def test_audit_log_records_changes_and_is_scoped_per_account(api):
    from backend.core import audit
    email = "auditor@example.com"
    h = _auth(email)
    api.delete("/api/v1/history/batch_nothere", headers=h)
    api.post("/api/v1/auth/login", json={"username": email, "password": "wrong"})
    api.get("/api/v1/history", headers=h)  # reads are not audited
    audit.flush()
    data = api.get("/api/v1/audit", headers=h).json()
    actions = [e["action"] for e in data["entries"]]
    assert "DELETE /history/{batch_id}" in actions, actions
    entry = next(e for e in data["entries"] if e["action"] == "DELETE /history/{batch_id}")
    assert entry["actor"] == email and entry["resource"] == "batch_nothere" and entry["status"] == 404
    assert entry["auth_method"] == "session"
    assert not any(a.startswith("GET /history") and "export" not in a for a in actions)
    # another account sees none of it; the administrator sees it
    assert api.get("/api/v1/audit", headers=_auth("stranger@example.com")).json()["total"] == 0
    admin = api.get("/api/v1/audit", params={"actor": email}, headers=_auth("admin@controlai.net")).json()
    assert admin["scope"] == "all accounts" and admin["total"] >= 1
    failed_logins = api.get("/api/v1/audit", params={"action": "auth/login"}, headers=_auth("admin@controlai.net")).json()
    assert failed_logins["total"] >= 1 and failed_logins["entries"][0]["actor"] is None
    csv_text = api.get("/api/v1/audit/export.csv", headers=h).text
    assert csv_text.startswith("id,at,actor") and "DELETE /history/{batch_id}" in csv_text


def test_api_key_lookups_are_cached_and_revocation_is_immediate(api):
    h = _auth("keys@example.com")
    created = api.post("/api/v1/auth/api-keys", json={"name": "ci"}, headers=h).json()
    secret = created.get("key") or created.get("api_key") or created.get("secret")
    assert secret, created
    for _ in range(3):
        assert api.get("/api/v1/history", headers={"X-API-Key": secret}).status_code == 200
    keys = api.get("/api/v1/auth/api-keys", headers=h).json()
    listing = keys.get("keys", keys) if isinstance(keys, dict) else keys
    key = next(k for k in listing if k["name"] == "ci")
    assert api.delete(f"/api/v1/auth/api-keys/{key['id']}", headers=h).status_code == 200
    assert api.get("/api/v1/history", headers={"X-API-Key": secret}).status_code == 401
    from backend.core import audit
    audit.flush()
    entries = api.get("/api/v1/audit", headers=h).json()["entries"]
    assert any(e["action"].startswith("POST /auth/api-keys") for e in entries)


def test_late_rows_only_count_for_change_tracking_columns(pipeline_env):
    from backend.database.mysql import SessionLocal
    rows = [{"item_id": f"I{i}", "updated_at": f"2026-01-{10 + i:02d} 00:00:00", "sale_date": f"2025-0{1 + i}-01"} for i in range(3)]
    db = SessionLocal()
    try:
        first = cdc.compare(db, "late@example.com", "late_items", rows)
        cdc.commit(db, "late@example.com", "late_items", first, "b1")
        db.commit()
        late = [{"item_id": "I9", "updated_at": "2026-01-01 00:00:00", "sale_date": "2024-01-01"}]
        diff = cdc.compare(db, "late@example.com", "late_items", late)
        assert diff["watermark"]["column"] == "updated_at" and diff["watermark"]["change_tracking"]
        assert diff["summary"]["late_rows"] == 1
        biz = cdc.compare(db, "late@example.com", "late_items_biz", [{k: v for k, v in r.items() if k != "updated_at"} for r in rows])
        assert biz["watermark"]["column"] == "sale_date" and not biz["watermark"]["change_tracking"]
        assert biz["summary"]["late_rows"] == 0
    finally:
        db.rollback()
        db.close()


def test_re_sent_rows_do_not_hide_drift_in_new_rows():
    from ml import drift
    first = clean_sales(150, seed=61, start_id=90001)
    new = clean_sales(40, seed=62, start_id=91001)
    new["unit_price"] = new["unit_price"] * 2.5
    new["total_price"] = (new["quantity"] * new["unit_price"]).round(2)
    delivery = pd.concat([first.iloc[10:], new], ignore_index=True)  # 140 rows re-sent + 40 new
    assert drift.report(first, delivery, overlap="keep")["level"] == "stable"  # diluted by the re-sent rows
    rep = drift.report(first, delivery)
    assert rep["level"] == "major" and rep["overlap_rows"] == 140 and rep["current_rows"] == 40
    same = drift.report(first, first.copy())
    assert same["level"] == "stable" and same["columns"] == [] and "too few" in same["summary"]
    # the training pool is stored as text ("34.0"); re-sent rows must still be recognised
    as_text = drift.report(first.astype(str), delivery)
    assert as_text["overlap_rows"] == 140 and as_text["level"] == "major"
