# Intelligent Autonomous Agentic AI ETL Platform
**SnapLogic (Commercial Intelligent Integration Platform - SnapLogic IIP) + Multi-Agent AI (LangGraph & Gemini) + FastAPI + Modern Frontend + MySQL + Power BI**

A production-ready, autonomous data engineering platform that ingests raw datasets, automatically profiles schemas, cleanses and standardizes records, validates constraints, loads data into MySQL database staging/production environments, and generates AI-driven Root Cause Analysis (RCA) executive reports.

## In short
You upload a messy data file (CSV, Excel, JSON or XML). A team of AI agents then:
1. **Reads and profiles it**: rows, columns, missing values, duplicates.
2. **Cleans it**: fixes headers, trims text, standardizes dates, removes duplicates.
3. **Repairs it with a trained ML model** (scikit-learn, no LLM): typos, wrong formats, missing and impossible values, shifted columns and broken keys are fixed with a confidence per change, so bad rows are stored instead of rejected. Every fix is logged and can be undone; uncertain fixes go to Human Review. See [docs/ml_repair_model.md](docs/ml_repair_model.md).
4. **Loads it** into MySQL. Only completely empty rows are rejected (with ML repair switched off, bad rows are rejected one by one with a reason, as before).
5. **Writes reports** (PDF, Word, Markdown, JSON) explaining what was wrong and why, and exports the data for Power BI.
6. **Reviews the result**: files with problems that change what the data says (bias risk, heavy filling, sensitive data such as card numbers, a changed file layout) go to **Human Review**, where you apply the AI's suggested fixes and process the file again.

Everything happens in the web app: the Dashboard shows recent runs, the Pipeline page shows each stage live, and History, Reports, Logs and Storage keep every result.

## How to run (quick)
**With Docker (recommended):** install Docker Desktop, then:
```bash
cp .env.example .env     # add GEMINI_API_KEY to use Gemini (optional)
cd docker
docker compose up -d --build
```
Open **http://localhost:8000** and sign in as `admin@controlai.net` with the password `admin` (or the one set as `DEFAULT_ADMIN_PASSWORD` in `.env`). To stop: `docker compose down`.

**Without Docker:** install Python 3.11, then:
```bash
python -m venv .venv
.venv\Scriptsctivate          # Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
uvicorn backend.main:app --port 8000
```
Without MySQL the app uses a local SQLite file; without a Gemini key it uses its built-in offline engine. More options are under [Quick Start & Running](#-quick-start--running).

---

## 🛠️ Complete Technology Stack

### 🎨 Frontend Stack (User Interface & Dashboards)
- **HTML5**: Semantic single-page layout with interactive dashboard panels, file upload drag-and-drop zone, live timeline tracking, and data tables.
- **Vanilla CSS3**: Custom Glassmorphism design system with dark/light themes, smooth transitions, responsive flex/grid layouts, and custom scrollbars.
- **JavaScript (ES6+)**: SPA state management, REST API integration, asynchronous polling, drag-and-drop handlers, dynamic pagination, and toast notification system.
- **Chart.js**: Execution-duration trend chart on the dashboard.
- **Font Awesome 6.4.0**: Modern UI icon suite for action buttons, navigation tabs, status indicators, and file formats.
- **Google Fonts (Plus Jakarta Sans, JetBrains Mono)**: Typography.

### ⚙️ Backend Stack (Core Engine & APIs)
- **Python 3.10+**: Core programming language for processing pipeline and agent graph execution.
- **FastAPI**: Asynchronous, high-performance web framework for high-throughput REST APIs.
- **Uvicorn**: Lightning-fast ASGI server implementation for async Python applications.
- **Pydantic & python-dotenv**: Request/response validation and `.env` configuration.
- **Pandas & NumPy**: High-performance data manipulation, CSV/Excel parsing (`openpyxl`), automated cleansing, median imputation, and type inference.
- **SQLAlchemy 2.0 & PyMySQL**: Object Relational Mapper (ORM) and MySQL driver for database schemas, transactions, and staging loads.
- **SQLite Engine**: Embedded fallback database (`agentic_ai_etl.db`) for offline development and local simulation.
- **HTTPX**: HTTP client for URL ingestion, live feeds and the Gemini model list.
- **ReportLab**: PDF document generation engine for executive analytical reports.
- **python-docx**: Microsoft Word (`.docx`) document exporter for executive summaries and audit reports.
- **Python-Multipart**: File upload parsing. Passwords use salted PBKDF2 and sessions use HMAC-signed tokens (Python standard library).

### 🤖 Artificial Intelligence & Agentic Workflow
- **LangGraph**: Framework for constructing stateful multi-agent workflows with decision nodes, fallback branches, and state persistence.
- **Google Gemini API (`langchain-google-genai`)**: Chat assistant, profiling recommendations and report summaries. Available models are discovered from the API at startup (newest flash models first, `GEMINI_MODEL` to pin one).
- **Ollama (optional)**: Local LLM fallback (`docker compose --profile ollama up`, then pull `llama3`).
- **Offline fallback**: Without an LLM, profiling, cleaning, RCA and reports are still computed from the data; the chat still serves files and logs.

### 🐳 Infrastructure & Data Orchestration
- **SnapLogic (optional)**: `snaplogic/snaplogic_pipeline.json` watches `data/raw` and triggers `/api/v1/pipeline/start` with `X-API-Key: $SERVICE_API_KEY`.
- **Docker & Docker Compose**: `etl_backend` and `etl_mysql` (plus optional `etl_ollama`).
- **MySQL 8.0**: Production database `agentic_ai_etl` (staging tables are prefixed `staging_`); SQLite fallback when MySQL is unreachable.
- **Power BI**: Star-schema CSV exports per user (FactSales, FactOrders, DimCustomer, FactExecution, FactDataQuality, DimAgent) for Power BI Desktop.

---

## 🌐 Complete API Specification (`/api/v1`)

The backend exposes a RESTful API organized into specialized domain routers. Interactive docs are served at `/docs`.

### 🔐 Authentication
Every endpoint except `/api/v1/auth/*` and `/api/v1/health` requires a session token:

1. `POST /api/v1/auth/login` with `{"username": "<email>", "password": "..."}` returns `{"token": "..."}`.
2. Send it as `Authorization: Bearer <token>` (or as `?token=<token>` on plain download links).

The account is always derived from the token; a client-supplied `X-User-Email` header is ignored. Each account only sees its own uploads, pipeline runs, cleaned files and reports (the `admin@controlai.net` administrator can open any batch). Passwords are stored as salted PBKDF2 hashes. Automation such as SnapLogic can call the API with `X-API-Key: $SERVICE_API_KEY` plus `X-User-Email`.

On a fresh database the administrator `admin@controlai.net` is created with the password from `DEFAULT_ADMIN_PASSWORD` (default `admin`, **change it outside local development**).

| Router | Endpoint | Method | Description |
| :--- | :--- | :---: | :--- |
| **Authentication** | `/api/v1/auth/signup` | `POST` | Create an account |
| | `/api/v1/auth/login` | `POST` | Authenticate and issue a session token |
| | `/api/v1/auth/me` | `GET` | Current authenticated user |
| | `/api/v1/auth/forgot-password` · `/verify-reset-code` · `/reset-password` | `POST` | Password reset (15 min codes, 5 attempts) |
| | `/api/v1/auth/profile` · `/change-password` | `GET`/`PUT`/`POST` | Profile (display name, date of birth) and password change |
| | `/api/v1/auth/api-keys` | `GET`/`POST`/`DELETE` | Personal API keys, sent as `X-API-Key` (only a hash is stored) |
| | `/api/v1/auth/notifications` · `/notifications/test` | `GET`/`PUT`/`POST` | Webhook called when a run finishes (Slack, Teams, Discord, Mattermost or custom JSON) |
| **Data Ingestion** | `/api/v1/upload` | `POST` | Upload a dataset file (CSV, TSV, XLSX, JSON, XML, ...) |
| | `/api/v1/upload/url` | `POST` | Ingest a dataset from a public URL |
| | `/api/v1/upload/realtime` | `POST` | Generate and register a synthetic streaming batch |
| **Pipeline Engine** | `/api/v1/pipeline/start` | `POST` | Run the full LangGraph multi-agent ETL workflow for an uploaded batch |
| | `/api/v1/pipeline/status?pipeline_id=pipe_<batch_id>` | `GET` | Stage-by-stage status, previews and logs |
| | `/api/v1/pipeline/flowchart?batch_id=` · `/graph-json?batch_id=` | `GET` | Pipeline flowchart (SVG) / graph JSON |
| **SnapLogic Agents** | `/api/v1/pipeline/intake` · `/transform` · `/store` · `/report` | `POST` | Run a single agent (called by SnapLogic IIP) |
| **Quality & Logs** | `/api/v1/data-quality` · `/api/v1/root-cause` · `/api/v1/logs` | `GET` | Quality scores, RCA findings and agent logs (optional `batch_id`) |
| **Run History** | `/api/v1/history` · `/api/v1/history/{batch_id}/log` | `GET` | Every upload with its run results / the full process log of a run |
| | `/api/v1/history/{batch_id}/preview?rows=50` | `GET` | First rows of a run's dataset plus a per-column profile (type, nulls, distinct, range) |
| | `/api/v1/history/compare?a=&b=` | `GET` | Two runs side by side: metrics with deltas and column differences |
| | `/api/v1/history/export` | `GET` | Run history as CSV |
| | `/api/v1/history/{batch_id}` | `DELETE` | Delete a run with its records, logs and reports (files shared with other runs of the same file are kept) |
| | `/api/v1/history/{batch_id}/details` | `GET` | Everything a run recorded: summary, missing values, applied changes, rejected rows with reasons, root causes |
| | `/api/v1/history/{batch_id}/rejected.csv` | `GET` | Every rejected row with its row number and rejection reason |
| **Schedules** | `/api/v1/schedules` | `GET`/`POST` | List / create schedules: a public dataset URL ingested and run every N minutes by the server |
| | `/api/v1/schedules/{id}` | `PATCH`/`DELETE` | Rename, change interval, pause / resume, or delete a schedule |
| | `/api/v1/schedules/{id}/run` | `POST` | Run a schedule now |
| **Data Contracts** | `/api/v1/contracts` · `/contracts/{id}` | `GET`/`POST`/`PATCH`/`DELETE` | Rules a dataset must meet before it is loaded, each set to warn, drop the rows or fail the run |
| | `/api/v1/contracts/suggest?batch_id=` · `/contracts/{id}/test?batch_id=` | `GET`/`POST` | Rules profiled from a run's cleaned data / dry-run a contract on a run |
| | `/api/v1/contracts/results/{batch_id}` · `/contracts/rule-types` | `GET` | What the contracts decided during a run / rule types and actions |
| **Observability** | `/api/v1/observability/datasets` | `GET` | Health of every dataset: anomalies against its learned baseline, freshness, metric history |
| | `/api/v1/observability/runs/{batch_id}` | `GET` | A run's metrics compared with the earlier runs of its dataset |
| **Lineage** | `/api/v1/lineage/{batch_id}` · `/lineage/{batch_id}/openlineage` | `GET` | Column-level lineage of a run / the run as OpenLineage events |
| **REST API Ingestion** | `/api/v1/upload/api` · `/upload/api/preview` | `POST` | Pull every page of a JSON API into a table (auto record path and pagination) / preview it |
| **Human Review** | `/api/v1/review?status=open\|resolved\|dismissed\|all` | `GET` | Runs the Review Agent flagged for a person, with every problem and counts per status, kind and severity |
| | `/api/v1/review/{batch_id}` | `GET`/`POST` | One flagged run / resolve, dismiss (accept as it is) or reopen it with a note |
| | `/api/v1/review/{batch_id}/data?offset=&limit=&filter=` | `GET` | Page of the uploaded file's rows, optionally only those a problem refers to |
| | `/api/v1/review/{batch_id}/data` · `/data/revert` | `POST` | Apply edits to the uploaded file (cells, rows, fills, replacements, dates, columns) / restore the original |
| **Dashboard Analytics**| `/api/v1/dashboard/summary` | `GET` | KPIs: rows processed, success rate, quality, recent runs |
| | `/api/v1/dashboard/metrics` | `GET` | Run telemetry: totals, availability, latency |
| | `/api/v1/dashboard/trends?days=14` | `GET` | Runs per day (succeeded / failed), average runtime and quality |
| | `/api/v1/dashboard/system` | `GET` | Version, uptime, database latency, active AI engine, workspace size |
| | `/api/v1/dashboard/datasets` · `/download?file_path=` | `GET` | List / download cleaned datasets and reports |
| **Reports Exporter** | `/api/v1/reports/folders` · `/history` | `GET` | Reports grouped per dataset / report history |
| | `/api/v1/reports/download/{batch_id}?format=pdf\|docx\|markdown\|json` | `GET` | Download a batch report |
| | `/api/v1/reports/latest?format=` · `/download-file?path=` | `GET` | Latest report / any file in your workspace |
| **AI Assistant Chat** | `/api/v1/agent/chat` | `POST` | Natural-language questions about runs, RCA, schema, SQL |
| **RAG Knowledge Base** | `/api/v1/rag/upload` · `/upload/url` · `/documents` · `/search` | `POST`/`GET`/`DELETE` | Index documents and search them |
| **Power BI Integration**| `/api/v1/powerbi/status` · `/schema` · `/measures` | `GET` | Connector status, per-table row counts, star schema and DAX measures |
| | `/api/v1/powerbi/refresh` | `POST` | Export the star schema (FactSales, FactOrders, DimCustomer, ...) as CSV files for Power BI Desktop |
| **System Diagnostics**| `/api/v1/health` | `GET` | Health check (database connectivity) |

### 🧑‍💻 Human Review
After every run (including crashed and interrupted ones) the **Review Agent** re-reads the raw and cleaned data and flags what a person should decide, instead of trusting the automatic cleaning silently:

| Problem type | Flagged when |
| :--- | :--- |
| Pipeline failure / File | The run crashed (with a plain-language reading of the error) or the file has no rows |
| Validation | No row could be loaded, or some rows were rejected (high from 10%) |
| Missing values | 10%+ of a column was filled (high from 40%), a column is entirely empty, filling moved the average 10%+ or shrank the spread 20%+, or a placeholder such as "Unknown" became 20%+ / the most common value |
| Bias risk | Missing values are concentrated in one group of another column (e.g. 74% of `region = South` rows lack `income` vs 6% elsewhere), so any single fill value biases the data |
| Data types | Text in a mostly numeric column, or values in a date column that do not parse |
| Outliers | Values beyond 3 IQR of the quartiles, or negative prices / quantities / amounts |
| Duplicates | 10%+ of the rows were exact duplicates |
| Sensitive data | Card numbers (Luhn-checked), Aadhaar (Verhoeff-checked), PAN, US SSN, IBAN (mod-97-checked) or passwords/keys/tokens anywhere in the file (high); emails, phone numbers and IP addresses (note) |
| Schema drift | Compared with the previous upload of the same file by the same owner: a column renamed (similar name, same kind of values) or removed, or a numeric column that now holds text (high); new columns or other type changes (note) |
| Volume | Half the rows (or fewer) of the previous upload of the same file (high), a quarter fewer or three times as many (note) |

Only runs with a **critical** or **high** problem go to Human Review: **Not processed** (critical) or **Needs decision** (high). Medium problems (a few extreme values, some unreadable dates, a small share of rejected rows) are written to the process log as notes and do not involve a person. The checks are computed from the data, so they work without an LLM.

The **Human Review** page lists only those crucial files. Each card shows the file, the critical and high problems that sent it there, and two actions: **Fix data** and **Process file**.

**Fix data**: opens the file with the fixes the Review Agent recommends. Each problem can show the rows it refers to and offers one-click fixes (fill a column per group, replace a text value, read dates day- or month-first, delete or empty the affected rows, drop a column, remove duplicates). The original upload is kept so every fix can be undone (**Restore original**). CSV, TSV, TXT, Excel (xlsx/xlsm) and JSON files can be fixed, up to 200,000 rows.

Sensitive data comes with one-click fixes: **mask** (keep the last 4 characters, `a***@example.com` for emails), **pseudonymize** (a stable `anon_...` token derived from the server's secret, so rows of the same person stay linked) or remove the column. A renamed column can be renamed back in one click. Run details list everything the Review Agent noticed about what arrived under **What arrived**, including the notes that do not need a person.

**Process file**: runs the pipeline on the fixed file as the reviewer's approval (`POST /pipeline/start` with `"reviewed": true`). When the run finishes the file leaves Human Review, with any remaining notes in the process log; it only comes back if the file cannot be processed. The process log lists every fix made in Human Review and who made it. A plain re-run of a flagged file is checked again as usual.

### 🛡️ Data Quality: contracts, anomalies, freshness and lineage
- **Data contracts** are checked on the cleaned data before the Storage Agent loads it. Each rule (never empty, unique, within range, one of a set of values, matches a pattern, has a type, column present, at most N% empty, at least / at most N rows) has an action: **warn** (record it), **drop** (remove the offending rows) or **fail** (stop the run, nothing is loaded). A contract applies to every file whose name matches its pattern (`orders_*.csv`). On the **Data Quality** page, *Suggest rules* profiles a good run and *Test on run* dry-runs a saved contract.
- **Anomalies** are found without thresholds to configure: from the 4th delivery of a dataset, each run's row and column count, missing / duplicate / rejected share, quality and runtime are compared with the earlier runs using a robust z-score (median and MAD, 3.5). Only the bad direction counts (better quality is never an anomaly).
- **Freshness**: a dataset that usually arrives every N hours is *late* after 2 x N without a delivery.
- **Lineage**: Run details > Lineage shows each source column, its cleaned name, what changed and the warehouse table it reached. The same run is available as OpenLineage events, and is sent to `OPENLINEAGE_URL` (e.g. Marquez) after every run when that is set.

### 🧠 ML Data Repair (trained model, no LLM)
- One `DataRepairModel` per dataset (scikit-learn RandomForest predictors, an IsolationForest, a column classifier, learned vocabularies and column relations; `rapidfuzz` for typos) runs as the `ml_repair` LangGraph node between transformation and storage, and again in the Storage Agent for a row that would be rejected.
- The first run of a dataset trains its model on the file's clean rows; later runs add their clean rows to a training pool. The scheduler retrains when 500 new clean rows arrived or observability detected drift. Each version stores its accuracy on held-out rows with injected errors; earlier versions can be activated again.
- Every change (row, column, original, repaired, method, confidence) is stored in `repair_log`; repaired rows carry `is_repaired` and `repair_confidence`. Confidence below `ML_REPAIR_MIN_CONFIDENCE` (0.7) sends the run to Human Review. Contracts set to *fail* still stop the run. The raw file is never modified.
- UI: **ML Models** page (accuracy, versions, train, rollback) and **Run details → Repairs** (original vs repaired, confidence, undo, CSV).
- API: `GET /ml/models`, `POST /ml/train`, `POST /ml/models/{dataset_type}/rollback`, `GET /repairs/{batch_id}`, `GET /repairs/{batch_id}.csv`, `POST /repairs/{batch_id}/undo`. Details: [docs/ml_repair_model.md](docs/ml_repair_model.md).

### 🔁 Incremental loads, drift, monitoring and audit
- **Change data capture**: each run reports inserted, updated (with field-level before / after values) and unchanged rows against what was loaded before, keys missing from the delivery and the dataset's high watermark. With `CDC_MODE=incremental` (default) unchanged rows are not written again. Run details > **Load diff**; `GET /cdc/runs/{batch_id}`, `GET /cdc/datasets`, `DELETE /cdc/datasets/{key}`.
- **Drift explainer**: per-column PSI, KS test and unseen categories against the repair model's training data, plus a domain classifier (AUC and the columns that give the new rows away). Only significant shifts count, and rows already in the training data are left out. Major drift triggers retraining. Run details > **Drift**; `GET /ml/drift/{batch_id}?recompute=`.
- **Parquet** in and out: upload `.parquet` files; cleaned data is also saved as Parquet.
- **Prometheus**: scrape `GET /metrics` (set `METRICS_TOKEN` to protect it) for request rates and latency per route, runs, quality, rows, reviews, repairs, model accuracy and drift.
- **Rate limiting**: 600 requests/minute per account and 20/minute per address on sign-in and password reset by default; `429` with `Retry-After`. Limits apply per server process.
- **Audit log**: every change and data export with who, how they signed in, what, the outcome and from where. Settings > **Audit Log**; `GET /audit`, `GET /audit/export.csv` (the administrator sees all accounts).

### ✅ Validation Rules Applied During Load
- With ML repair on (default), a row that fails these checks is first repaired by the model and validated again; only a completely empty row is rejected.
- Rows missing a primary key, duplicating a primary key within the batch, missing `customer_name` (customers), or holding non-numeric quantities/prices or unparseable dates are **rejected individually** with a reason; the rest of the batch still loads. Rejections feed the Root Cause Analysis reports.
- A run is `Success` when every row loads, `Passed with Warnings` when some rows are rejected, and `Failed` when nothing could be loaded (including empty files).
- Files that reference an identifier of their own (e.g. `transaction_id`) are stored as generic datasets instead of overwriting the customer master table.

---

## 📂 Project Architecture & Directory Layout

```text
ETL-A/
├── frontend/             # Single-Page Application (HTML5, CSS, vanilla JS, Chart.js)
│   ├── index.html        # Pages: Dashboard, Pipeline, History, Reports, Logs, Storage, Power BI, Settings, Chat
│   ├── style.css         # Design system
│   ├── app.js            # Auth, pipeline page, dashboard, chat, settings
│   ├── views.js          # History, Reports, Logs, Storage, Power BI and notifications
│   ├── jobs.js           # Task Center: parallel pipeline runs, queue, focus switching
│   ├── ml.js             # ML Models page and the Repairs tab of Run details
│   └── ui.js             # Command palette (Ctrl+K), dashboard greeting, shortcuts
├── backend/              # FastAPI Application & Business Logic
│   ├── main.py           # FastAPI application entry point & router registrations
│   ├── api/              # Domain routers (auth, upload, pipeline, reports, dashboard, chat, powerbi)
│   ├── core/             # LLM client (Gemini/Ollama/offline) and security (hashing, tokens, path/URL guards)
│   ├── database/         # SQLAlchemy MySQL & SQLite models, repositories, and connections
│   ├── schemas/          # Pydantic data structures & API schemas
│   └── utils/            # File readers, report writers, data insights/RCA, flowchart, account paths
├── agents/               # 5 agents: Intake, Transformation, Storage (validation + load), Report, Review (human hand-off)
├── agents_graph/         # LangGraph state machine, execution graph nodes, and edges
├── ml/                   # Trained data-repair model: features, model, training, evaluation, registry, runtime
├── models/<user>/        # Trained model versions (joblib + metrics JSON) and training pools (git-ignored)
├── tests/                # pytest suite (ML repair model + platform features)
├── snaplogic/            # SnapLogic pipeline definition (`snaplogic_pipeline.json`)
├── docker/               # `docker-compose.yml`, `Dockerfile.backend`, `entrypoint.sh`
├── render.yaml           # Render Blueprint (one-click hosting, see docs/Deployment.md)
├── Accounts/<user>/      # Per-user workspace: data/raw, cleaned data, reports, logs, powerbi exports (git-ignored)
├── data/raw/             # Shared intake folder (SnapLogic / CLI runs)
├── reports/, logs/       # Copies of reports and process logs named after each file
├── dashboards/powerbi/   # Power BI modeling guide
├── docs/                 # Architecture, database, agents, deployment and runbook docs
├── cleanup_all.py        # Workspace reset used by the assistant's "reset" command
└── requirements.txt      # Python dependencies manifest
```

---

## 💻 Quick Start & Running

### 1. Install Dependencies
```bash
python -m venv .venv
.venv/Scripts/activate        # Windows  (Linux/macOS: source .venv/bin/activate)
pip install -r requirements.txt
cp .env.example .env          # optional: set GEMINI_API_KEY, SECRET_KEY, DEFAULT_ADMIN_PASSWORD
```

### 2. Run the Platform Locally
```bash
uvicorn backend.main:app --port 8000
```
Open `http://localhost:8000/` and sign in as `admin@controlai.net` (password `admin` unless `DEFAULT_ADMIN_PASSWORD` is set), or create an account. Without MySQL the backend falls back to a local SQLite file (`agentic_ai_etl.db`); without a Gemini key it uses the offline reasoning engine.

### 3. Launch Stack via Docker Compose
Launch MySQL and the backend (reads secrets from the project `.env`; add `--profile ollama` for a local LLM):
```bash
cd docker
docker compose up --build
```

Access Services:
- **Web Frontend Dashboard**: `http://localhost:8000/`
- **FastAPI OpenAPI Interactive Specs**: `http://localhost:8000/docs`
- **MySQL Database**: `localhost:3306`

### 4. Deploy to Render
[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/Vikaskaushal-01/ETL)

The button creates the service from `render.yaml` (Starter instance with a persistent disk). You are asked for
`DEFAULT_ADMIN_PASSWORD` (12+ characters) and, optionally, `GEMINI_API_KEY`. Full steps, costs and the free-plan
option are in [docs/Deployment.md](docs/Deployment.md#5-deploying-to-render).

---

## 🤖 Multi-Agent Workflow Architecture

```mermaid
graph TD
    START[Raw File Ingestion / Real-Time Stream] --> IntakeAgent[1. Data Intake Agent]
    IntakeAgent --> TransformationAgent[2. Data Transformation Agent]
    TransformationAgent --> MLRepair[ML Repair Model: trained, no LLM]
    MLRepair --> ValidationAgent[3. Validation & Load Agent]
    ValidationAgent -->|Staging DB Checks| ValidationRoute{Checks Pass?}
    ValidationRoute -->|Pass / Pass with Warnings| IntelligenceAgent[4. AI Intelligence Agent]
    ValidationRoute -->|Load Failure| RollbackNode[Rollback & Alert]
    RollbackNode --> IntelligenceAgent
    IntelligenceAgent --> ReportExport[Generate PDF / Word / JSON Reports]
    ReportExport --> PBI_Refresh[Power BI Dataset Refresh]
    PBI_Refresh --> END[Complete]
```

**Speed.** The model calls are most of a run's time (often 20-60 s each), so the agents only wait for an answer they need:
- The Intake Agent's recommended cleaning steps are asked for at the start and collected by the Report Agent, which puts them in the reports.
- The Storage Agent loads the rows into the database while the model picks the storage format, and the Report Agent's executive summary is asked for as soon as the rows are loaded.
- The Transformation Agent does not ask a model: its results are measured, and nothing read a narration of them.
- An identical question that is already being answered is not asked twice, and a real model's answer to an identical question (same data, same prompt) is reused for a day (`LLM_CACHE=off` to disable). A model that answers "overloaded" is skipped for 90 s instead of being retried at every stage.
- Each file is parsed once per run (later readers get a copy; a changed file is read again), and dates are parsed once per distinct value.

The answers are the same as before: every agent sends the same prompts and uses the answers in the same places.

---

## ⚡ Real-Time Streaming Ingestion Engine

Control AI ETL Platform supports high-throughput real-time streaming ingestion alongside traditional batch file uploads:

### Supported Stream Generators:
1. **Financial & Payment Transactions (`transactions`)**: High-velocity payments stream with customer identifiers, merchant mappings, currency values, settlement statuses, and anomaly injections.
2. **Industrial IoT Telemetry (`iot_sensors`)**: Edge sensor telemetry stream with temperature, vibration frequency (Hz), PSI pressure, and power draw (kW).
3. **Global E-Commerce Logistics (`ecommerce_orders`)**: Multi-region retail order stream with SKU product catalog, pricing, quantity, and payment authorization.

### Streaming Endpoints:
- `POST /api/v1/upload/realtime`: Ingest streaming batch payload with configurable stream type, cycle index, and record batch size.
- `GET /api/v1/upload/realtime/presets`: Fetch supported streaming generator definitions and schema field mappings.

---

After this we can handle complex data and build complex reports which gives us more insights of the data.
