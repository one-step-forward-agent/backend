"""Parse public fixtures without network or model credentials."""
from datetime import date, timedelta

from services.travel_discovery import _phil_events, _ticketmaster_events, _voyage_places


def test_voyage_lists_destinations_with_coordinates_only_in_visit_sections():
    page = """
    <h2>Get in</h2>
    <bdi class="vcard"><span class="listing-name">Airport</span><a data-lat="1" data-lon="2"></a></bdi>
    <h2><span id="See">See</span></h2>
    <div class="vcard" data-group="see"><span class="listing-name" id="Museum">Art Museum</span>
    <span class="listing-address">1 &amp; 2 High Street</span><a data-lat="51.2" data-lon="-0.3"></a></div>
    <bdi class="vcard"><span class="listing-name">Location unknown</span></bdi>
    <h2>Eat</h2>
    <bdi class="vcard"><span class="listing-name">Café</span><a data-lat="1" data-lon="2"></a></bdi>
    """
    [place] = _voyage_places(page, "https://en.wikivoyage.org/wiki/Example")
    assert (place.title, place.category, place.latitude, place.longitude) == ("Art Museum", "museum", 51.2, -0.3)
    assert place.address == "1 & 2 High Street"
    assert place.source_url.endswith("/Example#Museum")


def test_philharmonia_uses_advertised_local_time_and_preserves_booking_link():
    def entry(day: int, show: str, event_id: int, cancelled=False):
        return f"""
        <div itemscope itemtype="https://schema.org/MusicEvent">
            <time itemprop="startDate" datetime="2027-01-{day:02}T19:00:00+03:00"></time>
            <div itemprop="location"><meta itemprop="name" content="Большой зал"><div></div><a>Большой зал</a></div>
            <a href="/afisha/{event_id}/" itemprop="url"></a>
            <div class="_title" itemprop="name"><a>{show}</a></div>
            <button class="it-button __buy">Билеты</button>
            {"EventCancelled" if cancelled else ""}
        </div>
        """
    markup = entry(9, "Before", 100) + entry(10, "Concert", 101) + entry(10, "Cancelled", 102, cancelled=True)
    [event] = _phil_events(markup, date(2027, 1, 10), date(2027, 1, 11))
    assert event.title == "Concert"
    assert event.start.hour == 19 and event.start.utcoffset() == timedelta(hours=3)
    assert event.end is None
    assert event.address == "Михайловская улица, 2"
    assert event.source_url == event.booking_url == "https://www.philharmonia.spb.ru/afisha/101/"


def test_ticketmaster_skips_unconfirmed_times_and_parses_venue_timezone():
    concert = {"name": "A concert", "url": "https://www.ticketmaster.com/event/example", "dates": {
        "start": {"localDate": "2027-08-21", "localTime": "20:00:00"},
        "timezone": "Europe/Paris",
        "status": {"code": "onsale"},
    }}
    unknown = dict(concert, dates={"start": {"localDate": "2027-08-21", "timeTBA": True}})
    cancelled = dict(concert, dates={**concert["dates"], "status": {"code": "cancelled"}})
    events = {"_embedded": {"events": [unknown, cancelled, concert]}}
    [event] = _ticketmaster_events(events, date(2027, 8, 20), date(2027, 8, 21))
    assert event.start.hour == 20 and event.start.utcoffset() == timedelta(hours=2)
    assert event.booking_url == concert["url"]
