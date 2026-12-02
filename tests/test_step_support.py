from urllib.parse import parse_qs, urlparse

import pytest

from app.services.goal_step_metadata import legacy_comment
from app.services.step_support import build


def urls(support):
    return [urlparse(link["url"]) for link in support["links"]]


@pytest.mark.parametrize("title", ["Отправить отчёт", "Обычная тренировка", "Ужин", "Подготовить работу", "Купить подарки"])
def test_obvious_steps_and_meals_without_places_have_no_filler(title):
    assert build(title) is None


def test_route_uses_points_from_the_task_and_matches_ticket_mode():
    support = build("Поезд из Москвы в Казань")
    directions, tickets = urls(support)
    assert parse_qs(directions.query) == {
        "api": ["1"], "destination": ["Казань"], "origin": ["Москвы"], "travelmode": ["transit"],
    }
    assert tickets.netloc == "www.tutu.ru" and tickets.path == "/poezda/"
    assert {url.netloc for url in urls(build("Купить авиабилеты"))} == {
        "avia.tutu.ru", "www.ozon.ru", "www.aviasales.ru",
    }


def test_known_local_stop_uses_map_without_intercity_tickets():
    directions, = urls(build("Проезд к Эрмитажу · Санкт-Петербург"))
    assert parse_qs(directions.query)["destination"] == ["Эрмитажу, Санкт-Петербург"]


def test_dinner_uses_named_venues_in_central_petersburg_but_different_area_elsewhere():
    petersburg = build("Ужин", location="Эрмитаж, Санкт-Петербург")
    choices = petersburg["restaurant_options"]
    assert len({item["tier"] for item in choices}) == 3
    assert {item["label"].split(" · ")[0] for item in choices} == {"Теремок", "Марчеллис", "Мансарда"}
    area = "Сенная площадь, Казань"
    choices = build("Ужин", location=area)["restaurant_options"]
    queries = {parse_qs(urlparse(item["url"]).query)["text"][0] for item in choices}
    assert len(queries) == 3 and all(query.startswith(area) for query in queries)
    assert build("Приготовить ужин дома", location="Казань") is None
    fortress = build("Ужин", location="Петропавловская крепость, Санкт-Петербург")
    assert any("Баклажан" in place["label"] for place in fortress["restaurant_options"])


def test_booking_and_named_venue_use_distinct_tools():
    assert {url.netloc for url in urls(build("Забронировать отель", location="Казань"))} == {
        "yandex.ru", "hotel.tutu.ru", "ostrovok.ru",
    }
    assert urls(build("Посетить Русский музей"))[0].netloc == "ticket.rusmuseum.ru"
    assert urls(build("Собеседование в Zoom"))[0].path == "/test"
    assert urls(build("Отправить посылку через СДЭК"))[0].path == "/ru/calculate"
    assert urls(build("Повторить новые слова"))[0].netloc == "apps.ankiweb.net"


def test_legacy_filter_removes_only_known_filler_lines():
    useful = "Вход в музей со стороны Дворцовой площади"
    assert legacy_comment("Отдельное дело из вашего списка.") is None
    assert legacy_comment(f"{useful}\nЭтот пункт списка будет закрыт.") == useful
