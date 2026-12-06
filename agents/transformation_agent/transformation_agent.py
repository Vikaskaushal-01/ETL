import os
import logging
import time
import warnings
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
        if n_missing - n_filled > 0 and d["strategy"] == "model":
            steps.append({
                "column_name": col,
                "old_value": "Missing values left for the model",
                "new_value": "predicted by the ML repair model",
                "reason": f"Left {n_missing - n_filled} missing values for the ML repair model to predict: {d['reason']}",
                "strategy": "model",
                "role": d["role"],
                "filled": 0,
                "decision": null_policy.public(d),
            })
            logs.append(f"'{col}' ({d['role'].replace('_', ' ')}): left {n_missing - n_filled} blanks for the ML repair model to predict.")
        elif n_missing - n_filled > 0:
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
    """Rule-based fill of missing values (defaults, medians, "Unknown"). Used when the ML repair model
    is switched off or cannot run; otherwise the model predicts the missing values."""
    for col in df.columns:
        null_count = int(df[col].isnull().sum())
        if null_count > 0:
            if col == "quantity":
                # numeric first, then fill: filling a text column with an int is an error in pandas 4
                df["quantity"] = pd.to_numeric(df["quantity"], errors='coerce').fillna(1).astype(int)
                history.append({
                    "column_name": col,
                    "old_value": "Nulls present",
                    "new_value": "1",
                    "reason": f"Imputed {null_count} missing quantities to default value of 1"
                })
            elif col == "unit_price":
                df["unit_price"] = pd.to_numeric(df["unit_price"], errors='coerce')
                median_val = float(df["unit_price"].median()) if not df["unit_price"].isnull().all() else 10.0
                df["unit_price"] = df["unit_price"].fillna(median_val)
                history.append({
                    "column_name": col,
                    "old_value": "Nulls present",
                    "new_value": str(median_val),
                    "reason": f"Imputed {null_count} missing unit prices to median of {median_val}"
                })
            elif col == "total_price" and "unit_price" in df.columns and "quantity" in df.columns:
                # Recalculate from unit_price * quantity where both are known
                unit_price = pd.to_numeric(df["unit_price"], errors='coerce')
                quantity = pd.to_numeric(df["quantity"], errors='coerce')
                df["total_price"] = pd.to_numeric(df["total_price"], errors='coerce').fillna(quantity * unit_price)
                history.append({
                    "column_name": col,
                    "old_value": "Nulls present",
                    "new_value": "quantity * unit_price",
                    "reason": f"Recalculated {null_count} missing total prices using product of quantity and unit price"
                })
            elif col == "customer_name" or col == "customer_id" or col == "order_id":
                # For PK/FK fields, we can't easily guess, we tag as Unknown or leave null for validation rejects
                pass
            else:
                # Generic fill
                if pd.api.types.is_numeric_dtype(df[col]):
                    fill_val = 0
                    df[col] = df[col].fillna(fill_val)
                else:
                    fill_val = "Unknown"
                    df[col] = df[col].fillna(fill_val)
                history.append({
                    "column_name": col,
                    "old_value": "Nulls present",
                    "new_value": str(fill_val),
                    "reason": f"Filled {null_count} null elements with default '{fill_val}'"
                })
            logs.append(f"Handled {null_count} missing values in column '{col}'.")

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

        # 2. Trim whitespaces in string columns
        for col in df.columns:
            if df[col].dtype == object:
                # check if there are string values
                try:
                    trimmed = df[col].astype(str).str.strip()
                    # Replace "nan" or "None" back with actual None/null if they were converted
                    trimmed = trimmed.replace({"nan": None, "None": None, "": None})
                    df[col] = trimmed
                except Exception:
                    pass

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

        # 5. Fill missing values: by the trained ML repair model (next pipeline step) when it is on,
        #    otherwise with the rule-based defaults below
        if metadata.get("defer_imputation"):
            missing_total = int(df.isnull().sum().sum())
            if missing_total:
                logs.append(f"Left {missing_total} missing values for the ML repair model to predict.")
        else:
            df = fill_missing_values(df, history, logs)

        # 5b. Apply custom user-defined transformation rules if specified in metadata
        custom_rules = metadata.get("custom_rules", [])
        if custom_rules and isinstance(custom_rules, list):
            for rule in custom_rules:
                target_col = rule.get("column")
                action = rule.get("action")
                val = rule.get("value")
                if target_col in df.columns:
                    if action == "drop_column":
                        df = df.drop(columns=[target_col])
                        history.append({
                            "column_name": target_col,
                            "old_value": "present",
                            "new_value": "dropped",
                            "reason": "Applied custom rule: drop column"
                        })
                    elif action == "fillna":
                        df[target_col] = df[target_col].fillna(val)
                        history.append({
                            "column_name": target_col,
                            "old_value": "nulls",
                            "new_value": str(val),
                            "reason": f"Applied custom rule: fillna with {val}"
                        })
            logs.append(f"Applied {plural(len(custom_rules), 'custom transformation rule')}.")

        # 6. Save clean dataset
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
                    # 2. Trim whitespaces
                    for col in chunk.columns:
                        if chunk[col].dtype == object:
                            try:
                                chunk[col] = chunk[col].astype(str).str.strip().replace({"nan": None, "None": None, "": None})
                            except Exception:
                                pass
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
                    # 4. Fill missing values
                    for col in chunk.columns:
                        null_count = int(chunk[col].isnull().sum())
                        if null_count > 0:
                            if col == "quantity":
                                chunk[col] = pd.to_numeric(chunk[col], errors='coerce').fillna(1).astype(int)
                            elif col == "unit_price":
                                chunk[col] = pd.to_numeric(chunk[col], errors='coerce').fillna(10.0)
                            elif col == "total_price" and "unit_price" in chunk.columns and "quantity" in chunk.columns:
                                calculated_total = pd.to_numeric(chunk["quantity"], errors='coerce') * pd.to_numeric(chunk["unit_price"], errors='coerce')
                                chunk[col] = pd.to_numeric(chunk[col], errors='coerce').fillna(calculated_total)
                            elif col in ("customer_name", "customer_id", "order_id"):
                                pass
                            else:
                                if pd.api.types.is_numeric_dtype(chunk[col]):
                                    chunk[col] = chunk[col].fillna(0)
                                else:
                                    chunk[col] = chunk[col].fillna("Unknown")
                                    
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

        # Recalculate post-cleaning quality score
        quality_after = measure_quality(df)

        # The run's results come from the measured steps above; nothing reads a model's narration of
        # them, so no model is asked (it was the slowest part of this stage)
        summary_text = "Cleaned and standardized columns. Dropped duplicates and computed missing elements."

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
            "execution_time": execution_time
        }
