"""Small, deterministic set of tools for actionable plan steps."""
import re
from urllib.parse import urlencode

from app.core.lang import tr

DINNER = re.compile(r"\b(?:ужин\w*|поужин\w*|обед\w*|пообед\w*|завтрак\w*|dinner|lunch|breakfast)\b", re.I)
HOME_MEAL = re.compile(r"\b(?:дома|домашн\w+|готовить|приготовить|у мамы|у родителей|at home|home[- ]cooked|cook)\b", re.I)
TRAVEL = re.compile(
    r"^(?:проезд|переезд|выезд|дорога|добраться|доехать|перел[её]т|выл[её]т|отправление|поезд\b|автобус\b|паром\b|"
    r"подготовиться к (?:отъезду|вылету|отправлению)|travel|transfer|flight|depart(?:ure)?|train|bus|ferry|"
    r"get to|drive to|leave for|walk to|fly to|prepare for (?:departure|the flight))", re.I,
)
MODE = {
    "flight": re.compile(r"авиабилет|перел[её]т|выл[её]т|самол[её]т|\b(?:flight|fly|airfare)\b", re.I),
    "train": re.compile(r"\bпоезд(?:а|ом|е)?\b|ж[д/]|\btrain\b", re.I),
    "bus": re.compile(r"автобус|\bbus\b", re.I),
    "transit": re.compile(r"метро|общественн\w* транспорт|трамва|\b(?:metro|subway|public transport)\b", re.I),
    "car": re.compile(r"на (?:машине|автомобиле)|на такси|\b(?:drive|taxi|by car)\b", re.I),
    "walking": re.compile(r"пешком|\b(?:walk to|on foot)\b", re.I),
    "ferry": re.compile(r"паром|\bferry\b", re.I),
}
ROUTE = re.compile(r"\b(?:из|от|from)\s+(.+?)\s+(?:в|до|к|to)\s+(.+)$", re.I)
TO = re.compile(r"\s(?:к|до|в|to|for)\s+(.+)$", re.I)
MEAL_AREA = re.compile(r"\b(?:возле|рядом с|около|у|в|near|at|in)\s+(.+)$", re.I)
STOP = re.compile(r"\s+(?:в\s+\d|at\s+\d|на\s+\d|с\s+\d|from\s+\d|без\s+|with\s+|безопасно\b)|[;\n]", re.I)
LOCAL_STOP = re.compile(r"\b(?:аэропорт\w*|вокзал\w*|отел\w*|гостиниц\w*|офис\w*|музе\w*|терминал\w*|airport|station|hotel|office|museum|terminal)\b", re.I)
BOOK_TRANSPORT = re.compile(r"\b(?:купить|найти|заброниров\w*|book|buy|find)\b.*(?:билет|fare|ticket)", re.I)
MEAL_WITHOUT_PLACE = re.compile(r"(?:ресторане?|кафе|городе?|дома|a restaurant|a cafe|at home)", re.I)
CENTRAL_PETERSBURG = re.compile(r"(?:(?:центр(?:е)?(?: города)?[ ,]+)?(?:санкт[- ]петербург(?:е|а)?|петербург(?:е|а)?|saint petersburg|st\.? petersburg)(?:,?\s+(?:центр|city cent(?:re|er)))?)", re.I)
CENTRAL_LANDMARK = re.compile(r"эрмитаж\w*|русск\w* музе|михайловск\w+ двор|дворцов\w+ площад|невск\w+ проспект|hermitage|russian museum|mikhailovsky palace|palace square|nevsky prospect", re.I)
FORTRESS_AREA = re.compile(r"петропавловск\w+ крепост|александровск\w+ парк|горьковск\w+|peter and paul fortress|gorkovskaya", re.I)
CHECK_IN = re.compile(r"\b(?:засел\w*|заезд\b|check[- ]?in)\b", re.I)
BOOK_LODGING = re.compile(r"\b(?:заброниров\w*|брониров\w*|найти|подобрать|выбрать|book|find|compare)\b.*\b(?:отел\w*|гостиниц\w*|апартамент\w*|hotel\w*|lodging|accommodation)\b", re.I)
VISIT = re.compile(r"\b(?:музей\w*|выставк\w*|museum|exhibition|theat(?:re|er))\b", re.I)
MUSEUMS = (
    (re.compile(r"\bэрмитаж\w*|\bhermitage\b", re.I), "Эрмитаж", "Hermitage", "https://tickets.hermitagemuseum.org/"),
    (re.compile(r"русск\w* музе|\brussian museum\b", re.I), "Русский музей", "Russian Museum", "https://ticket.rusmuseum.ru/"),
    (re.compile(r"петропавловск\w+ крепост|\bpeter and paul fortress\b", re.I), "Петропавловская крепость", "Peter and Paul Fortress", "https://spbmuseum.ru/themuseum/visitors/buy_ticket.php"),
)


def link(label, url):
    return {"label": label, "url": url}


def _place(value):
    if not value:
        return None
    value = STOP.split(value, maxsplit=1)[0].strip(" «».,—–")
    return value if 0 < len(value) <= 160 and any(ch.isalpha() for ch in value) else None


def _map_search(query):
    return "https://yandex.ru/maps/?" + urlencode({"text": query})


def _directions(destination, origin=None, transport=None):
    query = {"api": 1, "destination": destination}
    if origin:
        query["origin"] = origin
    modes = {"walking": "walking", "car": "driving", "train": "transit", "bus": "transit", "transit": "transit"}
    if transport in modes:
        query["travelmode"] = modes[transport]
    return "https://www.google.com/maps/dir/?" + urlencode(query)


def _dinner(place):
    if not place:
        return None
    budgets = (tr("Бюджетно", "Budget"), tr("Средний чек", "Mid-range"), tr("Выше среднего", "Higher budget"))
    spot, _, city = place.rpartition(",")
    in_petersburg = CENTRAL_PETERSBURG.fullmatch(city.strip())
    if in_petersburg and FORTRESS_AREA.search(spot):
        venues = (
            (tr("Теремок · Кронверкский, 47", "Teremok · 47 Kronverksky Ave"), _map_search("Теремок Кронверкский проспект 47 Санкт-Петербург")),
            (tr("Место · Кронверкский, 59", "Mesto · 59 Kronverksky Ave"), "https://mestorestoran.ru/"),
            (tr("Баклажан · Александровский парк, 4/3", "Baklazhan · 4/3 Alexandrovsky Park"), "https://ginza.ru/spb/restaurant/baklajan_velikanpark"),
        )
        text = tr("Варианты в районе Горьковской. Сверьте меню и часы кухни на дату ужина.",
                  "Options around Gorkovskaya. Check menus and kitchen hours for your dinner date.")
    elif CENTRAL_PETERSBURG.fullmatch(place) or in_petersburg and CENTRAL_LANDMARK.search(spot):
        venues = (
            (tr("Теремок · Невский, 60", "Teremok · 60 Nevsky Ave"), _map_search("Теремок Невский проспект 60 Санкт-Петербург")),
            (tr("Марчеллис · Невский, 43", "Marcellis · 43 Nevsky Ave"), "https://www.marcellis.ru/restaurants/nevskiy_43/"),
            (tr("Мансарда · Почтамтская, 3", "Mansarda · 3 Pochtamtskaya St"), "https://www.ginza.ru/spb/restaurant/mansarda"),
        )
        text = tr("Варианты в центре Петербурга. Сверьте меню и часы кухни на дату ужина.",
                  "Options in central Saint Petersburg. Check menus and kitchen hours for your dinner date.")
    else:
        searches = (tr("недорогое кафе", "inexpensive cafe"), tr("ресторан средний чек", "mid-range restaurant"),
                    tr("ресторан высокой кухни", "fine dining restaurant"))
        venues = [(tr("Поиск заведений", "Search venues"), _map_search(f"{place}, {query}")) for query in searches]
        text = tr(f"Подборки рядом с «{place}». Сравните средний чек и часы кухни в карточках.",
                  f"Search near {place}. Compare typical spend and kitchen hours on the listings.")
    return {"text": text, "links": [], "restaurant_options": [
        {"tier": budget, **link(label, url)} for budget, (label, url) in zip(budgets, venues)
    ]}


def _travel(action, destination, origin, transport, area):
    if not transport:
        transport = next((name for name, pattern in MODE.items() if pattern.search(action)), None)
    if not destination and (match := ROUTE.search(action)):
        origin, destination = origin or _place(match[1]), _place(match[2])
    if not destination and (match := TO.search(action)):
        destination = _place(match[1])
        if destination and area and _local_stop(destination) and area.casefold() not in destination.casefold():
            destination = f"{destination}, {area}"
    if not destination and not origin:
        destination = area
    if transport == "walking" and not origin and not TO.search(action) and (not area or area == destination) and re.fullmatch(r"пеший маршрут|walking route", action, re.I):
        return None
    links = []
    if destination:
        if transport != "flight":
            links.append(link(tr("Построить маршрут", "Get directions"), _directions(destination, origin, transport)))
        else:
            links.append(link(tr("Посмотреть транспорт в месте прибытия", "See transport at the destination"),
                              _map_search(f"{destination}, {tr('аэропорты', 'airports')}")))
    if transport == "flight":
        links.extend([
            link(tr("Туту", "Tutu"), "https://avia.tutu.ru/"),
            link("Ozon Travel", "https://www.ozon.ru/travel/flight/"),
            link("Aviasales", "https://www.aviasales.ru/"),
        ])
        text = tr("Сравните итоговую цену с багажом и проверьте, из какого аэропорта вылет и куда прилетает рейс.",
                  "Compare the total fare including baggage and check the departure and arrival airports.")
    elif transport == "train":
        links.append(link(tr("Ж/д билеты · Туту", "Train tickets · Tutu"), "https://www.tutu.ru/poezda/"))
        text = tr("Сверьте вокзал отправления и станцию прибытия перед покупкой.",
                  "Check the departure and arrival stations before booking.")
    elif transport == "bus":
        links.append(link(tr("Автобусные билеты · Туту", "Bus tickets · Tutu"), "https://bus.tutu.ru/"))
        text = tr("Сверьте остановку посадки и место прибытия перед покупкой.",
                  "Check the actual boarding stop and arrival point before booking.")
    elif transport == "ferry" and destination:
        links.append(link(tr("Найти паромный терминал", "Find the ferry terminal"),
                          _map_search(f"{destination}, {tr('паромный терминал', 'ferry terminal')}")))
        text = tr("Сверьте причал и найдите рейс на сайте перевозчика.", "Check the pier and find the sailing with its operator.")
    elif destination and transport is None and not _local_stop(destination):
        links.append(link(tr("Сравнить билеты · Туту", "Compare tickets · Tutu"), "https://www.tutu.ru/"))
        text = tr("Для местной поездки проверьте маршрут на карте. Для междугородней сравните доступный транспорт на дату из плана.",
                  "Use the map for local travel. For an intercity trip, compare available transport for the date in your plan.")
    else:
        text = None
    return {"text": text, "links": links} if links else None


def _local_stop(destination):
    return bool(LOCAL_STOP.search(destination) or any(pattern.search(destination) for pattern, *_ in MUSEUMS))


def build(title: str, *, location=None, origin=None, destination=None, transport=None):
    """Match the action before its optional location. Every link opens only after a click."""
    prefix, _, suffix = title.partition(" · ")
    action = prefix.strip()
    area = _place(location) or _place(suffix) or _place(destination)
    if DINNER.search(action):
        if HOME_MEAL.search(action):
            return None
        match = MEAL_AREA.search(action)
        place = _place(match[1]) if match else None
        if place and not MEAL_WITHOUT_PLACE.fullmatch(place) and not _place(location):
            area = place
        return _dinner(area)
    if TRAVEL.search(action) or transport in MODE or BOOK_TRANSPORT.search(action) and any(pattern.search(action) for pattern in MODE.values()):
        return _travel(action, _place(destination), _place(origin), transport if transport in MODE else None, area)
    if BOOK_LODGING.search(action):
        links = [link(tr("Островок · жильё", "Ostrovok · accommodation"), "https://ostrovok.ru/"),
                 link(tr("Туту · отели", "Tutu · hotels"), "https://hotel.tutu.ru/")]
        if area:
            links.insert(0, link(tr("Отели на карте", "Hotels on the map"), _map_search(f"{area}, {tr('отели', 'hotels')}")))
        return {"text": tr("Сравните полную стоимость за все ночи и срок бесплатной отмены.",
                           "Compare the total stay price and the free cancellation deadline."), "links": links}
    if CHECK_IN.search(action) and _place(location):
        return {"links": [link(tr("Как добраться до места заселения", "Directions to check-in"), _directions(area))]}
    for pattern, ru, en, url in MUSEUMS:
        if pattern.search(action):
            return {"text": tr("Сверьте доступные сеансы на день посещения.", "Check ticket slots for your visit date."),
                    "links": [link(tr(f"Билеты · {ru}", f"Tickets · {en}"), url)]}
    if VISIT.search(action) and area:
        return {"links": [link(tr("Найти место и расписание", "Find the venue and opening hours"), _map_search(f"{action}, {area}"))]}
    if re.search(r"встреч|созвон|собеседован|meeting|interview|\bcall\b", action, re.I) and re.search(r"\bzoom\b", action, re.I):
        return {"text": tr("Проверьте микрофон и камеру перед звонком.", "Test your microphone and camera before the call."),
                "links": [link(tr("Тестовая встреча Zoom", "Zoom test meeting"), "https://zoom.us/test")]}
    if re.search(r"(?:отправ\w+|оформи\w+|ship|send|post)\s+.*(?:посыл\w+|parcel|package)", action, re.I) and re.search(r"\b(?:сдэк|cdek)\b", action, re.I):
        return {"text": tr("Взвесьте посылку в упаковке и измерьте коробку для расчёта тарифа.",
                           "Weigh and measure the packed parcel to get a rate."),
                "links": [link(tr("Рассчитать доставку · СДЭК", "Calculate shipping · CDEK"), "https://www.cdek.ru/ru/calculate")]}
    if re.search(r"\b(?:повторить|выучить|запомнить|learn|memorize|memorise|revise|review)\b.{0,45}\b(?:новые слова|словарн\w+ слова|лексику|vocabulary|new words)\b", action, re.I):
        return {"text": tr("Сделайте карточки со словом в короткой фразе. При повторении сначала вспомните перевод, затем откройте ответ.",
                           "Make cards with each word in a short sentence. Recall the translation before revealing the answer."),
                "links": [link(tr("Интервальное повторение · Anki", "Spaced repetition · Anki"), "https://apps.ankiweb.net/")]}
    return None
