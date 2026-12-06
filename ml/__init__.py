"""
Trained machine-learning data-repair model.

    features.py  value and column features (type pattern, characters, frequencies, statistics, relations)
    model.py     DataRepairModel: fit(df), detect(df), repair(df) -> (repaired_df, repair_log)
    evaluate.py  hold out clean rows, inject errors, measure how well the model repairs them
    train.py     selects the clean rows of a dataset, trains, evaluates and registers a version
    registry.py  versioned joblib models: models/<user>/<dataset_type>/v<N>.joblib + metadata
    runtime.py   the thin pipeline step (load model, repair), the repair log and undo

Every decision is made by the fitted model; nothing here calls an LLM.
"""
from ml.model import DataRepairModel  # noqa: F401

__all__ = ["DataRepairModel"]
