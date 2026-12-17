"""Unit tests for the FastAPI cloud reply triage webhook service."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from src.pipeline.hubspot_sync import ALLOWED_HUBSPOT_PROPERTIES, HubSpotClient
from src.webhook.app import app
from src.webhook.classifier import ReplyClassificationResult
from src.webhook.notifier import WebhookNotifier


class FakeClassifier:
    """Deterministic mock for ReplyClassifier."""

    def __init__(self, result: ReplyClassificationResult) -> None:
        self.result = result
        self.calls: int = 0

    def classify_reply(
        self,
        subject: str,
        reply_body: str,
        sender_email: str = "",
    ) -> ReplyClassificationResult:
        self.calls += 1
        return self.result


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
    """In-memory HubSpot session with Contact/Deal/Company associations."""

    def __init__(self, seed_contact: bool = True) -> None:
        self.headers: dict[str, str] = {}
        self.patch_calls: list[tuple[str, str, dict[str, Any]]] = []
        self.objects: dict[str, dict[str, dict[str, Any]]] = {
            "companies": {"101": {"name": "Xendit", "domain": "xendit.co"}},
            "deals": {"301": {"dealname": "[ComplyPulse] - Xendit", "dealstage": "qualifiedtobuy"}},
            "contacts": {},
        }
        if seed_contact:
            self.objects["contacts"]["201"] = {
                "email": "raka.pratama@xendit.co",
                "firstname": "Raka",
                "lastname": "Pratama",
                "is_suppressed": "false",
            }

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

        if method == "GET":
            oid = parts[4]
            if oid not in self.objects[obj_type]:
                return FakeResponse(404, {})
            payload: dict[str, Any] = {
                "id": oid,
                "properties": self.objects[obj_type][oid],
            }
            if obj_type == "contacts" and params and "associations" in params:
                payload["associations"] = {
                    "deals": {"results": [{"id": "301"}]},
                    "companies": {"results": [{"id": "101"}]},
                }
            return FakeResponse(200, payload)

        if method == "PATCH":
            oid = parts[4]
            props = dict(json["properties"])
            for key in props:
                assert key in ALLOWED_HUBSPOT_PROPERTIES
            self.objects[obj_type][oid].update(props)
            self.patch_calls.append((obj_type, oid, props))
            return FakeResponse(200, {"id": oid, "properties": self.objects[obj_type][oid]})

        raise AssertionError(f"Unhandled request: {method} {url}")


class FakeNotifierSession:
    """Captures Discord/Slack webhook POST calls without hitting the network."""

    def __init__(self) -> None:
        self.posts: list[tuple[str, dict[str, Any]]] = []

    def post(self, url: str, json: dict[str, Any], timeout: int = 15) -> FakeResponse:
        self.posts.append((url, json))
        return FakeResponse(204, {})


def _configure_app(
    tmp_path: Path,
    dry_run: bool = False,
    webhook_secret: str = "super-secret-token",
    classifier_result: ReplyClassificationResult | None = None,
    seed_contact: bool = True,
) -> tuple[FakeClassifier, FakeHubSpotSession, FakeNotifierSession, Path]:
    db_path = tmp_path / "webhook_test.db"
    result = classifier_result or ReplyClassificationResult(
        intent="Positive",
        meeting_booked=True,
        confidence_score=0.95,
        summary="Prospect confirmed a walkthrough on Thursday at 10:00 AM WIB.",
    )
    fake_classifier = FakeClassifier(result)
    fake_hs_session = FakeHubSpotSession(seed_contact=seed_contact)
    fake_notifier_session = FakeNotifierSession()

    app.state.db_path = db_path
    app.state.dry_run = dry_run
    app.state.webhook_secret = webhook_secret
    app.state.classifier = fake_classifier
    app.state.hubspot_client = HubSpotClient(
        access_token="pat-test", session=fake_hs_session  # type: ignore[arg-type]
    )
    app.state.notifier = WebhookNotifier(
        webhook_url="https://discord.com/api/webhooks/123/abc",
        dry_run=dry_run,
        session=fake_notifier_session,  # type: ignore[arg-type]
    )
    return fake_classifier, fake_hs_session, fake_notifier_session, db_path


def test_health_endpoint_returns_ok(tmp_path: Path) -> None:
    """GET /health returns 200 OK with model and dry_run status."""
    _configure_app(tmp_path, dry_run=True)
    with TestClient(app) as client:
        resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["dry_run"] is True
    assert body["model"] == "gemini-3.5-flash-lite"


def test_webhook_auth_fail_closed_401(tmp_path: Path) -> None:
    """POST /webhook/reply returns 401 when X-Webhook-Secret is missing, wrong, or unset."""
    payload = {
        "event_id": "evt-auth-1",
        "sender_email": "raka.pratama@xendit.co",
        "subject": "Re: Audit",
        "reply_body": "Sounds good",
    }

    _configure_app(tmp_path, webhook_secret="valid-secret")
    with TestClient(app) as client:
        assert client.post("/webhook/reply", json=payload).status_code == 401
        assert (
            client.post(
                "/webhook/reply",
                json=payload,
                headers={"X-Webhook-Secret": "wrong-secret"},
            ).status_code
            == 401
        )

    _configure_app(tmp_path, webhook_secret="")
    with TestClient(app) as client:
        assert (
            client.post(
                "/webhook/reply",
                json=payload,
                headers={"X-Webhook-Secret": ""},
            ).status_code
            == 401
        )


def test_duplicate_event_id_ignored(tmp_path: Path) -> None:
    """Replaying the same event_id returns duplicate_ignored without external calls."""
    classifier, hs_session, notifier_session, _ = _configure_app(tmp_path, dry_run=False)
    payload = {
        "event_id": "evt-dup-001",
        "sender_email": "raka.pratama@xendit.co",
        "subject": "Re: Audit",
        "reply_body": "Let's meet Thursday at 10am.",
    }
    headers = {"X-Webhook-Secret": "super-secret-token"}

    with TestClient(app) as client:
        first = client.post("/webhook/reply", json=payload, headers=headers)
        second = client.post("/webhook/reply", json=payload, headers=headers)

    assert first.status_code == 200
    assert first.json()["status"] == "processed"
    assert second.status_code == 200
    assert second.json() == {"status": "duplicate_ignored", "event_id": "evt-dup-001"}
    assert classifier.calls == 1
    assert len(notifier_session.posts) == 1
    assert len(hs_session.patch_calls) == 1


def test_dry_run_skips_hubspot_discord_and_event_lock(tmp_path: Path, capsys: Any) -> None:
    """DRY_RUN=true classifies and logs masked PII without mutating CRM or locking event_id."""
    classifier, hs_session, notifier_session, db_path = _configure_app(
        tmp_path, dry_run=True
    )
    payload = {
        "event_id": "evt-dry-001",
        "sender_email": "raka.pratama@xendit.co",
        "subject": "Re: Audit",
        "reply_body": "Let's lock in Thursday at 10 AM.",
    }
    headers = {"X-Webhook-Secret": "super-secret-token"}

    with TestClient(app) as client:
        resp = client.post("/webhook/reply", json=payload, headers=headers)

    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "dry_run"
    assert data["sender_masked"] == "r***@xendit.co"
    assert data["target_deal_stage"] == "appointmentscheduled"
    assert classifier.calls == 1
    assert len(hs_session.patch_calls) == 0
    assert len(notifier_session.posts) == 0

    captured = capsys.readouterr().out
    assert "raka.pratama@xendit.co" not in captured
    assert "r***@xendit.co" in captured

    conn = sqlite3.connect(db_path)
    locked = conn.execute("SELECT COUNT(*) FROM webhook_events").fetchone()[0]
    conn.close()
    assert locked == 0


def test_unsubscribe_patches_deal_and_suppresses_contact(tmp_path: Path) -> None:
    """Unsubscribe sets Deal closedlost/Unsubscribe, Contact is_suppressed=true, and alerts."""
    _, hs_session, notifier_session, _ = _configure_app(
        tmp_path,
        dry_run=False,
        classifier_result=ReplyClassificationResult(
            intent="Unsubscribe",
            meeting_booked=False,
            confidence_score=0.99,
            summary="Prospect requested removal from future outreach.",
        ),
    )
    payload = {
        "event_id": "evt-unsub-001",
        "sender_email": "raka.pratama@xendit.co",
        "subject": "Re: Audit",
        "reply_body": "Please unsubscribe me.",
    }
    headers = {"X-Webhook-Secret": "super-secret-token"}

    with TestClient(app) as client:
        resp = client.post("/webhook/reply", json=payload, headers=headers)

    assert resp.status_code == 200
    assert resp.json()["target_deal_stage"] == "closedlost"
    assert ("deals", "301", {"dealstage": "closedlost", "reply_intent": "Unsubscribe"}) in hs_session.patch_calls
    assert ("contacts", "201", {"is_suppressed": "true"}) in hs_session.patch_calls
    assert len(notifier_session.posts) == 1


def test_positive_meeting_booked_patches_appointmentscheduled(tmp_path: Path) -> None:
    """Positive + meeting_booked=True updates Deal to appointmentscheduled."""
    _, hs_session, notifier_session, _ = _configure_app(
        tmp_path,
        dry_run=False,
        classifier_result=ReplyClassificationResult(
            intent="Positive",
            meeting_booked=True,
            confidence_score=0.94,
            summary="Prospect confirmed Thursday 10 AM slot.",
        ),
    )
    payload = {
        "event_id": "evt-pos-001",
        "sender_email": "raka.pratama@xendit.co",
        "subject": "Re: Audit",
        "reply_body": "Thursday 10 AM works great, send the invite.",
    }
    headers = {"X-Webhook-Secret": "super-secret-token"}

    with TestClient(app) as client:
        resp = client.post("/webhook/reply", json=payload, headers=headers)

    assert resp.status_code == 200
    assert resp.json()["target_deal_stage"] == "appointmentscheduled"
    assert (
        "deals",
        "301",
        {"dealstage": "appointmentscheduled", "reply_intent": "Positive"},
    ) in hs_session.patch_calls
    assert len(notifier_session.posts) == 1


def test_unknown_sender_handled_gracefully_without_fk_error(tmp_path: Path) -> None:
    """Unknown sender returns 200 unknown_sender without touching local contacts FK."""
    _, hs_session, notifier_session, db_path = _configure_app(
        tmp_path,
        dry_run=False,
        seed_contact=False,
    )
    payload = {
        "event_id": "evt-unknown-001",
        "sender_email": "stranger@unknowncorp.io",
        "subject": "Hello",
        "reply_body": "Who is this?",
    }
    headers = {"X-Webhook-Secret": "super-secret-token"}

    with TestClient(app) as client:
        resp = client.post("/webhook/reply", json=payload, headers=headers)

    assert resp.status_code == 200
    assert resp.json()["status"] == "unknown_sender"
    assert len(hs_session.patch_calls) == 0
    assert len(notifier_session.posts) == 1

    conn = sqlite3.connect(db_path)
    count = conn.execute("SELECT COUNT(*) FROM webhook_events").fetchone()[0]
    conn.close()
    assert count == 1
