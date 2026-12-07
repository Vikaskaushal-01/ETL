"""
Review Agent: decides which runs need a human.

The other agents always produce *something*: nulls get a default, invalid numbers are coerced,
duplicates are dropped and bad rows are rejected. Some of those automatic choices change what the
data says (a column that is 60% imputed, missing values concentrated in one group, a run that
crashed), so this agent re-reads the raw and cleaned data after a run and lists every problem a
person should decide on, each with what happened, how it affects the dataset and what to do.
It also watches what arrives: sensitive data (card numbers, national IDs, secrets), and changes
against the previous upload of the same file (columns removed, renamed or retyped, far fewer rows).
The checks are computed from the data, so they work without an LLM.
"""
import difflib
import logging
import os
import time
from typing import Optional

import numpy as np
import pandas as pd

from agents.transformation_agent.transformation_agent import is_date_column_name, parse_dates, standardize_column_name
from backend.utils import null_policy, pii
from backend.utils.data_editor import describe_filter, reason_filter
from backend.utils.file_utils import read_dataset
from backend.utils.text import plural, verb

logger = logging.getLogger("etl_review_agent")

# Rows read from each file for the checks (large files are sampled)
REVIEW_SAMPLE_ROWS = int(os.getenv("REVIEW_SAMPLE_ROWS", "100000"))
# Share of a column that is missing before its imputation is worth a look / a decision
MISSING_MEDIUM = 0.10
MISSING_HIGH = 0.40
# Imputation that moves a numeric column's mean or shrinks its spread by this much distorts it
MEAN_SHIFT = 0.10
STD_SHRINK = 0.20
# Share of a text column that ends up as the filled placeholder ("Unknown")
PLACEHOLDER_SHARE = 0.20
# Missing values are "not at random" when their rate differs this much between groups of another column
MNAR_GAP = 0.30
MNAR_MIN_GROUP_ROWS = 5
MNAR_MIN_NULLS = 3
MNAR_MAX_GROUPS = 20
DUPLICATE_RATE = 0.10
REJECTED_HIGH = 0.10
# Values beyond quartile +/- OUTLIER_FENCE * IQR are extreme
OUTLIER_FENCE = 3.0
OUTLIER_MIN_ROWS = 20
OUTLIER_MAX_SHARE = 0.05
# A text column whose values are mostly numbers, with some that are not
MIXED_TYPE_MIN_NUMERIC = 0.5
MAX_COLUMNS_CHECKED = 60

SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2}
# Only these send a run to Human Review; medium problems are written to the process log as notes
REVIEW_SEVERITIES = ("critical", "high")
# Within a severity, problems that affect the whole run or bias the data come first
CATEGORY_ORDER = ["Pipeline failure", "File", "Schema drift", "Volume", "Validation", "ML repair", "Sensitive data", "Bias risk",
                  "Missing values", "Data types", "Outliers", "Duplicates"]
# A column whose filled values are at least this share numbers holds numbers
NUMBER_COLUMN_SHARE = 0.95
# Renamed columns: names at least this similar, with the same kind of values
RENAME_SIMILARITY = 0.6
# Rows compared with the previous upload of the same file
VOLUME_MIN_PREVIOUS_ROWS = 20
VOLUME_DROP_HIGH = 0.5
VOLUME_DROP_MEDIUM = 0.75
VOLUME_GROWTH = 3.0
NULL_TOKENS = null_policy.NULL_TOKENS
POSITIVE_NAME_TOKENS = ("price", "amount", "quantity", "qty", "total", "cost", "revenue", "age")

# Known failure messages and what they mean for the person fixing the file
CRASH_EXPLANATIONS = [
    (("no columns to parse", "emptydataerror", "no data rows"), "The file is empty or has no header row.",
     "Check the export produced data, then upload the file again."),
    (("codec can't decode", "unicodedecodeerror"), "The file's text encoding could not be read.",
     "Save the file as UTF-8 (in Excel: Save As > CSV UTF-8) and upload it again."),
    (("error tokenizing", "expected", "fields in line"), "Rows have different numbers of columns, usually a delimiter or quoting problem.",
     "Open the file, look at the line named in the error and fix the stray delimiter or unclosed quote."),
    (("badzipfile", "excel file format", "not a zip file"), "The spreadsheet is damaged or is not a real Excel file.",
     "Re-export the spreadsheet from its source application, or save it as CSV."),
    (("unsupported", "unknown file"), "The file type is not supported.",
     "Convert the file to CSV, TSV, XLSX or JSON."),
    (("memoryerror", "out of memory"), "The file is too large to process in memory.",
     "Split the file into smaller parts and upload them separately."),
]


def _issue(code, severity, category, title, problem, impact, action, column=None, evidence=None, rows=None, fixes=None) -> dict:
    """`rows` is a row filter for the data editor; `fixes` are edits a reviewer can apply in one click."""
    return {
        "code": code,
        "severity": severity,
        "category": category,
        "column": column,
        "title": title,
        "problem": problem,
        "impact": impact,
        "action": action,
        "evidence": evidence or {},
        "rows": rows,
        "fixes": fixes or [],
    }


def _fix(label: str, op: dict, needs: Optional[str] = None, recommended: bool = False) -> dict:
    """
    A suggested edit; `needs` names a value the reviewer has to type first (e.g. "replace"). `recommended`
    marks the fix the missing-value policy would choose for this column.
    """
    return {"label": label, "op": op, "needs": needs, "recommended": recommended}


def _fill(col: str, strategy: str, **extra) -> dict:
    return {"op": "fill_missing", "column": col, "strategy": strategy, **extra}


def _order_and_entity(raw: pd.DataFrame, plan: dict, col: str) -> tuple:
    """A date column to put readings in order, and a repeating id (patient, sensor, store) to keep series apart."""
    roles = {c: (plan.get(c) or {}).get("role") or null_policy.column_role(raw, c) for c in raw.columns[:null_policy.MAX_COLUMNS]}
    dates = [c for c, r in roles.items() if r in ("date", "event_date") and c != col and raw[c].notna().mean() > 0.9]
    order = next((c for c in dates if "event" not in roles[c]), dates[0] if dates else None)
    entity = next((c for c, r in roles.items() if r == "identifier" and 1 < raw[c].nunique() < 0.5 * len(raw)), None)
    return order, entity


def _fill_fixes(raw: pd.DataFrame, col: str, decision: dict, plan: dict) -> list:
    """The policy's own choice first (marked recommended), then the reasonable alternatives."""
    role, strategy, value, group = decision["role"], decision["strategy"], decision.get("value"), decision.get("group_by")
    numeric = role in ("zero_default", "count", "quantity", "amount", "number", "measurement")
    fixes, used = [], set()

    def add(label, op, recommended=False, needs=None):
        key = (op.get("strategy"), str(op.get("value")), op.get("group_by"))
        if key not in used:
            used.add(key)
            fixes.append(_fix(label, op, needs=needs, recommended=recommended))

    if decision.get("formula"):
        f = decision["formula"]
        add(f"Compute empty '{col}' as {null_policy.formula_text(f)}", _fill(col, "derived", formula=f), recommended=True)
    if strategy == "group_median":
        add(f"Fill empty '{col}' with the median of each '{group}'", _fill(col, "group_median", group_by=group), recommended=True)
    elif strategy == "group_mode":
        add(f"Fill empty '{col}' with the most common value of each '{group}'", _fill(col, "group_mode", group_by=group), recommended=True)
    elif strategy == "median":
        add(f"Fill empty '{col}' with the median ({value})", _fill(col, "median"), recommended=True)
    elif strategy == "value":
        add(f"Fill empty '{col}' with '{value}'", _fill(col, "value", value=str(value)), recommended=True)

    if numeric:
        if role == "measurement":
            order, entity = _order_and_entity(raw, plan, col)
            if order:
                add(f"Estimate each gap from the readings before and after it (by '{order}'"
                    + (f", per '{entity}'" if entity else "") + ")",
                    _fill(col, "interpolate", order_by=order, group_by=entity))
        add(f"Fill empty '{col}' with the median", _fill(col, "median"))
        add("Fill with the average", _fill(col, "mean"))
        if role != "measurement":
            add(f"Fill with 0 (a blank means none)", _fill(col, "value", value="0"))
    elif role in ("category", "text", "flag"):
        add(f"Fill empty '{col}' with the most common value", _fill(col, "mode"))
        if role == "category":
            add(f"Fill with '{null_policy.UNKNOWN}'", _fill(col, "value", value=null_policy.UNKNOWN))
    add("Fill with a value I choose", _fill(col, "value", value=None), needs="value")
    fixes.append(_fix(f"Delete the rows without '{col}'", {"op": "delete_matching", "filter": {"kind": "missing", "column": col}}))
    fixes.append(_fix(f"Remove column '{col}'", {"op": "drop_column", "column": col}))
    return fixes


def _recommendation(decision: dict) -> dict:
    """What the policy recommends for a column's blanks and why, shown next to the fixes."""
    strategy, formula = decision["strategy"], decision.get("formula")
    if strategy == "keep":
        summary = (f"Compute the blanks as {null_policy.formula_text(formula)}, leave the rest empty" if formula
                   else "Leave the blanks empty")
    else:
        summary = f"{'Compute' if formula else 'Fill'} the blanks {'as' if formula else 'with'} {null_policy.describe_fill(decision)}"
    return {"role": decision["role"], "role_label": null_policy.ROLE_LABELS.get(decision["role"], decision["role"]),
            "strategy": strategy, "summary": summary, "reason": decision["reason"]}


def _pct(share: float) -> str:
    return f"{share * 100:.0f}%" if share >= 0.01 or share == 0 else f"{share * 100:.1f}%"


def _num(value) -> str:
    if value is None or (isinstance(value, float) and not np.isfinite(value)):
        return "-"
    return f"{value:,.0f}" if abs(value) >= 1000 else f"{value:,.4g}"


def _is_text(series: pd.Series) -> bool:
    # pandas 3 reads text as the "str" dtype, older versions as object
    return pd.api.types.is_object_dtype(series) or pd.api.types.is_string_dtype(series)


def _normalize_raw(df: pd.DataFrame) -> pd.DataFrame:
    """Raw data with the column names and null tokens the Transformation Agent works with."""
    df = df.copy()
    df.columns = [standardize_column_name(c) for c in df.columns]
    df = df.loc[:, ~pd.Index(df.columns).duplicated()]
    for col in df.columns:
        if _is_text(df[col]):
            stripped = df[col].astype(str).str.strip()
            df[col] = df[col].where(~stripped.str.lower().isin(NULL_TOKENS) & df[col].notna(), None)
    return df


def _read(path: Optional[str]) -> Optional[pd.DataFrame]:
    if not path or not os.path.isfile(path):
        return None
    try:
        return read_dataset(path, nrows=REVIEW_SAMPLE_ROWS)
    except Exception as e:
        logger.warning(f"Review agent could not read {path}: {e}")
        return None


def _fill_applied(history: list, col: str) -> Optional[dict]:
    """
    How a column's blanks were filled, if they were: the imputation step the Transformation Agent recorded,
    or, when the blanks were left for the ML repair model, a step saying the model predicted them.
    """
    steps = [s for s in history or [] if s.get("column_name") == col]
    for step in steps:
        if step.get("strategy") not in ("keep", "model") and str(step.get("old_value", "")).lower().startswith("null"):
            return step
    if any(s.get("strategy") == "model" for s in steps):
        return {"new_value": "the ML repair model's predictions", "strategy": "model",
                "reason": "predicted by the ML repair model from the other columns of each row"}
    return None


class ReviewAgent:
    def __init__(self):
        self.role = "Data Steward"
        self.name = "Review Agent"

    def run(self, raw_path: Optional[str], clean_path: Optional[str] = None, transformation_history: list = None,
            validation_results: dict = None, pipeline_status: Optional[str] = None, error: Optional[str] = None,
            failed_stage: Optional[str] = None, previous: Optional[dict] = None, ml_repair: Optional[dict] = None) -> dict:
        """
        previous is the profile of the last upload of the same file ({"schema", "rows", "uploaded_at"});
        the result's "profile" is this file's, for the next upload to be compared with.
        """
        start = time.time()
        issues = []
        profile = None
        raw_df = _read(raw_path)

        if error:
            issues.append(self._crash_issue(error, failed_stage))
        if raw_df is not None and len(raw_df) == 0 and not error:
            issues.append(_issue(
                "empty_file", "critical", "File",
                "The file has no data rows",
                f"The file was read but contains {plural(len(raw_df.columns), 'column header')} and no rows, so there was nothing to clean or load.",
                "Nothing from this file reached the database or the reports.",
                "Check that the export or download produced data, then upload the file again.",
            ))

        if raw_df is not None and len(raw_df):
            raw = _normalize_raw(raw_df)
            clean = _read(clean_path)
            if clean is not None:
                clean = clean.copy()
                clean.columns = [standardize_column_name(c) for c in clean.columns]
            history = transformation_history or []
            columns = list(raw.columns)[:MAX_COLUMNS_CHECKED]
            try:
                # What each column's blanks mean, decided the same way the Transformation Agent decides it
                self._plan = null_policy.plan_nulls(raw)
            except Exception as e:
                logger.warning(f"Missing-value policy failed: {e}")
                self._plan = {}
            for col in columns:
                for check in (self._missing_values, self._mixed_types, self._dates, self._outliers):
                    try:
                        found = check(raw, clean, col, history)
                    except Exception as e:  # one odd column must not stop the other checks
                        logger.warning(f"Review check {check.__name__} failed on '{col}': {e}")
                        found = None
                    if found:
                        issues.append(found)
            try:
                issues.extend(self._missing_not_at_random(raw, columns))
            except Exception as e:
                logger.warning(f"Missing-not-at-random check failed: {e}")
            dup = self._duplicates(raw)
            if dup:
                issues.append(dup)
            for check in (self._sensitive_data, self._changes_since_last_upload):
                try:
                    issues.extend(check(raw, columns, previous))
                except Exception as e:
                    logger.warning(f"Review check {check.__name__} failed: {e}")
            profile = {"schema": column_kinds(raw), "rows": int(len(raw_df))}

        issues.extend(self._validation(validation_results or {}, pipeline_status, raw_df))
        low = self._low_confidence_repairs(ml_repair)
        if low:
            issues.append(low)
        issues.sort(key=lambda i: (SEVERITY_ORDER.get(i["severity"], 9), CATEGORY_ORDER.index(i["category"])))
        required = any(i["severity"] in REVIEW_SEVERITIES for i in issues)
        return {
            "required": required,
            "kind": "not_processed" if any(i["severity"] == "critical" for i in issues) else ("needs_decision" if required else "clear"),
            "severity": issues[0]["severity"] if issues else None,
            "issues": issues,
            "profile": profile,
            "execution_time": time.time() - start,
        }

    @staticmethod
    def _low_confidence_repairs(ml_repair: Optional[dict]) -> Optional[dict]:
        """Repairs the trained model was not sure about: stored, but a person confirms the suggested fix."""
        if not ml_repair or not ml_repair.get("low_confidence"):
            return None
        n = ml_repair["low_confidence"]
        rows = ml_repair.get("low_confidence_rows") or n
        threshold = ml_repair.get("min_confidence", 0.7)
        samples = ml_repair.get("suggestions") or []
        shown = "; ".join(f"row {s['row']} {s['column']}: {s.get('original') if s.get('original') is not None else 'empty'} -> "
                          f"{s.get('repaired')} ({s['confidence']:.0%})" for s in samples[:5])
        return _issue(
            "ml_low_confidence", "high", "ML repair",
            f"{plural(n, 'repaired value')} in {plural(rows, 'row')} {verb(n, 'needs', 'need')} a human check",
            f"The ML repair model (v{ml_repair.get('model_version')}) repaired these values with less than {threshold:.0%} confidence. "
            f"The rows were stored with the suggested fix. {('Suggested fixes: ' + shown + '.') if shown else ''}",
            "If a suggestion is wrong, the stored row holds a wrong value instead of the original one.",
            "Open the run's Repairs tab, check the suggested fixes and undo any that are wrong.",
            evidence={"suggestions": samples, "model_version": ml_repair.get("model_version")},
        )

    # ---------- run-level problems ----------

    def _crash_issue(self, error: str, failed_stage: Optional[str]) -> dict:
        lowered = error.lower()
        meaning, action = "The agent hit an error it cannot work around on its own.", \
            "Read the error and the process log, fix the file or the setting it points to, then re-run."
        for needles, known_meaning, known_action in CRASH_EXPLANATIONS:
            if any(n in lowered for n in needles):
                meaning, action = known_meaning, known_action
                break
        where = f" during the {failed_stage} stage" if failed_stage else ""
        return _issue(
            "pipeline_crash", "critical", "Pipeline failure",
            f"The run stopped{where}",
            f"{meaning} Error: {error}",
            "The file was not fully processed: later stages did not run, so the database, reports and Power BI export do not include it.",
            action,
            evidence={"error": error, "stage": failed_stage},
        )

    def _validation(self, validation: dict, pipeline_status: Optional[str], raw_df) -> list:
        rejected = validation.get("rejected_records") or []
        n_rejected = int(validation.get("rows_rejected") or len(rejected) or 0)
        n_loaded = int(validation.get("rows_loaded") or 0)
        total = n_rejected + n_loaded
        if not n_rejected or not total:
            return []
        reasons = {}
        for r in rejected:
            for part in str(r.get("reason") or "Unknown").split(";"):
                if part.strip():
                    reasons[part.strip()] = reasons.get(part.strip(), 0) + 1
        top = sorted(reasons.items(), key=lambda kv: -kv[1])[:4]
        reason_text = "; ".join(f"{reason} ({count} row{'s' if count != 1 else ''})" for reason, count in top)
        evidence = {"rows_rejected": n_rejected, "rows_loaded": n_loaded, "reasons": dict(top)}
        rows = reason_filter(top[0][0]) if top else None
        fixes = [_fix(f"Delete the rows {describe_filter(rows)}", {"op": "delete_matching", "filter": rows})] if rows else []
        if n_loaded == 0 or pipeline_status == "Failed":
            return [_issue(
                "nothing_loaded", "critical", "Validation",
                f"None of the {total:,} rows could be loaded",
                f"Every row failed validation: {reason_text}.",
                "The file was not loaded into the database, so dashboards, Power BI and the reports have no data from it.",
                "Fix the listed fields in the source file (often a missing or renamed key column) and re-run. "
                "Download the rejected rows to see each row's reason.",
                evidence=evidence, rows=rows, fixes=fixes,
            )]
        share = n_rejected / total
        return [_issue(
            "rows_rejected", "high" if share >= REJECTED_HIGH else "medium", "Validation",
            f"{n_rejected:,} of {total:,} rows ({_pct(share)}) were rejected",
            f"These rows broke a rule the agent will not guess its way around: {reason_text}.",
            "Rejected rows are missing from the database. Totals and counts are understated, and if the rejected rows "
            "share something (one region, one source system, one date range) that group is under-represented in every result.",
            "Download the rejected rows, correct them in the source (or confirm they should be excluded) and re-run.",
            evidence=evidence, rows=rows, fixes=fixes,
        )]

    # ---------- column-level problems ----------

    def _missing_values(self, raw, clean, col, history) -> Optional[dict]:
        nulls = int(raw[col].isna().sum())
        if not nulls:
            return None
        share = nulls / len(raw)
        plan = getattr(self, "_plan", None) or {}
        decision = plan.get(col) or null_policy.decide(raw, col)
        role = decision["role"]
        step = _fill_applied(history, col)
        fill = step.get("new_value") if step else None
        evidence = {"missing": nulls, "rows": len(raw), "missing_share": round(share, 4), "filled_with": fill,
                    "role": role, "policy": decision["strategy"]}
        rows = {"kind": "missing", "column": col}
        recommendation = _recommendation(decision)
        fixes = _fill_fixes(raw, col, decision, plan)

        def issue(*args, **kwargs):
            found = _issue(*args, **kwargs)
            found["recommendation"] = recommendation
            return found

        if share >= 0.999:
            return issue(
                "column_empty", "high", "Missing values",
                f"Column '{col}' is completely empty",
                f"All {len(raw):,} values of '{col}' are missing."
                + (f" The agent filled every one with '{fill}', so the column now holds no real information." if fill is not None else ""),
                "Any analysis that uses this column is working with made-up values; the column looks valid but is not.",
                f"Find out why the source does not send '{col}'. Drop the column, or get the values and re-run.",
                column=col, evidence=evidence, fixes=[_fix(f"Remove column '{col}'", {"op": "drop_column", "column": col}, recommended=True)],
            )

        # Blanks that carry meaning (not delivered yet, no comment written) are correct as they are
        if decision.get("meaningful") and fill is None:
            return None

        # Values recomputed exactly from their formula (total = quantity * unit price) are not estimates
        formula = decision.get("formula")
        derived = 0
        if formula:
            derived = int((raw[col].isna() & null_policy.evaluate_formula(raw, formula).notna()).sum())
            if derived >= nulls:
                return None
        estimated = nulls - derived
        derived_note = f" {derived:,} of them were computed exactly as {null_policy.formula_text(formula)}." if derived else ""

        if fill is None:
            if share < MISSING_MEDIUM:
                return None
            severity = "high" if share >= MISSING_HIGH else "medium"
            if role in ("identifier", "name"):
                # Keys and names are never guessed; leaving them empty usually makes the row fail validation
                return issue(
                    "missing_unfilled", severity, "Missing values",
                    f"{nulls:,} rows ({_pct(share)}) have no '{col}'",
                    f"{decision['reason']}",
                    "Rows without it cannot be matched to other tables and may have been rejected; joins and per-entity counts will miss them.",
                    f"Supply the missing '{col}' values in the source, or confirm those rows should be dropped, then re-run.",
                    column=col, evidence=evidence, rows=rows,
                    fixes=[_fix(f"Delete the rows without '{col}'", {"op": "delete_matching", "filter": rows}, recommended=True)]
                    + [f for f in fixes if f["op"].get("strategy") == "value" and f["needs"]],
                )
            return issue(
                "missing_kept", severity, "Missing values",
                f"{_pct(share)} of '{col}' is missing and was left empty",
                f"{nulls:,} of {len(raw):,} values are missing. {decision['reason']}",
                f"Averages, totals and charts of '{col}' use only the {len(raw) - nulls:,} rows that have a value. If the rows "
                "without one differ from the rest (another site, device, group or period), those results are biased, and "
                f"analyses that need '{col}' on every row drop these rows.",
                f"Recover the values from the source if you can. If an estimate is acceptable for how '{col}' is used, apply "
                "one of the fixes below; otherwise leaving them empty is the safe choice.",
                column=col, evidence=evidence, rows=rows, fixes=fixes,
            )

        # Blanks that mean "none" (no discount, never ticked) are filled with their true value by design;
        # only worth a note when the column also records real zeros, so a blank could mean "unknown" too
        if decision["strategy"] == "value" and role in ("zero_default", "count", "flag"):
            observed = pd.to_numeric(raw[col], errors="coerce")
            if role == "flag" or share < MISSING_MEDIUM or not (observed == 0).any():
                return None
            return issue(
                "missing_zero_ambiguous", "medium", "Missing values",
                f"{_pct(share)} of '{col}' was blank and set to 0",
                f"{nulls:,} of {len(raw):,} values were blank. {decision['reason']} But the column also records real "
                f"zeros ({int((observed == 0).sum()):,} rows), so some blanks may be unknown rather than none.",
                f"If those blanks were really unknown, totals of '{col}' are understated and its average is pulled toward 0.",
                f"Check with the data owner what a blank '{col}' means in the source.",
                column=col, evidence=evidence, rows=rows, fixes=fixes,
            )

        effects, distorted = [], False
        observed = pd.to_numeric(raw[col], errors="coerce").dropna()
        is_numeric = len(observed) >= max(3, 0.8 * (len(raw) - nulls))
        grouped = decision["strategy"] in ("group_median", "group_mode")
        if is_numeric and clean is not None and col in clean.columns:
            after = pd.to_numeric(clean[col], errors="coerce").dropna()
            mean_b, mean_a = float(observed.mean()), float(after.mean()) if len(after) else float("nan")
            std_b, std_a = float(observed.std()), float(after.std()) if len(after) > 1 else float("nan")
            evidence.update(mean_before=mean_b, mean_after=mean_a, std_before=std_b, std_after=std_a)
            # A per-group fill is meant to move the average toward the groups that were missing, so only its spread is checked
            if mean_b and np.isfinite(mean_a) and not grouped:
                shift = (mean_a - mean_b) / abs(mean_b)
                if abs(shift) >= MEAN_SHIFT:
                    distorted = True
                    effects.append(f"the average moved from {_num(mean_b)} to {_num(mean_a)} ({shift:+.0%})")
            if std_b and np.isfinite(std_a):
                shrink = 1 - std_a / std_b
                if shrink >= STD_SHRINK:
                    distorted = True
                    effects.append(f"the spread (standard deviation) shrank by {shrink:.0%}, from {_num(std_b)} to {_num(std_a)}")
            impact = ("Every missing value now has the same number, so the column looks more uniform than it really is: "
                      "variance and correlations are understated and rows with real values carry less weight in comparisons.")
            if grouped:
                impact = (f"Each blank got the typical value of its '{decision['group_by']}' group, so differences inside a group "
                          "are understated, but comparisons between groups stay fair.")
            if str(fill) in ("0", "0.0"):
                impact = ("Filling with 0 makes missing readings look like real zeros: sums, averages and minimums are pulled down "
                          "and a model would learn that zero is common.")
        elif clean is not None and col in clean.columns:
            filled_share = float((clean[col].astype(str) == str(fill)).mean())
            top_value = clean[col].astype(str).value_counts().index[0] if len(clean) else None
            evidence.update(placeholder_share=round(filled_share, 4))
            if filled_share >= PLACEHOLDER_SHARE or top_value == str(fill):
                distorted = True
                effects.append(f"'{fill}' is now {_pct(filled_share)} of the column"
                               + (" and its most common value" if top_value == str(fill) else ""))
            impact = (f"'{fill}' becomes a category of its own: group counts and shares are distorted and charts by '{col}' "
                      f"show a large '{fill}' bar instead of the real breakdown.")
            if grouped:
                impact = f"Each blank got the most common '{col}' of its '{decision['group_by']}' group; a few rows may be wrong."
        else:
            impact = "The filled values are estimates, not observations; results that use this column are partly invented."

        estimated_share = estimated / len(raw)
        if estimated_share < MISSING_MEDIUM and not distorted:
            return None
        severity = "high" if estimated_share >= MISSING_HIGH or (distorted and estimated_share >= MISSING_MEDIUM) else "medium"
        how = ("The ML repair model predicted them from the other columns of each row." if step.get("strategy") == "model"
               else decision["reason"])
        problem = (f"{nulls:,} of {len(raw):,} values ({_pct(share)}) were missing.{derived_note} "
                   f"The agent filled {'the rest' if derived else 'them'} with {fill}: {how}")
        if effects:
            problem += " As a result " + "; ".join(effects) + "."
        return issue(
            "missing_imputed", severity, "Missing values",
            f"{_pct(share)} of '{col}' was missing and filled with {fill}",
            problem, impact,
            f"Decide how '{col}' should be handled: collect the missing values, keep the agent's choice, pick another fill "
            f"below, or drop the column. Then process the file again.",
            column=col, evidence=evidence, rows=rows, fixes=fixes,
        )

    def _missing_not_at_random(self, raw, columns) -> list:
        """Missing values concentrated in one group: any single fill value biases the data against that group."""
        candidates = [c for c in columns if int(raw[c].isna().sum()) >= MNAR_MIN_NULLS]
        group_cols = [c for c in columns if 2 <= raw[c].nunique(dropna=True) <= MNAR_MAX_GROUPS]
        issues = []
        for col in candidates:
            best = None
            for g in group_cols:
                if g == col:
                    continue
                frame = pd.DataFrame({"g": raw[g], "missing": raw[col].isna()}).dropna(subset=["g"])
                stats = frame.groupby("g")["missing"].agg(["mean", "size"])
                stats = stats[stats["size"] >= MNAR_MIN_GROUP_ROWS]
                if len(stats) < 2:
                    continue
                hi, lo = stats["mean"].idxmax(), stats["mean"].idxmin()
                gap = float(stats.loc[hi, "mean"] - stats.loc[lo, "mean"])
                if gap >= MNAR_GAP and (best is None or gap > best[0]):
                    rest = frame[frame["g"] != hi]["missing"].mean()
                    best = (gap, g, hi, float(stats.loc[hi, "mean"]), float(rest), int(stats.loc[hi, "size"]))
            if best:
                gap, g, group, rate, rest_rate, size = best
                numeric = pd.to_numeric(raw[col], errors="coerce").notna().sum() >= 0.8 * raw[col].notna().sum()
                group_rows = {"kind": "missing", "column": col, "group_column": g, "group": str(group)}
                issues.append(_issue(
                    "missing_not_at_random", "high", "Bias risk",
                    f"Missing '{col}' values are concentrated in {g} = '{group}'",
                    f"{_pct(rate)} of the {size:,} rows with {g} = '{group}' have no '{col}', against {_pct(rest_rate)} of the other rows. "
                    "The values are not missing at random, so the agent cannot tell whether one fill value is fair for every group.",
                    f"A single fill value (median, 0 or 'Unknown') makes '{group}' look like the overall average and hides how it really "
                    f"differs, so results by {g} are biased toward the groups with complete data. Dropping those rows instead would "
                    f"under-represent '{group}'.",
                    f"Find out why '{group}' rows lack '{col}' (a different source system or form?). Fill '{col}' within each {g} group, "
                    f"collect the values, or exclude '{col}' from comparisons across {g}.",
                    column=col, evidence={"group_column": g, "group": str(group), "group_missing_share": round(rate, 4),
                                          "other_missing_share": round(rest_rate, 4), "group_rows": size},
                    rows=group_rows,
                    fixes=[_fix(f"Fill empty '{col}' per {g} ({'median' if numeric else 'most common value'} of each group)",
                                {"op": "fill_missing", "column": col, "strategy": "group_median" if numeric else "group_mode", "group_by": g},
                                recommended=True),
                           _fix(f"Fill the '{group}' rows with a value I choose",
                                {"op": "fill_missing", "column": col, "strategy": "value", "value": None, "filter": group_rows}, needs="value"),
                           _fix(f"Remove column '{col}'", {"op": "drop_column", "column": col})],
                ))
        return issues

    def _mixed_types(self, raw, clean, col, history) -> Optional[dict]:
        if not _is_text(raw[col]):
            return None
        values = raw[col].dropna().astype(str).str.strip()
        if len(values) < 5:
            return None
        numeric = pd.to_numeric(values.str.replace(",", "", regex=False), errors="coerce")
        share = float(numeric.notna().mean())
        if not (MIXED_TYPE_MIN_NUMERIC <= share < 1.0):
            return None
        bad = values[numeric.isna()]
        examples = list(dict.fromkeys(bad.tolist()))[:5]
        coerced = clean is not None and col in clean.columns and pd.api.types.is_numeric_dtype(clean[col])
        return _issue(
            "mixed_types", "high" if coerced else "medium", "Data types",
            f"{len(bad):,} values in '{col}' are not numbers",
            f"'{col}' is {_pct(share)} numeric, but {plural(len(bad), 'value')} {verb(len(bad))} text, e.g. {', '.join(repr(e) for e in examples)}."
            + (" The agent converted them to numbers and filled them as if they were missing." if coerced else
               " The agent kept the column as text so nothing was lost."),
            ("The original entries were replaced by a default, so real information (a typo of a real amount, a unit like '12kg') "
             "was thrown away." if coerced else
             "Because the column is stored as text, sums, averages and sorting on it do not work as numbers."),
            f"Correct the listed values in the source (or decide what they mean, e.g. 'N/A' = missing) and re-run.",
            column=col, evidence={"non_numeric": len(bad), "numeric_share": round(share, 4), "examples": examples},
            rows={"kind": "non_numeric", "column": col},
            fixes=[_fix(f"Replace '{e}' with...", {"op": "replace_values", "column": col, "find": e, "replace": None}, needs="replace")
                   for e in examples[:3]]
            + [_fix("Empty the non-numbers (treat them as missing)",
                    {"op": "clear_matching", "column": col, "filter": {"kind": "non_numeric", "column": col}})],
        )

    def _dates(self, raw, clean, col, history) -> Optional[dict]:
        if not is_date_column_name(col) or pd.api.types.is_numeric_dtype(raw[col]):
            return None
        values = raw[col].dropna()
        if len(values) < 3:
            return None
        parsed = parse_dates(values)
        share = float(parsed.notna().mean())
        if share >= 1.0:
            return None
        bad = values[parsed.isna()].astype(str)
        examples = list(dict.fromkeys(bad.tolist()))[:5]
        standardized = any(s.get("column_name") == col and "date" in str(s.get("reason", "")).lower() for s in history)
        return _issue(
            "unparseable_dates", "medium" if standardized else "high", "Data types",
            f"{len(bad):,} values in '{col}' are not readable dates",
            f"{_pct(1 - share)} of '{col}' could not be read as a date, e.g. {', '.join(repr(e) for e in examples)}."
            + (" The rest were converted to YYYY-MM-DD HH:MM:SS and these were left as they were." if standardized else
               " Too many failed to parse, so the agent left the whole column unconverted."),
            "Rows with unreadable dates drop out of anything filtered or grouped by date (monthly trends, period totals)"
            + ("" if standardized else ", and the column cannot be sorted or compared as dates at all") + ".",
            f"Confirm the date format used in '{col}' (e.g. day-first vs month-first) and fix the listed values, then re-run.",
            column=col, evidence={"unparseable": len(bad), "examples": examples},
            rows={"kind": "bad_date", "column": col},
            fixes=[_fix("Read the dates day-first (31/12/2024)", {"op": "standardize_dates", "column": col, "dayfirst": True}),
                   _fix("Read the dates month-first (12/31/2024)", {"op": "standardize_dates", "column": col, "dayfirst": False}),
                   _fix("Empty the unreadable dates", {"op": "clear_matching", "column": col, "filter": {"kind": "bad_date", "column": col}})],
        )

    def _outliers(self, raw, clean, col, history) -> Optional[dict]:
        values = pd.to_numeric(raw[col], errors="coerce").dropna()
        if len(values) < OUTLIER_MIN_ROWS or len(values) < 0.8 * raw[col].notna().sum():
            return None
        negatives = values[values < 0]
        if len(negatives) and any(tok in col for tok in POSITIVE_NAME_TOKENS) and len(negatives) < 0.5 * len(values):
            examples = [_num(v) for v in negatives.head(5)]
            return _issue(
                "negative_values", "medium", "Outliers",
                f"{len(negatives):,} negative values in '{col}'",
                f"'{col}' should not be negative, but {plural(len(negatives), 'value')} {verb(len(negatives))}, e.g. {', '.join(examples)}. "
                "They may be refunds or returns, or data entry errors; the agent cannot tell which.",
                "Negative entries reduce totals and averages; if they are errors, every revenue or quantity figure is understated.",
                f"Confirm whether negative '{col}' values are valid (returns/refunds) or errors, and correct or exclude them.",
                column=col, evidence={"negative": len(negatives), "examples": examples},
                rows={"kind": "negative", "column": col},
                fixes=[_fix("Delete these rows", {"op": "delete_matching", "filter": {"kind": "negative", "column": col}}),
                       _fix(f"Empty the negative '{col}' values",
                            {"op": "clear_matching", "column": col, "filter": {"kind": "negative", "column": col}})],
            )
        q1, q3 = values.quantile(0.25), values.quantile(0.75)
        iqr = q3 - q1
        if iqr <= 0:
            return None
        low, high = q1 - OUTLIER_FENCE * iqr, q3 + OUTLIER_FENCE * iqr
        extreme = values[(values < low) | (values > high)]
        share = len(extreme) / len(values)
        if not len(extreme) or share > OUTLIER_MAX_SHARE:
            return None
        extreme_rows = {"kind": "outlier", "column": col, "low": float(low), "high": float(high)}
        largest_first = extreme.iloc[extreme.abs().argsort()[::-1]]
        examples = list(dict.fromkeys(_num(v) for v in largest_first))[:5]
        return _issue(
            "outliers", "medium", "Outliers",
            f"{len(extreme):,} extreme values in '{col}'",
            f"{plural(len(extreme), 'value')} ({_pct(share)}) {verb(len(extreme), 'lies', 'lie')} far outside the usual range of '{col}' "
            f"({_num(q1)} to {_num(q3)} for the middle half), e.g. {', '.join(examples)}. "
            "They could be real (a very large order) or errors (an extra zero, wrong unit); the agent kept them.",
            f"A few extreme values dominate sums and averages of '{col}' and can skew charts and models.",
            f"Check the listed values in the source. Correct errors, or confirm they are genuine.",
            column=col, evidence={"extreme": len(extreme), "q1": float(q1), "q3": float(q3), "examples": examples},
            rows=extreme_rows,
            fixes=[_fix("Delete these rows", {"op": "delete_matching", "filter": extreme_rows}),
                   _fix(f"Empty the extreme '{col}' values", {"op": "clear_matching", "column": col, "filter": extreme_rows})],
        )

    def _duplicates(self, raw) -> Optional[dict]:
        dups = int(raw.duplicated().sum())
        share = dups / len(raw) if len(raw) else 0
        if share < DUPLICATE_RATE:
            return None
        return _issue(
            "many_duplicates", "medium", "Duplicates",
            f"{dups:,} duplicate rows ({_pct(share)}) were removed",
            f"{_pct(share)} of the rows were exact copies of another row, and the agent removed them. A share this high often means "
            "the file was exported or appended twice, but it can also be real repeated records (two identical purchases).",
            "If the duplicates were genuine, removing them understates counts and totals; if they were not, the source system "
            "is producing duplicate exports that will recur.",
            "Check with the data owner whether identical rows can be legitimate. If so, add a distinguishing column (e.g. a "
            "transaction id) to the export; if not, fix the export.",
            evidence={"duplicates": dups, "rows": len(raw)},
            rows={"kind": "duplicate"},
            fixes=[_fix("Remove the duplicate rows from the file", {"op": "drop_duplicates"})],
        )

    # ---------- what arrived ----------

    def _sensitive_data(self, raw, columns, previous) -> list:
        issues = []
        for col in columns:
            for found in pii.scan_column(raw[col], col):
                kind = found["kind"]
                what = pii.label(kind)
                rows = {"kind": "pii", "column": col, "pii": kind}
                where = (f"'{col}' holds {what}" if found["whole_values"]
                         else f"'{col}' contains {what} in {plural(found['count'], 'value')}")
                examples = f" (e.g. {', '.join(found['examples'])})" if found["examples"] else ""
                kept = {"email": " (keep the first letter and the domain)", "ip": " (keep the network part)", "secret": ""}.get(kind, " (keep the last 4 characters)")
                # Masking is the hint for sensitive values: the outputs stop exposing them and the rows stay
                fixes = [_fix(f"Mask the {what}{kept}", {"op": "mask_values", "column": col, "pii": kind},
                              recommended=pii.is_sensitive(kind)),
                         _fix("Replace them with stable pseudonyms", {"op": "pseudonymize_values", "column": col, "pii": kind})]
                if found["whole_values"]:
                    fixes.append(_fix(f"Remove column '{col}'", {"op": "drop_column", "column": col}))
                evidence = {k: found[k] for k in ("kind", "count", "whole_values")}
                if pii.is_sensitive(kind):
                    issues.append(_issue(
                        "sensitive_data", "high", "Sensitive data", where,
                        f"{where}{examples}. These identify a person or give access to an account, and the pipeline would "
                        "copy them into the cleaned files, the staging and production tables, the reports and the Power BI export.",
                        "Anyone who can open those outputs can read them; data-protection rules (DPDP Act, GDPR, PCI DSS) "
                        "require such values to be masked or removed unless there is a clear need to keep them.",
                        "Mask or pseudonymize them (pseudonyms keep rows of the same person linked), remove the column if it is "
                        "not needed, or ask the data owner to stop exporting it.",
                        column=col, evidence=evidence, rows=rows, fixes=fixes,
                    ))
                else:
                    expected = found["whole_values"] and pii.name_suggests(kind, col)
                    issues.append(_issue(
                        "personal_data", "medium", "Sensitive data", where,
                        f"{where}{examples}." + ("" if expected else " The column's name does not suggest it holds personal data."),
                        "Personal data is copied into every output of the run and should only be kept where it is needed.",
                        "Keep it if the data needs it; otherwise mask, pseudonymize or remove it before sharing the outputs.",
                        column=col, evidence=evidence, rows=rows, fixes=fixes,
                    ))
        return issues

    def _changes_since_last_upload(self, raw, columns, previous) -> list:
        if not previous or not previous.get("schema"):
            return []
        issues = []
        when = f" (uploaded {previous['uploaded_at']})" if previous.get("uploaded_at") else ""
        before, now = previous["schema"], column_kinds(raw)
        removed = [c for c in before if c not in now]
        added = [c for c in now if c not in before]

        # A removed column with a similar new one beside it was most likely renamed
        for old in list(removed):
            candidates = [(difflib.SequenceMatcher(None, old, new).ratio(), new) for new in added
                          if before.get(old) in (None, now[new])]
            score, new = max(candidates, default=(0, None))
            if score < RENAME_SIMILARITY:
                continue
            removed.remove(old)
            added.remove(new)
            issues.append(_issue(
                "column_renamed", "high", "Schema drift", f"Column '{old}' seems to be renamed to '{new}'",
                f"The last upload of this file{when} had a column '{old}'; this one has no '{old}' but a new column '{new}' "
                "with the same kind of values.",
                f"The cleaned data, the database tables, the reports and the Power BI export now carry '{new}' instead of "
                f"'{old}', so anything built on '{old}' (filters, measures, joins) stops getting values.",
                f"If '{new}' is the same field, rename it back to '{old}' and process the file again; if it is a different "
                "field, ask the data owner where the old one went.",
                column=new, evidence={"old": old, "new": new, "similarity": round(score, 2)},
                fixes=[_fix(f"Rename '{new}' back to '{old}'", {"op": "rename_column", "column": new, "new_name": old})],
            ))
        if removed:
            names = ", ".join(f"'{c}'" for c in removed[:8]) + (" and more" if len(removed) > 8 else "")
            issues.append(_issue(
                "columns_removed", "high", "Schema drift", f"{plural(len(removed), 'column')} missing since the last upload: {names}",
                f"The last upload of this file{when} had {names}; this one does not.",
                "Rows from this file have no values for these columns, so reports, totals and Power BI measures that use "
                "them go empty or drop these rows.",
                "Ask the data owner whether the columns were dropped on purpose. If not, re-export the file with them and "
                "upload it again.",
                evidence={"removed": removed},
            ))
        if added:
            names = ", ".join(f"'{c}'" for c in added[:8]) + (" and more" if len(added) > 8 else "")
            issues.append(_issue(
                "columns_added", "medium", "Schema drift", f"{plural(len(added), 'new column')} since the last upload: {names}",
                f"This upload has {names}, which the last upload of this file{when} did not.",
                "New columns are loaded as they are; reports and dashboards ignore them until someone uses them.",
                "Check the new columns are expected, and that none of them replaces an existing field under a new name.",
                evidence={"added": added},
            ))
        for col in columns:
            old_kind, new_kind = before.get(col), now.get(col)
            if not old_kind or old_kind == new_kind:
                continue
            if old_kind == "number" and new_kind == "text":
                filled = raw[col].dropna().astype(str).str.strip()
                bad = filled[(filled != "") & pd.to_numeric(filled.str.replace(",", "", regex=False), errors="coerce").isna()]
                examples = ", ".join(repr(v) for v in list(dict.fromkeys(bad))[:5])
                issues.append(_issue(
                    "type_changed", "high", "Schema drift", f"'{col}' changed from numbers to text",
                    f"'{col}' held numbers in the last upload{when}; now {plural(len(bad), 'value')} {verb(len(bad))} not numbers"
                    + (f", e.g. {examples}" if examples else "") + ".",
                    f"Sums, averages and comparisons on '{col}' skip or reject these rows, and dashboards built on it "
                    "show lower totals.",
                    f"Fix the listed values in the source, or empty them so '{col}' is numeric again, then process the file.",
                    column=col, evidence={"before": old_kind, "now": new_kind, "non_numeric": len(bad)},
                    rows={"kind": "non_numeric", "column": col},
                    fixes=[_fix("Empty the values that are not numbers",
                                {"op": "clear_matching", "column": col, "filter": {"kind": "non_numeric", "column": col}})],
                ))
            else:
                issues.append(_issue(
                    "type_changed", "medium", "Schema drift", f"'{col}' changed from {old_kind} to {new_kind}",
                    f"'{col}' held {old_kind} values in the last upload{when}; now it holds {new_kind} values.",
                    f"Anything that treats '{col}' as {old_kind} may read it differently.",
                    f"Check that the change in '{col}' is expected.",
                    column=col, evidence={"before": old_kind, "now": new_kind},
                ))

        rows_before, rows_now = previous.get("rows"), len(raw)
        if rows_before and rows_before >= VOLUME_MIN_PREVIOUS_ROWS:
            ratio = rows_now / rows_before
            if ratio < VOLUME_DROP_MEDIUM:
                issues.append(_issue(
                    "volume_drop", "high" if ratio < VOLUME_DROP_HIGH else "medium", "Volume",
                    f"{rows_now:,} rows, {_pct(1 - ratio)} fewer than the last upload ({rows_before:,})",
                    f"The last upload of this file{when} had {rows_before:,} rows; this one has {rows_now:,}.",
                    "If the export was cut short or filtered by mistake, the missing rows silently disappear from the "
                    "database, the reports and the dashboards.",
                    "Check with the data owner that the smaller file is expected (e.g. a shorter period). If not, re-export "
                    "the full file and upload it again.",
                    evidence={"rows_before": rows_before, "rows_now": rows_now},
                ))
            elif ratio > VOLUME_GROWTH:
                issues.append(_issue(
                    "volume_growth", "medium", "Volume",
                    f"{rows_now:,} rows, {ratio:.1f} times the last upload ({rows_before:,})",
                    f"The last upload of this file{when} had {rows_before:,} rows; this one has {rows_now:,}.",
                    "A sudden jump often means data was appended twice or the export period changed, which inflates totals.",
                    "Check that the larger file is expected.",
                    evidence={"rows_before": rows_before, "rows_now": rows_now},
                ))
        return issues


def column_kinds(df: pd.DataFrame) -> dict:
    """Each column's kind of values (number, boolean or text), as compared between uploads."""
    kinds = {}
    for col in df.columns:
        series = df[col]
        if pd.api.types.is_bool_dtype(series):
            kinds[col] = "boolean"
        elif pd.api.types.is_numeric_dtype(series):
            kinds[col] = "number"
        else:
            filled = series.dropna().astype(str).str.strip()
            filled = filled[filled != ""]
            numbers = pd.to_numeric(filled.str.replace(",", "", regex=False), errors="coerce").notna().mean() if len(filled) else 0
            kinds[col] = "number" if len(filled) and numbers >= NUMBER_COLUMN_SHARE else "text"
    return kinds
