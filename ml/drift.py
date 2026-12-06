"""
Explains data drift between a run and the data its repair model learned from.

Per column:
  * PSI (population stability index) over 10 quantile bins of the reference (numbers and dates) or over the
    reference's categories (text), with "<0.1 stable, 0.1-0.25 moderate, >0.25 major" as the usual reading; a
    shift only counts when it is also significant (chi-square p < 0.01, Bonferroni-corrected over the columns), so
    small deliveries and many columns do not raise false alarms;
  * the two-sample Kolmogorov-Smirnov statistic and p-value for numeric columns;
  * the share of values in categories the reference never had, and the change in missing values.

Whole dataset: a domain classifier (a small random forest) tries to tell reference rows from current rows.
A cross-validated ROC AUC near 0.5 means the two cannot be told apart; the closer to 1 the stronger the drift,
and the classifier's feature importances say which columns give the new data away ("SHAP-lite").
"""
from __future__ import annotations

import logging
import math
from typing import Optional

import numpy as np
import pandas as pd

from ml import features as F

logger = logging.getLogger("ml_drift")

PSI_MODERATE = 0.10
PSI_MAJOR = 0.25
AUC_MODERATE = 0.65
AUC_MAJOR = 0.80
SIGNIFICANCE = 0.01  # a shift must also be unlikely to be sampling noise (small deliveries are noisy)
MAX_ROWS = 5000  # rows sampled from each side
MIN_ROWS = 20


def _psi_test(ref_counts: np.ndarray, cur_counts: np.ndarray) -> tuple:
    """
    (PSI, p-value) of two histograms over the same bins. Counts get +0.5 (Laplace) so an empty bin in a small
    sample does not explode log(c / r). Under "same distribution", n_eff * PSI is about chi-square with
    (bins - 1) degrees of freedom, n_eff = 1 / (1/n_ref + 1/n_cur).
    """
    ref_counts = np.asarray(ref_counts, dtype=float)
    cur_counts = np.asarray(cur_counts, dtype=float)
    r = (ref_counts + 0.5) / (ref_counts.sum() + 0.5 * len(ref_counts))
    c = (cur_counts + 0.5) / (cur_counts.sum() + 0.5 * len(cur_counts))
    psi = float(np.sum((c - r) * np.log(c / r)))
    n_eff = 1.0 / (1.0 / max(ref_counts.sum(), 1) + 1.0 / max(cur_counts.sum(), 1))
    try:
        from scipy.stats import chi2
        p = float(chi2.sf(psi * n_eff, max(len(r) - 1, 1)))
    except Exception:
        p = 0.0 if psi * n_eff > 3 * max(len(r) - 1, 1) else 1.0
    return psi, p


def _level(psi: float, p_value: float, alpha: float = SIGNIFICANCE) -> str:
    if p_value >= alpha:
        return "stable"
    return "major" if psi >= PSI_MAJOR else ("moderate" if psi >= PSI_MODERATE else "stable")


def _numbers(series: pd.Series, kind: str) -> np.ndarray:
    if kind == "date":
        vals = [F.parse_date(v) for v in series.tolist()]
        return np.array([d.toordinal() + d.hour / 24 for d in vals if d is not None], dtype=float)
    vals = [F.parse_number(v) for v in series.tolist()]
    return np.array([x for x in vals if x is not None], dtype=float)


def _numeric_column(ref: pd.Series, cur: pd.Series, kind: str) -> Optional[dict]:
    a, b = _numbers(ref, kind), _numbers(cur, kind)
    if len(a) < MIN_ROWS or len(b) < MIN_ROWS:
        return None
    edges = np.unique(np.quantile(a, np.linspace(0, 1, 11)))
    if len(edges) < 3:  # (almost) constant reference: compare the share equal to its value
        same_a = int(np.isclose(a, edges[0]).sum())
        same_b = int(np.isclose(b, edges[0]).sum())
        psi, p = _psi_test(np.array([same_a, len(a) - same_a]), np.array([same_b, len(b) - same_b]))
    else:
        inner = edges[1:-1]
        ra = np.bincount(np.searchsorted(inner, a, side="right"), minlength=len(inner) + 1)
        rb = np.bincount(np.searchsorted(inner, b, side="right"), minlength=len(inner) + 1)
        psi, p = _psi_test(ra, rb)
    out = {"psi": round(psi, 4), "p_value": p, "reference_median": float(np.median(a)), "current_median": float(np.median(b))}
    try:
        from scipy.stats import ks_2samp
        ks = ks_2samp(a, b)
        out.update({"ks_statistic": round(float(ks.statistic), 4), "ks_pvalue": float(ks.pvalue)})
    except Exception:  # scipy ships with scikit-learn; the KS test is extra information only
        pass
    if kind == "date":
        out["reference_median"] = pd.Timestamp.fromordinal(int(out["reference_median"])).strftime("%Y-%m-%d")
        out["current_median"] = pd.Timestamp.fromordinal(int(out["current_median"])).strftime("%Y-%m-%d")
    else:
        out["reference_median"] = round(out["reference_median"], 4)
        out["current_median"] = round(out["current_median"], 4)
    return out


def _categorical_column(ref: pd.Series, cur: pd.Series) -> Optional[dict]:
    a = [t for t in map(F.to_text, ref.tolist()) if t is not None]
    b = [t for t in map(F.to_text, cur.tolist()) if t is not None]
    if len(a) < MIN_ROWS or len(b) < MIN_ROWS:
        return None
    ca, cb = pd.Series(a).value_counts(), pd.Series(b).value_counts()
    top = list(ca.index[:20])
    ref_counts = np.array([ca.get(k, 0) for k in top] + [len(a) - int(ca[top].sum())])
    cur_counts = np.array([cb.get(k, 0) for k in top] + [len(b) - sum(int(cb.get(k, 0)) for k in top)])
    sa, sb = ca / len(a), cb / len(b)
    unseen = [k for k in cb.index if k not in ca.index]
    moved = sorted(((k, float(sb.get(k, 0.0) - sa.get(k, 0.0))) for k in set(top) | set(cb.index[:20])),
                   key=lambda kv: -abs(kv[1]))[:3]
    psi, p = _psi_test(ref_counts, cur_counts)
    return {"psi": round(psi, 4), "p_value": p,
            "unseen_share": round(float(sb[unseen].sum()) if unseen else 0.0, 4),
            "unseen_examples": unseen[:5],
            "largest_shifts": [{"value": k, "share_change": round(d, 4)} for k, d in moved if abs(d) >= 0.01]}


def _domain_classifier(ref: pd.DataFrame, cur: pd.DataFrame, columns: list, kinds: dict, seed: int) -> Optional[dict]:
    """AUC of telling current rows from reference rows, and which columns the classifier relies on."""
    from sklearn.ensemble import RandomForestClassifier
    from sklearn.model_selection import cross_val_score

    def encode(frame: pd.DataFrame, c: str, vocab: dict) -> np.ndarray:
        kind = kinds[c]
        if kind in ("numeric", "integer"):
            return np.array([np.nan if (x := F.parse_number(v)) is None else x for v in frame[c].tolist()], dtype=float)
        if kind == "date":
            return np.array([np.nan if (d := F.parse_date(v)) is None else d.toordinal() for v in frame[c].tolist()], dtype=float)
        return np.array([vocab.get(F.to_text(v), -1 if F.to_text(v) is not None else np.nan) for v in frame[c].tolist()], dtype=float)

    used = [c for c in columns if kinds.get(c) in ("numeric", "integer", "date", "categorical", "boolean")]
    if not used:
        return None
    vocabs = {c: {v: i for i, v in enumerate(pd.Series([F.to_text(x) for x in ref[c]]).dropna().value_counts().index[:200])}
              for c in used if kinds[c] in ("categorical", "boolean")}
    X = np.vstack([np.column_stack([encode(frame, c, vocabs.get(c, {})) for c in used]) for frame in (ref, cur)])
    X = np.where(np.isnan(X), -9999.0, X)  # missing is a value of its own: a jump in missing values is drift
    y = np.r_[np.zeros(len(ref)), np.ones(len(cur))]
    clf = RandomForestClassifier(n_estimators=60, max_depth=8, min_samples_leaf=5, random_state=seed,
                                 class_weight="balanced", n_jobs=-1)
    folds = 3 if min(len(ref), len(cur)) >= 30 else 2
    auc = float(np.mean(cross_val_score(clf, X, y, cv=folds, scoring="roc_auc")))
    clf.fit(X, y)
    importance = sorted(zip(used, clf.feature_importances_), key=lambda kv: -kv[1])
    # standard error of an AUC of 0.5 (Hanley & McNeil); a cross-validated AUC within 3 of them is chance
    n1, n2 = len(ref), len(cur)
    noise = 3 * math.sqrt((n1 + n2 + 1) / (12.0 * n1 * n2))
    level = "stable" if auc - 0.5 <= noise else ("major" if auc >= AUC_MAJOR else ("moderate" if auc >= AUC_MODERATE else "stable"))
    return {"auc": round(auc, 4), "level": level,
            "drivers": [{"column": c, "importance": round(float(w), 4)} for c, w in importance[:5] if w >= 0.05]}


def _row_ids(frame: pd.DataFrame, columns: list) -> pd.Series:
    """A fingerprint per row over the given columns, insensitive to number formatting (2.0 == 2)."""
    def canon(v):
        # the training pool is stored as text ("34.0") while a delivery holds numbers (34.0): numbers are
        # compared by value so both sides fingerprint the same row identically
        t = F.to_text(v)
        if t is None:
            return "<null>"
        x = F.parse_number(t)
        return f"{x:.12g}" if x is not None else t
    text = pd.DataFrame({c: frame[c].map(canon) for c in columns})
    return pd.util.hash_pandas_object(text, index=False)


def report(reference: pd.DataFrame, current: pd.DataFrame, profiles: Optional[dict] = None, seed: int = 7,
           overlap: str = "current") -> Optional[dict]:
    """
    Drift of current against reference. profiles: {column: profile} from the repair model (kinds); inferred when
    missing. Returns None when either side is too small to compare.

    Rows present on both sides carry no information about a change, and deliveries often re-send most of the
    previous file, which would hide the drift of the rows that are new. overlap="current" drops those rows from
    current (a new delivery against the training data), overlap="reference" drops them from reference (when the
    training data already contains the current rows), overlap="keep" compares everything.
    """
    if reference is None or current is None or len(reference) < MIN_ROWS or len(current) < MIN_ROWS:
        return None
    reference = reference.copy()
    current = current.copy()
    reference.columns = [str(c) for c in reference.columns]
    current.columns = [str(c) for c in current.columns]
    overlapping = 0
    if overlap in ("current", "reference"):
        cols = [c for c in current.columns if c in reference.columns]
        if cols:
            if overlap == "current":
                seen = set(_row_ids(reference, cols))
                keep = ~_row_ids(current, cols).isin(seen).to_numpy()
                overlapping = int((~keep).sum())
                current = current[keep]
            else:
                seen = set(_row_ids(current, cols))
                keep = ~_row_ids(reference, cols).isin(seen).to_numpy()
                overlapping = int((~keep).sum())
                reference = reference[keep]
        if len(current) < MIN_ROWS or len(reference) < MIN_ROWS:
            return {"level": "stable", "columns": [], "domain_classifier": None, "overlap_rows": overlapping,
                    "reference_rows": int(len(reference)), "current_rows": int(len(current)),
                    "summary": f"Only {len(current) if overlap == 'current' else len(reference)} rows differ from the "
                               f"training data ({overlapping} were already in it); too few to measure drift",
                    "thresholds": {"psi_moderate": PSI_MODERATE, "psi_major": PSI_MAJOR}}
    if len(reference) > MAX_ROWS:
        reference = reference.sample(MAX_ROWS, random_state=seed)
    if len(current) > MAX_ROWS:
        current = current.sample(MAX_ROWS, random_state=seed)
    shared = [c for c in current.columns if c in reference.columns]
    kinds = {c: ((profiles or {}).get(c) or {}).get("kind") or F.infer_kind(reference[c], c) for c in shared}

    columns = []
    for c in shared:
        kind = kinds[c]
        if kind in ("id", "text"):
            continue  # identifiers and free text are expected to differ between deliveries
        try:
            info = _numeric_column(reference[c], current[c], kind) if kind in ("numeric", "integer", "date") \
                else _categorical_column(reference[c], current[c])
        except Exception as e:
            logger.debug(f"Drift of column {c} not computed: {e}")
            info = None
        if info is None:
            continue
        null_ref = float(reference[c].map(F.is_null).mean())
        null_cur = float(current[c].map(F.is_null).mean())
        info.update({"column": c, "kind": kind, "missing_change": round(null_cur - null_ref, 4)})
        columns.append(info)
    # one test per column: Bonferroni keeps the chance of any false alarm in a run at SIGNIFICANCE
    alpha = SIGNIFICANCE / max(len(columns), 1)
    for info in columns:
        info["level"] = _level(info["psi"], info["p_value"], alpha)
    columns.sort(key=lambda d: (d["level"] == "stable", -d["psi"]))

    domain = None
    try:
        domain = _domain_classifier(reference, current, shared, kinds, seed)
    except Exception as e:
        logger.debug(f"Domain classifier not computed: {e}")

    major = [d["column"] for d in columns if d["level"] == "major"]
    moderate = [d["column"] for d in columns if d["level"] == "moderate"]
    level = "major" if major or (domain and domain["level"] == "major") else \
        ("moderate" if moderate or (domain and domain["level"] == "moderate") else "stable")
    if major:
        summary = f"Major drift in {', '.join(major[:4])}" + (f" and {len(major) - 4} more" if len(major) > 4 else "")
    elif moderate:
        summary = f"Moderate drift in {', '.join(moderate[:4])}"
    else:
        summary = "No column drifted from the training data"
    if domain and domain["drivers"] and level != "stable":
        summary += f"; new rows are told apart mostly by {domain['drivers'][0]['column']} (AUC {domain['auc']:.2f})"
    if overlapping:
        summary += f" (compared the {len(current) if overlap == 'current' else len(reference)} rows that are not already in the training data)"
    return {"level": level, "summary": summary, "reference_rows": int(len(reference)), "current_rows": int(len(current)),
            "overlap_rows": overlapping,
            "columns": columns, "domain_classifier": domain,
            "thresholds": {"psi_moderate": PSI_MODERATE, "psi_major": PSI_MAJOR, "auc_moderate": AUC_MODERATE, "auc_major": AUC_MAJOR}}
