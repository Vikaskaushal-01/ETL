"""
DataRepairModel: a trained model that finds the values of a dataset that do not fit the rest of the
data and repairs them, so the rows can be stored instead of rejected.

What is learned in fit(df) from clean rows:
  * a profile per column (kind, statistics, vocabulary, date format, identifier shape)   -> features.py
  * numeric relations between columns (total = quantity * unit_price)                    -> features.py
  * an IsolationForest over the encoded rows (row-level anomaly score)
  * a RandomForest value -> column classifier (puts values shifted into the wrong column back)
  * a RandomForest regressor / classifier per column that predicts it from the other columns
    (missing, unparseable, impossible and outlying values are replaced by its prediction)

repair(df) returns the repaired frame and a log with one entry per changed cell:
  row, column, original, repaired, method (anomaly / format / fuzzy / imputer / predictor / key),
  action (what was done) and confidence (0..1, from the model's probability or distance).
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import math
import warnings
from collections import Counter
from datetime import datetime, timedelta
from typing import Optional

import numpy as np
import pandas as pd
from rapidfuzz import fuzz, process
from sklearn.ensemble import IsolationForest, RandomForestClassifier, RandomForestRegressor

from ml import features as F

logger = logging.getLogger("ml_repair_model")

METHODS = ("anomaly", "format", "fuzzy", "imputer", "predictor", "key")
FUZZY_MIN_SCORE = 80.0
FUZZY_MIN_MARGIN = 4.0
OUTLIER_Z = 10.0
OUTLIER_Z_ANOMALOUS_ROW = 6.0
MIN_PREDICTOR_ROWS = 30
MAX_REALIGN_ROWS = 5000
# Trees are built on threads (scikit-learn releases the GIL); ML_N_JOBS=1 restores single-threaded training
N_JOBS = int(os.getenv("ML_N_JOBS", str(min(4, os.cpu_count() or 1))))


def _fmt_value(v) -> Optional[str]:
    if isinstance(v, (datetime, pd.Timestamp)):
        return pd.Timestamp(v).strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(v, (float, np.floating)):
        f = float(v)
        if math.isnan(f):
            return None
        return str(int(f)) if f.is_integer() and abs(f) < 1e15 else repr(round(f, 6))
    return F.to_text(v)


def _same(a, b) -> bool:
    if F.is_null(a) and F.is_null(b):
        return True
    if F.is_null(a) or F.is_null(b):
        return False
    x, y = F.parse_number(a), F.parse_number(b)
    if x is not None and y is not None and not isinstance(a, str) and not isinstance(b, str):
        return abs(x - y) <= 1e-9 * max(1.0, abs(x))
    return F.to_text(a) == F.to_text(b)


class DataRepairModel:
    """Learns what clean rows of one dataset look like and repairs rows that do not match."""

    def __init__(self, n_estimators: int = 60, random_state: int = 42, max_train_rows: int = 20000):
        self.n_estimators = n_estimators
        self.random_state = random_state
        self.max_train_rows = max_train_rows
        self.fitted = False

    # ================================================================ training

    def fit(self, df: pd.DataFrame, primary_key: Optional[str] = None, foreign_keys: Optional[list] = None,
            dataset_type: Optional[str] = None) -> "DataRepairModel":
        df = df.copy()
        df.columns = [str(c) for c in df.columns]
        df = df.reset_index(drop=True)
        if len(df) > self.max_train_rows:
            df = df.sample(self.max_train_rows, random_state=self.random_state).reset_index(drop=True)
        self.dataset_type = dataset_type
        self.columns = list(df.columns)
        fks = [c for c in (foreign_keys or []) if c in self.columns]
        self.profiles = {}
        for c in self.columns:
            kind = "id" if c == primary_key or c in fks else None
            self.profiles[c] = F.column_profile(df[c], c, kind)
        self.primary_key = primary_key if primary_key in self.columns else self._infer_primary_key()
        if self.primary_key and self.profiles[self.primary_key]["kind"] != "id":
            self.profiles[self.primary_key] = F.column_profile(df[self.primary_key], self.primary_key, "id")
        self.foreign_keys = fks or [c for c in self.columns if c != self.primary_key and self.profiles[c]["kind"] == "id"
                                    and c.lower().endswith("_id") and not self.profiles[c].get("id", {}).get("unique")]

        # categorical codes and the encoded matrix used by every learner
        self.codes = {c: {v: i for i, v in enumerate((self.profiles[c].get("vocab") or {}).keys())}
                      for c in self.columns if self._is_coded(c)}
        self.feature_columns = [c for c in self.columns if self._encodable(c)]
        enc = self._encode(df)
        self.fill_values = {}
        for j, c in enumerate(self.feature_columns):
            col = enc[:, j]
            ok = col[~np.isnan(col)]
            self.fill_values[c] = float(np.median(ok)) if len(ok) and not self._is_coded(c) else -1.0
        filled = self._fill(enc)

        numeric_cols = [c for c in self.columns if self.profiles[c]["kind"] in ("numeric", "integer")]
        num_frame = pd.DataFrame({c: self._numbers(df[c]) for c in numeric_cols})
        self.relations = F.find_relations(num_frame) if numeric_cols else []

        self.predictors = {}
        for target in self.columns:
            try:
                self._fit_predictor(target, df, enc, filled)
            except Exception as e:  # one awkward column never stops training
                logger.warning(f"Predictor for '{target}' not trained: {e}")

        self.column_classifier = self._fit_column_classifier(df)
        self.isolation, self.iso_threshold = None, None
        if len(df) >= 20 and filled.shape[1]:
            self.isolation = IsolationForest(n_estimators=100, random_state=self.random_state, contamination="auto")
            self.isolation.fit(filled)
            self.iso_threshold = float(np.quantile(self.isolation.score_samples(filled), 0.005))
        self.trained_rows = int(len(df))
        self.trained_at = datetime.utcnow().isoformat()
        self.fitted = True
        return self

    def _infer_primary_key(self) -> Optional[str]:
        for c in self.columns:
            p = self.profiles[c]
            if p["kind"] == "id" and p.get("id", {}).get("unique") and p["null_rate"] == 0:
                return c
        return None

    def _is_coded(self, c: str) -> bool:
        p = self.profiles[c]
        if p["kind"] in ("categorical", "boolean"):
            return True
        return p["kind"] == "id" and c != self.primary_key and p["unique_ratio"] < 0.5 and len(p.get("vocab") or {}) <= 500

    def _encodable(self, c: str) -> bool:
        return self.profiles[c]["kind"] in ("numeric", "integer", "date") or self._is_coded(c)

    # ---------------------------------------------------------------- encoding

    def _numbers(self, series: pd.Series) -> np.ndarray:
        cache = {}
        out = np.empty(len(series))
        for i, v in enumerate(series.tolist()):
            key = (type(v), v) if not isinstance(v, float) or not math.isnan(v) else (float, "nan")
            if key not in cache:
                x = F.parse_number(v)
                cache[key] = np.nan if x is None else x
            out[i] = cache[key]
        return out

    def _encode_value(self, c: str, v) -> float:
        p = self.profiles[c]
        if F.is_null(v):
            return np.nan
        kind = p["kind"]
        if kind in ("numeric", "integer"):
            x = F.parse_number(v)
            return np.nan if x is None else x
        if kind == "date":
            d = v if isinstance(v, datetime) else F.parse_date(v, p.get("date", {}).get("dayfirst", False))
            return np.nan if d is None else d.toordinal() + d.hour / 24
        if kind == "boolean":
            b = F.parse_bool(v)
            return np.nan if b is None else float(b)
        code = self.codes.get(c, {}).get(F.to_text(v))
        return -1.0 if code is None else float(code)

    def _encode(self, df: pd.DataFrame, columns: Optional[list] = None) -> np.ndarray:
        cols = columns or self.feature_columns
        out = np.full((len(df), len(cols)), np.nan)
        for j, c in enumerate(cols):
            if c not in df.columns:
                continue
            cache = {}
            for i, v in enumerate(df[c].tolist()):
                try:
                    key = (type(v).__name__, str(v))
                except Exception:
                    key = None
                if key is not None and key in cache:
                    out[i, j] = cache[key]
                    continue
                val = self._encode_value(c, v)
                if key is not None:
                    cache[key] = val
                out[i, j] = val
        return out

    def _fill(self, enc: np.ndarray) -> np.ndarray:
        filled = enc.copy()
        for j, c in enumerate(self.feature_columns):
            mask = np.isnan(filled[:, j])
            filled[mask, j] = self.fill_values.get(c, -1.0)
        return filled

    # ---------------------------------------------------------------- learners

    def _fit_predictor(self, target: str, df: pd.DataFrame, enc: np.ndarray, filled: np.ndarray):
        p = self.profiles[target]
        if target == self.primary_key or p["kind"] == "text":
            return
        if p["kind"] == "id" and not self._is_coded(target):
            return
        feats = [j for j, c in enumerate(self.feature_columns) if c != target]
        if not feats:
            return
        X = filled[:, feats]
        if p["kind"] in ("numeric", "integer", "date"):
            j = self.feature_columns.index(target)
            y = enc[:, j]
            mask = ~np.isnan(y)
            if mask.sum() < MIN_PREDICTOR_ROWS:
                return
            model = RandomForestRegressor(n_estimators=self.n_estimators, min_samples_leaf=2, oob_score=True,
                                          random_state=self.random_state, n_jobs=N_JOBS)
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                model.fit(X[mask], y[mask])
            model.n_jobs = 1  # repairs predict a few rows at a time, where threads only add overhead
            quality = float(max(0.0, min(1.0, getattr(model, "oob_score_", 0.0))))
            scale = (p.get("numeric") or p.get("date") or {}).get("scale") or float(np.std(y[mask]) or 1.0)
            self.predictors[target] = {"type": "reg", "model": model, "features": feats, "quality": quality, "scale": scale}
        else:
            labels = df[target].map(F.to_text)
            mask = labels.notna().to_numpy()
            if mask.sum() < MIN_PREDICTOR_ROWS:
                return
            y = labels[mask].to_numpy()
            classes = Counter(y)
            if len(classes) == 1:
                self.predictors[target] = {"type": "const", "value": y[0], "quality": 1.0, "features": feats}
                return
            model = RandomForestClassifier(n_estimators=self.n_estimators, min_samples_leaf=1, oob_score=True,
                                           random_state=self.random_state, n_jobs=N_JOBS)
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                model.fit(X[mask], y)
            model.n_jobs = 1
            quality = float(max(0.0, min(1.0, getattr(model, "oob_score_", 0.0))))
            self.predictors[target] = {"type": "clf", "model": model, "features": feats, "quality": quality}

    def _fit_column_classifier(self, df: pd.DataFrame):
        X, y = [], []
        for c in self.columns:
            values = [v for v in df[c].tolist() if not F.is_null(v)]
            if len(values) > 400:
                rng = np.random.default_rng(self.random_state)
                values = [values[i] for i in rng.choice(len(values), 400, replace=False)]
            for v in values:
                X.append(F.value_features(F.to_text(v)))
                y.append(c)
        if len(set(y)) < 2:
            return None
        clf = RandomForestClassifier(n_estimators=80, random_state=self.random_state, n_jobs=N_JOBS)
        clf.fit(np.array(X), np.array(y))
        clf.n_jobs = 1
        return clf

    # ================================================================ public API

    def compatible(self, df: pd.DataFrame) -> float:
        """Share of the model's columns present in df (1.0 = same schema)."""
        cols = {str(c) for c in df.columns}
        if not getattr(self, "columns", None):
            return 0.0
        known = len(cols & set(self.columns))
        return min(known / len(self.columns), known / max(len(cols), 1))

    def anomaly_scores(self, df: pd.DataFrame) -> Optional[np.ndarray]:
        if self.isolation is None or not self.feature_columns:
            return None
        return self.isolation.score_samples(self._fill(self._encode(df)))

    def drift_score(self, df: pd.DataFrame) -> Optional[float]:
        """Share of rows the IsolationForest finds anomalous (about 0.005 on data like the training data)."""
        scores = self.anomaly_scores(df)
        if scores is None or not len(scores):
            return None
        return float((scores < self.iso_threshold).mean())

    def detect(self, df: pd.DataFrame, context: Optional[dict] = None) -> list:
        """Values that do not fit, with the model's suggested fix, without changing df; plus anomalous rows."""
        _, log = self.repair(df, context)
        issues = [{"row": e["row"], "column": e["column"], "issue": e["action"], "value": e["original"],
                   "suggestion": e["repaired"], "method": e["method"], "confidence": e["confidence"]} for e in log]
        scores = self.anomaly_scores(df.reset_index(drop=True))
        if scores is not None:
            for i in np.where(scores < self.iso_threshold)[0]:
                issues.append({"row": int(i) + 1, "column": None, "issue": "anomalous row (isolation forest)",
                               "value": None, "suggestion": None, "method": "anomaly",
                               "confidence": round(float(min(1.0, (self.iso_threshold - scores[i]) * 5 + 0.5)), 3)})
        return issues

    def repair_row(self, row: dict, context: Optional[dict] = None) -> tuple:
        """Repairs one record (used by the Storage Agent before it rejects a row). None when unrecoverable."""
        frame = pd.DataFrame([row])
        repaired, log = self.repair(frame, context)
        if not len(repaired):
            return None, log
        out = repaired.iloc[0].to_dict()
        if all(F.is_null(v) for v in out.values()):
            return None, log
        return out, log

    # ================================================================ repair

    def repair(self, df: pd.DataFrame, context: Optional[dict] = None) -> tuple:
        """
        Repairs df and returns (repaired_df, repair_log). df itself is never modified. The work happens on
        a shallow copy of the model, so one trained model can serve several runs at the same time.
        """
        if not self.fitted:
            raise RuntimeError("The repair model is not trained.")
        return copy.copy(self)._run_repair(df, context or {})

    def _run_repair(self, df: pd.DataFrame, context: dict) -> tuple:
        self._ctx = context
        self._now = context.get("now") or datetime.utcnow()
        original = df.reset_index(drop=True)
        work = original.astype(object).copy()
        self._orig = original
        self._work = work
        self._cells = {}       # (idx, col) -> log entry
        self._pending = {}     # (idx, col) -> why the value must be predicted
        self._merged = {}      # dropped idx -> kept idx
        self._extra_log = []   # entries that are not a single changed cell (merges, placeholder parents)
        self._dup_rows = set()
        cols = [c for c in work.columns if c in self.profiles]
        self._cols = cols
        empty = [i for i in work.index if all(F.is_null(v) for v in work.loc[i].tolist())]
        self._skip = set(empty)

        for c in cols:  # null tokens ('N/A', '-', 'null') are missing values
            for i, v in work[c].items():
                if isinstance(v, str) and F.is_null(v) and i not in self._skip:
                    work.at[i, c] = np.nan
                    if v.strip():
                        self._pending[(i, c)] = f"placeholder '{v.strip()}' is a missing value"

        self._realign(cols)
        for c in cols:
            self._repair_format(c)
        self._merge_duplicates()
        self._scores = self.anomaly_scores(work)
        for c in cols:
            self._repair_impossible(c)
        for r in self.relations:
            self._repair_relation(r, derive_missing=False)
        for r in self.relations:
            self._repair_relation(r, derive_missing=True)
        self._impute(cols)
        self._repair_keys()
        return self._finish(cols)

    # ---------------------------------------------------------------- helpers

    def _set(self, i, c, new, method: str, action: str, confidence: float):
        work = self._work
        old = work.at[i, c]
        work.at[i, c] = new
        key = (i, c)
        conf = round(float(max(0.0, min(1.0, confidence))), 3)
        if key in self._cells:
            e = self._cells[key]
            e["repaired_value"] = new
            e["method"] = method
            e["action"] = f"{e['action']}; {action}" if action not in e["action"] else e["action"]
            e["confidence"] = min(e["confidence"], conf)
            return
        if _same(old, new) and key not in self._pending:
            return
        self._cells[key] = {"_idx": i, "column": c, "original": _fmt_value(self._orig.at[i, c]) if c in self._orig.columns else None,
                            "repaired_value": new, "method": method, "action": action, "confidence": conf}

    def _number(self, i, c) -> Optional[float]:
        return F.parse_number(self._work.at[i, c])

    def _rows(self):
        return [i for i in self._work.index if i not in self._skip and i not in self._merged]

    # ---------------------------------------------------------------- 1. shifted values

    def _realign(self, cols: list):
        if self.column_classifier is None or len(cols) < 3:
            return
        work = self._work
        conf_cache = {c: {} for c in cols}

        def fits(c, v):
            if F.is_null(v):
                return None
            k = F.to_text(v)
            if k not in conf_cache[c]:
                conf_cache[c][k] = F.conforms(self.profiles[c], v)
            return conf_cache[c][k]

        def score(vals):
            s = 0
            for c, v in zip(cols, vals):
                f = fits(c, v)
                s += 1 if f else (-2 if f is False else 0)
            return s

        checked = 0
        classes = list(self.column_classifier.classes_)
        for i in self._rows():
            vals = [work.at[i, c] for c in cols]
            bad = sum(1 for c, v in zip(cols, vals) if fits(c, v) is False)
            if bad < 2:
                continue
            checked += 1
            if checked > MAX_REALIGN_ROWS:
                break
            base = score(vals)
            best, best_score = None, base
            n = len(cols)
            for s in range(n):
                for k in (1, -1, 2, -2):
                    cand = list(vals[:s]) + [vals[j + k] if s <= j + k < n else np.nan for j in range(s, n)]
                    sc = score(cand)
                    new_bad = sum(1 for c, v in zip(cols, cand) if fits(c, v) is False)
                    if sc > best_score and new_bad <= bad - 2:
                        best, best_score = (cand, s, k), sc
                for t in range(s + 1, n):  # two values swapped
                    cand = list(vals)
                    cand[s], cand[t] = cand[t], cand[s]
                    sc = score(cand)
                    new_bad = sum(1 for c, v in zip(cols, cand) if fits(c, v) is False)
                    if sc > best_score and new_bad <= bad - 2:
                        best, best_score = (cand, s, ("swap", t)), sc
            if not best:
                continue
            cand, s, k = best
            moved = [(j, c) for j, c in enumerate(cols) if not _same(cand[j], vals[j]) and not F.is_null(cand[j])]
            probs = []
            if moved:
                X = np.array([F.value_features(F.to_text(cand[j])) for j, _ in moved])
                P = self.column_classifier.predict_proba(X)
                probs = [P[n_, classes.index(c)] if c in classes else 0.0 for n_, (_, c) in enumerate(moved)]
            confidence = 0.55 + 0.4 * (float(np.mean(probs)) if probs else 0.5)
            how = f"swapped with '{cols[k[1]]}'" if isinstance(k, tuple) else f"row shifted {'right' if k > 0 else 'left'} from '{cols[s]}'"
            for j, c in enumerate(cols):
                if not _same(cand[j], vals[j]):
                    if F.is_null(cand[j]):
                        self._set(i, c, np.nan, "anomaly", f"value in the wrong column ({how})", confidence)
                        self._pending[(i, c)] = f"value in the wrong column ({how})"
                    else:
                        self._set(i, c, cand[j], "anomaly", f"realigned: value was in the wrong column ({how})", confidence)

    # ---------------------------------------------------------------- 2. types, formats, categories

    def _repair_format(self, c: str):
        p = self.profiles[c]
        kind = p["kind"]
        work = self._work
        rows = self._rows()
        if kind in ("numeric", "integer"):
            for i in rows:
                v = work.at[i, c]
                if F.is_null(v) or (isinstance(v, (int, float, np.integer, np.floating)) and not isinstance(v, bool)):
                    if isinstance(v, (float, np.floating)) and kind == "integer" and not F.is_null(v) and not float(v).is_integer():
                        self._non_integer(i, c, float(v))
                    continue
                x = F.parse_number(v)
                if x is None:
                    work.at[i, c] = np.nan
                    self._pending[(i, c)] = f"'{F.to_text(v)}' is not a number"
                    continue
                plain = bool(F._NUMBER_RE.match(str(v).strip()))
                if plain:
                    work.at[i, c] = x
                else:
                    eu = "," in str(v) and "." not in str(v)
                    self._set(i, c, x, "format", f"number written as '{F.to_text(v)}' converted", 0.9 if eu else 0.98)
                if kind == "integer" and not float(x).is_integer():
                    self._non_integer(i, c, x)
        elif kind == "date":
            d = p["date"]
            fmt, dayfirst = d["format"], d["dayfirst"]
            for i in rows:
                v = work.at[i, c]
                if F.is_null(v):
                    continue
                if isinstance(v, str) and F.date_format_of(v.strip(), dayfirst) == fmt:
                    continue
                parsed = F.parse_date(v, dayfirst)
                if parsed is None:
                    work.at[i, c] = np.nan
                    self._pending[(i, c)] = f"'{F.to_text(v)}' is not a readable date"
                    continue
                text = parsed.strftime(fmt)
                src = F.date_format_of(str(v).strip(), dayfirst) if isinstance(v, str) else None
                ambiguous = bool(src and src not in (fmt,) and parsed.day <= 12 and parsed.month <= 12 and parsed.day != parsed.month
                                 and any(x in src for x in ("%d/%m", "%m/%d", "%d-%m", "%m-%d", "%d.%m")))
                self._set(i, c, text, "format", f"date format {src or 'free text'} converted to the learned format {fmt}",
                          0.8 if ambiguous else 0.97)
        elif kind == "boolean":
            b = p["boolean"]
            for i in rows:
                v = work.at[i, c]
                if F.is_null(v):
                    continue
                val = F.parse_bool(v)
                if val is None:
                    work.at[i, c] = np.nan
                    self._pending[(i, c)] = f"'{F.to_text(v)}' is not a yes/no value"
                    continue
                token = b["true"] if val else b["false"]
                if F.to_text(v) != token:
                    self._set(i, c, token, "format", f"boolean '{F.to_text(v)}' written as '{token}'", 0.99)
        elif kind == "categorical":
            self._repair_category(c, rows)
        elif kind == "id":
            self._normalize_ids(c, rows)

    def _non_integer(self, i, c, x: float):
        if abs(x - round(x)) <= 0.01:
            self._set(i, c, float(round(x)), "format", "rounded to a whole number", 0.95)
        else:
            self._work.at[i, c] = np.nan
            self._pending[(i, c)] = f"{x:g} is not a whole number"

    def _repair_category(self, c: str, rows: list):
        p = self.profiles[c]
        vocab = p.get("vocab") or {}
        canon = p.get("canon") or {}
        keys = list(canon.keys())
        work = self._work
        cache = {}
        for i in rows:
            v = work.at[i, c]
            if F.is_null(v):
                continue
            t = F.to_text(v)
            if t in vocab:
                continue
            if t not in cache:
                cache[t] = self._match_category(t, canon, keys, p)
            match = cache[t]
            if match is None:
                continue
            if match == "__invalid__":
                work.at[i, c] = np.nan
                self._pending[(i, c)] = f"'{t}' is not one of the learned values of '{c}'"
                continue
            new, conf, action = match
            self._set(i, c, new, "fuzzy", action, conf)

    def _match_category(self, t: str, canon: dict, keys: list, p: dict):
        key = t.strip().casefold()
        if key in canon:
            return canon[key], 0.99, "case/spacing normalized to the learned spelling"
        compact = " ".join(key.split())
        if compact in canon:
            return canon[compact], 0.99, "spacing normalized to the learned spelling"
        if not keys:
            return None
        found = process.extract(compact, keys, scorer=fuzz.ratio, limit=2)
        if found:
            best = found[0]
            second = found[1][1] if len(found) > 1 else 0.0
            margin = best[1] - second
            if best[1] >= FUZZY_MIN_SCORE and margin >= FUZZY_MIN_MARGIN:
                conf = best[1] / 100.0 * (1.0 if margin >= 10 else 0.95)
                return canon[best[0]], conf, f"typo corrected to '{canon[best[0]]}' (similarity {best[1]:.0f}%)"
        if p.get("closed") and (F.parse_number(t) is not None or len(t) <= 1):
            return "__invalid__"
        return None

    def _normalize_ids(self, c: str, rows: list):
        p = self.profiles[c]
        idp = p.get("id") or {}
        shapes = set(p.get("shapes") or [])
        work = self._work
        for i in rows:
            v = work.at[i, c]
            if F.is_null(v) or not isinstance(v, str):
                continue
            t = v.strip()
            new = t
            if p.get("upper") and t.upper() != t and F.shape(t.upper()) in shapes:
                new = t.upper()
            prefix, num, width = F.id_parts(new)
            if num is not None and idp.get("width") and width != idp["width"] and prefix.casefold() == (idp.get("prefix") or "").casefold() \
                    and len(str(num)) <= idp["width"]:
                new = f"{idp['prefix']}{num:0{idp['width']}d}"
            if new != v:
                if new.strip() == v.strip():
                    work.at[i, c] = new
                else:
                    self._set(i, c, new, "key", "identifier normalized to the learned key format", 0.95)

    # ---------------------------------------------------------------- 3. duplicate keys

    def _merge_duplicates(self):
        pk = self.primary_key
        if not pk or pk not in self._work.columns:
            return
        work = self._work
        groups = {}
        for i in self._rows():
            k = F.to_text(work.at[i, pk])
            if k is not None:
                groups.setdefault(k, []).append(i)
        for k, idxs in groups.items():
            if len(idxs) < 2:
                continue
            kept = idxs[0]
            for i in idxs[1:]:
                compatible = all(F.is_null(work.at[kept, c]) or F.is_null(work.at[i, c]) or _same(work.at[kept, c], work.at[i, c])
                                 for c in work.columns)
                if not compatible:
                    self._dup_rows.add(i)
                    continue
                for c in work.columns:
                    if F.is_null(work.at[kept, c]) and not F.is_null(work.at[i, c]):
                        self._pending.pop((kept, c), None)
                        self._set(kept, c, work.at[i, c], "key", f"filled from a duplicate row of key {k}", 0.97)
                self._merged[i] = kept
                record = {str(c): _fmt_value(self._orig.at[i, c]) for c in self._orig.columns}
                self._extra_log.append({"_idx": i, "column": pk, "original": json.dumps(record, default=str),
                                        "repaired_value": f"merged into the row with key {k}", "method": "key",
                                        "action": "true duplicate merged (same key, no conflicting values)", "confidence": 0.99})

    # ---------------------------------------------------------------- 4. impossible values and outliers

    def _relation_holds(self, i, c) -> bool:
        for r in self.relations:
            if c not in (r["target"], r["a"], r["b"]):
                continue
            t, a, b = self._number(i, r["target"]), self._number(i, r["a"]), self._number(i, r["b"])
            if None not in (t, a, b) and abs(t - F.apply_relation(r, a, b)) <= max(0.01 * abs(t), 0.011):
                return True
        return False

    def _repair_impossible(self, c: str):
        p = self.profiles[c]
        work = self._work
        if p["kind"] in ("numeric", "integer"):
            st = p["numeric"]
            span = max(st["max"] - st["min"], st["scale"])
            for pos, i in enumerate(self._rows()):
                x = self._number(i, c)
                if x is None:
                    continue
                if st["nonneg"] and x < 0:
                    cand = -x
                    if st["q01"] * 0.5 <= cand <= st["q99"] * 2 or self._relation_with(i, c, cand):
                        self._set(i, c, cand, "anomaly", "negative value in a column that is never negative: sign corrected", 0.9)
                    else:
                        work.at[i, c] = np.nan
                        self._pending[(i, c)] = f"impossible negative value {x:g}"
                    continue
                z = abs(x - st["median"]) / st["scale"]
                outside = x > st["max"] + 0.5 * span or x < st["min"] - 0.5 * span
                row_anomalous = self._scores is not None and self._scores[self._work.index.get_loc(i)] < self.iso_threshold
                if not outside or not (z > OUTLIER_Z or (row_anomalous and z > OUTLIER_Z_ANOMALOUS_ROW)):
                    continue
                if self._relation_holds(i, c):
                    continue  # a large but consistent value (e.g. a bulk order) is real
                fixed = self._decimal_shift(i, c, x, st)
                if fixed is not None:
                    self._set(i, c, fixed, "anomaly", f"outlier {x:g} (robust z={z:.0f}): decimal point corrected", 0.85)
                else:
                    work.at[i, c] = np.nan
                    self._pending[(i, c)] = f"outlier {x:g} (robust z={z:.0f}, learned range {st['min']:g}..{st['max']:g})"
        elif p["kind"] == "date":
            d = p["date"]
            fmt = d["format"]
            limit = self._now + timedelta(days=1)
            oldest = datetime.fromordinal(max(1, int(d["min"]) - 36500))
            for i in self._rows():
                v = work.at[i, c]
                if F.is_null(v):
                    continue
                parsed = F.parse_date(v, d["dayfirst"])
                if parsed is None:
                    continue
                future = d["no_future"] and parsed > limit
                ancient = parsed < oldest
                if not future and not ancient:
                    continue
                cands = []
                if parsed.day <= 12 and parsed.day != parsed.month:
                    try:
                        cands.append((parsed.replace(month=parsed.day, day=parsed.month), "day and month swapped", 0.75))
                    except ValueError:
                        pass
                try:
                    cands.append((parsed.replace(year=int(d["mode_year"])), f"year corrected to the usual {d['mode_year']}", 0.7))
                except ValueError:
                    pass
                lo, hi = datetime.fromordinal(max(1, int(d["min"]))) - timedelta(days=366), limit
                good = [(x, a, cf) for x, a, cf in cands if lo <= x <= hi]
                what = "date in the future" if future else "implausibly old date"
                if good:
                    x, a, cf = good[0]
                    self._set(i, c, x.strftime(fmt), "anomaly", f"{what}: {a}", cf)
                else:
                    work.at[i, c] = np.nan
                    self._pending[(i, c)] = f"{what} ({F.to_text(v)})"

    def _relation_with(self, i, c, value: float) -> bool:
        for r in self.relations:
            if c not in (r["target"], r["a"], r["b"]):
                continue
            vals = {k: (value if k == c else self._number(i, k)) for k in (r["target"], r["a"], r["b"])}
            if None not in vals.values() and abs(vals[r["target"]] - F.apply_relation(r, vals[r["a"]], vals[r["b"]])) <= max(0.01 * abs(vals[r["target"]]), 0.011):
                return True
        return False

    def _decimal_shift(self, i, c, x: float, st: dict) -> Optional[float]:
        cands = [x / 10 ** k for k in (1, 2, 3)] + [x * 10 ** k for k in (1, 2, 3)]
        cands = [v for v in cands if st["q01"] <= v <= st["q99"]]
        if not cands:
            return None
        ref = self._predict_value(i, c)
        ref = ref[0] if ref else st["median"]
        best = min(cands, key=lambda v: abs(v - ref))
        if self._relation_with(i, c, best) or abs(best - ref) <= 0.25 * max(abs(ref), st["scale"]):
            return round(best, max(st.get("decimals", 0), 0) or 6)
        return None

    # ---------------------------------------------------------------- 5. relations

    def _repair_relation(self, r: dict, derive_missing: bool):
        t_col, a_col, b_col = r["target"], r["a"], r["b"]
        if any(c not in self._work.columns for c in (t_col, a_col, b_col)):
            return
        text = F.relation_text(r)
        for i in self._rows():
            t, a, b = self._number(i, t_col), self._number(i, a_col), self._number(i, b_col)
            if derive_missing:
                missing = [c for c, v in ((t_col, t), (a_col, a), (b_col, b)) if v is None]
                if len(missing) != 1:
                    continue
                c = missing[0]
                if c == t_col:
                    val = F.apply_relation(r, a, b)
                elif r["op"] == "mul":
                    other = b if c == a_col else a
                    if not other:
                        continue
                    val = t / other
                else:
                    val = t - (b if c == a_col else a)
                val = self._round_for(c, val)
                if val is None:
                    continue
                why = self._pending.pop((i, c), "missing value")
                self._set(i, c, val, "predictor", f"{why}: derived from the learned relation {text}", 0.98)
                continue
            if None in (t, a, b):
                continue
            expected = F.apply_relation(r, a, b)
            if abs(t - expected) <= max(0.01 * abs(t), 0.011):
                continue
            # which of the three is wrong: the candidate closest to what the other columns predict
            options = [(t_col, expected, 0.95)]
            if r["op"] == "mul":
                if b:
                    options.append((a_col, t / b, 0.85))
                if a:
                    options.append((b_col, t / a, 0.85))
            else:
                options.append((a_col, t - b, 0.85))
                options.append((b_col, t - a, 0.85))
            best, best_gain = options[0], 0.0
            for c, cand, cf in options[1:]:
                cand = self._round_for(c, cand)
                if cand is None or not self._plausible(c, cand):
                    continue
                pred = self._predict_value(i, c)
                if not pred or self.predictors[c]["type"] != "reg":
                    continue
                scale = self.predictors[c].get("scale") or 1.0
                gain = (abs(self._number(i, c) - pred[0]) - abs(cand - pred[0])) / scale
                if gain > best_gain + 0.5 and pred[1] >= 0.6:
                    best, best_gain = (c, cand, cf), gain
            c, cand, cf = best
            cand = self._round_for(c, cand) if c != t_col else round(cand, 6)
            if cand is None:
                continue
            self._set(i, c, cand, "predictor", f"inconsistent with the learned relation {text}: recalculated", cf)

    def _round_for(self, c: str, val: float) -> Optional[float]:
        p = self.profiles[c]
        if p["kind"] == "integer":
            if abs(val - round(val)) > 0.01:
                return None
            return float(round(val))
        dec = (p.get("numeric") or {}).get("decimals")
        return round(val, max(dec, 2)) if dec is not None else val

    def _plausible(self, c: str, val: float) -> bool:
        st = self.profiles[c].get("numeric") or {}
        if not st:
            return True
        if st.get("nonneg") and val < 0:
            return False
        span = max(st["max"] - st["min"], st["scale"])
        return st["min"] - 0.25 * span <= val <= st["max"] + 0.25 * span

    # ---------------------------------------------------------------- 6. missing values

    def _row_features(self, rows: list, target: str) -> np.ndarray:
        frame = self._work.loc[rows]
        enc = self._encode(frame)
        return self._fill(enc)[:, self.predictors[target]["features"]]

    def _predict_value(self, i, c) -> Optional[tuple]:
        if c not in self.predictors:
            return None
        res = self._predict([i], c)
        return res[0] if res else None

    def _predict(self, rows: list, c: str) -> list:
        """[(value, confidence)] predicted for column c of each row from the row's other columns."""
        pr = self.predictors[c]
        if pr["type"] == "const":
            return [(pr["value"], 0.95)] * len(rows)
        X = self._row_features(rows, c)
        model = pr["model"]
        out = []
        if pr["type"] == "reg":
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                per_tree = np.stack([t.predict(X) for t in model.estimators_])
            mean, std = per_tree.mean(axis=0), per_tree.std(axis=0)
            factor = 0.5 + 0.5 * pr["quality"]
            for m, s in zip(mean, std):
                out.append((float(m), min(0.97, factor * math.exp(-s / max(pr["scale"], 1e-9)))))
        else:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                proba = model.predict_proba(X)
            factor = 0.5 + 0.5 * pr["quality"]
            for row in proba:
                j = int(np.argmax(row))
                out.append((model.classes_[j], min(0.97, float(row[j]) * factor)))
        return out

    def _impute(self, cols: list):
        work = self._work
        # Columns whose blanks carry meaning (missing-value policy: readings not taken, events not happened yet)
        keep = set(self._ctx.get("keep_missing") or ())
        order = sorted(cols, key=lambda c: -(self.predictors.get(c, {}).get("quality", -1.0)))
        for c in order:
            if c == self.primary_key or c in keep:
                continue
            rows = [i for i in self._rows() if F.is_null(work.at[i, c])]
            if not rows:
                continue
            p = self.profiles[c]
            if p["kind"] == "id" and c in self.foreign_keys and c not in self.predictors:
                continue  # an unknown parent key cannot be guessed; the Storage Agent links a placeholder parent
            if c in self.predictors:
                preds = self._predict(rows, c)
                top = self._top_features(c)
                for i, (val, conf) in zip(rows, preds):
                    val = self._decode(c, val)
                    if val is None:
                        continue
                    why = self._pending.pop((i, c), "missing value")
                    self._set(i, c, val, "predictor", f"{why}: predicted by the model from {top}", conf)
            else:
                val, conf, how = self._fallback(c)
                if val is None:
                    continue
                for i in rows:
                    why = self._pending.pop((i, c), "missing value")
                    self._set(i, c, val, "imputer", f"{why}: {how}", conf)
            # a predicted operand lets the learned relations derive the remaining one exactly
            for r in self.relations:
                if c in (r["target"], r["a"], r["b"]):
                    self._repair_relation(r, derive_missing=True)

    def _top_features(self, c: str) -> str:
        pr = self.predictors[c]
        if pr["type"] == "const":
            return "the only value seen in training"
        imp = getattr(pr["model"], "feature_importances_", None)
        names = [self.feature_columns[j] for j in pr["features"]]
        if imp is None or not len(names):
            return "the other columns"
        best = [names[j] for j in np.argsort(imp)[::-1][:2]]
        return ", ".join(best)

    def _decode(self, c: str, val):
        p = self.profiles[c]
        kind = p["kind"]
        if kind == "integer":
            return float(round(float(val)))
        if kind == "numeric":
            dec = p["numeric"].get("decimals", 2)
            return round(float(val), max(dec, 2))
        if kind == "date":
            try:
                d = datetime.fromordinal(max(1, int(float(val))))
            except (ValueError, OverflowError):
                return None
            return d.strftime(p["date"]["format"])
        return val

    def _fallback(self, c: str) -> tuple:
        p = self.profiles[c]
        kind = p["kind"]
        if kind in ("numeric", "integer"):
            v = p["numeric"]["median"]
            return (float(round(v)) if kind == "integer" else v), 0.45, "filled with the learned median (no reliable predictor)"
        if kind == "date":
            d = datetime.fromordinal(int(p["date"]["median"]))
            return d.strftime(p["date"]["format"]), 0.4, "filled with the learned median date"
        if kind in ("categorical", "boolean", "id") and p.get("vocab"):
            value, count = next(iter(p["vocab"].items()))
            share = count / max(sum(p["vocab"].values()), 1)
            return value, round(min(0.9, share), 3), f"filled with the most frequent value ({share:.0%} of training rows)"
        if kind == "text":
            return "Unknown", 0.3, "free text cannot be predicted: placeholder value"
        return None, 0.0, ""

    # ---------------------------------------------------------------- 7. keys

    def _repair_keys(self):
        work = self._work
        pk = self.primary_key
        taken = {str(k) for k in (self._ctx.get("taken_keys") or set())}
        if pk and pk in work.columns:
            dup_rows = self._dup_rows
            prof = self.profiles[pk].get("id") or {}
            prefix = prof.get("prefix") or ""
            for i in self._rows():
                k = F.to_text(work.at[i, pk])
                reason = None
                if k is None:
                    reason = "missing primary key"
                elif k in taken or i in dup_rows:
                    reason = "duplicate primary key with different values"
                if not reason:
                    taken.add(k)
                    continue
                content = json.dumps({str(c): _fmt_value(work.at[i, c]) for c in work.columns if c != pk}, sort_keys=True, default=str)
                base = f"{prefix}SK-{hashlib.sha1(content.encode('utf-8')).hexdigest()[:8].upper()}"
                new, n = base, 2
                while new in taken:
                    new, n = f"{base}-{n}", n + 1
                taken.add(new)
                self._pending.pop((i, pk), None)
                self._set(i, pk, new, "key", f"{reason}: deterministic surrogate key", 0.9 if reason.startswith("missing") else 0.85)
        parents = self._ctx.get("parent_keys") or {}
        for fk in self.foreign_keys:
            known = parents.get(fk)
            if not known or fk not in work.columns:
                # no parent rows to compare with (e.g. an empty parent table): nothing is an orphan yet
                continue
            known = {str(k) for k in known}
            by_upper = {k.strip().upper(): k for k in known}
            placeholders = set()
            for i in self._rows():
                k = F.to_text(work.at[i, fk])
                if k is None or k in known:
                    continue
                if k.strip().upper() in by_upper:
                    self._set(i, fk, by_upper[k.strip().upper()], "key", "foreign key case/spacing matched to the existing parent key", 0.99)
                    continue
                match = self._closest_parent(k, known)
                if match:
                    key, conf = match
                    self._set(i, fk, key, "key", f"unknown foreign key matched to the closest existing parent key '{key}'", conf)
                elif k not in placeholders:
                    # one placeholder parent per unknown key, logged at the first row that needs it
                    placeholders.add(k)
                    self._extra_log.append({"_idx": i, "column": fk, "original": k, "repaired_value": k, "method": "key",
                                            "action": "unknown foreign key: placeholder parent auto_created", "confidence": 0.9})

    @staticmethod
    def _closest_parent(k: str, known: set) -> Optional[tuple]:
        """A parent key that differs only by a typo (not by its number), with a confidence."""
        if len(known) > 200000:
            return None
        prefix, num, _ = F.id_parts(k)
        found = process.extract(k, list(known), scorer=fuzz.ratio, limit=3, score_cutoff=80)
        for key, score, _ in found:
            p2, n2, _ = F.id_parts(key)
            if num is not None and num == n2 and score >= 80:
                return key, round(min(0.95, score / 100), 3)       # same number, typo in the prefix ("0RD-12")
            if sorted(k) == sorted(key) and len(k) == len(key):
                return key, 0.75                                   # two characters transposed
        return None

    # ---------------------------------------------------------------- 8. output

    def _finish(self, cols: list) -> tuple:
        work = self._work
        for c in cols:
            p = self.profiles[c]
            if p["kind"] in ("numeric", "integer"):
                nums = [F.parse_number(v) if not F.is_null(v) else None for v in work[c].tolist()]
                if any(x is None and not F.is_null(v) for x, v in zip(nums, work[c].tolist())):
                    continue  # an unrepaired text value stays as it is
                if p["kind"] == "integer" and all(x is None or float(x).is_integer() for x in nums):
                    work[c] = pd.array([None if x is None else int(x) for x in nums], dtype="Int64")
                else:
                    work[c] = pd.Series([np.nan if x is None else x for x in nums], index=work.index, dtype=float)
            elif p["kind"] == "date":
                fmt = p["date"]["format"]
                work[c] = [v.strftime(fmt) if isinstance(v, datetime) else v for v in work[c].tolist()]
        for c in work.columns:  # untouched columns keep their original dtype
            if c not in cols or not any(k[1] == c for k in self._cells):
                if c in self._orig.columns and str(self._orig[c].dtype) != "object":
                    try:
                        work[c] = work[c].astype(self._orig[c].dtype)
                    except (ValueError, TypeError):
                        pass
        kept = [i for i in work.index if i not in self._merged]
        final = work.loc[kept]
        position = {idx: n + 1 for n, idx in enumerate(final.index)}
        pk = self.primary_key

        def entry(e, repaired):
            target = self._merged.get(e["_idx"], e["_idx"])
            row = position.get(target)
            if row is None:
                return None
            return {"row": row, "column": e["column"], "original": e["original"], "repaired": repaired,
                    "method": e["method"], "action": e["action"], "confidence": e["confidence"],
                    "row_key": _fmt_value(final.at[target, pk]) if pk and pk in final.columns else None}

        log = []
        for (i, c), e in self._cells.items():
            if i in self._merged:
                continue
            before = self._orig.at[i, c] if c in self._orig.columns else None
            if _same(before, work.at[i, c]):
                continue  # changed and changed back, or only re-typed
            item = entry(e, _fmt_value(work.at[i, c]))
            if item:
                log.append(item)
        for e in self._extra_log:
            item = entry(e, e["repaired_value"])
            if item:
                log.append(item)
        log.sort(key=lambda e: (e["row"], str(e["column"])))
        return final.reset_index(drop=True), log

    # ---------------------------------------------------------------- description

    def summary(self) -> dict:
        return {
            "columns": {c: {"kind": p["kind"], "null_rate": p["null_rate"],
                            "predictor": (self.predictors.get(c) or {}).get("type"),
                            "predictor_quality": round((self.predictors.get(c) or {}).get("quality", 0.0), 3) if c in self.predictors else None,
                            "vocabulary": len(p.get("vocab") or {}) if p["kind"] == "categorical" else None,
                            "date_format": (p.get("date") or {}).get("format")}
                        for c, p in self.profiles.items()},
            "primary_key": self.primary_key,
            "foreign_keys": self.foreign_keys,
            "relations": [F.relation_text(r) for r in self.relations],
            "trained_rows": self.trained_rows,
            "isolation_forest": self.isolation is not None,
            "column_classifier": self.column_classifier is not None,
        }
