"""Proactive dialogue from campaign questions and observed planning habits.

The worker queues offers without calling the model. A planning reply can create a
confirmable draft in the ordinary chat flow. A user row lock and delivery keys prevent duplicates.
"""
import asyncio
import html
import logging
import re
from collections import defaultdict
from datetime import datetime, time, timedelta, timezone, date
from statistics import median

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import lang
from app.core.database import session_factory
from app.models.models import (
    AssistantDraft, ConversationMessage, Event, FriendTask, FriendTaskStatus,
    Notification, NotificationStatus, ProductActivity,
    ProactivityDelivery, ProactivityQuestion, Team, TeamMember, TeamTask, TeamTaskStatus, User,
)
from app.services import attribution, guided_assistant, insights, personalization, tasks

logger = logging.getLogger(__name__)
REHEARSAL = re.compile(r"доклад|выступлен|презентац|защит[аыу]|\b(?:presentation|speech|talk|report)\b", re.I)
RUN = re.compile(r"пробеж|бег\b|\brun(?:ning)?\b", re.I)
SHOP = re.compile(r"магазин|продукт|\bgrocer|\bshop", re.I)
PLANNING_REPLY = re.compile(r"^(?:план|цель|plan|goal)\s*:\s*(.*)$", re.I | re.S)
MARKETING_CONTEXT_VERSION = 1
MINUTES = re.compile(r"\b(\d{1,3})\s*(?:мин|minutes?|mins?)", re.I)


def title_key(title: str) -> str:
    return " ".join(re.findall(r"[^\W\d_]+", title.casefold()))


def eligible(question: ProactivityQuestion, user: User) -> bool:
    group, scenario = attribution.audience(user)
    return (not question.group_id or question.group_id == group) and (not question.scenario or question.scenario == scenario)


async def choose_question(session: AsyncSession, user: User, seen: set[str]) -> ProactivityQuestion | None:
    questions = list(await session.scalars(select(ProactivityQuestion).where(ProactivityQuestion.active.is_(True))))
    candidates = [q for q in questions if eligible(q, user) and f"question:{q.id}" not in seen]
    # Group-specific questions win over a scenario, then fall back to general questions.
    candidates.sort(key=lambda q: (not bool(q.group_id), not bool(q.scenario), q.position, q.id))
    return next(iter(candidates), None)


async def deliver(session: AsyncSession, user: User, key: str, reply: dict, now: datetime) -> None:
    from app.services import chat

    message = await chat.remember(session, user.id, "assistant", reply["text"], reply)
    await session.flush()
    session.add(ProactivityDelivery(user_id=user.id, key=key, message_id=message.id, created_at=now))


async def welcome(session: AsyncSession, user: User, language: str | None = None) -> None:
    # Caller holds a new user in its registration transaction, or locks the existing user.
    seen = set(await session.scalars(select(ProactivityDelivery.key).where(ProactivityDelivery.user_id == user.id)))
    if "welcome" in seen:
        return
    question = await choose_question(session, user, seen)
    if language:
        user.language = lang.from_header(language)
    en = user.language == "en"
    targeted = question is not None and bool(question.group_id or question.scenario)
    text = "Hi! I'm Deyla." if en else "Привет! Я Дейла."
    if targeted:
        text += " " + ((question.text_en or question.text) if en else question.text)
    now = datetime.now(timezone.utc)
    reply = {
        "kind": "answer", "text": f"{text}\n\n{welcome_question(en)}", "onboarding_planning": True,
        "replies": welcome_choices(en), "trusted_quick_replies": True,
    }
    if question is not None:
        reply["dialogue_question_id"] = question.id
        session.add(ProactivityDelivery(user_id=user.id, key=f"question:{question.id}", created_at=now))
    if targeted:
        reply["replies"].insert(0, "Yes, let's plan together" if en else "Да, давай спланируем вместе")
    await deliver(session, user, "welcome", reply, now)


def welcome_question(en: bool) -> str:
    return (
        "What’s the most urgent thing you need to do? Tell me your nearest deadline or describe one important goal."
        if en else "Что сейчас самое срочное и важное? Напиши ближайший дедлайн или назови одну цель."
    )


def welcome_choices(en: bool) -> list[str]:
    return [label[int(en)] for label in guided_assistant.WELCOME_CHOICES]


async def refresh_welcome(session: AsyncSession, user: User, rows: list[ConversationMessage]) -> None:
    # Old welcome messages can still be actionable after an inbox read, until the first user reply.
    legacy = [
        ["Позже"], ["Later"], ["Да, давай спланируем вместе", "Позже"], ["Yes, let's plan together", "Later"],
        welcome_choices(False), welcome_choices(True),
        ["Да, давай спланируем вместе", *welcome_choices(False)],
        ["Yes, let's plan together", *welcome_choices(True)],
    ]
    candidates = [row for row in rows if row.role == "assistant" and (row.reply or {}).get("replies") in legacy
                  and (row.reply or {}).get("onboarding_planning") and not (row.reply or {}).get("trusted_quick_replies")]
    if not candidates:
        return
    welcome_id = await session.scalar(select(ProactivityDelivery.message_id).where(
        ProactivityDelivery.user_id == user.id, ProactivityDelivery.key == "welcome",
        ProactivityDelivery.message_id.in_([row.id for row in candidates]),
    ))
    candidate = next((row for row in candidates if row.id == welcome_id), None)
    if candidate is None or any(row.role == "user" and row.id > candidate.id for row in rows):
        return
    await session.refresh(candidate, with_for_update=True)
    old = candidate.reply or {}
    replies = old.get("replies") or []
    if candidate.hidden_at is not None or not replies or old.get("trusted_quick_replies") or replies not in legacy:
        return
    text = candidate.content
    if replies[-1] in ("Позже", "Later"):
        en = replies[-1] == "Later"
        suffix = f"\n\n{planning_question(en)}"
        text = f"{text.removesuffix(suffix)}\n\n{welcome_question(en)}"
        replies = [*replies[:-1], *welcome_choices(en)]
    candidate.content = text
    candidate.reply = {**old, "text": text, "replies": replies, "trusted_quick_replies": True}
    await session.commit()


def planning_question(en: bool) -> str:
    return (
        "What would you like to get done tomorrow and the day after? Send me everything on your mind or tell me one goal. "
        "I’ll put together a plan." if en else
        "Что тебе надо успеть до завтра? Напиши всё, что крутится в голове, или назови одну цель. "
        "Я разложу это по шагам и предложу план."
    )


def planning_declined(text: str) -> bool:
    return bool(re.fullmatch(r"(?:нет|позже|не сейчас|no|later|not now)[.!]?", text, re.I))


async def dialogue_reply(session: AsyncSession, user: User, text: str, *, onboarding_planning: bool = False) -> dict | None:
    """Continue short replies to campaign prompts and start a plan from an explicit reply."""
    from app.services import chat, goal_planning
    en = user.language == "en"

    profile = dict(user.profile or {})
    if profile.get("marketing_awaiting_details") and not (
        chat.command(text)
        or guided_assistant.UNRELATED_START.match(text)
        or chat.is_delete_request(text)
        or chat.is_complete_request(text)
        or chat.is_change_request(text)
    ):
        profile.pop("marketing_awaiting_details", None)
        user.profile = profile
        await session.flush()
        return {
            "kind": "answer",
            "text": (
                "Send me everything on your mind or tell me one goal. I’ll break it into steps and offer a plan."
                if en else
                "Выгрузи всё, что крутится в голове, или назови одну цель. Я разложу это по шагам и предложу план."
            ),
            "onboarding_planning": True,
        }

    planning = PLANNING_REPLY.fullmatch(text)
    state = await goal_planning.pending(session, user)
    if not state and (trip_reply := await goal_planning.travel_followup(session, user, text)):
        return trip_reply
    explicit = goal_planning.EXPLICIT.match(text) or (not state and goal_planning.GOAL_INTENT.search(text)) or (goal_planning.travel_request(text) and not state)
    is_other_action = chat.command(text) or guided_assistant.UNRELATED_START.match(text) or chat.is_delete_request(text) or chat.is_complete_request(text) or chat.is_change_request(text)
    if planning or explicit or (state or onboarding_planning) and not is_other_action:
        details = (planning[1] if planning else text).strip()
        if planning_declined(details) or goal_planning.DECLINE.fullmatch(details):
            return {"kind": "answer", "text": "Okay, we can plan later." if en else "Хорошо, спланируем позже."}
        if not (state and state.get("travel")) and (not details or re.fullmatch(r"(?:да(?:,? давай спланируем вместе)?|ага|давай|хочу|yes(?:,? let[’']s plan together)?|sure|okay|ok)[.!]?", details, re.I)):
            return {"kind": "answer", "text": planning_question(en), "onboarding_planning": True,
                    **({"goal_clarification": state} if state else {})}
        if state and not planning and not explicit:
            limit = 12 if state.get("travel") else 4
            return await goal_planning.plan(session, user, state["goal"], [*state.get("answers", [])[-limit:], details[:2000]],
                                            field=state.get("field"), travel=state.get("travel"))
        return await goal_planning.plan(session, user, details, two_day=bool(planning and re.match(r"^(?:план|plan)", text, re.I) and not onboarding_planning))
    scheduled_conversation = re.search(
        r"\b(?:созвон|встреч\w*|интервью|собеседован\w*|переговор\w*|call|meeting|interview)\b",
        text, re.I,
    ) and re.search(r"\b(?:в\s*)?\d{1,2}(?::\d{2})?\b|\b(?:today|tomorrow|завтра|сегодня|в\s+понедельник|в\s+пятницу)\b", text, re.I)
    preparation_context = re.search(r"\b(?:у меня|мне предстоит|предстоит|i (?:have|am preparing for)|i've got|как подготовиться|how (?:can|do) i prepare)\b", text, re.I)
    if scheduled_conversation and preparation_context and not re.search(r"\b(?:удали|отмени|перенеси|создай|добавь|schedule|delete|cancel|move)\b", text, re.I):
        return {
            "kind": "answer",
            "text": ("What outcome do you want from the conversation? Tell me what you need to decide or discuss, and I can suggest how to prepare." if en else
                     "Какого результата вы хотите от разговора? Напишите, что нужно обсудить или решить, и я предложу план подготовки."),
            "replies": [],
        }
    if not re.fullmatch(r"\s*(?:да(?:,?\s+давай(?:\s+спланируем\s+вместе)?)?|ага|хочу|давай(?:\s+спланируем\s+вместе)?|yes(?:,?\s+let['’]s\s+plan\s+together)?|sure|нет|позже|no(?:,?\s+thanks)?|later)[.!\s]*", text, re.I):
        return None
    last = await session.scalar(select(ConversationMessage).where(
        ConversationMessage.user_id == user.id, ConversationMessage.hidden_at.is_(None),
    ).order_by(ConversationMessage.created_at.desc(), ConversationMessage.id.desc()).limit(1))
    question_id = (last.reply or {}).get("dialogue_question_id") if last and last.role == "assistant" else None
    onboarding = bool(last and last.role == "assistant" and (last.reply or {}).get("onboarding_planning"))
    if onboarding and planning_declined(text):
        return {"kind": "answer", "text": "Okay, we can plan later." if en else "Хорошо, спланируем позже."}
    if not question_id:
        return None
    if re.match(r"\s*(?:нет|позже|no\b|later)", text, re.I):
        return {"kind": "answer", "text": "Okay. Write whenever you need help with your plans." if en else "Хорошо. Напиши, когда понадобится помощь с планами."}
    question = await session.get(ProactivityQuestion, question_id)
    if question is None or not question.active or not eligible(question, user):
        return None
    prompts = question.prompts_en if en else question.prompts
    if not prompts:
        _, scenario = attribution.audience(user)
        if scenario == "study":
            prompts = ["Help me plan my study week", "Help me break exam preparation into steps", "Show free time today"] if en else ["Помоги спланировать учебную неделю", "Помоги разбить подготовку к экзамену на шаги", "Покажи свободное время на сегодня"]
        elif scenario == "work":
            prompts = ["Help me plan today's work", "Show this week's deadlines", "Help me distribute tasks in my team"] if en else ["Помоги спланировать рабочий день", "Покажи дедлайны этой недели", "Помоги распределить задачи в моей команде"]
        else:
            prompts = ["Help me plan today", "Show free time today", "Help me break a big task into steps", "Remind me in 30 minutes to take a break", "Help me plan work with my team"] if en else ["Помоги составить план на сегодня", "Покажи свободное время на сегодня", "Помоги разбить большую задачу на шаги", "Напомни через 30 минут сделать перерыв", "Помоги спланировать работу с моей командой"]
    response = (
        "Choose where to start: your calendar, tasks, reminders or team planning. Tap a prompt or describe your task. I’ll show calendar changes as a draft to confirm." if en else
        "Выбери, с чего начнём: календарь, задачи, напоминания или планы команды. Нажми на подсказку или опиши свою задачу. Изменения календаря покажу черновиком для подтверждения."
    )
    return {
        "kind": "answer",
        "text": f"{response}\n\n{planning_question(en)}" if onboarding else response,
        "replies": prompts, "trusted_quick_replies": True,
        **({"onboarding_planning": True} if onboarding else {}),
    }



def followup_rules(history: list[Event], tz=timezone.utc) -> list[tuple[str, str, int]]:
    """Repeated adjacent, completed activities with the same timing on at least three dates."""
    pairs = defaultdict(list)
    ordered = sorted((event for event in history if not event.all_day and event.status != "cancelled"),
                     key=lambda event: event.start_at)
    for first, second in zip(ordered, ordered[1:]):
        if first.completed_at is None or second.completed_at is None or first.end_at > second.start_at:
            continue
        day = first.start_at.astimezone(tz).date()
        if day != second.start_at.astimezone(tz).date():
            continue
        minutes = int((second.start_at - first.start_at).total_seconds() // 60)
        trigger, followup = title_key(first.title), title_key(second.title)
        if 5 <= minutes <= 180 and trigger and followup and trigger != followup:
            pairs[trigger, followup].append((day, minutes, second.title))
    found = []
    for (trigger, _), samples in pairs.items():
        delay = int(median(sample[1] for sample in samples))
        consistent = [sample for sample in samples if abs(sample[1] - delay) <= 5]
        if len({sample[0] for sample in consistent}) >= 3:
            found.append((trigger, consistent[-1][2], delay))
    return found


def suggestion(event: Event, title: str, start: datetime, end: datetime, kind: str, text: str, reminder: int | None = None, basis: str | None = None) -> dict:
    return {
        "key": f"{kind}:{event.id}", "kind": "answer", "text": text,
        "proactivity": {
            "status": "offered", "event_id": event.id, "source_start": event.start_at.isoformat(),
            "source_end": event.end_at.isoformat(), "source_title": event.title,
            "source_timezone": str(start.tzinfo),
            "start": start.isoformat(), "end": end.isoformat(), "type": kind, "basis": basis,
            "item": {
                "title": title, "date": start.date().isoformat(), "time": start.strftime("%H:%M"),
                "end_time": end.strftime("%H:%M"), "end_date": end.date().isoformat() if start.date() != end.date() else None,
                "deadline": None, "fixed": False, "rrule": None, "location": None,
                "description": None, "reminder_minutes": reminder,
            },
        },
    }


def offers(user: User, history: list[Event], upcoming: list[Event], now: datetime) -> list[dict]:
    tz = tasks.local_tz(user)
    now = now.astimezone(tz)
    en = user.language == "en"
    active = [e for e in upcoming if e.status != "cancelled" and e.completed_at is None]
    rules = followup_rules(history, tz)
    result = []
    for event in active:
        if event.all_day:
            continue
        start = event.start_at.astimezone(tz)
        if start <= now:
            continue
        if REHEARSAL.search(event.title) and not re.search(r"репетиц|rehears|подготов|сделать|написать|prepare|write|review|draft", event.title, re.I):
            begin = max(now, datetime.combine(start.date(), insights.day_start(user.profile, start.date()), tz))
            busy = [e for e in active if e.id != event.id and not e.all_day and e.start_at < start and e.end_at > begin]
            windows = insights.free_windows(busy, begin, start, minimum=20)
            if windows and not any(re.search(r"репетиц|rehears", e.title, re.I) and e.start_at.astimezone(tz).date() == start.date() for e in active):
                finish = min(windows[-1][1], start).astimezone(tz)
                rehearsal = finish - timedelta(minutes=20)
                title = ("Rehearsal: " if en else "Репетиция: ") + event.title
                text = (f"You have “{event.title}” at {start:%H:%M}. There's a free slot at {rehearsal:%H:%M}–{finish:%H:%M}. Shall we add a rehearsal?" if en else
                        f"В {start:%H:%M} — «{event.title}». Есть свободное окно {rehearsal:%H:%M}–{finish:%H:%M}. Предложить репетицию?")
                result.append(suggestion(event, title, rehearsal, finish, "rehearsal", text))
        matching = [(title, delay, "completed_history") for trigger, title, delay in rules if trigger == title_key(event.title)]
        # Explicitly saved preferences also work before enough calendar history exists.
        if RUN.search(event.title):
            for note in personalization.notes(user):
                delay = MINUTES.search(note)
                if RUN.search(note) and SHOP.search(note) and delay and re.search(r"начал|start", note, re.I) and not re.search(r"\b(?:не|никогда|not|never|don't)\b", note, re.I):
                    matching.insert(0, ("Grocery shopping" if en else "Сходить за продуктами", int(delay[1]), "saved_preference"))
        for title, delay, basis in matching[:1]:
            if not 5 <= delay <= 180:
                continue
            target = (event.start_at.astimezone(timezone.utc) + timedelta(minutes=delay)).astimezone(tz)
            finish = (target.astimezone(timezone.utc) + timedelta(minutes=20)).astimezone(tz)
            # An overlapping anchor may deliberately be a start-time reminder (e.g. 30 min after a run starts).
            if any(e.id != event.id and not e.all_day and e.start_at < finish and e.end_at > target for e in active):
                continue
            if any(title_key(e.title) == title_key(title) and abs((e.start_at - target).total_seconds()) < 3600 for e in active):
                continue
            if basis == "saved_preference":
                reason = "You saved this as a preference." if en else "Вы сохранили это как предпочтение."
            else:
                reason = ("Your calendar shows this sequence of completed tasks on at least three days." if en else
                          "В календаре есть не менее трёх дней с этой последовательностью завершённых дел.")
            reminder = target - timedelta(minutes=5)
            text = reason + " " + (
                f"Add “{title}” at {target:%H:%M}, {delay} minutes after “{event.title}” starts, with a reminder at {reminder:%H:%M}?" if en else
                f"Добавить «{title}» на {target:%H:%M}, через {delay} мин после начала «{event.title}», с напоминанием в {reminder:%H:%M}?"
            )
            result.append(suggestion(event, title, target, finish, "followup", text, reminder=5, basis=basis))
    return result


async def sync(session: AsyncSession, user: User) -> None:
    # Serializes worker/API/multiple server processes for this user.
    await session.refresh(user, with_for_update=True)
    now = datetime.now(timezone.utc)
    from app.services import chat

    # Keep an unfinished task draft as the current conversational context.
    if await session.scalar(select(AssistantDraft.id).where(AssistantDraft.user_id == user.id, AssistantDraft.created_at > now - chat.DRAFT_LIFETIME).limit(1)):
        await session.commit()
        return
    await queue_inactive_marketing(session, user, now)
    await sync_marketing_followups(session, user, now)
    deliveries = list(await session.scalars(select(ProactivityDelivery).where(ProactivityDelivery.user_id == user.id)))
    seen = {d.key for d in deliveries}
    today = now.astimezone(tasks.local_tz(user)).date()
    today_count = sum(
        d.message_id is not None
        and d.created_at.astimezone(tasks.local_tz(user)).date() == today
        and not d.key.startswith("marketing-")
        for d in deliveries
    )
    if today_count >= 3:
        await session.commit()
        return
    history = await tasks.events_between(session, user, now - timedelta(days=28), now, limit=1000)
    upcoming = await tasks.events_between(session, user, now, now + timedelta(days=1), limit=500)
    for offer in offers(user, history, upcoming, now):
        key = offer.pop("key")
        if key not in seen:
            await deliver(session, user, key, offer, now)
            await session.commit()
            return
    latest = max((d.created_at for d in deliveries if d.message_id is not None), default=user.created_at)
    # Do not interrupt at night. New dialogue questions come at most once per day.
    local = now.astimezone(tasks.local_tz(user))
    if now - latest >= timedelta(days=1) and 8 <= local.hour < 21:
        question = await choose_question(session, user, seen)
        if question:
            text = (question.text_en or question.text) if user.language == "en" else question.text
            await deliver(session, user, f"question:{question.id}", {
                "kind": "answer", "text": text,
                "replies": ["Yes, let's plan together" if user.language == "en" else "Да, давай спланируем вместе"],
                "dialogue_question_id": question.id,
            }, now)
    await session.commit()

TEAM_WORDS = re.compile(r"команд|team|проект|project|коллег|colleague", re.I)
FRIEND_WORDS = re.compile(r"друз|friend|приятел", re.I)
FOLLOWUP_SILENCE = timedelta(minutes=1)


async def _ready_for_next(session: AsyncSession, user: User, previous_key: str, now: datetime) -> datetime | None:
    """Previous question delivered → user answered it → and has been silent for a minute.
    Returns the moment the previous question was delivered, or None."""
    previous = await session.scalar(
        select(ProactivityDelivery.created_at).where(
            ProactivityDelivery.user_id == user.id,
            ProactivityDelivery.key.like(previous_key + "%"),
        ).order_by(ProactivityDelivery.created_at.desc()).limit(1)
    )
    if previous is None:
        return None
    last_user = await session.scalar(
        select(func.max(ConversationMessage.created_at)).where(
            ConversationMessage.user_id == user.id,
            ConversationMessage.role == "user",
        )
    )
    if last_user is None or last_user <= previous or now - last_user < FOLLOWUP_SILENCE:
        return None
    return previous


async def _user_mentioned_since(session: AsyncSession, user: User, since: datetime, pattern: re.Pattern) -> bool:
    rows = await session.scalars(select(ConversationMessage.content).where(
        ConversationMessage.user_id == user.id,
        ConversationMessage.role == "user",
        ConversationMessage.created_at > since,
    ))
    return bool(pattern.search(" ".join(r or "" for r in rows)))


async def _send_to_both(session: AsyncSession, user: User, key: str, text: str, now: datetime) -> None:
    """Deliver a proactive question to the app chat and (if linked) Telegram, once."""
    from app.services import chat
    message = await chat.remember(session, user.id, "assistant", text, {"kind": "answer", "text": text})
    await session.flush()
    session.add(ProactivityDelivery(user_id=user.id, key=key, message_id=message.id, created_at=now))
    if user.telegram_chat_id:
        session.add(Notification(
            user_id=user.id, kind="marketing",
            dedupe_key=f"proactivity-followup:{user.id}:{key}",
            text=text, scheduled_for=now, expires_at=now + timedelta(days=2),
            status=NotificationStatus.PENDING,
            payload={"source": "inactive_proactivity", "context_version": MARKETING_CONTEXT_VERSION},
        ))

async def sync_marketing_followups(session: AsyncSession, user: User, now: datetime) -> None:
    sent = set(await session.scalars(
        select(ProactivityDelivery.key).where(ProactivityDelivery.user_id == user.id)
    ))
    en = user.language == "en"
    plans_key = next((k for k in sent if k.startswith("marketing-plans-nudge")), None)

    if not any(k.startswith("marketing-plans-nudge") for k in sent):
        first = await session.scalar(
            select(Notification).where(
                Notification.user_id == user.id,
                Notification.dedupe_key.like(f"inactive-marketing:{user.id}:%"),
            ).order_by(Notification.scheduled_for.desc()).limit(1)
        )
        plans_today = (first.payload or {}).get("plans_today") if first else None
        planned_day = (first.payload or {}).get("planned_day") if first else None
        if plans_today and plans_today > 3:
            anchor = "marketing-team-question" if "marketing-team-question" in sent else "marketing-first-question"
            since = await _ready_for_next(session, user, anchor, now)
            if since is not None:
                if planned_day:
                    try:
                        label = date.fromisoformat(planned_day).strftime("%d.%m")
                    except ValueError:
                        label = planned_day
                else:
                    label = "…"
                text = (
                    f"На {label} у тебя запланировано {plans_today} дел. Хочешь, помогу с ними?" if not en else
                    f"You scheduled {plans_today} events on {label}. Want help organizing them?"
                )
                await _send_to_both(session, user, f"marketing-plans-nudge:{now.date().isoformat()}", text, now)
                await session.commit()
                return

    # 1) Team question — only if the user has a team and has not mentioned teams since the first question
    if "marketing-team-question" not in sent and "marketing-team-skipped" not in sent:
        team_anchor = plans_key or "marketing-first-question"
        since = await _ready_for_next(session, user, team_anchor, now)
        if since is None:
            return
        if await _user_mentioned_since(session, user, since, TEAM_WORDS):
            return
        week_start = now - timedelta(days=7)
        total = func.count(TeamTask.id)
        done = total.filter(TeamTask.completed_at.is_not(None))
        row = (await session.execute(
            select(Team.name, total, done)
            .join(TeamTask, TeamTask.team_id == Team.id)
            .join(TeamMember, TeamMember.team_id == Team.id)
            .where(Team.created_by == user.id, TeamMember.user_id == user.id,
                   TeamTask.created_at >= week_start)
            .group_by(Team.id, Team.name).order_by(total.desc(), Team.id).limit(1)
        )).first()
        if not row:
            # No team: mark the step as done and skip it in later passes
            session.add(ProactivityDelivery(user_id=user.id, key="marketing-team-skipped", created_at=now))
            await session.commit()
            return
        name, team_total, team_done_count = row
        percent = round(team_done_count * 100 / team_total)
        text = (
            f"Команда «{html.escape(name)}» закрыла за неделю {team_done_count} из {team_total} задач "
            f"({percent}%). Хочешь посмотреть, что осталось открытым?" if not en else
            f"Your team “{html.escape(name)}” completed {team_done_count} of {team_total} tasks this week "
            f"({percent}%). Want to review what is still open?"
        )
        await _send_to_both(session, user, "marketing-team-question", text, now)
        await session.commit()
        return

    # 2) Pending question — anchor is whichever real question was delivered last
    if "marketing-team-question" in sent:
        anchor = "marketing-team-question"
    elif plans_key:
        anchor = plans_key
    else:
        anchor = "marketing-first-question"
    since = await _ready_for_next(session, user, anchor, now)
    if since is None:
        return
    # Ask only when NEITHER teams NOR friends were mentioned in that window
    if (await _user_mentioned_since(session, user, since, TEAM_WORDS)
            and await _user_mentioned_since(session, user, since, FRIEND_WORDS)):
        return
    team_copy = select(TeamTask.id).where(TeamTask.event_id == Event.id).exists()
    friend_copy = select(FriendTask.id).where(
        or_(FriendTask.sender_event_id == Event.id, FriendTask.performer_event_id == Event.id)
    ).exists()
    own_open = int(await session.scalar(select(func.count()).select_from(Event).where(
        Event.user_id == user.id, Event.completed_at.is_(None), Event.status != "cancelled",
        ~team_copy, ~friend_copy)) or 0)
    team_open = int(await session.scalar(select(func.count()).select_from(TeamTask).join(
        TeamMember, TeamMember.id == TeamTask.assignee_id).where(
        TeamMember.user_id == user.id,
        TeamTask.status.in_([TeamTaskStatus.TODO, TeamTaskStatus.IN_PROGRESS]),
        TeamTask.confirm.is_distinct_from("rejected"))) or 0)
    friend_open = int(await session.scalar(select(func.count()).select_from(FriendTask).where(
        or_(FriendTask.sender_id == user.id, FriendTask.performer_id == user.id),
        FriendTask.status.in_([FriendTaskStatus.PENDING, FriendTaskStatus.ACCEPTED]),
        FriendTask.is_reminder.is_(False))) or 0)
    total = own_open + team_open + friend_open
    if not total:
        return
    text = (
        f"У тебя {total} незавершённых задач, в том числе командных — {team_open}, "
        f"связанных с друзьями — {friend_open}. Помочь их закрыть?" if not en else
        f"You have {total} unfinished tasks, including {team_open} team and {friend_open} shared with friends. "
        f"Want help closing them?"
    )
    await _send_to_both(session, user, "marketing-pending-question", text, now)
    await session.commit()

async def queue_inactive_marketing(session: AsyncSession, user: User, now: datetime) -> None:
    """Queue one personalized Telegram nudge per inactive local day."""
    if not user.telegram_chat_id:
        return
    latest_chat = await session.scalar(select(func.max(ConversationMessage.created_at)).where(
        ConversationMessage.user_id == user.id, ConversationMessage.role == "user"))
    latest_action = await session.scalar(select(func.max(ProductActivity.created_at)).where(ProductActivity.user_id == user.id))
    last_activity = max((stamp for stamp in (user.created_at, latest_chat, latest_action) if stamp is not None), default=now)
    if now - last_activity < timedelta(days=1):
        return

    tz = tasks.local_tz(user)
    local_now = now.astimezone(tz)
    planned_day = last_activity.astimezone(tz).date()
    day_start = datetime.combine(planned_day, datetime.min.time(), tz).astimezone(timezone.utc)
    day_end = datetime.combine(planned_day + timedelta(days=1), datetime.min.time(), tz).astimezone(timezone.utc)
    dedupe_key = f"inactive-marketing:{user.id}:{local_now.date().isoformat()}"
    if await session.scalar(select(Notification.id).where(Notification.dedupe_key == dedupe_key)):
        return

    en = user.language == "en"
    offers: list[str] = []
    tomorrow = local_now.date() + timedelta(days=1)
    tomorrow_start = datetime.combine(tomorrow, time.min, tz)
    tomorrow_end = datetime.combine(tomorrow + timedelta(days=1), time.min, tz)
    calendar_task = select(Event.id).where(
        Event.user_id == user.id, Event.start_at < tomorrow_end, Event.end_at > tomorrow_start,
        Event.completed_at.is_(None), Event.status != "cancelled",
    ).exists()
    team_task = select(TeamTask.id).join(TeamMember, TeamMember.id == TeamTask.assignee_id).where(
        TeamMember.user_id == user.id, TeamTask.status.in_([TeamTaskStatus.TODO, TeamTaskStatus.IN_PROGRESS]),
        TeamTask.confirm.is_distinct_from("rejected"),
        or_(
            TeamTask.scheduled_day == tomorrow, (TeamTask.start_at >= tomorrow_start) & (TeamTask.start_at < tomorrow_end),
            TeamTask.start_at.is_(None) & TeamTask.scheduled_day.is_(None)
            & (TeamTask.deadline_at >= tomorrow_start) & (TeamTask.deadline_at < tomorrow_end),
        ),
    ).exists()
    pending_friend_task = select(FriendTask.id).where(
        FriendTask.performer_id == user.id, FriendTask.status == FriendTaskStatus.PENDING,
        FriendTask.start_at < tomorrow_end, FriendTask.end_at > tomorrow_start,
    ).exists()
    uses_calendar = select(Event.id).where(Event.user_id == user.id, Event.status != "cancelled").exists()
    ask_for_plan = await session.scalar(select(uses_calendar & ~or_(calendar_task, team_task, pending_friend_task)))
    if ask_for_plan:
        offers.append(
            "Would you like to get done all tasks the two days?"
             if en else
            "Хочешь успеть все задачи за два дня?"
        )

    plans_today = int(await session.scalar(select(func.count()).select_from(Event).where(
        Event.user_id == user.id, Event.start_at >= day_start, Event.start_at < day_end,
        Event.status != "cancelled")) or 0)
    if not offers:
        return
    
    prefix = "💡 A little help from Deyla" if en else "💡 Дейла может помочь"
    site = '<a href="https://deyla.tech">Open Deyla</a>' if en else '<a href="https://deyla.tech">Открыть Дейлу</a>'
    text = "\n\n".join((prefix, *offers, site))
    session.add(Notification(
        user_id=user.id, kind="marketing", dedupe_key=dedupe_key, text=text,
        scheduled_for=now, expires_at=tomorrow_start if ask_for_plan else now + timedelta(days=2),
        status=NotificationStatus.PENDING,
        payload={
            "source": "inactive_proactivity",
            "context_version": MARKETING_CONTEXT_VERSION,
            "plans_today": plans_today,
            "planned_day": planned_day.isoformat() if isinstance(planned_day, date) else planned_day,
        },
    ))
    if ask_for_plan:
        from app.services import chat
        question_text = (
            "What would you like to get done over the next two days?" if en else
            "Что хочешь успеть за ближайшие два дня?"
        )
        reply = {"kind": "answer", "text": question_text}
        message = await chat.remember(session, user.id, "assistant", question_text, reply)
        await session.flush()
        session.add(ProactivityDelivery(
            user_id=user.id,
            key=f"marketing-first-question:{local_now.date().isoformat()}",
            message_id=message.id,
            created_at=now,
        ))
        user.profile = {**(user.profile or {}), "marketing_awaiting_details": True}
    await session.flush()


def ungrounded_followup(data: dict) -> bool:
    return data.get("type") == "followup" and data.get("basis") not in ("saved_preference", "completed_history")


async def hide_ungrounded_offers(session: AsyncSession, rows: list[ConversationMessage]) -> None:
    stale = [row for row in rows if row.role == "assistant" and
             (data := (row.reply or {}).get("proactivity") or {}).get("status") == "offered" and ungrounded_followup(data)]
    if not stale:
        return
    now = datetime.now(timezone.utc)
    for row in stale:
        row.hidden_at = now
    await session.commit()


async def make_proposal(session: AsyncSession, user: User, message_id: int) -> dict:
    from app.services import chat

    await session.refresh(user, with_for_update=True)
    message = await session.scalar(select(ConversationMessage).where(ConversationMessage.id == message_id, ConversationMessage.user_id == user.id, ConversationMessage.hidden_at.is_(None)))
    data = (message.reply or {}).get("proactivity") if message else None
    if not data or data.get("status") != "offered" or ungrounded_followup(data):
        raise LookupError("Offer unavailable")
    event = await session.get(Event, data["event_id"])
    now = datetime.now(timezone.utc)
    start, end = datetime.fromisoformat(data["start"]), datetime.fromisoformat(data["end"])
    if not event or event.user_id != user.id or event.status == "cancelled" or event.completed_at or event.start_at != datetime.fromisoformat(data["source_start"]) or event.end_at != datetime.fromisoformat(data["source_end"]) or event.title != data["source_title"] or data["source_timezone"] != str(tasks.local_tz(user)) or start <= now:
        raise ValueError("Offer is no longer current")
    busy = await tasks.events_between(session, user, start, end)
    if any(not e.all_day and e.id != event.id and e.status != "cancelled" for e in busy):
        raise ValueError("This time is now occupied")
    # Opening an offer must not silently supersede a draft the user is editing.
    if await session.scalar(select(AssistantDraft.id).where(AssistantDraft.user_id == user.id, AssistantDraft.created_at > now - chat.DRAFT_LIFETIME).limit(1)):
        raise ValueError("Confirm or cancel the current draft first")
    message.reply = {**message.reply, "proactivity": {**data, "status": "proposed"}}
    draft = await chat.create_draft(session, user, [{**data["item"], "proactivity_source": {key: data[key] for key in ("event_id", "source_start", "source_end", "source_title", "source_timezone")}}])
    reply = chat.proposal(draft, tasks.local_tz(user))
    stored = await chat.remember(session, user.id, "assistant", chat.summarize(reply), reply)
    await session.commit()
    return {**reply, "message_id": stored.id}


async def validate_draft(session: AsyncSession, user: User, items: list[dict]) -> bool:
    """Recheck at final confirmation: another device may have changed the calendar."""
    tz = tasks.local_tz(user)
    for item in items:
        source = item.get("proactivity_source")
        if not source:
            continue
        event = await session.get(Event, source["event_id"])
        if not event or event.user_id != user.id or event.completed_at or event.status == "cancelled" or event.start_at != datetime.fromisoformat(source["source_start"]) or event.end_at != datetime.fromisoformat(source["source_end"]) or event.title != source["source_title"] or source["source_timezone"] != str(tz):
            return False
        # An explicit edit to an untimed task must remain untimed.
        if not item.get("time"):
            continue
        start = datetime.fromisoformat(f"{item['date']}T{item['time']}").replace(tzinfo=tz)
        end = datetime.fromisoformat(f"{item.get('end_date') or item['date']}T{item['end_time']}").replace(tzinfo=tz) if item.get("end_time") else start + timedelta(hours=1)
        if start <= datetime.now(timezone.utc):
            return False
        busy = await tasks.events_between(session, user, start, end)
        if any(not e.all_day and e.id != event.id and e.status != "cancelled" for e in busy):
            return False
    return True


async def run_loop() -> None:
    cursor = 0
    while True:
        try:
            async with session_factory() as session:
                ids = list(await session.scalars(select(User.id).where(User.is_active.is_(True), User.id > cursor).order_by(User.id).limit(100)))
            for user_id in ids:
                try:
                    async with session_factory() as session:
                        user = await session.get(User, user_id)
                        if user and user.is_active:
                            await sync(session, user)
                except Exception:
                    # No personal contents or provider errors in diagnostics.
                    logger.warning("Proactivity scan failed")
            cursor = ids[-1] if len(ids) == 100 else 0
        except Exception:
            logger.warning("Proactivity batch unavailable")
        await asyncio.sleep(1 if cursor else 60)
