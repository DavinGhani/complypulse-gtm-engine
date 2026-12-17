"""Idempotent HubSpot CRM sync, AI draft generator, and shared-state pull."""

from __future__ import annotations

import argparse
import json
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

import requests
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

from src.config import (
    GEMINI_API_KEY,
    GEMINI_MODEL,
    HUBSPOT_ACCESS_TOKEN,
    HUBSPOT_DEAL_STAGE_ID,
    HUBSPOT_PIPELINE_ID,
    SQLITE_DB_PATH,
)

HUBSPOT_BASE_URL = "https://api.hubapi.com"
GEMINI_PACE_SECONDS = 4.5
MAX_RETRIES = 3

ALLOWED_HUBSPOT_CUSTOM_PROPERTIES: frozenset[str] = frozenset(
    {
        "clay_row_id",
        "signal_type",
        "signal_source_url",
        "priority_score",
        "ai_draft_email",
        "is_suppressed",
        "reply_intent",
    }
)

ALLOWED_HUBSPOT_STANDARD_PROPERTIES: frozenset[str] = frozenset(
    {
        "name",
        "domain",
        "firstname",
        "lastname",
        "email",
        "jobtitle",
        "dealname",
        "pipeline",
        "dealstage",
    }
)

ALLOWED_HUBSPOT_PROPERTIES: frozenset[str] = (
    ALLOWED_HUBSPOT_CUSTOM_PROPERTIES | ALLOWED_HUBSPOT_STANDARD_PROPERTIES
)


class OutboundDraftResult(BaseModel):
    """Structured output schema for Gemini outbound email drafting."""

    subject_line: str = Field(..., description="Concise B2B email subject line")
    email_body: str = Field(
        ...,
        description="Factual outbound email body strictly under 90 words",
    )


def mask_email(email: str) -> str:
    """Mask an email address for safe application logging."""
    cleaned = (email or "").strip()
    if "@" not in cleaned:
        return "***"
    local, domain = cleaned.rsplit("@", 1)
    prefix = local[:1] if local else "*"
    return f"{prefix}***@{domain}"


def validate_hubspot_properties(properties: dict[str, Any]) -> dict[str, Any]:
    """Enforce that only approved standard and custom HubSpot properties are sent."""
    disallowed = set(properties.keys()) - ALLOWED_HUBSPOT_PROPERTIES
    if disallowed:
        raise ValueError(
            f"Disallowed HubSpot properties attempted: {sorted(disallowed)}"
        )
    return properties


def _split_name(full_name: str) -> tuple[str, str]:
    """Split a full name into first and last name."""
    parts = (full_name or "").strip().split()
    if not parts:
        return ("", "")
    if len(parts) == 1:
        return (parts[0], "")
    return (parts[0], " ".join(parts[1:]))


def _enforce_word_limit(text: str, max_words: int = 89) -> str:
    """Ensure email body remains strictly under 90 words."""
    words = text.split()
    if len(words) <= max_words:
        return text.strip()
    return " ".join(words[:max_words]).rstrip(",;:") + "."


def format_draft_email(subject_line: str, email_body: str) -> str:
    """Format subject and body for storage in HubSpot ai_draft_email."""
    return f"Subject: {subject_line.strip()}\n\n{email_body.strip()}"


def parse_draft_email(raw_draft: str, fallback_company: str) -> tuple[str, str]:
    """Parse Subject and body from stored ai_draft_email text."""
    text = (raw_draft or "").strip()
    if text.lower().startswith("subject:"):
        lines = text.splitlines()
        subject = lines[0].split(":", 1)[1].strip()
        body = "\n".join(lines[1:]).strip()
        return (subject or f"SOC 2 & ISO 27001 readiness for {fallback_company}", body)
    return (f"SOC 2 & ISO 27001 readiness for {fallback_company}", text)


class HubSpotClient:
    """Idempotent HubSpot CRM v3/v4 REST client with session caching and retries."""

    def __init__(
        self,
        access_token: str = HUBSPOT_ACCESS_TOKEN,
        base_url: str = HUBSPOT_BASE_URL,
        session: requests.Session | None = None,
    ) -> None:
        if not access_token:
            raise ValueError("HUBSPOT_ACCESS_TOKEN is required for HubSpot sync.")
        self.base_url = base_url.rstrip("/")
        self.session = session or requests.Session()
        self.session.headers.update(
            {
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
            }
        )
        self._known_ids: dict[tuple[str, str], str] = {}

    def _request(
        self,
        method: str,
        path: str,
        json_payload: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> requests.Response:
        """Execute an HTTP request with bounded retries on 429/503 responses."""
        url = f"{self.base_url}{path}"
        last_response: requests.Response | None = None

        for attempt in range(MAX_RETRIES):
            response = self.session.request(
                method=method,
                url=url,
                json=json_payload,
                params=params,
                timeout=30,
            )
            last_response = response
            if response.status_code not in {429, 502, 503, 504}:
                response.raise_for_status()
                return response

            if attempt < MAX_RETRIES - 1:
                retry_after = response.headers.get("Retry-After")
                delay = float(retry_after) if retry_after else float(2**attempt)
                time.sleep(delay)

        assert last_response is not None
        last_response.raise_for_status()
        return last_response

    def get_object(
        self,
        object_type: str,
        object_id: str,
        properties: list[str],
        associations: list[str] | None = None,
    ) -> dict[str, Any] | None:
        """Fetch a HubSpot CRM object by ID, returning None on 404."""
        params: dict[str, Any] = {"properties": ",".join(properties)}
        if associations:
            params["associations"] = ",".join(associations)
        try:
            resp = self._request(
                "GET",
                f"/crm/v3/objects/{object_type}/{object_id}",
                params=params,
            )
            return resp.json()
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == 404:
                return None
            raise

    def patch_object(
        self,
        object_type: str,
        object_id: str,
        properties: dict[str, Any],
    ) -> dict[str, Any]:
        """Update a HubSpot CRM object with strictly validated properties."""
        validated = validate_hubspot_properties(properties)
        resp = self._request(
            "PATCH",
            f"/crm/v3/objects/{object_type}/{object_id}",
            {"properties": validated},
        )
        return resp.json()

    def search_object(
        self,
        object_type: str,
        key_property: str,
        key_value: str,
        properties: list[str],
    ) -> dict[str, Any] | None:
        """Search HubSpot CRM object by exact property equality."""
        payload = {
            "filterGroups": [
                {
                    "filters": [
                        {
                            "propertyName": key_property,
                            "operator": "EQ",
                            "value": key_value,
                        }
                    ]
                }
            ],
            "properties": properties,
            "limit": 1,
        }
        resp = self._request("POST", f"/crm/v3/objects/{object_type}/search", payload)
        results = resp.json().get("results", [])
        return results[0] if results else None

    def upsert_object(
        self,
        object_type: str,
        key_property: str,
        key_value: str,
        properties: dict[str, Any],
        read_properties: list[str],
        known_id: str | None = None,
    ) -> tuple[str, dict[str, Any], str]:
        """Search-then-upsert a HubSpot CRM object idempotently."""
        validated = validate_hubspot_properties(properties)
        cache_key = (object_type, key_value.lower())
        existing_id = known_id or self._known_ids.get(cache_key)
        existing_props: dict[str, Any] = {}

        if existing_id:
            fetched = self.get_object(object_type, existing_id, read_properties)
            if fetched is not None:
                existing_props = fetched.get("properties", {})
            else:
                existing_id = None

        if not existing_id:
            found = self.search_object(
                object_type=object_type,
                key_property=key_property,
                key_value=key_value,
                properties=read_properties,
            )
            if found is not None:
                existing_id = str(found["id"])
                existing_props = found.get("properties", {})

        if existing_id:
            self._known_ids[cache_key] = existing_id
            self._request(
                "PATCH",
                f"/crm/v3/objects/{object_type}/{existing_id}",
                {"properties": validated},
            )
            return (existing_id, existing_props, "updated")

        created = self._request(
            "POST",
            f"/crm/v3/objects/{object_type}",
            {"properties": validated},
        ).json()
        new_id = str(created["id"])
        self._known_ids[cache_key] = new_id
        return (new_id, {}, "created")

    def associate(
        self,
        from_type: str,
        from_id: str,
        to_type: str,
        to_id: str,
    ) -> None:
        """Create a default HubSpot v4 association between two CRM objects."""
        self._request(
            "PUT",
            f"/crm/v4/objects/{from_type}/{from_id}/associations/default/{to_type}/{to_id}",
        )


def _is_transient_gemini_error(exc: Exception) -> bool:
    """Return True if exception represents a transient HTTP 429 or 503 error."""
    code = getattr(exc, "code", None)
    if code in {429, 503}:
        return True
    msg = str(exc).upper()
    return any(tok in msg for tok in ("429", "503", "RESOURCE_EXHAUSTED", "UNAVAILABLE"))


class GeminiDrafter:
    """Signal-grounded outbound email drafter using gemini-3.5-flash-lite."""

    def __init__(
        self,
        api_key: str = GEMINI_API_KEY,
        model: str = GEMINI_MODEL,
        pace_seconds: float = GEMINI_PACE_SECONDS,
        client: Any | None = None,
    ) -> None:
        if client is None and not api_key:
            raise ValueError("GEMINI_API_KEY is required to generate outbound drafts.")
        self.model = model
        self.pace_seconds = pace_seconds
        self.client = client or genai.Client(api_key=api_key)
        self._last_call_ts: float | None = None

    def _pace(self) -> None:
        """Enforce >= 4.5s between Gemini calls for 15 RPM free-tier safety."""
        if self._last_call_ts is not None and self.pace_seconds > 0:
            elapsed = time.monotonic() - self._last_call_ts
            if elapsed < self.pace_seconds:
                time.sleep(self.pace_seconds - elapsed)

    def generate_draft(
        self,
        company_name: str,
        contact_name: str,
        job_title: str,
        signal_type: str,
        why_now: str,
    ) -> OutboundDraftResult:
        """Generate a factual < 90-word outbound email anchored to why_now."""
        prompt = (
            "You are a B2B Revenue Operations & Security GTM specialist at ComplyPulse. "
            "ComplyPulse automates SOC 2 and ISO 27001 audit evidence collection, reducing "
            "audit prep from 6 months to 4 weeks.\n\n"
            f"Prospect Company: {company_name}\n"
            f"Contact: {contact_name} ({job_title})\n"
            f"Buying Signal Type: {signal_type}\n"
            f"Observed Public Why-Now Fact: {why_now}\n\n"
            "Rules:\n"
            "1. Anchor the opening strictly to the Observed Public Why-Now Fact above.\n"
            "2. Do NOT claim or invent any unverified security audit findings or vulnerabilities.\n"
            "3. Keep email_body strictly under 90 words, clear, and polite with a low-friction CTA."
        )

        last_exc: Exception | None = None
        for attempt in range(MAX_RETRIES):
            self._pace()
            self._last_call_ts = time.monotonic()
            try:
                response = self.client.models.generate_content(
                    model=self.model,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        temperature=0.2,
                        response_mime_type="application/json",
                        response_schema=OutboundDraftResult,
                    ),
                )
                parsed = getattr(response, "parsed", None)
                if isinstance(parsed, OutboundDraftResult):
                    result = parsed
                else:
                    data = json.loads(response.text)
                    result = OutboundDraftResult(**data)

                return OutboundDraftResult(
                    subject_line=result.subject_line.strip(),
                    email_body=_enforce_word_limit(result.email_body, max_words=89),
                )
            except Exception as exc:
                last_exc = exc
                if not _is_transient_gemini_error(exc) or attempt >= MAX_RETRIES - 1:
                    raise
                time.sleep(float(5 * (attempt + 1)))

        assert last_exc is not None
        raise last_exc


def sync_approved_accounts(
    db_path: Path = SQLITE_DB_PATH,
    limit: int | None = None,
    hubspot_client: HubSpotClient | None = None,
    drafter: GeminiDrafter | None = None,
) -> dict[str, int]:
    """Sync approved SQLite accounts/contacts/deals to HubSpot idempotently."""
    client = hubspot_client or HubSpotClient()
    ai_drafter = drafter or GeminiDrafter()

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        query = """
            SELECT
                a.account_id, a.clay_row_id, a.company_name, a.company_domain,
                a.signal_type, a.signal_source_url, a.why_now, a.priority_score,
                a.hubspot_company_id, a.hubspot_deal_id,
                c.contact_id, c.contact_name, c.job_title, c.work_email,
                c.is_suppressed, c.hubspot_contact_id
            FROM accounts a
            JOIN contacts c ON a.account_id = c.account_id
            WHERE a.review_status = 'approved'
            ORDER BY a.priority_score DESC, a.clay_row_id ASC
        """
        params: tuple[Any, ...] = ()
        if limit is not None:
            query += " LIMIT ?"
            params = (limit,)
        rows = conn.execute(query, params).fetchall()

        stats = {
            "accounts_processed": 0,
            "companies_created": 0,
            "companies_updated": 0,
            "contacts_created": 0,
            "contacts_updated": 0,
            "deals_created": 0,
            "deals_updated": 0,
            "drafts_generated": 0,
            "drafts_skipped": 0,
            "drafts_deferred_503": 0,
        }

        for row in rows:
            stats["accounts_processed"] += 1

            company_props = {
                "name": row["company_name"],
                "domain": row["company_domain"],
                "clay_row_id": row["clay_row_id"],
                "signal_type": row["signal_type"],
                "signal_source_url": row["signal_source_url"] or "",
                "priority_score": int(row["priority_score"] or 0),
            }
            company_id, _, company_action = client.upsert_object(
                object_type="companies",
                key_property="domain",
                key_value=row["company_domain"],
                properties=company_props,
                read_properties=["domain", "name"],
                known_id=row["hubspot_company_id"],
            )
            stats[f"companies_{company_action}"] += 1

            first_name, last_name = _split_name(row["contact_name"])
            contact_props: dict[str, Any] = {
                "email": row["work_email"],
                "firstname": first_name,
                "lastname": last_name,
                "jobtitle": row["job_title"] or "",
                "is_suppressed": bool(row["is_suppressed"]),
            }
            contact_id, existing_contact_props, contact_action = client.upsert_object(
                object_type="contacts",
                key_property="email",
                key_value=row["work_email"],
                properties=contact_props,
                read_properties=["email", "ai_draft_email", "is_suppressed"],
                known_id=row["hubspot_contact_id"],
            )
            stats[f"contacts_{contact_action}"] += 1

            existing_draft = (existing_contact_props.get("ai_draft_email") or "").strip()
            if existing_draft:
                stats["drafts_skipped"] += 1
            else:
                try:
                    draft = ai_drafter.generate_draft(
                        company_name=row["company_name"],
                        contact_name=row["contact_name"],
                        job_title=row["job_title"] or "",
                        signal_type=row["signal_type"],
                        why_now=row["why_now"] or "",
                    )
                    formatted_draft = format_draft_email(
                        draft.subject_line, draft.email_body
                    )
                    client.upsert_object(
                        object_type="contacts",
                        key_property="email",
                        key_value=row["work_email"],
                        properties={"ai_draft_email": formatted_draft},
                        read_properties=["email", "ai_draft_email"],
                        known_id=contact_id,
                    )
                    stats["drafts_generated"] += 1
                except Exception as exc:
                    if not _is_transient_gemini_error(exc):
                        raise
                    stats["drafts_deferred_503"] += 1
                    print(
                        f"  [WARN] Gemini transient error for {row['clay_row_id']} "
                        "after 3 retries; deferring draft to next sync."
                    )

            deal_name = f"[ComplyPulse] - {row['company_name']}"
            deal_props = {
                "dealname": deal_name,
                "pipeline": HUBSPOT_PIPELINE_ID,
                "dealstage": HUBSPOT_DEAL_STAGE_ID,
            }
            deal_id, _, deal_action = client.upsert_object(
                object_type="deals",
                key_property="dealname",
                key_value=deal_name,
                properties=deal_props,
                read_properties=["dealname", "dealstage", "reply_intent"],
                known_id=row["hubspot_deal_id"],
            )
            stats[f"deals_{deal_action}"] += 1

            client.associate("companies", company_id, "contacts", contact_id)
            client.associate("contacts", contact_id, "deals", deal_id)
            client.associate("companies", company_id, "deals", deal_id)

            with conn:
                conn.execute(
                    """
                    UPDATE accounts
                    SET hubspot_company_id = ?, hubspot_deal_id = ?
                    WHERE account_id = ?
                    """,
                    (company_id, deal_id, row["account_id"]),
                )
                conn.execute(
                    """
                    UPDATE contacts
                    SET hubspot_contact_id = ?
                    WHERE contact_id = ?
                    """,
                    (contact_id, row["contact_id"]),
                )

            print(
                f"Synced {row['clay_row_id']} ({row['company_domain']}, "
                f"{mask_email(row['work_email'])}) -> "
                f"Company={company_id}, Contact={contact_id}, Deal={deal_id}"
            )

        return stats
    finally:
        conn.close()


def sync_state_from_hubspot(
    db_path: Path = SQLITE_DB_PATH,
    hubspot_client: HubSpotClient | None = None,
) -> dict[str, int]:
    """Pull latest is_suppressed, reply_intent, and dealstage from HubSpot into SQLite."""
    client = hubspot_client or HubSpotClient()
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT
                a.account_id, a.hubspot_deal_id,
                c.contact_id, c.hubspot_contact_id
            FROM accounts a
            JOIN contacts c ON a.account_id = c.account_id
            WHERE a.review_status = 'approved'
              AND c.hubspot_contact_id IS NOT NULL
            """
        ).fetchall()

        contacts_checked = 0
        suppressed_updated = 0
        replies_synced = 0

        for row in rows:
            contacts_checked += 1
            contact_obj = client.get_object(
                "contacts",
                row["hubspot_contact_id"],
                ["email", "is_suppressed"],
            )
            is_suppressed = False
            if contact_obj is not None:
                raw_supp = contact_obj.get("properties", {}).get("is_suppressed")
                is_suppressed = str(raw_supp).strip().lower() in {"true", "1", "yes"}

            reply_intent = ""
            dealstage = ""
            if row["hubspot_deal_id"]:
                deal_obj = client.get_object(
                    "deals",
                    row["hubspot_deal_id"],
                    ["reply_intent", "dealstage"],
                )
                if deal_obj is not None:
                    deal_props = deal_obj.get("properties", {})
                    reply_intent = (deal_props.get("reply_intent") or "").strip()
                    dealstage = (deal_props.get("dealstage") or "").strip()

            if reply_intent == "Unsubscribe":
                is_suppressed = True

            with conn:
                conn.execute(
                    "UPDATE contacts SET is_suppressed = ? WHERE contact_id = ?",
                    (1 if is_suppressed else 0, row["contact_id"]),
                )
                if is_suppressed:
                    suppressed_updated += 1

                if reply_intent:
                    event_id = f"hs_sync_{row['hubspot_deal_id']}_{reply_intent}"
                    reply_id = f"rep_{uuid.uuid5(uuid.NAMESPACE_DNS, event_id).hex[:16]}"
                    meeting_booked = 1 if dealstage == "appointmentscheduled" else 0
                    conn.execute(
                        """
                        INSERT INTO replies (
                            reply_id, event_id, contact_id, intent,
                            meeting_booked, summary
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        ON CONFLICT(event_id) DO UPDATE SET
                            intent = excluded.intent,
                            meeting_booked = excluded.meeting_booked
                        """,
                        (
                            reply_id,
                            event_id,
                            row["contact_id"],
                            reply_intent,
                            meeting_booked,
                            f"Synced from HubSpot Deal {row['hubspot_deal_id']}",
                        ),
                    )
                    replies_synced += 1

        return {
            "contacts_checked": contacts_checked,
            "suppressed_contacts": suppressed_updated,
            "replies_synced": replies_synced,
        }
    finally:
        conn.close()


def main() -> None:
    """CLI entrypoint for HubSpot CRM sync."""
    parser = argparse.ArgumentParser(description="ComplyPulse Idempotent HubSpot Sync")
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Optional limit on number of approved accounts to sync",
    )
    args = parser.parse_args()
    summary = sync_approved_accounts(limit=args.limit)
    print("HubSpot Sync Summary:")
    for key, value in summary.items():
        print(f"  {key}: {value}")


if __name__ == "__main__":
    main()
