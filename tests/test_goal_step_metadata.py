"""Confirmable goal support stays contextual across API and history reads."""
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from tests.test_guided_assistant import account, say

pytestmark = pytest.mark.skipif(
    os.getenv("ANALYTICS_DISPOSABLE_DB") != "1", reason="Requires explicitly verified disposable database",
)
TZ = ZoneInfo("Europe/Moscow")


async def confirmed_trip(client, headers):
    start = datetime.now(TZ).date() + timedelta(days=30)
    end = start + timedelta(days=4)
    draft = await say(client, headers, f"Спланируй поездку на поезде из Москвы в Санкт-Петербург с {start} по {end}")
    assert draft["kind"] == "proposal", draft
    return draft


async def test_trip_support_survives_confirmation_calendar_and_history(client):
    headers = await account(client)
    draft = await confirmed_trip(client, headers)
    arrival = draft["events"][0]
    assert "поезде" in arrival["title"] and "Санкт-Петербург" in arrival["title"]
    assert arrival["support_context"] == {
        "location": "Санкт-Петербург", "origin": "Москва", "destination": "Санкт-Петербург", "transport": "train",
    }
    assert len(arrival["step_support"]["links"]) >= 2
    dinner = next(item for item in draft["events"] if item["title"] == "Ужин")
    assert dinner["location"] == "Русский музей, Санкт-Петербург"
    assert dinner["time"] == "19:00"
    assert len(dinner["step_support"]["restaurant_options"]) == 3

    booked = await client.post(f"/api/assistant/drafts/{draft['draft_id']}/confirm", headers=headers)
    assert booked.status_code == 200, booked.text
    arrivals = booked.json()["events"]
    saved_arrival = next(event for event in arrivals if event["title"] == arrival["title"])
    assert saved_arrival["support_context"] == arrival["support_context"]
    assert saved_arrival["step_support"] == arrival["step_support"]
    event_id = saved_arrival["id"]
    saved = await client.get(f"/api/events/{event_id}", headers=headers)
    assert saved.json()["step_support"] == arrival["step_support"]
    history = await client.get("/api/assistant/history", headers=headers)
    assert history.json()[-1]["reply"]["events"][0]["step_support"] == arrival["step_support"]
    refined = await say(client, headers, f"/step {event_id}")
    assert refined["text"] == "" and refined["step_support"] == arrival["step_support"]


async def test_unknown_goal_has_no_filler_or_step_support(client):
    headers = await account(client)
    day = datetime.now(TZ).date() + timedelta(days=4)
    reply = await say(client, headers, f"Составь рабочий план: разобрать коробку к {day}")
    step, = reply["events"]
    assert step["title"].lower() == "разобрать коробку"
    assert step.get("explanation") is None and step.get("benefit") is None and step.get("description") is None
    assert "step_support" not in step
    result = await client.post(f"/api/assistant/drafts/{reply['draft_id']}/confirm", headers=headers)
    event_id = result.json()["events"][0]["id"]
    response = await say(client, headers, f"/step {event_id}")
    assert response["text"] == "К этому шагу нет дополнительных материалов."
    assert response["replies"] == [] and "step_support" not in response


async def test_renaming_draft_drops_automatic_destination_and_prose(client):
    headers = await account(client)
    draft = await confirmed_trip(client, headers)
    old = draft["events"][0]
    edited = await client.put(f"/api/assistant/drafts/{draft['draft_id']}", headers=headers, json={
        "items": [{**old, "title": "Разобрать коробку"}, *draft["events"][1:]],
    })
    assert edited.status_code == 200, edited.text
    renamed = edited.json()["events"][0]
    assert renamed["title"] == "Разобрать коробку" and renamed["location"] is None
    assert renamed["explanation"] is None and renamed["description"] is None
    assert "support_context" not in renamed and "step_support" not in renamed


def test_dinner_preference_falls_back_to_free_time_before_nineteen():
    from datetime import time
    from types import SimpleNamespace

    from app.services.goal_planning import Step, allocate

    day = datetime.now(TZ).date() + timedelta(days=1)
    now = datetime.combine(day, time(10), TZ)
    conflict = SimpleNamespace(
        status="confirmed", all_day=False, start_at=datetime.combine(day, time(19), TZ),
        end_at=datetime.combine(day, time(22), TZ),
    )
    dinner = Step("Ужин", None, None, 60, day, time(16), preferred_clock=time(19))
    result = allocate([dinner], day, day, {"workHoursTo": "22:00"}, [conflict], now)
    assert result[0][0].time() == time(16)
