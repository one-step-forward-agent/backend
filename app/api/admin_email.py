"""Admin-only email distribution. Preview freezes content and recipient addresses."""
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.admin import get_admin
from app.core import ratelimit
from app.core.database import get_session
from app.core.errors import said
from app.email_campaign_schemas import CampaignPreview, TestEmail
from app.models.models import EmailCampaign, EmailDelivery, User
from app.services import email_campaigns, mailer

router = APIRouter(prefix="/api/admin/email-campaigns", tags=["admin"])


def require_mail():
    if not email_campaigns.configured():
        raise HTTPException(503, "Отправка писем не настроена.")


@router.get("")
async def list_campaigns(user: User = Depends(get_admin), session: AsyncSession = Depends(get_session)):
    return {"configured": email_campaigns.configured(), "campaigns": await email_campaigns.history(session)}


@router.post("/test")
async def test_email(payload: TestEmail, request: Request, user: User = Depends(get_admin)):
    require_mail()
    if not email_campaigns.deliverable(payload.email):
        raise HTTPException(422, said(request, "Укажите действующий email."))
    ratelimit.hit(f"admin-email-test:{user.id}", 5, 60, said(request, "Подождите минуту перед следующим тестовым письмом."))
    try:
        await mailer.send_email(payload.email, payload.subject, email_campaigns.plain_text(payload.html), payload.html)
    except Exception:
        raise HTTPException(502, said(request, "Доставка не подтверждена. Проверьте тестовую почту перед повтором.")) from None
    return {"sent": True}


@router.post("/preview", status_code=201)
async def preview_campaign(payload: CampaignPreview, request: Request, user: User = Depends(get_admin), session: AsyncSession = Depends(get_session)):
    require_mail()
    ratelimit.hit(f"admin-email-preview:{user.id}", 10, 60, said(request, "Подождите минуту перед следующей проверкой получателей."))
    try:
        return await email_campaigns.preview(session, user, payload)
    except ValueError as error:
        raise HTTPException(422, said(request, str(error))) from None


@router.post("/{campaign_id}/send")
async def send_campaign(campaign_id: int, request: Request, user: User = Depends(get_admin), session: AsyncSession = Depends(get_session)):
    require_mail()
    campaign = await session.scalar(select(EmailCampaign).where(
        EmailCampaign.id == campaign_id, EmailCampaign.created_by == user.id,
    ).with_for_update())
    if campaign is None:
        raise HTTPException(404, said(request, "Рассылка не найдена."))
    if campaign.queued_at is None:
        if campaign.created_at < datetime.now(timezone.utc) - email_campaigns.PREVIEW_TTL:
            raise HTTPException(409, said(request, "Предпросмотр устарел. Проверьте получателей ещё раз."))
        if not campaign.recipient_count:
            raise HTTPException(409, said(request, "По этим условиям получателей нет."))
        campaign.queued_at = datetime.now(timezone.utc)
        await session.execute(update(EmailDelivery).where(
            EmailDelivery.campaign_id == campaign.id, EmailDelivery.status == "draft",
        ).values(status="pending"))
        await session.commit()
    # Repeating this request is safe, including after a lost HTTP response.
    return {"id": campaign.id, "recipients": campaign.recipient_count, "queued": True}
