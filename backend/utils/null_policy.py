"""
Missing-value policy: decides, column by column, what an empty cell *means* and how to handle it.

A blank is not always "unknown". In a `discount` column it usually means "no discount" (so 0 is the
true value); in `delivered_at` it means "not delivered yet" (the blank itself is information); in a
`heart_rate` column it means "not measured", and any number put there, 0 most of all, is a made-up
reading. Filling every numeric blank with 0 and every text blank with "Unknown" ignores all of that.

`plan_nulls` looks at each column's name, its values and its relationship with the other columns and
returns one decision per column with the reason in plain words:

    role            what a blank means                       strategy
    identifier      unknown key/contact (never guessed)      keep
    name/free text  nothing was written                      keep
    event date      it has not happened yet                  keep (meaningful)
    date            unknown date (never guessed)             keep
    measurement     not measured (a guess is a fake reading) keep
    zero default    none happened (discount, refund, bonus)  0
    count           0 if the column never records 0, else    0 / median
                    the typical count
    flag            "not ticked" when only one value is used the opposite value
    quantity        the usual quantity                       most common / median
    derived         computed from other columns              the formula (e.g. qty * unit_price)
    amount/number   estimated from the most similar rows     median of its group / overall median
    category        unknown category, kept visible           "Unknown" / mode of its group

The same decisions drive the Transformation Agent (automatic cleaning), the Review Agent (why a
decision needs a human, and which fix it recommends) and the Human Review data editor.
"""
import re
from typing import Optional

import numpy as np
import pandas as pd

NULL_TOKENS = {"", "nan", "none", "null", "n/a", "na", "-", "#n/a", "nat", "nil"}
UNKNOWN = "Unknown"

# A column is numeric when this share of its filled values are numbers
NUMERIC_SHARE = 0.95
# Above this share missing, averages and group values are estimated from too little real data
MAX_IMPUTE_SHARE = 0.60
# A plain number column of unknown meaning is only estimated while few values are missing
GENERIC_IMPUTE_SHARE = 0.30
# A group column explains a numeric column when the spread inside its groups is this small a share of the
# overall spread; at STRONG it is close to a lookup (each product has one price) and is used automatically
GROUP_EXPLAINS = 0.70
GROUP_STRONG = 0.25
GROUP_MIN_ROWS = 2
GROUP_MAX_GROUPS = 200
# A text column is predicted by a group column when that group's most common value is right this often
GROUP_MODE_ACCURACY = 0.90
# A column is derived from two others when the formula reproduces it on this share of complete rows
DERIVED_MATCH = 0.95
DERIVED_MIN_ROWS = 10
DERIVED_MAX_INPUTS = 20
DERIVED_SAMPLE_ROWS = 5000
CATEGORY_MAX_DISTINCT = 50
CATEGORY_MAX_SHARE = 0.20
MAX_COLUMNS = 200

_DATE_NAME_RE = re.compile(r"(^|_)(date|datetime|timestamp|time|dt|dob|created_at|updated_at)(_|$)|_at$|_on$")
_MONEY_RE = re.compile(r"^\(?-?\s*[$€£₹¥]?\s*-?\d[\d,]*(\.\d+)?\)?$")
TRUE_TOKENS = {"true", "yes", "y", "1", "t"}
FALSE_TOKENS = {"false", "no", "n", "0", "f"}
OPPOSITE = {"true": "false", "yes": "no", "y": "n", "1": "0", "t": "f",
            "false": "true", "no": "yes", "n": "y", "0": "1", "f": "t"}

ID_SUFFIXES = ("id", "key", "uuid", "guid", "code", "sku", "ean", "upc", "isbn", "pk", "ref", "number", "no", "num")
CONTACT_TOKENS = {"email", "mail", "phone", "mobile", "tel", "ssn", "pan", "aadhaar", "aadhar", "passport", "iban", "account",
                  "gstin", "vin", "imei", "ip", "url", "website"}
NAME_TOKENS = {"name", "firstname", "lastname", "fullname", "surname", "username", "company", "organisation", "organization"}
FREE_TEXT_TOKENS = {"description", "desc", "comment", "comments", "note", "notes", "remark", "remarks", "feedback", "review",
                    "message", "text", "address", "street", "summary", "details", "detail", "reason", "body", "title",
                    "subject", "instructions", "bio", "memo"}
EVENT_DATE_TOKENS = {"end", "ended", "ending", "close", "closed", "closing", "resolved", "resolution", "completed", "completion",
                     "complete", "delivered", "delivery", "shipped", "ship", "cancelled", "canceled", "cancellation",
                     "terminated", "termination", "exit", "discharge", "discharged", "expiry", "expires", "expiration",
                     "death", "deceased", "returned", "refunded", "paid", "payment", "last", "churn", "churned", "left",
                     "finished", "finish", "deleted", "archived", "approved", "rejected", "settled", "deactivated",
                     "unsubscribed", "renewal", "followup", "due"}
ZERO_TOKENS = {"discount", "discounts", "refund", "refunds", "rebate", "rebates", "bonus", "bonuses", "commission", "commissions",
               "tip", "tips", "overtime", "penalty", "penalties", "fine", "fines", "fee", "fees", "surcharge", "cashback",
               "coupon", "voucher", "deduction", "deductions", "adjustment", "adjustments", "returns", "defects", "defect",
               "errors", "failures", "complaints", "incidents", "claims", "cancellations", "clicks", "impressions", "likes",
               "shares", "downloads", "absences", "absent", "late", "lates", "chargebacks", "chargeback", "writeoff",
               "overdue", "arrears", "allowance", "incentive", "incentives", "waiver", "credits", "promo", "promotion",
               "shipping", "freight", "donation", "donations", "dividend", "dividends"}
COUNT_PREFIXES = ("num", "n", "no", "count", "cnt", "number", "total", "nb")
COUNT_TOKENS = {"count", "counts", "cnt", "visits", "views", "orders", "purchases", "transactions", "sessions", "calls",
                "attempts", "logins", "items", "tickets", "children", "dependents", "dependants", "employees", "members"}
QUANTITY_TOKENS = {"quantity", "qty", "units", "unit_count", "pieces", "pcs"}
FLAG_PREFIXES = ("is", "has", "was", "can", "should", "did", "does", "will", "opt", "flag")
FLAG_TOKENS = {"flag", "active", "enabled", "verified", "subscribed", "optin", "opted", "consent", "eligible", "approved_flag"}
MEASUREMENT_TOKENS = {"temperature", "temp", "bp", "systolic", "diastolic", "pressure", "glucose", "sugar", "cholesterol",
                      "heart", "hr", "pulse", "bpm", "spo2", "oxygen", "bmi", "weight", "height", "reading", "readings",
                      "sensor", "measurement", "measured", "score", "scores", "rating", "ratings", "marks", "mark", "grade",
                      "test", "lab", "concentration", "ph", "humidity", "voltage",
                      "speed", "latitude", "longitude", "lat", "lon", "lng", "elevation", "altitude", "hemoglobin", "hba1c",
                      "creatinine", "respiratory", "rr", "saturation", "dose", "dosage", "pm25", "pm10", "aqi", "rainfall",
                      "precipitation", "wind", "co2", "nps", "csat", "iq", "gpa", "cgpa", "percentile", "rank", "vital",
                      "vitals", "insulin", "platelets", "wbc", "rbc"}
MONEY_TOKENS = {"price", "cost", "rate", "salary", "wage", "wages", "income", "pay", "fare", "rent", "premium", "mrp",
                "amount", "revenue", "sales", "value", "spend", "spent", "budget", "balance", "profit", "margin", "age",
                "duration", "tenure", "distance", "size", "area", "capacity", "stock", "inventory"}

# Roles whose blank carries information, so it is not counted against data quality
MEANINGFUL_ROLES = ("event_date", "free_text")

ROLE_LABELS = {
    "identifier": "an identifier or contact detail", "name": "a name", "free_text": "free text",
    "event_date": "the date of an event that may not have happened yet", "date": "a date",
    "measurement": "a measured or observed value", "zero_default": "an amount that only exists when something happened",
    "count": "a count", "flag": "a yes/no flag", "quantity": "a quantity", "amount": "an amount or numeric attribute",
    "number": "a number", "category": "a category", "text": "text", "empty": "an empty column",
}


def is_date_column_name(col: str) -> bool:
    """Matches date-like column names as whole tokens, so e.g. 'runtime_sec' or 'candidate' are not dates."""
    return bool(_DATE_NAME_RE.search(str(col).lower()))


def tokens(col) -> list:
    return [t for t in re.split(r"[^a-z0-9]+", str(col).lower()) if t]


# Text columns longer than this are parsed once per distinct value (they repeat values heavily)
DISTINCT_MIN_ROWS = 2000


def _per_distinct(series: pd.Series, fn) -> Optional[pd.Series]:
    """
    fn(series) computed on each distinct value once and mapped back, for long text columns with repeats;
    None when that does not apply. Only all-text columns qualify: there equal values are the same string,
    so an element-wise fn gives exactly the result it would on every row.
    """
    if len(series) < DISTINCT_MIN_ROWS or pd.api.types.infer_dtype(series, skipna=True) != "string":
        return None
    codes, _ = pd.factorize(series, use_na_sentinel=False)
    n_distinct = int(codes.max()) + 1
    if n_distinct > 0.5 * len(series):
        return None
    # codes are numbered in order of first appearance, so these are the first rows of each distinct value
    _, first_rows = np.unique(codes, return_index=True)
    out = fn(series.iloc[first_rows]).to_numpy()
    return pd.Series(out[codes], index=series.index, name=series.name)


def missing_mask(series: pd.Series) -> pd.Series:
    """True where a cell is empty or a null placeholder ("", "N/A", "null", ...)."""
    fast = _per_distinct(series, missing_mask)
    if fast is not None:
        return fast.astype(bool)
    mask = series.isna()
    if pd.api.types.is_object_dtype(series) or pd.api.types.is_string_dtype(series):
        mask = mask | series.astype(str).str.strip().str.lower().isin(NULL_TOKENS)
    return mask.fillna(True).astype(bool)


def to_numbers(series: pd.Series) -> pd.Series:
    """Numbers in a column, reading "$1,250.00" and "(30)" style values; anything else is NaN."""
    if pd.api.types.is_bool_dtype(series):
        return pd.Series(np.nan, index=series.index)
    if pd.api.types.is_numeric_dtype(series):
        return pd.to_numeric(series, errors="coerce").astype(float)
    fast = _per_distinct(series, to_numbers)
    if fast is not None:
        return fast.astype(float)
    text = series.astype(str).str.strip()
    negative = text.str.startswith("(") & text.str.endswith(")")
    cleaned = text.str.replace(r"[\s,$€£₹¥()]", "", regex=True)
    nums = pd.to_numeric(cleaned.where(text.str.match(_MONEY_RE)), errors="coerce")
    return nums.where(~negative, -nums.abs()).astype(float)


def lossless_numbers(series: pd.Series) -> Optional[pd.Series]:
    """The column as numbers when every filled value is one (so nothing is lost), else None."""
    if pd.api.types.is_numeric_dtype(series) or pd.api.types.is_bool_dtype(series):
        return None
    filled = ~missing_mask(series)
    if not filled.any():
        return None
    text = series[filled].astype(str).str.strip()
    # Leading zeros ("00123", zip and account codes) would be lost as numbers
    if text.str.match(r"^-?0\d").any():
        return None
    nums = to_numbers(series)
    if nums[filled].notna().all():
        nums = nums.where(filled)
        if (nums.dropna() % 1 == 0).all():
            return nums.astype("Int64")
        return nums
    return None


def _is_integer(values: pd.Series) -> bool:
    return len(values) > 0 and bool((values % 1 == 0).all())


def _number(value: float, integer: bool):
    return int(round(value)) if integer else round(float(value), 4)


def _bool_tokens(values: pd.Series) -> Optional[set]:
    if len(values) >= DISTINCT_MIN_ROWS and pd.api.types.infer_dtype(values, skipna=True) == "string":
        values = pd.Series(values.unique(), dtype=values.dtype)  # the set of tokens only depends on the distinct values
    lowered = values.astype(str).str.strip().str.lower().unique()
    if len(lowered) > 2:  # a yes/no column has at most two answers; this also avoids reading thousands of values
        return None
    lowered = set(lowered)
    return lowered if lowered and lowered <= (TRUE_TOKENS | FALSE_TOKENS) and len(lowered) <= 2 else None


# ---------- understanding a column ----------

def column_role(df: pd.DataFrame, col: str, missing: Optional[pd.Series] = None) -> str:
    series = df[col]
    missing = missing_mask(series) if missing is None else missing
    observed = series[~missing]
    toks = tokens(col)
    tokset = set(toks)
    name = "_".join(toks)
    if observed.empty:
        return "empty"

    nums = to_numbers(observed)
    numeric = nums.notna().mean() >= NUMERIC_SHARE
    bools = _bool_tokens(observed)
    flag_name = bool((len(toks) > 1 and toks[0] in FLAG_PREFIXES) or tokset & FLAG_TOKENS)
    # yes/no text is a flag whatever its name; 0/1 numbers only when the name says so (a quantity of 1s is not a flag)
    if pd.api.types.is_bool_dtype(series) or (bools is not None and (flag_name or not bools <= {"0", "1"})):
        return "flag"
    if is_date_column_name(col) or pd.api.types.is_datetime64_any_dtype(series):
        return "event_date" if tokset & EVENT_DATE_TOKENS else "date"
    if tokset & CONTACT_TOKENS or name == "id" or (len(toks) > 1 and toks[-1] in ID_SUFFIXES and toks[0] not in COUNT_PREFIXES):
        return "identifier"
    if tokset & NAME_TOKENS:
        return "name"
    if tokset & MEASUREMENT_TOKENS and numeric:
        return "measurement"
    if numeric:
        if tokset & ZERO_TOKENS:
            return "zero_default"
        if tokset & QUANTITY_TOKENS or name in QUANTITY_TOKENS:
            return "quantity"
        if tokset & MONEY_TOKENS:  # before counts: "total_price" is an amount, "total_orders" a count
            return "amount"
        if tokset & COUNT_TOKENS or (len(toks) > 1 and toks[0] in COUNT_PREFIXES and "id" not in tokset):
            return "count"
        return "number"
    if tokset & FREE_TEXT_TOKENS:
        return "free_text"
    distinct = observed.astype(str).str.strip().nunique()
    if distinct <= CATEGORY_MAX_DISTINCT or distinct <= CATEGORY_MAX_SHARE * len(observed):
        return "category"
    lengths = observed.astype(str).str.len()
    return "free_text" if lengths.median() > 40 else "text"


def _group_candidates(df: pd.DataFrame, col: str, roles: dict) -> list:
    out = []
    for g in df.columns:
        # Groups are categories (product, region, plan, yes/no), never numbers or keys
        if g == col or roles.get(g) not in ("category", "flag"):
            continue
        n = df[g].nunique(dropna=True)
        if 2 <= n <= GROUP_MAX_GROUPS and n < 0.5 * len(df):
            out.append(g)
    return out


def best_numeric_group(df: pd.DataFrame, col: str, nums: pd.Series, roles: dict) -> Optional[tuple]:
    """(group column, spread ratio): the column whose groups best explain the numbers, if any does."""
    observed = nums.dropna()
    if len(observed) < 10:
        return None
    overall = float(observed.std())
    if not overall or not np.isfinite(overall):
        return None
    best = None
    for g in _group_candidates(df, col, roles):
        keys = df.loc[observed.index, g].astype(str).where(~missing_mask(df.loc[observed.index, g]))
        frame = pd.DataFrame({"g": keys, "v": observed}).dropna()
        sizes = frame.groupby("g")["v"].transform("size")
        frame = frame[sizes >= GROUP_MIN_ROWS]
        if len(frame) < 0.5 * len(observed) or frame["g"].nunique() < 2:
            continue
        within = float(np.sqrt(((frame["v"] - frame.groupby("g")["v"].transform("mean")) ** 2).mean()))
        ratio = within / overall
        if ratio <= GROUP_EXPLAINS and (best is None or ratio < best[1]):
            best = (g, ratio)
    return best


def best_text_group(df: pd.DataFrame, col: str, observed_mask: pd.Series, roles: dict) -> Optional[tuple]:
    """(group column, accuracy): the column whose groups nearly determine this text column, if any."""
    values = df.loc[observed_mask, col].astype(str).str.strip()
    if len(values) < 10:
        return None
    baseline = values.value_counts(normalize=True).iloc[0]
    best = None
    for g in _group_candidates(df, col, roles):
        keys = df.loc[observed_mask, g].astype(str).where(~missing_mask(df.loc[observed_mask, g]))
        frame = pd.DataFrame({"g": keys, "v": values}).dropna()
        if len(frame) < 0.5 * len(values):
            continue
        modes = frame.groupby("g")["v"].agg(lambda s: s.value_counts().index[0])
        accuracy = float((frame["v"] == frame["g"].map(modes)).mean())
        if accuracy >= GROUP_MODE_ACCURACY and accuracy > baseline + 0.1 and (best is None or accuracy > best[1]):
            best = (g, accuracy)
    return best


def find_formula(df: pd.DataFrame, col: str, numbers: dict) -> Optional[dict]:
    """A product, sum, quotient or difference of two other columns that reproduces this one on its complete rows."""
    target = numbers[col]
    known = target.dropna()
    if len(known) < DERIVED_MIN_ROWS or not known.std():
        return None
    # Matching is tested on a sample of complete rows, so wide files stay fast; plain arrays keep the many pairs cheap
    sample = known.index[:DERIVED_SAMPLE_ROWS]
    blanks = target.index[target.isna()]
    others = [c for c in numbers if c != col][:DERIVED_MAX_INPUTS]
    t = target.loc[sample].to_numpy(dtype=float)
    tolerance = np.maximum(0.005 * np.abs(t), 0.01)
    xs = {c: numbers[c].loc[sample].to_numpy(dtype=float) for c in others}
    # The formula must be able to fill something: rows where the column is empty but the inputs are not
    at_blanks = {c: numbers[c].loc[blanks].notna().to_numpy() for c in others}
    candidates = []
    # a * b and a + b, and their inverses for a factor of another column (quantity = total_price / unit_price)
    pairs = [(a, b, kind) for i, a in enumerate(others) for b in others[i + 1:] for kind in ("product", "sum")]
    pairs += [(a, b, kind) for a in others for b in others if a != b for kind in ("quotient", "difference")]
    with np.errstate(all="ignore"):
        for a, b, kind in pairs:
            if not (at_blanks[a] & at_blanks[b]).any():
                continue
            values = _compute_arrays(xs[a], xs[b], kind)
            both = np.isfinite(values)
            if both.sum() < DERIVED_MIN_ROWS:
                continue
            match = float((np.abs(t[both] - values[both]) <= tolerance[both]).mean())
            if match >= DERIVED_MATCH:
                candidates.append((match, -FORMULA_KINDS.index(kind), a, b, kind))
    if not candidates:
        return None
    # best match first; on a tie the simpler formula (a product before a quotient)
    match, _, a, b, kind = max(candidates)
    return {"kind": kind, "columns": [a, b], "match": round(match, 4)}


FORMULA_KINDS = ("product", "sum", "quotient", "difference")
_FORMULA_SIGNS = {"product": "*", "sum": "+", "quotient": "/", "difference": "-"}


def _compute_arrays(a: np.ndarray, b: np.ndarray, kind: str) -> np.ndarray:
    if kind == "quotient":
        return np.where(b != 0, a / np.where(b != 0, b, 1), np.nan)
    return a * b if kind == "product" else a + b if kind == "sum" else a - b


def compute_formula(a: pd.Series, b: pd.Series, kind: str) -> pd.Series:
    """a * b, a + b, a / b or a - b; a division by zero gives no value."""
    if kind == "product":
        return a * b
    if kind == "sum":
        return a + b
    if kind == "quotient":
        return (a / b.where(b != 0)).replace([np.inf, -np.inf], np.nan)
    if kind == "difference":
        return a - b
    raise ValueError(f"Unknown formula kind '{kind}'")


def formula_text(formula: dict) -> str:
    a, b = formula["columns"]
    return f"{a} {_FORMULA_SIGNS.get(formula['kind'], '?')} {b}"


def evaluate_formula(df: pd.DataFrame, formula: dict) -> pd.Series:
    a, b = (to_numbers(df[c]) if c in df.columns else pd.Series(np.nan, index=df.index) for c in formula["columns"])
    return compute_formula(a, b, formula["kind"])


# ---------- deciding ----------

def _decision(col, role, strategy, reason, **extra) -> dict:
    return {"column": col, "role": role, "strategy": strategy, "reason": reason, **extra}


def decide(df: pd.DataFrame, col: str, roles: Optional[dict] = None, numbers: Optional[dict] = None) -> dict:
    """How empty cells of one column should be handled, with the reason. See the module docstring."""
    roles = roles if roles is not None else {c: column_role(df, c) for c in df.columns[:MAX_COLUMNS]}
    missing = missing_mask(df[col])
    n_missing, rows = int(missing.sum()), len(df)
    share = n_missing / rows if rows else 0.0
    role = roles.get(col) or column_role(df, col, missing)
    base = {"missing": n_missing, "rows": rows, "share": round(share, 4)}
    what = ROLE_LABELS.get(role, "data")
    label = f"'{col}' holds {what}"

    if role == "empty":
        return _decision(col, role, "keep", f"'{col}' has no values at all, so there is nothing to estimate from.", **base)
    if role == "identifier":
        return _decision(col, role, "keep", f"{label}; a made-up key would link the row to the wrong record, so blanks stay empty "
                         "(rows without a required key are rejected at load and listed for review).", **base)
    if role == "name":
        return _decision(col, role, "keep", f"{label}; a name cannot be guessed, so blanks stay empty.", **base)
    if role == "free_text":
        return _decision(col, role, "keep", f"{label}; an empty entry means nothing was written, which is information in itself.",
                         meaningful=True, **base)
    if role == "event_date":
        return _decision(col, role, "keep", f"{label}: an empty '{col}' usually means the event has not happened yet "
                         "(still open, not delivered, still active), so the blank is kept as it is.", meaningful=True, **base)
    if role == "date":
        return _decision(col, role, "keep", f"{label}; a guessed date would put the row in the wrong period of every time "
                         "analysis, so blanks stay empty.", **base)
    if role == "measurement":
        return _decision(col, role, "keep", f"{label}: each value is an observation. Filling it would invent a reading "
                         "(and 0 is usually an impossible one), so blanks stay empty and are left out of averages.", **base)

    observed = df.loc[~missing, col]
    if role == "flag":
        present = _bool_tokens(observed) or {str(v).lower() for v in observed.unique()}
        if len(present) == 1:
            only = next(iter(present))
            sample = str(observed.iloc[0]).strip()
            opposite = OPPOSITE.get(only, "false")
            fill = (opposite.capitalize() if sample[:1].isupper() else opposite)
            if pd.api.types.is_bool_dtype(df[col]):
                fill = not bool(observed.iloc[0])
            return _decision(col, role, "value", f"{label} that only ever records '{sample}': it works like a checkbox, so an "
                             f"empty cell means '{fill}'.", value=fill, **base)
        return _decision(col, role, "keep", f"{label} that uses both answers, so a blank is genuinely unknown; guessing would "
                         "change the yes/no counts.", **base)

    if role in ("zero_default", "count", "quantity", "amount", "number"):
        nums = numbers[col] if numbers and col in numbers else to_numbers(df[col])
        values = nums[~missing].dropna()
        integer = _is_integer(values)
        formula = find_formula(df, col, numbers) if numbers and col in numbers else None
        extra = {"formula": formula} if formula else {}
        derived_note = (f" Where '{formula_text(formula)}' is known the value is computed from it (it matches "
                        f"{formula['match']:.0%} of complete rows).") if formula else ""

        if role == "zero_default":
            return _decision(col, role, "value", f"{label}: a blank means nothing was charged or happened, so the true value is 0."
                             + derived_note, value=0, **extra, **base)
        if role == "count":
            if not (values == 0).any():
                return _decision(col, role, "value", f"{label} that never records 0, so blanks are how the source writes "
                                 "\"none\"; they become 0." + derived_note, value=0, **extra, **base)
        if role == "quantity":
            counts = values.value_counts(normalize=True)
            if len(counts) and counts.iloc[0] >= 0.5:
                fill = _number(counts.index[0], integer)
                return _decision(col, role, "value", f"{label}; {counts.iloc[0]:.0%} of rows have {fill}, so a blank is most "
                                 f"likely {fill}." + derived_note, value=fill, **extra, **base)

        limit = GENERIC_IMPUTE_SHARE if role == "number" else MAX_IMPUTE_SHARE
        if share > limit and not formula:
            return _decision(col, role, "keep", f"{label} but {share:.0%} of it is missing: an estimate would be mostly invented, "
                             "so blanks stay empty for a person to decide.", **base)
        if values.empty:
            return _decision(col, role, "keep", f"'{col}' has no numbers to estimate from.", **extra, **base)

        group = best_numeric_group(df, col, nums.where(~missing), roles)
        if group and (group[1] <= GROUP_STRONG or role in ("amount", "quantity", "count")):
            g, ratio = group
            keys = df[g].astype(str)
            medians = values.groupby(keys[values.index]).median()
            group_values = {k: _number(v, integer) for k, v in medians.items()}
            overall = _number(values.median(), integer)
            return _decision(col, role, "group_median", f"{label} that depends on '{g}' (values vary {1 - ratio:.0%} less within "
                             f"each '{g}' than overall), so each blank gets the median of rows with the same '{g}'."
                             + derived_note, group_by=g, group_values=group_values, value=overall, explains=round(1 - ratio, 4),
                             **extra, **base)
        fill = _number(values.median(), integer)
        skew = abs(float(values.mean()) - float(values.median())) / (float(values.std()) or 1.0)
        why = "the median (not the average, which a few large values would pull)" if skew > 0.2 else "the median"
        if role == "count":
            label = f"{label} that also records real zeros, so a blank is unknown, not 0;"
        return _decision(col, role, "median", f"{label}; blanks get {why}, {fill}." + derived_note, value=fill, **extra, **base)

    # Categories and other text
    if share > MAX_IMPUTE_SHARE:
        return _decision(col, role, "keep", f"{label} but {share:.0%} of it is missing, so blanks stay empty for a person to decide.",
                         **base)
    group = best_text_group(df, col, ~missing, roles)
    if group:
        g, accuracy = group
        keys = df[g].astype(str)
        values = observed.astype(str).str.strip()
        modes = values.groupby(keys[values.index]).agg(lambda s: s.value_counts().index[0])
        return _decision(col, role, "group_mode", f"{label} that is determined by '{g}' (the most common '{col}' of each '{g}' "
                         f"is right for {accuracy:.0%} of rows), so blanks get the value of rows with the same '{g}'.",
                         group_by=g, group_values=modes.to_dict(), value=UNKNOWN, explains=round(accuracy, 4), **base)
    if role == "category":
        return _decision(col, role, "value", f"{label}; blanks become '{UNKNOWN}' so they stay visible as their own group instead "
                         "of being counted as the most common category.", value=UNKNOWN, **base)
    return _decision(col, role, "keep", f"{label} with many different values; a guess would be wrong, so blanks stay empty.", **base)


def plan_nulls(df: pd.DataFrame, skip: tuple = ()) -> dict:
    """A decision for every column with empty cells (and none for complete ones)."""
    columns = list(df.columns[:MAX_COLUMNS])
    masks = {c: missing_mask(df[c]) for c in columns}
    with_missing = [c for c in columns if masks[c].any() and c not in skip]
    if not with_missing:
        return {}
    roles = {c: column_role(df, c, masks[c]) for c in columns}
    numbers = {}
    for c in columns:
        if roles[c] in ("zero_default", "count", "quantity", "amount", "number", "measurement"):
            numbers[c] = to_numbers(df[c]).where(~masks[c])
    return {c: decide(df, c, roles, numbers) for c in with_missing}


# ---------- applying ----------

def apply_decision(df: pd.DataFrame, decision: dict) -> int:
    """Fills one column of df in place following a decision; returns how many cells were filled."""
    col = decision["column"]
    if col not in df.columns:
        return 0
    missing = missing_mask(df[col])
    if not missing.any():
        return 0
    before = int(missing.sum())
    filled = df[col].where(~missing)

    formula = decision.get("formula")
    if formula:
        computed = evaluate_formula(df, formula)
        integer = pd.api.types.is_integer_dtype(df[col])
        use = missing & computed.notna()
        if use.any():
            filled = filled.astype(object)
            filled[use] = computed[use].map(lambda v: _number(v, integer))
            missing = missing & ~use

    strategy = decision["strategy"]
    if strategy in ("value", "median"):
        if missing.any():
            filled = filled.astype(object)
            filled[missing] = decision["value"]
    elif strategy in ("group_median", "group_mode"):
        keys = df[decision["group_by"]].astype(str) if decision["group_by"] in df.columns else pd.Series("", index=df.index)
        by_group = keys.map(decision["group_values"])
        fallback = decision.get("value")
        filled = filled.astype(object)
        filled[missing] = by_group[missing].where(by_group[missing].notna(), fallback)

    filled = filled.infer_objects()
    if pd.api.types.is_numeric_dtype(df[col]) and not pd.api.types.is_numeric_dtype(filled):
        numeric = pd.to_numeric(filled, errors="coerce")
        if numeric.notna().sum() == filled.notna().sum():
            filled = numeric
    # Whole numbers stay whole: a blank made pandas read "3" as 3.0, which would be written back as "3.0"
    if pd.api.types.is_float_dtype(filled) and filled.notna().any() and bool((filled.dropna() % 1 == 0).all()):
        filled = filled.astype("Int64")
    df[col] = filled
    return before - int(missing_mask(df[col]).sum())


def describe_fill(decision: dict) -> str:
    """What the blanks became, for the transformation history."""
    parts = []
    if decision.get("formula"):
        parts.append(formula_text(decision["formula"]))
    strategy = decision["strategy"]
    if strategy in ("value", "median"):
        parts.append(str(decision["value"]))
    elif strategy == "group_median":
        parts.append(f"median of each '{decision['group_by']}' group")
    elif strategy == "group_mode":
        parts.append(f"most common value of each '{decision['group_by']}' group")
    return ", then ".join(parts) if parts else "kept empty"


def public(decision: dict) -> dict:
    """A decision without its lookup tables, small enough to store with the run."""
    return {k: v for k, v in decision.items() if k != "group_values"}
