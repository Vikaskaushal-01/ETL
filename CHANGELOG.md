# Changelog

All notable changes to the **Intelligent Autonomous Agentic AI ETL Platform** are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [Unreleased]

### 🚀 Added
- **Incremental loads (change data capture)**: every loaded row is fingerprinted per account, dataset and key. Each run reports how many rows were **inserted, updated (with field-level before / after values), unchanged** or missing from the delivery, and the dataset's **high watermark**; rows older than an `updated_at`-style watermark are reported as late-arriving. With `CDC_MODE=incremental` (default) unchanged rows are not written again, and keyed generic datasets are no longer re-appended in full on every delivery. Run details > **Load diff**; API `/cdc/runs/{batch_id}`, `/cdc/datasets`, `DELETE /cdc/datasets/{key}` (next load is a full load).
- **Parquet**: Parquet files can be uploaded and run (previews read only the first row group), and cleaned data is also saved as Parquet (`EXPORT_PARQUET`).
- **Prometheus metrics** at `/metrics`: requests by route template and status, latency histograms, in-flight requests, rate-limited requests, runs by status, average runtime and quality, rows by validation status, open reviews, CDC-tracked rows (optional `METRICS_TOKEN`).
- **Rate limiting**: token bucket per account (`RATE_LIMIT_PER_MINUTE`) and a stricter one per address on sign-in, sign-up and password reset (`RATE_LIMIT_AUTH_PER_MINUTE`); 429 with `Retry-After` and `X-RateLimit-*` headers.
- **Audit log**: every state-changing call and every data download is recorded (account, how it signed in, route, resource, status, address, duration), written in batches in the background. Settings > **Audit Log** with filters and CSV export; the administrator sees every account. API `/audit`, `/audit/export.csv`.

### 🧭 Dashboard
- A Cleaned Files page (in the sidebar, under Dashboard) and a matching panel on the Dashboard list every file the pipeline has cleaned, newest first, one row per file with a download button for each format it was saved in (CSV, Parquet, SQL, Word, ...). It has its own search, refreshes after each run, and "Open in Storage" jumps to the cleaned-data folder.
- Sidebar badges (Cleaned Files, Human Review, Data Quality) count only what is new since the page was last opened, and opening the page clears them. Cleaned Files counts every successful cleaning (the same file cleaned twice adds 2) and checks for runs started elsewhere every 30 seconds; a new review item or a dataset with a new problem counts as new. What was seen is remembered per account in the browser; the totals in the page and dashboard panel headings are unchanged.
- The app page is served with `Cache-Control: no-cache`, so browsers pick up a new version without a hard refresh.

### ✨ Cleaning
- Text is standardized: repeated spaces are collapsed, names written all in capitals or all in lower case are capitalized ("BOB JONES" → "Bob Jones"; "McDonald" is left as written), and each category gets one spelling ("shipped", "SHIPPED " and the clear typo "Shiped" become "Shipped"). A value is only treated as a typo when it is rare, one letter away from a much more common value, and has the same digits; every change is listed in the run's log and lineage.
- Empty numbers can be computed from a division or difference of two other columns as well as a product or sum (an empty quantity becomes total_price / unit_price), in the pipeline and in the Human Review data editor.

### ⚡ Performance
- A Gemini key that is out of quota no longer stalls every run: a quota error skips that model for Google's suggested retry time, two in a row skip Gemini entirely until then, and the client no longer retries a refused request itself. Runs that waited the full `PIPELINE_LLM_WAIT_SECONDS` now finish in about a second for small files.
- Missing-value planning reads each distinct value of a long text column once instead of every row (same decisions, about 3x faster on repetitive columns); the load loop and incremental-load bookkeeping do less work per row.
- Parsed files are cached by size and modification time instead of hashing the whole file on every read.
- API key requests no longer cost a database read and commit each: lookups are cached for `API_KEY_CACHE_SECONDS` and usage counters are written in batches (a revoked key stops working at once).
- MySQL connections are pooled and recycled (`DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, `DB_POOL_RECYCLE`).

### 🐛 Fixed
- Data Ingestion no longer shows the live log console with a close button that does nothing: opening the page scrolled the whole app and exposed the closed console.
- The live log console's close button has a tooltip, a screen-reader label and a visible keyboard focus, and the log output is announced as a log.
- Parquet uploads failed: `pyarrow` was not a dependency, and cleaned Parquet files were written as CSV.
- Filling missing quantities no longer warns (and will not fail on pandas 4) when the column holds text.
- **Data contracts** (like Databricks Lakeflow expectations, Great Expectations / Soda checks and dbt contracts): rules a dataset must meet (never empty, unique, within range, one of a set of values, matches a pattern, has a type, column present, at most N% empty, row count), each set to **warn**, **drop the rows** or **fail the run**. They are checked on the cleaned data before anything is loaded; dropped rows are recorded as a change and a broken fail rule stops the run with the rules it broke. Contracts can be **suggested from a good run** and **tested on any run** before saving (`/contracts`, `/contracts/suggest`, `/contracts/{id}/test`).
- **Data observability with learned baselines** (like Monte Carlo): every run is compared with the earlier runs of the same dataset (row and column count, missing, duplicate and rejected share, quality, runtime) using a robust z-score, from the 4th delivery on. Datasets get a **freshness** monitor (late when silent for twice the usual interval). Deliveries such as `orders_20261105.csv` and `orders_20261106.csv` count as one dataset.
- A **Data Quality** page (sidebar, `G` then `Q`): every dataset's health with row and quality trends, freshness and the latest finding, and the contract list and editor.
- **Column-level lineage** for every run (source column, cleaned column, transformations, warehouse table) and **OpenLineage** export, sent automatically to Marquez, DataHub or any OpenLineage endpoint when `OPENLINEAGE_URL` is set (`/lineage/{batch_id}`, `/lineage/{batch_id}/openlineage`).
- **REST API connector** (like Fivetran / Airbyte HTTP sources): pull a JSON API with automatic record detection, pagination (Link headers, next URLs, cursors, page or offset parameters) and nested objects flattened to columns, with a preview before running. The Authorization header is used for that request only and never stored (`/upload/api`, `/upload/api/preview`). Schedules can pull an API too.
- **Retries with exponential backoff and jitter** for scheduled downloads (`SCHEDULER_RETRIES`).
- Run details show anomalies, a **Contracts** tab and a **Lineage** tab; the process log and webhook notifications include contract results and anomalies.
- **Data observability in the Review Agent**: sensitive data (card numbers, Aadhaar, PAN, SSN, IBAN, passwords and keys, checked with their checksums so ordinary numbers are not flagged) sends a file to Human Review with one-click **mask** and **pseudonymize** fixes; emails, phone numbers and IP addresses are noted. Each upload is compared with the previous upload of the same file: renamed (with a one-click rename back), removed and retyped columns, and far fewer rows than last time.
- Run details show **What arrived**: every sensitive-data, schema and volume finding of the run.
- **Human Review**: a new **Review Agent** checks every finished, failed or interrupted run and hands it to a person when the AI should not decide alone. Each problem says what happened, why it matters for the data (for example how filling missing values shifts averages or biases results toward some groups) and what to do. Checks: crashed or empty files, nothing loaded, rejected rows, heavily filled columns, missing values concentrated in one group (bias risk), filling that moves a column's average or shrinks its spread, a placeholder like "Unknown" taking over a column, text in numeric columns, unreadable dates, extreme or negative values, and a high share of duplicates.
- A **Human Review** page (sidebar, `G` then `R`) lists flagged files as "Not processed" or "Needs decision", with filters by status and problem type, re-run, and resolve / accept-as-is with a note. The dashboard shows the most urgent items, the sidebar shows the open count, and History and Run details link to them.
- The process log of a flagged run ends with a **HUMAN REVIEW REQUIRED** section listing every problem; run notifications mention open reviews.
- API: `GET /review`, `GET /review/{batch_id}`, `POST /review/{batch_id}` (`resolve`, `dismiss`, `reopen`).
- **Fix data** editor in Human Review: show the rows behind each problem, apply the Review Agent's suggested fixes in one click, edit cells and delete rows by hand, restore the original upload, then save and re-run. Edits are recorded with who made them and listed in the next process log (`GET/POST /review/{batch_id}/data`, `POST /review/{batch_id}/data/revert`).

### 🔧 Changed
- **Faster runs, same results**: the agents only wait for a model answer they need. The intake recommendations are asked for at the start and collected for the reports; the storage format is decided while the rows load; the executive summary is asked for as soon as the rows are loaded; the Transformation Agent's unused narration call is gone (3 model calls per run instead of 4). With a model taking 3 s per answer, a small file runs in about 4 s instead of 13 s.
- Identical model questions are answered once (in flight) and reused for a day (`LLM_CACHE`); an overloaded model is skipped for 90 s instead of 20 s.
- Files are parsed once per run (`READ_CACHE_ENTRIES`) and dates once per distinct value (about 6x faster on date columns).
- Only runs with a critical or high problem go to Human Review; medium problems are written to the process log as notes.
- The **Human Review** page shows only the crucial files, each with its critical and high problems and two actions: **Fix data** and **Process file**. Status tabs, counters, filters, the resolve / accept dialog and the log and data buttons are gone.
- **Fix data** offers only the Review Agent's recommended fixes on a read-only view of the rows; hand edits, row deletion and the column tools were removed from the page.
- **Process file** runs the fixed file as the reviewer's approval: the file leaves Human Review when the run finishes unless it cannot be processed (`reviewed` flag on `POST /pipeline/start`, `approved_by` on review items).

---

## [2.6.0] - 2026-09-27

### 🚀 Added
- **Run details**: every run opens a dialog with its summary, quality before and after, missing values per column, every change the cleaner made, rejected rows with their reasons (all rows downloadable as CSV), root causes, insights and recommendations. Open it from a run's name or the info button on the dashboard and in History (`GET /history/{batch_id}/details`, `/rejected.csv`).
- **Schedules**: a public dataset URL downloaded and run through the full pipeline every 15 minutes to every week, by the server itself. Pause, resume, run now and delete from the new Schedules page (`/schedules`).
- **Run notifications**: a webhook called when a run finishes, for every run or failures only, with a test button (Settings > Notifications). Works with Slack, Teams workflows, Discord and Mattermost.
- **Dark mode**: follows the system by default, toggled from the top bar or Preferences, with dark variants of every accent colour.
- **Keyboard shortcuts**: `?` lists them; `G` then `D`/`P`/`H`/`S` navigates, `N` starts a run, `T` switches theme.

### ⚡ Performance
- Responses are gzip-compressed (the main script shrinks from 131 KB to 30 KB).
- Indexes on the batch and owner columns every page filters by, created on existing databases at startup.
- History reads each run's state file only when it changed.
- The pipeline animation stops while the Pipeline page is not shown.

### 🐛 Fixed
- The Pipeline page was rendered underneath every other page once a run had been opened.
- Runs interrupted by a server restart stayed "Running" forever and could not be deleted; they are now marked failed at startup and every 30 seconds (without counting the downtime as runtime).
- URL downloads and RAG imports validate every redirect, so a public URL cannot redirect the server to an internal address.
- The phone layout: the sidebar collapses to an icon rail instead of covering the page.
- The AI assistant button no longer shows on the sign-in screen; the sign-in button is readable in dark mode.
- History rows no longer overflow (report and cleaned-data downloads moved into Run details).

### 🧹 Removed
- The "Glassmorphism intensity" preference (it had no visible effect); accent names now match their colours.
- A write to the removed `validation_logs` table on pipeline crashes.

## [2.5.0] - 2026-09-26

### 🚀 Added
- **Dataset preview & column profile**: open any run's cleaned (or raw) data in a dialog with row samples and per-column type, null %, distinct count and range / most common value (`GET /history/{batch_id}/preview`).
- **Compare runs**: pick two runs and see rows, quality, rejections and runtime side by side with deltas, plus columns only in one of them (`GET /history/compare`).
- **Delete a run** from the dashboard or History; logs, reports, state and staging rows go with it, while files still used by another run of the same file are kept (`DELETE /history/{batch_id}`).
- **Export history** as CSV (`GET /history/export`).
- **Daily activity chart**: the dashboard chart switches between the last runs and a 14 / 30 day view of succeeded and failed runs with average quality (`GET /dashboard/trends`).
- **System status** panel with *Check now*: database and latency, active AI engine, API version and uptime, workspace size (`GET /dashboard/system`).
- The new actions are also in the command palette (`Ctrl+K`).

### 🎨 Changed
- Sign-in panel describes the real product with a small animated pipeline instead of placeholder copy and stock avatars.
- Subtle motion: staggered page entrance, button press feedback, a soft ring when a pipeline stage completes (replaces the confetti burst). All respect *reduce motion*.

### 🧹 Removed
- Mock social sign-in (fake Google/GitHub/Facebook accounts) and its `/auth/social-login` endpoint.
- Unused `TransformationLog` / `ValidationLog` models, `PipelineStatusResponse` schema, TXT report generator, duplicate HTML-escape helper and dead canvas effects; dashboard queries share one helper and no longer query per row.

## [2.4.0] - 2026-09-25

### 🚀 Added
- **Multitasking / Task Center**: pick or drop many files (or paste several URLs, one per line) and each becomes its own task. Tasks run in parallel up to a configurable limit (Preferences > Parallel Pipeline Runs, default 3); the rest wait in a queue and start as slots free up.
- Task strip on the Pipeline page to switch which running or finished task the monitor, inspector and console show; other tasks keep running in the background.
- Task Center in the topbar and sidebar (running / queued / finished, progress per stage, cancel queued, retry failed, clear finished), a **Task Queue** panel and **Running Now** KPI on the dashboard, and the running count in the browser tab title.
- Running tasks are picked up again after a page reload; runs started from History or opened while running are tracked too.
- History: select several runs and **Re-run selected** in one go.
- **Command palette** (`Ctrl+K`): jump to pages, actions, tasks and recent runs.
- Optional **desktop notifications** when a background task finishes while the tab is hidden.
- Dashboard greeting with quick actions; KPI count-up; accent-aware chart with failed runs marked.

### 🐛 Fixed / Changed
- Real-time streaming no longer pauses because an unrelated run is in progress; it only waits for its own previous cycle.
- Toasts are dismissible, capped at four, and render file names as plain text.
- Dark-theme leftovers on the light UI (chat suggestions, RAG link input, Power BI inspector card, SQL preview) now use the theme tokens; inspector data previews are HTML-escaped.

## [2.3.0] - 2026-09-24

### 🚀 Added
- Dedicated **History**, **Reports**, **Logs**, **Storage** and **Power BI** pages (previously History/Reports/Storage all opened one drawer whose tables never loaded). History shows every upload with status, rows loaded/rejected, quality and runtime, with log, report, cleaned-file and re-run actions; Logs shows the full process log of any run (live while running) with copy/download.
- `/api/v1/history` and `/api/v1/history/{batch_id}/log` endpoints.
- Server-side **API keys** (hashed, per user, usable via `X-API-Key`, with real usage counts), **profile** and **password change** endpoints; Settings now uses them instead of browser-only fake data.
- **Power BI export**: refresh writes the user's star schema (facts + dimensions) as CSV files for Power BI Desktop; the Power BI stage of every pipeline run performs this export.
- **URL ingestion** tab and a **live URL feed** source for real-time streaming (polled on an interval); the synthetic generators remain, labelled as simulators.
- Header notifications for finished runs; working "Remember me", console log level, audio alert and glass-intensity preferences.

### 🐛 Fixed / Changed
- Reports no longer contain invented insights: dataset insights, root cause analysis and recommendations are computed from the cleaned data and the actual rejection reasons; the LLM only narrates those facts.
- Kaggle links no longer silently return a generated sample dataset.
- Pipeline monitor could freeze on "processing" at the end of a run; raw-file links used a wrong account folder; selecting a batch overwrote the dashboard's global totals.
- Duplicate `recent-runs-table` id and wrong explorer table id that left tables empty; login form no longer pre-fills credentials.

---

## [2.2.0] - 2026-09-23

### 🔐 Security
- **Real authentication**: login issues signed, expiring session tokens; all API routes except auth/health require one. The caller's identity comes from the token, so the spoofable `X-User-Email` header no longer grants access to other accounts.
- Passwords are stored as salted PBKDF2 hashes (legacy plaintext rows are upgraded on next login).
- Password reset codes expire after 15 minutes and lock after 5 wrong attempts; demo codes and demo social login are disabled when `ENV=production`. Social login can no longer take over a password account.
- Removed arbitrary file read: `/dashboard/download` served any workspace file (including the SQLite database with passwords and `.env`); `/pipeline/start` and the SnapLogic agent endpoints accepted any server path. All file access is now confined to the caller's workspace.
- Upload filenames are sanitized (`../` path traversal wrote outside the upload folder); executable/pickle uploads are blocked and `.pkl` reading removed (unpickling uploads allowed code execution); uploads are size-limited.
- URL ingestion (`/upload/url`, `/rag/upload/url`) rejects private/loopback addresses (SSRF).
- Chat maintenance commands: questions such as "how do I clear data?" no longer wipe the platform; workspace reset / log clearing are administrator-only, and "clear cleaned data" only clears the caller's own folder.
- Replaced `eval` in the chat calculator with a bounded AST evaluator (`9**9**9**9` could hang the server).
- Chat answers are HTML-escaped in the UI (scraped RAG content could inject script).
- Reports are no longer copied into the shared `reports/` folder, and report listings no longer fall back to other users' data.

### 🐛 Fixed
- Storage load: files missing optional columns (e.g. customers without `email`) and the real-time *transactions* / *e-commerce orders* streams had **every row rejected** due to SQL bind errors; one bad value (e.g. `quantity=abc`) rolled back the whole batch. Rows are now validated individually and rejected with a reason.
- Transaction logs containing `customer_id` were misclassified as customer master data and overwrote customers with fabricated `_dup_` IDs.
- Date standardization no longer destroys columns whose names merely contain "date"/"time" (e.g. `runtime_sec`) or values that do not parse.
- Transformation crashed when `total_price` had nulls but `unit_price`/`quantity` columns were absent.
- Row counts, rows loaded and quality scores are measured from the data instead of being taken from LLM output.
- Empty / header-only files reported `Success`; they now fail at intake with a clear message. Runs with zero loaded rows report `Failed`.
- Dashboard: recent runs, active pipelines, average runtime and telemetry were always empty (tuple `IN` binding + SQLite datetime handling), availability counted a non-existent `Completed` status, and generic datasets were missing from row totals.
- Unknown pipeline IDs reported `Running` forever (now 404); runs longer than 60s were marked `Failed` when another run started; concurrent status polling could read a half-written state file.
- `raw_uploads.status` now moves through `Processing` → `Processed`/`Failed`.
- Report download fell back to *any* report whose name contained `_report`; report history crashed on reports with a missing format path.
- Power BI status reported a hard-coded MySQL connection; DAX success-rate measure used a status value that never occurs.
- Chat: latest-batch lookup used MySQL-only `CONCAT`; log-question answers used the wrong intent; download links with spaces were broken.
- `cleanup_all.py` deleted all user accounts and depended on the working directory.
- `verify_pipeline.py` dropped the real database and emptied real data folders; it now runs fully isolated.

### ⚙️ Changed
- Added `.env.example`, `.dockerignore` (the image previously bundled `.env`, the virtualenv and the database), persistent `Accounts/` volume and `.env` loading in Docker Compose.
- CI runs `pytest` against an isolated database with the offline LLM; added `tests/test_platform_regressions.py` (auth, isolation, file safety, full pipeline).

---

## [2.1.0] - 2026-09-22

### 🚀 Added
- **Gemini 3.6 Flash LLM Integration**:
  - Upgraded Google GenAI client to use `gemini-3.6-flash` as primary LLM engine with fallback circuit breakers.
  - Added structured text and dictionary response extraction helpers for LangChain GenAI 4.2+.
- **Extended API Telemetry & Endpoints**:
  - Added `/api/v1/dashboard/metrics` providing pipeline throughput, uptime availability %, and node execution state.
  - Added `/api/v1/powerbi/measures` providing pre-configured DAX business formulas (Total Revenue, AOV, Success Rate, Units Sold).
  - Added `/api/v1/rag/search` providing token-scored keyword search and relevance ranking across uploaded knowledge base documents.
- **Enhanced Data Ingestion & Sanitization**:
  - Delimiter detection resilience and header whitespace normalization in `IntakeAgent`.
  - Advanced semantic type inference for Currency ($ / € / £ / ¥) and IP addresses.
  - Chat prompt injection defense filters and NLP fallback handling for data engineering queries.
- **Automated Regression Testing**:
  - Added unit test coverage for extended dashboard telemetry, PowerBI measures, and RAG search in `tests/test_extended_endpoints.py`.

### 🛡️ Security & Performance
- Suppressed legacy pandas datetime format inference warnings in semantic type detection.
- Configured client retry policies and 60-second circuit breaker recovery for LLM service endpoints.
- Auto-provisioning logic for relational parent stubs in SQLite and MySQL storage engines.

---

## [2.0.0] - 2026-09-17


### 🚀 Added
- **Real-Time Streaming Ingestion Engine**:
  - Synthetic streaming generators for Financial & Payment Transactions, Industrial IoT Telemetry, and Global E-Commerce Orders.
  - Interactive stream mode switcher and batch size selectors (15, 30, 60, 100 rows/cycle) in frontend UI.
  - Telemetry streaming endpoints `/api/v1/upload/realtime` and `/api/v1/upload/realtime/presets`.
- **Advanced Semantic Type Inference Engine**:
  - Auto-detection for Email, Phone, IP Address, UUID, Currency, Datetime, and Categorical types.
  - Statistical Z-score and IQR anomaly and outlier detection (`backend/utils/type_inference.py`).
- **Autonomous Data Cleansing & Imputation**:
  - Deterministic whitespace trimming, casing normalization, mode/median statistical imputation, and Winsorization (`backend/utils/cleansing_engine.py`).
- **Dynamic SQL Schema & DDL Generator**:
  - Dynamic MySQL and SQLite DDL generation with primary key candidates and metadata column tracking (`backend/database/schema_generator.py`).
- **Power BI Semantic Modeling & DAX Generator**:
  - Star/Snowflake schema data modeling contracts and automated DAX business measures (`backend/utils/powerbi_dax.py`).
- **Multi-Format Root Cause Analysis Exporters**:
  - Formatted Markdown and structured JSON executive audit reports (`backend/utils/rca_generator.py`).
- **Automated CI/CD & Testing**:
  - GitHub Actions CI matrix workflow (`.github/workflows/ci.yml`).
  - Unit and integration test suites for Authentication, Multi-Agent Pipeline E2E, and Cleansing Engines (`tests/`).
- **Developer & Operations Documentation**:
  - Developer Setup & Custom Agent Extension Guide (`docs/DEVELOPER_GUIDE.md`).
  - Production Operations & Disaster Recovery Runbook (`docs/RUNBOOK.md`).

### 🛡️ Security & Reliability
- Added prompt injection sanitization and control token filtering for AI Assistant Chatbot.
- Enhanced database connection pool health diagnostics and SQLite WAL mode concurrency tuning.
- Stateful LangGraph circuit breaker and SLA threshold tracking.

### 🎨 Frontend UI / UX
- Custom Glassmorphism Design System with dynamic theme accent glows (Cyan, Emerald, Violet).
- HTML5 Canvas particle flow engine and real-time SVG Bezier connectors between pipeline stages.
- Component Stage Inspector modal with before/after dataframe comparisons and transformation audit logs.
