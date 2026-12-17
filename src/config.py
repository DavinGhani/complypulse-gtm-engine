"""Configuration and business-rule constants for the ComplyPulse GTM Engine."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT: Path = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

# Model constraint from blueprint
GEMINI_MODEL: str = "gemini-3.5-flash-lite"
GEMINI_API_KEY: str = os.getenv("GEMINI_API_KEY", "")

# HubSpot CRM integration
HUBSPOT_ACCESS_TOKEN: str = os.getenv("HUBSPOT_ACCESS_TOKEN", "")
HUBSPOT_PIPELINE_ID: str = os.getenv("HUBSPOT_PIPELINE_ID", "default")
HUBSPOT_DEAL_STAGE_ID: str = os.getenv("HUBSPOT_DEAL_STAGE_ID", "qualifiedtobuy")

# Outbound sandbox SMTP
SMTP_HOST: str = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT: int = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER: str = os.getenv("SMTP_USER", "")
SMTP_APP_PASSWORD: str = os.getenv("SMTP_APP_PASSWORD", "")
ALLOWED_TEST_RECIPIENTS: tuple[str, ...] = tuple(
    email.strip().lower()
    for email in os.getenv("ALLOWED_TEST_RECIPIENTS", "").split(",")
    if email.strip()
)

# Cloud webhook & alerting
WEBHOOK_SECRET: str = os.getenv("WEBHOOK_SECRET", "")
SLACK_OR_DISCORD_WEBHOOK_URL: str = os.getenv("SLACK_OR_DISCORD_WEBHOOK_URL", "")
DRY_RUN: bool = os.getenv("DRY_RUN", "true").strip().lower() in {"1", "true", "yes"}

# Storage paths
SQLITE_DB_PATH: Path = Path(os.getenv("SQLITE_DB_PATH", "data/gtm_warehouse.db"))
if not SQLITE_DB_PATH.is_absolute():
    SQLITE_DB_PATH = PROJECT_ROOT / SQLITE_DB_PATH

SCHEMA_SQL_PATH: Path = PROJECT_ROOT / "sql" / "schema.sql"
RAW_CSV_PATH: Path = PROJECT_ROOT / "data" / "raw" / "clay_export_sample.csv"

# Anti-merge free/personal email domains blocklist
FREE_EMAIL_DOMAINS: frozenset[str] = frozenset(
    {
        "gmail.com",
        "yahoo.com",
        "outlook.com",
        "hotmail.com",
        "icloud.com",
        "aol.com",
    }
)

# Allowed enum values
ALLOWED_SIGNAL_TYPES: tuple[str, ...] = (
    "Hiring",
    "Funding_Expansion",
    "Enterprise_Push",
)

ALLOWED_REVIEW_STATUSES: tuple[str, ...] = (
    "pending",
    "approved",
    "rejected",
)

# 13 required CSV headers for Clay export
REQUIRED_CSV_HEADERS: tuple[str, ...] = (
    "clay_row_id",
    "company_name",
    "company_domain",
    "fit_reason",
    "signal_type",
    "signal_date",
    "signal_source_url",
    "why_now",
    "contact_name",
    "job_title",
    "work_email",
    "email_verification_status",
    "review_status",
)

# Signal scoring weights (max 100 = 70 freshness + 30 signal type)
SIGNAL_TYPE_WEIGHTS: dict[str, int] = {
    "Hiring": 30,
    "Enterprise_Push": 25,
    "Funding_Expansion": 20,
}
