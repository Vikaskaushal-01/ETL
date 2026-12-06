# Comprehensive Technical Architecture & Deep-Dive Specification
## Intelligent Autonomous Agentic AI ETL Platform (Control AI)

---

## 1. Executive Summary & Core Value Proposition

The **Intelligent Autonomous Agentic AI ETL Platform (Control AI)** is an enterprise-grade, autonomous data engineering and pipeline orchestration system. It bridges traditional enterprise data integration—specifically mimicking and interfacing with commercial integration platforms like **SnapLogic Intelligent Integration Platform (SnapLogic IIP)**—with modern **Stateful Multi-Agent Artificial Intelligence (built on LangGraph, Google Gemini, and Ollama)**, a high-throughput **FastAPI** asynchronous backend, a reactive **Single-Page Application (SPA)** frontend, a dual **MySQL / SQLite** persistence layer, and seamless **Power BI** semantic star-schema reporting.

### 1.1 The Problems It Solves
Traditional ETL (Extract, Transform, Load) pipelines suffer from brittle assumptions:
1. **Unpredictable Schema Drift & Formatting Variations**: Files delivered with different delimiters (comma, tab, semicolon), encodings (UTF-8, Latin1, ASCII), unexpected column renames, or mixed text/numeric types typically crash automated batch pipelines.
2. **Blind Imputation & Silent Bias Risk**: Simple scripts that blindly replace `NULL` values with constants (like 0, mean, or "Unknown") distort distributions, shift sample averages, shrink standard deviations, or introduce statistical bias when missingness is correlated with specific demographic or operational categories (Missing Not At Random - MNAR).
3. **Data Loss from Batch Rollbacks**: Traditional transactional databases rollback the entire batch when a single constraint fails (e.g., duplicate primary key or non-numeric unit price), halting downstream analytics.
4. **Lack of Automated Root Cause Analysis (RCA)**: When pipeline jobs fail or records are dropped, data engineers spend hours manually inspecting log files to understand why records were rejected.
5. **PII & Regulatory Exposure**: Accidental ingestion of plaintext credit card numbers, national identification numbers, IBANs, or passwords into data warehouses violates regulations such as GDPR, PCI-DSS, and HIPAA.

### 1.2 Platform Philosophy & Autonomous Capabilities
Control AI resolves these pain points through an autonomous agentic paradigm:
- **Autonomous Profiling & Ingestion**: Dynamically auto-detects delimiters, text encodings, and schemas without manual configuration.
- **Deterministic & Safe Cleansing**: Implements strict data engineering transformations (snake_casing, whitespace trimming, date unification to ISO 8601, median imputation for pricing) while preserving unparseable values rather than silently deleting them.
- **Granular Row-Level Load & Validation**: Individual records are verified against strict schema constraints; valid rows are loaded into staging and production tables, while malformed records are rejected individually with explicit, traceable rejection reasons.
- **Automated Multi-Format Reporting**: Synthesizes factual analytical summaries, Root Cause Analyses, and visual reports across four synchronized document formats: **PDF**, **Microsoft Word (.docx)**, **Markdown (.md)**, and **JSON**.
- **Human-in-the-Loop Review Agent**: A dedicated steward agent audits every run for high-risk data changes (heavy imputation, MNAR bias, statistical outliers, PII detection, schema drift, volume crashes) and flags crucial issues for human review in a dedicated visual Data Editor before reprocessing.
- **Enterprise Governance**: Integrated Data Contracts, Data Observability with learned statistical baselines (Monte Carlo / Metaplane approach), column-level lineage with OpenLineage compatibility, and automated Power BI star-schema export.

---

## 2. System Architecture & High-Level Design

The platform adheres strictly to **Clean Architecture** and separation of concerns.

```mermaid
graph TD
    subgraph ClientLayer["Frontend Presentation Layer (SPA)"]
        UI["Modern Glassmorphism UI (HTML5, Vanilla JS, CSS3, Chart.js)"]
        Palette["Command Palette (Ctrl+K) & Shortcuts"]
        TaskCenter["Task Center (Parallel Ingestion Engine)"]
        DataEditor["Human Review Data Editor"]
    end

    subgraph APILayer["Backend Interface Adapters (FastAPI)"]
        AuthMiddleware["Auth & Identity Middleware (PBKDF2 / Session Token / API Keys)"]
        UploadAPI["Data Ingestion Router (/upload)"]
        PipelineAPI["Pipeline Control Router (/pipeline)"]
        ReviewAPI["Human Review Router (/review)"]
        ContractAPI["Data Contracts Router (/contracts)"]
        ObsAPI["Observability & Lineage Router (/observability, /lineage)"]
        ReportsAPI["Reports & History Router (/reports, /history)"]
        ChatAPI["AI Assistant & RAG Router (/agent/chat, /rag)"]
        PowerBIAPI["Power BI Star-Schema Router (/powerbi)"]
    end

    subgraph AgenticGraph["Multi-Agent Orchestration (LangGraph State Machine)"]
        State[("PipelineState (TypedDict)")]
        IntakeAgentNode["1. Intake Agent Node<br><i>Profiling, Delimiter & Quality</i>"]
        TransAgentNode["2. Transformation Agent Node<br><i>Cleaning, Imputation & Date Normalization</i>"]
        ContractsCheck["Data Contracts Enforcement<br><i>Warn, Drop Rows, or Fail Run</i>"]
        StorageAgentNode["3. Storage & Validation Agent Node<br><i>Format Selection & Staging/Prod DB Load</i>"]
        ReportAgentNode["4. Report Agent Node<br><i>RCA, Multi-format Reports (PDF/DOCX/MD/JSON)</i>"]
        PBINode["5. Power BI Gateway Node<br><i>Star-Schema CSV Export</i>"]
        ReviewAgentNode["Post-Run: Review Agent<br><i>Auditing, PII, Bias & Schema Drift</i>"]
    end

    subgraph PersistenceLayer["Storage & Enterprise Analytics"]
        DB[(MySQL 8.0 / SQLite WAL Mode)]
        FS["Per-User Workspace: Accounts/<email>/<br>data/raw, cleaned data, reports, logs, powerbi"]
        PBIExport["Power BI Desktop (FactSales, FactOrders, DimCustomer, FactExecution)"]
        ExternalOpenLineage["External OpenLineage (Marquez / DataHub / Atlan)"]
        Webhooks["External Webhooks (Slack / Teams / Discord / Mattermost)"]
    end

    UI --> AuthMiddleware
    AuthMiddleware --> UploadAPI
    AuthMiddleware --> PipelineAPI
    AuthMiddleware --> ReviewAPI
    AuthMiddleware --> ContractAPI
    AuthMiddleware --> ObsAPI

    PipelineAPI --> State
    State --> IntakeAgentNode
    IntakeAgentNode --> TransAgentNode
    TransAgentNode --> ContractsCheck
    ContractsCheck --> StorageAgentNode
    StorageAgentNode --> ReportAgentNode
    ReportAgentNode --> PBINode
    PBINode --> ReviewAgentNode

    StorageAgentNode --> DB
    PBINode --> PBIExport
    ObsAPI --> ExternalOpenLineage
    PipelineAPI --> Webhooks
    ReportAgentNode --> FS
```

### 2.1 Clean Architectural Layering
1. **Domain & State Machine Layer (`agents_graph/state.py`)**:
   Contains `PipelineState`, a typed dictionary storing execution context: raw/cleaned file paths, inferred metadata, column types, missingness counters, duplicate counts, transformation histories, validation rejections, quality scores, RCA items, and status indicators.
2. **Cognitive Agent Layer (`agents/`)**:
   Independent autonomous agents encapsulating distinct roles: Data Intake, Transformation, Storage & Validation, Report Generation, and Human Review.
3. **Orchestration Layer (`agents_graph/graph.py`, `agents_graph/nodes.py`)**:
   Compiles a directed acyclic state graph with LangGraph (`StateGraph`), enforcing sequential state transitions, early LLM prefetching, and robust exception recovery.
4. **Interface Adapters & REST Routing (`backend/api/`)**:
   FastAPI domain routers exposing endpoints for authentication, uploads, pipeline triggering, log retrieval, review workflows, data contracts, and observability.
5. **Infrastructure & Persistence Layer (`backend/database/`, `backend/core/`)**:
   SQLAlchemy 2.0 ORM with dialect auto-detection (MySQL 8.0 in production with an automatic fallback to local SQLite WAL mode), HMAC-SHA256 session token management, and PBKDF2 password hashing.

---

## 3. Deep-Dive: Multi-Agent Execution Graph

The core workflow engine is built using **LangGraph**. A stateful execution begins when a batch is submitted, passing through sequential nodes.

### 3.1 State Representation: `PipelineState`
The state schema defined in `agents_graph/state.py` carries all context across agent boundaries:
```python
class PipelineState(TypedDict):
    dataset_name: str
    dataset_path: str
    batch_id: str
    metadata: Dict[str, Any]
    schema: Dict[str, Any]
    column_types: Dict[str, str]
    missing_values: Dict[str, int]
    duplicate_rows: int
    transformation_history: List[Dict[str, Any]]
    validation_results: Dict[str, Any]
    staging_status: str
    mysql_status: str
    quality_score: float
    root_cause_report: List[Dict[str, Any]]
    business_summary: str
    generated_reports: Dict[str, str]
    dashboard_status: str
    execution_logs: List[str]
    pipeline_status: str
    format_selected: str
    formatted_file_path: str
    storage_reason: str
    storage_status: str
    retry_count: Optional[int]
    circuit_breaker_triggered: Optional[bool]
    error_stack_trace: Optional[str]
    sla_breached: Optional[bool]
```

---

### 3.2 Agent 1: Data Intake Agent (`agents/intake_agent/intake_agent.py`)
- **Role**: Senior Data Engineer
- **Component Identifier**: `com.snaplogic.snaps.ai.IrisIntakeSnap`
- **Core Responsibilities**:
  1. **File Detection & Parsing**:
     - Utilizes `backend/utils/file_utils.py:detect_file_info` to inspect file extensions, text encodings (`utf-8`, `latin1`, `cp1252`), and delimiters (detecting `,`, `\t`, `;`, `|`).
     - Supports **CSV, TSV, TXT, Excel (.xlsx, .xlsm, .xls), JSON, and XML**.
  2. **High-Performance Memory Protection**:
     - For datasets $> 10\text{ MB}$, the agent automatically samples the first 20,000 rows for schema and datatype inference to prevent memory exhaustion.
  3. **Data Profiling**:
     - Computes dimensions ($R \times C$). Throws an explicit `ValueError` if the dataset is empty or lacks data rows.
     - Summarizes null counts per column and computes duplicate record counts (`df.duplicated().sum()`).
  4. **Baseline Quality Measurement**:
     Quality is **empirically measured**, not hallucinated by an LLM:
     $$\text{Initial Quality} = \max\left(0.0, \frac{\text{Total Cells} - \text{Total Nulls} - \text{Duplicate Rows}}{\text{Total Cells}} \times 100\right)$$
  5. **Asynchronous LLM Profiling**:
     - Generates an analytical prompt requesting recommended cleaning steps.
     - Uses **deferred execution (`defer_llm=True`)**: the intake node starts the LLM request in the background (`prefetch_llm`) and proceeds immediately with default recommendations, avoiding pipeline blocking. The Report Agent collects the model's actual recommendations later.

---

### 3.3 Agent 2: Data Transformation Agent (`agents/transformation_agent/transformation_agent.py`)
- **Role**: Senior ETL Engineer
- **Component Identifier**: `com.snaplogic.snaps.transform.DataCleanserSnap`
- **Core Responsibilities**:
  1. **Schema Standardization**:
     - Normalizes all column headers to `snake_case` using lowercase alphanumeric tokens separated by underscores: `standardize_column_name(col)`.
     - Records header renames in `transformation_history`.
  2. **Text Normalization**:
     - Strips leading and trailing whitespaces from string columns. Converts pseudo-null strings (`"nan"`, `"None"`, `""`) back to actual `None` objects.
  3. **Deduplication**:
     - Removes duplicate records while preserving the first occurrence (`df.drop_duplicates()`).
     - Logs removed duplicate count and original vs. new row dimensions.
  4. **Strict Date Parsing & Standardization**:
     - Identifies date columns using whole-token regex matching: `(^|_)(date|datetime|timestamp|time|dt|dob|created_at|updated_at)(_|$)`.
     - Ignores numeric columns (preventing epoch timestamps or runtimes like `runtime_sec` from being mangled).
     - **Factorized mixed-date parsing**: If a text column has repeated values, dates are parsed once per unique value and mapped back, speeding up processing by $>6\times$.
     - **Safety Threshold (`DATE_PARSE_THRESHOLD = 0.8`)**: Requires at least $80\%$ of non-null values to parse successfully. Values that cannot be parsed are preserved in their original text form rather than coerced to `NaT`.
     - Standardizes valid dates into ISO format: `YYYY-MM-DD HH:MM:SS`.
  5. **Domain-Specific & Generic Null Imputation**:
     - `quantity`: Filled with default `1`, coerced to integer.
     - `unit_price`: Filled with the column median reference value (or `10.0` if empty).
     - `total_price`: Dynamically recalculated as $\text{quantity} \times \text{unit\_price}$ where both are available.
     - `customer_id`, `order_id`, `customer_name`: Left untouched so missing values trigger validation rejects rather than invalid synthetic master records.
     - Generic numeric columns: Filled with `0`.
     - Generic text columns: Filled with `"Unknown"`.
  6. **Streaming Cleansing for Large Datasets**:
     - Files $> 10\text{ MB}$ are processed in memory-efficient chunks of 50,000 rows.
  7. **Data Contract Interception**:
     - Immediately after cleaning and before writing outputs, user-defined Data Contracts are enforced via `_enforce_contracts()`. Any dropped rows are removed from the clean file and logged. If a contract `fail` rule is broken, the pipeline halts immediately.

---

### 3.4 Agent 3: Storage & Validation Agent (`agents/storage_agent/storage_agent.py`)
- **Role**: Senior Database & Storage Architect
- **Component Identifier**: `com.snaplogic.snaps.database.MySQLStagingSnap`
- **Core Responsibilities**:
  1. **Target Storage Format Heuristics**:
     - Evaluates whether the dataset should be stored as **SQL, CSV, or Word**:
       - Datasets with relational keys (`customer_id`, `order_id`, `sale_id`) and metric fields map to **SQL / CSV**.
       - Tabular ledger transaction data maps to **CSV**.
       - Primarily textual/narrative datasets map to **Word (.docx)**.
     - Generates an export file in the chosen format in the user's `cleaned data/` directory.
  2. **Relational Entity Mapping**:
     - Maps datasets to relational models (`customers`, `orders`, `sales`, or generic `dataset`).
     - Crucial Safety Rule: If a file contains `customer_id` but also contains other entity keys (such as `transaction_id`), it is classified as a generic `dataset` rather than overwriting the master customer table.
  3. **Row-by-Row Constraint Validation**:
     - Validates primary key presence and checks for intra-batch primary key duplicates (`seen_pks`).
     - Validates mandatory fields (e.g., `customer_name` for customers).
     - Enforces type constraints: integer verification for quantities, floating-point parsing for prices, and date parsing for timestamps.
     - Rejects non-conforming rows individually into `rejected_records` with exact row numbers and human-readable failure reasons.
  4. **Database Staging & Production Load**:
     - Every row (valid or rejected) is logged into staging tables (`staging_customers`, `staging_orders`, `staging_sales`, `staging_dataset`) with its `validation_status` (`Valid` or `Rejected`).
     - Valid rows are staged into production tables via dialect-aware upsert logic (`ON CONFLICT ... DO UPDATE` in SQLite, `ON DUPLICATE KEY UPDATE` in MySQL).
     - Auto-stubs missing foreign keys (`missing_customers_to_stub`, `missing_orders_to_stub`) with placeholder entities (`CUST_DEFAULT`, `ORD_DEFAULT`) so relational integrity constraints do not fail during downstream joins.
  5. **Early Model Prefetching**:
     - As soon as rows are validated and database loading finishes, the storage agent triggers `ask_report_model_early()`, starting the Report Agent's executive summary LLM call while storage formatting concludes.

---

### 3.5 Agent 4: Intelligence & Report Agent (`agents/report_agent/report_agent.py`)
- **Role**: Chief Data Intelligence Officer
- **Component Identifier**: `com.snaplogic.snaps.docx.DocxReportSnap`
- **Core Responsibilities**:
  1. **Deterministic Root Cause Analysis (RCA)**:
     - Directly groups and classifies validation failure reasons using `backend/utils/data_insights.py:build_root_cause_analysis`.
     - Matches errors against standard operational failure modes:
       - *Missing primary key* $\rightarrow$ Source extract lacks mandatory key values.
       - *Duplicate primary key* $\rightarrow$ Multiple contradictory entity versions in batch.
       - *Missing required field* $\rightarrow$ Source upstream extraction dropped mandatory attributes.
       - *Invalid numeric value / Unparseable date* $\rightarrow$ Source type formatting corruption.
     - Assigns technical impact, business impact, and recommendations with confidence scores.
  2. **Empirical Dataset Insights**:
     - Calls `compute_dataset_insights()` to calculate non-hallucinated statistics directly from the cleaned data: row/column counts, metric totals/averages/min/max, date ranges, and categorical frequencies.
     - Masks PII identifiers before including them in report insights.
  3. **Executive Summary Formulation**:
     - Combines measured facts and RCA findings into an executive prompt.
     - When an LLM is available, queries the model for a concise 3–4 sentence executive summary. If the LLM is offline or timed out, generates a deterministic summary from measured statistics.
  4. **Adjusted Quality Score**:
     Penalizes final data quality based on the rejection rate:
     $$\text{Adjusted Quality} = \text{Base Quality} \times \left(1.0 - \frac{\text{Rows Rejected}}{\text{Total Rows}}\right)$$
  5. **Multi-Format Report Exportation**:
     Simultaneously compiles and saves **exactly four standardized report documents**:
     - **PDF (`ReportLab`)**: Formatted executive report with title banners, KPI tables, schema definitions, and RCA tables.
     - **Microsoft Word (.docx) (`python-docx`)**: Editable executive summary and audit tables.
     - **Markdown (.md)**: Clean GFM document optimized for documentation repositories.
     - **JSON (.json)**: Complete machine-readable payload containing all telemetry, transformation steps, and validation results.
  6. **Dual Persistence**:
     - Writes reports to `Accounts/<email>/reports/<filename>/<batch_id>_report.*`.
     - Automatically mirrors a copy to the global server archive `reports/<filename>/`.

---

### 3.6 Agent 5: Human Review Agent (`agents/review_agent/review_agent.py`)
- **Role**: Data Steward & Compliance Officer
- **Trigger**: Executed post-pipeline for all runs (successful, warning, or failed).
- **Core Responsibilities**:
  Audits the raw and cleaned data to determine if human intervention is required, rather than silently trusting automatic transformations.
- **Problem Severities**:
  - `critical`: File was completely unprocessable (pipeline crash, empty file, or zero rows loaded).
  - `high`: High-risk data alteration (heavy imputation $>40\%$, MNAR bias risk, Luhn/Verhoeff-validated PII, significant schema drift, volume crash $>50\%$).
  - `medium`: Low-impact issues (a few outliers, small duplicate share, non-critical dates) logged as informational notes.
- **Specific Auditing Checks**:
  1. **Pipeline Crashes & Empty Files**: Translates complex stack traces into clear explanations (encoding errors, malformed tokens, corrupted zip files).
  2. **Validation Failure Rate**: Flags when $>10\%$ of rows are rejected or when $100\%$ of rows fail.
  3. **Imputation & Statistical Distortion**:
     - Flags columns where $>10\%$ (medium) or $>40\%$ (high) of values were filled.
     - Detects when imputation shifts the column mean by $>10\%$ or shrinks standard deviation by $>20\%$.
     - Detects when placeholder values (`"Unknown"`) exceed $20\%$ or become the mode.
  4. **MNAR (Missing Not At Random) Bias Risk**:
     - Cross-references null rates across categorical groups in other columns.
     - Flags bias risk if missingness in one category differs by $>30\%$ from others (e.g., $74\%$ of rows in `Region = South` missing income vs. $6\%$ elsewhere).
  5. **Sensitive PII Detection**:
     - **Credit Card Numbers**: Validated with the **Luhn algorithm**.
     - **Aadhaar Numbers (India)**: Validated with the **Verhoeff algorithm**.
     - **IBANs**: Validated with **mod-97**.
     - **US SSN, Indian PAN, Passwords, API Keys, Tokens**: Regex and entropy matching.
     - **Emails, Phone Numbers, IP Addresses**: Contact PII detection.
  6. **Schema Drift & Volume Shifts**:
     - Compares the dataset with the previous upload of the same file.
     - Uses string distance (Levenshtein / Gestalt similarity) to detect renamed columns (e.g., `cust_nm` $\rightarrow$ `customer_name`), removed columns, or datatype mutations.
     - Flags volume anomalies (e.g., current upload has $<50\%$ of previous upload's rows).
- **Remediation & Review Queue**:
  - Critical and High issues trigger an `open` item in `review_items`.
  - Reviewers can view affected rows, execute one-click fixes (masking, pseudonymization, dropping columns, group-based filling), or edit raw data in the **Data Editor (`backend/utils/data_editor.py`)**.
  - Reprocessing with the `"reviewed": true` flag marks the review item as `resolved`.

---

## 4. Advanced Data Platform Capabilities

### 4.1 Data Contracts Engine (`backend/utils/contracts.py`, `backend/api/contracts.py`)
Inspired by Great Expectations, Soda, and dbt contracts, Control AI enforces declarative quality contracts on cleaned datasets before database loading.
- **Rule Types**:
  - **Row-level Rules**:
    - `not_null`: Ensures values are present.
    - `unique`: Verifies distinctness across rows.
    - `between`: Enforces lower and upper numeric boundaries (`min`, `max`).
    - `allowed_values`: Restricts values to an enumerated set (case-sensitive or insensitive).
    - `regex`: Evaluates string compliance against regular expressions.
    - `type`: Enforces semantic datatypes (`numeric`, `integer`, `date`, `text`).
  - **Dataset-level Rules**:
    - `column_exists`: Verifies mandatory column presence.
    - `max_null_pct`: Restricts null percentage to $\le N\%$.
    - `row_count_min` / `row_count_max`: Enforces minimum/maximum row bounds.
- **Enforcement Actions**:
  - `warn`: Records contract violation in run logs without altering data.
  - `drop`: Drops non-compliant rows from the cleaned dataset and logs a transformation step.
  - `fail`: Halts pipeline execution immediately before database staging occurs.
- **Contract Profiling (`/contracts/suggest`)**:
  Automatically inspects a clean run and generates a draft contract with inferred constraints.

---

### 4.2 Data Observability & Learned Baselines (`backend/utils/observability.py`)
Eliminates static threshold tuning by learning the operational baseline of each dataset over time (Monte Carlo approach).
- **Metric Tracking**: Tracks 7 operational signals per run: `rows`, `columns`, `missing_pct`, `duplicate_pct`, `rejected_pct`, `quality_after`, and `execution_time`.
- **Dataset Key Normalization**: Strips timestamps, GUIDs, and random run hashes so `orders_20261105.csv` and `orders_20261106.csv` map to the same dataset baseline (`orders.csv`).
- **Robust Statistical Anomaly Detection**:
  - Requires a minimum history of 3 runs.
  - Computes the **Median** and **Median Absolute Deviation (MAD)** across historical deliveries:
    $$\text{Scale} = 1.4826 \times \text{MAD}$$
    $$\text{Robust } Z = \frac{\text{Value} - \text{Median}}{\text{Scale}}$$
  - Identifies anomalies when $|Z| \ge 3.5$ (High severity when $|Z| \ge 7.0$).
  - **One-Directional Quality Logic**: Enhancements in quality or reductions in errors are never flagged as anomalies; only regressions trigger alerts.
- **Freshness Monitoring**:
  Calculates the typical arrival interval between successive batches. A dataset is marked `late` if silence exceeds $2.0\times$ its expected delivery window.

---

### 4.3 Column-Level Lineage & OpenLineage Standard (`backend/utils/lineage.py`)
Tracks data movement from raw ingestion through transformation to database tables.
- **Fine-Grained Column Mapping**:
  Reconstructs lineage graphs capturing:
  - Header renames (`IDENTITY` / `renamed`).
  - Imputation & recalculations (`TRANSFORMATION` / `missing values filled` / `derived`).
  - Date parsing (`TRANSFORMATION` / `dates standardized`).
  - Column removals (`TRANSFORMATION` / `dropped`).
- **OpenLineage Spec Compliance**:
  - Implements the OpenLineage 2.0.2 specification.
  - Generates standard `RunEvent` payloads with `InputDataset`, `OutputDataset`, `SchemaDatasetFacet`, and `ColumnLineageDatasetFacet`.
  - When `OPENLINEAGE_URL` is set in `.env`, automatically pushes run events to **Marquez, DataHub, Apache Atlas, or Atlan**.

---

### 4.4 Automated Scheduling Engine (`backend/core/scheduler.py`)
- Executes in a background daemon thread (`TICK_SECONDS = 30`).
- Supports automated recurring ingestion of public file URLs or paginated REST APIs every $N$ minutes.
- **Process Race Prevention**: Uses atomic SQL updates (`UPDATE schedules ... WHERE id = :id AND next_run_at = :expected`) to claim due runs, ensuring multi-instance deployments never execute duplicate jobs.
- **Exponential Backoff & Jitter**: Scheduled downloads handle transient failures (HTTP 408, 429, 5xx) with randomized exponential retry delays.
- **Stale Run Recovery**: Automatically detects and marks abandoned runs as `Failed` if a server restart occurs mid-pipeline.

---

### 4.5 Real-Time Streaming & Synthetic Telemetry
Supports streaming batch uploads alongside traditional files via `POST /api/v1/upload/realtime`:
1. **Financial Transactions (`transactions`)**: Ingests transactions with customer IDs, merchant metadata, currency amounts, and injected anomalies.
2. **Industrial IoT Telemetry (`iot_sensors`)**: Edge sensor telemetry tracking vibration frequencies, pressure (PSI), temperature, and power draw (kW).
3. **E-Commerce Logistics (`ecommerce_orders`)**: Multi-region retail orders with SKU catalogs, unit prices, quantities, and authorization flags.

---

### 4.6 Power BI Star-Schema Export Engine (`backend/api/powerbi.py`)
Exports a dimensional model directly to `Accounts/<email>/powerbi/*.csv`:
- `FactSales`: Transaction-level metrics (sales, quantities, prices).
- `FactOrders`: Order statuses, timestamps, total amounts.
- `DimCustomer`: Master customer attributes, regions, contact info.
- `FactExecution`: Pipeline duration, start/end timestamps, operational status.
- `FactDataQuality`: Missing values, duplicate counts, empirical quality scores.
- `DimAgent`: Agent decision audit trail, confidence levels, execution latencies.
- **Power BI Integration**: Power BI Desktop can connect directly to the folder to load the star schema, relationships, and pre-built DAX measures.

---

## 5. Security Architecture, Authentication & Sandboxing

Security is embedded across every layer of the platform:

1. **Authentication & Session Management**:
   - `backend/core/security.py`: Issues cryptographically signed HMAC-SHA256 session tokens (`create_token`, `verify_token`) containing expiration timestamps (`TOKEN_TTL_SECONDS = 12h`).
   - The token's subject (`sub`) strictly defines the authenticated user email. Client-supplied `X-User-Email` headers are stripped and overwritten by the auth middleware (`AuthIdentityMiddleware`).
   - Passwords are encrypted using **PBKDF2-HMAC-SHA256** with 200,000 hashing iterations and unique 16-byte cryptographic salts. Legacy plaintext records are automatically upgraded upon successful login.
2. **API Keys**:
   - Users can generate personal API keys (`cai_...`). Only a SHA-256 hash of the secret is stored in the database.
   - External automation platforms (SnapLogic) authenticate using `X-API-Key: $SERVICE_API_KEY` accompanied by `X-User-Email`.
3. **Filesystem Confinement (Sandbox Jail)**:
   - Filenames are sanitized via regex (`sanitize_filename`), stripping dangerous characters, null bytes, and directory traversal tokens (`../`).
   - File access is validated via `is_within(path, base)` to prevent path traversal outside designated workspace directories.
   - Upload of executable or serialized code formats (`.exe`, `.bat`, `.sh`, `.py`, `.js`, `.pkl`, `.pickle`) is strictly blocked.
4. **SSRF (Server-Side Request Forgery) Prevention**:
   - URL ingestion (`/upload/url`, `/rag/upload/url`) utilizes `validate_public_url()`.
   - Resolves target hostnames against DNS and validates that IPs do not belong to private (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`), loopback (`127.0.0.1`), link-local, or multicast subnets.
   - Validates every hop in redirect chains.
5. **Safe AI Execution & Arithmetic Evaluation**:
   - The AI Assistant chat avoids unsafe `eval()` calls. Math queries are parsed and computed using a restricted Abstract Syntax Tree (AST) evaluator (`safe_eval_arithmetic`) with bounded exponent limits.
   - System prompts and user inputs are sanitized against prompt-injection patterns.

---

## 6. Persistence & Database Architecture

The persistence model supports both enterprise relational environments and isolated local execution.

```mermaid
erDiagram
    USERS ||--o{ API_KEYS : owns
    USERS ||--o{ SCHEDULES : configures
    USERS ||--o{ DATA_CONTRACTS : defines
    USERS ||--o{ RAW_UPLOADS : uploads
    USERS ||--o{ CUSTOMERS : owns
    USERS ||--o{ ORDERS : owns
    USERS ||--o{ SALES : owns

    RAW_UPLOADS ||--o{ PIPELINE_LOGS : triggers
    PIPELINE_LOGS ||--o{ AGENT_LOGS : logs
    PIPELINE_LOGS ||--o{ QUALITY_REPORTS : measures
    PIPELINE_LOGS ||--o{ ROOT_CAUSE_REPORTS : diagnoses
    PIPELINE_LOGS ||--o{ GENERATED_REPORTS : produces
    PIPELINE_LOGS ||--o{ REVIEW_ITEMS : flags

    CUSTOMERS ||--o{ ORDERS : places
    ORDERS ||--o{ SALES : contains
```

### 6.1 Database Schema Reference (`backend/database/models.py`)

| Table Name | Category | Primary Key | Key Attributes / Relationships |
|---|---|---|---|
| `users` | Auth | `id` (Auto-inc) | `email` (Unique), `password` (PBKDF2 hash), `reset_code`, `display_name`, `webhook_url`, `notify_on` |
| `api_keys` | Auth | `id` (Auto-inc) | `user_email`, `name`, `key_prefix`, `key_hash` (Unique SHA-256), `revoked`, `last_used_at` |
| `raw_uploads` | Ingestion | `id` (Auto-inc) | `filename`, `batch_id` (Indexed), `source`, `file_type`, `uploaded_by`, `status` |
| `customers` | Production | `customer_id` | `customer_name`, `email`, `phone`, `region`, `uploaded_by` |
| `staging_customers`| Staging | `id` (Auto-inc) | `customer_id`, `customer_name`, `email`, `phone`, `region`, `batch_id`, `row_number`, `validation_status` |
| `orders` | Production | `order_id` | `customer_id` (FK $\rightarrow$ `customers`), `order_date`, `status`, `total_amount`, `uploaded_by` |
| `staging_orders` | Staging | `id` (Auto-inc) | `order_id`, `customer_id`, `order_date`, `status`, `total_amount`, `batch_id`, `row_number`, `validation_status` |
| `sales` | Production | `sale_id` | `order_id` (FK $\rightarrow$ `orders`), `product_id`, `quantity`, `unit_price`, `total_price`, `sale_date`, `uploaded_by` |
| `staging_sales` | Staging | `id` (Auto-inc) | `sale_id`, `order_id`, `product_id`, `quantity`, `unit_price`, `total_price`, `sale_date`, `batch_id`, `row_number`, `validation_status` |
| `staging_dataset` | Staging | `id` (Auto-inc) | `batch_id`, `row_number`, `data_json` (Text), `validation_status` |
| `pipeline_logs` | Audit | `pipeline_id` | `start_time`, `end_time`, `execution_time`, `status` (`Running`, `Success`, `Passed with Warnings`, `Failed`) |
| `agent_logs` | Audit | `id` (Auto-inc) | `batch_id`, `agent_name`, `task`, `reasoning` (Text), `confidence`, `execution_time` |
| `quality_reports` | Quality | `id` (Auto-inc) | `batch_id`, `missing_values`, `duplicate_count`, `quality_score`, `schema_match` |
| `root_cause_reports`| Diagnostics | `id` (Auto-inc) | `batch_id`, `issue`, `root_cause`, `business_impact`, `technical_impact`, `recommendation`, `confidence` |
| `generated_reports` | Reporting | `id` (Auto-inc) | `batch_id`, `pdf_path`, `docx_path`, `json_path`, `markdown_path` |
| `review_items` | Governance | `id` (Auto-inc) | `batch_id`, `user_email`, `filename`, `status` (`open`, `resolved`, `dismissed`), `kind`, `severity`, `issues_json`, `edits_json` |
| `schedules` | Automation | `id` (Auto-inc) | `user_email`, `name`, `source_url`, `interval_minutes`, `enabled`, `next_run_at`, `source_type`, `connector_json` |
| `data_contracts` | Governance | `id` (Auto-inc) | `user_email`, `name`, `dataset_pattern`, `rules_json`, `enabled` |
| `rag_documents` | AI RAG | `id` (Auto-inc) | `filename`, `file_type`, `file_path`, `content` (Extracted Text), `uploaded_by` |

### 6.2 Dual-Engine Strategy & Auto-Migration
- **MySQL 8.0**: Targeted in production with connection pooling (`pool_pre_ping=True`).
- **SQLite 3 Fallback**: If MySQL is unreachable, seamlessly initializes `agentic_ai_etl.db` in SQLite **WAL (Write-Ahead Logging)** mode with `synchronous=NORMAL` to prevent locking during concurrent reads.
- **Zero-Downtime Dynamic Schema Upgrade (`_upgrade_schema`)**:
  Inspects existing database tables on startup. If new nullable columns or indexes exist in SQLAlchemy models but are missing from the live database, issues `ALTER TABLE ... ADD COLUMN` and `CREATE INDEX` statements automatically.

---

## 7. Complete API Router Specification (`/api/v1`)

| Router Prefix | HTTP Method | Endpoint Path | Description | Access Control |
|---|:---:|---|---|---|
| **`/auth`** | `POST` | `/signup` | Registers new user account | Public |
| | `POST` | `/login` | Authenticates credentials and issues signed session token | Public |
| | `GET` | `/me` | Returns profile of current authenticated user | Bearer Token / API Key |
| | `POST` | `/forgot-password` | Initiates 15-minute verification code | Public |
| | `POST` | `/verify-reset-code`| Verifies 6-digit password reset code | Public |
| | `POST` | `/reset-password` | Updates password after code verification | Public |
| | `PUT` | `/profile` | Updates display name and birthdate | Bearer Token / API Key |
| | `POST` | `/change-password` | Updates user password | Bearer Token / API Key |
| | `GET`/`POST`/`DELETE`| `/api-keys` | Manages per-user hashed API keys (`cai_...`) | Bearer Token |
| | `GET`/`PUT`/`POST` | `/notifications` · `/test` | Webhook URL and notification preferences | Bearer Token / API Key |
| **`/upload`** | `POST` | `/` | Ingests raw data file (CSV, XLSX, JSON, XML, etc.) | Bearer Token / API Key |
| | `POST` | `/url` | Ingests data directly from public HTTP/HTTPS URL | Bearer Token / API Key |
| | `POST` | `/realtime` | Generates and registers synthetic streaming batch | Bearer Token / API Key |
| | `POST` | `/api` · `/api/preview` | Ingests and previews paginated JSON REST APIs | Bearer Token / API Key |
| **`/pipeline`** | `POST` | `/start` | Initiates LangGraph ETL workflow for uploaded batch | Bearer Token / API Key |
| | `GET` | `/status` | Fetches real-time status, step logs, and stage previews | Bearer Token / API Key |
| | `GET` | `/flowchart` · `/graph-json` | Renders SVG flowchart or LangGraph DAG topology | Bearer Token / API Key |
| | `POST` | `/intake` · `/transform` · `/store` · `/report` | Executes individual agent (SnapLogic IIP interface) | Service Key / Token |
| **`/history` / `/runs`** | `GET` | `/history` | Lists all historical pipeline runs | Bearer Token / API Key |
| | `GET` | `/history/{batch_id}/details`| Full run details (summary, changes, rejections, RCA) | Bearer Token / API Key |
| | `GET` | `/history/{batch_id}/log` | Complete formatted execution process log | Bearer Token / API Key |
| | `GET` | `/history/{batch_id}/preview`| Paginated rows with per-column statistical profile | Bearer Token / API Key |
| | `GET` | `/history/{batch_id}/rejected.csv` | Downloads rejected rows with rejection reasons | Bearer Token / API Key |
| | `GET` | `/history/compare` | Compares metrics and columns of two runs side by side | Bearer Token / API Key |
| | `GET` | `/history/export` | Exports run history table as CSV | Bearer Token / API Key |
| | `DELETE`| `/history/{batch_id}` | Purges run records, logs, reports, and staging data | Bearer Token / API Key |
| **`/review`** | `GET` | `/review` | Lists runs flagged for Human Review | Bearer Token / API Key |
| | `GET`/`POST` | `/review/{batch_id}` | Inspects or marks review item as resolved/dismissed | Bearer Token / API Key |
| | `GET`/`POST` | `/review/{batch_id}/data` | Reads data rows or applies corrective edits | Bearer Token / API Key |
| | `POST` | `/review/{batch_id}/data/revert` | Restores original unedited file | Bearer Token / API Key |
| **`/contracts`** | `GET`/`POST` | `/contracts` | Lists or creates declarative data contracts | Bearer Token / API Key |
| | `PATCH`/`DELETE`| `/contracts/{id}` | Updates or deletes contract | Bearer Token / API Key |
| | `GET` | `/contracts/suggest` | Auto-generates contract rules from cleaned run | Bearer Token / API Key |
| | `POST` | `/contracts/{id}/test` | Dry-runs contract against batch without saving | Bearer Token / API Key |
| | `GET` | `/contracts/rule-types` | Informs UI of available rule types, parameters, actions | Bearer Token / API Key |
| **`/observability`** | `GET` | `/observability/datasets` | Health, freshness, and anomaly history for all datasets | Bearer Token / API Key |
| | `GET` | `/observability/runs/{batch_id}` | Compares batch metrics against historical baseline | Bearer Token / API Key |
| | `GET` | `/lineage/{batch_id}` | Column-level lineage graph | Bearer Token / API Key |
| | `GET` | `/lineage/{batch_id}/openlineage` | Standard OpenLineage JSON events | Bearer Token / API Key |
| **`/dashboard`** | `GET` | `/summary` · `/metrics` | Executive KPIs (rows, success rates, durations, quality) | Bearer Token / API Key |
| | `GET` | `/trends` | 14/30-day run trends, success/failure counts, runtimes | Bearer Token / API Key |
| | `GET` | `/system` | Database latency, AI model provider, disk size | Bearer Token / API Key |
| | `GET` | `/datasets` | Explores cleaned datasets in user workspace | Bearer Token / API Key |
| **`/reports`** | `GET` | `/folders` · `/history` | Grouped report listings | Bearer Token / API Key |
| | `GET` | `/download/{batch_id}` | Downloads report in PDF, Word, Markdown, or JSON | Bearer Token / API Key |
| | `GET` | `/latest` | Downloads latest generated report | Bearer Token / API Key |
| **`/powerbi`** | `GET` | `/status` · `/schema` | Connector status, table row counts, star schema | Bearer Token / API Key |
| | `POST` | `/refresh` | Re-exports star schema CSV files for Power BI Desktop | Bearer Token / API Key |
| **`/agent/chat`** | `POST` | `/` | Natural-language AI chat with workspace context & files | Bearer Token / API Key |
| **`/rag`** | `POST`/`GET`/`DELETE`| `/upload` · `/documents` · `/search` | Ingests, parses, and searches enterprise knowledge docs | Bearer Token / API Key |
| **`/health`** | `GET` | `/` | Service health status and database latency probe | Public |

---

## 8. Frontend User Interface Architecture

The user interface (`frontend/`) is engineered as a zero-dependency, high-performance **Single-Page Application (SPA)** written in semantic HTML5, Vanilla JavaScript (ES6+), and Vanilla CSS3 with Glassmorphism aesthetic tokens.

### 8.1 Component Breakdown & Script Roles
1. **`index.html`**:
   - Split-screen Glassmorphic sign-in panel with integrated animated pipeline visualizer.
   - Collapsible sidebar with navigation groups: *Workspace* (Dashboard, Pipeline, Ingestion, Task Center, Schedules, Data Quality, Human Review), *Insights* (History, Reports, Logs, Storage, Power BI, AI Assistant), and *Account* (Settings).
   - Global topbar with quick search (`Ctrl+K`), theme toggle, task counter, notifications, and profile menu.
2. **`app.js`**:
   - Central authentication state machine (`initAuth`, token persistence in `localStorage`, logout, token-injection interceptor for `fetch`).
   - Pipeline view controller: drag-and-drop file ingestion, stage progression polling (`/pipeline/status`), live SVG flowchart rendering, and console streaming.
   - Built-in AI Assistant chat dialog with intent routing (files, logs, run details).
3. **`views.js`**:
   - Renders History table, dynamic pagination, and run selection.
   - Controls Reports explorer, Logs terminal viewer with live copy/download, and Workspace Storage browser.
4. **`jobs.js` (Task Center)**:
   - Manages parallel multi-task execution. When multiple files are dropped, queues and executes them concurrently up to the configured limit (default: 3 parallel pipelines).
   - Provides background task tracking, stage progress bars, and notifications.
5. **`ui.js`**:
   - Command palette modal (`Ctrl+K`): fuzzy navigation across pages, runs, and actions.
   - Keyboard navigation shortcuts (`?` for help, `G` then `D`/`P`/`H`/`S`, `N` for new run, `T` for theme).
   - Theme management (Dark, Light, System) and accent color switching.
6. **`review.js` & `review-editor.js`**:
   - **Review Queue**: Displays cards for files requiring human intervention, categorized as "Not processed" (Critical) or "Needs decision" (High).
   - **Visual Data Editor**: Renders the raw dataset in an editable grid. Highlights problematic rows/cells and allows one-click fixes (PII masking, group-median filling, column removal, deduplication).
7. **`quality.js`**:
   - Renders the Data Quality dashboard: dataset health indicators, anomaly alerts, freshness monitors, and the interactive Data Contract builder/tester.

---

## 9. SnapLogic IIP Commercial Integration

The platform provides dedicated compatibility with **SnapLogic Intelligent Integration Platform (SnapLogic IIP)**, enabling hybrid workflows:
- **`snaplogic/snaplogic_pipeline.json`**:
  An exportable SnapLogic pipeline definition configured with standard Snaps:
  1. `com.snaplogic.snaps.binary.FileReader`: Monitors `/app/data/raw` on an automated 5-second polling interval.
  2. `com.snaplogic.snaps.rest.RESTPost`: Calls `/api/v1/pipeline/start` with `X-API-Key: $SERVICE_API_KEY` and `X-User-Email: admin@controlai.net`.
  3. `com.snaplogic.snaps.rest.RESTGet`: Polls `/api/v1/pipeline/status` until completion.
  4. `com.snaplogic.snaps.binary.FileWriter`: Automatically moves processed files to `/app/data/archive`.
- **Individual Agent Endpoints**:
  Exposes granular endpoints (`/pipeline/intake`, `/pipeline/transform`, `/pipeline/store`, `/pipeline/report`) allowing individual Snaps to call specific agents independently.

---

## 10. Deployment, Containerization & Operations

### 10.1 Docker Topology (`docker/docker-compose.yml`)
The platform is containerized using three microservices:
1. **`etl_mysql`**:
   - MySQL 8.0 server on port `3306`.
   - Volume: `mysql_data:/var/lib/mysql`.
   - Healthcheck: `mysqladmin ping -h localhost -uetl_user -petl_password`.
2. **`etl_backend`**:
   - Built via `docker/Dockerfile.backend` (Python 3.11 slim).
   - Runs `uvicorn backend.main:app --host 0.0.0.0 --port 8000`.
   - Volume mounts: `Accounts/`, `data/`, `reports/`, `logs/` to ensure user workspaces and reports survive container rebuilds.
   - Waits for `etl_mysql` healthy state before booting.
3. **`etl_ollama` (Optional Profile)**:
   - Activated via `docker compose --profile ollama up`.
   - Runs local LLM models (e.g., `llama3`) on port `11434` for fully air-gapped environments.

### 10.2 Cloud Deployment (`render.yaml`)
Configured for automated one-click deployment to **Render** using a persistent disk (`/data`, 10 GB) mounted to preserve user accounts, uploads, and reports across restarts.

---

## 11. Project Directory Layout & File Map

```text
ETL-A/
├── .env.example                      # Template for configuration and secret variables
├── CHANGELOG.md                      # Detailed history of platform versions and feature releases
├── README.md                         # Public overview and quick-start guide
├── render.yaml                       # Cloud infrastructure blueprint for Render hosting
├── requirements.txt                  # Python production package dependencies
├── cleanup_all.py                    # Administrator maintenance utility for resetting workspaces
│
├── agents/                           # Cognitive Agent Implementations
│   ├── intake_agent/                 # Agent 1: Delimiter/encoding detection, schema profiling, initial quality
│   ├── transformation_agent/         # Agent 2: Header snake_case, trimming, date standardizing, null imputation
│   ├── storage_agent/                # Agent 3: SQL/CSV/Word format selection, constraint verification, DB load
│   ├── report_agent/                 *# Agent 4: Deterministic RCA, measured insights, 4-format report generator*
│   └── review_agent/                 # Agent 5: Human review steward, PII scanner, MNAR bias, schema drift auditor
│
├── agents_graph/                     # LangGraph Multi-Agent Orchestration
│   ├── graph.py                      # StateGraph construction and edge compilation
│   ├── nodes.py                      # Node worker definitions and early model prefetching logic
│   └── state.py                      # PipelineState TypedDict definition
│
├── backend/                          # Core FastAPI Application
│   ├── main.py                       # FastAPI entrypoint, lifespan startup/recovery, auth middleware
│   ├── api/                          # REST Domain Routers
│   │   ├── auth.py                   # Authentication, user profile, password reset, API keys, notifications
│   │   ├── chat.py                   # AI Assistant chat router with safe bounded math & file delivery
│   │   ├── contracts.py              # Data contracts CRUD, rule suggestions, and dry-run testing
│   │   ├── dashboard.py              # Executive KPI telemetry, trends, and system health
│   │   ├── health.py                 # Service healthcheck and database ping latency
│   │   ├── observability.py          # Learned statistical baselines, anomaly checks, and OpenLineage
│   │   ├── pipeline.py               # Background pipeline execution worker and state manager
│   │   ├── powerbi.py                # Star-schema CSV exporter and DAX schema guidance
│   │   ├── rag.py                    # Enterprise knowledge-base document upload, parsing, and search
│   │   ├── reports.py                # Report explorer and document download endpoints
│   │   ├── review.py                 # Human review queue, problem resolution, and Data Editor API
│   │   ├── runs.py                   # Run history, dataset previews, side-by-side comparison, CSV export
│   │   ├── schedules.py              # Automated URL and REST API recurring ingestion schedules
│   │   └── upload.py                 # File upload, URL ingestion, and REST API connector
│   ├── core/                         # Low-Level System Services
│   │   ├── llm.py                    # Multi-provider LLM abstraction (Gemini / Ollama / Offline Fallback)
│   │   ├── notify.py                 # Universal webhook notification dispatcher (Slack/Teams/Discord)
│   │   ├── scheduler.py              # Daemon background thread for automated schedule execution
│   │   └── security.py               # PBKDF2 hashing, session tokens, path confinement, SSRF guard
│   ├── database/                     # Persistence Layer
│   │   ├── models.py                 # SQLAlchemy relational ORM models (Auth, Ingestion, Quality, Tables)
│   │   ├── mysql.py                  # Database engine initialization (MySQL 8 with SQLite WAL fallback)
│   │   └── repository.py             # Reusable database CRUD and audit logging helpers
│   ├── schemas/                      # Pydantic Schemas
│   │   └── schemas.py                # Request/response validation models
│   └── utils/                        # Utilities & Domain Logic
│       ├── account_utils.py          # Per-user workspace isolation paths (`Accounts/<user>/`)
│       ├── api_connector.py          # Paginated REST API extractor and record flattener
│       ├── contracts.py              # Declarative data contracts evaluation engine
│       ├── data_editor.py            # File loading, cell editing, and corrective save operations
│       ├── data_insights.py          # Deterministic insights, RCA classification, and recommendations
│       ├── file_utils.py             # File reader, delimiter sniffer, and format converters
│       ├── flowchart_generator.py    # SVG pipeline flowchart generator
│       ├── lineage.py                # Column-level lineage builder and OpenLineage exporter
│       ├── observability.py          # Robust Z-score anomaly detector and freshness monitor
│       ├── pii.py                    # Luhn/Verhoeff/mod-97 PII scanner and masking engine
│       ├── report_utils.py           # Multi-format report exporter (ReportLab PDF, python-docx, MD, JSON)
│       └── text.py                   # String and pluralization helpers
│
├── frontend/                         # Modern Single-Page Application (SPA)
│   ├── index.html                    # Single-page HTML structure and layout
│   ├── style.css                     # Glassmorphic responsive design system with Light/Dark themes
│   ├── app.js                        # Auth state, pipeline monitoring, live chart, and AI assistant chat
│   ├── views.js                      # History, reports explorer, logs terminal, and storage browser
│   ├── jobs.js                       # Task Center (parallel multi-pipeline manager)
│   ├── ui.js                         # Command palette (Ctrl+K), shortcuts, and theme switcher
│   ├── review.js                     # Human review queue cards and decision actions
│   ├── review-editor.js              # Inline visual Data Editor with one-click fix buttons
│   ├── quality.js                    # Data Quality dashboard, anomaly feed, and contract editor
│   ├── insights.js                   # Statistical insight visualizations
│   └── automation.js                 # Recurring schedule configuration dialogs
│
├── docker/                           # Container Infrastructure
│   ├── Dockerfile.backend            # Multi-stage Python 3.11 container definition
│   ├── docker-compose.yml            # Multi-service composition (Backend, MySQL, Ollama)
│   └── entrypoint.sh                 # Container entrypoint script
│
├── dashboards/powerbi/               # Power BI Semantic Model Guidance
│   └── README.md                     # Star-schema modeling guide and DAX formulas
│
├── docs/                             # Technical Documentation
│   ├── Architecture.md               # Clean architecture overview and Mermaid diagrams
│   ├── Database.md                   # Relational database schema reference
│   ├── Deployment.md                 # Local, Docker, and Render deployment runbook
│   ├── DEVELOPER_GUIDE.md            # Custom agent extension guide
│   ├── caching_mechanism.md          # State resiliency and local backup details
│   ├── intake_agent.md               # Detailed specification of Agent 1
│   ├── transformation_agent.md       # Detailed specification of Agent 2
│   └── RUNBOOK.md                    # Operational troubleshooting and runbook
│
├── snaplogic/                        # Enterprise Integration Artifacts
│   └── snaplogic_pipeline.json       # Exportable SnapLogic IIP pipeline definition
│
├── tests/                            # Unit & Integration Test Suite
│   └── test_modern_features.py       # Pytest suite for contracts, observability, lineage, and API connector
│
└── Accounts/                         # Per-User Workspace Directories (Git-ignored)
    └── <email>/                      # Isolated workspace per user
        ├── data/raw/                 # Ingested raw files
        ├── cleaned data/             # Transformed and formatted datasets
        ├── reports/                  # Generated multi-format reports
        ├── logs/                     # Detailed execution logs
        └── powerbi/                  # Exported star-schema CSV files
```

---

## 12. Conclusion & Summary

The **Intelligent Autonomous Agentic AI ETL Platform (Control AI)** represents a state-of-the-art fusion of enterprise data engineering and autonomous cognitive agents. By decoupling empirical measurement (profiling, cleansing, constraint verification, and statistics) from AI narration and review, it ensures that data remains **accurate, reliable, and completely auditable**. 

Its native support for **Data Contracts**, **Monte Carlo-style Observability**, **OpenLineage**, **Human-in-the-Loop Review**, and **Commercial SnapLogic Integration** makes it a complete, production-ready solution capable of handling diverse enterprise datasets at scale.
