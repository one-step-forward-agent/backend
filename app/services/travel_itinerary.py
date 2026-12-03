"""Turn real venue listings and suggested stops into calendar-sized itinerary blocks."""
import math
import re
from collections import defaultdict
from dataclasses import replace
from datetime import datetime, time, timedelta
from urllib.parse import urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.core.lang import tr
from app.services import step_support


CITY_TIMEZONES = (
    (r"петербург|petersburg|москв|moscow", "Europe/Moscow"),
    (r"стамбул|антал|бодрум|измир|каппадок|турци|istanbul|antalya|bodrum|izmir|cappadoc|turkey", "Europe/Istanbul"),
    (r"париж|paris", "Europe/Paris"), (r"лондон|london", "Europe/London"),
    (r"рим(?:е)?\b|\brome", "Europe/Rome"), (r"нью-йорк|new york", "America/New_York"),
    (r"токио|tokyo", "Asia/Tokyo"), (r"рейкьявик|reykjav[ií]k", "Atlantic/Reykjavik"),
)


def destination_zone(city, listings):
    for event in listings:
        if getattr(event.start.tzinfo, "key", None):
            return event.start.tzinfo
    return next((ZoneInfo(zone) for pattern, zone in CITY_TIMEZONES if re.search(pattern, city, re.I)), None)


def local_label(zone_name, instant):
    if zone_name is None:
        return {}
    try:
        local = instant.astimezone(ZoneInfo(zone_name))
    except (ValueError, ZoneInfoNotFoundError):
        return {}
    return {"destination_date": local.date().isoformat(), "destination_time": local.strftime("%H:%M")}


def directions(destination, origin=None, mode=None):
    return step_support._directions(destination, origin, mode)


def detail(kind, **fields):
    return {"kind": kind, "timing": "suggested", **{key: value for key, value in fields.items() if value}}


def coordinate_label(point):
    return f"{point.latitude:.5f},{point.longitude:.5f}"


def distance(a, b):
    """Great-circle distance in km, used to cluster stops and estimate travel buffers."""
    lat1, lat2 = math.radians(a.latitude), math.radians(b.latitude)
    dlat, dlon = lat2 - lat1, math.radians(b.longitude - a.longitude)
    h = math.sin(dlat / 2)**2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2)**2
    return 12742 * math.asin(min(1, math.sqrt(h)))


def preferences(text):
    return [label for pattern, label in (
        (r"музе|галере|выстав|museum|galler|exhibit", "museum"),
        (r"парк|природ|сад|park|nature|garden", "park"),
        (r"панорам|видов|viewpoint|panoram", "viewpoint"),
        (r"архитект|памятник|достопр|architect|landmark", "landmark"),
    ) if re.search(pattern, text, re.I)]


def take_place(pool, near, wanted):
    if not pool:
        return None
    if near:
        # First keep the next leg local, then favour requested categories within that neighbourhood.
        index = min(range(len(pool)), key=lambda i: distance(pool[i], near) - (1.5 if pool[i].category in wanted else 0))
    else:
        index = next((i for i, p in enumerate(pool) if p.category in wanted), 0)
    return pool.pop(index)


def visit(point, day, at, city):
    from app.services.goal_planning import Step, trip_context

    location = point.address or f"{point.title}, {city}"
    advice = point.guidance or tr("Проверьте часы посещения и условия входа на выбранный день.", "Check opening hours and entry requirements for the selected day.")
    minutes = 65 if point.category == "museum" else 45
    return Step(point.title, advice, None, minutes, day, preferred_clock=at,
                support_context=trip_context(city, location=location),
                itinerary=detail("visit", place=point.title, address=point.address, guidance=advice,
                                 route_url=directions(coordinate_label(point)), source_url=point.source_url, latitude=point.latitude, longitude=point.longitude))


def journey(first, second, day, city, event=None):
    from app.services.goal_planning import Step, trip_context

    km = distance(first, second)
    if event and event.latitude is not None and event.longitude is not None:
        km = max(km, distance(event, second))
    walk = km <= 2.3
    minutes = max(10, int(math.ceil((km * 1.35 / (4 if walk else 16) * 60 + (4 if walk else 15)) / 5) * 5))
    mode = "walking" if walk else "transit"
    route = directions(coordinate_label(second), coordinate_label(first), mode)
    title = tr("Пешком", "Walk") if walk else tr("Переезд", "Transfer")
    advice = tr(f"Около {minutes} мин по оценке расстояния. Сверьте путь по карте.",
                f"Allow about {minutes} min based on distance. Check the route on the map.")
    return Step(f"{title} · {second.title}", advice, None, minutes, day, preferred_clock=time(14),
                support_context=trip_context(second.title, location=city, origin=first.title, transport=mode),
                itinerary=detail("transit", place=second.title, address=second.address, route_url=route, guidance=advice,
                                 latitude=second.latitude, longitude=second.longitude))


def selected_events(found, trip, tz, busy, arrival, departure, text):
    from app.services.goal_planning import Step, trip_context

    result = {}
    terms = re.findall(r"концерт|выставк|театр|фестивал|джаз|опера|concert|exhibit|festiv|jazz|opera|theat", text, re.I)
    def rank(event):
        material = (event.title + " " + (event.guidance or "")).casefold()
        return (-sum(term.casefold() in material for term in terms), event.start.replace(tzinfo=None))

    for event in sorted(found.events, key=rank):
        source = event.start
        if source.tzinfo is None:
            # A wall-clock listing without a timezone cannot be converted to the user's calendar.
            continue
        local = source.astimezone(tz)
        if local <= datetime.now(tz):
            continue
        if not trip.start <= source.date() <= trip.end or not trip.start <= local.date() <= trip.end or local.date() in result:
            continue
        finish = event.end.astimezone(tz) if event.end and event.end.tzinfo else None
        if finish is None:
            finish = local + timedelta(hours=1)
        minutes = math.ceil((finish - local).total_seconds() / 60)
        if not 10 <= minutes <= 480 or local.date() != finish.date():
            continue
        if arrival and local.date() == trip.start and local.time() < arrival:
            continue
        if departure and local.date() == trip.end and finish.time() > departure:
            continue
        if any(e.start_at < finish and e.end_at > local and e.status != "cancelled" and (not e.all_day or e.is_fixed or e.imported) for e in busy):
            continue
        place = event.place or trip.destination
        advice = event.guidance or tr("Сверьте условия входа в афише организатора.", "Check admission details on the event listing.")
        if not event.end:
            advice += " " + tr("Конец не опубликован, в плане выделен час.", "The end time is unpublished; one hour is reserved.")
        published = detail("event", timing="scheduled", place=place, address=event.address, guidance=advice,
                           source_url=event.source_url, booking_url=event.booking_url,
                           source_date=source.date().isoformat(), source_time=source.strftime("%H:%M"),
                           source_timezone=str(source.tzinfo), latitude=event.latitude, longitude=event.longitude,
                           route_url=directions(f"{event.address or place}, {trip.destination}"))
        step = Step(event.title, advice, None, minutes, local.date(), local.time().replace(second=0, microsecond=0),
                                    fixed=True, support_context=trip_context(trip.destination, location=event.address or place), itinerary=published)
        result[local.date()] = (step, event)
    return result


def local_route(step, city, kind):
    context = step.support_context or {}
    place = context.get("location") or city
    guidance = step.explanation
    booking = next((url for pattern, _, _, url in step_support.MUSEUMS if pattern.search(step.title)), None)
    target = context.get("destination") if kind == "departure" else place
    origin = context.get("origin")
    route = directions(target, origin, context.get("transport")) if target and target != origin else None
    return replace(step, itinerary=detail(kind, place=place, guidance=guidance, booking_url=booking, route_url=route))


def meal(day, near, city):
    from app.services.goal_planning import Step, trip_context
    place = near.address or f"{near.title}, {city}" if near else city
    guidance = tr("Выберите кафе рядом с остановкой и проверьте часы кухни.", "Pick a café near the stop and check kitchen hours.")
    return Step(tr("Обед", "Lunch"), guidance, None, 40, day, preferred_clock=time(13),
                support_context=trip_context(city, location=place),
                itinerary=detail("meal", place=place, guidance=guidance,
                                 route_url="https://www.google.com/maps/search/?" + urlencode({"api": 1, "query": f"{tr('кафе', 'cafe')} {place}"})))


def group_stops(steps, count):
    """Keep each fixed listing individually editable within the shared 40-row editor."""
    if len(steps) <= count:
        return steps
    fixed = [step for step in steps if step.fixed]
    flexible = [step for step in steps if not step.fixed]
    available = count - len(fixed)
    if available <= 0:
        return fixed[:count]
    groups = []
    for i in range(available):
        batch = flexible[i * len(flexible) // available:(i + 1) * len(flexible) // available]
        first = batch[0]
        if len(batch) == 1:
            groups.append(first)
            continue
        stops = [stop for step in batch for stop in
                 (step.itinerary.get("stops") or [dict(step.itinerary, title=step.title, minutes=step.minutes)])]
        headline = first.title + " · " + batch[-1].title
        groups.append(replace(first, title=headline, minutes=sum(step.minutes for step in batch),
                              itinerary=detail(first.itinerary["kind"], stops=stops),
                              preferred_clock=first.preferred_clock or first.clock, clock=None))
    return groups + fixed


def enrich(anchors, trip, found, text, tz, busy, arrival, departure):
    from app.services.goal_planning import Step, trip_context

    duration = (trip.end - trip.start).days + 1
    by_day = defaultdict(list)
    for step in anchors:
        by_day[step.day].append(step)
    places, seen = [], set()
    for p in found.places:
        key = p.title.casefold()
        if key not in seen:
            seen.add(key)
            places.append(p)
    wanted = preferences(text)
    listings = selected_events(found, trip, tz, busy, arrival, departure, text)
    scheduled = []
    for i in range(duration):
        day = trip.start + timedelta(days=i)
        first, *tail = by_day[day]
        coastal = not first.support_context
        p1 = take_place(places, None, wanted) if not coastal else None
        p2 = take_place(places, p1, wanted) if p1 and places else None
        if p2 and distance(p1, p2) > 25:
            places.append(p2)
            p2 = None
        steps = []
        if i == 0 or not p1:
            kind = "arrival" if i == 0 else "rest" if coastal else "visit"
            steps.append(local_route(first, trip.destination, kind))
        if p1:
            steps.append(visit(p1, day, time(10, 45) if i == 0 else time(10), trip.destination))
        steps.append(meal(day, p1, trip.destination))
        if p2:
            route = journey(p1, p2, day, trip.destination, listings[day][1] if day in listings else None)
            stop = visit(p2, day, time(15), trip.destination)
            together, = group_stops([route, stop], 1)
            steps.append(replace(together, title=stop.title,
                                 itinerary={**stop.itinerary, "stops": together.itinerary["stops"]}))
        elif not coastal and not p1:
            area = first.support_context.get("location") if first.support_context else None
            area = area or trip.destination
            guidance = tr("Начните у предыдущей остановки и подберите пешую петлю по карте.", "Start at the previous stop and choose a walking loop on the map.")
            steps.append(Step(tr("Прогулка по району", "Neighbourhood walk"), guidance, None, 35, day, preferred_clock=time(14),
                              support_context=trip_context(trip.destination, location=area),
                              itinerary=detail("rest", place=area, guidance=guidance, route_url=directions(area))))
        if day in listings:
            steps.append(listings[day][0])
        if tail:
            afternoon = tail[0]
            kind = "departure" if i == duration - 1 else "meal" if afternoon.title == tr("Ужин", "Dinner") else "rest" if coastal else "visit"
            if kind == "meal" and (p1 or p2):
                last = p2 or p1
                afternoon = replace(afternoon, support_context=trip_context(trip.destination, location=last.address or f"{last.title}, {trip.destination}"))
            # The old first-day generic walk was a substitute for a real destination.
            if kind != "visit" or not p1:
                steps.append(local_route(afternoon, trip.destination, kind))
        elif i == duration - 1:
            steps.append(local_route(Step(tr("Собраться к отъезду", "Prepare for departure"), None, None, 35, day,
                                          preferred_clock=time(17)), trip.destination, "departure"))
        budget = 40 // duration + (i < 40 % duration)
        scheduled.extend(group_stops(steps, budget))
    return scheduled


def connect_in_order(steps, slots, city):
    """An intervening timed listing can change a suggested transfer's actual starting point."""
    previous_day = previous = None
    for step, (begin, _) in sorted(zip(steps, slots), key=lambda pair: pair[1][0]):
        if previous_day != begin.date():
            previous = None
        previous_day = begin.date()
        for stop in step.itinerary.get("stops") or [step.itinerary]:
            point = (f"{stop['latitude']:.5f},{stop['longitude']:.5f}" if stop.get("latitude") is not None and stop.get("longitude") is not None
                     else f"{stop['address']}, {city}" if stop.get("address") else stop.get("place"))
            if previous and point and previous != point and stop["kind"] in ("transit", "event"):
                stop["route_url"] = directions(point, previous)
            if point and stop["kind"] != "meal":
                previous = point


def schedule(steps, trip, profile, busy, now, arrival, departure):
    from app.services.goal_planning import allocate

    chosen, reserved = [], []
    reduced = False
    by_day = defaultdict(list)
    for step in steps:
        by_day[step.day].append(step)
    for day, activities in by_day.items():
        options = dict(arrival=arrival if day == trip.start else None, departure=departure if day == trip.end else None,
                       ordered=True)
        fit = allocate(activities, day, day, profile, busy, now, **options)
        if not fit:
            activities = [step if step.fixed else replace(step, preferred_clock=step.preferred_clock or step.clock, clock=None)
                          for step in activities]
            fit = allocate(activities, day, day, profile, busy, now, **options)
        if not fit:
            # Keep confirmed listings and the essential journey. Drop optional stops only on the crowded day.
            priority = {"arrival": 1, "departure": 1, "visit": 2, "meal": 3, "transit": 4, "rest": 5}
            for optional in sorted((step for step in activities if not step.fixed),
                                   key=lambda step: priority.get(step.itinerary["kind"], 5), reverse=True):
                if len(activities) <= 1:
                    break
                activities = [step for step in activities if step is not optional]
                fit = allocate(activities, day, day, profile, busy, now, **options)
                if fit:
                    break
            reduced = True
        if fit:
            chosen.extend(activities)
            reserved.extend(fit)
    connect_in_order(chosen, reserved, trip.destination)
    return chosen, reserved, reduced


def render_stops(meta, start, finish, all_day=False):
    if not meta:
        return {}
    label = {} if all_day else local_label(meta.get("destination_timezone"), start)
    if not meta.get("stops"):
        return {"itinerary_detail": {**meta, **label}}
    weight = sum(stop["minutes"] for stop in meta["stops"])
    minutes = int((finish - start).total_seconds() // 60)
    offset = 0
    stops = []
    for original in meta["stops"]:
        stop = dict(original)
        first = start + timedelta(minutes=math.floor(minutes * offset / weight + 0.5))
        offset += stop["minutes"]
        last = start + timedelta(minutes=math.floor(minutes * offset / weight + 0.5))
        city = {} if all_day else local_label(meta.get("destination_timezone"), first)
        stops.append({**stop, **city, "time": None if all_day else first.strftime("%H:%M"),
                      "end_time": None if all_day else last.strftime("%H:%M")})
    return {"itinerary_detail": {**meta, **label, "stops": stops}}
