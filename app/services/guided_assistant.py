"""Small, persisted intake flows for the assistant's welcome choices."""
import re
from datetime import datetime, time, timedelta

from sqlalchemy import select

from app.core.config import settings
from app.core.lang import tr
from app.models.models import ConversationMessage, Event, ProactivityDelivery
from app.services import dates, goal_planning, tasks
from app.services.planning_input import date_input

WELCOME_CHOICES = (
    ("Подключить календарь", "Connect a calendar"),
    ("Составить план тренировок", "Make a workout plan"),
    ("Составить рабочий план", "Make a work plan"),
    ("Добавить срочный дедлайн", "Add an urgent deadline"),
)
CALENDAR_PROVIDERS = (
    ("google", r"\bgoogle\b|\bгугл\w*\b", "Google Calendar", "Google Calendar"),
    ("yandex", r"\byandex\b|\bяндекс\w*\b", "Яндекс Календарь", "Yandex Calendar"),
    ("apple", r"\b(?:apple|icloud)\b|\bэппл\w*\b", "Apple Calendar", "Apple Calendar"),
)
CALENDAR = re.compile(
    r"^(?:как\s+|помоги\s+|(?:я\s+)?хочу\s+|please\s+|i (?:want|would like) to\s+|how (?:do i|to)\s+)?(?:подключ\w*|привяж\w*|синхронизир\w*|connect|link|sync|add)\b.{0,60}"
    r"(?:календар\w*|calendar|google|yandex|apple|icloud|яндекс|гугл|эппл)", re.I,
)
WORKOUT = re.compile(
    r"^(?:(?:помоги\s+)?(?:состав\w*|сдела\w*|спланир\w*)\s+(?:мне\s+)?(?:план\s+трениров\w*|тренировочн\w*\s+план)"
    r"|(?:make|create|build|plan)\s+(?:me\s+)?(?:an?\s+|my\s+)?(?:workout|training)(?:\s+plan)?)\b", re.I,
)
WORK = re.compile(
    r"^(?:(?:помоги\s+)?(?:состав\w*|сдела\w*|спланир\w*)\s+(?:мне\s+)?(?:рабоч\w*\s+план|план\s+(?:выполнения\s+)?(?:(?:моих|моей)\s+)?работ\w*)"
    r"|(?:make|create|build)\s+(?:me\s+)?(?:an?\s+|my\s+)?work\s+plan)\b", re.I,
)
DEADLINE = re.compile(
    r"^(?:(?:(?:мне\s+)?(?:нужно\s+)?(?:добав\w*|созда\w*|запис\w*|постав\w*)\s+(?:(?:мне|себе)\s+)?(?:срочн\w*\s+)?"
    r"|(?:мой\s+)?(?:ближайш\w*|срочн\w*)\s+|у меня\s+(?:срочн\w*\s+)?)дедлайн\w*"
    r"|(?:(?:add|create|set|record)\s+(?:(?:me|my|a|an)\s+){0,2}(?:(?:urgent|nearest)\s+)?"
    r"|my\s+(?:nearest|urgent)\s+|i have\s+(?:an?\s+)?(?:urgent\s+)?)deadline)\b", re.I,
)
UNRELATED_START = re.compile(
    r"^(?:/|(?:удал\w*|отмен\w*|перенес\w*|отправь(?:те)?|покаж\w*|поручи\w*|напомн\w*|добав\w*|созда\w*|"
    r"delete|cancel|move|show|delegate|remind|add|create|what|how|where|why|почему|зачем|кто|где)\b)", re.I,
)
WELCOME_DUE = re.compile(r"\s+(?:к|до|by|due)\s+(?P<date>.+)$", re.I)
REFINE = re.compile(r"^/step\s+([1-9][0-9]{0,9})$", re.I)
ENGLISH_RELATIVE = re.compile(r"\b(?:the day after tomorrow|tomorrow|today|yesterday)\b", re.I)
RELATIVE_DAYS = {"the day after tomorrow": 2, "tomorrow": 1, "today": 0, "yesterday": -1}
ENGLISH_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
ENGLISH_WEEKDAY = re.compile(r"\b(?:(?P<modifier>next|this)\s+)?(?P<day>" + "|".join(ENGLISH_DAYS) + r")\b", re.I)
DATE_CONNECTORS = re.compile(r"\s+(?:к|до|на|в|by|on|at|due|is)\s*$", re.I)
NON_TITLE = re.compile(r"^(?:(?:до|к|на|в|by|on|at|due|is|не|not)\s*)+$", re.I)
DEADLINE_DATE_QUESTION = (
    "К какому дню нужно закончить? Если время важно, укажите его тоже.",
    "Which day is it due? Include a time if it matters.",
)
WORK_QUESTION = (
    "Какой рабочий результат нужно получить?",
    "What work outcome do you need?",
)
WORKOUT_QUESTION = (
    "Какой вид тренировок хотите запланировать?",
    "What kind of workout would you like to plan?",
)
WORKOUT_FREQUENCY = re.compile(
    r"\b(?:(?P<count>[1-7]|один|два|две|три|четыре|пять|шесть|семь|once|twice|one|two|three|four|five|six|seven)"
    r"\s*(?:(?:раз(?:а)?|трениров\w*|sessions?|times?)(?:\s*(?:в\s+недел\w*|per\s+week|a\s+week|/week))?"
    r"|(?:в\s+недел\w*|per\s+week|a\s+week|/week))"
    r"|(?P<short>однажды|дважды|трижды|once|twice)(?:\s*(?:в\s+недел\w*|per\s+week|a\s+week|/week))?)\b", re.I,
)
FREQUENCIES = {
    "один": 1, "однажды": 1, "два": 2, "две": 2, "дважды": 2, "три": 3, "трижды": 3, "четыре": 4,
    "пять": 5, "шесть": 6, "семь": 7, "once": 1, "twice": 2, "one": 1, "two": 2, "three": 3,
    "four": 4, "five": 5, "six": 6, "seven": 7,
}


def _ask(kind: str, question: tuple[str, str], *, state: dict | None = None, replies=(), calendar_field=None) -> dict:
    labels = list(replies)
    return {"kind": "answer", "text": tr(*question), "replies": labels, "trusted_quick_replies": bool(labels),
            "guided_prompt": {"kind": kind, **(state or {})}, **(calendar_field or {})}


def _form(text: tuple[str, str], data: dict, channel: str, path: str) -> dict:
    answer = {"kind": "answer", "text": tr(*text), "replies": []}
    if channel == "telegram":
        origin = settings.public_app_url or "https://deyla.tech"
        answer["text"] += "\n" + tr("Продолжить в Дейле", "Continue in Deyla") + f" {origin}{path}"
    else:
        answer["assistant_form"] = data
    return answer


def _calendar(text: str, channel: str) -> dict:
    providers = [item for item in CALENDAR_PROVIDERS if re.search(item[1], text, re.I)]
    if len(providers) != 1:
        return _ask("calendar", ("Какой календарь подключаем?", "Which calendar would you like to connect?"),
                    replies=(tr(item[2], item[3]) for item in CALENDAR_PROVIDERS))
    provider = providers[0][0]
    text = ("Подключите календарь в форме ниже.", "Connect the calendar using the form below.")
    if channel == "telegram":
        text = ("Откройте настройки интеграций, чтобы подключить календарь.", "Open the integration settings to connect the calendar.")
    return _form(text, {"kind": "calendar", "provider": provider}, channel, "/app/integrations")


def _when(text: str, now: datetime) -> dates.Parsed:
    parsed = dates.parse(text, now)
    if parsed.date is None and (match := ENGLISH_RELATIVE.search(text)):
        parsed.date = now.date() + timedelta(days=RELATIVE_DAYS[match[0].lower()])
        parsed.spans.append(match.span())
    if parsed.date is None and (match := ENGLISH_WEEKDAY.search(text)):
        weekday = ENGLISH_DAYS.index(match["day"].lower())
        offset = weekday - now.weekday()
        modifier = (match["modifier"] or "").lower()
        if modifier == "next" or (modifier != "this" and offset < 0):
            offset += 7
        parsed.date = now.date() + timedelta(days=offset)
        parsed.spans.append(match.span())
    return parsed


def _subject(text: str, spans: list[tuple[int, int]]) -> str:
    subject = dates.strip_spans(text, spans).strip(" .,:;—–-\n")
    subject = DATE_CONNECTORS.sub("", subject).strip(" .,:;—–-")
    return subject[:240] if re.search(r"[^\W\d_]", subject) and not NON_TITLE.fullmatch(subject) else ""


def _deadline(text: str, now: datetime, state: dict, channel: str) -> dict:
    first_line, _, notes = text.partition("\n")
    invalid = dates.invalid_explicit_date(first_line, now.date())
    parsed = dates.Parsed() if invalid else _when(first_line, now)
    clock = parsed.time.strftime("%H:%M") if parsed.time else state.get("time")
    day = parsed.date.isoformat() if parsed.date else state.get("date")
    description = notes.strip()[:2_000] or state.get("description")
    title = state.get("title") or ("" if invalid else _subject(first_line, parsed.spans))
    next_state = {"title": title, "date": day, "time": clock, "description": description}
    if invalid or parsed.end_date or (day and (
        day < now.date().isoformat() or day == now.date().isoformat() and clock and clock <= now.strftime("%H:%M")
    )):
        next_state.update(date=None, time=None)
        return _ask("deadline", ("Укажите одну ближайшую дату, которая ещё не прошла.", "Please give one upcoming date."),
                    state=next_state, calendar_field=date_input(now.date()) if title else None)
    if not title:
        return _ask("deadline", ("Что именно нужно закончить?", "What exactly do you need to finish?"), state=next_state)
    if not day:
        return _ask("deadline", DEADLINE_DATE_QUESTION, state=next_state, calendar_field=date_input(now.date()))
    text = ("Проверьте название и срок в форме ниже, затем сохраните задачу.",
            "Review the title and due date in the form below, then save the task.")
    if channel == "telegram":
        text = (f"Откройте задачи Дейлы, чтобы сохранить «{title}» со сроком {day}.",
                f"Open Deyla tasks to save “{title}” with a due date of {day}.")
    return _form(text, {"kind": "deadline", **next_state}, channel, "/app/tasks")


async def _work(session, user, text: str, now: datetime, state: dict) -> dict:
    parsed = _when(text, now)
    invalid_date = dates.invalid_explicit_date(text, now.date()) or parsed.end_date is not None
    contents = text[:due.start()] if invalid_date and (due := WELCOME_DUE.search(text)) else text
    result = state.get("result") or _subject(contents, [] if invalid_date else parsed.spans)
    deadline = parsed.date or (datetime.fromisoformat(state["date"]).date() if state.get("date") else None)
    if invalid_date or (deadline and not now.date() <= deadline <= now.date() + timedelta(days=365)):
        deadline = None
    clock = parsed.time or (time.fromisoformat(state["time"]) if state.get("time") else None)
    if not result:
        return _ask("work", WORK_QUESTION, state={"date": deadline.isoformat() if deadline else None,
                                                  "time": clock.isoformat() if clock else None})
    calendar_field = date_input(now.date(), now.date() + timedelta(days=365))
    if not deadline:
        return _ask("work", ("К какому дню нужен рабочий результат?", "What day is the work due?"),
                    state={"result": result, "time": clock.isoformat() if clock else None}, calendar_field=calendar_field)
    plan = await goal_planning.guided_plan(session, user, result, now, deadline=deadline, clock=clock)
    return plan or _ask("work", ("До этого срока мало свободного времени. К какой другой дате можно подготовить результат?",
                                "There is little free time before that deadline. What other due date would work?"), state={"result": result},
                        calendar_field=calendar_field)


async def _workout(session, user, text: str, now: datetime, state: dict) -> dict:
    frequency = WORKOUT_FREQUENCY.search(text)
    count = state.get("count")
    parsed = _when(text, now)
    spans = list(parsed.spans)
    if frequency:
        token = (frequency["count"] or frequency["short"]).lower()
        count = int(token) if token.isdigit() else FREQUENCIES[token]
        spans.append(frequency.span())
    elif state.get("focus") and re.fullmatch(r"[1-7]", text):
        count = int(text)
    focus = _subject(text, spans) or state.get("focus")
    start = parsed.date or (datetime.fromisoformat(state["date"]).date() if state.get("date") else None)
    clock = parsed.time or (time.fromisoformat(state["time"]) if state.get("time") else None)
    if not focus or not count:
        question = WORKOUT_QUESTION
        if focus:
            question = ("Сколько раз в неделю удобно тренироваться?", "How many workouts per week work for you?")
        return _ask("workout", question, state={"focus": focus, "count": count, "date": start.isoformat() if start else None,
                                               "time": clock.isoformat() if clock else None},
                    replies=[str(value) for value in range(1, 8)] if focus else [])
    plan = await goal_planning.guided_plan(session, user, focus, now, sessions=count, start=start, clock=clock)
    return plan or _ask("workout", ("С какой даты начать тренировки?", "When should the workouts start?"),
                        state={"focus": focus, "count": count, "time": clock.isoformat() if clock else None},
                        calendar_field=date_input(now.date()))


async def _refine(session, user, event_id: int) -> dict:
    event = await session.scalar(select(Event).where(Event.id == event_id, Event.user_id == user.id)) if event_id <= 2_147_483_647 else None
    if not event:
        return {"kind": "answer", "text": tr("Не удалось найти эту задачу в вашем календаре.", "I could not find this task in your calendar."), "replies": []}
    from app.services import goal_step_metadata

    notes = await goal_step_metadata.for_events(session, [event.id])
    saved = goal_step_metadata.decode(notes.get(event.id), event.title)
    support = goal_step_metadata.fields(event.title, event.location, saved.get("context"), saved.get("guidance"))
    text = "" if support.get("step_support") else tr("К этому шагу нет дополнительных материалов.", "There is no additional material for this step.")
    return {"kind": "answer", "text": text, "replies": [], **support}


async def _welcome_deadline(session, user, text: str, now: datetime) -> bool:
    from app.services import chat, proactivity

    due = WELCOME_DUE.search(text)
    if not due or text.endswith("?") or chat.is_multi_part(text) or proactivity.PLANNING_REPLY.fullmatch(text) or goal_planning.EXPLICIT.match(text):
        return False
    if not _when(due["date"], now).date or not _subject(text[:due.start()], []):
        return False
    later_reply = select(ConversationMessage.id).where(
        ConversationMessage.user_id == user.id, ConversationMessage.role == "user",
        ConversationMessage.id > ProactivityDelivery.message_id,
    ).correlate(ProactivityDelivery).exists()
    return bool(await session.scalar(select(ProactivityDelivery.id).join(
        ConversationMessage, ConversationMessage.id == ProactivityDelivery.message_id,
    ).where(
        ProactivityDelivery.user_id == user.id, ProactivityDelivery.key == "welcome",
        ConversationMessage.hidden_at.is_(None), ~later_reply,
    )))


async def respond(session, user, text: str, channel: str) -> dict | None:
    from app.services import chat

    if match := REFINE.fullmatch(text):
        return await _refine(session, user, int(match[1]))
    for kind, pattern in (("calendar", CALENDAR), ("deadline", DEADLINE), ("workout", WORKOUT), ("work", WORK)):
        if match := pattern.match(text):
            state = {}
            details = text if kind == "calendar" else text[match.end():].lstrip(" :—–-,.")
            break
    else:
        if chat.command(text) or not text or len(text) > 2_500:
            return None
        state = await goal_planning.pending(session, user, key="guided_prompt", within=timedelta(days=1))
        if state and goal_planning.DECLINE.fullmatch(text):
            return {"kind": "answer", "text": tr("Хорошо. О чём хотите поговорить?", "Okay. What would you like help with?"), "replies": []}
        if UNRELATED_START.match(text) or chat.is_delete_request(text) or chat.is_complete_request(text) or chat.is_change_request(text):
            return None
        if not state:
            now = datetime.now(tasks.local_tz(user))
            if channel == "web" and await _welcome_deadline(session, user, text, now):
                return _deadline(text, now, {}, channel)
            return None
        kind = state["kind"]
        details = text

    if kind == "calendar":
        return _calendar(details, channel)
    now = datetime.now(tasks.local_tz(user))
    details = details[:2_500]
    if kind == "deadline":
        return _deadline(details, now, state, channel)
    if kind == "workout":
        return await _workout(session, user, details, now, state)
    return await _work(session, user, details, now, state)
