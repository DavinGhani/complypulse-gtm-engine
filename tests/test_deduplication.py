"""Unit tests for domain normalization, anti-merge rules, enrichment, and idempotency."""

from __future__ import annotations

import csv
import sqlite3
from datetime import date
from pathlib import Path

import pytest

from src.config import REQUIRED_CSV_HEADERS
from src.pipeline.cleaner_enricher import (
    calculate_priority_score,
    is_free_email_domain,
    normalize_domain,
    run_pipeline,
)


def _write_test_csv(csv_path: Path, rows: list[dict[str, str]]) -> None:
    """Write rows to a CSV file using the 13 required headers."""
    with csv_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(REQUIRED_CSV_HEADERS))
        writer.writeheader()
        writer.writerows(rows)


def _base_row(**overrides: str) -> dict[str, str]:
    """Return a valid 13-column CSV row with optional overrides."""
    row = {
        "clay_row_id": "CP-100",
        "company_name": "Example SaaS",
        "company_domain": "example.com",
        "fit_reason": "B2B SaaS scaling enterprise",
        "signal_type": "Hiring",
        "signal_date": "2026-12-10",
        "signal_source_url": "https://example.com/careers",
        "why_now": "Hiring Security Engineer",
        "contact_name": "Budi Santoso",
        "job_title": "CTO",
        "work_email": "budi@example.com",
        "email_verification_status": "verified",
        "review_status": "approved",
    }
    row.update(overrides)
    return row


def test_domain_normalization_and_duplicate_collapsing(tmp_path: Path) -> None:
    """Verify domain normalization and collapsing of duplicate domains."""
    assert normalize_domain("https://www.mekari.com/") == "mekari.com"
    assert normalize_domain("http://xendit.co/en/careers") == "xendit.co"
    assert normalize_domain("WWW.BCA.CO.ID") == "bca.co.id"

    csv_path = tmp_path / "clay.csv"
    db_path = tmp_path / "warehouse.db"
    _write_test_csv(
        csv_path,
        [
            _base_row(
                clay_row_id="CP-002",
                company_name="Mekari",
                company_domain="mekari.com",
                work_email="dimas@mekari.com",
            ),
            _base_row(
                clay_row_id="CP-027",
                company_name="Mekari Indonesia",
                company_domain="https://www.mekari.com/",
                work_email="dimas@mekari.com",
            ),
        ],
    )

    summary = run_pipeline(
        csv_path=csv_path,
        db_path=db_path,
        reference_date=date(2026, 12, 16),
    )

    assert summary["rows_read"] == 2
    assert summary["duplicates_collapsed"] == 1
    assert summary["accounts_total"] == 1
    assert summary["contacts_total"] == 1

    conn = sqlite3.connect(db_path)
    domain = conn.execute("SELECT company_domain FROM accounts").fetchone()[0]
    conn.close()
    assert domain == "mekari.com"


def test_anti_merge_free_email_domains(tmp_path: Path) -> None:
    """Ensure two different companies sharing @gmail.com contacts are never merged."""
    assert is_free_email_domain("eko@gmail.com") is True
    assert is_free_email_domain("budi@verihubs.com") is False

    csv_path = tmp_path / "clay.csv"
    db_path = tmp_path / "warehouse.db"
    _write_test_csv(
        csv_path,
        [
            _base_row(
                clay_row_id="CP-025",
                company_name="Verihubs",
                company_domain="verihubs.com",
                contact_name="Eko Prasetyo",
                work_email="eko.verihubs.ops@gmail.com",
                email_verification_status="verified",
            ),
            _base_row(
                clay_row_id="CP-026",
                company_name="Privy",
                company_domain="privy.id",
                contact_name="Maya Anggraini",
                work_email="maya.privy.sec@gmail.com",
                email_verification_status="verified",
            ),
        ],
    )

    summary = run_pipeline(
        csv_path=csv_path,
        db_path=db_path,
        reference_date=date(2026, 12, 16),
    )

    assert summary["accounts_total"] == 2
    assert summary["contacts_total"] == 2
    assert summary["duplicates_collapsed"] == 0

    conn = sqlite3.connect(db_path)
    domains = {
        row[0] for row in conn.execute("SELECT company_domain FROM accounts").fetchall()
    }
    conn.close()
    assert domains == {"verihubs.com", "privy.id"}


def test_missing_or_unverified_email_waterfall_faker(tmp_path: Path) -> None:
    """Verify missing/unverified emails fall back to Faker with simulated_test status."""
    csv_path = tmp_path / "clay.csv"
    db_path = tmp_path / "warehouse.db"
    _write_test_csv(
        csv_path,
        [
            _base_row(
                clay_row_id="CP-004",
                company_name="Brick",
                company_domain="onebrick.io",
                work_email="",
                email_verification_status="unverified",
            ),
            _base_row(
                clay_row_id="CP-007",
                company_name="Bibit",
                company_domain="bibit.id",
                work_email="placeholder@bibit.id",
                email_verification_status="unverified",
            ),
        ],
    )

    summary = run_pipeline(
        csv_path=csv_path,
        db_path=db_path,
        reference_date=date(2026, 12, 16),
    )

    assert summary["verified_contacts"] == 0
    assert summary["simulated_test_contacts"] == 2

    conn = sqlite3.connect(db_path)
    rows = conn.execute(
        "SELECT work_email, email_verification_status FROM contacts ORDER BY work_email"
    ).fetchall()
    conn.close()

    assert len(rows) == 2
    for email, status in rows:
        assert "@" in email
        assert status == "simulated_test"


def test_rejected_rows_preserved_in_sqlite(tmp_path: Path) -> None:
    """Verify review_status == 'rejected' rows remain auditable in SQLite."""
    csv_path = tmp_path / "clay.csv"
    db_path = tmp_path / "warehouse.db"
    _write_test_csv(
        csv_path,
        [
            _base_row(
                clay_row_id="CP-001",
                company_name="Xendit",
                company_domain="xendit.co",
                work_email="raka@xendit.co",
                review_status="approved",
            ),
            _base_row(
                clay_row_id="CP-028",
                company_name="Suitmedia",
                company_domain="suitmedia.com",
                work_email="bima@suitmedia.com",
                review_status="rejected",
            ),
        ],
    )

    summary = run_pipeline(
        csv_path=csv_path,
        db_path=db_path,
        reference_date=date(2026, 12, 16),
    )

    assert summary["accounts_total"] == 2
    assert summary["approved_accounts"] == 1
    assert summary["rejected_accounts"] == 1


def test_pipeline_idempotency_on_double_run(tmp_path: Path) -> None:
    """Verify running cleaner_enricher twice produces zero duplicate rows."""
    csv_path = tmp_path / "clay.csv"
    db_path = tmp_path / "warehouse.db"
    _write_test_csv(
        csv_path,
        [
            _base_row(
                clay_row_id="CP-001",
                company_name="Xendit",
                company_domain="xendit.co",
                work_email="raka@xendit.co",
            ),
            _base_row(
                clay_row_id="CP-004",
                company_name="Brick",
                company_domain="onebrick.io",
                work_email="",
                email_verification_status="unverified",
            ),
        ],
    )

    first = run_pipeline(
        csv_path=csv_path,
        db_path=db_path,
        reference_date=date(2026, 12, 16),
    )
    second = run_pipeline(
        csv_path=csv_path,
        db_path=db_path,
        reference_date=date(2026, 12, 16),
    )

    assert first["accounts_total"] == 2
    assert second["accounts_total"] == 2
    assert first["contacts_total"] == 2
    assert second["contacts_total"] == 2


def test_priority_score_bounds_and_freshness() -> None:
    """Verify priority_score is bounded 0-100 and rewards <=14 day freshness."""
    ref = date(2026, 12, 16)
    fresh_hiring = calculate_priority_score("Hiring", "2026-12-14", reference_date=ref)
    stale_funding = calculate_priority_score(
        "Funding_Expansion", "2026-09-01", reference_date=ref
    )
    assert fresh_hiring == 100
    assert 0 <= stale_funding <= 100
    assert fresh_hiring > stale_funding
