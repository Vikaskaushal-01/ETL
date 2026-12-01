from sqlalchemy import Column, Integer, String, Text, DateTime, Float, ForeignKey, Boolean, UniqueConstraint
from sqlalchemy.sql import func
from backend.database.mysql import Base

class RawUpload(Base):
    __tablename__ = 'raw_uploads'

    id = Column(Integer, primary_key=True, autoincrement=True)
    filename = Column(String(255), nullable=False)
    batch_id = Column(String(100), nullable=True, index=True)
    source = Column(String(100))
    file_type = Column(String(50))
    upload_time = Column(DateTime, server_default=func.now())
    uploaded_by = Column(String(100), index=True)
    status = Column(String(50), default='Pending')

class StagingDataset(Base):
    __tablename__ = 'staging_dataset'

    id = Column(Integer, primary_key=True, autoincrement=True)
    batch_id = Column(String(100), nullable=False, index=True)
    row_number = Column(Integer)
    data_json = Column(Text)
    validation_status = Column(String(50))
    is_repaired = Column(Boolean, nullable=True)  # a value of the row was repaired by the ML repair model
    repair_confidence = Column(Float, nullable=True)  # lowest confidence of the row's repairs (0..1)
    created_at = Column(DateTime, server_default=func.now())

class ProductionDataset(Base):
    __tablename__ = 'production_dataset'

    id = Column(Integer, primary_key=True, autoincrement=True)
    business_columns = Column(Text)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())
    batch_id = Column(String(100), nullable=True, index=True)
    source_row = Column(Integer, nullable=True)  # row of the batch it came from (row_number is reserved in MySQL 8)
    is_repaired = Column(Boolean, nullable=True)  # a value of the row was repaired by the ML repair model
    repair_confidence = Column(Float, nullable=True)  # lowest confidence of the row's repairs (0..1)

# Tabular Business Models: Customers
class Customer(Base):
    __tablename__ = 'customers'

    customer_id = Column(String(100), primary_key=True)
    customer_name = Column(String(255), nullable=False)
    email = Column(String(255))
    phone = Column(String(50))
    region = Column(String(100))
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())
    uploaded_by = Column(String(100))
    is_repaired = Column(Boolean, nullable=True)  # a value of the row was repaired by the ML repair model
    repair_confidence = Column(Float, nullable=True)  # lowest confidence of the row's repairs (0..1)

class StagingCustomer(Base):
    __tablename__ = 'staging_customers'

    # Using auto-increment or composite for staging
    id = Column(Integer, primary_key=True, autoincrement=True)
    customer_id = Column(String(100))
    customer_name = Column(String(255))
    email = Column(String(255))
    phone = Column(String(50))
    region = Column(String(100))
    batch_id = Column(String(100), index=True)
    row_number = Column(Integer)
    validation_status = Column(String(50))
    is_repaired = Column(Boolean, nullable=True)  # a value of the row was repaired by the ML repair model
    repair_confidence = Column(Float, nullable=True)  # lowest confidence of the row's repairs (0..1)

# Tabular Business Models: Orders
class Order(Base):
    __tablename__ = 'orders'

    order_id = Column(String(100), primary_key=True)
    customer_id = Column(String(100), ForeignKey('customers.customer_id'))
    order_date = Column(DateTime)
    status = Column(String(50))
    total_amount = Column(Float)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())
    uploaded_by = Column(String(100))
    is_repaired = Column(Boolean, nullable=True)  # a value of the row was repaired by the ML repair model
    repair_confidence = Column(Float, nullable=True)  # lowest confidence of the row's repairs (0..1)

class StagingOrder(Base):
    __tablename__ = 'staging_orders'

    id = Column(Integer, primary_key=True, autoincrement=True)
    order_id = Column(String(100))
    customer_id = Column(String(100))
    order_date = Column(String(100))
    status = Column(String(50))
    total_amount = Column(String(100))
    batch_id = Column(String(100), index=True)
    row_number = Column(Integer)
    validation_status = Column(String(50))
    is_repaired = Column(Boolean, nullable=True)  # a value of the row was repaired by the ML repair model
    repair_confidence = Column(Float, nullable=True)  # lowest confidence of the row's repairs (0..1)

# Tabular Business Models: Sales
class Sale(Base):
    __tablename__ = 'sales'

    sale_id = Column(String(100), primary_key=True)
    order_id = Column(String(100), ForeignKey('orders.order_id'))
    product_id = Column(String(100))
    quantity = Column(Integer)
    unit_price = Column(Float)
    total_price = Column(Float)
    sale_date = Column(DateTime)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())
    uploaded_by = Column(String(100))
    is_repaired = Column(Boolean, nullable=True)  # a value of the row was repaired by the ML repair model
    repair_confidence = Column(Float, nullable=True)  # lowest confidence of the row's repairs (0..1)

class StagingSale(Base):
    __tablename__ = 'staging_sales'

    id = Column(Integer, primary_key=True, autoincrement=True)
    sale_id = Column(String(100))
    order_id = Column(String(100))
    product_id = Column(String(100))
    quantity = Column(String(100))
    unit_price = Column(String(100))
    total_price = Column(String(100))
    sale_date = Column(String(100))
    batch_id = Column(String(100), index=True)
    row_number = Column(Integer)
    validation_status = Column(String(50))
    is_repaired = Column(Boolean, nullable=True)  # a value of the row was repaired by the ML repair model
    repair_confidence = Column(Float, nullable=True)  # lowest confidence of the row's repairs (0..1)

# Per-batch staging tables: every row of a batch with its validation outcome
STAGING_TABLES = [StagingCustomer.__tablename__, StagingOrder.__tablename__, StagingSale.__tablename__, StagingDataset.__tablename__]

# Logs & Meta Info
class PipelineLog(Base):
    __tablename__ = 'pipeline_logs'

    pipeline_id = Column(String(100), primary_key=True)
    start_time = Column(DateTime, nullable=True)
    end_time = Column(DateTime, nullable=True)
    execution_time = Column(Float)
    status = Column(String(50))

class AgentLog(Base):
    __tablename__ = 'agent_logs'

    id = Column(Integer, primary_key=True, autoincrement=True)
    batch_id = Column(String(100), index=True)
    agent_name = Column(String(100))
    task = Column(Text)
    reasoning = Column(Text)
    confidence = Column(Float)
    execution_time = Column(Float)
    timestamp = Column(DateTime, server_default=func.now())

class QualityReport(Base):
    __tablename__ = 'quality_reports'

    id = Column(Integer, primary_key=True, autoincrement=True)
    batch_id = Column(String(100), nullable=False, index=True)
    missing_values = Column(Integer)
    duplicate_count = Column(Integer)
    quality_score = Column(Float)
    schema_match = Column(Boolean)

class RootCauseReport(Base):
    __tablename__ = 'root_cause_reports'

    id = Column(Integer, primary_key=True, autoincrement=True)
    batch_id = Column(String(100), nullable=False, index=True)
    issue = Column(Text)
    root_cause = Column(Text)
    business_impact = Column(Text)
    technical_impact = Column(Text)
    recommendation = Column(Text)
    confidence = Column(Float)

class GeneratedReport(Base):
    __tablename__ = 'generated_reports'

    id = Column(Integer, primary_key=True, autoincrement=True)
    batch_id = Column(String(100), nullable=False, index=True)
    pdf_path = Column(String(500))
    docx_path = Column(String(500), nullable=True)
    txt_path = Column(String(500), nullable=True)
    json_path = Column(String(500))
    markdown_path = Column(String(500))
    created_at = Column(DateTime, server_default=func.now())

class User(Base):
    __tablename__ = 'users'

    id = Column(Integer, primary_key=True, autoincrement=True)
    email = Column(String(255), unique=True, nullable=False)
    password = Column(String(255), nullable=False)
    reset_code = Column(String(50), nullable=True)
    display_name = Column(String(255), nullable=True)
    date_of_birth = Column(String(20), nullable=True)
    webhook_url = Column(String(1000), nullable=True)  # called when a run finishes (Slack/Teams/Discord compatible)
    notify_on = Column(String(20), nullable=True)  # "all" (default) or "failures"
    created_at = Column(DateTime, server_default=func.now())


class RagDocument(Base):
    __tablename__ = 'rag_documents'

    id = Column(Integer, primary_key=True, autoincrement=True)
    filename = Column(String(255), nullable=False)
    file_type = Column(String(50))
    file_path = Column(String(500))
    content = Column(Text, nullable=True)
    upload_time = Column(DateTime, server_default=func.now())
    uploaded_by = Column(String(100))


class ApiKey(Base):
    """Per-user API keys for programmatic access (X-API-Key header). Only a SHA-256 hash is stored."""
    __tablename__ = 'api_keys'

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_email = Column(String(255), nullable=False, index=True)
    name = Column(String(255), nullable=False)
    environment = Column(String(50), default='Production')
    key_prefix = Column(String(20), nullable=False)
    key_hash = Column(String(64), nullable=False, unique=True)
    created_at = Column(DateTime, server_default=func.now())
    last_used_at = Column(DateTime, nullable=True)
    request_count = Column(Integer, default=0)
    revoked = Column(Boolean, default=False)


class Schedule(Base):
    """A public dataset URL that the server downloads and runs through the pipeline on an interval."""
    __tablename__ = 'schedules'

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_email = Column(String(255), nullable=False, index=True)
    name = Column(String(255), nullable=False)
    source_url = Column(String(2000), nullable=False)
    interval_minutes = Column(Integer, nullable=False)
    enabled = Column(Boolean, default=True)
    created_at = Column(DateTime, server_default=func.now())
    next_run_at = Column(DateTime, nullable=True, index=True)
    last_run_at = Column(DateTime, nullable=True)
    last_batch_id = Column(String(100), nullable=True)
    last_status = Column(String(50), nullable=True)
    last_error = Column(Text, nullable=True)
    run_count = Column(Integer, default=0)
    source_type = Column(String(20), nullable=True)  # "file" (default) or "api" (paginated JSON REST API)
    connector_json = Column(Text, nullable=True)  # REST API options: records_path, pagination, max_pages
    last_attempts = Column(Integer, nullable=True)  # download attempts of the last run (retries with backoff)


class DataContract(Base):
    """Expectations a user's dataset must meet, checked on the cleaned data before it is loaded."""
    __tablename__ = 'data_contracts'

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_email = Column(String(255), nullable=False, index=True)
    name = Column(String(255), nullable=False)
    dataset_pattern = Column(String(255), nullable=False)  # file-name glob, e.g. "sales_*.csv"
    rules_json = Column(Text, nullable=False)
    enabled = Column(Boolean, default=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class ReviewItem(Base):
    """A run the Review Agent handed to a human: the problems it found and what the reviewer decided."""
    __tablename__ = 'review_items'

    id = Column(Integer, primary_key=True, autoincrement=True)
    batch_id = Column(String(100), nullable=False, unique=True, index=True)
    user_email = Column(String(255), index=True)
    filename = Column(String(255))
    status = Column(String(20), nullable=False, default='open', index=True)  # open, resolved, dismissed
    kind = Column(String(30))  # not_processed (a critical problem) or needs_decision
    severity = Column(String(20))  # highest issue severity: critical, high, medium
    issue_count = Column(Integer, default=0)
    issues_json = Column(Text)
    note = Column(Text, nullable=True)
    edits_json = Column(Text, nullable=True)  # changes reviewers made to the file in the data editor
    approved_by = Column(String(255), nullable=True)  # reviewer who sent the file to be processed; its next run closes the item
    resolved_by = Column(String(255), nullable=True)
    resolved_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class RepairLog(Base):
    """
    One value changed by the ML repair model: the original value is kept so every change can be undone.
    method: anomaly, format, fuzzy, imputer, predictor or key; stage: ml_repair (whole file) or storage (row retry).
    """
    __tablename__ = 'repair_log'

    id = Column(Integer, primary_key=True, autoincrement=True)
    batch_id = Column(String(100), nullable=False, index=True)
    user_email = Column(String(255), index=True)
    dataset_type = Column(String(150))
    model_version = Column(Integer)
    stage = Column(String(30), default='ml_repair')
    row_number = Column(Integer, index=True)
    row_key = Column(String(255), nullable=True)
    column_name = Column(String(255))
    original_value = Column(Text, nullable=True)
    repaired_value = Column(Text, nullable=True)
    method = Column(String(30))
    action = Column(Text)
    confidence = Column(Float)
    needs_review = Column(Boolean, default=False)
    undone = Column(Boolean, default=False)
    undone_at = Column(DateTime, nullable=True)
    undone_by = Column(String(255), nullable=True)
    created_at = Column(DateTime, server_default=func.now())


class CdcRow(Base):
    """
    Fingerprint of the latest loaded version of one business row (change data capture). Each run compares its rows
    with these to tell inserted, updated and unchanged rows apart; incremental loads skip the unchanged ones.
    """
    __tablename__ = 'cdc_rows'
    __table_args__ = (UniqueConstraint('owner', 'dataset_key', 'row_key', name='uq_cdc_rows_key'),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    owner = Column(String(255), nullable=False, default='', index=True)  # '' for runs without an owner
    dataset_key = Column(String(255), nullable=False, index=True)  # target table or the file's dataset name
    row_key = Column(String(255), nullable=False)
    row_hash = Column(String(40), nullable=False)
    row_json = Column(Text)  # business values of the stored version, for field-level diffs
    first_batch = Column(String(100))
    last_batch = Column(String(100), index=True)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class CdcWatermark(Base):
    """Highest value of a dataset's change-tracking column (an updated_at or date column) seen in loaded rows."""
    __tablename__ = 'cdc_watermarks'
    __table_args__ = (UniqueConstraint('owner', 'dataset_key', name='uq_cdc_watermark'),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    owner = Column(String(255), nullable=False, default='')
    dataset_key = Column(String(255), nullable=False)
    column_name = Column(String(255))
    value = Column(String(64))
    batch_id = Column(String(100))
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class AuditLog(Base):
    """Who did what: every state-changing API call (uploads, runs, deletes, review fixes, key and contract changes)."""
    __tablename__ = 'audit_log'

    id = Column(Integer, primary_key=True, autoincrement=True)
    created_at = Column(DateTime, server_default=func.now(), index=True)
    actor = Column(String(255), index=True)  # account email, or None for anonymous calls (sign-in, sign-up)
    auth_method = Column(String(20))  # session, api_key, service, anonymous
    action = Column(String(80), index=True)  # e.g. pipeline.start, history.delete, auth.api_key.create
    method = Column(String(10))
    path = Column(String(500))
    resource = Column(String(255), nullable=True)  # batch id, schedule id, ... taken from the path
    status_code = Column(Integer)
    ip = Column(String(64))
    user_agent = Column(String(255))
    duration_ms = Column(Integer)
