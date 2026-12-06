"""
Test isolation: a temporary SQLite database, models directory and offline LLM, set before any backend
module is imported (the database engine is created at import time). Real settings in .env are not used.
"""
import os
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix="etl_ml_tests_")
os.environ.setdefault("DATABASE_URL", f"sqlite:///{os.path.join(_TMP, 'test.db')}")
os.environ.setdefault("ML_MODELS_DIR", os.path.join(_TMP, "models"))
os.environ["LLM_PROVIDER"] = "offline"
os.environ["SCHEDULER_ENABLED"] = "false"
os.environ.setdefault("PIPELINE_STEP_DELAY", "0")
os.environ.setdefault("OPENLINEAGE_URL", "")

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(__file__))

TEST_TMP = _TMP
