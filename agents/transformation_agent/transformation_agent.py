import difflib
import os
import logging
import re
import time
import warnings
import numpy as np
import pandas as pd
from backend.utils import null_policy
from backend.utils.file_utils import read_dataset, clear_cleaned_data_folder, detect_file_info
from backend.utils.null_policy import is_date_column_name  # noqa: F401 (imported from here by other modules)
from backend.utils.text import plural

logger = logging.getLogger("etl_transformation_agent")

# Share of non-null values that must parse as dates before a column is rewritten to ISO format
DATE_PARSE_THRESHOLD = 0.8


def standardize_column_name(col) -> str:
    """Header naming used for cleaned datasets: trimmed, lower-case snake_case."""
    return str(col).strip().lower().replace(" ", "_").replace("-", "_").replace(".", "_")


def blank_placeholders(df: pd.DataFrame) -> None:
    """Trims text cells and turns null placeholders ("", "N/A", "null", "-", ...) into real nulls, in place."""
    for col in df.columns:
        if pd.api.types.is_object_dtype(df[col]) or pd.api.types.is_string_dtype(df[col]):
            try:
                trimmed = df[col].where(df[col].isna(), df[col].astype(str).str.strip())
                df[col] = trimmed.where(~null_policy.missing_mask(trimmed), None)
            except Exception:
                pass


# Category spellings: a rare value this similar to a common one (and with the same digits) is a typo of it
TYPO_SIMILARITY = 0.85
TYPO_MIN_LENGTH = 4
# ... and the common value must occur at least this many times, and this many times more often than the typo
TYPO_MIN_COUNT = 3
TYPO_MIN_RATIO = 3
# ... and typos are only looked for in columns with at most this many distinct values
TYPO_MAX_DISTINCT = 200
# Roles whose text is standardized: names get their casing fixed, categories one spelling per value
TEXT_ROLES = ("name", "category", "text")
_SPACES_RE = re.compile(r"[ \t]{2,}")
_DIGITS_RE = re.compile(r"\D")


def _typo_distance(a: str, b: str) -> int:
    """Letters added, dropped, changed or swapped with a neighbour to turn a into b (capped at 3)."""
    if abs(len(a) - len(b)) > 2:
        return 3
    prev2, prev = None, list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        cur = [i] + [0] * len(b)
        for j in range(1, len(b) + 1):
            cost = a[i - 1] != b[j - 1]
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            if prev2 is not None and i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                cur[j] = min(cur[j], prev2[j - 2] + 1)
        prev2, prev = prev, cur
    return min(prev[-1], 3)


def _category_spellings(values: pd.Series) -> dict:
    """
    {variant: spelling} for one category column. Variants that differ only in case or spacing ("shipped",
    "SHIPPED ") become the most common spelling; a rare value that is a clear typo of a common one ("Shiped")
    becomes that value. Nothing is changed when the closest match is ambiguous.
    """
    counts = values.value_counts()
    if counts.empty:
        return {}
    if len(counts) > TYPO_MAX_DISTINCT:
        # Many distinct values (ids, names, free text): only case and spacing variants are merged, so stop early
        # when there are none
        folded = pd.Series(counts.index).astype(str).str.replace(r"\s+", " ", regex=True).str.strip().str.casefold()
        if not folded.duplicated().any():
            return {}
    # 1. case and spacing variants: one group per casefolded text, named after its most common spelling
    groups = {}
    for value, n in counts.items():
        groups.setdefault(" ".join(str(value).split()).casefold(), []).append((value, int(n)))
    spelling, total = {}, {}
    for key, members in groups.items():
        # most common first; on a tie a capitalized spelling ("Shipped") over "SHIPPED" or "shipped"
        best = max(members, key=lambda m: (m[1], str(m[0])[:1].isupper() and not str(m[0]).isupper()))[0]
        spelling[key] = best
        total[key] = sum(n for _, n in members)
    # 2. typos: a rare group whose text is very close to exactly one common group (columns with few distinct values)
    common = [k for k in total if total[k] >= TYPO_MIN_COUNT]
    target = {}
    for key in (total if len(total) <= TYPO_MAX_DISTINCT else ()):
        if len(key) < TYPO_MIN_LENGTH or key in common and total[key] >= TYPO_MIN_COUNT * 2:
            continue
        scores = sorted(((difflib.SequenceMatcher(None, key, other).ratio(), other) for other in common
                         if other != key and total[other] >= TYPO_MIN_RATIO * total[key]
                         and _DIGITS_RE.sub("", key) == _DIGITS_RE.sub("", other)
                         and _typo_distance(key, other) <= (2 if len(other) >= 10 else 1)), reverse=True)
        if scores and scores[0][0] >= TYPO_SIMILARITY and (len(scores) == 1 or scores[0][0] - scores[1][0] >= 0.1):
            target[key] = scores[0][1]
    out = {}
    for key, members in groups.items():
        final = spelling[target.get(key, key)]
        for value, _ in members:
            if value != final:
                out[value] = final
    return out


def plan_text(df: pd.DataFrame) -> dict:
    """
    How each text column is standardized: {column: {"role", "collapse", "title_case", "map"}}. Decided once (on the
    whole file, or the first rows of a large one) so every chunk of a large file gets the same spellings.
    """
    plan = {}
    for col in df.columns:
        series = df[col]
        if not (pd.api.types.is_object_dtype(series) or pd.api.types.is_string_dtype(series)):
            continue
        observed = series.dropna()
        if observed.empty or pd.api.types.infer_dtype(observed, skipna=True) != "string":
            continue
        # Cheap look at the distinct values first: the column's role is only worked out when something could change
        distinct = pd.Series(observed.unique(), dtype=observed.dtype).astype(str)
        spaced = bool(distinct.str.contains(_SPACES_RE.pattern, regex=True).any())
        cased = bool((distinct.str.isupper() | distinct.str.islower()).any())
        spellings = _category_spellings(observed.str.replace(_SPACES_RE.pattern, " ", regex=True) if spaced else observed)
        if not (spaced or cased or spellings):
            continue
        role = null_policy.column_role(df, col)
        if role not in TEXT_ROLES or null_policy.lossless_numbers(series) is not None:
            continue
        plan[col] = {"role": role, "collapse": True, "title_case": role == "name",
                     "map": spellings if role == "category" else {}}
    return plan


def _collapse_spaces(v):
    return _SPACES_RE.sub(" ", v) if isinstance(v, str) else v


def _fix_name_case(v):
    # only names written all in capitals or all in lower case; "McDonald" or "van Dijk" are left as written
    if isinstance(v, str) and any(c.isalpha() for c in v) and (v.isupper() or v.islower()):
        return v.title()
    return v


def apply_text_plan(df: pd.DataFrame, plan: dict) -> dict:
    """Standardizes the planned text columns in place; returns {column: {"cells": n, "examples": {old: new}}}."""
    changed = {}
    for col, p in plan.items():
        if col not in df.columns:
            continue
        before = df[col]
        # Each distinct value is standardized once and the result spread back over the rows
        codes, distinct = pd.factorize(before)
        fixed = {}
        for value in distinct:
            new = _collapse_spaces(value) if p["collapse"] else value
            if p["title_case"]:
                new = _fix_name_case(new)
            new = p["map"].get(new, new)
            if new != value:
                fixed[value] = new
        if not fixed:
            continue
        new_values = np.array([fixed.get(v, v) for v in distinct] + [None], dtype=object)
        diff = pd.Series(np.isin(codes, [i for i, v in enumerate(distinct) if v in fixed]), index=before.index)
        after = before.astype(object).where(~diff, pd.Series(new_values[codes], index=before.index))
        df[col] = after.astype(before.dtype) if pd.api.types.is_string_dtype(before.dtype) else after
        pairs = pd.DataFrame({"old": before[diff], "new": after[diff]}).drop_duplicates().head(6)
        changed[col] = {"cells": int(diff.sum()), "examples": dict(zip(pairs["old"], pairs["new"]))}
    return changed


def text_history(plan: dict, changed: dict) -> tuple:
    """Transformation-history steps and log lines describing the text standardization."""
    steps, logs = [], []
    for col, info in changed.items():
        role = plan[col]["role"]
        what = ("Fixed spacing and capitalization of names" if role == "name"
                else "Standardized category spellings (case, spacing and clear typos)" if role == "category"
                else "Collapsed repeated spaces")
        examples = ", ".join(f"'{o}' -> '{n}'" for o, n in list(info["examples"].items())[:4])
        steps.append({"column_name": col, "old_value": ", ".join(repr(o) for o in list(info["examples"])[:4]),
                      "new_value": ", ".join(repr(n) for n in dict.fromkeys(info["examples"].values())),
                      "reason": f"{what}: changed {plural(info['cells'], 'value')} ({examples})"})
        logs.append(f"'{col}': {what.lower()} in {plural(info['cells'], 'value')}, e.g. {examples}.")
    return steps, logs


def numeric_columns(df: pd.DataFrame) -> list:
    """Text columns whose every value is a number ("$1,250.00", "42"), safe to store as numbers."""
    roles = {}
    out = []
    for col in df.columns:
        if null_policy.lossless_numbers(df[col]) is None:
            continue
        roles[col] = null_policy.column_role(df, col)
        if roles[col] not in ("identifier", "date", "event_date", "flag", "name"):
            out.append(col)
    return out


def cast_numbers(df: pd.DataFrame, columns: list) -> list:
    """Converts the given columns to numbers where it loses nothing, in place; returns the converted ones."""
    done = []
    for col in columns:
        if col in df.columns:
            nums = null_policy.lossless_numbers(df[col])
            if nums is not None:
                df[col] = nums
                done.append(col)
    return done


def apply_null_plan(df: pd.DataFrame, plan: dict) -> dict:
    """Fills each column as its decision says, in place; returns {column: cells filled}."""
    return {col: null_policy.apply_decision(df, decision) for col, decision in plan.items()}


def null_history(plan: dict, filled: dict) -> tuple:
    """Transformation-history steps and log lines describing every missing-value decision."""
    steps, logs = [], []
    for col, d in plan.items():
        n_missing, n_filled = d["missing"], filled.get(col, 0)
        if n_filled:
            steps.append({
                "column_name": col,
                "old_value": "Nulls present",
                "new_value": null_policy.describe_fill(d),
                "reason": f"Filled {n_filled} of {n_missing} missing values: {d['reason']}",
                "strategy": d["strategy"],
                "role": d["role"],
                "filled": n_filled,
                "decision": null_policy.public(d),
            })
            logs.append(f"'{col}' ({d['role'].replace('_', ' ')}): filled {n_filled} of {n_missing} blanks with "
                        f"{null_policy.describe_fill(d)}.")
        if n_missing - n_filled > 0:
            steps.append({
                "column_name": col,
                "old_value": "Missing values kept",
                "new_value": "kept empty",
                "reason": f"Kept {n_missing - n_filled} missing values empty: {d['reason']}",
                "strategy": "keep",
                "role": d["role"],
                "filled": 0,
                "decision": null_policy.public(d),
            })
            logs.append(f"'{col}' ({d['role'].replace('_', ' ')}): kept {n_missing - n_filled} blanks empty on purpose.")
    return steps, logs


def parse_dates(series: pd.Series) -> pd.Series:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        # format="mixed" parses every value on its own, so text columns are parsed once per distinct
        # value and mapped back: date columns repeat values heavily and per-value parsing is slow
        if len(series) > 100 and pd.api.types.infer_dtype(series, skipna=True) == "string":
            codes, uniques = pd.factorize(series)
            if len(uniques) < len(series):
                parsed = pd.to_datetime(pd.Series(uniques, dtype=object), errors="coerce", format="mixed")
                return pd.Series(parsed.array.take(codes, allow_fill=True), index=series.index, name=series.name)
        return pd.to_datetime(series, errors="coerce", format="mixed")

def measure_quality(df: pd.DataFrame, meaningful_nulls: tuple = ()) -> float:
    """
    Share of non-null cells, penalized by duplicate rows, as a 0-100 score. Blanks in `meaningful_nulls`
    columns carry information (an empty delivery date = not delivered yet) and do not count as missing.
    """
    total_elems = df.shape[0] * df.shape[1]
    if total_elems == 0:
        return 100.0
    missing = int(df.drop(columns=[c for c in meaningful_nulls if c in df.columns]).isnull().sum().sum())
    dups = int(df.duplicated().sum())
    return round(max(0.0, (total_elems - missing - dups) / total_elems * 100), 2)


def fill_missing_values(df: pd.DataFrame, history: list, logs: list) -> pd.DataFrame:
    """
    Fills missing values by what a blank means in each column (backend/utils/null_policy.py).
    """
    plan = null_policy.plan_nulls(df)
    filled = apply_null_plan(df, plan)
    steps, lines = null_history(plan, filled)
    history.extend(steps)
    logs.extend(lines)
    return df


class TransformationAgent:
    def __init__(self):
        self.role = "Senior ETL Engineer"
        self.name = "Transformation Agent"

    def run(self, file_path: str, metadata: dict = None, output_dir: str = "cleaned data", clear_output_dir: bool = False) -> dict:
        if metadata is None:
            metadata = {}
        start_time = time.time()
        logger.info(f"Running Data Transformation Agent on {file_path}")
        
        should_clear = clear_output_dir or metadata.get("clear_output_dir", False)
        if metadata.get("preserve_cleaned_dir", False):
            should_clear = False

        if should_clear:
            logger.info(f"Clearing output folder '{output_dir}' prior to storing cleaned data.")
            clear_cleaned_data_folder(output_dir)
            
        # Optimize reading for large files (> 10 MB)
        file_size = os.path.getsize(file_path) if os.path.exists(file_path) else 0
        file_info = detect_file_info(file_path)
        
        if file_size > 10 * 1024 * 1024 and file_path.lower().endswith(('.csv', '.tsv')):
            logger.info("Large dataset detected (>10MB). Stream profiling row count.")
            row_count = 0
            try:
                with open(file_path, 'r', encoding=file_info.get("encoding", "utf-8"), errors='ignore') as f:
                    for _ in f:
                        row_count += 1
                row_count = max(0, row_count - 1)
            except Exception:
                row_count = 100000  # fallback estimation
            
            df = read_dataset(file_path, nrows=5000)
            original_shape = (row_count, df.shape[1])
        else:
            df = read_dataset(file_path)
            original_shape = df.shape
            
        quality_before = metadata.get("estimated_quality")
        if not isinstance(quality_before, (int, float)):
            quality_before = measure_quality(df)

        history = []
        logs = []
        
        # Ensure output directory exists
        os.makedirs(output_dir, exist_ok=True)
        
        # 1. Clean column names (standardize to snake_case)
        old_cols = list(df.columns)
        new_cols = [standardize_column_name(col) for col in old_cols]
        df.columns = new_cols
        
        for old_c, new_c in zip(old_cols, new_cols):
            if old_c != new_c:
                history.append({
                    "column_name": old_c,
                    "old_value": old_c,
                    "new_value": new_c,
                    "reason": "Standardized column header naming format"
                })
        logs.append("Standardized all column headers to snake_case.")

        # 2. Trim whitespaces in string columns and turn null placeholders ("N/A", "null", "-") into nulls
        blank_placeholders(df)

        # 2a. Text: repeated spaces collapsed, names in all capitals / all lower case capitalized, and one spelling
        #     per category ("shipped", "SHIPPED" and the typo "Shiped" become "Shipped"); every change is recorded
        text_plan = plan_text(df)
        text_steps, text_logs = text_history(text_plan, apply_text_plan(df, text_plan))
        history.extend(text_steps)
        logs.extend(text_logs)

        # 2b. Text columns holding only numbers ("$1,250.00") become numbers; nothing is lost, so nothing is guessed.
        cast_cols = cast_numbers(df, numeric_columns(df))
        for col in cast_cols:
            history.append({
                "column_name": col,
                "old_value": "text",
                "new_value": str(df[col].dtype),
                "reason": "Every value is a number; stored as numbers (currency symbols and thousands separators removed)"
            })
        if cast_cols:
            logs.append(f"Stored {plural(len(cast_cols), 'text column')} as numbers: {', '.join(cast_cols[:8])}.")

        # 3. Deduplicate
        if file_size > 10 * 1024 * 1024 and file_path.lower().endswith(('.csv', '.tsv')):
            dups_count = 0
        else:
            dups_count = int(df.duplicated().sum())
            if dups_count > 0:
                df = df.drop_duplicates().reset_index(drop=True)
                history.append({
                    "column_name": "all",
                    "old_value": f"{original_shape[0]} rows",
                    "new_value": f"{original_shape[0] - dups_count} rows",
                    "reason": f"Removed {dups_count} duplicate records"
                })
                logs.append(f"Removed {dups_count} duplicate rows from the dataset.")

        # 4. Standardize date formats (only for genuine date columns, never destroying unparseable values)
        for col in df.columns:
            if not is_date_column_name(col) or pd.api.types.is_numeric_dtype(df[col]):
                continue
            try:
                sample_vals = df[col].dropna().head(3).tolist()
                parsed = parse_dates(df[col])
                non_null = df[col].notna()
                parse_ratio = parsed[non_null].notna().mean() if non_null.any() else 0.0
                if parse_ratio < DATE_PARSE_THRESHOLD:
                    logger.info(f"Skipping date standardization for '{col}': only {parse_ratio:.0%} of values parse as dates.")
                    continue
                # Keep the original text for the few values that do not parse instead of nulling them
                df[col] = parsed.dt.strftime('%Y-%m-%d %H:%M:%S').where(parsed.notna(), df[col])
                history.append({
                    "column_name": col,
                    "old_value": str(sample_vals),
                    "new_value": "ISO datetime YYYY-MM-DD HH:MM:SS",
                    "reason": "Standardized date values"
                })
                logs.append(f"Standardized date/time values in column '{col}' to ISO format.")
            except Exception as ex:
                logger.warning(f"Could not standardize dates in '{col}': {ex}")

        # 5. User-defined rules first: a person's explicit choice for a column wins over the automatic one
        custom_rules = metadata.get("custom_rules", [])
        ruled = set()
        if custom_rules and isinstance(custom_rules, list):
            for rule in custom_rules:
                target_col = rule.get("column")
                action = rule.get("action")
                val = rule.get("value")
                if target_col in df.columns:
                    if action == "drop_column":
                        df = df.drop(columns=[target_col])
                        ruled.add(target_col)
                        history.append({
                            "column_name": target_col,
                            "old_value": "present",
                            "new_value": "dropped",
                            "reason": "Applied custom rule: drop column"
                        })
                    elif action == "fillna":
                        n = int(df[target_col].isnull().sum())
                        df[target_col] = df[target_col].fillna(val)
                        ruled.add(target_col)
                        history.append({
                            "column_name": target_col,
                            "old_value": "nulls",
                            "new_value": str(val),
                            "reason": f"Applied custom rule: filled {n} missing values with {val}",
                            "strategy": "custom",
                            "filled": n,
                        })
            logs.append(f"Applied {plural(len(custom_rules), 'custom transformation rule')}.")

        # 6. Missing values: each column handled by what a blank means in it (see backend/utils/null_policy.py)
        null_plan = null_policy.plan_nulls(df, skip=tuple(ruled))
        filled = apply_null_plan(df, null_plan)
        steps, null_logs = null_history(null_plan, filled)
        history.extend(steps)
        logs.extend(null_logs)
        meaningful = tuple(c for c, d in null_plan.items() if d.get("meaningful"))

        # 7. Save clean dataset
        base_name = os.path.basename(file_path)
        if not os.path.isabs(output_dir):
            PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
            output_dir = os.path.join(PROJECT_ROOT, output_dir)
        os.makedirs(output_dir, exist_ok=True)
        clean_file_path = os.path.join(output_dir, base_name).replace("\\", "/")
        
        _, ext = os.path.splitext(clean_file_path.lower())
        
        if file_size > 10 * 1024 * 1024 and ext in [".csv", ".tsv"]:
            logger.info("Large dataset detected (>10MB). Processing in chunks for memory efficiency.")
            delimiter = file_info.get("delimiter", ",")
            chunk_size = 50000
            first_chunk = True
            
            with open(clean_file_path, 'w', encoding='utf-8', newline='') as out_f:
                for chunk in pd.read_csv(file_path, encoding=file_info.get("encoding", "utf-8"), sep=delimiter, chunksize=chunk_size, on_bad_lines='skip'):
                    # 1. Clean columns
                    chunk.columns = new_cols
                    # 2. Trim whitespaces and null placeholders, numbers stored as numbers
                    blank_placeholders(chunk)
                    apply_text_plan(chunk, text_plan)
                    cast_numbers(chunk, cast_cols)
                    # 3. Standardize dates (same safety rules as the in-memory path)
                    for col in chunk.columns:
                        if not is_date_column_name(col) or pd.api.types.is_numeric_dtype(chunk[col]):
                            continue
                        try:
                            parsed = parse_dates(chunk[col])
                            non_null = chunk[col].notna()
                            if non_null.any() and parsed[non_null].notna().mean() >= DATE_PARSE_THRESHOLD:
                                chunk[col] = parsed.dt.strftime('%Y-%m-%d %H:%M:%S').where(parsed.notna(), chunk[col])
                        except Exception:
                            pass
                    # 4. Custom rules, then the missing-value plan decided on the sample (same values in every chunk)
                    for rule in custom_rules if isinstance(custom_rules, list) else []:
                        if rule.get("column") in chunk.columns:
                            if rule.get("action") == "drop_column":
                                chunk = chunk.drop(columns=[rule["column"]])
                            elif rule.get("action") == "fillna":
                                chunk[rule["column"]] = chunk[rule["column"]].fillna(rule.get("value"))
                    apply_null_plan(chunk, null_plan)
                    chunk.to_csv(out_f, sep=delimiter, index=False, header=first_chunk)
                    first_chunk = False
        else:
            # Save based on type
            if ext == ".json":
                df.to_json(clean_file_path, orient='records', indent=2)
            elif ext in [".xlsx", ".xls"]:
                df.to_excel(clean_file_path, index=False)
            elif ext == ".tsv":
                df.to_csv(clean_file_path, sep="\t", index=False)
            elif ext == ".xml":
                df.to_xml(clean_file_path, index=False, parser="etree")
            elif ext == ".ipynb":
                df.to_json(clean_file_path, orient='records', indent=2)
            elif ext in (".parquet", ".pq"):
                from backend.utils.file_utils import write_parquet
                write_parquet(df, clean_file_path)
            else:
                df.to_csv(clean_file_path, index=False)

        # Recalculate post-cleaning quality score (blanks that mean something are not counted as missing)
        quality_after = measure_quality(df, meaningful)

        # The run's results come from the measured steps above; nothing reads a model's narration of
        # them, so no model is asked (it was the slowest part of this stage)
        n_filled = sum(filled.values())
        n_kept = sum(d["missing"] for d in null_plan.values()) - n_filled
        summary_text = (f"Cleaned and standardized columns. Dropped duplicates. Missing values were handled per column: "
                        f"{plural(n_filled, 'blank')} filled by what they mean, {plural(max(n_kept, 0), 'blank')} kept empty on purpose.")

        execution_time = time.time() - start_time
        logger.info(f"Transformation complete. Clean file stored at {clean_file_path}")
        
        return {
            "transformation_steps": history,
            "updated_schema": {col: str(dtype) for col, dtype in df.dtypes.items()},
            "clean_dataset_path": clean_file_path,
            # Quality scores are measured from the data
            "quality_before": quality_before,
            "quality_after": quality_after,
            "summary": summary_text,
            "logs": logs,
            "null_handling": {col: null_policy.public(d) | {"filled": filled.get(col, 0)} for col, d in null_plan.items()},
            "execution_time": execution_time
        }
