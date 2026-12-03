"""Rule-based goal intake, calendar slot allocation and confirmable drafts."""
import re
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from urllib.parse import quote

import httpx
from sqlalchemy import select

from app.core.lang import tr
from app.models.models import ConversationMessage
from app.services import dates, insights, tasks, travel_intake, travel_itinerary
from app.services.planning_input import date_input

TRAVEL = re.compile(r"поездк|поехать|отпуск|путешеств|турци|стамбул|\b(?:itinerary|trip|vacation|travel|istanbul|turkey)\b", re.I)
EXPLICIT = re.compile(r"^(?:(?:моя\s+)?цель\s*[:—–-]|my goal is\b|(?:составь|построй|подготовь|сделай|помоги составить)\s+(?:мне\s+)?(?:подробный\s+)?(?:план|маршрут)\s+(?:поездки|путешествия)|(?:распиши|спланируй)\s+(?:мне\s+)?(?:отпуск|поездку|путешествие)|plan (?:my |a )?(?:trip|vacation))", re.I)
PLACES = (
    (r"стамбул|istanbul", "Стамбул", "Istanbul"), (r"антал|antalya", "Анталья", "Antalya"),
    (r"бодрум|bodrum", "Бодрум", "Bodrum"), (r"измир|izmir", "Измир", "İzmir"),
    (r"каппадок|cappadoc", "Каппадокия", "Cappadocia"), (r"турци|turkey|türkiye", "Турция", "Turkey"),
    (r"париж|paris", "Париж", "Paris"), (r"рим(?:е|а)?\b|\brome", "Рим", "Rome"),
    (r"санкт[-– ]петербург|\b(?:saint|st\.?)\s+petersburg\b", "Санкт-Петербург", "Saint Petersburg"),
    (r"\bмоскв[ауыое]\b|\bmoscow\b", "Москва", "Moscow"),
)
SEA = re.compile(r"мор[яюе]|побереж|пляж|\b(?:sea|beach|coast)\b", re.I)
NEGATED = re.compile(r"(?:\bбез|\bне|\bисключи\w*|\bwithout|\bno|\bnot)(?:\s+[^,.;\n ]+){0,2}\s*$", re.I)
KEEP_PLACE = re.compile(r"^\s*(?:остав(?:ь(?:те)?|им)|keep)\s+(?:(?:только|only)\s+)?", re.I)
EXPLICIT_PLACE = re.compile(r"\b(?:поездк\w*|поехать|съездить|путешеств\w*|отпуск\w*|каникул\w*)\s+(?:в|на)\s+|\b(?:trip|travel|go|visit)\s+(?:to\s+)?", re.I)
PLACE_END = re.compile(r"[,.;!?\d]|\b(?:в|на|с|по|до|к|без|от|из|напрямую|in|on|at|from|through|until|for|without|and)\b", re.I)
TRAVEL_REQUEST = re.compile(r"(?:запланир|спланир|состав\w*\s+(?:мне\s+)?(?:план|маршрут)|распиш|разбей|хочу\s+(?:поехать|съездить)|itinerary|(?:plan|organize)\b)", re.I)
DELIVER = re.compile(r"^(?:сдать|отправить|submit|deliver|send)\s+", re.I)
GOAL_INTENT = re.compile(r"^(?:(?:я\s+)?хочу\s+(?:научиться|освоить|подготовить|выучить|достичь|построить|разработать|организовать)|моя\s+цель\b|i (?:want|would like) to (?:learn|prepare|build|achieve|organize))", re.I)
DECLINE = re.compile(r"^(?:стоп|отмен[аи]|позже|не сейчас|нет|cancel|stop|later|no|not now)[.!]?$", re.I)


@dataclass
class Step:
    title: str
    explanation: str | None
    benefit: str | None
    minutes: int
    day: date | None = None
    clock: time | None = None
    # Fixed commitments keep their exact time. Suggested activities can move within their day.
    fixed: bool = False
    support_context: dict[str, str] | None = None
    preferred_clock: time | None = None
    itinerary: dict | None = None


def _positive(pattern: re.Pattern, text: str):
    return [match for match in pattern.finditer(text)
            if not NEGATED.search(text[max(0, match.start() - 40):match.start()])]


def sea_preference(text: str) -> bool | None:
    seen = list(SEA.finditer(text))
    if not seen:
        return None
    match = seen[-1]
    return not NEGATED.search(text[max(0, match.start() - 40):match.start()])


ROUTE_PLACES = re.compile(
    r"\b(?:из\s+(?P<ru_origin>[^,.!?\d]+?)\s+в\s+(?P<ru_destination>[^,.!?]+)"
    r"|from\s+(?P<en_origin>[^,.!?\d]+?)\s+to\s+(?P<en_destination>[^,.!?]+))", re.I,
)
ORIGIN_PLACE = re.compile(r"\b(?:из|from)\s+([^,.!?\d]+)", re.I)


def _place_value(candidate: str) -> str | None:
    if separator := PLACE_END.search(candidate):
        candidate = candidate[:separator.start()]
    if match := travel_intake.MONTH_NAMED.search(candidate):
        candidate = candidate[:match.start()]
    candidate = " ".join(candidate.strip(" :–—-").split())
    if not travel_intake.looks_like_place(candidate):
        return None
    for pattern, ru, en in PLACES:
        if re.search(pattern, candidate, re.I):
            return tr(ru, en)
    return candidate[:160]


def travel_origin(text: str) -> str | None:
    if route := ROUTE_PLACES.search(text):
        return _place_value(route["ru_origin"] or route["en_origin"])
    if match := ORIGIN_PLACE.search(text):
        return _place_value(match[1])
    return None


def travel_place(text: str, *, answer: bool = False) -> str | None:
    caller_selected = KEEP_PLACE.match(text) or EXPLICIT_PLACE.search(text) or PLACES_REQUEST.match(text)
    route = ROUTE_PLACES.search(text)
    if route and (destination := _place_value(route["ru_destination"] or route["en_destination"])):
        return destination
    candidate = text[caller_selected.end():] if caller_selected else text
    # Prefer the supplied destination rather than changing the country into a city or vice versa.
    candidates = [(match.start(), tr(ru, en)) for pattern, ru, en in PLACES
                  for match in _positive(re.compile(pattern, re.I), candidate)]
    if candidates:
        return min(candidates)[1]
    if caller_selected or answer:
        return _place_value(candidate)
    return None


PLACES_REQUEST = re.compile(r"^(?:подбери|найди|составь|построй|предложи|распиши|find|build|suggest|plan)\s+(?:мне\s+|a\s+)?(?:пеший\s+)?(?:маршрут(?: путешествия| поездки)?|мероприятия(?: для поездки)?|экскурсии|(?:подробный )?план отдыха|программу отдыха|itinerary|events|walking route)(?:\s+(?:в|по|для|in|for|around)\s+|\s*$)", re.I)


def travel_request(text: str) -> bool:
    if PLACES_REQUEST.match(text):
        return True
    if TRAVEL.search(text) and TRAVEL_REQUEST.search(text):
        return True
    if len(text) > 2_000 or text.endswith("?"):
        return False
    # Natural follow-ups can consist of the city plus the stated duration/date.
    destination = travel_place(text)
    return bool(destination and (KEEP_PLACE.match(text) or travel_intake.TRIP_RANGE.search(text)
                                or travel_intake.DURATION.search(text) and travel_intake.MONTH_NAMED.search(text)))


DEPARTURE_TRANSPORTS = (
    (re.compile(r"вылет|самол[её]т|авиабилет|аэропорт|flight|plane|airport", re.I),
     ("Подготовиться к вылету", "Prepare for your flight"),
     ("Сверьте билет, правила багажа и время регистрации. Запланируйте трансфер в аэропорт с запасом.",
      "Check the ticket, baggage rules and check-in time. Allow extra time for the airport transfer.")),
    (re.compile(r"поезд(?:ом|е|а|у)?\b|железнодорож|\btrain\b", re.I),
     ("Подготовиться к отправлению поезда", "Prepare for your train departure"),
     ("Сверьте билет, вокзал и номер поезда. Проверьте путь к платформе и оставьте время на посадку.",
      "Check the ticket, station and train number. Find your platform and leave time to board.")),
    (re.compile(r"паром|отплыти|\bferr(?:y|ies)\b", re.I),
     ("Подготовиться к отправлению парома", "Prepare for your ferry departure"),
     ("Сверьте билет, терминал и время посадки. Проверьте правила для багажа и транспорта.",
      "Check your ticket, terminal and boarding time. Review the rules for luggage and vehicles.")),
)
RETURN_LEG = re.compile(r"(?:обратн\w*|обратно|возвращ\w*|\b(?:return|back)\b)[^.!?;\n]{0,55}", re.I)


OUTBOUND_MODES = (
    ("flight", DEPARTURE_TRANSPORTS[0][0]),
    ("train", DEPARTURE_TRANSPORTS[1][0]),
    ("ferry", DEPARTURE_TRANSPORTS[2][0]),
    ("bus", re.compile(r"автобус|\bbus\b", re.I)),
    ("car", re.compile(r"(?:на машине|на автомобиле|за рул[её]м)|\b(?:by car|driving)\b", re.I)),
    ("transit", re.compile(r"общественн\w* транспорт|\b(?:public transit|public transport)\b", re.I)),
    ("walking", re.compile(r"\b(?:пешком|on foot)\b", re.I)),
)
ARRIVAL_TITLES = {
    "flight": ("Перелёт и прибытие", "Flight and arrival"),
    "train": ("Дорога на поезде и прибытие", "Train journey and arrival"),
    "ferry": ("Дорога на пароме и прибытие", "Ferry journey and arrival"),
    "bus": ("Дорога на автобусе и прибытие", "Bus journey and arrival"),
    "car": ("Дорога на автомобиле и прибытие", "Drive and arrival"),
    "transit": ("Дорога на общественном транспорте", "Public transport journey"),
    "walking": ("Пеший маршрут до места прибытия", "Walking route to the destination"),
}


def travel_transport(text: str, *, returning: bool = False) -> str | None:
    return_leg = RETURN_LEG.search(text)
    if return_leg:
        text = text[return_leg.start():] if returning else text[:return_leg.start()]
    elif returning:
        return None
    candidates = [(match.start(), mode) for mode, pattern in OUTBOUND_MODES for match in _positive(pattern, text)]
    return min(candidates)[1] if candidates else None


def trip_context(destination: str | None = None, *, location: str | None = None,
                 origin: str | None = None, transport: str | None = None) -> dict[str, str]:
    return {key: value for key, value in (("destination", destination), ("location", location),
                                          ("origin", origin), ("transport", transport)) if value}


def departure_step(text):
    return_legs = RETURN_LEG.findall(text)
    candidates = " ".join(return_legs) or text
    transport = next(((title, explanation) for pattern, title, explanation in DEPARTURE_TRANSPORTS
                      if _positive(pattern, candidates)), None)
    if transport is not None:
        title, explanation = transport
    else:
        title = ("Собраться к отъезду", "Prepare for departure")
        explanation = ("Сверьте багаж, время выезда и дорогу до места отправления.",
                       "Check luggage, departure time and directions to your departure point.")
    return tr(*title), tr(*explanation), tr("Останется запас перед обратной дорогой.",
                                           "You leave a buffer for the return journey.")


def travel_steps(text, start, duration, destination, *, sea=None, origin=None, transport=None):
    if sea is None:
        sea = sea_preference(text)
    transport = transport or travel_transport(text)
    coast_days = min(2, max(0, duration - 1)) if sea else 0
    if sea and (match := re.search(r"(\d{1,2})\s*(?:дн\w*|days?)\s*(?:отд\w*\s*)?(?:у моря|на море|на пляже|at the beach|by the sea)", text, re.I)):
        coast_days = min(int(match[1]), max(0, duration - 1))
    landmarks = []
    if re.search(r"стамбул|istanbul", destination, re.I):
        landmarks = [
            (tr("Султанахмет и площадь Ипподром", "Sultanahmet and Hippodrome Square"), tr("Начните с площади и осмотрите окрестности пешком.", "Start at the square and explore the surrounding streets on foot.")),
            (tr("Дворец Топкапы", "Topkapı Palace"), tr("Проверьте доступность билетов на выбранную дату.", "Check ticket availability for the chosen date.")),
            (tr("Паром через Босфор", "Bosphorus ferry"), tr("Проверьте расписание паромов и выберите обратный рейс.", "Check the ferry timetable and choose a return crossing.")),
            (tr("Прогулка по Галате", "Galata walk"), tr("Пройдите от набережной к башне, оставив время на остановки.", "Walk from the waterfront to the tower with time for stops.")),
        ]
    elif re.search(r"санкт[-– ]петербург|(?:saint|st\.?) petersburg", destination, re.I):
        landmarks = [
            (tr("Эрмитаж", "Hermitage Museum"),
             tr("Выберите выставку или корпус и проверьте часы работы и билеты на выбранный день.",
                "Choose a collection or building and check opening hours and tickets for your chosen day.")),
            (tr("Русский музей", "State Russian Museum"),
             tr("Выберите, какие коллекции хотите увидеть, и сверьте адрес выбранного корпуса.",
                "Choose the collections you want to see and confirm the address of the building you’ll visit.")),
            (tr("Петропавловская крепость", "Peter and Paul Fortress"),
             tr("Спланируйте прогулку по крепости и отдельно проверьте доступность экспозиций.",
                "Plan a walk around the fortress and check which exhibitions are open.")),
        ]
    result = []
    for i in range(duration):
        day = start + timedelta(days=i)
        location = destination
        detail = None
        context = trip_context(destination, location=location)
        if i == 0:
            title = tr(*ARRIVAL_TITLES.get(transport, ("Дорога и прибытие", "Journey and arrival")))
            context = trip_context(destination, location=location, origin=origin, transport=transport)
        elif i >= duration - coast_days:
            title = tr("Переезд к морю", "Transfer to the coast") if i == duration - coast_days else tr("Утро у моря", "Morning by the sea")
            # An unspecified coast is not a map destination.
            context = {}
        elif i < len(landmarks):
            title, detail = landmarks[i]
            location = f"{title}, {destination}"
            context = trip_context(destination, location=location)
        else:
            title = tr("Пеший маршрут", "Walking route")
            context = trip_context(location=location)
        result.append(Step(f"{title} · {destination}" if i < duration - coast_days else title, detail, None, 75, day,
                           time(10), support_context=context))
        if duration > 20:
            continue  # The shared draft editor accepts 40 rows.
        if i == duration - 1:
            afternoon = departure_step(text)
            return_transport = travel_transport(text, returning=True) or transport
            afternoon_context = trip_context(origin, location=destination, origin=destination, transport=return_transport)
        elif i >= duration - coast_days:
            afternoon = (tr("Отдых на побережье", "Afternoon on the coast"), None, None)
            afternoon_context = {}
        elif landmarks and i == 0:
            title, detail = landmarks[0]
            afternoon = (title, detail, None)
            afternoon_context = trip_context(destination, location=f"{title}, {destination}")
        else:
            afternoon = (tr("Ужин", "Dinner"), None, None)
            afternoon_context = trip_context(destination, location=location)
        dinner = afternoon[0] == tr("Ужин", "Dinner")
        result.append(Step(*afternoon, 60, day, time(16), support_context=afternoon_context,
                           preferred_clock=time(19) if dinner else None))
    return result


# Each template records an observable result of completing the step.
TEMPLATES = [
    (r"портфолио|portfolio", ("Портфолио", "Portfolio"),
     [("Отобрать три работы", "Select three projects", "Для каждой выпишите свою роль и результат.", "Write down your role and the outcome for each.", "Готов набор примеров для показа.", "You have a set of examples to show."),
      ("Оформить кейсы", "Write up the cases", "Добавьте задачу, ход работы и иллюстрацию.", "Add the brief, your process and an illustration.", "Читателю видно, как вы решаете задачи.", "Readers can see how you solve problems."),
      ("Проверить и собрать портфолио", "Review and assemble the portfolio", "Откройте ссылки и проверьте подписи.", "Open the links and check captions.", "Подборкой можно делиться.", "The portfolio is ready to share.")]),
    (r"экзамен|выучить|изучить|освоить|exam|study|learn", ("Обучение", "Learning"),
     [("Разобрать темы", "List the topics", "Отметьте темы, в которых пока не уверены.", "Mark the topics you are unsure about.", "Видно, с чего начать повторение.", "You know where to start revision."),
      ("Провести тренировку", "Practise the material", "Решите задания по самой трудной теме.", "Work through exercises on the hardest topic.", "Появятся примеры для разбора ошибок.", "You have examples for reviewing mistakes."),
      ("Проверить знания", "Check your understanding", "Ответьте на контрольные вопросы без подсказок.", "Answer practice questions without notes.", "Видно, какие темы ещё повторить.", "You can see what still needs revision.")]),
    (r"презентац|доклад|отч[её]т|presentation|report", ("Подготовка доклада", "Report writing"),
     [("Собрать материалы", "Gather material", "Отберите цифры и примеры для главного вывода.", "Choose figures and examples for the main finding.", "Под рукой будут основания для вывода.", "You have evidence for your conclusion."),
      ("Подготовить черновик", "Prepare a draft", "Соберите аргументы в порядке изложения.", "Arrange the arguments in presentation order.", "Есть версия для обратной связи.", "You have a version to share for feedback."),
      ("Проверить итоговую версию", "Review the final version", "Сверьте выводы, источники и требования к сдаче.", "Check conclusions, sources and submission requirements.", "Материал готов к передаче.", "The material is ready for delivery.")]),
]

def project_steps(goal, now):
    parts = [part.strip(" •-") for part in re.split(r"\s*(?:[;\n]|,\s*(?=[^\W\d_]+(?:ть|ти)\b)|\s+(?:и|and)\s+(?=(?:[а-яё]+(?:ть|ти)\b|buy\b|check\b|call\b|send\b|finish\b)))\s*", goal, flags=re.I) if part.strip(" •-")]
    if len(parts) > 1:
        steps = []
        for part in parts:
            when = dates.parse(part, now)
            title = dates.strip_spans(part, when.spans).strip(" ,—-") or part
            steps.append(Step(title, None, None, 30, when.date, when.time, bool(when.time)))
        return steps, None
    for pattern, topic, template in TEMPLATES:
        if re.search(pattern, goal, re.I):
            break
    else:
        when = dates.parse(goal, now)
        title = dates.strip_spans(goal, when.spans).strip(" ,—-") or goal
        return [Step(title, None, None, 35, when.date, when.time, bool(when.time))], None
    return [Step(f"{tr(a,b)} · {goal}", tr(c,d), tr(e,f), 35) for a,b,c,d,e,f in template], tr(*topic)


async def public_reference(topic, en):
    """Query only a public topic label; never send the conversation, itinerary dates or calendar."""
    origin = "https://en.wikipedia.org" if en else "https://ru.wikipedia.org"
    params = {"action": "query", "format": "json", "formatversion": 2, "generator": "search",
              "gsrsearch": topic, "gsrlimit": 1, "prop": "extracts", "exintro": 1, "explaintext": 1, "exchars": 700}
    try:
        async with httpx.AsyncClient(timeout=3.0, headers={"User-Agent": "DeylaGoalPlanner/1.0 (https://deyla.tech)"}) as client:
            response = await client.get(origin + "/w/api.php", params=params)
            response.raise_for_status()
            pages = response.json().get("query", {}).get("pages") or []
            if not pages:
                return None
            page = pages[0]
            text = re.sub(r"\([^()]{0,180}\)|\[[^\]]{0,30}\]", "", page["extract"][:700])
            sentence = re.search(r"(?:^|[.!?]\s+)([^.!?\n]{20,260}[.!?])(?:\s|$)", " ".join(text.split()))
            if sentence:
                return {"text": sentence[1].strip(), "url": origin + "/wiki/" + quote(page["title"].replace(" ", "_"))}
    except (httpx.HTTPError, KeyError, TypeError, ValueError, AttributeError, IndexError):
        pass
    return None


def allocate(steps, start, end, profile, events, now, arrival=None, departure=None, hours=None, *, ordered=False):
    """Place exact commitments first, then flexible work in input order without moving existing events."""
    busy = [(e.start_at, e.end_at) for e in events if e.status != "cancelled" and (not e.all_day or e.is_fixed or e.imported)]
    slots = {}
    earliest = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
    for idx, step in sorted(enumerate(steps), key=lambda pair: not pair[1].fixed):
        for offset in range((end - start).days + 1):
            day = start + timedelta(days=offset)
            if step.day and day != step.day:
                continue
            begin = datetime.combine(day, insights.day_start(profile, day), now.tzinfo)
            finish = datetime.combine(day, insights.day_end(profile, day), now.tzinfo)
            if hours:
                begin = datetime.combine(day, hours[0], now.tzinfo)
                finish = datetime.combine(day, hours[1], now.tzinfo)
            if step.clock:
                desired = datetime.combine(day, step.clock, now.tzinfo)
                if step.fixed:
                    begin, finish = desired, desired + timedelta(minutes=step.minutes)
                else:
                    begin = max(begin, desired)
            begin = max(begin, earliest)
            if arrival and day == start:
                begin = max(begin, datetime.combine(day, arrival, now.tzinfo))
            if departure and day == end:
                finish = min(finish, datetime.combine(day, departure, now.tzinfo))
            duration = timedelta(minutes=step.minutes)
            preferred = max(begin, datetime.combine(day, step.preferred_clock, now.tzinfo)) if step.preferred_clock else begin
            candidates = (preferred, begin) if preferred > begin else (begin,)
            for candidate in candidates:
                for left, right in sorted(busy):
                    if left >= candidate + duration:
                        break
                    if right > candidate:
                        candidate = right.astimezone(now.tzinfo)
                if candidate + duration <= finish:
                    slots[idx] = (candidate, candidate + duration)
                    if step.itinerary and step.itinerary["kind"] == "event":
                        busy.append((candidate - timedelta(minutes=15), candidate + duration))
                    else:
                        busy.append(slots[idx])
                    if ordered and not step.fixed:
                        earliest = candidate + duration
                    break
            if idx in slots:
                break
        if idx not in slots:
            return None
    return [slots[i] for i in range(len(steps))]


def clarification(goal, answers, question, field="travel", *, calendar_field=None, trip=None):
    state = {"goal": goal, "answers": list(answers), "field": field}
    if trip is not None:
        state["travel"] = trip.snapshot()
    return {"kind": "answer", "text": question, "onboarding_planning": True, "replies": [],
            "goal_clarification": state, **(calendar_field or {})}


async def pending(session, user, *, key="goal_clarification", within=None):
    # Inbox polling can insert an unsolicited offer between the question and its answer.
    from sqlalchemy import func
    previous_user = select(func.max(ConversationMessage.id)).where(
        ConversationMessage.user_id == user.id, ConversationMessage.role == "user",
        ConversationMessage.hidden_at.is_(None)).scalar_subquery()
    candidates = select(ConversationMessage.reply).where(
        ConversationMessage.user_id == user.id, ConversationMessage.hidden_at.is_(None),
        ConversationMessage.role == "assistant", ConversationMessage.id > func.coalesce(previous_user, 0),
    )
    if within is not None:
        candidates = candidates.where(ConversationMessage.created_at >= func.now() - within)
    replies = await session.scalars(candidates.order_by(ConversationMessage.id.desc()))
    for reply in replies:
        if isinstance(reply, dict) and key in reply:
            return reply[key]
    return None


async def travel_followup(session, user, text):
    """Handle a repeated range or broad time preference immediately following a travel proposal."""
    from app.services import chat

    daytime = re.fullmatch(r"(?:дн[её]м|в дневное время|daytime|in the afternoon)[.!]?", text, re.I)
    if not daytime and not travel_intake.TRIP_RANGE.fullmatch(text):
        return None
    draft_id = await pending(session, user, key="draft_id")
    if draft_id is None:
        return None
    try:
        draft = await chat.get_draft(session, user, draft_id)
    except chat.DraftNotFound:
        return None
    if not draft.travel_options:
        return None
    tz = tasks.local_tz(user)
    now = datetime.now(tz)
    days = [date.fromisoformat(item["date"]) for item in draft.items]
    first, last = min(days), max(days)
    if not daytime:
        entered = travel_intake.Trip(month=first.replace(day=1))
        entered.read(text, now)
        if (entered.start, entered.end) == (first, last):
            return chat.proposal(draft, tz)
        return None
    steps = []
    for index, item in enumerate(draft.items):
        view = chat.item_view(item, index, tz)
        begin, end = datetime.fromisoformat(view["start"]), datetime.fromisoformat(view["end"])
        if view["all_day"] or begin.date() != end.date():
            return chat.proposal(draft, tz, note=tr("Уточните время в строках плана.", "Set the times in the itinerary rows."))
        fixed = bool(item.get("fixed"))
        steps.append(Step(item["title"], None, None, int((end-begin).total_seconds() // 60),
                          begin.date(), begin.time() if fixed else None, fixed))
    events = await tasks.events_between(session, user, datetime.combine(first, time.min, tz),
                                       datetime.combine(last + timedelta(days=1), time.min, tz), limit=10000)
    slots = allocate(steps, first, last, user.profile or {}, events, now, hours=(time(12), time(18)))
    if slots is None:
        return chat.proposal(draft, tz, note=tr("Между 12:00 и 18:00 не хватает свободного времени. Выберите время в плане.",
                                               "There is insufficient free time between noon and 6 pm. Choose times in the itinerary."))
    draft.items = [dict(item, time=begin.strftime("%H:%M"), end_time=end.strftime("%H:%M"))
                   for item, (begin, end) in zip(draft.items, slots)]
    reply = chat.proposal(draft, tz)
    await chat.update_draft_messages(session, user, draft.id, reply)
    await session.commit()
    return reply


def flight_time(text, pattern):
    match = re.search(rf"(?:{pattern})\w*[^\d\n,;]{{0,22}}([01]?\d|2[0-3])[:.]([0-5]\d)", text, re.I)
    return time(int(match[1]), int(match[2])) if match else None


async def discover_trip(destination, start, end, *, en):
    from services.travel_discovery import discover

    return await discover(destination, start, end, en=en)


async def plan(session, user, goal, answers=(), *, field=None, two_day=False, travel=None):
    from app.services import chat

    tz = tasks.local_tz(user)
    now = datetime.now(tz)
    text = "\n".join((goal, *answers))
    en = user.language == "en"
    arrival = departure = hours = None
    trip = None
    if field == "slots" and answers:
        available = dates.parse(answers[-1], now)
        if available.time and available.end_time and available.time < available.end_time:
            hours = available.time, available.end_time
    if travel is not None or TRAVEL.search(goal) or travel_request(goal):
        trip = travel_intake.Trip.restore(travel)
        messages = [(answers[-1], field)] if travel is not None and answers else [
            (goal, None), *((message, field) for message in answers),
        ]
        for message, current_field in messages:
            trip.read(message, now, current_field)
            place = travel_place(message, answer=current_field == "travel_destination")
            if place:
                trip.destination = place
            if origin := travel_origin(message):
                trip.origin = origin
            if transport := travel_transport(message):
                trip.transport = transport
            if (sea := sea_preference(message)) is not None:
                trip.sea = sea
            elif (keep := KEEP_PLACE.match(message)) and re.search(r"\b(?:только|only)\b", keep[0], re.I):
                trip.sea = False
        if prompt := trip.prompt(now.date()):
            next_field, question, calendar_field = prompt
            if "planning_input" in calendar_field:
                calendar_field["planning_input"]["purpose"] = next_field
            return clarification(goal, answers, question, next_field, calendar_field=calendar_field, trip=trip)
        start, end = trip.start, trip.end
        duration = (end - start).days + 1
        steps = travel_steps(text, start, duration, trip.destination, sea=trip.sea or False,
                             origin=trip.origin, transport=trip.transport)
        topic = None
        arrival = flight_time(text, r"прил[её]т|прибыт|arriv")
        departure = flight_time(text, r"вылет|отъезд|depart")
        if departure and duration <= 20:
            # Put the departure preparation before the flight even when it leaves early.
            steps[-1].clock = None
    else:
        if re.fullmatch(r"(?:хочу\s+)?(?:достичь цели|проект|подготовиться|план|цель|goal|project|prepare)[.! ]*", goal, re.I) and not answers:
            return clarification(goal, answers, tr("Какой конкретный результат хотите получить?", "What result would you like to achieve?"), "outcome")
        subject = answers[-1] if answers and field in ("outcome", "subset") else goal
        deadline, subject = chat.take_deadline(subject, now)
        if not deadline and (by := re.search(r"\s+(?:до|к|by)\s+(.+)$", subject, re.I)):
            deadline = chat.deadline_value(dates.parse(by[1], now))
            if deadline:
                subject = subject[:by.start()]
        if field == "project_deadline" and answers:
            deadline = chat.deadline_value(dates.parse(answers[-1], now))
            if not deadline:
                return clarification(goal, answers, tr("Укажите дату дедлайна.", "Enter the due date."), "project_deadline",
                                     calendar_field=date_input(now.date(), now.date() + timedelta(days=365)))
        steps, topic = project_steps(subject, now)
        if len(steps) > 40:
            return clarification(goal, answers, tr("Какие из этих дел (до 40) включить в первый черновик?", "Which of these commitments (up to 40) should go into the first draft?"), "subset")
        tomorrow = now.date() + timedelta(days=1)
        parsed_day = dates.parse(subject, now).date
        exact_days = [step.day for step in steps if step.day]
        start = min(exact_days + [parsed_day or tomorrow])
        if field == "slots" and answers and available.date:
            for step in steps:
                if step.day:
                    step.day += available.date - start
            start = available.date
            exact_days = [step.day for step in steps if step.day]
        if two_day and not deadline and not parsed_day and not exact_days:
            if DELIVER.match(subject):
                steps = ([steps[0], Step(subject, None, None, 30)]
                         if len(steps) > 1 else steps)
            for index, step in enumerate(steps):
                step.day = start + timedelta(days=int(index > 0))
        end = max([start + timedelta(days=6), *exact_days])
        if deadline:
            end = date.fromisoformat(deadline[:10])
            start = min(start, end)
            if "T" in deadline:
                departure = time.fromisoformat(deadline.split("T")[1])
        if deadline and (end < now.date() or (end - start).days > 365):
            return clarification(goal, answers, tr("К какой дате в пределах года нужен результат?", "What due date within the next year do you need?"),
                                 "project_deadline", calendar_field=date_input(now.date(), now.date() + timedelta(days=365)))
        if start < now.date() or (end - start).days > 365:
            return clarification(goal, answers, tr("Какую ближайшую дату использовать для плана?", "Which upcoming date should I use for the plan?"),
                                 "slots", calendar_field=date_input(now.date(), end if deadline else None))
    found = await discover_trip(trip.destination, start, end, en=en) if trip else None
    city_zone = travel_itinerary.destination_zone(trip.destination, found.events) if trip else None
    schedule_zone = city_zone or tz
    schedule_now = now.astimezone(schedule_zone)
    events = await tasks.events_between(session, user, datetime.combine(start, time.min, schedule_zone),
                                       datetime.combine(end + timedelta(days=1), time.min, schedule_zone), limit=10000)
    trip_note = None
    if trip:
        steps = travel_itinerary.enrich(steps, trip, found, text, schedule_zone, events, arrival, departure)
        if city_zone:
            for step in steps:
                step.itinerary["destination_timezone"] = str(city_zone)
        timed_events = sum(step.fixed for step in steps)
        if timed_events:
            trip_note = tr("В расписание включены опубликованные мероприятия. Проверьте наличие мест у организатора.",
                          "The itinerary includes published events. Check availability with the organiser.")
        elif found.event_sources:
            trip_note = tr("В проверенных афишах на выбранные даты не нашлось подходящего по времени мероприятия.",
                          "The checked listings did not yield an event that fits your dates and schedule.")
        else:
            trip_note = tr("Афиша на эти даты не подтверждена. Время посещений предложено для планирования.",
                          "Event listings for these dates are unconfirmed. Visit times are suggested.")
        if not found.places:
            trip_note += " " + tr("Для остановок использован местный шаблон маршрута.", "The stops use the local itinerary template.")
    if trip:
        steps, slots, reduced = travel_itinerary.schedule(steps, trip, user.profile or {}, events, schedule_now, arrival, departure)
        if reduced:
            trip_note += " " + tr("В загруженные дни оставлены только остановки, которые помещаются в календарь.",
                                  "Crowded days show only the stops that fit your calendar.")
    else:
        slots = allocate(steps, start, end, user.profile or {}, events, now, arrival, departure, hours)
    if not slots:
        if trip is not None:
            return clarification(goal, answers, tr("В выбранные даты не хватает свободного времени. С какого дня начать поездку?",
                                                    "There is not enough time on the selected dates. What day should the trip start?"),
                                 "travel_reschedule", calendar_field=date_input(now.date()), trip=trip)
        return clarification(goal, answers, tr("На какую дату перенести начало плана?", "On what other date should the plan start?"),
                             "slots", calendar_field=date_input(now.date()))
    note = tr("Время предложено по вашему календарю. Проверьте шаги перед сохранением.", "The suggested times fit your calendar. Review the steps before saving.")
    if trip_note:
        note += " " + trip_note
        if city_zone and str(city_zone) != str(tz):
            note += " " + tr(f"Часовой пояс на месте — {city_zone}; в календаре — {tz}.",
                              f"The destination uses {city_zone}; your calendar uses {tz}.")
        elif not city_zone:
            note += " " + tr(f"Часовой пояс места не подтверждён, используется {tz}.",
                              f"The destination timezone is unconfirmed; times use {tz}.")
    if topic:
        source = await public_reference(topic, en)
        if source:
            note += "\n" + tr("Справка", "Background") + f" ({topic}): {source['text']} {source['url']}"
        else:
            note += " " + tr("Веб-справку получить не удалось.", "Online background information was unavailable.")
    return await _step_proposal(session, user, steps, slots, now, tr("План по вашей цели", "Your goal plan"), note,
                                travel_options=travel_intake.options_for(trip, text) if trip else None)


async def _step_proposal(session, user, steps, slots, now, title, note, *, travel_options=None):
    from app.services import chat

    items = []
    for idx, (step, (begin, finish)) in enumerate(zip(steps, slots)):
        begin, finish = begin.astimezone(now.tzinfo), finish.astimezone(now.tzinfo)
        parsed = dates.Parsed(date=begin.date(), time=begin.time(), end_time=finish.time(),
                              end_date=finish.date() if finish.date() > begin.date() else None)
        item = chat.build_item(step.title, parsed, now, fixed=step.fixed)
        context = step.support_context or {}
        details = "\n".join(filter(None, (step.explanation, step.benefit)))
        item.update(goal_step_id=idx, explanation=step.explanation, benefit=step.benefit,
                    description=details or None, support_context=context, location=context.get("location"))
        if step.itinerary:
            item["itinerary_detail"] = step.itinerary
        items.append(item)
    if travel_options:
        items.sort(key=lambda item: (item["date"], item["time"]))
    draft = await chat.create_draft(session, user, items, travel_options=travel_options)
    return chat.proposal(draft, now.tzinfo, answer=title, note=note)


WORKOUT_PATTERNS = {
    "run": re.compile(r"бег|пробеж|run(?:ning)?", re.I),
    "strength": re.compile(r"силов|гантел|тренаж[её]р|strength|weights|gym", re.I),
}


def workout_steps(focus, count, start, clock):
    if WORKOUT_PATTERNS["run"].search(focus):
        main = tr("Чередуйте лёгкий бег и ходьбу. Держите темп, при котором ещё можно разговаривать.",
                  "Alternate easy running with walking. Keep a pace at which you can still talk.")
    elif WORKOUT_PATTERNS["strength"].search(focus):
        main = tr("Выберите несколько знакомых упражнений. Начните с лёгкой нагрузки и записывайте подходы.",
                  "Choose a few familiar exercises. Start with a light load and log your sets.")
    else:
        main = None
    warmup = tr("Начните с пяти минут лёгкой разминки.", "Start with five minutes of gentle warm-up.")
    first = tr("Запишите длительность и ощущения, чтобы выбрать нагрузку на следующую тренировку.",
               "Log the duration and how you felt so you can choose the next session's effort.")
    followup = tr("Сравните ощущения с прошлой тренировкой и решите, сохранять ли ту же нагрузку.",
                  "Compare how you felt with last time and decide whether to keep the same effort.")
    recovery = tr("Сделайте лёгкую прогулку или мягкую разминку вместо интенсивной нагрузки.",
                  "Take an easy walk or do gentle mobility work.")
    steps = []
    for index in range(count):
        day = start + timedelta(days=index * 7 // count)
        light = count > 4 and index % 2 == 1
        label = tr("Лёгкое восстановление", "Easy recovery") if light else tr("Тренировка", "Workout")
        guidance = (recovery if light else f"{warmup} {main}") if main else None
        benefit = (first if index == 0 else followup) if main else None
        steps.append(Step(f"{label} {index + 1} · {focus}", guidance, benefit, 20 if light else 30, day, clock))
    return steps


def work_steps(result, now):
    if re.search(r"смет|\bestimates?\b|\bquotes?\b", result, re.I):
        estimates = [
            (("Выписать позиции сметы", "List estimate items"),
             ("Зафиксируйте объёмы, единицы измерения и ставки по каждой позиции.",
              "Record quantities, units and rates for each line item."),
             ("Объём работ и единичные цены видны отдельно.", "Scope and unit prices are visible separately."), 20),
            (("Рассчитать итог сметы", "Calculate the total estimate"),
             ("Умножьте объём на ставку, сложите позиции и проверьте, включены ли налоги и доставка.",
              "Multiply each quantity by its rate, total the lines, and check whether taxes and delivery are included."),
             ("Итог включает оговорённые расходы.", "The total includes the agreed costs."), 40),
            (("Проверить и отправить смету", "Review and send the estimate"),
             ("Проверьте валюту, срок действия сметы и условия оплаты перед отправкой клиенту.",
              "Check the currency, quote validity and payment terms before sending it to the client."),
             ("Клиент видит цену и условия оплаты.", "The client can see the price and payment terms."), 20),
        ]
        return [Step(f"{tr(*title)} · {result}", tr(*detail), tr(*benefit), duration)
                for title, detail, benefit, duration in estimates]
    return project_steps(result, now)[0]


async def guided_plan(session, user, result, now, *, deadline=None, clock=None, sessions=None, start=None):
    if sessions is None:
        start, end = now.date(), deadline
        steps = work_steps(result, now)
        title = tr("Рабочий план", "Work plan")
    else:
        start = start or now.date() + timedelta(days=1)
        end = start + timedelta(days=6)
        steps = workout_steps(result, sessions, start, clock)
        title = tr("План тренировок на неделю", "Workout plan for the week")
    if not now.date() <= start <= end <= now.date() + timedelta(days=365):
        return None
    tz = now.tzinfo
    events = await tasks.events_between(
        session, user, datetime.combine(start, time.min, tz), datetime.combine(end + timedelta(days=1), time.min, tz), limit=10000,
    )
    slots = allocate(steps, start, end, user.profile or {}, events, now, departure=clock if sessions is None else None,
                     ordered=sessions is None)
    if not slots:
        return None
    note = tr("Время предложено по вашему календарю. Проверьте шаги перед сохранением.",
              "The suggested times fit your calendar. Review the steps before saving.")
    return await _step_proposal(session, user, steps, slots, now, title, note)
