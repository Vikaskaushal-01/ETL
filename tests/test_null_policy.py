"""Missing-value policy: each column's blanks are handled by what they mean."""
import numpy as np
import pandas as pd
import pytest

from agents.review_agent.review_agent import ReviewAgent
from agents.transformation_agent.transformation_agent import TransformationAgent
from backend.utils import data_editor, null_policy


def _orders(n=120, seed=1):
    rng = np.random.default_rng(seed)
    product = rng.choice(["A", "B", "C"], n)
    price = pd.Series(product).map({"A": 10, "B": 25, "C": 40})
    qty = rng.choice([1, 1, 2], n)
    df = pd.DataFrame({
        "order_id": [f"O{i}" for i in range(n)], "product": product, "quantity": qty, "unit_price": price,
        "total_price": qty * price, "discount": rng.choice([5, 10], n), "delivered_at": "2024-02-01",
        "order_date": "2024-01-05", "rating": rng.integers(1, 6, n), "notes": "ok", "region": rng.choice(["N", "S"], n),
        "is_gift": "Yes", "mystery": rng.normal(50, 10, n),
    }).astype(object)
    for col in df.columns[1:]:
        df.loc[rng.choice(n, 12, replace=False), col] = None
    return df.infer_objects()


@pytest.mark.parametrize("col, role, strategy", [
    ("product", "category", "value"),
    ("quantity", "quantity", "value"),
    ("unit_price", "amount", "group_median"),
    ("discount", "zero_default", "value"),
    ("delivered_at", "event_date", "keep"),
    ("order_date", "date", "keep"),
    ("rating", "measurement", "keep"),
    ("notes", "free_text", "keep"),
    ("region", "category", "value"),
    ("is_gift", "flag", "value"),
    ("mystery", "number", "median"),
])
def test_roles_and_strategies(col, role, strategy):
    decision = null_policy.plan_nulls(_orders())[col]
    assert (decision["role"], decision["strategy"]) == (role, strategy)
    assert decision["reason"]


def test_fill_values_follow_meaning():
    plan = null_policy.plan_nulls(_orders())
    assert plan["discount"]["value"] == 0
    assert plan["quantity"]["value"] == 1
    assert plan["is_gift"]["value"] == "No"
    assert plan["region"]["value"] == null_policy.UNKNOWN
    assert plan["unit_price"]["group_by"] == "product"
    assert plan["delivered_at"].get("meaningful") and not plan["order_date"].get("meaningful")


def test_derived_column_is_recomputed():
    df = _orders()
    plan = null_policy.plan_nulls(df)
    assert null_policy.formula_text(plan["total_price"]["formula"]) == "quantity * unit_price"
    for decision in plan.values():
        null_policy.apply_decision(df, decision)
    assert df["total_price"].notna().all()
    assert ((df["total_price"] - df["quantity"] * df["unit_price"]).abs() < 0.01).mean() > 0.9


def test_counts_with_real_zeros_are_not_zero_filled():
    sparse = pd.DataFrame({"num_visits": [1, 2, 3, None, 4, None] * 5})
    dense = pd.DataFrame({"num_visits": [0, 2, 3, None, 4, None] * 5})
    assert null_policy.plan_nulls(sparse)["num_visits"]["value"] == 0
    assert null_policy.plan_nulls(dense)["num_visits"]["strategy"] == "median"


def test_identifiers_names_and_mostly_empty_columns_are_kept():
    df = pd.DataFrame({"customer_id": ["C1", None, "C3"] * 5, "customer_name": ["a", None, "c"] * 5,
                       "amount_paid": [10.0, None, None] * 5, "zip_code": ["01234", None, "02345"] * 5})
    plan = null_policy.plan_nulls(df)
    assert plan["customer_id"]["strategy"] == "keep" and plan["customer_name"]["strategy"] == "keep"
    assert plan["amount_paid"]["role"] == "amount" and plan["amount_paid"]["strategy"] == "keep"  # 67% missing
    assert plan["zip_code"]["role"] == "identifier"
    assert null_policy.lossless_numbers(df["zip_code"]) is None  # leading zeros are kept as text


def test_placeholders_and_money_text():
    s = pd.Series(["$1,250.00", "N/A", "(30)", "null", "42"])
    assert null_policy.missing_mask(s).tolist() == [False, True, False, True, False]
    assert null_policy.to_numbers(s).dropna().tolist() == [1250.0, -30.0, 42.0]


def test_transformation_agent_uses_the_policy(tmp_path):
    path = tmp_path / "orders.csv"
    _orders().to_csv(path, index=False)
    res = TransformationAgent().run(str(path), {}, output_dir=str(tmp_path / "clean"))
    clean = pd.read_csv(res["clean_dataset_path"])
    assert clean["rating"].isna().sum() == 12 and clean["delivered_at"].isna().sum() == 12
    assert (clean["discount"] == 0).sum() == 12
    assert "Unknown" not in clean["order_date"].astype(str).tolist()
    kept = [s for s in res["transformation_steps"] if s.get("strategy") == "keep"]
    assert {s["column_name"] for s in kept} >= {"rating", "delivered_at", "notes"}
    assert res["null_handling"]["discount"]["filled"] == 12


def test_custom_fill_rule_wins(tmp_path):
    path = tmp_path / "orders.csv"
    _orders().to_csv(path, index=False)
    res = TransformationAgent().run(str(path), {"custom_rules": [{"column": "rating", "action": "fillna", "value": 3}]},
                                    output_dir=str(tmp_path / "clean"))
    assert pd.read_csv(res["clean_dataset_path"])["rating"].isna().sum() == 0
    assert "rating" not in res["null_handling"]


def test_review_recommends_the_policy_fix(tmp_path):
    df = _orders()
    df.loc[:60, "rating"] = None  # half the ratings missing: a decision for a person
    path = tmp_path / "orders.csv"
    df.to_csv(path, index=False)
    res = TransformationAgent().run(str(path), {}, output_dir=str(tmp_path / "clean"))
    review = ReviewAgent().run(str(path), res["clean_dataset_path"], res["transformation_steps"])
    issues = {i["column"]: i for i in review["issues"] if i["category"] == "Missing values"}
    assert issues["rating"]["code"] == "missing_kept" and issues["rating"]["severity"] == "high"
    assert issues["rating"]["recommendation"]["strategy"] == "keep"
    assert "delivered_at" not in issues  # an empty delivery date means "not delivered yet"
    assert "total_price" not in issues  # recomputed exactly from its formula


def test_editor_interpolates_and_derives():
    df = pd.DataFrame({"sensor_id": ["S1"] * 4 + ["S2"] * 4,
                       "reading_time": ["2024-01-0%d" % d for d in (1, 2, 3, 4)] * 2,
                       "temperature": ["10", "", "14", "", "20", "", "", "26"],
                       "a": ["2", "3", "4", "5", "1", "1", "1", "1"], "b": ["5", "5", "5", "5", "2", "2", "2", "2"],
                       "total": ["10", "", "20", "25", "2", "", "2", "2"]})
    out, summary = data_editor.apply_ops(df.copy(), [
        {"op": "fill_missing", "column": "temperature", "strategy": "interpolate", "order_by": "reading_time", "group_by": "sensor_id"},
        {"op": "fill_missing", "column": "total", "strategy": "derived", "formula": {"kind": "product", "columns": ["a", "b"]}},
    ])
    assert out["temperature"].tolist() == ["10", "12", "14", "", "20", "22", "24", "26"]  # S1's last gap has no reading after it
    assert out["total"].tolist() == ["10", "15", "20", "25", "2", "2", "2", "2"]
    assert "stayed empty" in summary[0]


def test_ml_mode_keeps_exact_fills_and_leaves_estimates_to_the_model(tmp_path):
    path = tmp_path / "orders.csv"
    _orders().to_csv(path, index=False)
    res = TransformationAgent().run(str(path), {"defer_imputation": True}, output_dir=str(tmp_path / "clean"))
    clean = pd.read_csv(res["clean_dataset_path"])
    plan = res["null_handling"]
    assert (clean["discount"] == 0).sum() == 12  # exact: a blank discount is no discount
    assert plan["unit_price"]["strategy"] == "model" and clean["unit_price"].isna().sum() == 12  # estimate: the model's job
    assert {"rating", "delivered_at", "notes"} <= set(res["keep_missing"])  # the model must leave these empty
    assert "unit_price" not in res["keep_missing"]
    review_step = [s for s in res["transformation_steps"] if s["column_name"] == "unit_price"][0]
    assert review_step["strategy"] == "model"
