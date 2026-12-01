"""
Tests of the trained ML data-repair model and its pipeline integration, on a messy sales file with
typos, mixed date formats, bad numbers, missing and duplicate keys, orphan foreign keys, outliers,
impossible values, a shifted row and an empty row (tests/ml_samples.py builds it).
"""
import json
import os
import shutil
import uuid

import pandas as pd
import pytest

from ml import registry
from ml import train as trainer
from ml.evaluate import evaluate
from ml.model import DataRepairModel
from ml_samples import clean_sales, messy_sales

PARENTS = {"order_id": {f"ORD-{n:04d}" for n in range(1, 61)}}


@pytest.fixture(scope="module")
def model():
    return DataRepairModel().fit(clean_sales(400), primary_key="sale_id", foreign_keys=["order_id"], dataset_type="sales")


@pytest.fixture(scope="module")
def repaired(model):
    messy, truth = messy_sales()
    out, log = model.repair(messy, {"parent_keys": PARENTS})
    return messy, truth, out, log


def _entry(log, row_index, column):
    return next((e for e in log if e["row"] == row_index + 1 and e["column"] == column), None)


# ---------------------------------------------------------------- the model

def test_model_learns_the_dataset(model):
    s = model.summary()
    assert s["primary_key"] == "sale_id" and s["foreign_keys"] == ["order_id"]
    assert "total_price = quantity * unit_price" in s["relations"]
    kinds = {c: v["kind"] for c, v in s["columns"].items()}
    assert kinds["quantity"] == "integer" and kinds["unit_price"] == "numeric"
    assert kinds["sale_date"] == "date" and kinds["city"] == "categorical"
    assert s["isolation_forest"] and s["column_classifier"]
    assert s["columns"]["unit_price"]["predictor"] == "reg" and s["columns"]["unit_price"]["predictor_quality"] > 0.9


def test_typos_formats_and_values_are_repaired(repaired):
    messy, truth, out, log = repaired
    for (i, col), true_value in truth.items():
        got = out.at[i, col]
        if isinstance(true_value, (int, float)):
            assert float(got) == pytest.approx(float(true_value), rel=1e-6), (i, col, got, true_value)
        else:
            assert str(got) == str(true_value), (i, col, got, true_value)


def test_specific_repair_methods(repaired):
    _, _, out, log = repaired
    assert _entry(log, 9, "unit_price")["method"] == "format"           # "$70.25"
    assert _entry(log, 13, "sale_date")["method"] == "format"           # "20 Sep 2025"
    assert _entry(log, 29, "status")["method"] == "fuzzy"               # e.g. "Shiped"
    assert _entry(log, 23, "quantity")["method"] == "anomaly"           # negative quantity
    assert _entry(log, 25, "unit_price")["method"] == "anomaly"         # outlier x1000
    assert _entry(log, 27, "total_price")["method"] == "predictor"      # relation broken
    assert _entry(log, 17, "unit_price")["method"] == "predictor"       # missing
    assert float(out.at[27, "total_price"]) == pytest.approx(float(out.at[27, "quantity"]) * float(out.at[27, "unit_price"]))


def test_keys_are_repaired(model, repaired):
    messy, _, out, log = repaired
    assert out["sale_id"].notna().iloc[:-1].all()
    assert not out["sale_id"].iloc[:-1].duplicated().any()
    missing = _entry(log, 33, "sale_id")
    dup = _entry(log, 35, "sale_id")
    assert missing["method"] == "key" and "surrogate" in missing["action"]
    assert dup["method"] == "key" and "duplicate" in dup["action"]
    # the surrogate key is deterministic: the same row gets the same key again
    again = model.repair(messy, {"parent_keys": PARENTS})[0]
    assert again.at[33, "sale_id"] == out.at[33, "sale_id"]
    # orphan foreign keys: a typo is matched to the closest parent, an unknown key gets a placeholder parent
    assert out.at[37, "order_id"].startswith("ORD-") and _entry(log, 37, "order_id")["method"] == "key"
    placeholder = _entry(log, 39, "order_id")
    assert placeholder and "auto_created" in placeholder["action"] and out.at[39, "order_id"] == "ORD-9999"


def test_shifted_row_is_realigned(repaired):
    messy, _, out, log = repaired
    clean = clean_sales(240, seed=2, start_id=5001)
    for col in ["quantity", "unit_price", "total_price", "city", "country", "status"]:
        assert str(out.at[41, col]) == str(clean.at[41, col]), col
    assert out.at[41, "product_id"] == clean.at[41, "product_id"]  # predicted from the realigned unit price
    assert any(e["row"] == 42 and e["method"] == "anomaly" and "wrong column" in e["action"] for e in log)


def test_true_duplicates_are_merged(model):
    df = clean_sales(20, seed=5, start_id=7001).astype(object)
    df.loc[len(df)] = df.loc[3].copy()
    df.at[len(df) - 1, "city"] = None   # same key, nothing conflicting: one row with the values of both
    df.at[3, "status"] = None
    out, log = model.repair(df)
    assert len(out) == 20
    merged = [e for e in log if e["action"].startswith("true duplicate")]
    assert len(merged) == 1 and merged[0]["row"] == 4
    assert out.at[3, "status"] == df.at[len(df) - 1, "status"]


def test_every_change_is_logged_with_confidence(repaired):
    messy, _, out, log = repaired
    assert log
    for e in log:
        assert set(("row", "column", "original", "repaired", "method", "action", "confidence")) <= set(e)
        assert e["method"] in ("anomaly", "format", "fuzzy", "imputer", "predictor", "key")
        assert 0.0 <= e["confidence"] <= 1.0
    # every changed cell has a log entry
    logged = {(e["row"] - 1, e["column"]) for e in log}
    for col in messy.columns:
        for i in range(len(messy) - 1):
            a, b = messy.at[i, col], out.at[i, col]
            if not _same_value(a, b):
                assert (i, col) in logged, (i, col, a, b)


def _same_value(a, b) -> bool:
    """Same value in the input and output (a number may come back as a float, e.g. '7' and 7.0)."""
    if pd.isna(a) or pd.isna(b):
        return bool(pd.isna(a) and pd.isna(b))
    try:
        return float(a) == float(b)
    except (TypeError, ValueError):
        return str(a) == str(b)


def test_clean_data_passes_through_unchanged(model):
    clean = clean_sales(300, seed=9, start_id=9001)
    out, log = model.repair(clean)
    assert log == []
    pd.testing.assert_frame_equal(out.reset_index(drop=True), clean, check_dtype=False)


def test_empty_row_is_left_unrecoverable(repaired):
    _, _, out, log = repaired
    last = len(out) - 1
    assert out.iloc[last].isna().all()
    assert not any(e["row"] == last + 1 for e in log)


def test_repair_accuracy_on_injected_errors(model):
    metrics = evaluate(model, clean_sales(300, seed=11, start_id=20001))
    assert metrics["injected_errors"] >= 50
    assert metrics["accuracy"] >= 0.85, metrics
    assert metrics["false_change_rate"] <= 0.005, metrics
    for kind in ("typo", "case", "format", "date_format", "negative", "outlier"):
        assert metrics["by_error_type"][kind]["accuracy"] >= 0.9, (kind, metrics)


def test_detect_does_not_change_the_data(model):
    messy, truth = messy_sales()
    before = messy.copy()
    issues = model.detect(messy, {"parent_keys": PARENTS})
    assert any(i["column"] == "status" and i["suggestion"] == truth[(29, "status")] for i in issues)
    pd.testing.assert_frame_equal(messy, before)


# ---------------------------------------------------------------- training and registry

def test_train_saves_a_versioned_model(tmp_path, monkeypatch):
    monkeypatch.setenv("ML_MODELS_DIR", str(tmp_path / "models"))
    messy, _ = messy_sales()
    meta = trainer.train("owner@example.com", "sales", messy, "sale_id", ["order_id"], reason="test")
    assert meta["version"] == 1 and meta["rows_used"] >= 150
    assert meta["metrics"]["accuracy"] >= 0.8
    path = tmp_path / "models" / "owner_example_com" / "sales"
    assert (path / "v1.joblib").is_file() and (path / "v1.json").is_file()
    saved = json.loads((path / "v1.json").read_text(encoding="utf-8"))
    assert {"version", "trained_at", "rows_used", "accuracy", "metrics"} <= set(saved)
    # clean rows only: the rows with the injected problems are not in the training pool
    pool = registry.load_pool("owner@example.com", "sales")
    assert messy.at[29, "status"] not in set(pool["status"]) and "abc" not in set(pool["quantity"].astype(str))
    meta2 = trainer.train("owner@example.com", "sales", reason="retrain")
    assert meta2["version"] == 2 and registry.active_version("owner@example.com", "sales") == 2
    registry.rollback("owner@example.com", "sales", 1)
    model, m = registry.load("owner@example.com", "sales")
    assert m["version"] == 1 and isinstance(model, DataRepairModel)


def test_select_clean_rows_excludes_problem_rows():
    messy, truth = messy_sales()
    mask = trainer.select_clean_rows(messy, "sale_id", ["order_id"])
    bad_rows = {i for i, _ in truth} | {33, 34, 35, 41, len(messy) - 1}
    assert not mask.iloc[sorted(bad_rows)].any()
    assert mask.sum() >= 0.8 * len(messy)


# ---------------------------------------------------------------- the pipeline (LangGraph, storage, undo, API)

@pytest.fixture(scope="module")
def pipeline_env(tmp_path_factory):
    """Database, account folder and parent orders for end-to-end pipeline runs."""
    tmp = tmp_path_factory.mktemp("pipeline")
    os.environ["ML_MODELS_DIR"] = str(tmp / "models")
    import backend.main  # noqa: F401 - creates the tables
    from backend.utils import account_utils
    from backend.database.mysql import SessionLocal
    from sqlalchemy import text
    account_utils.ACCOUNTS_ROOT = str(tmp / "Accounts")
    db = SessionLocal()
    try:
        db.execute(text("INSERT OR IGNORE INTO customers (customer_id, customer_name) VALUES ('CUST_DEFAULT', 'Default')"))
        for n in range(1, 61):
            db.execute(text("INSERT OR IGNORE INTO orders (order_id, customer_id, status, total_amount) VALUES (:o, 'CUST_DEFAULT', 'Paid', 1)"),
                       {"o": f"ORD-{n:04d}"})
        db.commit()
    finally:
        db.close()
    return tmp


def _run_pipeline(email: str, df: pd.DataFrame, filename: str) -> str:
    from backend.api.pipeline import run_langgraph_pipeline
    from backend.database.mysql import SessionLocal
    from backend.database.repository import create_raw_upload
    from backend.utils.account_utils import get_user_path
    batch_id = f"batch_{uuid.uuid4().hex[:8]}"
    raw = get_user_path(email, f"data/raw/{filename}")
    df.to_csv(raw, index=False)
    db = SessionLocal()
    try:
        create_raw_upload(db, filename, "test", "csv", batch_id=batch_id, uploaded_by=email)
    finally:
        db.close()
    run_langgraph_pipeline(raw, batch_id, f"pipe_{batch_id}")
    return batch_id


def _state(batch_id):
    from backend.api.pipeline import read_pipeline_state
    return read_pipeline_state(f"pipe_{batch_id}")


def test_pipeline_repairs_rows_instead_of_rejecting_them(pipeline_env):
    from backend.database.mysql import SessionLocal
    from backend.database.models import RepairLog
    from sqlalchemy import text
    email = "ml_e2e@example.com"
    messy, messy_truth = messy_sales()
    raw_copy = messy.copy()
    batch_id = _run_pipeline(email, messy, "messy_sales.csv")
    state = _state(batch_id)
    assert state["status"] != "Failed", state.get("error")
    assert state["stages"]["ml_repair"]["status"] == "completed"
    storage = state["stages"]["storage"]["output"]
    # only the completely empty row is rejected; every other bad row is repaired and stored
    assert storage["rows_rejected"] == 1
    assert storage["rows_loaded"] == len(messy) - 1
    assert storage["rows_repaired"] >= 15
    summary = state["ml_repair"]
    assert summary["trained_now"] and summary["model_version"] == 1 and summary["cells_repaired"] >= 20

    db = SessionLocal()
    try:
        entries = db.query(RepairLog).filter(RepairLog.batch_id == batch_id).all()
        assert len(entries) == summary["cells_repaired"] + len(summary["auto_created_parents"])
        rejected = db.execute(text("SELECT COUNT(*) FROM staging_sales WHERE batch_id = :b AND validation_status = 'Rejected'"), {"b": batch_id}).scalar()
        repaired_rows = db.execute(text("SELECT COUNT(*) FROM staging_sales WHERE batch_id = :b AND is_repaired = 1"), {"b": batch_id}).scalar()
        assert rejected == 1 and repaired_rows == storage["rows_repaired"]
        # "$70.25" in unit_price is stored as the number, and the row is flagged as repaired
        fixed = db.execute(text("SELECT unit_price, is_repaired, repair_confidence FROM sales WHERE sale_id = :k"),
                           {"k": messy.at[9, "sale_id"]}).first()
        assert fixed[0] == pytest.approx(messy_truth[(9, "unit_price")]) and fixed[1] and 0 < fixed[2] <= 1
        clean_row = db.execute(text("SELECT is_repaired FROM sales WHERE sale_id = :k"), {"k": messy.at[0, "sale_id"]}).scalar()
        assert not clean_row
    finally:
        db.close()
    # the raw upload is never modified
    from backend.utils.account_utils import get_user_path
    pd.testing.assert_frame_equal(pd.read_csv(get_user_path(email, "data/raw/messy_sales.csv")),
                                  pd.read_csv(pd.io.common.StringIO(raw_copy.to_csv(index=False))))
    # reports and lineage show the repairs
    report = json.load(open(state["stages"]["report"]["output"]["json_path"], encoding="utf-8"))
    assert report["ml_repair"]["cells_repaired"] == summary["cells_repaired"]
    md = open(state["stages"]["report"]["output"]["markdown_path"], encoding="utf-8").read()
    assert "ML Data Repair" in md
    from backend.utils.lineage import build_lineage
    lineage = build_lineage(state, "messy_sales.csv", email)
    assert lineage["stats"]["ml_repaired"] >= 5
    _E2E["batch"] = batch_id
    _E2E["email"] = email


_E2E = {}


def test_low_confidence_repairs_go_to_human_review(pipeline_env):
    from backend.database.mysql import SessionLocal
    from backend.database.models import ReviewItem
    batch_id = _E2E.get("batch") or pytest.skip("end-to-end run did not happen")
    summary = _state(batch_id)["ml_repair"]
    review = _state(batch_id).get("review") or {}
    ml_issues = [i for i in review.get("issues", []) if i["category"] == "ML repair"]
    if summary["low_confidence"]:
        assert ml_issues and ml_issues[0]["severity"] == "high"
        db = SessionLocal()
        try:
            item = db.query(ReviewItem).filter(ReviewItem.batch_id == batch_id).first()
            assert item is not None and item.status == "open"
        finally:
            db.close()
    else:
        assert not ml_issues


def test_repairs_can_be_undone(pipeline_env):
    from backend.database.mysql import SessionLocal
    from backend.database.models import RepairLog
    from backend.utils.file_utils import read_dataset
    from ml import runtime
    from sqlalchemy import text
    batch_id = _E2E.get("batch") or pytest.skip("end-to-end run did not happen")
    negative = int(messy_sales()[0].at[23, "quantity"])
    db = SessionLocal()
    try:
        sign = db.query(RepairLog).filter(RepairLog.batch_id == batch_id, RepairLog.column_name == "quantity",
                                          RepairLog.original_value == str(negative)).first()
        key = db.query(RepairLog).filter(RepairLog.batch_id == batch_id, RepairLog.column_name == "sale_id",
                                         RepairLog.action.like("missing primary key%")).first()
        sign_id, sign_key, sign_row = sign.id, sign.row_key, sign.row_number
        key_id, surrogate = key.id, key.row_key
        assert db.execute(text("SELECT quantity FROM sales WHERE sale_id = :k"), {"k": sign_key}).scalar() == -negative
    finally:
        db.close()
    result = runtime.undo(batch_id, [sign_id, key_id], by="tester")
    assert result["undone"] == 2
    db = SessionLocal()
    try:
        # production, staging and the cleaned file hold the original value again
        assert db.execute(text("SELECT quantity FROM sales WHERE sale_id = :k"), {"k": sign_key}).scalar() == negative
        assert str(db.execute(text("SELECT quantity FROM staging_sales WHERE batch_id = :b AND `row_number` = :r"),
                              {"b": batch_id, "r": sign_row}).scalar()) == str(negative)
        # a surrogate primary key cannot be restored: the row leaves production and is marked Rejected
        assert db.execute(text("SELECT COUNT(*) FROM sales WHERE sale_id = :k"), {"k": surrogate}).scalar() == 0
        entry = db.query(RepairLog).filter(RepairLog.id == sign_id).first()
        assert entry.undone and entry.undone_by == "tester"
    finally:
        db.close()
    clean = read_dataset(_state(batch_id)["stages"]["transformation"]["output"]["clean_dataset_path"])
    assert int(clean.at[sign_row - 1, "quantity"]) == negative
    assert runtime.undo(batch_id, [sign_id])["undone"] == 0  # already undone


def test_repair_api_endpoints(pipeline_env):
    from fastapi.testclient import TestClient
    from backend.main import app
    from backend.core.security import create_token
    batch_id = _E2E.get("batch") or pytest.skip("end-to-end run did not happen")
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {create_token(_E2E['email'])}"}
    data = client.get(f"/api/v1/repairs/{batch_id}", headers=headers).json()
    assert data["total"] >= 20 and data["undone"] == 2 and data["entries"][0]["method"]
    csv_text = client.get(f"/api/v1/repairs/{batch_id}.csv", headers=headers).text
    assert csv_text.startswith("id,row,row_key,column,original,repaired,method")
    details = client.get(f"/api/v1/history/{batch_id}/details", headers=headers).json()
    assert details["repairs"]["counts"]["undone"] == 2
    models = client.get("/api/v1/ml/models", headers=headers).json()
    assert models["models"][0]["dataset_type"] == "sales" and models["models"][0]["active_version"] == 1
    trained = client.post("/api/v1/ml/train", json={"dataset_type": "sales"}, headers=headers).json()
    assert trained["trained"][0]["version"] == 2
    rolled = client.post("/api/v1/ml/models/sales/rollback", json={"version": 1}, headers=headers).json()
    assert rolled["active_version"] == 1
    undo_all = client.post(f"/api/v1/repairs/{batch_id}/undo", json={}, headers=headers).json()
    assert undo_all["undone"] == data["total"] - 2
    other = {"Authorization": f"Bearer {create_token('someone_else@example.com')}"}
    assert client.get(f"/api/v1/repairs/{batch_id}", headers=other).status_code == 404


def test_clean_file_runs_through_the_pipeline_unchanged(pipeline_env):
    from backend.database.mysql import SessionLocal
    from backend.database.models import RepairLog
    email = "ml_clean@example.com"
    first = _run_pipeline(email, clean_sales(200, seed=21, start_id=30001), "sales_clean.csv")
    assert _state(first)["ml_repair"]["cells_repaired"] == 0
    batch_id = _run_pipeline(email, clean_sales(150, seed=22, start_id=40001), "sales_clean.csv")
    state = _state(batch_id)
    assert state["ml_repair"]["trained_now"] is False and state["ml_repair"]["cells_repaired"] == 0
    assert state["stages"]["storage"]["output"]["rows_rejected"] == 0
    assert state["stages"]["storage"]["output"]["rows_repaired"] == 0
    db = SessionLocal()
    try:
        assert db.query(RepairLog).filter(RepairLog.batch_id == batch_id).count() == 0
    finally:
        db.close()


def test_fail_contract_still_wins_over_repairs(pipeline_env):
    from backend.database.mysql import SessionLocal
    from backend.database.models import DataContract
    email = "ml_contract@example.com"
    db = SessionLocal()
    try:
        db.add(DataContract(user_email=email, name="max rows", dataset_pattern="*.csv", enabled=True,
                            rules_json=json.dumps([{"type": "row_count_max", "params": {"value": 10}, "action": "fail"}])))
        db.commit()
    finally:
        db.close()
    messy, _ = messy_sales()
    batch_id = _run_pipeline(email, messy, "contract_sales.csv")
    state = _state(batch_id)
    assert state["status"] == "Failed"
    assert state["stages"]["storage"]["status"] == "waiting"  # nothing was loaded


def test_ml_switch_off_keeps_the_old_behaviour(pipeline_env, monkeypatch):
    monkeypatch.setenv("ML_REPAIR_ENABLED", "false")
    messy, _ = messy_sales()
    batch_id = _run_pipeline("ml_off@example.com", messy, "off_sales.csv")
    state = _state(batch_id)
    assert state["status"] != "Failed", state.get("error")
    assert state["stages"]["storage"]["output"]["rows_rejected"] > 1  # bad rows are rejected as before
    assert not state.get("ml_repair")
