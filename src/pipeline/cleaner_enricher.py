"""Data cleaner, enricher, deduplicator, and signal scorer for ComplyPulse GTM Engine."""

from __future__ import annotations

import csv
import hashlib
import sqlite3
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from faker import Faker

from src.config import (
    ALLOWED_REVIEW_STATUSES,
    ALLOWED_SIGNAL_TYPES,
    FREE_EMAIL_DOMAINS,
    RAW_CSV_PATH,
    REQUIRED_CSV_HEADERS,
    SCHEMA_SQL_PATH,
    SIGNAL_TYPE_WEIGHTS,
    SQLITE_DB_PATH,
)


def normalize_domain(raw_domain: str) -> str:
    """Normalize a company domain by stripping scheme, www prefix, and paths."""
    cleaned = (raw_domain or "").strip().lower()
    if not cleaned:
        raise ValueError("company_domain cannot be empty")

    if "://" not in cleaned:
        cleaned = f"http://{cleaned}"

    parsed = urlparse(cleaned)
    host = (parsed.netloc or parsed.path).split("/")[0].split(":")[0].strip(".")
    if host.startswith("www."):
        host = host[4:]

    if not host:
        raise ValueError(f"Could not normalize domain from {raw_domain!r}")
    return host


def extract_email_domain(email: str) -> str:
    """Return the lowercase domain part of an email address, or empty string."""
    cleaned = (email or "").strip().lower()
    if "@" not in cleaned:
        return ""
    return cleaned.rsplit("@", 1)[1]


def is_free_email_domain(email: str) -> bool:
    """Return True if the email belongs to a free/personal webmail provider."""
    return extract_email_domain(email) in FREE_EMAIL_DOMAINS


def calculate_priority_score(
    signal_type: str,
    signal_date_str: str | None,
    reference_date: date | None = None,
) -> int:
    """Calculate a 0-100 priority score from signal freshness and signal type."""
    ref_date = reference_date or date.today()
    freshness_score = 15

    if signal_date_str and signal_date_str.strip():
        try:
            parsed_date = datetime.strptime(signal_date_str.strip(), "%Y-%m-%d").date()
            days_old = max(0, (ref_date - parsed_date).days)
            if days_old <= 14:
                freshness_score = 70
            elif days_old <= 30:
                freshness_score = 55
            elif days_old <= 60:
                freshness_score = 35
            else:
                freshness_score = 15
        except ValueError:
            freshness_score = 15

    type_weight = SIGNAL_TYPE_WEIGHTS.get(signal_type, 15)
    return min(100, max(0, freshness_score + type_weight))


def generate_simulated_b2b_email(company_domain: str, seed_key: str) -> str:
    """Deterministically generate a realistic Indonesian B2B fallback email."""
    digest = hashlib.sha256(f"{company_domain}:{seed_key}".encode("utf-8")).hexdigest()
    seed_int = int(digest[:16], 16)
    fake = Faker("id_ID")
    fake.seed_instance(seed_int)
    local_part = fake.user_name().lower().replace(" ", ".")
    return f"{local_part}@{company_domain}"


def init_db(
    db_path: Path = SQLITE_DB_PATH,
    schema_path: Path = SCHEMA_SQL_PATH,
) -> sqlite3.Connection:
    """Initialize SQLite database from schema.sql if needed and return connection."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    schema_sql = schema_path.read_text(encoding="utf-8")
    conn.executescript(schema_sql)
    return conn


def _deterministic_id(prefix: str, key: str) -> str:
    """Generate a deterministic UUID-based identifier for idempotent upserts."""
    return f"{prefix}_{uuid.uuid5(uuid.NAMESPACE_DNS, key).hex[:16]}"


def _validate_csv_headers(fieldnames: list[str] | None) -> None:
    """Validate that all 13 required CSV headers are present."""
    if not fieldnames:
        raise ValueError("CSV file is empty or missing a header row.")
    missing = [col for col in REQUIRED_CSV_HEADERS if col not in fieldnames]
    if missing:
        raise ValueError(f"CSV is missing required columns: {', '.join(missing)}")


def run_pipeline(
    csv_path: Path = RAW_CSV_PATH,
    db_path: Path = SQLITE_DB_PATH,
    schema_path: Path = SCHEMA_SQL_PATH,
    reference_date: date | None = None,
) -> dict[str, Any]:
    """Clean, deduplicate, enrich, score, and persist Clay export rows to SQLite."""
    if not csv_path.exists():
        raise FileNotFoundError(f"Input CSV not found: {csv_path}")

    with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        _validate_csv_headers(reader.fieldnames)
        raw_rows = list(reader)

    # Deduplicate strictly by normalized company_domain.
    # Anti-Merge Rule: free webmail domains (@gmail.com, etc.) are never used as merge keys.
    deduped_accounts: dict[str, dict[str, Any]] = {}
    duplicates_collapsed = 0

    for row in raw_rows:
        domain = normalize_domain(row["company_domain"])
        signal_type = row["signal_type"].strip()
        if signal_type not in ALLOWED_SIGNAL_TYPES:
            raise ValueError(f"Invalid signal_type {signal_type!r} for {domain}")

        review_status = (row.get("review_status") or "pending").strip().lower()
        if review_status not in ALLOWED_REVIEW_STATUSES:
            raise ValueError(f"Invalid review_status {review_status!r} for {domain}")

        if domain in deduped_accounts:
            duplicates_collapsed += 1
            continue

        account_id = _deterministic_id("acc", domain)
        priority_score = calculate_priority_score(
            signal_type=signal_type,
            signal_date_str=row.get("signal_date"),
            reference_date=reference_date,
        )

        raw_email = (row.get("work_email") or "").strip().lower()
        raw_status = (row.get("email_verification_status") or "").strip().lower()

        if raw_email and raw_status == "verified":
            final_email = raw_email
            final_verification_status = "verified"
        else:
            seed_key = row["clay_row_id"].strip() or row["contact_name"].strip()
            final_email = generate_simulated_b2b_email(domain, seed_key)
            final_verification_status = "simulated_test"

        contact_id = _deterministic_id("cnt", f"{domain}:{final_email}")

        deduped_accounts[domain] = {
            "account_id": account_id,
            "clay_row_id": row["clay_row_id"].strip(),
            "company_name": row["company_name"].strip(),
            "company_domain": domain,
            "fit_reason": (row.get("fit_reason") or "").strip(),
            "signal_type": signal_type,
            "signal_date": (row.get("signal_date") or "").strip() or None,
            "signal_source_url": (row.get("signal_source_url") or "").strip(),
            "why_now": (row.get("why_now") or "").strip(),
            "priority_score": priority_score,
            "review_status": review_status,
            "contact_id": contact_id,
            "contact_name": row["contact_name"].strip(),
            "job_title": (row.get("job_title") or "").strip(),
            "work_email": final_email,
            "email_verification_status": final_verification_status,
        }

    conn = init_db(db_path=db_path, schema_path=schema_path)
    try:
        with conn:
            for record in deduped_accounts.values():
                conn.execute(
                    """
                    INSERT INTO accounts (
                        account_id, clay_row_id, company_name, company_domain,
                        fit_reason, signal_type, signal_date, signal_source_url,
                        why_now, priority_score, review_status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(company_domain) DO UPDATE SET
                        clay_row_id = excluded.clay_row_id,
                        company_name = excluded.company_name,
                        fit_reason = excluded.fit_reason,
                        signal_type = excluded.signal_type,
                        signal_date = excluded.signal_date,
                        signal_source_url = excluded.signal_source_url,
                        why_now = excluded.why_now,
                        priority_score = excluded.priority_score,
                        review_status = excluded.review_status
                    """,
                    (
                        record["account_id"],
                        record["clay_row_id"],
                        record["company_name"],
                        record["company_domain"],
                        record["fit_reason"],
                        record["signal_type"],
                        record["signal_date"],
                        record["signal_source_url"],
                        record["why_now"],
                        record["priority_score"],
                        record["review_status"],
                    ),
                )

                conn.execute(
                    """
                    INSERT INTO contacts (
                        contact_id, account_id, contact_name, job_title,
                        work_email, email_verification_status
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(work_email) DO UPDATE SET
                        account_id = excluded.account_id,
                        contact_name = excluded.contact_name,
                        job_title = excluded.job_title,
                        email_verification_status = excluded.email_verification_status
                    """,
                    (
                        record["contact_id"],
                        record["account_id"],
                        record["contact_name"],
                        record["job_title"],
                        record["work_email"],
                        record["email_verification_status"],
                    ),
                )

        accounts_total = conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
        approved_count = conn.execute(
            "SELECT COUNT(*) FROM accounts WHERE review_status = 'approved'"
        ).fetchone()[0]
        rejected_count = conn.execute(
            "SELECT COUNT(*) FROM accounts WHERE review_status = 'rejected'"
        ).fetchone()[0]
        pending_count = conn.execute(
            "SELECT COUNT(*) FROM accounts WHERE review_status = 'pending'"
        ).fetchone()[0]
        contacts_total = conn.execute("SELECT COUNT(*) FROM contacts").fetchone()[0]
        verified_contacts = conn.execute(
            "SELECT COUNT(*) FROM contacts WHERE email_verification_status = 'verified'"
        ).fetchone()[0]
        simulated_contacts = conn.execute(
            "SELECT COUNT(*) FROM contacts WHERE email_verification_status = 'simulated_test'"
        ).fetchone()[0]
    finally:
        conn.close()

    return {
        "rows_read": len(raw_rows),
        "duplicates_collapsed": duplicates_collapsed,
        "accounts_total": accounts_total,
        "approved_accounts": approved_count,
        "rejected_accounts": rejected_count,
        "pending_accounts": pending_count,
        "contacts_total": contacts_total,
        "verified_contacts": verified_contacts,
        "simulated_test_contacts": simulated_contacts,
    }


def main() -> None:
    """CLI entrypoint for running the cleaner and enricher pipeline."""
    summary = run_pipeline()
    print("ComplyPulse Cleaner & Enricher Summary:")
    for key, value in summary.items():
        print(f"  {key}: {value}")


if __name__ == "__main__":
    main()
