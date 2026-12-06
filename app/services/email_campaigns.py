"""Durable, individually addressed SMTP campaigns. Never retry ambiguous SMTP sends."""
import asyncio
import logging
from datetime import datetime, time, timedelta, timezone
from email.headerregistry import Address
from html.parser import HTMLParser
import smtplib
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, union_all, update

from app.core.config import settings
from app.core.database import session_factory
from app.email_campaign_schemas import Audience, CampaignPreview
from app.models.models import (
    ConversationMessage, EmailCampaign, EmailDelivery, ProductActivity, RefreshToken, TeamMessage, User,
)
from app.schemas import EMAIL_PATTERN
from app.services import mailer

logger = logging.getLogger(__name__)
MAX_RECIPIENTS = 50_000
PREVIEW_TTL = timedelta(hours=1)


def configured():
    return bool(settings.smtp_user and settings.smtp_password and settings.smtp_from)


def deliverable(email):
    # Bot-only accounts can have a synthetic address; never mail those domains.
    value = (email or "").strip().lower()
    if not EMAIL_PATTERN.fullmatch(value) or len(value) > 320:
        return False
    try:
        Address(addr_spec=value)
    except ValueError:
        return False
    domain = value.rsplit("@", 1)[-1]
    return not (domain in {"localhost", "telegram.local"} or domain.endswith((".invalid", ".local", ".localhost")))


class PlainText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "head"}:
            self.hidden += 1
        if tag in {"br", "p", "div", "li", "tr", "h1", "h2", "h3"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style", "head"}:
            self.hidden = max(0, self.hidden - 1)
        if tag in {"p", "div", "li", "tr"}:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def plain_text(html):
    parser = PlainText()
    parser.feed(html)
    return "".join(parser.parts).strip() or "Please view the HTML version of this message."


def recipient_query(filters: Audience, now: datetime):
    query = select(User.id, User.email, User.created_at).where(User.is_active.is_(True))
    if filters.id_from is not None:
        query = query.where(User.id >= filters.id_from)
    if filters.id_to is not None:
        query = query.where(User.id <= filters.id_to)
    zone = ZoneInfo(filters.timezone)
    if filters.registered_from:
        query = query.where(User.created_at >= datetime.combine(filters.registered_from, time.min, zone))
    if filters.registered_to:
        query = query.where(User.created_at < datetime.combine(filters.registered_to + timedelta(days=1), time.min, zone))
    if filters.inactive_days:
        # Explicit actions, user-authored messages and session activity. Automated
        # reminders, assistant replies and background synchronization do not count.
        sources = union_all(
            select(ProductActivity.user_id, ProductActivity.created_at.label("stamp")),
            select(ConversationMessage.user_id, ConversationMessage.created_at).where(ConversationMessage.role == "user"),
            select(TeamMessage.user_id, TeamMessage.created_at).where(TeamMessage.role == "user"),
            select(RefreshToken.user_id, RefreshToken.created_at),
        ).subquery()
        last = select(sources.c.user_id, func.max(sources.c.stamp).label("stamp")).group_by(sources.c.user_id).subquery()
        query = query.outerjoin(last, last.c.user_id == User.id).where(
            func.greatest(User.created_at, last.c.stamp) <= now - timedelta(days=filters.inactive_days))
    return query.order_by(User.id)


async def preview(session, author, payload: CampaignPreview):
    # Bound work before decrypting all contacts; refuse rather than silently truncate.
    rows = (await session.execute(recipient_query(payload.audience, datetime.now(timezone.utc)).limit(MAX_RECIPIENTS + 1))).all()
    if len(rows) > MAX_RECIPIENTS:
        raise ValueError("Уточните фильтры: не более 50 000 получателей.")
    recipients, seen = [], set()
    for row in rows:
        key = row.email.strip().lower()
        if deliverable(key) and key not in seen:
            seen.add(key)
            recipients.append(row)
    campaign = EmailCampaign(
        created_by=author.id, subject=payload.subject, html=payload.html,
        audience=payload.audience.model_dump(mode="json"), recipient_count=len(recipients),
    )
    session.add(campaign)
    await session.flush()
    session.add_all([EmailDelivery(campaign_id=campaign.id, user_id=row.id, email=row.email) for row in recipients])
    await session.commit()
    return {
        "id": campaign.id, "recipients": len(recipients),
        "sample": [{"id": row.id, "email": row.email, "registered_at": row.created_at} for row in recipients[:50]],
        "sample_limit": 50,
    }


async def history(session):
    counts = select(
        EmailDelivery.campaign_id, EmailDelivery.status, func.count().label("n"),
    ).group_by(EmailDelivery.campaign_id, EmailDelivery.status).subquery()
    campaigns = (await session.scalars(
        select(EmailCampaign).where(EmailCampaign.queued_at.is_not(None)).order_by(EmailCampaign.queued_at.desc()).limit(20)
    )).all()
    if not campaigns:
        return []
    statuses = (await session.execute(select(counts).where(counts.c.campaign_id.in_([c.id for c in campaigns])))).all()
    output = []
    for campaign in campaigns:
        state = {row.status: row.n for row in statuses if row.campaign_id == campaign.id}
        removed = campaign.recipient_count - sum(state.values())
        if removed:
            state["skipped"] = state.get("skipped", 0) + removed
        output.append({
            "id": campaign.id, "subject": campaign.subject, "queued_at": campaign.queued_at,
            "recipients": campaign.recipient_count, "counts": state,
        })
    return output


async def process_one():
    async with session_factory() as session:
        # A terminated process may have handed its message to SMTP already.
        # Mark stale claims uncertain; never automatically resend them.
        await session.execute(update(EmailDelivery).where(
            EmailDelivery.status == "sending",
            EmailDelivery.updated_at < datetime.now(timezone.utc) - timedelta(minutes=5),
        ).values(status="unknown", updated_at=func.now()))
        delivery = await session.scalar(select(EmailDelivery).where(
            EmailDelivery.status == "pending",
        ).order_by(EmailDelivery.id).with_for_update(skip_locked=True).limit(1))
        if delivery is None:
            await session.commit()
            return False
        user = await session.get(User, delivery.user_id)
        campaign = await session.get(EmailCampaign, delivery.campaign_id)
        # Recheck disabled/deleted accounts and address changes after preview.
        if user is None or not user.is_active or user.email != delivery.email or not deliverable(delivery.email):
            delivery.status = "skipped"
            await session.commit()
            return True
        delivery.status = "sending"
        delivery.updated_at = datetime.now(timezone.utc)
        await session.commit()  # Persist the claim before any external side effect.
        outcome = "sent"
        try:
            await mailer.send_email(delivery.email, campaign.subject, plain_text(campaign.html), campaign.html)
        except (smtplib.SMTPRecipientsRefused, smtplib.SMTPAuthenticationError,
                smtplib.SMTPSenderRefused, smtplib.SMTPDataError):
            outcome = "failed"
        except Exception:
            # Even a timeout can follow SMTP acceptance. Do not retry or log
            # provider exceptions, which can include addresses and message bodies.
            logger.warning("Email campaign delivery outcome uncertain")
            outcome = "unknown"
        delivery.status = outcome
        delivery.updated_at = datetime.now(timezone.utc)
        await session.commit()
        return True


async def run_loop():
    while True:
        try:
            if configured():
                worked = await process_one()
                await asyncio.sleep(1 if worked else 5)
            else:
                await asyncio.sleep(30)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error("Email campaign worker failed")
            await asyncio.sleep(5)
