# ML Data-Repair Model

A trained machine-learning model (scikit-learn, **no LLM**) that learns what a dataset's clean rows look like and repairs the rows that do not fit, so they are **stored instead of rejected**. Every change is logged with a confidence, can be undone, and low-confidence fixes go to Human Review.

## Where it runs

```
intake → transformation → ml_repair → storage → report → pbi_refresh
```

- **`ml_repair` node** (`agents_graph/nodes.py`): reads the cleaned file, loads (or first trains) the dataset's model, repairs the frame, applies data contracts to the repaired data, writes the result back to the cleaned file and saves the repair log.
- **Storage Agent**: a row that would still be rejected is sent through the model once more (`repair_row`) and validated again. With ML on, a row is rejected only when it is **completely empty**.
- The raw upload is never modified; repairs are made to the cleaned copy, staging and production.
- Data contracts with action **fail** still win: the run stops before storage and nothing is loaded.
- With ML on, missing-value filling is left to the model (the Transformation Agent only counts the gaps). `ML_REPAIR_ENABLED=false` brings back the previous behaviour exactly.

## Package layout (`ml/`)

| File | What it does |
|------|--------------|
| `features.py` | Value parsing (numbers with currency/thousands/EU formats, dates in many formats, booleans), column kinds (id, integer, numeric, date, boolean, categorical, text), column profiles, numeric relations between columns (`total = quantity * unit_price`) |
| `model.py` | `DataRepairModel` with `fit(df)`, `detect(df)`, `repair(df) -> (repaired_df, repair_log)` and `repair_row(...)` |
| `evaluate.py` | Injects known errors into held-out clean rows and measures how many the model repairs exactly |
| `train.py` | Selects the clean rows of a file, adds them to the dataset's training pool, evaluates on a 20% holdout, fits on the whole pool and registers a version |
| `registry.py` | Versioned storage: `models/<user>/<dataset_type>/v<N>.joblib` + `v<N>.json` (metrics), `active.json`, training pool, drift flag |
| `runtime.py` | Settings, model choice per file, repair-log persistence, undo, automatic retraining check |

## What the model learns and repairs

The model is fitted per dataset type (`customers`, `orders`, `sales`, `products`, or `dataset__<file>` for any other file).

| Problem | How it is repaired | Method |
|---------|--------------------|--------|
| Values shifted into the wrong column | A per-value **column classifier** (RandomForest on value shape features) finds the shift (±1/±2 or a swap) that makes the row fit | `anomaly` |
| Wrong type / format (`$70.25`, `1.234,50`, `20 Sep 2025`, `yes`) | Parsed and written in the column's learned type and date format | `format` |
| Typos and case in categories (`Shiped`, `chennai`) | Learned vocabulary + `rapidfuzz` similarity (≥ 80, clear margin over the runner-up) | `fuzzy` |
| Missing values | A **RandomForest regressor/classifier** per column predicts the value from the other columns; numeric relations derive it exactly when they apply; median/mode as a fallback | `predictor` / `imputer` |
| Impossible values (negative quantity, ×1000 outlier, future dates) | **IsolationForest** + robust statistics flag the row; sign or decimal-shift corrections are tried first, otherwise the value is predicted | `anomaly` |
| Broken relations (`total ≠ qty × price`) | The inconsistent column is recomputed | `predictor` |
| Missing / duplicate primary key | True duplicates (no conflicting values) are merged; otherwise a deterministic surrogate key (`SK-<hash>`) | `key` |
| Orphan foreign key | Case/spacing match, closest existing parent (typo, same number), or a placeholder parent flagged `auto_created` | `key` |

Every change has a **confidence between 0 and 1** (from the predictor's out-of-bag quality, fuzzy similarity, or the certainty of the rule).

## Safety and audit

- Every change is stored in the `repair_log` table: batch, row, row key, column, **original value**, repaired value, method, action, confidence, model version, stage, needs_review, undone/undone_at/undone_by.
- Repaired rows carry `is_repaired` and `repair_confidence` in staging and production tables.
- A repair below `ML_REPAIR_MIN_CONFIDENCE` (default **0.7**) is still stored, and the run goes to **Human Review** with the suggested fixes.
- **Undo** restores the original value in the cleaned file, staging and production. Undoing a surrogate primary key removes the row from production and marks its staging row *Rejected* (there is no original key to restore).
- Clean data passes through **unchanged** (no false changes on clean rows in the tests).

## Training

- **First run of a dataset**: the model is trained on the clean rows of that file (rows with no visible problem), then repairs the rest.
- **Manual**: `POST /api/v1/ml/train` with `{"dataset_type": "sales"}`, `{"all": true}` or `{"batch_id": "..."}` (train on that run's cleaned data), or the *Train new version* button on the **ML Models** page.
- **Automatic**: the scheduler checks every `ML_RETRAIN_CHECK_TICKS` ticks in a background thread and retrains a dataset when `ML_RETRAIN_MIN_ROWS` (500) new clean rows arrived, or when observability flagged drift (anomalies in columns, missing share, rejected share, repaired share or quality) or the repair rate of a run passed `ML_DRIFT_THRESHOLD`.
- **Evaluation**: 20% of the clean pool is held out; errors (typos, case, number formats, date formats, missing values, outliers ×1000, wrong sign) are injected and the model's repairs are compared with the truth. `accuracy`, `detection_rate`, `false_change_rate` and per-error-type accuracy are stored with each version.
- **Rollback**: `POST /api/v1/ml/models/{dataset_type}/rollback` with `{"version": N}`.

## API (`/api/v1`)

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/ml/models` | Models of the caller, versions, metrics, pool and drift |
| GET | `/ml/models/{dataset_type}` | One model |
| POST | `/ml/train` | Train one / all / from a run |
| POST | `/ml/models/{dataset_type}/rollback` | Activate an earlier version |
| GET | `/repairs/{batch_id}` | Repair log of a run with counts |
| GET | `/repairs/{batch_id}.csv` | Repair log as CSV |
| POST | `/repairs/{batch_id}/undo` | Undo `{"ids": [...]}` or every active repair (`{}`) |

Repair counts also appear in `/history/{batch_id}/details` (`repairs`), the run list (`rows_repaired`, `cells_repaired`), reports (Markdown, Word, PDF), lineage (`ml repaired` steps) and observability (`repaired_pct`).

## Frontend

- **ML Models** page (sidebar, `G M`, command palette): accuracy ring, per-error-type accuracy bars, what the model learned (column kinds, relations, keys), retraining progress, version timeline with an accuracy sparkline, train and rollback buttons.
- **Run details → Repairs** tab: original → repaired values, method, confidence bar, Human Review flag, filters and search, undo per entry or all, CSV download.
- **Pipeline monitor**: an *ML Repair* node between Data Cleanser and SQL Staging with its own inspector.
- Animations respect `prefers-reduced-motion`; all colours are theme tokens for light and dark mode.

## Settings

| Variable | Default | Meaning |
|----------|---------|---------|
| `ML_REPAIR_ENABLED` | `true` | Switch the ML repair step on/off |
| `ML_REPAIR_MIN_CONFIDENCE` | `0.7` | Below this a repair goes to Human Review |
| `ML_MODELS_DIR` | `models/` | Where versions and training pools are stored |
| `ML_REPAIR_MAX_ROWS` | `200000` | Larger files skip the model (fallback filling) |
| `ML_TRAIN_POOL_MAX_ROWS` | `20000` | Most recent clean rows kept in a training pool |
| `ML_RETRAIN_MIN_ROWS` | `500` | New clean rows that trigger retraining |
| `ML_DRIFT_THRESHOLD` | `0.10` | Repair-rate share that flags drift |
| `ML_RETRAIN_CHECK_TICKS` | `10` | Scheduler ticks between retraining checks |
| `ML_MIN_TRAIN_ROWS` | `20` | Fewer clean rows than this: train on every row of the file |

## Tests

`tests/test_ml_repair.py` (messy sample in `tests/ml_samples.py`) proves that the model trains and saves, bad rows are repaired and stored instead of rejected, every change is logged and can be undone, clean data passes through unchanged, accuracy on injected errors is ≥ 0.85 (≥ 0.9 per error type), fail contracts still stop the run, and the switch-off restores the old behaviour.

```bash
python -m pytest tests -q
```
