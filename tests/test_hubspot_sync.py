"""Unit tests for idempotent HubSpot sync, Gemini drafting, and outbound sandbox."""

from __future__ import annotations

import csv
import sqlite3
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from src.config import REQUIRED_CSV_HEADERS
from src.pipeline.cleaner_enricher import run_pipeline
from src.pipeline.hubspot_sync import (
    ALLOWED_HUBSPOT_PROPERTIES,
    GeminiDrafter,
    HubSpotClient,
    OutboundDraftResult,
    sync_approved_accounts,
    sync_state_from_hubspot,
    validate_hubspot_properties,
)
from src.pipeline.outbound_sequencer import run_sequence


class FakeResponse:
    """Minimal mock for requests.Response."""

    def __init__(self, status_code: int, payload: dict[str, Any] | None = None) -> None:
        self.status_code = status_code
        self._payload = payload or {}
        self.headers: dict[str, str] = {}

    def json(self) -> dict[str, Any]:
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise AssertionError(f"Unexpected HTTP {self.status_code}")


class FakeHubSpotSession:
    """In-memory HubSpot CRM v3/v4 API simulator for idempotency tests."""

    def __init__(self) -> None:
        self.headers: dict[str, str] = {}
        self.objects: dict[str, dict[str, dict[str, Any]]] = {
            "companies": {},
            "contacts": {},
            "deals": {},
        }
        self.associations: list[tuple[str, str, str, str]] = []
        self.post_create_calls: list[tuple[str, dict[str, Any]]] = []
        self.patch_calls: list[tuple[str, str, dict[str, Any]]] = []
        self._seq = 100

    def request(
        self,
        method: str,
        url: str,
        json: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        timeout: int = 30,
    ) -> FakeResponse:
        path = url.replace("https://api.hubapi.com", "")
        parts = path.strip("/").split("/")

        if "/associations/default/" in path:
            from_type, from_id, _, _, to_type, to_id = parts[3:9]
            self.associations.append((from_type, from_id, to_type, to_id))
            return FakeResponse(200, {"status": "ok"})

        obj_type = parts[3]

        if method == "POST" and path.endswith("/search"):
            flt = json["filterGroups"][0]["filters"][0]
            prop_name = flt["propertyName"]
            value = str(flt["value"]).lower()
            matches = [
                {"id": oid, "properties": props}
                for oid, props in self.objects[obj_type].items()
                if str(props.get(prop_name, "")).lower() == value
            ]
            return FakeResponse(200, {"results": matches[:1]})

        if method == "POST":
            props = dict(json["properties"])
            for key in props:
                assert key in ALLOWED_HUBSPOT_PROPERTIES
            self._seq += 1
            oid = str(self._seq)
            self.objects[obj_type][oid] = props
            self.post_create_calls.append((obj_type, props))
            return FakeResponse(201, {"id": oid, "properties": props})

        if method == "PATCH":
            oid = parts[4]
            props = dict(json["properties"])
            for key in props:
                assert key in ALLOWED_HUBSPOT_PROPERTIES
            self.objects[obj_type][oid].update(props)
            self.patch_calls.append((obj_type, oid, props))
            return FakeResponse(200, {"id": oid, "properties": self.objects[obj_type][oid]})

        if method == "GET":
            oid = parts[4]
            if oid not in self.objects[obj_type]:
                return FakeResponse(404, {})
            return FakeResponse(200, {"id": oid, "properties": self.objects[obj_type][oid]})

        raise AssertionError(f"Unhandled request: {method} {url}")


class FakeGeminiClient:
    """Mock google-genai client returning deterministic <90 word structured drafts."""

    def __init__(self, word_count: int = 20) -> None:
        self.calls = 0
        self.word_count = word_count
        self.models = SimpleNamespace(generate_content=self._generate_content)

    def _generate_content(self, model: str, contents: str, config: Any) -> Any:
        self.calls += 1
        body = " ".join(["compliance"] * self.word_count)
        parsed = OutboundDraftResult(
            subject_line="SOC 2 evidence automation",
            email_body=body,
        )
        return SimpleNamespace(parsed=parsed)


class FakeSMTPServer:
    """Mock smtplib.SMTP capturing sent messages without network calls."""

    sent_messages: list[Any] = []

    def __init__(self, host: str, port: int, timeout: int = 30) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout

    def __enter__(self) -> "FakeSMTPServer":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None

    def starttls(self) -> None:
        return None

    def login(self, user: str, password: str) -> None:
        return None

    def send_message(self, msg: Any) -> None:
        FakeSMTPServer.sent_messages.append(msg)


def _seed_test_db(tmp_path: Path) -> Path:
    """Create a temporary SQLite DB with 2 approved and 1 rejected account."""
    csv_path = tmp_path / "clay.csv"
    db_path = tmp_path / "warehouse.db"
    rows = [
        {
            "clay_row_id": "CP-001",
            "company_name": "Xendit",
            "company_domain": "xendit.co",
            "fit_reason": "B2B payment SaaS",
            "signal_type": "Hiring",
            "signal_date": "2026-12-14",
            "signal_source_url": "https://xendit.co/careers",
            "why_now": "Hiring DevSecOps Lead",
            "contact_name": "Raka Pratama",
            "job_title": "VP of Engineering",
            "work_email": "raka@xendit.co",
            "email_verification_status": "verified",
            "review_status": "approved",
        },
        {
            "clay_row_id": "CP-002",
            "company_name": "Mekari",
            "company_domain": "mekari.com",
            "fit_reason": "B2B HRIS SaaS",
            "signal_type": "Enterprise_Push",
            "signal_date": "2026-12-12",
            "signal_source_url": "https://mekari.com/enterprise",
            "why_now": "Launched Enterprise tier without SOC 2 badge",
            "contact_name": "Dimas Wijaya",
            "job_title": "Head of Information Security",
            "work_email": "dimas@mekari.com",
            "email_verification_status": "verified",
            "review_status": "approved",
        },
        {
            "clay_row_id": "CP-028",
            "company_name": "Suitmedia",
            "company_domain": "suitmedia.com",
            "fit_reason": "Digital agency",
            "signal_type": "Hiring",
            "signal_date": "2026-12-04",
            "signal_source_url": "https://suitmedia.com/careers",
            "why_now": "Excluded agency",
            "contact_name": "Bima Sakti",
            "job_title": "Head of Operations",
            "work_email": "bima@suitmedia.com",
            "email_verification_status": "verified",
            "review_status": "rejected",
        },
    ]
    with csv_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(REQUIRED_CSV_HEADERS))
        writer.writeheader()
        writer.writerows(rows)

    run_pipeline(csv_path=csv_path, db_path=db_path, reference_date=date(2026, 12, 16))
    return db_path


def test_sync_filters_rejected_and_is_idempotent(tmp_path: Path) -> None:
    """Only approved accounts sync, and re-running creates zero duplicate POSTs."""
    db_path = _seed_test_db(tmp_path)
    fake_session = FakeHubSpotSession()
    hs_client = HubSpotClient(access_token="pat-test", session=fake_session)  # type: ignore[arg-type]
    fake_gemini = FakeGeminiClient()
    drafter = GeminiDrafter(api_key="test-key", pace_seconds=0.0, client=fake_gemini)

    first = sync_approved_accounts(
        db_path=db_path, hubspot_client=hs_client, drafter=drafter
    )
    assert first["accounts_processed"] == 2
    assert first["companies_created"] == 2
    assert first["contacts_created"] == 2
    assert first["deals_created"] == 2
    assert first["drafts_generated"] == 2
    assert first["drafts_skipped"] == 0
    assert len(fake_session.post_create_calls) == 6
    assert fake_gemini.calls == 2

    # Second run must create zero new objects and skip cached ai_draft_email
    second = sync_approved_accounts(
        db_path=db_path, hubspot_client=hs_client, drafter=drafter
    )
    assert second["accounts_processed"] == 2
    assert second["companies_created"] == 0
    assert second["companies_updated"] == 2
    assert second["contacts_created"] == 0
    assert second["contacts_updated"] == 2
    assert second["deals_created"] == 0
    assert second["deals_updated"] == 2
    assert second["drafts_generated"] == 0
    assert second["drafts_skipped"] == 2
    assert len(fake_session.post_create_calls) == 6
    assert fake_gemini.calls == 2

    conn = sqlite3.connect(db_path)
    rejected_hs = conn.execute(
        "SELECT hubspot_company_id, hubspot_deal_id FROM accounts WHERE review_status = 'rejected'"
    ).fetchone()
    conn.close()
    assert rejected_hs == (None, None)


def test_strict_hubspot_custom_properties_guardrail() -> None:
    """Disallowed custom properties raise ValueError before any API call."""
    valid = validate_hubspot_properties({"domain": "xendit.co", "clay_row_id": "CP-001"})
    assert valid["clay_row_id"] == "CP-001"

    with pytest.raises(ValueError, match="Disallowed HubSpot properties"):
        validate_hubspot_properties({"domain": "xendit.co", "unapproved_prop": "bad"})


def test_gemini_draft_word_limit_enforced() -> None:
    """Gemini drafter enforces strictly < 90 words on generated email_body."""
    fake_gemini = FakeGeminiClient(word_count=120)
    drafter = GeminiDrafter(api_key="test-key", pace_seconds=0.0, client=fake_gemini)
    draft = drafter.generate_draft(
        company_name="Xendit",
        contact_name="Raka Pratama",
        job_title="VP of Engineering",
        signal_type="Hiring",
        why_now="Opened DevSecOps role",
    )
    assert len(draft.email_body.split()) < 90


def test_outbound_sandbox_enforces_allowlist(tmp_path: Path) -> None:
    """SMTP fails closed if allowlist is empty and never dials external domains."""
    db_path = _seed_test_db(tmp_path)
    fake_session = FakeHubSpotSession()
    hs_client = HubSpotClient(access_token="pat-test", session=fake_session)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="ALLOWED_TEST_RECIPIENTS is empty"):
        run_sequence(
            step=1,
            limit=2,
            db_path=db_path,
            allowed_recipients=(),
            hubspot_client=hs_client,
            smtp_factory=FakeSMTPServer,
            smtp_user="sender@gmail.com",
            smtp_password="app-password",
        )

    FakeSMTPServer.sent_messages = []
    summary = run_sequence(
        step=1,
        limit=2,
        db_path=db_path,
        allowed_recipients=("sandbox1@gmail.com", "sandbox2@gmail.com"),
        hubspot_client=hs_client,
        smtp_factory=FakeSMTPServer,
        smtp_user="sender@gmail.com",
        smtp_password="app-password",
    )
    assert summary["sent"] == 2
    assert len(FakeSMTPServer.sent_messages) == 2
    recipients = {msg["To"] for msg in FakeSMTPServer.sent_messages}
    assert recipients == {"sandbox1@gmail.com", "sandbox2@gmail.com"}
    assert all(msg["Subject"].startswith("[SANDBOX -> ") for msg in FakeSMTPServer.sent_messages)


def test_step2_auto_stops_when_hubspot_marks_suppressed_or_replied(tmp_path: Path) -> None:
    """Step 2 pulls HubSpot state and logs skipped_stopped instead of sending."""
    db_path = _seed_test_db(tmp_path)
    fake_session = FakeHubSpotSession()
    hs_client = HubSpotClient(access_token="pat-test", session=fake_session)  # type: ignore[arg-type]
    drafter = GeminiDrafter(api_key="test-key", pace_seconds=0.0, client=FakeGeminiClient())

    sync_approved_accounts(db_path=db_path, hubspot_client=hs_client, drafter=drafter)

    FakeSMTPServer.sent_messages = []
    run_sequence(
        step=1,
        limit=2,
        db_path=db_path,
        allowed_recipients=("sandbox1@gmail.com",),
        hubspot_client=hs_client,
        smtp_factory=FakeSMTPServer,
        smtp_user="sender@gmail.com",
        smtp_password="app-password",
    )
    assert len(FakeSMTPServer.sent_messages) == 2

    # Simulate cloud webhook updating HubSpot: one contact suppressed, one deal replied Positive
    conn = sqlite3.connect(db_path)
    rows = conn.execute(
        """
        SELECT a.company_domain, a.hubspot_deal_id, c.hubspot_contact_id
        FROM accounts a JOIN contacts c ON a.account_id = c.account_id
        WHERE a.review_status = 'approved'
        ORDER BY a.company_domain
        """
    ).fetchall()
    conn.close()

    # mekari.com -> Unsubscribe/suppressed; xendit.co -> Positive reply
    mekari_deal_id, mekari_contact_id = rows[0][1], rows[0][2]
    xendit_deal_id = rows[1][1]
    fake_session.objects["contacts"][mekari_contact_id]["is_suppressed"] = "true"
    fake_session.objects["deals"][mekari_deal_id]["reply_intent"] = "Unsubscribe"
    fake_session.objects["deals"][xendit_deal_id]["reply_intent"] = "Positive"
    fake_session.objects["deals"][xendit_deal_id]["dealstage"] = "appointmentscheduled"

    FakeSMTPServer.sent_messages = []
    step2 = run_sequence(
        step=2,
        limit=2,
        db_path=db_path,
        allowed_recipients=("sandbox1@gmail.com",),
        hubspot_client=hs_client,
        smtp_factory=FakeSMTPServer,
        smtp_user="sender@gmail.com",
        smtp_password="app-password",
    )

    assert step2["candidates"] == 2
    assert step2["sent"] == 0
    assert step2["skipped_stopped"] == 2
    assert len(FakeSMTPServer.sent_messages) == 0

    conn = sqlite3.connect(db_path)
    skipped_count = conn.execute(
        "SELECT COUNT(*) FROM outreach_events WHERE sequence_step = 2 AND event_type = 'skipped_stopped'"
    ).fetchone()[0]
    replies_count = conn.execute("SELECT COUNT(*) FROM replies").fetchone()[0]
    conn.close()
    assert skipped_count == 2
    assert replies_count == 2
