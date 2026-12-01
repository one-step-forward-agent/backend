"""Rule-based goal intake, calendar slot allocation and confirmable drafts."""
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from urllib.parse import quote

import httpx
from sqlalchemy import select

from app.core.lang import tr
from app.models.models import ConversationMessage
from app.services import dates, insights, tasks

TRAVEL = re.compile(r"поездк|поехать|отпуск|путешеств|турци|стамбул|\b(?:itinerary|trip|vacation|travel|istanbul|turkey)\b", re.I)
EXPLICIT = re.compile(r"^(?:(?:моя\s+)?цель\s*[:—–-]|my goal is\b|(?:составь|построй|подготовь|сделай|помоги составить)\s+(?:мне\s+)?(?:подробный\s+)?(?:план|маршрут)\s+(?:поездки|путешествия)|(?:распиши|спланируй)\s+(?:мне\s+)?(?:отпуск|поездку|путешествие)|plan (?:my |a )?(?:trip|vacation))", re.I)
PLACES = (
    (r"стамбул|istanbul", "Стамбул", "Istanbul"), (r"антал|antalya", "Анталья", "Antalya"),
    (r"бодрум|bodrum", "Бодрум", "Bodrum"), (r"измир|izmir", "Измир", "İzmir"),
    (r"каппадок|cappadoc", "Каппадокия", "Cappadocia"), (r"турци|turkey|türkiye", "Турция", "Turkey"),
    (r"париж|paris", "Париж", "Paris"), (r"рим(?:е|а)?\b|\brome", "Рим", "Rome"),
)
SEA = re.compile(r"мор[яюе]|побереж|пляж|\b(?:sea|beach|coast)\b", re.I)
MONTH = rf"(?:{dates.MONTH_FORMS}|{dates.ENGLISH_MONTH_FORMS})"
TRIP_RANGE = re.compile(rf"\b(?:с\s+|from\s+)?(\d{{1,2}})\s*(?:[-–—]|по|до|to)\s*(\d{{1,2}})\s+({MONTH})(?:\s+(20\d{{2}}))?\b", re.I)
DURATION = re.compile(r"\b(\d{1,3})\s*[- ]?\s*(?:дней|дн[яе]|день|days?)\b", re.I)
TRAVEL_REQUEST = re.compile(r"(?:спланир|состав\w*\s+(?:мне\s+)?(?:план|маршрут)|распиш|разбей|хочу\s+(?:поехать|съездить)|itinerary|(?:plan|organize)\b)", re.I)
DELIVER = re.compile(r"^(?:сдать|отправить|submit|deliver|send)\s+", re.I)
GOAL_INTENT = re.compile(r"^(?:(?:я\s+)?хочу\s+(?:научиться|освоить|подготовить|выучить|достичь|построить|разработать|организовать)|моя\s+цель\b|i (?:want|would like) to (?:learn|prepare|build|achieve|organize))", re.I)
WEEK = re.compile(r"\b(?:недел[юя]|(?:a |one )?week)\b", re.I)
DECLINE = re.compile(r"^(?:стоп|отмен[аи]|позже|не сейчас|нет|cancel|stop|later|no|not now)[.!]?$", re.I)


@dataclass
class Step:
    title: str
    explanation: str
    benefit: str
    minutes: int
    day: date | None = None
    clock: time | None = None
    # Fixed commitments keep their exact time. Suggested activities can move within their day.
    fixed: bool = False


def month_number(token):
    token = token.lower()
    if token in dates.ENGLISH_MONTHS:
        return dates.ENGLISH_MONTHS.index(token) + 1
    return next(i for i, prefix in enumerate(dates.MONTH_PREFIXES, 1) if token.startswith(prefix))


def trip_dates(text, now):
    """Return start, duration and whether the start is an assumption."""
    if match := TRIP_RANGE.search(text):
        month = month_number(match[3])
        year = int(match[4] or now.year)
        try:
            start = date(year, month, int(match[1]))
            if not match[4] and start < now.date():
                start = start.replace(year=year + 1)
            end = start.replace(day=int(match[2]))
            return start, (end - start).days + 1, False
        except ValueError:
            return None, None, False
    if match := re.search(r"(20\d\d-\d\d-\d\d)\s*(?:до|по|to|through|[—–])\s*(20\d\d-\d\d-\d\d)", text, re.I):
        try:
            start, end = date.fromisoformat(match[1]), date.fromisoformat(match[2])
        except ValueError:
            return None, None, False
        return start, (end - start).days + 1, False
    parsed = dates.parse(text, now)
    start = parsed.date
    count = DURATION.search(text)
    duration = int(count[1]) if count else 7 if WEEK.search(text) else None
    if start and not parsed.end_date and (split := re.split(r"\s+(?:to|through)\s+", text, maxsplit=1, flags=re.I)) and len(split) == 2:
        last = dates.parse(split[1], now).date
        if last:
            duration = (last - start).days + 1
    if parsed.date and parsed.end_date and parsed.end_date >= parsed.date:
        duration = (parsed.end_date - parsed.date).days + 1
    # A duration before a month is not its day number.
    if match := re.search(rf"\b({MONTH})\b(?:\s+(20\d{{2}}))?", text, re.I):
        month = month_number(match[1])
        if not re.search(rf"\b\d{{1,2}}\s+(?:{MONTH})\b|\b(?:{dates.ENGLISH_MONTH_FORMS})\s+\d{{1,2}}\b", text, re.I):
            year = int(match[2] or (now.year + (month < now.month)))
            start = date(year, month, 1)
            if start < now.date() and (year, month) == (now.year, now.month):
                start = now.date()
            return start, duration, True
    return start, duration, False


def places(text):
    return [tr(ru, en) for pattern, ru, en in PLACES if re.search(pattern, text, re.I)]


def travel_place(text, known):
    if known:
        return known[0]
    match = re.search(r"(?i:поездк[ауие]\s+в|поехать\s+в|путешеств\w*\s+(?:в|по)|trip to|visit|посмотреть)\s+([A-ZА-ЯЁ][\w-]*(?:\s+[A-ZА-ЯЁ][\w-]*)?)", text)
    return match[1] if match else None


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


def departure_step(text):
    return_legs = RETURN_LEG.findall(text)
    candidates = " ".join(return_legs) or text
    transport = next(((title, explanation) for pattern, title, explanation in DEPARTURE_TRANSPORTS
                      if pattern.search(candidates)), None)
    if transport is not None:
        title, explanation = transport
    else:
        title = ("Собраться к отъезду", "Prepare for departure")
        explanation = ("Сверьте багаж, время выезда и дорогу до места отправления.",
                       "Check luggage, departure time and directions to your departure point.")
    return tr(*title), tr(*explanation), tr("Останется запас перед обратной дорогой.",
                                           "You leave a buffer for the return journey.")


def travel_steps(text, start, duration, destination):
    sea = SEA.search(text)
    coast_days = min(2, duration) if sea else 0
    if sea and (match := re.search(r"(\d{1,2})\s*(?:дн\w*|days?)\s*(?:отд\w*\s*)?(?:у моря|на море|на пляже|at the beach|by the sea)", text, re.I)):
        coast_days = min(int(match[1]), duration)
    landmarks = []
    if re.search(r"стамбул|istanbul", text, re.I):
        landmarks = [
            (tr("Султанахмет и площадь Ипподром", "Sultanahmet and Hippodrome Square"), tr("Начните с площади и осмотрите окрестности пешком.", "Start at the square and explore the surrounding streets on foot.")),
            (tr("Дворец Топкапы", "Topkapı Palace"), tr("Проверьте доступность билетов на выбранную дату.", "Check ticket availability for the chosen date.")),
            (tr("Паром через Босфор", "Bosphorus ferry"), tr("Проверьте расписание паромов и выберите обратный рейс.", "Check the ferry timetable and choose a return crossing.")),
            (tr("Прогулка по Галате", "Galata walk"), tr("Пройдите от набережной к башне, оставив время на остановки.", "Walk from the waterfront to the tower with time for stops.")),
        ]
    result = []
    for i in range(duration):
        day = start + timedelta(days=i)
        if i >= duration - coast_days:
            if i == duration - coast_days and i > 0:
                title = tr("Переезд к морю", "Transfer to the coast")
                detail = tr("Выберите курорт, сверьте транспорт и заезд в отель.", "Choose a resort and check transport and hotel check-in.")
                benefit = tr("На переезд выделено отдельное время.", "Travel time has its own slot.")
            else:
                title, detail, benefit = tr("Утро у моря", "Morning by the sea"), tr("Выберите пляж рядом с местом проживания.", "Choose a beach close to your accommodation."), tr("Больше времени на отдых без долгой дороги.", "More time to relax with a short journey.")
        elif i == 0:
            title, detail, benefit = tr("Прибытие и размещение", "Arrival and check-in"), tr("Сверьте трансфер, адрес и время заселения.", "Check the transfer, address and check-in time."), tr("После дороги останется запас времени.", "You have time to settle in after travelling.")
        elif landmarks and i <= len(landmarks):
            title, detail = landmarks[i % len(landmarks)]
            benefit = tr("Один основной пункт оставляет время осмотреть место без спешки.", "One main visit leaves time to explore without rushing.")
        else:
            title, detail, benefit = tr("Пеший маршрут", "Walking route"), tr("Выберите район и отметьте две остановки на карте.", "Pick a neighbourhood and mark two stops on the map."), tr("Понятны расстояния и порядок остановок.", "The walking distances and order of stops are clear.")
        result.append(Step(f"{title} · {destination}" if i < duration - coast_days else title, detail, benefit, 75, day, time(10)))
        if duration > 20:
            continue  # The shared draft editor accepts 40 rows.
        if i == duration - 1:
            afternoon = departure_step(text)
        elif i >= duration - coast_days:
            afternoon = (tr("Отдых на побережье", "Afternoon on the coast"), tr("Оставьте свободный блок для пляжа или набережной.", "Reserve the afternoon for the beach or waterfront."), tr("Полноценный отдых после переездов.", "Time to unwind after travelling."))
        elif landmarks and i == 0:
            afternoon = (*landmarks[0], tr("Первая прогулка поможет освоиться в городе.", "The first walk helps you get your bearings."))
        else:
            afternoon = (tr("Свободная прогулка и ужин", "Neighbourhood walk and dinner"), tr("Подберите кафе рядом с последней остановкой маршрута.", "Choose a café near the final stop of the day."), tr("Меньше времени уйдёт на обратную дорогу.", "A shorter trip back at the end of the day."))
        result.append(Step(*afternoon, 60, day, time(16)))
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
GENERIC = [
    ("Определить критерий готовности", "Define the success criterion", "Запишите проверяемый результат и необходимые материалы.", "Write down a checkable outcome and the required materials.", "Понятно, когда задача выполнена.", "You can tell when the goal is complete."),
    ("Сделать первую версию", "Produce a first version", "Выполните основной объём и сохраните результат для проверки.", "Do the core work and save the result for review.", "Есть конкретный результат для улучшения.", "You have a concrete result to improve."),
    ("Проверить и завершить", "Review and finish", "Сверьте выполненное с критерием готовности и исправьте пробелы.", "Compare the result with your criterion and fix gaps.", "Можно оценить, достигнута ли цель.", "You can assess whether you reached your goal."),
]


def project_steps(goal, now):
    parts = [part.strip(" •-") for part in re.split(r"\s*(?:[;\n]|,\s*(?=[^\W\d_]+(?:ть|ти)\b)|\s+(?:и|and)\s+(?=(?:[а-яё]+(?:ть|ти)\b|buy\b|check\b|call\b|send\b|finish\b)))\s*", goal, flags=re.I) if part.strip(" •-")]
    if len(parts) > 1:
        steps = []
        for part in parts:
            when = dates.parse(part, now)
            title = dates.strip_spans(part, when.spans).strip(" ,—-") or part
            steps.append(Step(title, tr("Отдельное дело из вашего списка.", "A separate commitment from your list."), tr("Этот пункт списка будет закрыт.", "This commitment will be complete."), 30, when.date, when.time, bool(when.time)))
        return steps, None
    for pattern, topic, template in TEMPLATES:
        if re.search(pattern, goal, re.I):
            break
    else:
        topic, template = ("Управление проектами", "Project management"), GENERIC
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
            for left, right in sorted(busy):
                if left >= begin + duration:
                    break
                if right > begin:
                    begin = right.astimezone(now.tzinfo)
            if begin + duration <= finish:
                slots[idx] = (begin, begin + duration)
                busy.append(slots[idx])
                if ordered:
                    earliest = begin + duration
                break
        if idx not in slots:
            return None
    return [slots[i] for i in range(len(steps))]


def clarification(goal, answers, question, field="travel"):
    return {"kind": "answer", "text": question, "onboarding_planning": True,
            "goal_clarification": {"goal": goal, "answers": list(answers), "field": field}}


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


def flight_time(text, pattern):
    match = re.search(rf"(?:{pattern})\w*[^\d\n,;]{{0,22}}([01]?\d|2[0-3])[:.]([0-5]\d)", text, re.I)
    return time(int(match[1]), int(match[2])) if match else None


async def plan(session, user, goal, answers=(), *, field=None, two_day=False):
    from app.services import chat

    tz = tasks.local_tz(user)
    now = datetime.now(tz)
    text = "\n".join((goal, *answers))
    en = user.language == "en"
    with_assumption = False
    arrival = departure = hours = None
    if field == "slots" and answers:
        available = dates.parse(answers[-1], now)
        if available.time and available.end_time and available.time < available.end_time:
            hours = available.time, available.end_time
    if TRAVEL.search(text):
        start = duration = None
        for message in (goal, *answers):
            proposed_start, proposed_duration, assumed = trip_dates(message, now)
            if proposed_start is not None:
                start, with_assumption = proposed_start, assumed
            if proposed_duration is not None:
                duration = proposed_duration
        known = places(text)
        destination = travel_place(text, known)
        if not destination and answers:
            # A bare place name is a common answer to the destination question.
            destination = next((answer.strip() for answer in reversed(answers) if re.fullmatch(r"[A-ZА-ЯЁ][^\W\d_]+(?:[ -][A-ZА-ЯЁ][^\W\d_]+){0,2}", answer.strip())), None)
        country_only = known == [tr("Турция", "Turkey")]
        if country_only:
            for answer in reversed(answers):
                specific = travel_place(answer, [])
                if not specific and re.fullmatch(r"[A-ZА-ЯЁ][^\W\d_]{2,}(?:[- ][A-ZА-ЯЁ][^\W\d_]+){0,2}", answer.strip()):
                    specific = answer.strip()
                if specific:
                    destination, country_only = specific, False
                    break
        needs_route = not destination or (country_only and not SEA.search(text))
        if not start or not duration or needs_route or not 1 <= duration <= 40 or start < now.date():
            questions = []
            if not start or not duration or start < now.date():
                questions.append(tr("На какие даты запланировать поездку? Можно указать месяц и число дней.", "When is your trip? A month and a number of days are enough."))
            elif not 1 <= duration <= 40:
                questions.append(tr("Какой отрезок поездки до 40 дней расписать?", "Which part of the trip, up to 40 days, should I plan?"))
            if needs_route:
                questions.append(tr("Какие города хотите увидеть и оставить ли дни у моря?", "Which cities would you like to visit, and should I reserve days by the sea?"))
            questions.append(tr("Если билеты уже есть, укажите время прибытия и отъезда.", "If you already have tickets, include your arrival and departure times."))
            return clarification(goal, answers, "\n".join(questions))
        end = start + timedelta(days=duration - 1)
        steps = travel_steps(text, start, duration, destination)
        topic = known[0] if known else tr("Туризм", "Tourism")
        arrival = flight_time(text, r"прил[её]т|прибыт|arriv")
        departure = flight_time(text, r"вылет|отъезд|depart")
        if departure and duration <= 20:
            # Put the departure preparation before the flight even when it leaves early.
            steps[-1].clock = None
    else:
        if re.fullmatch(r"(?:хочу\s+)?(?:достичь цели|проект|подготовиться|план|цель|goal|project|prepare)[.! ]*", goal, re.I) and not answers:
            return clarification(goal, answers, tr("Какой конкретный результат хотите получить и к какому сроку?", "What result would you like to achieve, and by when?"), "outcome")
        subject = answers[-1] if answers and field in ("outcome", "subset") else goal
        deadline, subject = chat.take_deadline(subject, now)
        if not deadline and (by := re.search(r"\s+(?:до|к|by)\s+(.+)$", subject, re.I)):
            deadline = chat.deadline_value(dates.parse(by[1], now))
            if deadline:
                subject = subject[:by.start()]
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
                steps = [steps[0], Step(subject, tr("Сверьте требования и передайте готовый результат.", "Check the requirements and deliver the result."), tr("Получатель получит готовую версию.", "The recipient gets the finished version."), 30)]
            for index, step in enumerate(steps):
                step.day = start + timedelta(days=int(index > 0))
        end = max([start + timedelta(days=6), *exact_days])
        if deadline:
            end = date.fromisoformat(deadline[:10])
            start = min(start, end)
            if "T" in deadline:
                departure = time.fromisoformat(deadline.split("T")[1])
        if (end - start).days > 365 or start < now.date():
            return clarification(goal, answers, tr("Какую ближайшую дату использовать для плана?", "Which upcoming date should I use for the plan?"), "slots")
    events = await tasks.events_between(session, user, datetime.combine(start, time.min, tz), datetime.combine(end + timedelta(days=1), time.min, tz), limit=10000)
    slots = allocate(steps, start, end, user.profile or {}, events, now, arrival, departure, hours)
    if not slots:
        return clarification(goal, answers, tr("Для всех шагов не хватает свободного времени. Укажите другие даты или уточните доступное время.", "There is not enough free time for all steps. What other dates or available hours could work?"), "slots")
    note = tr("Время предложено по вашему календарю. Проверьте шаги перед сохранением.", "The suggested times fit your calendar. Review the steps before saving.")
    if with_assumption:
        note += " " + tr(f"Точные даты не указаны; предполагаю начало {start:%d.%m.%Y}.", f"No exact dates supplied; assuming a start on {start:%Y-%m-%d}.")
    if topic:
        source = await public_reference(topic, en)
        if source:
            note += "\n" + tr("Справка", "Background") + f" ({topic}): {source['text']} {source['url']}"
        else:
            note += " " + tr("Веб-справку получить не удалось.", "Online background information was unavailable.")
    return await _step_proposal(session, user, steps, slots, now, tr("План по вашей цели", "Your goal plan"), note)


async def _step_proposal(session, user, steps, slots, now, title, note):
    from app.services import chat

    items = []
    for idx, (step, (begin, finish)) in enumerate(zip(steps, slots)):
        parsed = dates.Parsed(date=begin.date(), time=begin.time(), end_time=finish.time())
        item = chat.build_item(step.title, parsed, now, fixed=step.fixed)
        item.update(goal_step_id=idx, explanation=step.explanation, benefit=step.benefit,
                    description=f"{step.explanation}\n{step.benefit}")
        items.append(item)
    draft = await chat.create_draft(session, user, items)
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
        main = tr("Выберите несколько знакомых движений по своей цели. Начните легко и уделите внимание технике.",
                  "Choose a few familiar movements for your goal. Start easy and focus on technique.")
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
        steps.append(Step(f"{label} {index + 1} · {focus}", recovery if light else f"{warmup} {main}",
                          first if index == 0 else followup, 20 if light else 30, day, clock))
    return steps


def work_steps(result, now):
    if any(re.search(pattern, result, re.I) for pattern, _, _ in TEMPLATES):
        return project_steps(result, now)[0]
    return [
        Step(tr("Сверить требования", "Check the brief") + f" · {result}",
             tr("Уточните, кому нужен результат, в каком формате его ждут и что обязательно должно войти.",
                "Check who needs the result, the expected format and what must be included."),
             tr("Ясно, что нужно подготовить к сроку.", "You know what must be ready by the deadline."), 20),
        Step(tr("Подготовить рабочую версию", "Prepare a working version") + f" · {result}",
             tr("Соберите исходные данные, выполните главный пункт и отметьте вопросы, которые мешают закончить.",
                "Gather your inputs, complete the main part and flag anything that blocks completion."),
             tr("Есть версия, которую можно проверить или показать.", "There is a version to review or share."), 40),
        Step(tr("Проверить и передать результат", "Review and hand off the result") + f" · {result}",
             tr("Сверьте итог с требованиями, проверьте файлы и ссылки, отправьте результат получателю.",
                "Review the requirements, check files and links, and send the result to the recipient."),
             tr("Получатель получает проверенный результат к сроку.", "The recipient gets a checked result by the deadline."), 20),
    ]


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


def refinement(title, has_deadline):
    if has_deadline:
        return [
            tr("Уточните формат сдачи и проверьте, какие материалы уже есть.", "Check the delivery format and gather what you already have."),
            tr("Отведите первый свободный блок на черновик и вынесите вопросы отдельным списком.",
               "Use your first free block for a draft and keep a list of open questions."),
            tr("Оставьте перед сроком время на проверку и передачу результата.", "Leave time before the deadline to review and deliver."),
        ]
    if re.search(r"трениров|восстановлени|workout|recovery", title, re.I):
        return [
            tr("Подготовьте место и начните с лёгкой разминки.", "Set up your space and start with a gentle warm-up."),
            tr("Выполните знакомые движения в комфортном темпе и снизьте нагрузку, если она слишком высокая.",
               "Do familiar movements at a comfortable pace and lower the effort if needed."),
            tr("Запишите продолжительность и ощущения для следующей тренировки.", "Log duration and how you felt for your next session."),
        ]
    return [
        tr("Запишите, какой результат должен быть готов к концу этого шага.", "Write down what should be ready at the end of this step."),
        tr("Соберите нужные материалы и выполните первую часть, которую можно проверить.",
           "Gather what you need and finish the first part you can check."),
        tr("Сверьте результат с требованиями и отметьте следующий шаг.", "Check the result against the requirements and note the next step."),
    ]
