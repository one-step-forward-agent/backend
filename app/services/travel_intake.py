"""Collect trip dates one field at a time without inferring an itinerary."""
import calendar
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from app.core.lang import tr
from app.services import dates
from app.services.planning_input import date_input, month_input

MAX_TRIP_DAYS = 40
MONTH = rf"(?:{dates.MONTH_FORMS}|{dates.ENGLISH_MONTH_FORMS})"
TRIP_RANGE = re.compile(rf"\b(?:с\s+|from\s+)?(\d{{1,2}})\s*(?:[-–—]|по|до|to)\s*(\d{{1,2}})\s+({MONTH})(?:\s+(\d{{4}}))?\b", re.I)
MONTH_ISO = re.compile(r"(?<![\d-])(\d{4})-(\d{2})(?![\d-])")
MONTH_NAMED = re.compile(rf"\b({MONTH})\b(?:\s+(\d{{4}}))?", re.I)
DURATION = re.compile(r"\b(\d{1,3})\s*[- ]?\s*(?:дней|дн[яе]|день|days?)\b", re.I)
WEEK = re.compile(r"\b(?:недел[юя]|(?:a |one )?week)\b", re.I)
RANGE_END = re.compile(r"\b(?:по|до|until|through|to)\s+|\s+[—–]\s+", re.I)
END_ONLY = re.compile(r"^\s*(?:до|по|доезд|окончание|обратно|возвращ(?:ение|аюсь)|until|through|return(?:ing)?|end(?: date)?)\b", re.I)
DATE_LITERAL = re.compile(r"\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}[./]\d{1,2}(?:[./]\d{2,4})?\b")
RELATIVE_DAY = re.compile(r"\b(?:сегодня|завтра|послезавтра|today|tomorrow|the day after tomorrow)\b", re.I)
SHORT_DAY = re.compile(r"^\s*(?:с|по|до|на|from|to|on)?\s*(\d{1,2})(?:\s*[-–]?(?:го|е|ое|числа|st|nd|rd|th))?[.!\s]*$", re.I)


def _month_number(token: str) -> int:
    token = token.lower()
    if token in dates.ENGLISH_MONTHS:
        return dates.ENGLISH_MONTHS.index(token) + 1
    return next(i for i, prefix in enumerate(dates.MONTH_PREFIXES, 1) if token.startswith(prefix))


def _calendar_date(year: int, month: int, day: int) -> date | None:
    try:
        # Keep a day's arithmetic representable when completing the plan.
        return date(year, month, day) if year <= 9998 else None
    except ValueError:
        return None


def _month(text: str, today: date) -> date | None:
    if match := MONTH_ISO.search(text):
        return _calendar_date(int(match[1]), int(match[2]), 1)
    if match := MONTH_NAMED.search(text):
        month = _month_number(match[1])
        year = int(match[2]) if match[2] else today.year + (month < today.month)
        return _calendar_date(year, month, 1)
    return None


def _day(text: str, now: datetime, anchor: date | None) -> date | None:
    if anchor and (match := SHORT_DAY.fullmatch(text)):
        return _calendar_date(anchor.year, anchor.month, int(match[1]))
    current = now
    relative = RELATIVE_DAY.search(text)
    if anchor and not relative:
        # A localized day with a month but without a year belongs to the selected year.
        current = now.replace(year=anchor.year, month=anchor.month, day=1)
    if dates.invalid_explicit_date(text, current.date()):
        return None
    parsed = dates.parse(text, current).date
    if parsed:
        return parsed if parsed.year <= 9998 else None
    if relative and relative[0].lower() in ("today", "tomorrow", "the day after tomorrow"):
        return now.date() + timedelta(days=("today", "tomorrow", "the day after tomorrow").index(relative[0].lower()))
    return None


def _days(text: str, now: datetime, anchor: date | None) -> tuple[date | None, date | None]:
    if anchor and (short := re.fullmatch(r"(?:с\s+)?(\d{1,2})\s*(?:[-–—]|по|до|to)\s*(\d{1,2})", text, re.I)):
        return (_calendar_date(anchor.year, anchor.month, int(short[1])),
                _calendar_date(anchor.year, anchor.month, int(short[2])))
    if match := TRIP_RANGE.search(text):
        month = _month_number(match[3])
        year = (int(match[4]) if match[4] else anchor.year if anchor and anchor.month == month
                else now.year + (month < now.month))
        start = _calendar_date(year, month, int(match[1]))
        end = _calendar_date(year, month, int(match[2]))
        return start, end
    parsed = dates.parse(text, now)
    if parsed.date and parsed.end_date and parsed.end_date.year <= 9998:
        return parsed.date, parsed.end_date
    for marker in RANGE_END.finditer(text):
        start = _day(text[:marker.start()], now, anchor)
        end = _day(text[marker.end():], now, start or anchor)
        if end and (start or marker[0].strip().lower() not in ("to", "—", "–")):
            return start, end
    found = _day(text, now, anchor)
    return (None, found) if END_ONLY.match(text) else (found, None)


@dataclass
class Trip:
    month: date | None = None
    start: date | None = None
    end: date | None = None
    destination: str | None = None
    origin: str | None = None
    transport: str | None = None
    sea: bool | None = None

    @classmethod
    def restore(cls, saved: dict | None) -> "Trip":
        saved = saved or {}
        date_fields = {key: date.fromisoformat(saved[key]) if saved.get(key) else None for key in ("month", "start", "end")}
        return cls(**date_fields, destination=saved.get("destination"),
                   origin=saved.get("origin"), transport=saved.get("transport"), sea=saved.get("sea"))

    def snapshot(self) -> dict:
        return {
            **{name: value.isoformat() if value else None
               for name, value in (("month", self.month), ("start", self.start), ("end", self.end))},
            "destination": self.destination,
            "origin": self.origin,
            "transport": self.transport,
            "sea": self.sea,
        }

    def start_bounds(self, today: date) -> tuple[date, date | None]:
        first, last = today, None
        if self.month:
            first = max(first, self.month)
            last = self.month.replace(day=calendar.monthrange(self.month.year, self.month.month)[1])
        if self.end:
            first = max(first, self.end - timedelta(days=MAX_TRIP_DAYS - 1))
            last = min(last, self.end) if last else self.end
        return first, last

    def read(self, text: str, now: datetime, field: str | None = None) -> None:
        today = now.date()
        text = text.strip()
        if re.fullmatch(r"(?:другие даты|other dates|different dates)[.!]?", text, re.I):
            self.start = self.end = None
            return
        month = _month(text, today)
        anchor = (self.start if field == "travel_end" else self.month) if field != "travel_reschedule" else None
        start, end = _days(text, now, anchor)
        if start and end:
            if not today <= start <= end or (end - start).days >= MAX_TRIP_DAYS:
                return
            # An explicitly supplied complete range supersedes an earlier partial answer.
            self.month, self.start, self.end = start.replace(day=1), start, end
            return
        if field == "travel_end" and end is None:
            start, end = None, start
        if field == "travel_reschedule" and start and start >= today:
            self.start = self.end = self.month = None
        if month and month >= today.replace(day=1):
            if start is None and end is None and month != self.month:
                self.start = self.end = None
                self.month = month
            elif field in (None, "travel", "travel_month", "travel_reschedule"):
                self.month = month
        if start:
            first, last = self.start_bounds(today)
            if first <= start and (last is None or start <= last):
                self.start = start
                self.month = start.replace(day=1)
        if field == "travel_end" and end and self.start and end.month != self.start.month:
            return
        if end and end >= today and (self.start is None or 0 <= (end - self.start).days < MAX_TRIP_DAYS):
            self.end = end
        # Reject a conflicting month/end pair rather than producing an impossible picker.
        if self.start is None and self.end and self.month:
            first, last = self.start_bounds(today)
            if last is not None and first > last:
                self.month = None

    def prompt(self, today: date) -> tuple[str, str, dict] | None:
        if not self.start and not self.month and not self.end:
            return ("travel_month", tr(
                "На какой месяц запланировать поездку? Выберите месяц или напишите его в формате ГГГГ-ММ.",
                "Which month should I plan the trip for? Choose a month or enter it in YYYY-MM format.",
            ), month_input(today))
        if not self.start:
            first, last = self.start_bounds(today)
            return ("travel_start", tr(
                "Какого числа начнётся поездка? Выберите день начала.",
                "What day of the month will your trip start? Select the starting day.",
            ), date_input(first, last))
        if not self.end:
            last = self.start.replace(day=calendar.monthrange(self.start.year, self.start.month)[1])
            return ("travel_end", tr(
                "Какого числа завершится поездка? Выберите последний день.",
                "What day of the month will your trip end? Select the final day.",
            ), date_input(self.start, last))
        if not self.destination:
            return ("travel_destination", tr("Куда вы едете?", "Where are you going?"), {})
        return None


def looks_like_place(text: str) -> bool:
    return bool(re.fullmatch(r"[^\W\d_]+(?:[ .'-]+[^\W\d_]+){0,4}", text.strip()) and
                not MONTH_NAMED.search(text) and not RELATIVE_DAY.search(text) and not DATE_LITERAL.search(text)
                and not re.fullmatch(r"да|ага|хочу|давай|yes|maybe|sure|okay|ok|ничего не менять|оставить как есть|не знаю|no change|leave it|i don.t know", text.strip(), re.I))


def tier_presets():
    # Editable budget scenarios relative to the standard envelope, not fares or market forecasts.
    return [
        {"id": "economy", "accommodation": "hostel", "flights": "economy", "multiplier": 0.7},
        {"id": "standard", "accommodation": "hotel", "flights": "economy", "multiplier": 1.0},
        {"id": "premium", "accommodation": "hotel", "flights": "business", "multiplier": 1.6},
    ]


def options_for(trip, text):
    tiers = tier_presets()
    tier = "premium" if re.search(r"премиум|люкс|premium|luxury", text, re.I) else "standard"
    if re.search(r"бюджетн|экономн|budget|low.cost", text, re.I):
        tier = "economy"
    preset = next(option for option in tiers if option["id"] == tier)
    accommodation = preset["accommodation"]
    for pattern, kind in ((r"хостел|hostel", "hostel"), (r"отел|гостиниц|hotel", "hotel"),
                          (r"апартамент|квартир|apartment", "apartment"),
                          (r"без (?:отеля|ноч[её]вки|жилья)|no (?:hotel|accommodation)|у друзей|stay with friends", "none")):
        if re.search(pattern, text, re.I):
            accommodation = kind
    flights = "unspecified"
    if trip.transport == "flight":
        flights = "business" if re.search(r"бизнес|business", text, re.I) else "economy"
    elif trip.transport or re.search(r"без (?:авиа|перел[её]т|самол[её]т)|не (?:нужны? (?:авиа|пере)|лечу|летим)|no flights?|without (?:a )?flight", text, re.I):
        flights = "none"
    return {"tier": tier, "accommodation": accommodation if trip.start < trip.end else "none",
            "flights": flights, "origin": trip.origin, "destination": trip.destination}


def selection_note(options):
    tiers = {"economy": tr("эконом", "economy"), "standard": tr("стандарт", "standard"), "premium": tr("премиум", "premium")}
    lodging = {"hostel": tr("хостел", "hostel"), "hotel": tr("отель", "hotel"),
               "apartment": tr("апартаменты", "apartment"), "none": tr("не требуется", "not needed")}
    flights = {"economy": tr("экономкласс", "economy class"), "business": tr("бизнес-класс", "business class"),
               "none": tr("не требуется", "not needed"), "unspecified": tr("не выбран", "undecided")}
    return tr("Вариант поездки", "Trip option") + f": {tiers[options['tier']]}. " + tr("Проживание", "Accommodation") + (
        f": {lodging[options['accommodation']]}. " + tr("Перелёт", "Flight") + f": {flights[options['flights']]}."
    )
