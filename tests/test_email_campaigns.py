"""Email distribution against disposable PostgreSQL; all SMTP calls are mocked."""
import asyncio
import dataclasses
import smtplib
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from sqlalchemy import select, text, update

from app.core.database import session_factory
from app.email_campaign_schemas import Audience, EmailContent
from app.models.models import ConversationMessage, EmailCampaign, EmailDelivery, ProductActivity, RefreshToken, User
from app.services import email_campaigns, mailer
from tests.test_admin import account

BASE = "/api/admin/email-campaigns"
CONTENT = {"subject": "Hello from Deyla", "html": "<h1>Hello</h1><p>News &amp; updates</p>"}


@pytest.fixture
def smtp(monkeypatch):
    monkeypatch.setattr(email_campaigns, "settings", dataclasses.replace(
        email_campaigns.settings, smtp_user="sender@example.com", smtp_password="test-only", smtp_from="sender@example.com",
    ))
    send = AsyncMock()
    monkeypatch.setattr(mailer, "send_email", send)
    return send


async def users_at(stamps):
    async with session_factory() as session:
        users = [User(email=f"mail-{uuid.uuid4().hex}@example.com", created_at=stamp, is_active=True) for stamp in stamps]
        session.add_all(users)
        await session.commit()
        return users


def selection(users):
    return {"id_from": users[0].id, "id_to": users[-1].id, "timezone": "UTC"}


async def make_preview(client, headers, users):
    response = await client.post(BASE + "/preview", headers=headers, json={**CONTENT, "audience": selection(users)})
    assert response.status_code == 201, response.text
    return response.json()


@pytest.mark.parametrize("data", [
    {"id_from": 4, "id_to": 3}, {"id_from": 0}, {"inactive_days": 0},
    {"inactive_days": 36501}, {"timezone": "Not/AZone"},
    {"registered_from": "2026-02-02", "registered_to": "2026-02-01"},
    {"registered_to": "9999-12-31"}, {"unexpected": True},
])
def test_invalid_audience(data):
    with pytest.raises(ValidationError):
        Audience(**data)


@pytest.mark.parametrize("data", [
    {"subject": " "}, {"subject": "Injected\nBcc: other@example.com"},
    {"subject": "x" * 201}, {"html": " "}, {"html": "x" * 100001},
])
def test_invalid_content(data):
    with pytest.raises(ValidationError):
        EmailContent(**{**CONTENT, **data})


async def test_auth_and_admin_boundary(client, smtp):
    for method, path, body in [
        ("GET", BASE, None), ("POST", BASE + "/test", {**CONTENT, "email": "test@example.com"}),
        ("POST", BASE + "/preview", {**CONTENT, "audience": {}}), ("POST", BASE + "/1/send", None),
    ]:
        response = await client.request(method, path, json=body)
        assert response.status_code == 401
    headers, _ = await account(client, "mail-non-admin", admin=False)
    for method, path, body in [
        ("GET", BASE, None), ("POST", BASE + "/test", {**CONTENT, "email": "test@example.com"}),
        ("POST", BASE + "/preview", {**CONTENT, "audience": {}}), ("POST", BASE + "/1/send", None),
    ]:
        response = await client.request(method, path, headers=headers, json=body)
        assert response.status_code == 403
    smtp.assert_not_awaited()


async def test_id_dates_timezone_inclusive_and_combined():
    stamps = [datetime.fromisoformat(t) for t in [
        "2026-01-09T20:59:59+00:00", "2026-01-09T21:00:00+00:00",
        "2026-01-10T20:59:59+00:00", "2026-01-10T21:00:00+00:00",
    ]]
    users = await users_at(stamps)
    filters = Audience(**selection(users), registered_from="2026-01-10", registered_to="2026-01-10")
    filters.timezone = "Europe/Moscow"
    async with session_factory() as session:
        rows = (await session.execute(email_campaigns.recipient_query(filters, datetime.now(timezone.utc)))).all()
        assert [r.id for r in rows] == [users[1].id, users[2].id]
        filters.id_from = users[2].id
        rows = (await session.execute(email_campaigns.recipient_query(filters, datetime.now(timezone.utc)))).all()
        assert [r.id for r in rows] == [users[2].id]


async def test_inactivity_real_actions_and_registration_fallback():
    now = datetime.now(timezone.utc)
    users = await users_at([now - timedelta(days=30)] * 6 + [now - timedelta(days=2)])
    async with session_factory() as session:
        session.add(ProductActivity(user_id=users[1].id, kind="event_create", created_at=now - timedelta(days=1)))
        session.add(ConversationMessage(user_id=users[2].id, role="user", content="Hello", created_at=now - timedelta(days=1)))
        session.add(RefreshToken(jti=uuid.uuid4().hex, user_id=users[3].id, created_at=now - timedelta(days=1), expires_at=now + timedelta(days=1)))
        session.add(ConversationMessage(user_id=users[4].id, role="assistant", content="Background", created_at=now))
        users[5].is_active = False
        session.add(users[5])
        await session.commit()
        rows = (await session.execute(email_campaigns.recipient_query(Audience(**selection(users), inactive_days=7), now))).all()
        assert [r.id for r in rows] == [users[0].id, users[4].id]


async def test_test_send_html_and_sanitized_failures(client, smtp):
    headers, _ = await account(client, "mail-admin", admin=True)
    response = await client.post(BASE + "/test", headers=headers, json={**CONTENT, "email": "test@example.com"})
    assert response.status_code == 200
    smtp.assert_awaited_once_with("test@example.com", CONTENT["subject"], "Hello\nNews & updates", CONTENT["html"])
    smtp.side_effect = RuntimeError("private-address@example.com password=secret")
    response = await client.post(BASE + "/test", headers=headers, json={**CONTENT, "email": "test@example.com"})
    assert response.status_code == 502 and "private-address" not in response.text and "password" not in response.text
    assert (await client.post(BASE + "/test", headers=headers, json={**CONTENT, "email": "5@local.invalid"})).status_code == 422
    assert (await client.post(BASE + "/test", headers=headers, json={**CONTENT, "email": "bad\nBcc: other@example.com"})).status_code == 422


async def test_missing_smtp_fails_without_sending(client, monkeypatch, smtp):
    headers, _ = await account(client, "mail-admin", admin=True)
    monkeypatch.setattr(email_campaigns, "settings", dataclasses.replace(email_campaigns.settings, smtp_password=""))
    assert (await client.get(BASE, headers=headers)).json()["configured"] is False
    assert (await client.post(BASE + "/test", headers=headers, json={**CONTENT, "email": "test@example.com"})).status_code == 503
    assert (await client.post(BASE + "/preview", headers=headers, json={**CONTENT, "audience": {}})).status_code == 503
    smtp.assert_not_awaited()


async def test_snapshot_encryption_idempotency_ownership_and_delivery(client, smtp):
    headers, _ = await account(client, "mail-admin", admin=True)
    other, _ = await account(client, "mail-other-admin", admin=True)
    users = await users_at([datetime.now(timezone.utc)] * 2)
    result = await make_preview(client, headers, users)
    assert result["recipients"] == 2 and [p["id"] for p in result["sample"]] == [u.id for u in users]
    smtp.assert_not_awaited()
    campaign_id = result["id"]
    async with session_factory() as session:
        raw = (await session.execute(text("SELECT subject, html FROM email_campaigns WHERE id = :id"), {"id": campaign_id})).one()
        assert all(value.startswith("enc:v1:") for value in raw)
        raw_email = await session.scalar(text("SELECT email FROM email_deliveries WHERE campaign_id = :id LIMIT 1"), {"id": campaign_id})
        assert raw_email.startswith("enc:v1:")
    assert (await client.post(f"{BASE}/{campaign_id}/send", headers=other)).status_code == 404
    responses = await asyncio.gather(*[client.post(f"{BASE}/{campaign_id}/send", headers=headers) for _ in range(2)])
    assert all(r.status_code == 200 for r in responses)
    # A user joining after review is never added to this campaign.
    await users_at([datetime.now(timezone.utc)])
    await asyncio.gather(email_campaigns.process_one(), email_campaigns.process_one())
    assert smtp.await_count == 2
    assert {call.args[0] for call in smtp.await_args_list} == {u.email for u in users}
    await client.post(f"{BASE}/{campaign_id}/send", headers=headers)
    assert await email_campaigns.process_one() is False
    assert smtp.await_count == 2
    history = (await client.get(BASE, headers=headers)).json()
    item = next(c for c in history["campaigns"] if c["id"] == campaign_id)
    assert item["counts"] == {"sent": 2}


async def test_empty_expired_and_unusable_recipients(client, smtp):
    headers, _ = await account(client, "mail-admin", admin=True)
    users = await users_at([datetime.now(timezone.utc)] * 2)
    async with session_factory() as session:
        users[0].email = f"{uuid.uuid4().hex}@local.invalid"
        users[1].is_active = False
        session.add_all(users)
        await session.commit()
    result = await make_preview(client, headers, users)
    assert result["recipients"] == 0
    assert (await client.post(f"{BASE}/{result['id']}/send", headers=headers)).status_code == 409
    users = await users_at([datetime.now(timezone.utc)])
    result = await make_preview(client, headers, users)
    async with session_factory() as session:
        await session.execute(update(EmailCampaign).where(EmailCampaign.id == result["id"]).values(created_at=datetime.now(timezone.utc) - timedelta(hours=2)))
        await session.commit()
    assert (await client.post(f"{BASE}/{result['id']}/send", headers=headers)).status_code == 409


async def test_skips_address_changes_and_disabled_users(client, smtp):
    headers, _ = await account(client, "mail-admin", admin=True)
    users = await users_at([datetime.now(timezone.utc)] * 2)
    result = await make_preview(client, headers, users)
    await client.post(f"{BASE}/{result['id']}/send", headers=headers)
    async with session_factory() as session:
        users[0].email = f"changed-{uuid.uuid4().hex}@example.com"
        users[1].is_active = False
        session.add_all(users)
        await session.commit()
    assert await email_campaigns.process_one()
    assert await email_campaigns.process_one()
    smtp.assert_not_awaited()


@pytest.mark.parametrize("failure,expected", [
    (smtplib.SMTPRecipientsRefused({"test@example.com": (550, b"Rejected")}), "failed"),
    (TimeoutError("May already have been delivered"), "unknown"),
])
async def test_failures_are_not_retried_and_stale_claims_are_uncertain(client, smtp, failure, expected):
    headers, _ = await account(client, "mail-admin", admin=True)
    users = await users_at([datetime.now(timezone.utc)])
    result = await make_preview(client, headers, users)
    await client.post(f"{BASE}/{result['id']}/send", headers=headers)
    smtp.side_effect = failure
    assert await email_campaigns.process_one()
    assert await email_campaigns.process_one() is False
    smtp.assert_awaited_once()
    async with session_factory() as session:
        delivery = await session.scalar(select(EmailDelivery).where(EmailDelivery.campaign_id == result["id"]))
        assert delivery.status == expected
        delivery.status = "sending"
        delivery.updated_at = datetime.now(timezone.utc) - timedelta(minutes=10)
        await session.commit()
    assert await email_campaigns.process_one() is False
    async with session_factory() as session:
        delivery = await session.scalar(select(EmailDelivery).where(EmailDelivery.campaign_id == result["id"]))
        assert delivery.status == "unknown"
    smtp.assert_awaited_once()


async def test_audience_cap_and_deleted_account_status(client, smtp, monkeypatch):
    headers, _ = await account(client, "mail-admin", admin=True)
    users = await users_at([datetime.now(timezone.utc)] * 3)
    monkeypatch.setattr(email_campaigns, "MAX_RECIPIENTS", 2)
    response = await client.post(BASE + "/preview", headers=headers, json={**CONTENT, "audience": selection(users)})
    assert response.status_code == 422
    assert "50 000" in response.json()["detail"]
    monkeypatch.setattr(email_campaigns, "MAX_RECIPIENTS", 50000)
    result = await make_preview(client, headers, users)
    await client.post(f"{BASE}/{result['id']}/send", headers=headers)
    async with session_factory() as session:
        from sqlalchemy import delete
        await session.execute(delete(User).where(User.id.in_([u.id for u in users])))
        await session.commit()
    assert await email_campaigns.process_one() is False
    item = next(c for c in (await client.get(BASE, headers=headers)).json()["campaigns"] if c["id"] == result["id"])
    assert item["counts"] == {"skipped": 3}


async def test_mailer_builds_private_multipart_message(monkeypatch):
    messages = []
    monkeypatch.setattr(mailer, "settings", dataclasses.replace(mailer.settings, smtp_from="sender@example.com"))
    monkeypatch.setattr(mailer, "_send", messages.append)
    await mailer.send_email("only@example.com", CONTENT["subject"], "Hello", CONTENT["html"])
    message, = messages
    assert str(message["To"]) == "only@example.com"
    assert message["Cc"] is None and message["Bcc"] is None
    assert message.get_body(preferencelist=("html",)).get_content().strip() == CONTENT["html"]
    assert message.get_body(preferencelist=("plain",)).get_content().strip() == "Hello"


@pytest.mark.parametrize("address", ["not-an-email", "1@local.invalid", "a@telegram.local", "a@example.com>"])
def test_unusable_addresses(address):
    assert not email_campaigns.deliverable(address)
