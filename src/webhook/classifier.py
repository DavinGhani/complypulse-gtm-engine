"""Gemini structured-output reply intent classifier and PII masking."""

from __future__ import annotations

import json
import time
from typing import Any, Literal

from google import genai
from google.genai import types
from pydantic import BaseModel, Field

from src.config import GEMINI_API_KEY, GEMINI_MODEL
from src.pipeline.hubspot_sync import (
    MAX_RETRIES,
    _is_transient_gemini_error,
    mask_email,
)


class ReplyClassificationResult(BaseModel):
    """Structured output schema for inbound prospect reply triage."""

    intent: Literal["Positive", "Objection", "Out_of_Office", "Unsubscribe"] = Field(
        ...,
        description="Primary intent category of the prospect reply",
    )
    meeting_booked: bool = Field(
        ...,
        description=(
            "True only when the sender confirms/books a specific meeting or asks "
            "to lock in an agreed calendar slot"
        ),
    )
    confidence_score: float = Field(
        ...,
        ge=0.0,
        le=1.0,
        description="Model confidence score between 0.0 and 1.0",
    )
    summary: str = Field(
        ...,
        description="Concise 1-2 sentence English summary without fabricating facts",
    )


class ReplyClassifier:
    """Reply intent classifier backed by gemini-3.5-flash-lite."""

    def __init__(
        self,
        api_key: str = GEMINI_API_KEY,
        model: str = GEMINI_MODEL,
        client: Any | None = None,
    ) -> None:
        if client is None and not api_key:
            raise ValueError("GEMINI_API_KEY is required for reply classification.")
        self.model = model
        self.client = client or genai.Client(api_key=api_key)

    def classify_reply(
        self,
        subject: str,
        reply_body: str,
        sender_email: str = "",
    ) -> ReplyClassificationResult:
        """Classify a prospect reply into intent, meeting_booked, confidence, and summary."""
        prompt = (
            "You are a B2B Revenue Operations reply triage assistant for ComplyPulse "
            "(SOC 2 & ISO 27001 compliance automation).\n"
            "Classify the inbound prospect email reply below.\n\n"
            f"Sender (masked): {mask_email(sender_email)}\n"
            f"Subject: {subject}\n"
            f"Reply Body:\n{reply_body}\n\n"
            "Rules:\n"
            "1. intent must be one of: Positive, Objection, Out_of_Office, Unsubscribe.\n"
            "2. meeting_booked is True ONLY if the sender confirms/books a specific "
            "meeting or asks to lock in an agreed calendar slot.\n"
            "3. summary must be 1-2 concise English sentences grounded strictly in "
            "the reply text without fabricating unstated facts."
        )

        last_exc: Exception | None = None
        for attempt in range(MAX_RETRIES):
            try:
                response = self.client.models.generate_content(
                    model=self.model,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        temperature=0.2,
                        response_mime_type="application/json",
                        response_schema=ReplyClassificationResult,
                    ),
                )
                parsed = getattr(response, "parsed", None)
                if isinstance(parsed, ReplyClassificationResult):
                    result = parsed
                else:
                    data = json.loads(response.text)
                    result = ReplyClassificationResult(**data)

                bounded_conf = min(1.0, max(0.0, float(result.confidence_score)))
                return ReplyClassificationResult(
                    intent=result.intent,
                    meeting_booked=bool(result.meeting_booked),
                    confidence_score=bounded_conf,
                    summary=result.summary.strip(),
                )
            except Exception as exc:
                last_exc = exc
                if not _is_transient_gemini_error(exc) or attempt >= MAX_RETRIES - 1:
                    raise
                time.sleep(float(5 * (attempt + 1)))

        assert last_exc is not None
        raise last_exc
