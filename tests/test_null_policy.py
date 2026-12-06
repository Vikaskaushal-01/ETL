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
