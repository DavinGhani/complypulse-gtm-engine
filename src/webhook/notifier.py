"""Discord and Slack alert notifier with dry-run mode and bounded retries."""

from __future__ import annotations

import json
import time
from typing import Any

import requests

from src.config import DRY_RUN, SLACK_OR_DISCORD_WEBHOOK_URL
from src.pipeline.hubspot_sync import MAX_RETRIES, mask_email

INTENT_COLORS: dict[str, int] = {
    "Positive_Meeting": 0x2ECC71,
    "Positive": 0x3498DB,
    "Objection": 0xF39C12,
    "Out_of_Office": 0x95A5A6,
    "Unsubscribe": 0xE74C3C,
    "unknown_sender": 0x7F8C8D,
}


def _is_discord_webhook(url: str) -> bool:
    """Return True if the webhook URL targets Discord."""
    lowered = (url or "").lower()
    return "discord.com/api/webhooks" in lowered or "discordapp.com/api/webhooks" in lowered


def build_alert_payload(
    webhook_url: str,
    sender_email: str,
    company_context: str,
    intent: str,
    meeting_booked: bool,
    confidence_score: float,
    target_deal_stage: str,
    summary: str,
) -> dict[str, Any]:
    """Build a Discord embed payload or Slack text payload with masked PII."""
    masked_sender = mask_email(sender_email)
    if _is_discord_webhook(webhook_url):
        color_key = "Positive_Meeting" if (intent == "Positive" and meeting_booked) else intent
        color = INTENT_COLORS.get(color_key, 0x3498DB)
        return {
            "embeds": [
                {
                    "title": f"ComplyPulse Reply Triage: {intent}",
                    "description": summary,
                    "color": color,
                    "fields": [
                        {"name": "Sender", "value": masked_sender, "inline": True},
                        {"name": "Company / Deal", "value": company_context, "inline": True},
                        {"name": "Intent", "value": intent, "inline": True},
                        {"name": "Meeting Booked", "value": str(meeting_booked), "inline": True},
                        {"name": "Confidence", "value": f"{confidence_score:.2f}", "inline": True},
                        {"name": "Target Deal Stage", "value": target_deal_stage, "inline": True},
                    ],
                }
            ]
        }

    return {
        "text": (
            f"*ComplyPulse Reply Triage: {intent}*\n"
            f"• *Sender:* {masked_sender}\n"
            f"• *Company / Deal:* {company_context}\n"
            f"• *Meeting Booked:* {meeting_booked} | *Confidence:* {confidence_score:.2f}\n"
            f"• *Target Deal Stage:* `{target_deal_stage}`\n"
            f"• *Summary:* {summary}"
        )
    }


class WebhookNotifier:
    """Dispatches sanitized triage alerts to Discord or Slack with bounded retries."""

    def __init__(
        self,
        webhook_url: str = SLACK_OR_DISCORD_WEBHOOK_URL,
        dry_run: bool = DRY_RUN,
        session: requests.Session | None = None,
    ) -> None:
        self.webhook_url = (webhook_url or "").strip()
        self.dry_run = dry_run
        self.session = session or requests.Session()

    def send_triage_alert(
        self,
        sender_email: str,
        company_context: str,
        intent: str,
        meeting_booked: bool,
        confidence_score: float,
        target_deal_stage: str,
        summary: str,
        dry_run: bool | None = None,
    ) -> dict[str, Any]:
        """Send a triage alert or log sanitized preview when dry_run is enabled."""
        is_dry_run = self.dry_run if dry_run is None else dry_run
        payload = build_alert_payload(
            webhook_url=self.webhook_url,
            sender_email=sender_email,
            company_context=company_context,
            intent=intent,
            meeting_booked=meeting_booked,
            confidence_score=confidence_score,
            target_deal_stage=target_deal_stage,
            summary=summary,
        )

        if is_dry_run:
            print(f"[DRY_RUN ALERT PREVIEW]\n{json.dumps(payload, indent=2)}")
            return {"status": "dry_run_preview", "payload": payload}

        if not self.webhook_url or "xxxxxxxx" in self.webhook_url:
            print("[WARN] SLACK_OR_DISCORD_WEBHOOK_URL not configured; skipping alert.")
            return {"status": "skipped_no_webhook_url"}

        last_exc: Exception | None = None
        for attempt in range(MAX_RETRIES):
            try:
                resp = self.session.post(self.webhook_url, json=payload, timeout=15)
                if resp.status_code not in {429, 500, 502, 503, 504}:
                    resp.raise_for_status()
                    return {"status": "sent", "status_code": resp.status_code}
                if attempt < MAX_RETRIES - 1:
                    retry_after = resp.headers.get("Retry-After")
                    delay = float(retry_after) if retry_after else float(2**attempt)
                    time.sleep(delay)
                else:
                    resp.raise_for_status()
            except (requests.Timeout, requests.ConnectionError) as exc:
                last_exc = exc
                if attempt >= MAX_RETRIES - 1:
                    raise
                time.sleep(float(2**attempt))

        if last_exc is not None:
            raise last_exc
        return {"status": "sent"}
