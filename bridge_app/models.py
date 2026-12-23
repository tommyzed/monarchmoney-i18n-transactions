from sqlalchemy import Column, Integer, String, LargeBinary, DateTime, JSON, Boolean, Float, inspect, text as sql_text
from sqlalchemy.sql import func
from .database import Base

class Credentials(Base):
    __tablename__ = "credentials"
    id = Column(Integer, primary_key=True, index=True)
    email = Column(String, unique=True, index=True)
    encrypted_payload = Column(LargeBinary, nullable=False)
    monarch_cookies = Column(JSON, nullable=True)           # New: cookie jar dict for cookie-based auth
    last_update_date = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

class Transaction(Base):
    __tablename__ = "transactions"
    id = Column(Integer, primary_key=True, index=True)
    image_hash = Column(String, unique=True, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    parsed_data = Column(JSON, nullable=True)

class MerchantMapping(Base):
    __tablename__ = "merchant_mappings"
    receipt_merchant_name = Column(String, unique=True, index=True, primary_key=True)
    monarch_merchant_name = Column(String)
    category_name = Column(String)

class Category(Base):
    __tablename__ = "categories"
    category_name = Column(String, primary_key=True, index=True)
    monarch_category_id = Column(String, nullable=True) # New column
    category_emoji = Column(String)
    is_hidden = Column(Boolean, default=False)

class FireSettings(Base):
    __tablename__ = "fire_settings"
    id = Column(Integer, primary_key=True, default=1)
    current_age = Column(Integer, default=30)
    retirement_age = Column(Integer, default=55)
    annual_contribution = Column(Integer, default=50000)
    annual_retirement_spending = Column(Integer, default=40000)
    risk_tolerance = Column(String, default="moderate")  # "lean", "moderate", "fat"
    inflation_rate = Column(Float, default=0.03)
    final_age = Column(Integer, default=85)
    social_security_enabled = Column(Boolean, default=False)
    social_security_pia = Column(Integer, default=0)
    social_security_fra = Column(Integer, default=67)
    social_security_birth_month = Column(Integer, default=1)
    social_security_birth_year = Column(Integer, default=1980)
    social_security_withdrawal_month = Column(Integer, default=1)
    social_security_withdrawal_year = Column(Integer, default=2047)
    effective_tax_rate = Column(Float, default=0.0)
    pre_medicare_healthcare = Column(Integer, default=0)
    post_75_spend_change = Column(Float, default=0.0)
    ss_stop_work_adjust = Column(Boolean, default=False)
    tax_regime = Column(String, default="us_federal")
    barista_annual_income = Column(Integer, default=0)
    barista_until_age = Column(Integer, default=65)
    withdrawal_strategy = Column(String, default="fixed")
    guardrail_cut_pct = Column(Float, default=0.15)
    return_model = Column(String, default="normal")
    glidepath_enabled = Column(Boolean, default=False)
    custom_return = Column(Float, default=0.07)
    custom_volatility = Column(Float, default=0.14)
    cashflow_events = Column(JSON, default=list)
    ss_spouse_enabled = Column(Boolean, default=False)
    ss_spouse_pia = Column(Integer, default=0)
    ss_spouse_fra = Column(Integer, default=67)
    ss_spouse_birth_month = Column(Integer, default=1)
    ss_spouse_birth_year = Column(Integer, default=1981)
    ss_spouse_withdrawal_month = Column(Integer, default=1)
    ss_spouse_withdrawal_year = Column(Integer, default=2048)
    ss_spouse_stop_work_adjust = Column(Boolean, default=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

class Log(Base):
    __tablename__ = "logs"
    id = Column(Integer, primary_key=True, index=True)
    merchant = Column(String, nullable=False)
    amount = Column(Float, nullable=False)
    currency = Column(String, nullable=False)
    date = Column(String, nullable=False)
    original_amount = Column(Float, nullable=True)
    original_currency = Column(String, nullable=True)
    is_cash = Column(Boolean, default=False)
    monarch_tx_id = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

class FailedTransaction(Base):
    __tablename__ = "failed_transactions"
    id = Column(Integer, primary_key=True, index=True)
    source_type = Column(String, default="receipt")  # "receipt" or "manual"
    image_hash = Column(String, nullable=True, index=True)
    raw_content = Column(LargeBinary, nullable=True)  # Image bytes for OCR retries
    user_currency = Column(String, nullable=True)
    parsed_data = Column(JSON, nullable=True)        # Extracted or edited transaction fields
    manual_data = Column(JSON, nullable=True)        # Manual form data
    error_message = Column(String, nullable=False)
    retry_count = Column(Integer, default=0)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

class Merchant(Base):
    __tablename__ = "merchants"
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, unique=True, index=True, nullable=False)
    is_starred = Column(Boolean, default=False, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class SpendingReport(Base):
    __tablename__ = "spending_reports"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, index=True, nullable=True)
    year = Column(Integer, index=True, nullable=False)
    start_date = Column(String, nullable=False)
    end_date = Column(String, nullable=False)
    include_hidden = Column(Boolean, default=False, nullable=False)
    summary = Column(JSON, nullable=True)
    category_groups = Column(JSON, nullable=True)
    categories = Column(JSON, nullable=True)
    category_to_group = Column(JSON, nullable=True)
    monthly_spending = Column(JSON, nullable=True)
    monthly_category_groups = Column(JSON, nullable=True)
    monthly_categories = Column(JSON, nullable=True)
    sync_status = Column(String, default="ready", nullable=False)  # "ready", "syncing", "error"
    error_message = Column(String, nullable=True)
    last_synced_at = Column(DateTime(timezone=True), nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class NetWorthReport(Base):
    __tablename__ = "net_worth_reports"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, index=True, nullable=True)
    start_date = Column(String, nullable=False, default="2024-01-01")
    latest_date = Column(String, nullable=True)
    summary = Column(JSON, nullable=True)
    history = Column(JSON, nullable=True)
    sync_status = Column(String, default="ready", nullable=False)  # "ready", "syncing", "error"
    error_message = Column(String, nullable=True)
    last_synced_at = Column(DateTime(timezone=True), nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class InvestmentAccountsReport(Base):
    __tablename__ = "investment_accounts_reports"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, index=True, nullable=True)
    start_date = Column(String, nullable=False, default="2024-01-01")
    latest_date = Column(String, nullable=True)
    summary = Column(JSON, nullable=True)
    accounts = Column(JSON, nullable=True)
    benchmark = Column(JSON, nullable=True)
    sync_status = Column(String, default="ready", nullable=False)  # "ready", "syncing", "error"
    error_message = Column(String, nullable=True)
    last_synced_at = Column(DateTime(timezone=True), nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


def ensure_report_sync_columns(sync_conn):
    """Ensure last_synced_at exists on report tables and backfill only successful rows."""
    inspector = inspect(sync_conn)
    table_names = set(inspector.get_table_names())
    col_type = "TIMESTAMP WITH TIME ZONE" if sync_conn.dialect.name == "postgresql" else "DATETIME"
    for table_name in ("spending_reports", "net_worth_reports", "investment_accounts_reports"):
        if table_name not in table_names:
            continue
        existing = {col["name"] for col in inspector.get_columns(table_name)}
        if "last_synced_at" not in existing:
            sync_conn.execute(
                sql_text(f"ALTER TABLE {table_name} ADD COLUMN last_synced_at {col_type}")
            )
            sync_conn.execute(
                sql_text(
                    f"UPDATE {table_name} "
                    f"SET last_synced_at = updated_at "
                    f"WHERE last_synced_at IS NULL "
                    f"AND sync_status = 'ready' "
                    f"AND summary IS NOT NULL"
                )
            )





