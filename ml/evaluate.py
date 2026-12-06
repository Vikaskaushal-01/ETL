"""
Measures how well a trained model repairs data: clean rows are held out, artificial errors are injected
(typos, wrong formats, nulls, outliers, impossible negatives, wrong case/spacing, rewritten dates) and
the repaired cells are compared with the true values.
"""
from __future__ import annotations

import random
from collections import defaultdict
from datetime import datetime
from typing import Optional

import numpy as np
import pandas as pd

from ml import features as F

MAX_EVAL_ROWS = 600
ERROR_RATE = 0.35  # share of held-out rows that receive one injected error
ALT_DATE_FORMATS = ["%d %b %Y", "%m/%d/%Y", "%B %d, %Y", "%Y/%m/%d", "%d-%b-%Y"]


def _typo(s: str, rng: random.Random) -> Optional[str]:
    if len(s) < 5:
        return None
    i = rng.randrange(1, len(s) - 2)
    kind = rng.choice(["swap", "drop", "double"])
    if kind == "swap" and s[i] != s[i + 1]:
        return s[:i] + s[i + 1] + s[i] + s[i + 2:]
    if kind == "drop":
        return s[:i] + s[i + 1:]
    return s[:i] + s[i] + s[i:]


def _inject_cell(model, c: str, value, rng: random.Random) -> Optional[tuple]:
    """(error_type, corrupted value) or None when this value cannot be corrupted meaningfully."""
    p = model.profiles[c]
    kind = p["kind"]
    t = F.to_text(value)
    if t is None:
        return None
    if kind == "categorical":
        choice = rng.choice(["typo", "typo", "case"])
        if choice == "typo":
            bad = _typo(t, rng)
            # a typo that lands on another real category is not detectable by anyone
            if bad and bad.casefold() not in (p.get("canon") or {}):
                return "typo", bad
            return None
        return "case", (t.upper() if t != t.upper() else t.lower()) + " "
    if kind in ("numeric", "integer"):
        x = F.parse_number(value)
        if x is None:
            return None
        options = ["null", "outlier"]
        if kind == "numeric":
            options += ["format", "format"]
        if p["numeric"]["nonneg"] and x > 0:
            options.append("negative")
        choice = rng.choice(options)
        if choice == "null":
            return "null", np.nan
        if choice == "format":
            return "format", f"${x:,.2f}" if rng.random() < 0.5 else f"{x:,.2f} USD"
        if choice == "negative":
            return "negative", -x
        if x == 0:
            return None
        return "outlier", x * 1000
    if kind == "date":
        d = F.parse_date(value, p["date"]["dayfirst"])
        if d is None:
            return None
        if rng.random() < 0.3:
            return "null", np.nan
        return "date_format", d.strftime(rng.choice(ALT_DATE_FORMATS))
    if kind == "boolean":
        b = F.parse_bool(value)
        if b is None:
            return None
        return "format", rng.choice(["yes", "Y", "1", "true"]) if b else rng.choice(["no", "N", "0", "false"])
    return None


def inject_errors(model, df: pd.DataFrame, seed: int = 7, rate: float = ERROR_RATE) -> tuple:
    """Returns (corrupted df, [(row, column, error_type, true_value)])."""
    rng = random.Random(seed)
    bad = df.copy().astype(object)
    eligible = [c for c in df.columns if c in model.profiles and c != model.primary_key and c not in model.foreign_keys
                and model.profiles[c]["kind"] in ("categorical", "numeric", "integer", "date", "boolean")]
    truth = []
    if not eligible:
        return bad, truth
    for i in range(len(df)):
        if rng.random() > rate:
            continue
        cols = eligible[:]
        rng.shuffle(cols)
        for c in cols:
            res = _inject_cell(model, c, df.iat[i, df.columns.get_loc(c)], rng)
            if res:
                kind, corrupted = res
                truth.append((i, c, kind, df.iat[i, df.columns.get_loc(c)]))
                bad.iat[i, bad.columns.get_loc(c)] = corrupted
                break
    return bad, truth


def _correct(model, c: str, kind: str, truth, repaired) -> bool:
    p = model.profiles[c]
    if F.is_null(repaired):
        return False
    if p["kind"] in ("numeric", "integer"):
        x, y = F.parse_number(truth), F.parse_number(repaired)
        if x is None or y is None:
            return False
        if kind in ("format", "negative"):
            return abs(x - y) <= 1e-6 * max(1.0, abs(x))
        tolerance = max(0.1 * abs(x), 0.25 * p["numeric"]["scale"]) if p["kind"] == "numeric" else max(0.1 * abs(x), 0.5)
        return abs(x - y) <= tolerance
    if p["kind"] == "date":
        a, b = F.parse_date(truth, p["date"]["dayfirst"]), F.parse_date(repaired, p["date"]["dayfirst"])
        if a is None or b is None:
            return False
        if kind == "null":
            return abs((a - b).days) <= 31
        return a.date() == b.date()
    if p["kind"] == "boolean":
        return F.parse_bool(truth) == F.parse_bool(repaired)
    return F.to_text(truth) == F.to_text(repaired)


def evaluate(model, holdout: pd.DataFrame, seed: int = 7) -> dict:
    """Repair accuracy on injected errors plus the share of clean cells the model changed by mistake."""
    holdout = holdout.reset_index(drop=True)
    if len(holdout) > MAX_EVAL_ROWS:
        holdout = holdout.sample(MAX_EVAL_ROWS, random_state=seed).reset_index(drop=True)
    corrupted, truth = inject_errors(model, holdout, seed=seed)
    started = datetime.utcnow()
    repaired, log = model.repair(corrupted)
    seconds = (datetime.utcnow() - started).total_seconds()
    if len(repaired) != len(holdout):  # merges never happen here (keys are not corrupted); guard anyway
        repaired = repaired.reindex(range(len(holdout)))
    per_type = defaultdict(lambda: [0, 0])
    detected = 0
    injected = {(i, c) for i, c, _, _ in truth}
    for i, c, kind, true_value in truth:
        value = repaired.iat[i, repaired.columns.get_loc(c)]
        ok = _correct(model, c, kind, true_value, value)
        per_type[kind][0] += int(ok)
        per_type[kind][1] += 1
        if not F.is_null(value) and F.to_text(value) != F.to_text(corrupted.iat[i, corrupted.columns.get_loc(c)]):
            detected += 1
    changed_clean = sum(1 for e in log if (e["row"] - 1, e["column"]) not in injected)
    clean_cells = max(1, holdout.size - len(truth))
    total = sum(n for _, n in per_type.values())
    correct = sum(k for k, _ in per_type.values())
    return {
        "holdout_rows": int(len(holdout)),
        "injected_errors": int(total),
        "repaired_correctly": int(correct),
        "accuracy": round(correct / total, 4) if total else None,
        "detection_rate": round(detected / total, 4) if total else None,
        "false_change_rate": round(changed_clean / clean_cells, 5),
        "by_error_type": {k: {"correct": v[0], "total": v[1], "accuracy": round(v[0] / v[1], 4)} for k, v in sorted(per_type.items())},
        "repair_seconds": round(seconds, 3),
    }
