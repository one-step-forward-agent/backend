import logging
from datetime import date, datetime
from typing import Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_bot
from app.api.routes import chat_with_file, handle_quick_reply, limit_assistant, limit_uploads, save_question_answer
from app.core import lang
from app.core.config import settings
from app.core.database import get_session
from app.models.models import Notification, User
from app.schemas import (
    AssistantQuickReply,
    BotAckRequest,
    BotChatRequest,
    BotGroupChatRequest,
    BotCheckinRequest,
    BotClaimRequest,
    BotCompleteRequest,
    BotEditRequest,
    BotRatingRequest,
    QuestionAnswerRequest,
    BotTopicRequest,
    BotRemoveRequest,
    BotLinkRequest,
    BotSnoozeRequest,
    BotUndoRequest,
    DraftCalendars,
    MoveToDayRequest,
    ReminderSettingsRead,
    ReminderSettingsUpdate,
    TeamTaskAcceptance,
)
from app.services import chat, reminders, tasks, usage
from app.services.integrations.service import user_timezone

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/internal/bot", tags=["bot"], dependencies=[Depends(require_bot)], include_in_schema=False)


async def _user_by_chat(session: AsyncSession, chat_id: int) -> User:
    user = await session.scalar(select(User).where(User.telegram_chat_id == chat_id))
    if not user:
        raise HTTPException(status_code=404, detail="Telegram chat is not linked")
    usage.identify(user.id)
    # The bot speaks the language chosen on the site
    lang.current.set(user.language or "ru")
    return user


@router.post("/link")
async def link(payload: BotLinkRequest, session: AsyncSession = Depends(get_session)):
    user = await reminders.link_chat(session, payload.code, payload.chat_id, payload.username)
    if not user:
        raise HTTPException(status_code=404, detail="Link code is invalid or expired")
    return profile(user)


def profile(user: User) -> dict:
    return {
        "email": user.email,
        "name": user.name,
        "timezone": user_timezone(user),
        "today": datetime.now(tasks.local_tz(user)).date().isoformat(),
        "app_url": settings.public_app_url or None,
        "language": user.language or "ru",
    }


@router.get("/users/{chat_id}")
async def get_user(chat_id: int, session: AsyncSession = Depends(get_session)):
    return profile(await _user_by_chat(session, chat_id))


@router.post("/chat/{chat_id}")
async def chat_message(chat_id: int, payload: BotChatRequest, session: AsyncSession = Depends(get_session)):
    user = await _user_by_chat(session, chat_id)
    from app.services.guided_assistant import REFINE

    if not chat.command(payload.text) and not REFINE.fullmatch(payload.text.strip()):
        await limit_assistant(session, user, payload.text)
    try:
        return await chat.handle_message(session, user, payload.text, channel="telegram")
    except chat.AssistantUnavailable:
        raise HTTPException(status_code=503, detail="Assistant is unavailable") from None


@router.post("/chat/{chat_id}/quick-reply")
async def chat_quick_reply(chat_id: int, payload: AssistantQuickReply, session: AsyncSession = Depends(get_session)):
    user = await _user_by_chat(session, chat_id)
    await limit_assistant(session, user)
    return await handle_quick_reply(session, user, payload, channel="telegram")


@router.post("/group-chat/{chat_id}")
async def group_chat_message(chat_id: int, payload: BotGroupChatRequest, session: AsyncSession = Depends(get_session)):
    # chat_id is the sender's private Telegram id, never the group's id or a mentioned username.
    user = await _user_by_chat(session, chat_id)
    await limit_assistant(session, user, payload.text)
    try:
        return await chat.handle_message(session, user, payload.text, channel="telegram", group_context=payload.context)
    except chat.AssistantUnavailable:
        raise HTTPException(status_code=503, detail="Assistant is unavailable") from None


@router.post("/group-chat/{chat_id}/photos")
async def group_chat_photos(
    chat_id: int,
    files: list[UploadFile] = File(..., min_length=1, max_length=6),
    text: str = Form(..., min_length=1, max_length=10000),
    context: str = Form(..., min_length=2, max_length=24000),
    session: AsyncSession = Depends(get_session),
):
    from app.services import group_context

    user = await _user_by_chat(session, chat_id)
    limit_uploads(user)
    await limit_assistant(session, user, text)
    photos = []
    remaining = group_context.MAX_BYTES
    for file in files:
        data = await file.read(remaining + 1)
        remaining -= len(data)
        if remaining < 0:
            raise HTTPException(status_code=413, detail=lang.tr("Фото превышают 20 МБ", "Photos exceed 20 MB"))
        photos.append((file.filename or "", data))
    try:
        enriched = await group_context.with_photos(context, photos)
    except group_context.GroupPhotoError as error:
        raise HTTPException(status_code=422, detail=str(error)) from None
    try:
        return await chat.handle_message(session, user, text, channel="telegram", group_context=enriched)
    except chat.AssistantUnavailable:
        raise HTTPException(status_code=503, detail="Assistant is unavailable") from None


@router.post("/chat/{chat_id}/file")
async def chat_file(chat_id: int, file: UploadFile = File(...), text: str = Form(default="", max_length=50000), session: AsyncSession = Depends(get_session)):
    """A document or photo sent to the bot: read and answered exactly as on the site."""
    return await chat_with_file(session, await _user_by_chat(session, chat_id), file, text, channel="telegram")


@router.post("/chat/{chat_id}/messages/{message_id}/rating")
async def chat_rating(chat_id: int, message_id: int, payload: BotRatingRequest, session: AsyncSession = Depends(get_session)):
    user = await _user_by_chat(session, chat_id)
    try:
        return await chat.rate(session, user, message_id, payload.value)
    except LookupError:
        raise HTTPException(status_code=404, detail="Message not found") from None


@router.post("/chat/{chat_id}/questions/{question_id}/answer")
async def chat_question_answer(chat_id: int, question_id: int, payload: QuestionAnswerRequest, session: AsyncSession = Depends(get_session)):
    """A button, the user's own words or «Пропустить» under a hypothesis question in Telegram."""
    return await save_question_answer(session, await _user_by_chat(session, chat_id), question_id, payload, "telegram")


@router.post("/chat/{chat_id}/topic")
async def chat_topic(chat_id: int, payload: BotTopicRequest, session: AsyncSession = Depends(get_session)):
    """"Обсудить" under advice in Telegram: the recommendation becomes the topic, as in the web chat."""
    from app.services import insights

    user = await _user_by_chat(session, chat_id)
    items = await insights.recommendations(session, user)
    if payload.index >= len(items):
        raise HTTPException(status_code=404, detail="Recommendation not found")
    item = items[payload.index]
    return await chat.remember_topic(session, user, item["title"], item["text"])


@router.get("/chat/{chat_id}/agenda/{scope}")
async def chat_agenda(chat_id: int, scope: Literal["today", "tomorrow", "week"], mark: bool = False, session: AsyncSession = Depends(get_session)):
    """`mark`: the checklist «Отметить выполненные» — for today it starts with the unticked tasks of the last days."""
    return await chat.agenda(session, await _user_by_chat(session, chat_id), scope, mark)


@router.post("/chat/{chat_id}/undo")
async def chat_undo(chat_id: int, payload: BotUndoRequest, session: AsyncSession = Depends(get_session)):
    user = await _user_by_chat(session, chat_id)
    return {"deleted": await chat.undo(session, user, payload.event_ids)}


@router.post("/chat/{chat_id}/reminders/{reminder_id}/cancel")
async def chat_cancel_reminder(chat_id: int, reminder_id: int, session: AsyncSession = Depends(get_session)):
    user = await _user_by_chat(session, chat_id)
    try:
        return await chat.cancel_reminder(session, user, reminder_id)
    except LookupError:
        raise HTTPException(status_code=404, detail="Напоминание уже пришло или отменено") from None


@router.post("/chat/{chat_id}/drafts/{draft_id}/edit")
async def draft_edit(chat_id: int, draft_id: int, payload: BotEditRequest, session: AsyncSession = Depends(get_session)):
    user = await _user_by_chat(session, chat_id)
    try:
        return await chat.begin_edit(session, user, draft_id, payload.index, payload.field)
    except chat.DraftNotFound:
        raise HTTPException(status_code=410, detail="Draft is gone") from None


@router.post("/chat/{chat_id}/drafts/{draft_id}/remove")
async def draft_remove(chat_id: int, draft_id: int, payload: BotRemoveRequest, session: AsyncSession = Depends(get_session)):
    user = await _user_by_chat(session, chat_id)
    try:
        return await chat.remove_item(session, user, draft_id, payload.index)
    except chat.DraftNotFound:
        raise HTTPException(status_code=410, detail="Draft is gone") from None


@router.get("/chat/{chat_id}/drafts/{draft_id}")
async def draft_show(chat_id: int, draft_id: int, session: AsyncSession = Depends(get_session)):
    user = await _user_by_chat(session, chat_id)
    try:
        draft = await chat.get_draft(session, user, draft_id)
    except chat.DraftNotFound:
        raise HTTPException(status_code=410, detail="Draft is gone") from None
    if draft.awaiting:
        draft.awaiting = None
        await session.commit()
    return chat.proposal(draft, tasks.local_tz(user))


@router.post("/chat/{chat_id}/drafts/{draft_id}/calendars")
async def draft_calendars(chat_id: int, draft_id: int, payload: DraftCalendars, session: AsyncSession = Depends(get_session)):
    user = await _user_by_chat(session, chat_id)
    try:
        return await chat.set_calendars(session, user, draft_id, payload.calendars)
    except chat.DraftNotFound:
        raise HTTPException(status_code=410, detail="Draft is gone") from None
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from None


@router.post("/chat/{chat_id}/drafts/{draft_id}/confirm")
async def draft_confirm(chat_id: int, draft_id: int, scope: Literal["one", "following", "all"] = "one", session: AsyncSession = Depends(get_session)):
    user = await _user_by_chat(session, chat_id)
    try:
        return await chat.confirm_draft(session, user, draft_id, scope)
    except chat.DraftNotFound:
        raise HTTPException(status_code=410, detail="Draft is gone") from None


@router.post("/chat/{chat_id}/drafts/{draft_id}/cancel")
async def draft_cancel(chat_id: int, draft_id: int, session: AsyncSession = Depends(get_session)):
    user = await _user_by_chat(session, chat_id)
    try:
        return await chat.cancel_draft(session, user, draft_id)
    except chat.DraftNotFound:
        raise HTTPException(status_code=410, detail="Draft is gone") from None


@router.get("/chat/{chat_id}/events/{event_id}")
async def event_show(chat_id: int, event_id: int, session: AsyncSession = Depends(get_session)):
    user = await _user_by_chat(session, chat_id)
    try:
        return chat.event_view(await chat.own_event(session, user, event_id), tasks.local_tz(user))
    except LookupError:
        raise HTTPException(status_code=404, detail="Event not found") from None


@router.post("/chat/{chat_id}/events/{event_id}/move")
async def event_move(chat_id: int, event_id: int, payload: MoveToDayRequest, session: AsyncSession = Depends(get_session)):
    user = await _user_by_chat(session, chat_id)
    try:
        return await chat.move_event(session, user, event_id, payload.date)
    except LookupError:
        raise HTTPException(status_code=410, detail="Event is gone") from None


@router.post("/chat/{chat_id}/events/{event_id}/move-date")
async def event_move_date(chat_id: int, event_id: int, session: AsyncSession = Depends(get_session)):
    """"✍️ Написать дату": the next message is the task's new day."""
    user = await _user_by_chat(session, chat_id)
    try:
        return await chat.begin_move(session, user, event_id)
    except LookupError:
        raise HTTPException(status_code=410, detail="Event is gone") from None


@router.post("/chat/{chat_id}/events/{event_id}/complete")
async def complete(chat_id: int, event_id: int, payload: BotCompleteRequest, session: AsyncSession = Depends(get_session)):
    user = await _user_by_chat(session, chat_id)
    from app.services import teams
    try:
        event = await tasks.set_completed(session, user, event_id, payload.completed)
    except teams.TeamError as error:
        raise HTTPException(status_code=409, detail=str(error)) from None
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")
    result = chat.event_view(event, tasks.local_tz(user))
    result["team_task"] = (await tasks.team_execution(session, user, [event])).get(event.id)
    return result


@router.get("/chat/{chat_id}/stats")
async def stats(chat_id: int, days: int = 7, session: AsyncSession = Depends(get_session)):
    user = await _user_by_chat(session, chat_id)
    return await tasks.daily_stats(session, user, min(max(days, 1), 31))


@router.post("/unlink/{chat_id}")
async def unlink(chat_id: int, session: AsyncSession = Depends(get_session)):
    user = await _user_by_chat(session, chat_id)
    user.telegram_chat_id = None
    user.telegram_username = None
    user.telegram_linked_at = None
    await session.commit()
    return {"status": "unlinked"}


@router.get("/users/{chat_id}/reminder-settings")
async def get_settings(chat_id: int, session: AsyncSession = Depends(get_session)):
    user = await _user_by_chat(session, chat_id)
    reminder_settings = await reminders.get_settings(session, user)
    await session.commit()
    return {"email": user.email, "settings": ReminderSettingsRead.model_validate(reminder_settings)}


@router.patch("/users/{chat_id}/reminder-settings")
async def update_settings(chat_id: int, payload: ReminderSettingsUpdate, session: AsyncSession = Depends(get_session)):
    user = await _user_by_chat(session, chat_id)
    reminder_settings = await reminders.get_settings(session, user)
    reminders.apply_settings(reminder_settings, payload.model_dump(exclude_unset=True))
    await session.commit()
    await session.refresh(reminder_settings)
    return {"email": user.email, "settings": ReminderSettingsRead.model_validate(reminder_settings)}


@router.post("/notifications/claim")
async def claim(payload: BotClaimRequest, session: AsyncSession = Depends(get_session)):
    return await reminders.claim(session, payload.limit)


@router.post("/notifications/{notification_id}/ack")
async def ack(notification_id: int, payload: BotAckRequest, session: AsyncSession = Depends(get_session)):
    notification = await session.get(Notification, notification_id)
    if not notification:
        raise HTTPException(status_code=404, detail="Notification not found")
    await reminders.acknowledge(session, notification, payload.ok, payload.error, payload.chat_unreachable)
    return {"status": notification.status}


@router.get("/notifications/{notification_id}/file")
async def notification_file(notification_id: int, session: AsyncSession = Depends(get_session)):
    """The file a reminder brings ("пришли этот файл в 21:00"): the bot sends it with the reminder's text."""
    notification = await session.get(Notification, notification_id)
    path = reminders.reminder_file(notification) if notification else None
    if not path:
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(path, filename=str(notification.payload["file"].get("name") or path.name))


@router.post("/notifications/{notification_id}/snooze")
async def snooze(notification_id: int, payload: BotSnoozeRequest, session: AsyncSession = Depends(get_session)):
    notification = await session.get(Notification, notification_id)
    user = await session.get(User, notification.user_id) if notification else None
    if not notification or not user or user.telegram_chat_id != payload.chat_id:
        raise HTTPException(status_code=404, detail="Notification not found")
    copy = await reminders.snooze(session, notification, payload.minutes)
    return {"scheduled_for": copy.scheduled_for}


@router.post("/notifications/{notification_id}/checkin")
async def checkin_action(notification_id: int, payload: BotCheckinRequest, session: AsyncSession = Depends(get_session)):
    notification = await session.get(Notification, notification_id)
    user = await session.get(User, notification.user_id) if notification else None
    # The midday check-in and the evening summary both offer to move tasks
    if not notification or notification.kind not in ("checkin", "evening") or not user or user.telegram_chat_id != payload.chat_id:
        raise HTTPException(status_code=404, detail="Notification not found")
    data = notification.payload or {}
    if payload.action == "ok" or not data.get("event_ids"):
        return {"moved": 0, "target_label": data.get("target_label")}
    moved = await tasks.move_events(session, user, data["event_ids"], date.fromisoformat(data["target"]))
    notification.payload = {**data, "event_ids": []}
    await session.commit()
    return {"moved": moved, "target_label": data.get("target_label")}


@router.post("/chat/{chat_id}/friend-tasks/{task_id}/{action}")
async def friend_task_action(
    chat_id: int,
    task_id: int,
    action: Literal["accept", "reject", "block", "start", "cancel", "check_on", "check_off"],
    session: AsyncSession = Depends(get_session),
):
    """A button under a friend's task in Telegram: the card comes back as it is now."""
    from app.services import friends

    user = await _user_by_chat(session, chat_id)
    try:
        return await friends.act(session, user, task_id, action)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from None
    except friends.FriendError as error:
        raise HTTPException(status_code=409, detail=str(error)) from None


@router.post("/chat/{chat_id}/friends/{friend_id}/{decision}")
async def friend_invite_answer(chat_id: int, friend_id: int, decision: Literal["accept", "decline"], session: AsyncSession = Depends(get_session)):
    from app.services import friends

    user = await _user_by_chat(session, chat_id)
    try:
        return await friends.answer_invite(session, user, friend_id, decision == "accept")
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from None


@router.post("/chat/{chat_id}/team-tasks/{task_id}/{action}")
async def team_task_action(
    chat_id: int, task_id: int, action: Literal["accept", "reject", "start", "done", "check_on", "check_off"], payload: TeamTaskAcceptance | None = None, session: AsyncSession = Depends(get_session)
):
    """A button under a team's task in Telegram: the card comes back as it is now."""
    from app.services import teams

    user = await _user_by_chat(session, chat_id)
    try:
        return await teams.act(session, user, task_id, action, payload.day if payload else None, payload.start_time if payload else None, payload.day_offset if payload else None)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from None
    except teams.TeamError as error:
        raise HTTPException(status_code=409, detail=str(error)) from None


@router.post("/chat/{chat_id}/send-drafts/{draft_id}/{action}")
async def send_draft_action(chat_id: int, draft_id: int, action: Literal["send", "cancel"], session: AsyncSession = Depends(get_session)):
    """«Отправить» / «Отмена» under a draft of a task or reminder for a friend or team member: the card as it is now."""
    from app.api.friends import draft_answer
    from app.services import send_drafts

    user = await _user_by_chat(session, chat_id)
    return await draft_answer((send_drafts.send if action == "send" else send_drafts.cancel)(session, user, draft_id))
