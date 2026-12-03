"""Find public places and dated listings for a destination without a model."""

import asyncio
import html
import math
import os
import re
from dataclasses import dataclass
from datetime import date, datetime
from urllib.parse import quote, urlencode, urljoin, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from playwright.async_api import Error as BrowserError, async_playwright

from services.public_web import BROWSER_LOOKUPS


@dataclass(frozen=True)
class Place:
    title: str
    latitude: float
    longitude: float
    source_url: str
    category: str
    address: str | None = None
    guidance: str | None = None


@dataclass(frozen=True)
class Listing:
    title: str
    start: datetime
    end: datetime | None
    place: str | None
    address: str | None
    source_url: str
    booking_url: str | None
    latitude: float | None = None
    longitude: float | None = None
    guidance: str | None = None


@dataclass(frozen=True)
class Discovery:
    places: tuple[Place, ...] = ()
    events: tuple[Listing, ...] = ()
    event_sources: tuple[str, ...] = ()


_BROWSER_HOSTS = {"ru.wikivoyage.org", "en.wikivoyage.org", "www.philharmonia.spb.ru"}
_PHILHARMONIA = "https://www.philharmonia.spb.ru"
_PETERSBURG = re.compile(r"санкт[\s-]*петербург|(?:saint|st\.?)\s+petersburg", re.I)
_HEADINGS = re.compile(r"<h2\b[^>]*>(.*?)</h2>", re.I | re.S)
_CARD = re.compile(r"<(?:bdi|span|div)\b[^>]*\bclass=\"vcard\"[^>]*>", re.I)
_EVENT = re.compile(r'<div[^>]{0,500}itemtype="https://schema.org/MusicEvent"[^>]*>', re.I)
_TAGS = re.compile(r"<[^>]+>")
_CATEGORIES = (
    ("museum", r"музей|эрмитаж|галерея|museum|hermitage|gallery"),
    ("park", r"парк|сад|park|garden"),
    ("viewpoint", r"смотров|viewpoint|observation"),
    ("theatre", r"театр|опера|концерт|theatre|theater|opera|concert"),
    ("landmark", r""),
)


def _text(markup: str) -> str:
    return " ".join(html.unescape(_TAGS.sub("", markup)).split())


def _match(pattern: str, markup: str) -> str:
    found = re.search(pattern, markup, re.I | re.S)
    return found[1] if found else ""


def _canonical_url(value: str, origin="") -> str | None:
    url = urljoin(origin, html.unescape(value))
    target = urlsplit(url)
    return url if target.scheme == "https" and target.hostname and not target.username and not target.password else None


def _coords(lat, lon) -> tuple[float, float] | None:
    try:
        lat, lon = float(lat), float(lon)
        if math.isfinite(lat) and math.isfinite(lon) and abs(lat) <= 90 and abs(lon) <= 180:
            return lat, lon
    except (ValueError, TypeError):
        pass
    return None


def _voyage_places(markup: str, source: str) -> list[Place]:
    places = []
    headings = list(_HEADINGS.finditer(markup))
    for index, heading in enumerate(headings):
        label = _text(heading[1]).casefold()
        if not re.match(r"see\b|do\b|что посмотреть|чем заняться|достопримечательности|занятия", label):
            continue
        section = markup[heading.end():headings[index + 1].start() if index + 1 < len(headings) else len(markup)]
        cards = list(_CARD.finditer(section))
        for card_index, opening in enumerate(cards):
            card = section[opening.end():cards[card_index + 1].start() if card_index + 1 < len(cards) else len(section)]
            anchor = _match(r'<span\s+id="([^"]+)"[^>]*class="[^"]*listing-name', card)
            if not anchor:
                anchor = _match(r'<span\b[^>]*class="[^"]*listing-name[^"]*"[^>]*\bid="([^"]+)', card)
            name = _text(_match(r'<span\b[^>]*class="[^"]*listing-name[^"]*"[^>]*>(.*?)</span>', card))
            xy = _coords(_match(r'class="latitude"[^>]*>([^<]+)', card) or _match(r'data-lat="([^"]+)', card),
                         _match(r'class="longitude"[^>]*>([^<]+)', card) or _match(r'data-lon="([^"]+)', card))
            if not name or not xy:
                continue
            address = _text(_match(r'<span\b[^>]*class="[^"]*listing-address[^"]*"[^>]*>(.*?)</span>', card))
            category = next(kind for kind, pattern in _CATEGORIES if re.search(pattern, name, re.I))
            url = f"{source}#{quote(html.unescape(anchor), safe='_-')}" if anchor else source
            places.append(Place(name[:180], *xy, url, category, address[:200] or None))
    return places


def _wikivoyage_url(host: str, title: str) -> str:
    return f"https://{host}/wiki/{quote(title.replace(' ', '_'), safe='/')}"


async def _navigate(context, url, *, json=False):
    page = await context.new_page()
    try:
        response = await page.goto(url, wait_until="domcontentloaded", timeout=5500)
        if response and response.ok and urlsplit(page.url).hostname == urlsplit(url).hostname:
            return await response.json() if json else await page.content()
    except (BrowserError, ValueError):
        return None
    finally:
        await page.close()
    return None


async def _voyage(context, host: str, title: str) -> list[Place]:
    async def article(name):
        params = urlencode({"action": "parse", "page": name, "redirects": 1, "prop": "text|links",
                            "format": "json", "formatversion": 2})
        result = await _navigate(context, f"https://{host}/w/api.php?{params}", json=True)
        return (result or {}).get("parse", {})

    main = await article(title)
    if not main:
        return []
    article_title = main.get("title", title)
    places = _voyage_places(main.get("text", ""), _wikivoyage_url(host, article_title))
    districts = [link["title"] for link in main.get("links", []) if
                 link.get("title", "").startswith(article_title + "/") and link.get("ns", 0) == 0]
    districts.sort(key=lambda district: not bool(re.search(r"/(?:cent[er]+|центр)\b", district, re.I)))
    if len(places) < 30 and districts:
        for district in await asyncio.gather(*(article(name) for name in districts[:3])):
            if district.get("title"):
                places.extend(_voyage_places(district.get("text", ""), _wikivoyage_url(host, district["title"])))
    return places


def _datetime(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value and "T" in value else None
    except (TypeError, ValueError):
        return None


def _phil_events(markup: str, start: date, end: date) -> list[Listing]:
    events = []
    blocks = _EVENT.split(markup)[1:]
    for block in blocks:
        starts = _datetime(_match(r'<time\b[^>]*itemprop="startDate"[^>]*datetime="([^"]+)', block))
        if starts is None or not start <= starts.date() <= end or re.search(r'EventCancelled|__cancelled', block, re.I):
            continue
        finish = _datetime(_match(r'<time\b[^>]*itemprop="endDate"[^>]*datetime="([^"]+)', block))
        name = _text(_match(r'<div\b[^>]*class="_title"[^>]*>(.*?)</div>', block))
        path = _match(r'<a\b[^>]*href="(/afisha/[0-9]+/)"[^>]*itemprop="url"', block)
        if not name or not path:
            continue
        url = _PHILHARMONIA + path
        hall = _text(_match(r'<div\b[^>]*itemprop="location"[^>]*>[^<]*(?:<meta[^>]*>)?\s*(?:<div></div>)?\s*<a[^>]*>(.*?)</a>', block))
        # Venue addresses are published at /about/roadmap/ on the same site.
        if "большой" in hall.casefold():
            address = "Михайловская улица, 2"
            xy = (59.93594, 30.33733)
        elif "малый" in hall.casefold():
            address = "Невский проспект, 30"
            xy = (59.93495, 30.32972)
        else:
            address = None
            xy = (None, None)
        guidance = _text(_match(r'<div\b[^>]*itemprop="disambiguatingDescription"[^>]*>(.*?)</div>', block))
        events.append(Listing(name[:180], starts, finish, hall or "Санкт-Петербургская филармония",
                              address, url, url if "__buy" in block else None, *xy, guidance[:240] or None))
    return events


async def _philharmonia(context, start: date, end: date):
    months = sorted({(day.year, day.month) for day in (start, end)} | (
        {(start.year + (start.month == 12), start.month % 12 + 1)} if (end - start).days > 31 else set()))
    urls = [f"{_PHILHARMONIA}/afisha/?year={year - (month <= 6)}&month={month}" for year, month in months]
    pages = await asyncio.gather(*(_navigate(context, url) for url in urls))
    return [event for page in pages if page for event in _phil_events(page, start, end)], tuple(
        url for url, page in zip(urls, pages) if page and _EVENT.search(page)
    )


def _ticketmaster_events(response: dict, start: date, end: date) -> list[Listing]:
    events = []
    for event in response.get("_embedded", {}).get("events", []):
        dates = event.get("dates") or {}
        if dates.get("status", {}).get("code") in {"cancelled", "postponed", "rescheduled"}:
            continue
        local = dates.get("start") or {}
        starts = _datetime(f"{local.get('localDate', '')}T{local.get('localTime', '')}")
        if not starts or not start <= starts.date() <= end or local.get("timeTBA") or local.get("dateTBD"):
            continue
        url = _canonical_url(event.get("url") or "")
        if not url or not event.get("name"):
            continue
        venues = event.get("_embedded", {}).get("venues") or [{}]
        venue = venues[0]
        location = venue.get("location") or {}
        xy = _coords(location.get("latitude"), location.get("longitude")) or (None, None)
        ends = dates.get("end") or {}
        finish = _datetime(f"{ends.get('localDate', '')}T{ends.get('localTime', '')}")
        if dates.get("timezone"):
            try:
                zone = ZoneInfo(dates["timezone"])
                starts = starts.replace(tzinfo=zone)
                finish = finish.replace(tzinfo=zone) if finish else None
            except (ZoneInfoNotFoundError, ValueError):
                pass
        events.append(Listing(event["name"][:180], starts, finish, venue.get("name"),
                              (venue.get("address") or {}).get("line1"), url, url, *xy))
    return events


async def _ticketmaster(city: str, start: date, end: date):
    key = os.getenv("TICKETMASTER_API_KEY")
    if not key:
        return [], ()
    if _PETERSBURG.fullmatch(city):
        return [], ()
    try:
        async with httpx.AsyncClient(timeout=5, follow_redirects=False) as client:
            response = await client.get("https://app.ticketmaster.com/discovery/v2/events.json", params={
                "apikey": key, "city": city, "size": 30, "sort": "date,asc", "locale": "*",
                "localStartDateTime": f"{start}T00:00:00,{end}T23:59:59",
                "includeTBA": "no", "includeTBD": "no",
            })
            response.raise_for_status()
            return _ticketmaster_events(response.json(), start, end), ("https://www.ticketmaster.com/",)
    except (httpx.HTTPError, ValueError, TypeError, AttributeError):
        return [], ()


async def discover(destination: str, start: date, end: date, *, en: bool) -> Discovery:
    city = destination.strip()[:120]
    petersburg = bool(_PETERSBURG.fullmatch(city))
    ticketmaster = _ticketmaster(city, start, end)
    browser_result, marketplace_result = await asyncio.gather(
        _browser_discovery(city, start, end, en, petersburg), ticketmaster,
    )
    discovered_places, (local_events, local_sources) = browser_result
    events, sources = marketplace_result
    unique_places = {place.title.casefold(): place for place in discovered_places}
    unique_events = {(event.start.replace(tzinfo=None), event.title.casefold()): event for event in (*local_events, *events)}
    return Discovery(tuple(unique_places.values())[:90],
                     tuple(event for _, event in sorted(unique_events.items()))[:45], (*local_sources, *sources))


async def _browser_discovery(city: str, start: date, end: date, en: bool, petersburg: bool):
    async def allow(route):
        target = urlsplit(route.request.url)
        allowed = (target.hostname in _BROWSER_HOSTS and target.scheme == "https" and
                   target.path in {"/w/api.php", "/afisha/"})
        if allowed and route.request.is_navigation_request():
            await route.continue_()
        else:
            await route.abort()

    try:
        async with asyncio.timeout(16), BROWSER_LOOKUPS, async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True)
            try:
                context = await browser.new_context(java_script_enabled=False, service_workers="block")
                await context.route("**/*", allow)
                host = "en.wikivoyage.org" if en else "ru.wikivoyage.org"
                title = ("Saint Petersburg" if en else "Санкт-Петербург") if petersburg else city
                if petersburg:
                    return await asyncio.gather(_voyage(context, host, title), _philharmonia(context, start, end))
                return await _voyage(context, host, title), ([], ())
            finally:
                await browser.close()
    except (BrowserError, TimeoutError, TypeError, AttributeError, ValueError):
        return [], ([], ())
