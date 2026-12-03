import hashlib
import logging
import secrets
import shutil
import subprocess
from pathlib import Path
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from typing import Literal
from uuid import uuid4

import httpx
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, Response
from sqlalchemy import any_, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import ACCESS_COOKIE, REFRESH_COOKIE, get_current_user
from app.core import ratelimit
from app.core.config import settings
from app.core.database import get_session
from app.core.lang import tr
from app.models.models import Calendar, Event, EventFile, Integration, Tag, User
from app.schemas import (
    AssistantMemoryUpdate,
    AssistantConfirmation,
    AssistantMessage,
    AssistantQuickReply,
    AssistantResponse,
    CalendarCreate,
    CalendarRead,
    ChatRequest,
    ChatTopic,
    CompleteRequest,
    MoveToDayRequest,
    QuestionAnswerRequest,
    RatingRequest,
    UndoRequest,
    DraftCalendars,
    TravelOptionsSelection,
    DraftUpdate,
    EventCreate,
    EventRead,
    AssignmentOrigin,
    TeamTaskExecution,
    EventUpdate,
    MoveRequest,
    OnboardingProfile,
    TagCreate,
    TagRead,
    TagUpdate,
    UserRead,
    UserUpdate,
)
from app.services import chat, friends, insights, rewards, schedule_sharing, tasks, usage
from app.services.dates import valid_rrule
from app.services.ru import plural
from app.services.google_calendar import revoke_google_access
from app.services.events import default_calendar, google_provider, push_changes, push_new_events_to_google, remember_google_token
from app.services.integrations.google import google_event_body
from app.services.integrations.service import event_payload, integration_secrets

router = APIRouter(prefix="/api")
logger = logging.getLogger(__name__)

# Per-user limits on paid/heavy work (GigaChat requests, speech recognition, document parsing)
ASSISTANT_LIMIT, ASSISTANT_WINDOW = 60, 60 * 60
ASSISTANT_BURST, ASSISTANT_BURST_WINDOW = 8, 60
# The same text again and again is spam or a stuck client, not a conversation
ASSISTANT_REPEATS, ASSISTANT_REPEATS_WINDOW = 3, 10 * 60
UPLOAD_LIMIT, UPLOAD_WINDOW = 30, 60 * 60


def wait_text(seconds: int) -> str:
    minutes = max(1, round(seconds / 60))
    if minutes < 90:
        return f"{minutes} {plural(minutes, 'минуту', 'минуты', 'минут')}"
    hours = round(minutes / 60)
    return f"{hours} {plural(hours, 'час', 'часа', 'часов')}"


async def limit_assistant(session: AsyncSession, user: User, text: str | None = None) -> None:
    """Checks before a request that costs model tokens: a temporary pause for whoever uses the assistant excessively."""
    wait = await usage.blocked_for(session, user.id)
    if wait:
        raise HTTPException(
            status_code=429,
            detail=f"Лимит ассистента исчерпан, и это сообщение он не обработал. Отправьте его снова через {wait_text(wait)}. «Сегодня», «Завтра» и «Статистика» работают и сейчас.",
            headers={"Retry-After": str(wait)},
        )
    ratelimit.hit(f"assistant-burst:{user.id}", ASSISTANT_BURST, ASSISTANT_BURST_WINDOW, "Слишком часто — подождите минуту")
    if text:
        digest = hashlib.sha256(" ".join(text.lower().split()).encode()).hexdigest()[:16]
        ratelimit.hit(f"assistant-same:{user.id}:{digest}", ASSISTANT_REPEATS, ASSISTANT_REPEATS_WINDOW, "Это сообщение уже отправлено несколько раз — подождите немного")
    ratelimit.hit(f"assistant:{user.id}", ASSISTANT_LIMIT, ASSISTANT_WINDOW, "Слишком много запросов к ассистенту, попробуйте через час")


def limit_uploads(user: User) -> None:
    ratelimit.hit(f"uploads:{user.id}", UPLOAD_LIMIT, UPLOAD_WINDOW, "Слишком много файлов, попробуйте через час")
MAX_TAGS = tasks.MAX_TAGS
ALLOWED_EXTENSIONS = {"pdf", "doc", "docx", "xls", "xlsx", "png", "jpg", "jpeg"}
AUDIO_EXTENSIONS = {".webm", ".ogg", ".oga", ".opus", ".mp3", ".m4a", ".mp4", ".wav", ".aac"}


async def _owned_calendar(session: AsyncSession, user: User, calendar_id: int) -> Calendar:
    calendar = await session.get(Calendar, calendar_id)
    if not calendar or calendar.user_id != user.id:
        raise HTTPException(status_code=404, detail="Calendar not found")
    return calendar


async def _owned_event(session: AsyncSession, user: User, event_id: int) -> Event:
    event = await session.get(Event, event_id)
    if not event or event.user_id != user.id:
        raise HTTPException(status_code=404, detail="Event not found")
    return event


async def _owned_tag(session: AsyncSession, user: User, tag_id: int) -> Tag:
    tag = await session.get(Tag, tag_id)
    if not tag or tag.user_id != user.id:
        raise HTTPException(status_code=404, detail="Тег не найден")
    return tag


async def _owned_file(session: AsyncSession, user: User, file_id: int) -> EventFile:
    record = await session.get(EventFile, file_id)
    if not record:
        raise HTTPException(status_code=404, detail="File not found")
    await _owned_event(session, user, record.event_id)
    return record


@router.get("/me", response_model=UserRead)
async def current_user(user: User = Depends(get_current_user)):
    return user


@router.put("/me/assistant-memory", response_model=UserRead)
async def save_assistant_memory(payload: AssistantMemoryUpdate, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    from app.services import personalization

    await session.refresh(user, ["profile"], with_for_update=True)
    personalization.save(user, payload.notes)
    await session.commit()
    await session.refresh(user)
    return user


@router.patch("/me", response_model=UserRead)
async def update_current_user(payload: UserUpdate, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    for key, value in payload.model_dump(exclude_unset=True).items():
        # A switch is on or off: null leaves it as it is
        if key == "rewards_enabled" and value is None:
            continue
        setattr(user, key, value)
    await session.commit()
    await session.refresh(user)
    return user


@router.delete("/me", status_code=status.HTTP_204_NO_CONTENT)
async def delete_current_user(user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    """Delete the account and everything in it: events, files, chat, integrations. Google's access is revoked
    in the Google account too. The rows go by the database's ON DELETE CASCADE."""
    google = await session.scalar(select(Integration).where(Integration.user_id == user.id, Integration.provider == "google"))
    if google:
        # Revoking is a courtesy to the Google account: unreadable credentials must not keep the account alive
        try:
            await revoke_google_access(integration_secrets(google))
        except Exception:
            logger.exception("Could not revoke Google access while deleting user %s", user.id)
    event_ids = list(await session.scalars(select(Event.id).where(Event.user_id == user.id)))
    from app.services import completion
    await completion.cleanup(session, event_ids=event_ids)
    user_id = user.id
    await session.execute(delete(User).where(User.id == user.id))
    await session.commit()
    for event_id in event_ids:
        shutil.rmtree(settings.storage_path / "events" / str(event_id), ignore_errors=True)
    from app.services import kept_files

    # Voice messages and files waiting to be sent with reminders
    kept_files.remove_user(user_id)
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    response.delete_cookie(ACCESS_COOKIE)
    response.delete_cookie(REFRESH_COOKIE, path="/auth")
    return response


@router.put("/me/onboarding", response_model=UserRead)
async def save_onboarding(payload: OnboardingProfile, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    await session.refresh(user, ["profile"], with_for_update=True)
    user.profile = {**(user.profile or {}), **payload.model_dump()}
    if payload.timezone and not user.timezone:
        user.timezone = payload.timezone
    # Each sphere gets its tag: tasks tagged with it count towards the sphere's badges
    await tasks.tags_by_name(session, user, [sphere.get("name") for sphere in payload.spheres])
    await session.commit()
    await session.refresh(user)
    return user


@router.get("/calendars", response_model=list[CalendarRead])
async def list_calendars(user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    return list((await session.scalars(select(Calendar).where(Calendar.user_id == user.id).order_by(Calendar.id))).all())


@router.post("/calendars", response_model=CalendarRead, status_code=status.HTTP_201_CREATED)
async def create_calendar(payload: CalendarCreate, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    if payload.integration_id:
        integration = await session.get(Integration, payload.integration_id)
        if not integration or integration.user_id != user.id:
            raise HTTPException(status_code=404, detail="Integration not found for this user")
        if payload.provider != integration.provider:
            raise HTTPException(status_code=422, detail="Calendar provider does not match integration")
    calendar = Calendar(user_id=user.id, **payload.model_dump())
    session.add(calendar)
    await session.commit()
    await session.refresh(calendar)
    return calendar


@router.get("/calendars/{calendar_id}", response_model=CalendarRead)
async def get_calendar(calendar_id: int, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    return await _owned_calendar(session, user, calendar_id)


@router.post("/events", response_model=EventRead, status_code=status.HTTP_201_CREATED)
async def create_event(payload: EventCreate, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    if payload.end_at <= payload.start_at:
        raise HTTPException(status_code=422, detail="end_at must be later than start_at")
    values = payload.model_dump()
    try:
        await schedule_sharing.visibility_values(session, user, values)
    except friends.FriendError as error:
        raise HTTPException(status_code=422, detail=str(error)) from None
    calendar_id = values.pop("calendar_id")
    values["recurrence_rule"] = valid_rrule(values.get("recurrence_rule"))
    if payload.recurrence_rule and not values["recurrence_rule"]:
        raise HTTPException(status_code=422, detail="Invalid recurrence rule")
    values["tag_ids"] = await tasks.owned_tag_ids(session, user, values.get("tag_ids"))
    calendar = await _owned_calendar(session, user, calendar_id) if calendar_id else await default_calendar(session, user, payload.timezone)
    event = Event(calendar_id=calendar.id, user_id=user.id, **values)
    if event.recurrence_rule:
        tasks.align_to_rule(event)
    session.add(event)
    created = [event]
    if event.recurrence_rule:
        created += tasks.add_occurrences(session, event, datetime.now(event.start_at.tzinfo))
    await session.commit()
    await session.refresh(event)
    await push_new_events_to_google(session, user.id, created)
    return event


async def _read_events(session: AsyncSession, user: User, events: list[Event]) -> list[EventRead]:
    from app.services import goal_step_metadata

    origins = await tasks.assigned_origins(session, user, events)
    execution = await tasks.team_execution(session, user, events)
    notes = await goal_step_metadata.for_events(session, [event.id for event in events])
    results = []
    for event in events:
        saved = goal_step_metadata.decode(notes.get(event.id), event.title)
        results.append(EventRead.model_validate(event).model_copy(update={
            "assignment": AssignmentOrigin(**origins[event.id]) if event.id in origins else None,
            "team_task": TeamTaskExecution(**execution[event.id]) if event.id in execution else None,
            "description": goal_step_metadata.legacy_comment(event.description) if event.source == "assistant" else event.description,
            **goal_step_metadata.fields(event.title, event.location, saved.get("context"), saved.get("guidance")),
            **goal_step_metadata.itinerary_for(saved, event.start_at.astimezone(tasks.local_tz(user)),
                                               event.end_at.astimezone(tasks.local_tz(user)), event.all_day),
        }))
    return results


@router.get("/events", response_model=list[EventRead])
async def list_events(
    start: datetime | None = None,
    end: datetime | None = None,
    limit: int = 200,
    tag: int | None = None,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    from app.services import reminders
    await reminders.ensure_custom_events(session, user)
    query = select(Event).where(Event.user_id == user.id).order_by(Event.start_at).limit(min(max(limit, 1), 1000))
    if start is not None:
        query = query.where(Event.end_at >= start)
    if end is not None:
        query = query.where(Event.start_at < end)
    if tag is not None:
        query = query.where(tag == any_(Event.tag_ids))
    events = list((await session.scalars(query)).all())
    return await _read_events(session, user, events)


@router.get("/events/{event_id}", response_model=EventRead)
async def get_event(event_id: int, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    event = await _owned_event(session, user, event_id)
    return (await _read_events(session, user, [event]))[0]


@router.put("/events/{event_id}", response_model=EventRead)
async def update_event(event_id: int, payload: EventUpdate, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    event = await _owned_event(session, user, event_id)
    values = payload.model_dump(exclude_unset=True)
    try:
        await schedule_sharing.visibility_values(session, user, values, event)
    except friends.FriendError as error:
        raise HTTPException(status_code=422, detail=str(error)) from None
    if "tag_ids" in values:
        values["tag_ids"] = await tasks.owned_tag_ids(session, user, values["tag_ids"])
    if values.get("is_fixed") is None:
        values.pop("is_fixed", None)
    changes_repeat = "recurrence_rule" in values
    rule = valid_rrule(values.pop("recurrence_rule", None))
    if changes_repeat and payload.recurrence_rule and not rule:
        raise HTTPException(status_code=422, detail="Не получилось разобрать повтор")
    for key, value in values.items():
        setattr(event, key, value)
    if event.end_at <= event.start_at:
        raise HTTPException(status_code=422, detail="end_at must be later than start_at")
    await tasks.sync_assignment_schedule(session, user, event)
    if event.external_id:
        event.sync_status = "pending"
    created = []
    if changes_repeat and rule != event.recurrence_rule:
        created = await tasks.change_series(session, user, event, rule)
    await session.commit()
    await push_changes(session, user.id, [event])
    if created:
        await push_new_events_to_google(session, user.id, created)
    await session.refresh(event)
    return event


@router.delete("/events/{event_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_event(
    event_id: int,
    scope: Literal["one", "following", "all", "series"] = "one",
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """A repeated task: `scope` is just this day, this and the later ones ("series", as older apps call it) or all."""
    event = await _owned_event(session, user, event_id)
    await tasks.delete_tasks(session, user, [event], "following" if scope == "series" else scope)


@router.post("/events/{event_id}/complete", response_model=EventRead)
async def complete_event(event_id: int, payload: CompleteRequest, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    from app.services import teams
    try:
        event = await tasks.set_completed(session, user, event_id, payload.completed)
    except teams.TeamError as error:
        raise HTTPException(status_code=409, detail=str(error)) from None
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")
    return (await _read_events(session, user, [event]))[0]


@router.post("/events/move")
async def move_events(payload: MoveRequest, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    return {"moved": await tasks.move_events(session, user, payload.event_ids, payload.date)}


@router.get("/stats")
async def stats(days: int = 7, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    return await tasks.daily_stats(session, user, min(max(days, 1), 90))


@router.get("/stats/activity")
async def stats_activity(tag_id: int | None = None, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    return await tasks.activity(session, user, tag_id)


@router.get("/rewards")
async def rewards_progress(user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    return await rewards.progress(session, user)


@router.post("/rewards/celebration")
async def reward_celebration(user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    level = await rewards.observe_level(session, user, web=True)
    await session.commit()
    return {"level": level}


@router.get("/recommendations")
async def recommendations(
    scope: Literal["today", "week", "month"] = "today",
    day: date | None = None,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """Two recommendations for today, or scheduling advice for the calendar week or month around `day`."""
    return {"items": await insights.recommendations(session, user, scope, day)}


@router.get("/tags", response_model=list[TagRead])
async def list_tags(user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    return list(await session.scalars(select(Tag).where(Tag.user_id == user.id).order_by(Tag.id)))


async def _ensure_unique_tag(session: AsyncSession, user: User, name: str, exclude: int | None = None) -> None:
    # Names are encrypted at rest, so they are compared after loading
    for tag in await session.scalars(select(Tag).where(Tag.user_id == user.id)):
        if tag.id != exclude and tag.name.lower() == name.lower():
            raise HTTPException(status_code=409, detail="Такой тег уже есть")


@router.post("/tags", response_model=TagRead, status_code=status.HTTP_201_CREATED)
async def create_tag(payload: TagCreate, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    if await session.scalar(select(func.count()).select_from(Tag).where(Tag.user_id == user.id)) >= MAX_TAGS:
        raise HTTPException(status_code=422, detail=f"Можно создать не больше {MAX_TAGS} тегов")
    await _ensure_unique_tag(session, user, payload.name)
    tag = Tag(user_id=user.id, name=payload.name, color=payload.color, counts_progress=payload.counts_progress)
    session.add(tag)
    await session.commit()
    await session.refresh(tag)
    return tag


@router.patch("/tags/{tag_id}", response_model=TagRead)
async def update_tag(tag_id: int, payload: TagUpdate, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    tag = await _owned_tag(session, user, tag_id)
    if payload.name:
        await _ensure_unique_tag(session, user, payload.name, exclude=tag.id)
        tag.name = payload.name
    if payload.color:
        tag.color = payload.color
    if payload.counts_progress is not None:
        tag.counts_progress = payload.counts_progress
    await session.commit()
    await session.refresh(tag)
    return tag


@router.delete("/tags/{tag_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_tag(tag_id: int, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    tag = await _owned_tag(session, user, tag_id)
    await session.execute(update(Event).where(Event.user_id == user.id, tag.id == any_(Event.tag_ids)).values(tag_ids=func.array_remove(Event.tag_ids, tag.id)))
    await session.delete(tag)
    await session.commit()


@router.post("/assistant/chat")
async def assistant_chat(payload: ChatRequest, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    from app.services.guided_assistant import REFINE

    if not chat.command(payload.text) and not REFINE.fullmatch(payload.text.strip()):
        # Quick commands ("Сегодня", "Статистика") need no model and are never limited
        await limit_assistant(session, user, payload.text)
    try:
        return await chat.handle_message(session, user, payload.text, onboarding_planning=payload.onboarding_planning)
    except chat.AssistantUnavailable:
        raise HTTPException(status_code=503, detail="Временная ошибка — попробуйте ещё раз через минуту") from None


async def handle_quick_reply(session, user, payload: AssistantQuickReply, *, channel="web"):
    from app.services import assignment_context

    try:
        return await assignment_context.quick_reply(session, user, payload.message_id, payload.index, channel=channel)
    except LookupError:
        raise HTTPException(404, tr("Ответ не найден", "Reply not found")) from None
    except assignment_context.StaleChoice:
        raise HTTPException(409, tr("Эта подсказка устарела. Напишите новый запрос.", "This choice is no longer active. Start a new request.")) from None
    except chat.AssistantUnavailable:
        raise HTTPException(503, tr("Временная ошибка — попробуйте ещё раз через минуту", "Temporary error. Try again in a minute.")) from None


@router.post("/assistant/quick-reply")
async def assistant_quick_reply(payload: AssistantQuickReply, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    await limit_assistant(session, user)
    return await handle_quick_reply(session, user, payload)


@router.post("/assistant/topic")
async def assistant_topic(payload: ChatTopic, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    """Open the chat about a recommendation: it is kept as the assistant's message and as context for the reply."""
    return await chat.remember_topic(session, user, payload.title, payload.text)


@router.get("/assistant/agenda/{scope}")
async def assistant_agenda(scope: Literal["today", "tomorrow", "week"], mark: bool = False, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    """The same plan the bot shows under its buttons; mark=true shows it as a checklist."""
    return await chat.agenda(session, user, scope, mark=mark)


@router.post("/assistant/undo")
async def assistant_undo(payload: UndoRequest, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    """"Отменить" under a confirmed draft: removes the tasks it just created (as the bot's button does)."""
    return {"deleted": await chat.undo(session, user, payload.event_ids)}


@router.delete("/assistant/reminders/{reminder_id}")
async def assistant_cancel_reminder(reminder_id: int, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    """"Отменить" under a reminder the assistant set ("напомни через 10 минут …")."""
    try:
        return await chat.cancel_reminder(session, user, reminder_id)
    except LookupError:
        raise HTTPException(status_code=404, detail="Напоминание уже пришло или отменено") from None


@router.post("/assistant/events/{event_id}/move")
async def assistant_move(event_id: int, payload: MoveToDayRequest, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    """"Перенести" in the chat's list of tasks: the task gets the chosen day and keeps its time."""
    try:
        return await chat.move_event(session, user, event_id, payload.date)
    except LookupError:
        raise HTTPException(status_code=404, detail="Задача не найдена") from None


@router.post("/assistant/messages/{message_id}/rating")
async def rate_answer(message_id: int, payload: RatingRequest, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    """👍 / 👎 for an assistant answer (0 removes the rating)."""
    try:
        return await chat.rate(session, user, message_id, payload.value)
    except LookupError:
        raise HTTPException(status_code=404, detail="Сообщение не найдено") from None


@router.post("/assistant/questions/{question_id}/answer")
async def answer_question(question_id: int, payload: QuestionAnswerRequest, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    """The answer to a hypothesis question under a chat reply: a button, the user's own words or «Пропустить»."""
    return await save_question_answer(session, user, question_id, payload, "web")


async def save_question_answer(session: AsyncSession, user: User, question_id: int, payload: QuestionAnswerRequest, channel: str) -> dict:
    from app.services import research

    source = "skip" if payload.skip else "option" if payload.option else "text"
    try:
        reply = await research.record_answer(session, user, question_id, None if payload.skip else payload.option or payload.answer, source, channel, payload.message_id)
    except research.UnknownQuestion:
        raise HTTPException(status_code=404, detail=tr("Вопрос не найден", "Question not found")) from None
    await session.commit()
    return reply


@router.get("/assistant/history")
async def assistant_history(limit: int = 60, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    """The saved conversation (site and Telegram), oldest first."""
    return await chat.history(session, user, min(max(limit, 1), 200))


@router.delete("/assistant/history")
async def clear_assistant_history(user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    """Clear the chat (site and Telegram): the user and the assistant no longer see the messages."""
    return {"cleared": await chat.clear_history(session, user)}


@router.delete("/assistant/history")
async def clear_assistant_history(user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    """Clear the chat (site and Telegram): the user and the assistant no longer see the messages."""
    return {"cleared": await chat.clear_history(session, user)}


@router.put("/assistant/drafts/{draft_id}")
async def update_draft(draft_id: int, payload: DraftUpdate, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    try:
        return await chat.replace_items(session, user, draft_id, payload.items)
    except chat.DraftNotFound:
        raise HTTPException(status_code=404, detail="Черновик не найден") from None
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from None


@router.put("/assistant/drafts/{draft_id}/travel-options")
async def draft_travel_options(draft_id: int, payload: TravelOptionsSelection, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    try:
        return await chat.set_travel_options(session, user, draft_id, payload.model_dump())
    except chat.DraftNotFound:
        raise HTTPException(status_code=404, detail="Черновик не найден") from None
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@router.post("/assistant/drafts/{draft_id}/calendars")
async def draft_calendars(draft_id: int, payload: DraftCalendars, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    try:
        return await chat.set_calendars(session, user, draft_id, payload.calendars)
    except chat.DraftNotFound:
        raise HTTPException(status_code=404, detail="Черновик не найден") from None
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from None


@router.post("/assistant/drafts/{draft_id}/confirm")
async def confirm_draft(
    draft_id: int,
    scope: Literal["one", "following", "all"] = "one",
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """`scope`: for a deletion of a repeated task — just the chosen days, these and the later ones, or the whole series."""
    try:
        return await chat.confirm_draft(session, user, draft_id, scope)
    except chat.DraftNotFound:
        raise HTTPException(status_code=404, detail="Черновик не найден") from None


@router.delete("/assistant/drafts/{draft_id}")
async def cancel_draft(draft_id: int, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    try:
        return await chat.cancel_draft(session, user, draft_id)
    except chat.DraftNotFound:
        raise HTTPException(status_code=404, detail="Черновик не найден") from None


@router.post("/events/{event_id}/sync/google", response_model=EventRead)
async def sync_event_to_google(event_id: int, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    event = await _owned_event(session, user, event_id)
    integration, provider = await google_provider(session, user.id)
    if not provider:
        raise HTTPException(status_code=503, detail="Google Calendar is not connected")
    calendar = await session.get(Calendar, event.calendar_id)
    calendar_id = calendar.external_id if calendar and calendar.provider == "google" and calendar.external_id else "primary"
    google_event = google_event_body(event_payload(event))
    try:
        result = await provider.update_event(calendar_id, event.external_id, google_event) if event.external_id else await provider.create_event(calendar_id, google_event)
    except httpx.HTTPError as error:
        event.sync_status = "error"
        await session.commit()
        raise HTTPException(status_code=502, detail="Google Calendar request failed") from error
    remember_google_token(integration, provider)
    event.external_id = result.get("id")
    event.sync_status = "synced"
    event.source = "google"
    await session.commit()
    await session.refresh(event)
    return event


@router.post("/calendars/{calendar_id}/sync")
async def sync_calendar(calendar_id: int, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    calendar = await _owned_calendar(session, user, calendar_id)
    integration, provider = await google_provider(session, user.id)
    if not provider:
        raise HTTPException(status_code=503, detail="Google Calendar is not connected")
    try:
        remote_calendars = await provider.get_calendars()
    except httpx.HTTPError as error:
        raise HTTPException(status_code=502, detail="Google Calendar request failed") from error
    imported = 0
    for remote in remote_calendars:
        external_id = remote.get("id")
        if not external_id:
            continue
        local = await session.scalar(select(Calendar).where(Calendar.integration_id == integration.id, Calendar.external_id == external_id))
        if not local:
            session.add(Calendar(user_id=calendar.user_id, integration_id=integration.id, name=remote.get("summary", external_id), provider="google", external_id=external_id, timezone=remote.get("timeZone", "UTC")))
            imported += 1
    remember_google_token(integration, provider)
    await session.commit()
    return {"imported_calendars": imported, "available_calendars": len(remote_calendars)}


@router.post("/events/{event_id}/files", status_code=status.HTTP_201_CREATED)
async def upload_event_file(event_id: int, file: UploadFile = File(...), user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    await _owned_event(session, user, event_id)
    suffix = Path(file.filename or "").suffix.lower().lstrip(".")
    if suffix not in ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=422, detail="Unsupported file type")
    content = await file.read()
    max_size = settings.max_file_size_mb * 1024 * 1024
    if len(content) > max_size:
        raise HTTPException(status_code=413, detail="File is too large")
    stored_filename = f"{uuid4().hex}.{suffix}"
    target_dir = settings.storage_path / "events" / str(event_id)
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / stored_filename
    target.write_bytes(content)
    record = EventFile(
        event_id=event_id,
        original_filename=file.filename or stored_filename,
        stored_filename=stored_filename,
        mime_type=file.content_type or "application/octet-stream",
        file_size=len(content),
        storage_path=str(target),
    )
    session.add(record)
    await session.commit()
    await session.refresh(record)
    return {"id": record.id, "filename": record.original_filename, "size": record.file_size}


@router.get("/events/{event_id}/files")
async def list_event_files(event_id: int, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    await _owned_event(session, user, event_id)
    records = (await session.scalars(select(EventFile).where(EventFile.event_id == event_id))).all()
    return [{"id": item.id, "filename": item.original_filename, "size": item.file_size, "mime_type": item.mime_type} for item in records]


@router.get("/files/{file_id}")
async def download_event_file(file_id: int, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    record = await _owned_file(session, user, file_id)
    path = Path(record.storage_path)
    if not await run_in_threadpool(path.is_file):
        raise HTTPException(status_code=404, detail=tr("Файл не найден", "File not found"))
    return FileResponse(path, filename=record.original_filename, media_type="application/octet-stream", headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


@router.delete("/files/{file_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_file(file_id: int, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    record = await _owned_file(session, user, file_id)
    Path(record.storage_path).unlink(missing_ok=True)
    await session.delete(record)
    await session.commit()


@router.post("/assistant/message", response_model=AssistantResponse)
async def assistant_message(payload: AssistantMessage, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    if not settings.llm_enabled:
        raise HTTPException(status_code=503, detail="Временная ошибка — попробуйте ещё раз через минуту")
    await limit_assistant(session, user, payload.text)
    from services.gigachat import GigaChatClient

    try:
        result = await GigaChatClient().process_message(payload.text, payload.timezone)
    except Exception as error:
        raise HTTPException(status_code=503, detail="Временная ошибка — попробуйте ещё раз через минуту") from error
    return AssistantResponse(answer=result.get("answer"), proposed_events=result.get("events", []))


@router.post("/assistant/confirm", response_model=AssistantResponse)
async def confirm_assistant_events(payload: AssistantConfirmation, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    calendar = await default_calendar(session, user, payload.timezone)
    created_events = []
    for item in payload.events:
        try:
            start_at = datetime.fromisoformat(item["starts_at"])
            end_at = datetime.fromisoformat(item["ends_at"]) if item.get("ends_at") else start_at + timedelta(hours=1)
            reminder = item.get("reminder_minutes")
            event = Event(
                calendar_id=calendar.id,
                user_id=user.id,
                title=str(item["title"])[:300],
                description=item.get("description"),
                start_at=start_at,
                end_at=end_at,
                timezone=payload.timezone,
                location=item.get("location"),
                reminder_minutes=reminder if isinstance(reminder, int) and not isinstance(reminder, bool) and 0 <= reminder <= 10080 else None,
                source="ai",
            )
            session.add(event)
            created_events.append(event)
        except (KeyError, TypeError, ValueError):
            continue
    await session.commit()
    for event in created_events:
        await session.refresh(event)
    await push_new_events_to_google(session, user.id, created_events)
    return AssistantResponse(answer="События добавлены.", created_events=created_events)


FEED_PAST = timedelta(days=60)
FEED_AHEAD = timedelta(days=400)


def _feed_day(moment: datetime, zone: str | None) -> str:
    """An all-day task's day in its own time zone (the feed writes it as a date)."""
    try:
        return moment.astimezone(ZoneInfo(zone or "UTC")).isoformat()
    except (ValueError, KeyError):
        return moment.isoformat()


def _feed_path(user: User) -> str:
    return f"/api/calendar/feed/{user.calendar_feed_token}.ics"


@router.post("/calendar/feed")
async def calendar_feed_link(reset: bool = False, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    """The link of the user's private calendar feed: Samsung Calendar (through ICSx⁵), Outlook and other apps
    subscribe to it. reset=true makes a new link, and the old one stops working."""
    if reset or not user.calendar_feed_token:
        user.calendar_feed_token = secrets.token_urlsafe(32)
        await session.commit()
    return {"path": _feed_path(user)}


@router.get("/calendar/feed/{token}.ics")
async def calendar_feed(token: str, session: AsyncSession = Depends(get_session)):
    """The feed itself: no session, the secret in the link is the access. Tasks from two months back to a year ahead."""
    user = await session.scalar(select(User).where(User.calendar_feed_token == token, User.is_active.is_(True))) if len(token) >= 32 else None
    if not user:
        raise HTTPException(status_code=404, detail="Ссылка на календарь устарела")
    now = datetime.now(timezone.utc)
    events = await session.scalars(
        select(Event)
        .where(Event.user_id == user.id, Event.end_at >= now - FEED_PAST, Event.start_at < now + FEED_AHEAD, Event.status != "cancelled")
        .order_by(Event.start_at)
        .limit(5000)
    )
    from services.calendar import build_calendar

    content = build_calendar(
        [
            {
                "uid": f"dayla-{event.id}@dayla.tech",
                "title": ("✓ " if event.completed_at else "") + event.title,
                "starts_at": _feed_day(event.start_at, event.timezone) if event.all_day else event.start_at.isoformat(),
                "ends_at": (_feed_day(event.end_at, event.timezone) if event.all_day else event.end_at.isoformat()) if event.end_at else None,
                "all_day": event.all_day,
                "description": event.description,
                "location": event.location,
            }
            for event in events
        ]
    )
    return Response(content=content, media_type="text/calendar; charset=utf-8", headers={"Cache-Control": "private, max-age=300"})


@router.get("/calendar/export.ics")
async def export_calendar(user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    events = list((await session.scalars(select(Event).where(Event.user_id == user.id).order_by(Event.start_at))).all())
    from services.calendar import build_calendar

    content = build_calendar(
        [
            {
                "title": event.title,
                "starts_at": event.start_at.isoformat(),
                "ends_at": event.end_at.isoformat() if event.end_at else None,
                "description": event.description,
                "location": event.location,
            }
            for event in events
        ]
    )
    return Response(content=content, media_type="text/calendar", headers={"Content-Disposition": "attachment; filename=dayla.ics"})


@router.post("/calendar/import")
async def import_calendar_file(
    file: UploadFile = File(...),
    date_from: date | None = Form(default=None),
    date_to: date | None = Form(default=None),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """Events from an .ics file: all of them, or only those of date_from..date_to (a day or a month of the calendar)."""
    from app.services import ics_import

    limit_uploads(user)
    data = await file.read(ics_import.MAX_ICS_MB * 1024 * 1024 + 1)
    try:
        result = await ics_import.import_ics(session, user, data, date_from, date_to)
    except ics_import.ImportFailed as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    ids = [event.id for event in result["created"]]
    await session.commit()
    return {"created": len(ids), "skipped": result["skipped"], "found": result["found"], "event_ids": ids, "text": ics_import.result_text(result)}


@router.post("/assistant/search")
async def assistant_search(payload: AssistantMessage, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    if not settings.llm_enabled:
        raise HTTPException(status_code=503, detail="Временная ошибка — попробуйте ещё раз через минуту")
    await limit_assistant(session, user, payload.text)
    from services.gigachat import GigaChatClient

    try:
        filters = await GigaChatClient().extract_search_filters(payload.text, payload.timezone)
    except Exception as error:
        raise HTTPException(status_code=503, detail="Временная ошибка — попробуйте ещё раз через минуту") from error
    conditions = [Event.user_id == user.id]
    if filters.get("date_from"):
        conditions.append(Event.start_at >= datetime.fromisoformat(filters["date_from"]))
    if filters.get("date_to"):
        conditions.append(Event.start_at < datetime.fromisoformat(filters["date_to"]) + timedelta(days=1))
    events = list((await session.scalars(select(Event).where(*conditions).order_by(Event.start_at).limit(2000))).all())
    # Titles are encrypted at rest, so keywords are matched after decryption
    keywords = [str(word).lower() for word in filters.get("keywords", []) if isinstance(word, str)]
    events = [event for event in events if all(word in event.title.lower() for word in keywords)]
    return {"filters": filters, "events": [EventRead.model_validate(event) for event in events]}


@router.post("/files/{file_id}/text")
async def extract_file_text(file_id: int, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    record = await _owned_file(session, user, file_id)
    from services.text_extractors import extract_document

    try:
        limit_uploads(user)
        return {"file_id": file_id, "text": await run_in_threadpool(extract_document, record.storage_path)}
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@router.post("/assistant/transcribe")
async def transcribe_audio(audio: UploadFile = File(...), user: User = Depends(get_current_user)):
    limit_uploads(user)
    suffix, content = await read_audio(audio)
    return {"text": await transcribe(content, suffix)}


async def read_audio(audio: UploadFile) -> tuple[str, bytes]:
    suffix = Path(audio.filename or "audio").suffix.lower()
    if suffix not in AUDIO_EXTENSIONS:
        suffix = ".audio"
    content = await audio.read()
    if len(content) > settings.max_file_size_mb * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Файл слишком большой")
    return suffix, content


VOICE_TYPES = {".webm": "audio/webm", ".ogg": "audio/ogg", ".oga": "audio/ogg", ".opus": "audio/ogg", ".mp3": "audio/mpeg",
               ".m4a": "audio/mp4", ".mp4": "audio/mp4", ".wav": "audio/wav", ".aac": "audio/aac"}


@router.post("/assistant/chat/voice")
async def assistant_chat_voice(
    audio: UploadFile = File(...),
    duration: float = Form(default=0, ge=0, le=3600),
    file: UploadFile | None = File(default=None),
    files: list[UploadFile] = File(default=[], max_length=6),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """A voice message, as in a messenger: the chat keeps and shows the recording, the assistant gets what was said.
    `file`: a file attached to it, read like one sent with a typed message ("пришли этот файл в 21:00" said aloud)."""
    from app.services import attachments, kept_files

    limit_uploads(user)
    await limit_assistant(session, user, None)
    if files and file is not None:
        raise HTTPException(status_code=422, detail=tr("Выберите один способ передачи файлов", "Choose one attachment field"))
    suffix, content = await read_audio(audio)
    text = await transcribe(content, suffix)
    if not text.strip():
        raise HTTPException(status_code=422, detail="Не удалось разобрать речь — попробуйте ещё раз")
    attachment = None
    if files:
        try:
            attachment = await attachments.read_uploads(files, text)
        except attachments.UnreadableFile as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
    if file is not None:
        # Read after the speech: what was said decides whether a file that cannot be read is kept to be sent back
        data = await file.read(attachments.MAX_CHAT_FILE_MB * 1024 * 1024 + 1)
        try:
            attachment = await attachments.read_for(file.filename or "file", data, text)
        except attachments.UnreadableFile as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
    file_id = kept_files.save(kept_files.VOICE, user.id, content, suffix)
    try:
        return await chat.handle_message(session, user, text, attachment, voice={"id": file_id, "duration": round(duration, 1)})
    except chat.AssistantUnavailable:
        kept_files.remove(kept_files.VOICE, user.id, file_id)
        raise HTTPException(status_code=503, detail="Временная ошибка — попробуйте ещё раз через минуту") from None


@router.get("/assistant/voice/{file_id}")
async def assistant_voice(file_id: str, user: User = Depends(get_current_user)):
    """The recording of the user's own voice message in the chat."""
    from app.services import kept_files

    path = kept_files.find(kept_files.VOICE, user.id, file_id)
    if not path:
        raise HTTPException(status_code=404, detail="Запись не найдена")
    return FileResponse(path, media_type=VOICE_TYPES.get(path.suffix, "application/octet-stream"))


async def transcribe(content: bytes, suffix: str) -> str:
    """What is said in the recording. Raises HTTPException with words for the user."""
    target = settings.storage_path / f"transcription-{uuid4().hex}{suffix}"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)
    try:
        from services.speech import recognize_audio

        # ffmpeg and speech recognition block; keep them off the event loop so other requests go on
        return await run_in_threadpool(recognize_audio, str(target))
    except subprocess.TimeoutExpired as error:
        raise HTTPException(status_code=422, detail="Аудиофайл обрабатывается слишком долго") from error
    except subprocess.CalledProcessError as error:
        raise HTTPException(status_code=422, detail="Не удалось прочитать аудиофайл") from error
    except (RuntimeError, ValueError) as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    finally:
        target.unlink(missing_ok=True)
        Path(f"{target}.wav").unlink(missing_ok=True)


@router.post("/assistant/chat/file")
async def assistant_chat_file(
    file: UploadFile = File(...),
    text: str = Form(default="", max_length=50000),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """A message with a file — a PDF, Word, Excel, CSV, text or photo is read here and answered like any message;
    any file up to 20 MB is taken when the message asks to send it back ("пришли этот файл в 21:00")."""
    return await chat_with_file(session, user, file, text)


@router.post("/assistant/chat/files")
async def assistant_chat_files(
    files: list[UploadFile] = File(..., min_length=1, max_length=6),
    text: str = Form(default="", max_length=50000),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """One prompt with up to six attachments totaling at most 20 MB."""
    from app.services import attachments

    limit_uploads(user)
    await limit_assistant(session, user, None)
    try:
        attachment = await attachments.read_uploads(files, text)
    except attachments.UnreadableFile as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    try:
        return await chat.handle_message(session, user, text, attachment)
    except chat.AssistantUnavailable:
        raise HTTPException(status_code=503, detail="Assistant is unavailable") from None


async def chat_with_file(session: AsyncSession, user: User, file: UploadFile, text: str, channel: str = "web") -> dict:
    """The same for the site and the Telegram bot."""
    from app.services import attachments

    limit_uploads(user)
    await limit_assistant(session, user, None)
    data = await file.read(attachments.MAX_CHAT_FILE_MB * 1024 * 1024 + 1)
    try:
        attachment = await attachments.read_for(file.filename or "file", data, text)
    except attachments.UnreadableFile as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    try:
        return await chat.handle_message(session, user, text, attachment, channel=channel)
    except chat.AssistantUnavailable:
        raise HTTPException(status_code=503, detail="Временная ошибка — попробуйте ещё раз через минуту") from None
