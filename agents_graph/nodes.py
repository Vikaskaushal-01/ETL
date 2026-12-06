import logging
import threading
import time
import os
from agents_graph.state import PipelineState
from agents.intake_agent.intake_agent import IntakeAgent
from agents.transformation_agent.transformation_agent import TransformationAgent
from agents.storage_agent.storage_agent import StorageAgent
from agents.report_agent.report_agent import ReportAgent

logger = logging.getLogger("etl_nodes")

PIPELINE_STEP_DELAY = float(os.getenv("PIPELINE_STEP_DELAY", "0.0"))
# Optional pause so the Power BI stage stays visible in the UI; off by default so runs are not slowed
PBI_REFRESH_DELAY = float(os.getenv("PBI_REFRESH_DELAY", "0"))

# The intake model's recommended cleaning steps are only needed by the reports, so the run does not
# wait for them: the intake stage asks, and the report stage (or the end of a failed run) collects them
_pending_recommendations = {}
_pending_lock = threading.Lock()


def collect_recommendations(pipeline_id: str):
    """The intake model's recommendations for this run (stored with the intake stage), or None."""
    with _pending_lock:
        prompt = _pending_recommendations.pop(pipeline_id, None)
    if not prompt:
        return None
    from agents.intake_agent.intake_agent import recommendations_from_llm
    from backend.api.pipeline import set_stage_metadata
    recs = recommendations_from_llm(prompt)
    set_stage_metadata(pipeline_id, "intake", recommended_transformations=recs)
    return recs


def run_deferred(pipeline_id: str):
    try:
        collect_recommendations(pipeline_id)
    except Exception as e:
        logger.warning(f"Could not collect the intake recommendations of {pipeline_id}: {e}")


def intake_node(state: PipelineState) -> dict:
    """
    Executes the Intake Agent (Agent 1) to profile file format and validate readability.
    """
    from backend.api.pipeline import update_pipeline_stage
    
    batch_id = state.get("batch_id")
    pipeline_id = f"pipe_{batch_id}"
    dataset_path = state.get("dataset_path")
    
    # Try reading raw preview
    raw_preview = []
    try:
        import pandas as pd
        from backend.utils.file_utils import read_dataset
        df = read_dataset(dataset_path)
        df_head = df.head(5)
        df_head = df_head.where(pd.notnull(df_head), None)
        raw_preview = df_head.to_dict(orient="records")
    except Exception as e:
        logger.warning(f"Failed to read raw preview: {e}")
        
    # 1. Update status to processing
    update_pipeline_stage(
        pipeline_id,
        "intake",
        "processing",
        input={
            "file_path": dataset_path,
            "filename": os.path.basename(dataset_path),
            "size": f"{os.path.getsize(dataset_path) / 1024:.2f} KB" if os.path.exists(dataset_path) else "N/A"
        },
        logs=[
            "Data Intake & Profile stage initialized.",
            f"Checking file availability at path: {dataset_path}...",
            "Loading raw file streams into memory...",
            "Invoking Intake Agent to profile file delimiter, encoding, and metadata..."
        ],
        metadata={
            "component": "com.snaplogic.snaps.ai.IrisIntakeSnap",
            "confidence_threshold": 95.0
        }
    )
    
    # Controlled delay for UI visibility if enabled
    if PIPELINE_STEP_DELAY > 0:
        time.sleep(PIPELINE_STEP_DELAY)
    
    agent = IntakeAgent()
    try:
        res = agent.run(dataset_path, defer_llm=True)
        recommendations_prompt = res.pop("recommendations_prompt", None)
        if recommendations_prompt:
            with _pending_lock:
                _pending_recommendations[pipeline_id] = recommendations_prompt
        
        # Write agent log to DB for Intake
        from backend.database.mysql import SessionLocal
        from backend.database.repository import log_agent_decision
        db_log = SessionLocal()
        try:
            log_agent_decision(
                db_log,
                batch_id=batch_id,
                agent_name=agent.name,
                task="Validate and profile raw dataset",
                reasoning=f"Identified {res.get('rows')} rows, {res.get('columns')} columns. Extracted missing/duplicate fields. Initial quality: {res.get('estimated_quality')}%.",
                confidence=98.0,
                execution_time=res.get("execution_time", 0.0)
            )
        except Exception as err:
            logger.warning(f"Failed to log IntakeAgent decision: {err}")
        finally:
            db_log.close()
            
        # 2. Update status to completed
        update_pipeline_stage(
            pipeline_id,
            "intake",
            "completed",
            output={
                "rows": res.get("rows"),
                "columns": res.get("columns"),
                "estimated_quality": res.get("estimated_quality"),
                "duplicate_rows": res.get("duplicate_rows"),
                "missing_values_total": sum(res.get("missing_values", {}).values()) if res.get("missing_values") else 0,
                "preview": raw_preview
            },
            logs=[
                "Raw file readability validated successfully.",
                f"File format type: {res.get('file_info', {}).get('file_type', 'CSV')}.",
                f"Dataset dimensions: {res.get('rows')} rows x {res.get('columns')} columns.",
                f"Estimated initial quality score: {res.get('estimated_quality')}%.",
                f"Iris AI pattern analysis found {res.get('duplicate_rows')} duplicates and missing columns.",
                "Schema profile complete. Ready for cleansing."
            ],
            metadata={
                "encoding": res.get("file_info", {}).get("encoding"),
                "delimiter": res.get("file_info", {}).get("delimiter"),
                "recommended_transformations": res.get("recommended_transformations", [])
            }
        )
    except Exception as e:
        update_pipeline_stage(
            pipeline_id,
            "intake",
            "failed",
            logs=[
                f"Intake Agent crashed: {str(e)}"
            ]
        )
        raise e
        
    logs = state.get("execution_logs", [])
    logs.append(f"[{agent.name}] Validated and profiled raw dataset in {res.get('execution_time', 0.0):.2f}s.")
    
    return {
        "metadata": res,
        "schema": {"columns": res.get("column_names")},
        "column_types": res.get("column_types"),
        "missing_values": res.get("missing_values"),
        "duplicate_rows": res.get("duplicate_rows"),
        "quality_score": res.get("estimated_quality"),
        "execution_logs": logs
    }

def _enforce_contracts(pipeline_id: str, owner, filename: str, res: dict) -> tuple:
    """
    Applies the owner's data contracts to the cleaned file. Returns (log lines, outcome). Rows dropped by a
    contract are removed from the cleaned file and recorded as a transformation step; a broken 'fail' rule
    stores the outcome and raises, so the run stops before the Storage Agent loads anything.
    """
    from backend.api.contracts import apply_contracts
    from backend.api.pipeline import set_pipeline_field
    from backend.utils.contracts import ContractViolation

    clean_path = res.get("clean_dataset_path")
    if not clean_path or not os.path.isfile(clean_path):
        return [], None
    try:
        outcome = apply_contracts(owner, filename, clean_path)
    except ContractViolation as violation:
        set_pipeline_field(pipeline_id, "contracts", violation.outcome)
        raise
    if not outcome:
        return [], None
    set_pipeline_field(pipeline_id, "contracts", outcome)
    s = outcome["summary"]
    names = ", ".join(a["name"] for a in outcome["applied"])
    logs = [f"Data contracts checked ({names}): {s['passed']} of {s['rules']} rules passed, "
            f"{s['warned']} warned, {s['dropped']} dropped rows."]
    for r in outcome["results"]:
        if r["status"] in ("warned", "dropped"):
            count = f"{r['failed_rows']:,} rows" if r["failed_rows"] else (r["detail"] or "")
            logs.append(f"Contract {'DROP' if r['status'] == 'dropped' else 'WARN'}: {r['rule']} - {count}.")
    if s["rows_dropped"]:
        from agents.transformation_agent.transformation_agent import measure_quality
        from backend.utils.file_utils import read_dataset
        res.setdefault("transformation_steps", []).append({
            "column_name": "all",
            "old_value": f"{s['rows_in']} rows",
            "new_value": f"{s['rows_out']} rows",
            "reason": f"Data contract removed {s['rows_dropped']} rows that broke a 'drop' rule",
        })
        try:
            res["quality_after"] = measure_quality(read_dataset(clean_path))
        except Exception as e:
            logger.warning(f"Could not re-measure quality after contract drops: {e}")
    return logs, outcome


def transformation_node(state: PipelineState) -> dict:
    """
    Executes the Transformation Agent (Agent 2) to clean columns, handle nulls/duplicates, and standardize formats.
    """
    from backend.api.pipeline import update_pipeline_stage, read_pipeline_state
    
    agent = TransformationAgent()
    dataset_path = state.get("dataset_path")
    metadata = state.get("metadata", {})
    batch_id = state.get("batch_id")
    pipeline_id = f"pipe_{batch_id}"
    
    # Retrieve raw preview from Intake output if exists
    raw_preview = []
    try:
        raw_preview = read_pipeline_state(pipeline_id)["stages"]["intake"]["output"].get("preview", [])
    except Exception:
        pass
        
    # 1. Update status to processing
    update_pipeline_stage(
        pipeline_id,
        "transformation",
        "processing",
        input={
            "file_path": dataset_path,
            "columns_to_process": metadata.get("column_names", []),
            "preview": raw_preview
        },
        logs=[
            "Data Cleanser Snap initialized.",
            "Analyzing dataset schemas & datatypes...",
            "Preparing cleansing routines: standardizing headers, trimming values, and imputing null values..."
        ],
        metadata={
            "component": "com.snaplogic.snaps.transform.DataCleanserSnap"
        }
    )
    
    if PIPELINE_STEP_DELAY > 0:
        time.sleep(PIPELINE_STEP_DELAY)
    
    try:
        from backend.utils.account_utils import get_user_path
        from backend.database.mysql import SessionLocal
        from sqlalchemy import text
        
        db_user = SessionLocal()
        user_email = None
        try:
            user_email = db_user.execute(
                text("SELECT uploaded_by FROM raw_uploads WHERE batch_id = :b LIMIT 1"),
                {"b": batch_id}
            ).scalar()
        except Exception as e:
            logger.warning(f"Failed to query uploaded_by for batch {batch_id}: {e}")
        finally:
            db_user.close()

        user_clean_dir = os.path.dirname(get_user_path(user_email, "cleaned data/dummy.txt"))
        # With the ML repair model on, missing values are left for the model (next step) to predict, and the
        # data contracts are checked on the repaired data by that step, still before anything is loaded
        from ml import runtime as ml_runtime
        ml_on = ml_runtime.enabled()
        res = agent.run(dataset_path, {**metadata, "batch_id": batch_id, "defer_imputation": ml_on}, output_dir=user_clean_dir)

        # Data contracts: the owner's expectations for this file, checked before anything is loaded
        contract_logs, contract_outcome = ([], None) if ml_on else             _enforce_contracts(pipeline_id, user_email, os.path.basename(dataset_path), res)

        # Read clean preview
        clean_preview = []
        try:
            import pandas as pd
            from backend.utils.file_utils import read_dataset
            clean_df = read_dataset(res.get("clean_dataset_path"))
            clean_head = clean_df.head(5)
            clean_head = clean_head.where(pd.notnull(clean_head), None)
            clean_preview = clean_head.to_dict(orient="records")
        except Exception as e:
            logger.warning(f"Failed to read clean preview: {e}")
            
        # Write agent log to DB for Transformation
        from backend.database.mysql import SessionLocal
        from backend.database.repository import log_agent_decision
        db_log = SessionLocal()
        try:
            log_agent_decision(
                db_log,
                batch_id=batch_id,
                agent_name=agent.name,
                task="Clean dataset and standardize types",
                reasoning=f"Deduplicated records and standardized column types. Quality before: {res.get('quality_before')}%, Quality after: {res.get('quality_after')}%.",
                confidence=95.0,
                execution_time=res.get("execution_time", 0.0)
            )
        except Exception as err:
            logger.warning(f"Failed to log TransformationAgent decision: {err}")
        finally:
            db_log.close()
            
        # 2. Update status to completed
        update_pipeline_stage(
            pipeline_id,
            "transformation",
            "completed",
            output={
                "clean_dataset_path": res.get("clean_dataset_path"),
                "quality_before": res.get("quality_before"),
                "quality_after": res.get("quality_after"),
                "preview": clean_preview
            },
            logs=[
                "Column headers successfully standardized to snake_case.",
                "Whitespace trimming executed across all textual records.",
                f"Removed duplicate rows. Dataset quality index improved: {res.get('quality_before')}% -> {res.get('quality_after')}%.",
                res.get("summary") or "Missing values handled per column.",
            ] + [line for line in res.get("logs", []) if line.startswith("'") or line.startswith("Stored ")] + [
                "Data cleaning completed successfully. Outputs saved."
            ] + contract_logs,
            metadata={
                "transformation_history": res.get("transformation_steps", []),
                "null_handling": res.get("null_handling", {}),
                "contracts": (contract_outcome or {}).get("summary")
            }
        )
    except Exception as e:
        from backend.utils.contracts import ContractViolation
        update_pipeline_stage(
            pipeline_id,
            "transformation",
            "failed",
            logs=[
                str(e) if isinstance(e, ContractViolation) else f"Transformation Agent crashed: {str(e)}"
            ]
        )
        raise e
        
    logs = state.get("execution_logs", [])
    logs.append(f"[{agent.name}] Cleansed dataset. Quality improved from {res.get('quality_before')}% to {res.get('quality_after')}%.")
    
    return {
        "dataset_path": res.get("clean_dataset_path"),
        "transformation_history": res.get("transformation_steps"),
        "keep_missing": res.get("keep_missing") or [],
        "quality_score": res.get("quality_after"),
        "execution_logs": logs
    }

def _uploaded_by(batch_id: str):
    from backend.database.mysql import SessionLocal
    from sqlalchemy import text
    db = SessionLocal()
    try:
        return db.execute(text("SELECT uploaded_by FROM raw_uploads WHERE batch_id = :b LIMIT 1"), {"b": batch_id}).scalar()
    except Exception:
        return None
    finally:
        db.close()


def _contracts_on_frame(pipeline_id: str, owner, filename: str, df):
    """Data contracts on the repaired data: (log lines, outcome, kept frame). A broken 'fail' rule raises."""
    from backend.api.contracts import apply_contracts_df
    from backend.api.pipeline import set_pipeline_field
    from backend.utils.contracts import ContractViolation
    try:
        outcome, out = apply_contracts_df(owner, filename, df)
    except ContractViolation as violation:
        set_pipeline_field(pipeline_id, "contracts", violation.outcome)
        raise
    if not outcome:
        return [], None, df
    set_pipeline_field(pipeline_id, "contracts", outcome)
    s = outcome["summary"]
    names = ", ".join(a["name"] for a in outcome["applied"])
    logs = [f"Data contracts checked on the repaired data ({names}): {s['passed']} of {s['rules']} rules passed, "
            f"{s['warned']} warned, {s['dropped']} dropped rows."]
    for r in outcome["results"]:
        if r["status"] in ("warned", "dropped"):
            count = f"{r['failed_rows']:,} rows" if r["failed_rows"] else (r["detail"] or "")
            logs.append(f"Contract {'DROP' if r['status'] == 'dropped' else 'WARN'}: {r['rule']} - {count}.")
    return logs, outcome, out


def ml_repair_node(state: PipelineState) -> dict:
    """
    Thin step: loads the trained data-repair model of this dataset from the registry (training one on the
    clean rows of this file when none exists yet) and runs model.repair(df). Every decision comes from the
    model. The raw upload is never touched; the repaired data replaces the cleaned copy, then the data
    contracts are checked on it (a 'fail' rule still stops the run before anything is loaded).
    """
    import pandas as pd
    from backend.api.contracts import _write_like
    from backend.api.pipeline import update_pipeline_stage, set_pipeline_field, set_stage_output
    from backend.utils.contracts import ContractViolation
    from backend.utils.file_utils import read_dataset, clear_read_cache
    from agents.transformation_agent.transformation_agent import fill_missing_values, measure_quality
    from ml import runtime as ml_runtime
    from ml import registry as ml_registry
    from ml import drift as ml_drift
    from ml.train import select_clean_rows

    def ml_drift_enabled() -> bool:
        return os.getenv("ML_DRIFT_REPORT", "true").strip().lower() not in ("0", "false", "no", "off")

    batch_id = state.get("batch_id")
    pipeline_id = f"pipe_{batch_id}"
    path = state.get("dataset_path")
    filename = state.get("dataset_name") or os.path.basename(path or "")
    logs = state.get("execution_logs", [])
    history = list(state.get("transformation_history") or [])

    update_pipeline_stage(pipeline_id, "ml_repair", "processing",
                          input={"clean_file_path": path},
                          logs=["ML Data Repair step initialized.", "Loading the trained repair model of this dataset from the registry..."],
                          metadata={"component": "ml.DataRepairModel (scikit-learn)"})
    if not ml_runtime.enabled():
        update_pipeline_stage(pipeline_id, "ml_repair", "completed", output={"enabled": False},
                              logs=["ML repair is switched off (ML_REPAIR_ENABLED=false); rows are validated as cleaned."])
        logs.append("[ML Repair] Switched off.")
        return {"execution_logs": logs}

    start = time.time()
    owner = _uploaded_by(batch_id)
    stage_logs, summary, meta, model = [], None, None, None
    reference, drift_report = None, None
    try:
        df = read_dataset(path)
        rows_in = len(df)
        table, key = ml_runtime.model_key(list(df.columns), filename)
        try:
            if rows_in > ml_runtime.max_rows():
                raise RuntimeError(f"{rows_in:,} rows is above ML_REPAIR_MAX_ROWS={ml_runtime.max_rows():,}")
            pk, fks = ml_runtime.keys_for(table, list(df.columns))
            model, meta, trained_now = ml_runtime.get_model(owner, key, df, pk, fks, filename)
            if trained_now:
                stage_logs.append(f"No compatible model for '{key}' yet: trained v{meta['version']} on {meta.get('rows_used')} clean rows "
                                  f"(held-out repair accuracy {_pct(meta.get('accuracy'))}).")
            else:
                stage_logs.append(f"Loaded repair model '{key}' v{meta['version']} (trained on {meta.get('rows_used')} rows, "
                                  f"accuracy {_pct(meta.get('accuracy'))}).")
                if ml_drift_enabled():
                    reference = ml_registry.load_pool(owner, key)  # before this file's rows join it
                ml_registry.add_to_pool(owner, key, df[select_clean_rows(df, pk, fks).to_numpy()])
            # Blanks that mean something empty (a reading not taken, not delivered yet) are not the model's to fill
            repaired, repair_log = model.repair(df, {"parent_keys": ml_runtime.parent_keys(table, list(df.columns)),
                                                     "keep_missing": state.get("keep_missing") or []})
            drift = model.drift_score(df)
            if reference is not None:
                try:
                    # the incoming data, before repair: the model "repairing" new prices back to old ones would hide drift
                    drift_report = ml_drift.report(reference, df, getattr(model, "profiles", None))
                except Exception as e:
                    logger.warning(f"Drift report failed for {batch_id}: {e}")
        except Exception as e:
            logger.warning(f"ML repair could not run for {batch_id}, using the rule-based fill: {e}")
            stage_logs.append(f"The repair model could not run ({e}); missing values were filled with the rule-based defaults.")
            repaired, repair_log, drift = fill_missing_values(df.copy(), history, stage_logs), [], None
            trained_now = False

        contract_logs, contract_outcome, kept = _contracts_on_frame(pipeline_id, owner, filename, repaired)
        if len(kept) != len(repaired):
            # rows dropped by a contract: repair-log rows follow the rows that remain
            position = {idx: n + 1 for n, idx in enumerate(kept.index)}
            repair_log = [{**e, "row": position[e["row"] - 1]} for e in repair_log if (e["row"] - 1) in position]
            history.append({"column_name": "all", "old_value": f"{len(repaired)} rows", "new_value": f"{len(kept)} rows",
                            "reason": f"Data contract removed {len(repaired) - len(kept)} rows that broke a 'drop' rule"})
        kept = kept.reset_index(drop=True)
        _write_like(kept, path)
        clear_read_cache()

        version = (meta or {}).get("version")
        ml_runtime.save_log(batch_id, owner, key, version, repair_log)
        if model is not None:
            ml_runtime.remember(batch_id, model, meta, key, table)
        summary = ml_runtime.summarize(repair_log, meta, rows_in)
        summary.update({"table": table, "model_key": key, "trained_now": trained_now, "drift_score": drift,
                        "drift_report": drift_report,
                        "seconds": round(time.time() - start, 2), "owner": owner})
        if drift is not None and drift >= ml_runtime.drift_threshold():
            ml_registry.flag_drift(owner, key, f"{drift:.0%} of rows look unlike the training data")
            stage_logs.append(f"Drift: {drift:.0%} of rows look unlike the training data; the model will be retrained.")
        if drift_report:
            stage_logs.append(f"Drift report ({drift_report['level']}): {drift_report['summary']}.")
            if drift_report["level"] == "major" and not (drift is not None and drift >= ml_runtime.drift_threshold()):
                ml_registry.flag_drift(owner, key, drift_report["summary"])
                stage_logs.append("The model will be retrained on the new data.")
        set_pipeline_field(pipeline_id, "ml_repair", summary)

        for col, info in summary["by_column"].items():
            history.append({"column_name": col, "old_value": f"{info['count']} values that did not fit",
                            "new_value": "repaired by the ML model",
                            "reason": f"ML repair model v{version}: " + ", ".join(f"{n} {m}" for m, n in info["methods"].items())})
        quality = measure_quality(kept)
        set_stage_output(pipeline_id, "transformation", quality_after=quality)
        preview = kept.head(5).astype(object).where(pd.notnull(kept.head(5)), None).to_dict(orient="records")
        stage_logs += [
            f"Model repaired {summary['cells_repaired']} values in {summary['rows_repaired']} rows "
            + (f"({', '.join(f'{n} {m}' for m, n in summary['by_method'].items())})." if summary["by_method"] else "."),
            f"{summary['low_confidence']} repairs are below the {ml_runtime.min_confidence():.0%} confidence threshold and go to Human Review."
            if summary["low_confidence"] else "Every repair is above the confidence threshold.",
        ] + (["Foreign keys without a parent get an auto_created placeholder parent: " + ", ".join(summary["auto_created_parents"][:10])]
             if summary["auto_created_parents"] else []) + contract_logs
        update_pipeline_stage(pipeline_id, "ml_repair", "completed", logs=stage_logs, output={
            "cells_repaired": summary["cells_repaired"], "rows_repaired": summary["rows_repaired"],
            "low_confidence": summary["low_confidence"], "model_key": key, "model_version": version,
            "model_accuracy": summary["model_accuracy"], "trained_now": trained_now, "quality_after": quality,
            "preview": preview,
        }, metadata={"by_method": summary["by_method"], "contracts": (contract_outcome or {}).get("summary")})
    except ContractViolation as e:
        update_pipeline_stage(pipeline_id, "ml_repair", "failed", logs=stage_logs + [str(e)])
        raise
    except Exception as e:
        update_pipeline_stage(pipeline_id, "ml_repair", "failed", logs=stage_logs + [f"ML repair step crashed: {e}"])
        raise

    logs.append(f"[ML Repair] Model v{summary.get('model_version')} repaired {summary['cells_repaired']} values in "
                f"{summary['rows_repaired']} rows ({summary['low_confidence']} low-confidence).")
    return {"dataset_path": path, "ml_repair": summary, "transformation_history": history,
            "quality_score": quality, "execution_logs": logs}


def _pct(value) -> str:
    return f"{value * 100:.1f}%" if isinstance(value, (int, float)) else "not measured"


def storage_node(state: PipelineState) -> dict:
    """
    Executes the Storage Agent (Agent 3) to choose the optimal storage format (CSV/Word/SQL), save it, and load it to the database.
    """
    from backend.api.pipeline import update_pipeline_stage, read_pipeline_state
    
    agent = StorageAgent()
    dataset_path = state.get("dataset_path")
    batch_id = state.get("batch_id")
    pipeline_id = f"pipe_{batch_id}"
    metadata = state.get("metadata", {})
    
    # Retrieve clean preview from Transformation output if exists
    clean_preview = []
    try:
        clean_preview = read_pipeline_state(pipeline_id)["stages"]["transformation"]["output"].get("preview", [])
    except Exception:
        pass
        
    # 1. Update status to processing
    update_pipeline_stage(
        pipeline_id,
        "storage",
        "processing",
        input={
            "clean_file_path": dataset_path,
            "preview": clean_preview
        },
        logs=[
            "SQL Staging & Target Format Snap initialized.",
            "Analyzing dataset characteristics (entity structure, metrics, textual columns)...",
            "Determining optimal target file format and staging destination..."
        ],
        metadata={
            "component": "com.snaplogic.snaps.database.MySQLStagingSnap"
        }
    )
    
    if PIPELINE_STEP_DELAY > 0:
        time.sleep(PIPELINE_STEP_DELAY)
    
    try:
        def ask_report_model_early(rows_loaded, rows_rejected, rejected_records):
            # The report's executive summary only needs the load results, so the model starts on it
            # while the storage format is still being decided
            from agents.report_agent.report_agent import SUMMARY_SYSTEM_INSTRUCTION, build_summary_inputs
            from backend.core.llm import is_offline, prefetch_llm
            if is_offline():
                return
            loaded = {"rows_loaded": rows_loaded, "rows_rejected": rows_rejected, "rejected_records": rejected_records}
            prompt = build_summary_inputs({**state, "validation_results": loaded})[3]
            prefetch_llm(prompt, SUMMARY_SYSTEM_INSTRUCTION, json_mode=True)

        res = agent.run(dataset_path, batch_id, metadata, on_loaded=ask_report_model_early)
        val_res = res.get("validation_results", {})
        
        # Load SQL preview if format is SQL
        sql_preview = ""
        if res.get("format_selected") == "SQL" and res.get("formatted_file_path") and os.path.exists(res.get("formatted_file_path")):
            try:
                with open(res.get("formatted_file_path"), "r", encoding="utf-8") as sf:
                    sql_preview = "".join(sf.readlines()[:12])
            except Exception:
                pass
                
        # 2. Update status to completed
        update_pipeline_stage(
            pipeline_id,
            "storage",
            "completed",
            output={
                "format_selected": res.get("format_selected"),
                "formatted_file_path": res.get("formatted_file_path"),
                "rows_loaded": val_res.get("rows_loaded"),
                "rows_rejected": val_res.get("rows_rejected"),
                "rows_repaired": val_res.get("rows_repaired"),
                "dataset_type": val_res.get("dataset_type"),
                "cdc": val_res.get("cdc"),
                "sql_preview": sql_preview
            },
            logs=[
                f"Optimal storage format selected: {res.get('format_selected')}.",
                f"Technical rationale: {res.get('storage_reason')}",
                f"Saved formatted dataset copy to Cleaned Data folder.",
                f"Executing SQL Staging database load target: staging_{val_res.get('dataset_type', 'dataset')} table.",
                f"Loaded {val_res.get('rows_loaded')} rows, rejected {val_res.get('rows_rejected')} rows during primary/foreign key verification.",
                f"{val_res.get('rows_repaired') or 0} stored rows carry ML repairs (is_repaired / repair_confidence)"
                + (f"; {val_res.get('cells_repaired_at_storage')} values were repaired when a row failed validation."
                   if val_res.get('cells_repaired_at_storage') else ".")
            ],
            metadata={
                "storage_reason": res.get("storage_reason"),
                "staging_status": val_res.get("staging_status"),
                "production_status": val_res.get("production_status"),
                "sql_logs": val_res.get("sql_logs", [])
            }
        )
    except Exception as e:
        update_pipeline_stage(
            pipeline_id,
            "storage",
            "failed",
            logs=[
                f"Storage Agent crashed: {str(e)}"
            ]
        )
        raise e
        
    logs = state.get("execution_logs", [])
    logs.append(f"[{agent.name}] Intelligently formatted and stored dataset. Format selected: {res.get('format_selected')}. Saved to {res.get('formatted_file_path')}.")
    logs.append(f"[{agent.name}] DB Sync Status: {val_res.get('validation_status')}. Loaded {val_res.get('rows_loaded')}, Rejected {val_res.get('rows_rejected')}.")
    
    return {
        "format_selected": res.get("format_selected"),
        "formatted_file_path": res.get("formatted_file_path"),
        "storage_reason": res.get("storage_reason"),
        "storage_status": res.get("storage_status"),
        "validation_results": val_res,
        "staging_status": val_res.get("staging_status"),
        "mysql_status": val_res.get("production_status"),
        # "Failed" when no row could be loaded, "Passed with Warnings" when some rows were rejected
        "pipeline_status": val_res.get("validation_status") or ("Success" if val_res.get("rows_rejected") == 0 else "Passed with Warnings"),
        "execution_logs": logs
    }

def report_node(state: PipelineState) -> dict:
    """
    Executes the Report Agent (Agent 4) to generate the analytical PDF report.
    """
    from backend.api.pipeline import update_pipeline_stage
    
    agent = ReportAgent()
    batch_id = state.get("batch_id")
    pipeline_id = f"pipe_{batch_id}"
    
    # 1. Update status to processing
    update_pipeline_stage(
        pipeline_id,
        "report",
        "processing",
        input={
            "batch_id": batch_id,
            "quality_score": state.get("quality_score")
        },
        logs=[
            "Docx & Report Exporter Snap initialized.",
            "Initiating Root Cause Analysis (RCA) on validation rejects...",
            "Formulating business summaries and executive recommendations using Iris AI..."
        ],
        metadata={
            "component": "com.snaplogic.snaps.docx.DocxReportSnap"
        }
    )
    
    if PIPELINE_STEP_DELAY > 0:
        time.sleep(PIPELINE_STEP_DELAY)
    
    try:
        # The reports include the intake model's recommendations, asked for at the start of the run
        recs = collect_recommendations(pipeline_id)
        metadata = state.get("metadata") or {}
        if recs is not None:
            metadata = {**metadata, "recommended_transformations": recs}
            state = {**state, "metadata": metadata}
        res = agent.run(state)
        
        # 2. Update status to completed
        update_pipeline_stage(
            pipeline_id,
            "report",
            "completed",
            output={
                "pdf_path": res.get("generated_reports", {}).get("pdf_path"),
                "docx_path": res.get("generated_reports", {}).get("docx_path"),
                "markdown_path": res.get("generated_reports", {}).get("markdown_path"),
                "json_path": res.get("generated_reports", {}).get("json_path"),
                "rca_alerts_count": len(res.get("root_cause_report", []))
            },
            logs=[
                "RCA analysis complete. Identified issues logged into database.",
                f"Generated PDF Executive Summary Report at: {res.get('generated_reports', {}).get('pdf_path')}.",
                f"Saved reports in 4 formats: JSON, Word (.docx), Markdown (.md), and PDF (.pdf) in reports subfolder."
            ],
            metadata={
                "executive_summary": res.get("business_summary"),
                "recommendations": res.get("recommendations", [])
            }
        )
    except Exception as e:
        update_pipeline_stage(
            pipeline_id,
            "report",
            "failed",
            logs=[
                f"Report Agent crashed: {str(e)}"
            ]
        )
        raise e
        
    logs = state.get("execution_logs", [])
    logs.append(f"[{agent.name}] Compiled Root Cause Analysis & insights. PDF report generated successfully.")
    
    return {
        "root_cause_report": res.get("root_cause_report"),
        "business_summary": res.get("business_summary"),
        "business_insights": res.get("business_insights"),
        "recommendations": res.get("recommendations"),
        "generated_reports": res.get("generated_reports"),
        "metadata": metadata,
        "execution_logs": logs
    }

def pbi_refresh_node(state: PipelineState) -> dict:
    """
    Exports the uploader's Power BI star schema (fact/dimension CSV files) from the warehouse.
    """
    from backend.api.pipeline import update_pipeline_stage
    from backend.database.mysql import SessionLocal, check_database_health
    from sqlalchemy import text

    batch_id = state.get("batch_id")
    pipeline_id = f"pipe_{batch_id}"
    db_health = check_database_health()

    update_pipeline_stage(
        pipeline_id,
        "pbi",
        "processing",
        input={
            "data_source": db_health.get("dialect", "unknown"),
            "database_latency_ms": db_health.get("latency_ms")
        },
        logs=[
            "Power BI dataset export started.",
            f"Reading star schema tables from the {db_health.get('dialect', 'unknown')} warehouse..."
        ],
        metadata={
            "component": "com.snaplogic.snaps.powerbi.PowerBIGatewaySnap"
        }
    )

    if PBI_REFRESH_DELAY > 0:
        time.sleep(PBI_REFRESH_DELAY)

    logs = state.get("execution_logs", [])
    start = time.time()

    try:
        from backend.api.powerbi import export_powerbi_dataset
        db_user = SessionLocal()
        try:
            uploaded_by = db_user.execute(text("SELECT uploaded_by FROM raw_uploads WHERE batch_id = :b LIMIT 1"), {"b": batch_id}).scalar()
        finally:
            db_user.close()
        meta = export_powerbi_dataset(uploaded_by)
        tables = meta.get("tables", {})
        table_summary = ", ".join(f"{name} ({info['rows']} rows)" for name, info in tables.items())
        elapsed = time.time() - start

        from backend.database.repository import log_agent_decision
        db_log = SessionLocal()
        try:
            log_agent_decision(
                db_log,
                batch_id=batch_id,
                agent_name="Power BI Gateway",
                task="Export Power BI dataset",
                reasoning=f"Exported {len(tables)} model tables: {table_summary}.",
                confidence=100.0,
                execution_time=elapsed
            )
        except Exception as err:
            logger.warning(f"Failed to log Power BI decision: {err}")
        finally:
            db_log.close()

        update_pipeline_stage(
            pipeline_id,
            "pbi",
            "completed",
            output={
                "refresh_status": "Success",
                "last_refresh": meta.get("last_refresh"),
                "tables": {name: info["rows"] for name, info in tables.items()}
            },
            logs=[f"Exported {name}.csv with {info['rows']} rows." for name, info in tables.items()] + [
                f"Power BI dataset files written to {os.path.dirname(next(iter(tables.values()))['file']) if tables else '-'}."
            ],
            metadata={
                "target_tables": list(tables.keys())
            }
        )
    except Exception as e:
        update_pipeline_stage(
            pipeline_id,
            "pbi",
            "failed",
            logs=[
                f"Power BI dataset export failed: {str(e)}"
            ]
        )
        raise e

    logs.append(f"[Power BI Gateway] Exported Power BI dataset: {table_summary}.")

    return {
        "dashboard_status": "Refreshed",
        "execution_logs": logs
    }
