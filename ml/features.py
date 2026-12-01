"""
Feature extraction for the data-repair model.

Values are described by their type pattern, length and character classes; columns by their kind
(identifier, number, integer, date, boolean, category, free text), value frequencies, numeric
statistics, dominant date format and identifier shape; and the dataset by numeric relations between
columns (e.g. total_price = quantity * unit_price). Everything is measured from the data.
"""
from __future__ import annotations

import math
import re
from collections import Counter
from functools import lru_cache
from datetime import datetime
from typing import Optional

import numpy as np
import pandas as pd
from rapidfuzz import fuzz, process

NULL_TOKENS = {"", "nan", "none", "null", "n/a", "na", "-", "--", "?", "missing", "#n/a", "nil", "undefined", "nat"}
TRUE_TOKENS = {"true", "t", "yes", "y", "1", "on"}
FALSE_TOKENS = {"false", "f", "no", "n", "0", "off"}

_CURRENCY_RE = re.compile(r"(?i)(usd|eur|inr|gbp|jpy|aud|cad|rs\.?|[$€£₹¥])")
_NUMBER_RE = re.compile(r"^[+-]?(\d+\.?\d*|\.\d+)(e[+-]?\d+)?$", re.I)
_THOUSANDS_RE = re.compile(r"^[+-]?\d{1,3}(,\d{3})+(\.\d+)?$")
_EU_THOUSANDS_RE = re.compile(r"^[+-]?\d{1,3}(\.\d{3})+(,\d+)?$")

# Candidate date formats, most specific first. Day-first and month-first variants are both listed;
# the column's learned preference decides which wins for ambiguous values such as 03/04/2024.
DATE_FORMATS = [
    "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d", "%Y%m%d",
    "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %H:%M", "%m/%d/%Y", "%m-%d-%Y", "%m/%d/%y",
    "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d/%m/%y",
    "%d %b %Y", "%d %B %Y", "%d-%b-%Y", "%d-%b-%y", "%b %d %Y", "%B %d %Y", "%b %d, %Y", "%B %d, %Y",
]
_DAYFIRST = {"%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d/%m/%y"}
_MONTHFIRST = {"%m/%d/%Y %H:%M:%S", "%m/%d/%Y %H:%M", "%m/%d/%Y", "%m-%d-%Y", "%m/%d/%y"}

ID_NAME_RE = re.compile(r"(^id$|_id$|^id_|_key$|^key$|_code$|^code$|_no$|_number$|^sku$|uuid)")

KINDS = ("id", "integer", "numeric", "date", "boolean", "categorical", "text")


# ---------------------------------------------------------------- value parsing

def is_null(v) -> bool:
    if v is None:
        return True
    if isinstance(v, float):
        return math.isnan(v)
    if isinstance(v, str):
        return v.strip().lower() in NULL_TOKENS
    try:
        return bool(pd.isna(v))
    except (TypeError, ValueError):
        return False


def to_text(v) -> Optional[str]:
    """The value as the text a person would see, or None when missing."""
    if is_null(v):
        return None
    if isinstance(v, (datetime, pd.Timestamp)):
        return pd.Timestamp(v).strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(v, (float, np.floating)) and float(v).is_integer() and abs(float(v)) < 1e15:
        return str(int(v))
    return str(v).strip()


def parse_number(v) -> Optional[float]:
    """'1,234.50', '$99', '99 USD', '1.234,50', '(12)' -> float; None when the value is not a number."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float, np.integer, np.floating)):
        f = float(v)
        return None if math.isnan(f) or math.isinf(f) else f
    s = str(v).strip()
    if not s or s.lower() in NULL_TOKENS:
        return None
    negative = s.startswith("(") and s.endswith(")")
    if negative:
        s = s[1:-1]
    s = _CURRENCY_RE.sub("", s).replace(" ", "").replace(" ", "").replace("'", "")
    if s.endswith("%"):
        s = s[:-1]
    if s.endswith("-") and s[:-1].replace(".", "").replace(",", "").isdigit():
        s, negative = s[:-1], True
    if "," in s and "." in s:
        s = s.replace(",", "") if s.rfind(".") > s.rfind(",") else s.replace(".", "").replace(",", ".")
    elif "," in s:
        if _THOUSANDS_RE.match(s):
            s = s.replace(",", "")
        elif s.count(",") == 1 and len(s.split(",")[1]) in (1, 2):
            s = s.replace(",", ".")
        else:
            s = s.replace(",", "")
    elif s.count(".") > 1 and _EU_THOUSANDS_RE.match(s):
        s = s.replace(".", "")
    if not _NUMBER_RE.match(s):
        return None
    try:
        f = float(s)
    except ValueError:
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    return -f if negative else f


def parse_bool(v) -> Optional[bool]:
    if isinstance(v, (bool, np.bool_)):
        return bool(v)
    if is_null(v):
        return None
    s = str(v).strip().lower()
    if s.endswith(".0"):
        s = s[:-2]
    if s in TRUE_TOKENS:
        return True
    if s in FALSE_TOKENS:
        return False
    return None


_DAYFIRST_ORDER = [f for f in DATE_FORMATS if f not in _MONTHFIRST] + [f for f in DATE_FORMATS if f in _MONTHFIRST]
_DIGIT_RE = re.compile(r"\d")
_WS_RE = re.compile(r"\s+")
_ORDINAL_RE = re.compile(r"(\d)(st|nd|rd|th)\b")
_DATE_SEP_RE = re.compile(r"[-/.: ]")


def date_format_of(s: str, dayfirst: bool = False) -> Optional[str]:
    """The first candidate format that parses s (day-first formats tried first when dayfirst)."""
    # every candidate format holds a day or a year, so text without a digit is never a date
    if not isinstance(s, str) or not _DIGIT_RE.search(s):
        return None
    return _date_format_of(s, bool(dayfirst))


@lru_cache(maxsize=65536)
def _date_format_of(s: str, dayfirst: bool) -> Optional[str]:
    # columns repeat the same values, so each distinct text is tried against the formats once
    for fmt in (_DAYFIRST_ORDER if dayfirst else DATE_FORMATS):
        try:
            datetime.strptime(s, fmt)
            return fmt
        except ValueError:
            continue
    return None


def parse_date(v, dayfirst: bool = False, lenient: bool = True) -> Optional[datetime]:
    """A date from a value in any common format; lenient also lets pandas try free-form text (slower)."""
    if isinstance(v, pd.Timestamp):
        return None if pd.isna(v) else v.to_pydatetime()
    if isinstance(v, datetime):
        return v
    if v is None or isinstance(v, (bool, int, float, np.number)):
        return None
    s = str(v).strip()
    if not s or len(s) < 6 or s.lower() in NULL_TOKENS or not _DIGIT_RE.search(s):
        return None
    return _parse_date_text(s, bool(dayfirst), bool(lenient))


@lru_cache(maxsize=65536)
def _parse_date_text(s: str, dayfirst: bool, lenient: bool) -> Optional[datetime]:
    # datetime objects are immutable, so a cached result can be shared between callers
    s = _WS_RE.sub(" ", s)
    s = _ORDINAL_RE.sub(r"\1", s)
    fmt = date_format_of(s, dayfirst)
    if fmt:
        return datetime.strptime(s, fmt)
    if not lenient or not _DATE_SEP_RE.search(s):
        return None
    try:
        parsed = pd.to_datetime(s, errors="coerce", dayfirst=dayfirst)
    except (ValueError, OverflowError, TypeError):
        return None
    return None if pd.isna(parsed) else parsed.to_pydatetime()


def shape(v) -> str:
    """Type pattern of a value: letters -> A/a, digits -> 9, runs collapsed ('ORD-00123' -> 'A-9')."""
    s = str(v)
    out = []
    for ch in s:
        c = "9" if ch.isdigit() else ("A" if ch.isupper() else ("a" if ch.isalpha() else ch))
        if not out or out[-1] != c:
            out.append(c)
    return "".join(out)[:24]


def id_parts(s: str) -> tuple:
    """('ORD-', 123, 5) for 'ORD-00123': prefix, number and digit width; (s, None, 0) when no trailing number."""
    m = re.match(r"^(.*?)(\d+)$", s)
    if not m:
        return s, None, 0
    return m.group(1), int(m.group(2)), len(m.group(2))


# ---------------------------------------------------------------- value features

FEATURE_NAMES = [
    "length", "digit_frac", "alpha_frac", "upper_frac", "space_count", "punct_frac", "has_at", "has_dot",
    "has_dash", "has_slash", "has_colon", "is_number", "is_integer", "is_date", "log_magnitude", "decimals",
    "starts_alpha", "ends_digit", "word_count", "is_bool",
]


def value_features(v) -> list:
    """Numeric description of one value, used by the column classifier that realigns shifted values."""
    return list(_value_features("" if v is None else str(v).strip()))


@lru_cache(maxsize=65536)
def _value_features(s: str) -> tuple:
    n = len(s) or 1
    digits = sum(ch.isdigit() for ch in s)
    alpha = sum(ch.isalpha() for ch in s)
    upper = sum(ch.isupper() for ch in s)
    punct = sum((not ch.isalnum()) and not ch.isspace() for ch in s)
    num = parse_number(s) if s else None
    is_int = num is not None and float(num).is_integer()
    dec = len(s.split(".")[1]) if num is not None and "." in s and not is_int else 0
    is_date = 1.0 if (num is None and parse_date(s, lenient=False) is not None) else 0.0
    return (
        float(len(s)), digits / n, alpha / n, upper / n, float(s.count(" ")), punct / n, float("@" in s),
        float("." in s), float("-" in s), float("/" in s), float(":" in s), float(num is not None), float(is_int),
        is_date, math.log10(abs(num) + 1) if num is not None else -1.0, float(min(dec, 6)),
        float(bool(s) and s[0].isalpha()), float(bool(s) and s[-1].isdigit()), float(len(s.split())),
        float(parse_bool(s) is not None and not s.isdigit()),
    )


# ---------------------------------------------------------------- column profiles

def _texts(series: pd.Series) -> list:
    return [t for t in (to_text(v) for v in series.tolist()) if t is not None]


def infer_kind(series: pd.Series, name: str) -> str:
    values = series.tolist()
    texts = [t for t in (to_text(v) for v in values) if t is not None]
    if not texts:
        return "text"
    n = len(texts)
    lowered = str(name).lower()
    distinct = len(set(texts))
    if ID_NAME_RE.search(lowered):
        return "id"
    bools = sum(parse_bool(t) is not None for t in texts)
    only_digits = all(t in ("0", "1", "0.0", "1.0") for t in texts)
    if bools / n >= 0.95 and distinct <= 6 and not only_digits:
        return "boolean"
    nums = [parse_number(v) for v in values if not is_null(v)]
    num_share = sum(x is not None for x in nums) / n
    if num_share >= 0.9:
        good = [x for x in nums if x is not None]
        return "integer" if all(float(x).is_integer() for x in good) else "numeric"
    date_like = sum(parse_date(t, lenient=False) is not None for t in texts[:2000]) / min(n, 2000)
    if date_like >= 0.8:
        return "date"
    avg_repeat = n / max(distinct, 1)
    if distinct <= max(2, min(200, int(0.5 * n))) and avg_repeat >= 2:
        return "categorical"
    return "text"


def _robust_scale(values: np.ndarray) -> float:
    med = float(np.median(values))
    mad = float(np.median(np.abs(values - med)))
    q25, q75 = np.percentile(values, [25, 75])
    scale = max(1.4826 * mad, (q75 - q25) / 1.349, 1e-9)
    if scale <= 1e-9:
        scale = max(abs(med) * 0.05, 1.0)
    return float(scale)


def column_profile(series: pd.Series, name: str, kind: Optional[str] = None) -> dict:
    """Everything the model learns about one column from clean rows."""
    kind = kind or infer_kind(series, name)
    texts = _texts(series)
    n_total = len(series)
    prof = {
        "name": name,
        "kind": kind,
        "rows": n_total,
        "null_rate": round(1 - len(texts) / n_total, 4) if n_total else 0.0,
        "unique_ratio": round(len(set(texts)) / len(texts), 4) if texts else 0.0,
    }
    lengths = np.array([len(t) for t in texts]) if texts else np.array([0])
    prof["length"] = {"mean": float(lengths.mean()), "min": int(lengths.min()), "max": int(lengths.max())}
    shapes = Counter(shape(t) for t in texts)
    covered, top = 0, []
    for s, c in shapes.most_common(20):
        top.append(s)
        covered += c
        if covered >= 0.98 * max(len(texts), 1):
            break
    prof["shapes"] = top
    prof["upper"] = bool(texts) and sum(t == t.upper() for t in texts) / len(texts) >= 0.98
    prof["numeric_text_share"] = round(sum(parse_number(t) is not None for t in texts) / max(len(texts), 1), 4)

    if kind in ("numeric", "integer"):
        vals = np.array([x for x in (parse_number(v) for v in series.tolist()) if x is not None], dtype=float)
        if len(vals) == 0:
            vals = np.array([0.0])
        q = np.percentile(vals, [1, 25, 50, 75, 99])
        decimals = [len(t.split(".")[1]) for t in texts if "." in t and parse_number(t) is not None]
        prof["numeric"] = {
            "min": float(vals.min()), "max": float(vals.max()), "q01": float(q[0]), "q25": float(q[1]),
            "median": float(q[2]), "q75": float(q[3]), "q99": float(q[4]), "mean": float(vals.mean()),
            "std": float(vals.std()), "scale": _robust_scale(vals), "nonneg": bool(vals.min() >= 0),
            "integer": kind == "integer", "decimals": int(np.median(decimals)) if decimals else 0,
        }
    if kind == "date":
        fmts = Counter()
        dayfirst_votes = 0
        parsed = []
        for t in texts:
            parts = re.split(r"[/.\-]", t)
            if len(parts) >= 2 and parts[0].isdigit() and len(parts[0]) <= 2 and int(parts[0]) > 12:
                dayfirst_votes += 1
        dayfirst = dayfirst_votes > 0
        for t in texts:
            f = date_format_of(t, dayfirst)
            if f:
                fmts[f] += 1
            d = parse_date(t, dayfirst)
            if d is not None:
                parsed.append(d)
        ords = np.array([d.toordinal() + d.hour / 24 for d in parsed]) if parsed else np.array([datetime.utcnow().toordinal()])
        years = Counter(d.year for d in parsed)
        prof["date"] = {
            "format": fmts.most_common(1)[0][0] if fmts else "%Y-%m-%d %H:%M:%S",
            "dayfirst": dayfirst,
            "min": float(ords.min()), "max": float(ords.max()), "median": float(np.median(ords)),
            "scale": _robust_scale(ords),
            "no_future": bool(ords.max() <= datetime.utcnow().toordinal() + 1),
            "mode_year": years.most_common(1)[0][0] if years else datetime.utcnow().year,
            "has_time": any(d.hour or d.minute or d.second for d in parsed[:500]),
        }
    if kind == "boolean":
        trues = Counter(t for t in texts if parse_bool(t) is True)
        falses = Counter(t for t in texts if parse_bool(t) is False)
        prof["boolean"] = {"true": trues.most_common(1)[0][0] if trues else "True",
                           "false": falses.most_common(1)[0][0] if falses else "False"}
    if kind in ("categorical", "id", "boolean"):
        counts = Counter(texts)
        prof["vocab"] = dict(counts.most_common(2000))
        prof["canon"] = {}
        for value, _ in counts.most_common():  # the most frequent spelling is the canonical one
            prof["canon"].setdefault(value.strip().casefold(), value)
    if kind == "id":
        parts = [id_parts(t) for t in texts]
        prefixes = Counter(p for p, num, _ in parts if num is not None)
        widths = Counter(w for _, num, w in parts if num is not None)
        prof["id"] = {
            "prefix": prefixes.most_common(1)[0][0] if prefixes else "",
            "width": widths.most_common(1)[0][0] if widths else 0,
            "max_number": max((num for _, num, _ in parts if num is not None), default=0),
            "unique": prof["unique_ratio"] >= 0.999,
        }
    if kind == "categorical":
        counts = Counter(texts)
        prof["closed"] = len(counts) <= 30 and min(counts.values()) >= 3
    return prof


def conforms(prof: dict, v) -> Optional[bool]:
    """Whether a value fits what the column learned; None for a missing value (no evidence either way)."""
    if is_null(v):
        return None
    kind = prof["kind"]
    t = to_text(v)
    if kind in ("numeric", "integer"):
        x = parse_number(v)
        if x is None:
            return False
        return float(x).is_integer() if kind == "integer" else True
    if kind == "date":
        return parse_date(v, prof.get("date", {}).get("dayfirst", False)) is not None
    if kind == "boolean":
        return parse_bool(v) is not None
    if kind == "categorical":
        canon = prof.get("canon") or {}
        if t.strip().casefold() in canon:
            return True
        if prof.get("closed") and canon:
            best = process.extractOne(t.strip().casefold(), list(canon), scorer=fuzz.ratio)
            return bool(best and best[1] >= 80)
        return parse_number(t) is None or prof.get("numeric_text_share", 0) > 0.5
    if kind == "id":
        return shape(t) in set(prof.get("shapes") or []) or shape(t.upper()) in set(prof.get("shapes") or [])
    # free text
    length = prof.get("length") or {}
    if parse_number(t) is not None and prof.get("numeric_text_share", 0) < 0.05:
        return False
    if parse_date(t, lenient=False) is not None and prof.get("numeric_text_share", 0) < 0.05 and "@" not in t:
        return False
    return len(t) <= max(2 * length.get("max", 0), 10)


# ---------------------------------------------------------------- relations between columns

def find_relations(num: pd.DataFrame, tolerance: float = 0.01, min_fit: float = 0.97) -> list:
    """
    Numeric relations that hold on the clean rows: target = a * b and target = a + b.
    `num` holds parsed numbers (NaN where missing).
    """
    cols = list(num.columns)[:15]
    relations = []
    for t in cols:
        for i, a in enumerate(cols):
            for b in cols[i:]:
                if t in (a, b):
                    continue
                frame = num[list(dict.fromkeys([t, a, b]))].dropna()
                if len(frame) < 10:
                    continue
                tv, av, bv = frame[t].to_numpy(), frame[a].to_numpy(), frame[b].to_numpy()
                for op, pred in (("mul", av * bv), ("add", av + bv)):
                    if a == b and op == "add":
                        continue
                    ok = np.abs(tv - pred) <= np.maximum(tolerance * np.abs(tv), 0.011)
                    fit = float(ok.mean())
                    if fit >= min_fit and np.std(tv) > 0:
                        relations.append({"target": t, "op": op, "a": a, "b": b, "fit": round(fit, 4)})
    # keep the best relation per target; a target is never an operand of another kept relation
    best = {}
    for r in sorted(relations, key=lambda r: -r["fit"]):
        if r["target"] in best:
            continue
        used = {x for k in best.values() for x in (k["a"], k["b"])}
        if r["target"] in used or any(k["target"] in (r["a"], r["b"]) for k in best.values()):
            continue
        best[r["target"]] = r
    return list(best.values())


def relation_text(r: dict) -> str:
    return f"{r['target']} = {r['a']} {'*' if r['op'] == 'mul' else '+'} {r['b']}"


def apply_relation(r: dict, a: float, b: float) -> float:
    return a * b if r["op"] == "mul" else a + b
