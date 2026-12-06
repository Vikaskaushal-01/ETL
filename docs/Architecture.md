# System Architecture Documentation

This document describes the software design, agent state machine, and integration patterns implemented in the **Intelligent Autonomous Agentic AI ETL Platform**.

---

## 1. Clean Architectural Layering
The application follows **Clean Architecture** principles to isolate the core domain logic, agents, and storage boundaries:

- **Entity / State Layer (`agents_graph/state.py`)**: Defines `PipelineState` storing schemas, audit history, quality scores, circuit breaker flags, and output formats.
- **Cognitive Agent Layer (`agents/`)**: 4 specialized autonomous agents:
  1. **Data Intake Agent**: Auto-detects delimiters, infers semantic types, and assesses baseline data quality.
  2. **Data Transformation Agent**: Deduplicates, normalizes casing/dates, imputes missing values, and caps statistical outliers.
  3. **Storage & Validation Agent**: Selects target format (`SQL`, `CSV`, `Word`), provisions schemas, and stages records into MySQL/SQLite.
  4. **Intelligence & Report Agent**: Generates executive RCA reports in PDF, Microsoft Word (.docx), Markdown, and JSON.
- **Interface Adapters (`backend/api/`)**: FastAPI domain routers handling batch file ingestion, real-time ingestion (live URL feeds or the built-in simulator), chat with RAG, and Power BI data sync.
- **Frameworks & Storage Drivers (`backend/database/`)**: SQLAlchemy ORM with automatic fallback to SQLite WAL mode when MySQL is disconnected.

---

## 2. Multi-Agent Orchestration & Data Flow Diagram

```mermaid
graph TD
    subgraph Ingestion["📥 Intake & Streaming Layer"]
        Upload[Batch Upload / Drag-and-Drop]
        Stream[Real-Time Stream Generators]
    end

    subgraph LangGraph["🤖 Stateful Multi-Agent Execution Graph"]
        Agent1[1. Data Intake Agent<br><i>Schema & Quality Profiling</i>]
        Agent2[2. Data Transformation Agent<br><i>Cleaning & Imputation</i>]
        MLR[ML Repair Node<br><i>Trained scikit-learn model, logged & undoable fixes</i>]
        Agent3[3. Storage & Validation Agent<br><i>Constraint Check & SQL Staging</i>]
        Agent4[4. Intelligence & Report Agent<br><i>Executive RCA Generation</i>]
        PBI_Node[5. Power BI Gateway Node<br><i>Star Schema Sync</i>]
    end

    subgraph Storage["💾 Persistence & Analytics Layer"]
        DB[(MySQL Production DB / SQLite)]
        Reports[Executive Reports: PDF, DOCX, MD, JSON]
        PBI[Power BI Dashboards & Semantic Models]
    end

    Upload --> Agent1
    Stream --> Agent1
    Agent1 --> Agent2
    Agent2 --> MLR
    MLR --> Agent3
    Agent3 --> Agent4
    Agent4 --> PBI_Node

    Agent3 --> DB
    Agent4 --> Reports
    PBI_Node --> PBI
```

---

### ML Data Repair

The `ml_repair` node sits between transformation and storage. It loads the dataset's trained `DataRepairModel` from `models/<user>/<dataset_type>/` (training it on the file's clean rows on the first run), repairs formats, typos, missing and impossible values, shifted columns and keys, applies data contracts to the repaired data and writes the cleaned file again. Each change is recorded in the `repair_log` table with its original value and confidence, so it can be undone through `POST /api/v1/repairs/{batch_id}/undo`. The Storage Agent repairs a row once more before rejecting it, and rejects only completely empty rows. Low-confidence repairs (< 0.7) send the run to Human Review. The scheduler retrains models in a background thread when enough new clean data arrived or observability detected drift. See [ml_repair_model.md](ml_repair_model.md).

---

## 3. Real-Time Streaming Telemetry Presets

Control AI ETL supports high-throughput continuous streaming generators alongside traditional batch uploads:
1. **Financial & Payments (`transactions`)**: Ingests transactions with customer IDs, merchant details, category tags, amounts, and settlement statuses.
2. **Industrial IoT Telemetry (`iot_sensors`)**: Ingests high-frequency sensor readings (vibration, pressure, temperature, power draw).
3. **Global E-Commerce Logistics (`ecommerce_orders`)**: Ingests SKU item orders, shipping regions, and authorization flags.

---

## 4. Microservice Containers Specification

| Container Name | Base Image / Port | Role & Responsibility |
| :--- | :--- | :--- |
| **`etl_backend`** | Python 3.11 / `:8000` | FastAPI application, LangGraph state machine, REST APIs |
| **`etl_mysql`** | MySQL 8.0 / `:3306` | Production relational database (`agentic_ai_etl`) & staging schema |
| **`etl_ollama`** | Ollama / `:11434` | Air-gapped offline local LLM runner |
