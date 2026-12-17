"""Stateless-safe FastAPI reply triage webhook service for Render Free Tier."""

from __future__ import annotations

import hmac
import os
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import FastAPI, Header, HTTPException, Request
from pydantic import BaseModel, Field

from src.config import (
    DRY_RUN,
    GEMINI_MODEL,
    SCHEMA_SQL_PATH,
    SQLITE_DB_PATH,
    WEBHOOK_SECRET,
)
from src.pipeline.cleaner_enricher import init_db
from src.pipeline.hubspot_sync import HubSpotClient, mask_email
from src.webhook.classifier import ReplyClassifier
from src.webhook.notifier import WebhookNotifier


class WebhookReplyPayload(BaseModel):
    """Inbound simulated prospect reply payload."""

    event_id: str = Field(..., min_length=1)
    sender_email: str = Field(..., min_length=3)
    subject: str = ""
    reply_body: str = Field(..., min_length=1)
    received_at: str | None = None


def _resolve_db_path(app_instance: FastAPI) -> Path:
    """Resolve SQLite database path from app state or config."""
    state_path = getattr(app_instance.state, "db_path", None)
    if state_path is not None:
        return Path(state_path)
    env_path = os.getenv("SQLITE_DB_PATH")
    if env_path:
        return Path(env_path)
    return SQLITE_DB_PATH


def _resolve_dry_run(app_instance: FastAPI) -> bool:
    """Resolve DRY_RUN flag from app state, environment, or config."""
    state_val = getattr(app_instance.state, "dry_run", None)
    if state_val is not None:
        return bool(state_val)
    env_val = os.getenv("DRY_RUN")
    if env_val is not None:
        return env_val.strip().lower() in {"1", "true", "yes"}
    return DRY_RUN


def _resolve_webhook_secret(app_instance: FastAPI) -> str:
    """Resolve WEBHOOK_SECRET from app state, environment, or config."""
    state_val = getattr(app_instance.state, "webhook_secret", None)
    if state_val is not None:
        return str(state_val)
    env_val = os.getenv("WEBHOOK_SECRET")
    if env_val is not None:
        return env_val
    return WEBHOOK_SECRET


def _map_target_deal_stage(
    intent: str,
    meeting_booked: bool,
    current_dealstage: str = "qualifiedtobuy",
) -> str:
    """Map classification intent and meeting_booked to HubSpot Deal stage."""
    if intent == "Positive":
        return "appointmentscheduled" if meeting_booked else "presentationscheduled"
    if intent == "Objection":
        return "qualifiedtobuy"
    if intent == "Out_of_Office":
        return current_dealstage or "qualifiedtobuy"
    if intent == "Unsubscribe":
        return "closedlost"
    return current_dealstage or "qualifiedtobuy"


def _first_association_id(contact_obj: dict[str, Any], assoc_type: str) -> str | None:
    """Extract the first associated HubSpot object ID from a Contact payload."""
    results = (
        contact_obj.get("associations", {})
        .get(assoc_type, {})
        .get("results", [])
    )
    if not results:
        return None
    return str(results[0]["id"])


@asynccontextmanager
async def lifespan(app_instance: FastAPI) -> AsyncIterator[None]:
    """Initialize SQLite schema on startup for Render ephemeral disk safety."""
    db_path = _resolve_db_path(app_instance)
    conn = init_db(db_path=db_path, schema_path=SCHEMA_SQL_PATH)
    conn.close()
    yield


app = FastAPI(
    title="ComplyPulse Cloud Reply Triage Webhook",
    version="1.0.0",
    lifespan=lifespan,
)


@app.get("/health")
def health(request: Request) -> dict[str, Any]:
    """Health check endpoint for Render cold-start warm-up."""
    return {
        "status": "ok",
        "dry_run": _resolve_dry_run(request.app),
        "model": GEMINI_MODEL,
    }


@app.post("/webhook/reply")
def handle_reply_webhook(
    payload: WebhookReplyPayload,
    request: Request,
    x_webhook_secret: str | None = Header(default=None, alias="X-Webhook-Secret"),
) -> dict[str, Any]:
    """Authenticate, deduplicate, classify, mutate HubSpot, and alert."""
    expected_secret = _resolve_webhook_secret(request.app).strip()
    if not expected_secret or not x_webhook_secret or not hmac.compare_digest(
        x_webhook_secret, expected_secret
    ):
        raise HTTPException(status_code=401, detail="Unauthorized")

    db_path = _resolve_db_path(request.app)
    conn = init_db(db_path=db_path, schema_path=SCHEMA_SQL_PATH)
    try:
        existing = conn.execute(
            "SELECT 1 FROM webhook_events WHERE event_id = ? LIMIT 1",
            (payload.event_id,),
        ).fetchone()
        if existing is not None:
            return {
                "status": "duplicate_ignored",
                "event_id": payload.event_id,
            }

        classifier: ReplyClassifier = (
            getattr(request.app.state, "classifier", None) or ReplyClassifier()
        )
        notifier: WebhookNotifier = (
            getattr(request.app.state, "notifier", None) or WebhookNotifier()
        )
        dry_run = _resolve_dry_run(request.app)

        classification = classifier.classify_reply(
            subject=payload.subject,
            reply_body=payload.reply_body,
            sender_email=payload.sender_email,
        )
        target_stage = _map_target_deal_stage(
            intent=classification.intent,
            meeting_booked=classification.meeting_booked,
        )

        if dry_run:
            masked = mask_email(payload.sender_email)
            print(
                f"[DRY_RUN] event_id={payload.event_id} sender={masked} "
                f"intent={classification.intent} meeting_booked={classification.meeting_booked} "
                f"target_stage={target_stage} summary={classification.summary}"
            )
            notifier.send_triage_alert(
                sender_email=payload.sender_email,
                company_context="DRY_RUN_PREVIEW",
                intent=classification.intent,
                meeting_booked=classification.meeting_booked,
                confidence_score=classification.confidence_score,
                target_deal_stage=target_stage,
                summary=classification.summary,
                dry_run=True,
            )
            return {
                "status": "dry_run",
                "event_id": payload.event_id,
                "sender_masked": masked,
                "intent": classification.intent,
                "meeting_booked": classification.meeting_booked,
                "confidence_score": classification.confidence_score,
                "target_deal_stage": target_stage,
                "summary": classification.summary,
            }

        hs_client: HubSpotClient = (
            getattr(request.app.state, "hubspot_client", None) or HubSpotClient()
        )
        contact_match = hs_client.search_object(
            object_type="contacts",
            key_property="email",
            key_value=payload.sender_email,
            properties=["email", "firstname", "lastname", "is_suppressed"],
        )

        if contact_match is None:
            with conn:
                conn.execute(
                    "INSERT OR IGNORE INTO webhook_events (event_id, sender_email) VALUES (?, ?)",
                    (payload.event_id, mask_email(payload.sender_email)),
                )
            notifier.send_triage_alert(
                sender_email=payload.sender_email,
                company_context="Unknown Sender (Not in HubSpot)",
                intent=classification.intent,
                meeting_booked=classification.meeting_booked,
                confidence_score=classification.confidence_score,
                target_deal_stage="untracked",
                summary=classification.summary,
                dry_run=False,
            )
            return {
                "status": "unknown_sender",
                "event_id": payload.event_id,
                "sender_masked": mask_email(payload.sender_email),
            }

        contact_id = str(contact_match["id"])
        contact_full = hs_client.get_object(
            object_type="contacts",
            object_id=contact_id,
            properties=["email", "is_suppressed"],
            associations=["deals", "companies"],
        ) or contact_match

        deal_id = _first_association_id(contact_full, "deals")
        company_id = _first_association_id(contact_full, "companies")

        company_context = f"Contact {contact_id}"
        if company_id:
            company_obj = hs_client.get_object("companies", company_id, ["name", "domain"])
            if company_obj is not None:
                c_name = company_obj.get("properties", {}).get("name") or company_id
                company_context = str(c_name)

        final_stage = target_stage
        if deal_id:
            current_stage = "qualifiedtobuy"
            if classification.intent == "Out_of_Office":
                deal_obj = hs_client.get_object("deals", deal_id, ["dealstage", "dealname"])
                if deal_obj is not None:
                    current_stage = (
                        deal_obj.get("properties", {}).get("dealstage") or "qualifiedtobuy"
                    )
            final_stage = _map_target_deal_stage(
                intent=classification.intent,
                meeting_booked=classification.meeting_booked,
                current_dealstage=current_stage,
            )
            hs_client.patch_object(
                "deals",
                deal_id,
                {
                    "dealstage": final_stage,
                    "reply_intent": classification.intent,
                },
            )

        if classification.intent == "Unsubscribe":
            hs_client.patch_object("contacts", contact_id, {"is_suppressed": "true"})

        with conn:
            conn.execute(
                "INSERT OR IGNORE INTO webhook_events (event_id, sender_email) VALUES (?, ?)",
                (payload.event_id, mask_email(payload.sender_email)),
            )

        notifier.send_triage_alert(
            sender_email=payload.sender_email,
            company_context=company_context,
            intent=classification.intent,
            meeting_booked=classification.meeting_booked,
            confidence_score=classification.confidence_score,
            target_deal_stage=final_stage,
            summary=classification.summary,
            dry_run=False,
        )

        return {
            "status": "processed",
            "event_id": payload.event_id,
            "contact_id": contact_id,
            "deal_id": deal_id,
            "intent": classification.intent,
            "meeting_booked": classification.meeting_booked,
            "confidence_score": classification.confidence_score,
            "target_deal_stage": final_stage,
            "summary": classification.summary,
        }
    finally:
        conn.close()
