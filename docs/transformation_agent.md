# Data Transformation Agent

The **Data Transformation Agent** cleans, standardizes, and validates dataset columns. It is executed following the Data Intake phase, converting inconsistent values into structured, staging-ready rows.

---

## Cleaning Operations

The agent performs standard cleaning rules automatically on ingestion:

1. **Header Standardization**
   - Strips leading/trailing whitespaces.
   - Standardizes headers to lower `snake_case`.
   - Replaces spaces, dots, and hyphens with underscores.

2. **Whitespace Trimming and Null Placeholders**
   - Trims text cells.
   - Turns null placeholders (`""`, `"nan"`, `"None"`, `"null"`, `"N/A"`, `"-"`, ...) into real nulls.

3. **Lossless Number Casting**
   - A text column whose *every* value is a number (`"$1,250.00"`, `"(30)"`, `"42"`) is stored as numbers.
   - Columns with any non-number, keys and codes with leading zeros (`"01234"`) stay text, so nothing is lost.

4. **Deduplication**
   - Drops exact duplicate rows if the file is under the 10 MB threshold and records them in the history.

5. **Date Standardization**
   - Rewrites genuine date columns to `YYYY-MM-DD HH:MM:SS` when at least 80% of values parse; values that do not parse are kept as they were.

6. **Custom Rules**
   - `custom_rules` (`fillna`, `drop_column`) run before the automatic missing-value handling, so a person's choice for a column always wins.

7. **Missing Values, by What a Blank Means**
   - Implemented in `backend/utils/null_policy.py`, shared with the Review Agent and the Human Review data editor.
   - Each column gets a role from its name, its values and its relationship with the other columns, and a strategy with a plain-language reason:

| Role | Example columns | What a blank means | Handling |
|---|---|---|---|
| Identifier / contact | `customer_id`, `email`, `zip_code` | unknown key | kept empty (never invented; rows may be rejected at load) |
| Name, free text | `customer_name`, `notes`, `address` | nothing was written | kept empty |
| Event date | `delivered_at`, `closed_date`, `discharge_date` | not happened yet | kept empty, not counted against quality |
| Date | `order_date`, `dob` | unknown date | kept empty (a guess would move the row to the wrong period) |
| Measurement | `heart_rate`, `temperature`, `rating`, `score` | not measured | kept empty (a filled reading is fake; 0 is often impossible) |
| Zero default | `discount`, `refund`, `bonus`, `penalty`, `clicks` | none happened | `0` |
| Count | `num_visits`, `order_count` | none, if the column never records 0; otherwise unknown | `0`, or the median when real zeros exist |
| Flag | `is_gift`, `has_coupon` | "not ticked" when only one answer is ever used | the opposite answer (`Yes` -> `No`); otherwise kept empty |
| Quantity | `quantity`, `qty` | the usual quantity | the most common value if it covers half the rows, else the median |
| Derived | `total_price` | computable | the formula found in the data (e.g. `quantity * unit_price`), verified on 95% of complete rows |
| Amount / number | `unit_price`, `salary`, `age` | estimate | the median of the category that explains it (e.g. per `product`), else the overall median |
| Category | `region`, `status` | unknown category | the value its determining column implies (e.g. `city` from `zip`), else `Unknown` |

   - Safeguards: amounts with more than 60% missing (plain numbers: 30%) are kept empty instead of estimated; whole-number columns stay whole numbers.
   - Large files (chunked path) apply the plan decided on the first 5,000 rows to every chunk, so all chunks get the same values.
   - **With the ML repair stage on** (`defer_imputation`): exact fills (no discount = `0`, an unticked box) and formulas are
     still applied here; estimates (medians, group values, `Unknown`) are left for the trained model to predict; and the
     columns whose blanks must stay empty are returned as `keep_missing` and passed to the model, which skips them.
     Number casting is also left to the model, so each format repair is logged and can be undone. When the model is off
     or cannot run, `fill_missing_values` applies the full policy.

---

## Technical Details

- **Class**: `TransformationAgent` in [transformation_agent.py](file:///c:/Users/User/Documents/ETL-A/agents/transformation_agent/transformation_agent.py)
- **Primary Dependencies**:
  - `pandas` and `numpy` for vector-based clean mappings.
  - `backend.core.llm` for dynamic anomaly handling if schema structures break.

### Transformation History Schema
Each modification records a transaction trace returned inside the response payload:
```json
{
  "column_name": "discount",
  "old_value": "Nulls present",
  "new_value": "0",
  "reason": "Filled 40 of 40 missing values: 'discount' holds an amount that only exists when something happened: a blank means nothing was charged or happened, so the true value is 0.",
  "strategy": "value",
  "role": "zero_default",
  "filled": 40
}
```
Columns whose blanks are kept on purpose get a step with `"old_value": "Missing values kept"`, `"new_value": "kept empty"` and `"strategy": "keep"`. The result's `null_handling` maps each column with blanks to its decision.

### Human Review
The Review Agent re-derives the same decisions from the raw file. For each column it reports, the issue carries a
`recommendation` (`summary`, `reason`) and the fix matching the policy is marked `recommended` and listed first.
Blanks that carry meaning, and values recomputed exactly from a formula, are not reported. The data editor adds two
fills: `derived` (compute from a formula) and `interpolate` (straight line between the readings before and after a
gap, in date order and per entity; gaps at the edges stay empty).
