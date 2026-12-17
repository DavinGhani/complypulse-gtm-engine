"""Safe 2-step outbound sandbox sequencer with HubSpot-backed auto-stop."""

from __future__ import annotations

import argparse
import smtplib
import sqlite3
import uuid
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from src.config import (
    ALLOWED_TEST_RECIPIENTS,
    SMTP_APP_PASSWORD,
    SMTP_HOST,
    SMTP_PORT,
    SMTP_USER,
    SQLITE_DB_PATH,
)
from src.pipeline.hubspot_sync import (
    HubSpotClient,
    mask_email,
    parse_draft_email,
    sync_state_from_hubspot,
)


def _validate_sandbox_recipients(recipients: tuple[str, ...]) -> tuple[str, ...]:
    """Fail closed if ALLOWED_TEST_RECIPIENTS is empty."""
    cleaned = tuple(r.strip().lower() for r in recipients if r.strip())
    if not cleaned:
        raise ValueError(
            "ALLOWED_TEST_RECIPIENTS is empty. Refusing to run outbound sequencer "
            "without controlled sandbox test inboxes."
        )
    return cleaned


def _send_smtp_email(
    to_address: str,
    subject: str,
    body: str,
    allowed_recipients: tuple[str, ...],
    smtp_host: str = SMTP_HOST,
    smtp_port: int = SMTP_PORT,
    smtp_user: str = SMTP_USER,
    smtp_password: str = SMTP_APP_PASSWORD,
    smtp_factory: Any = smtplib.SMTP,
) -> None:
    """Send an email strictly to a validated sandbox recipient via STARTTLS."""
    normalized_to = to_address.strip().lower()
    if normalized_to not in set(allowed_recipients):
        raise ValueError(
            f"Blocked outbound send to non-sandbox address: {mask_email(normalized_to)}"
        )
    if not smtp_user or not smtp_password:
        raise ValueError("SMTP_USER and SMTP_APP_PASSWORD must be configured.")

    msg = EmailMessage()
    msg["From"] = smtp_user
    msg["To"] = normalized_to
    msg["Subject"] = subject
    msg.set_content(body)

    with smtp_factory(smtp_host, smtp_port, timeout=30) as server:
        server.starttls()
        server.login(smtp_user, smtp_password)
        server.send_message(msg)


def _record_outreach_event(
    conn: sqlite3.Connection,
    contact_id: str,
    sequence_step: int,
    event_type: str,
    subject_line: str,
) -> None:
    """Insert an outreach event into SQLite."""
    event_id = f"evt_{uuid.uuid4().hex[:16]}"
    with conn:
        conn.execute(
            """
            INSERT INTO outreach_events (
                event_id, contact_id, sequence_step, event_type, subject_line
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (event_id, contact_id, sequence_step, event_type, subject_line),
        )


def _fetch_step1_content(
    row: sqlite3.Row,
    hubspot_client: HubSpotClient | None,
) -> tuple[str, str]:
    """Retrieve HubSpot ai_draft_email or build a concise signal-based fallback."""
    if hubspot_client is not None and row["hubspot_contact_id"]:
        obj = hubspot_client.get_object(
            "contacts",
            row["hubspot_contact_id"],
            ["ai_draft_email"],
        )
        if obj is not None:
            raw_draft = (obj.get("properties", {}).get("ai_draft_email") or "").strip()
            if raw_draft:
                return parse_draft_email(raw_draft, row["company_name"])

    subject = f"SOC 2 & ISO 27001 readiness for {row['company_name']}"
    body = (
        f"Hi {row['contact_name']},\n\n"
        f"Noticed {row['company_name']}'s recent update ({row['why_now']}). "
        "ComplyPulse helps mid-market tech teams automate SOC 2 and ISO 27001 "
        "evidence collection so audit prep drops from 6 months to 4 weeks.\n\n"
        "Open to a brief 15-minute walkthrough this week?"
    )
    return (subject, body)


def run_sequence(
    step: int,
    limit: int = 3,
    db_path: Path = SQLITE_DB_PATH,
    allowed_recipients: tuple[str, ...] = ALLOWED_TEST_RECIPIENTS,
    hubspot_client: HubSpotClient | None = None,
    smtp_factory: Any = smtplib.SMTP,
    smtp_user: str = SMTP_USER,
    smtp_password: str = SMTP_APP_PASSWORD,
) -> dict[str, int]:
    """Execute Step 1 or Step 2 of the safe outbound sandbox sequence."""
    if step not in {1, 2}:
        raise ValueError(f"Unsupported sequence step: {step}. Must be 1 or 2.")

    sandbox_inboxes = _validate_sandbox_recipients(allowed_recipients)
    hs_client = hubspot_client or HubSpotClient()

    if step == 2:
        sync_state_from_hubspot(db_path=db_path, hubspot_client=hs_client)

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        stats = {"candidates": 0, "sent": 0, "skipped_stopped": 0}

        if step == 1:
            rows = conn.execute(
                """
                SELECT
                    a.account_id, a.company_name, a.why_now,
                    c.contact_id, c.contact_name, c.work_email,
                    c.is_suppressed, c.hubspot_contact_id
                FROM accounts a
                JOIN contacts c ON a.account_id = c.account_id
                WHERE a.review_status = 'approved'
                  AND c.is_suppressed = 0
                  AND NOT EXISTS (
                      SELECT 1 FROM outreach_events oe
                      WHERE oe.contact_id = c.contact_id
                        AND oe.sequence_step = 1
                        AND oe.event_type IN ('sent', 'bounced', 'skipped_stopped')
                  )
                ORDER BY a.priority_score DESC, a.clay_row_id ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()

            for idx, row in enumerate(rows):
                stats["candidates"] += 1
                base_subject, body = _fetch_step1_content(row, hs_client)
                tagged_subject = f"[SANDBOX -> {row['work_email']}] {base_subject}"
                sandbox_to = sandbox_inboxes[idx % len(sandbox_inboxes)]

                _send_smtp_email(
                    to_address=sandbox_to,
                    subject=tagged_subject,
                    body=body,
                    allowed_recipients=sandbox_inboxes,
                    smtp_user=smtp_user,
                    smtp_password=smtp_password,
                    smtp_factory=smtp_factory,
                )
                _record_outreach_event(
                    conn=conn,
                    contact_id=row["contact_id"],
                    sequence_step=1,
                    event_type="sent",
                    subject_line=tagged_subject,
                )
                stats["sent"] += 1
                print(
                    f"Step 1 SENT -> sandbox={mask_email(sandbox_to)} "
                    f"(prospect={mask_email(row['work_email'])})"
                )
        else:
            rows = conn.execute(
                """
                SELECT
                    a.account_id, a.company_name, a.why_now,
                    c.contact_id, c.contact_name, c.work_email,
                    c.is_suppressed
                FROM accounts a
                JOIN contacts c ON a.account_id = c.account_id
                WHERE a.review_status = 'approved'
                  AND EXISTS (
                      SELECT 1 FROM outreach_events oe1
                      WHERE oe1.contact_id = c.contact_id
                        AND oe1.sequence_step = 1
                        AND oe1.event_type = 'sent'
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM outreach_events oe2
                      WHERE oe2.contact_id = c.contact_id
                        AND oe2.sequence_step = 2
                  )
                ORDER BY a.priority_score DESC, a.clay_row_id ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()

            for idx, row in enumerate(rows):
                stats["candidates"] += 1
                has_reply = (
                    conn.execute(
                        "SELECT 1 FROM replies WHERE contact_id = ? LIMIT 1",
                        (row["contact_id"],),
                    ).fetchone()
                    is not None
                )
                has_stop_event = (
                    conn.execute(
                        """
                        SELECT 1 FROM outreach_events
                        WHERE contact_id = ?
                          AND event_type IN ('bounced', 'opted_out')
                        LIMIT 1
                        """,
                        (row["contact_id"],),
                    ).fetchone()
                    is not None
                )

                if row["is_suppressed"] == 1 or has_reply or has_stop_event:
                    skip_subject = (
                        f"[SANDBOX -> {row['work_email']}] "
                        f"Follow-up: {row['company_name']}"
                    )
                    _record_outreach_event(
                        conn=conn,
                        contact_id=row["contact_id"],
                        sequence_step=2,
                        event_type="skipped_stopped",
                        subject_line=skip_subject,
                    )
                    stats["skipped_stopped"] += 1
                    print(
                        f"Step 2 SKIPPED_STOPPED "
                        f"(prospect={mask_email(row['work_email'])})"
                    )
                    continue

                followup_subject = (
                    f"[SANDBOX -> {row['work_email']}] "
                    f"Re: SOC 2 & ISO 27001 readiness for {row['company_name']}"
                )
                followup_body = (
                    f"Hi {row['contact_name']},\n\n"
                    f"Following up briefly regarding {row['company_name']}'s recent "
                    f"milestone ({row['why_now']}). Happy to share how mid-market "
                    "teams cut audit prep to 4 weeks with automated evidence collection.\n\n"
                    "Worth a quick chat?"
                )
                sandbox_to = sandbox_inboxes[idx % len(sandbox_inboxes)]

                _send_smtp_email(
                    to_address=sandbox_to,
                    subject=followup_subject,
                    body=followup_body,
                    allowed_recipients=sandbox_inboxes,
                    smtp_user=smtp_user,
                    smtp_password=smtp_password,
                    smtp_factory=smtp_factory,
                )
                _record_outreach_event(
                    conn=conn,
                    contact_id=row["contact_id"],
                    sequence_step=2,
                    event_type="sent",
                    subject_line=followup_subject,
                )
                stats["sent"] += 1
                print(
                    f"Step 2 SENT -> sandbox={mask_email(sandbox_to)} "
                    f"(prospect={mask_email(row['work_email'])})"
                )

        return stats
    finally:
        conn.close()


def main() -> None:
    """CLI entrypoint for the safe outbound sandbox sequencer."""
    parser = argparse.ArgumentParser(
        description="ComplyPulse Safe Outbound Sandbox Sequencer"
    )
    parser.add_argument(
        "--step",
        type=int,
        choices=[1, 2],
        required=True,
        help="Sequence step: 1 (Initial Day 0) or 2 (Follow-up Day 3 with auto-stop)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=3,
        help="Maximum number of contacts to process (default: 3)",
    )
    args = parser.parse_args()
    summary = run_sequence(step=args.step, limit=args.limit)
    print("Outbound Sequencer Summary:")
    for key, value in summary.items():
        print(f"  {key}: {value}")


if __name__ == "__main__":
    main()
