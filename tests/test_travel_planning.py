"""Calendar intake and legacy conversation recovery for guided planning."""
import calendar
import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from app.core.database import session_factory
from app.models.models import ConversationMessage
from app.services import goal_planning
from tests.test_guided_assistant import account, say

pytestmark = pytest.mark.skipif(
    os.getenv("ANALYTICS_DISPOSABLE_DB") != "1", reason="Requires explicitly verified disposable database",
)
LOCAL_TZ = ZoneInfo("Europe/Moscow")


@pytest.fixture(autouse=True)
def no_public_lookup(monkeypatch):
    async def lookup(topic, en):
        return None

    monkeypatch.setattr(goal_planning, "public_reference", lookup)


def future_january():
    today = datetime.now(LOCAL_TZ).date()
    return today.year + (today.month != 1 or today.day >= 5)


def assert_trip(reply, year):
    assert reply["kind"] == "proposal", reply
    assert {item["date"] for item in reply["events"]} == {f"{year}-01-0{day}" for day in range(5, 10)}
    titles = " ".join(item["title"].lower() for item in reply["events"])
    assert "санкт-петербург" in titles and "эрмитаж" in titles
    assert all(term not in titles for term in ("анталья", "стамбул", "море", "побереж", "пляж"))


async def test_trip_collects_month_start_then_end_and_persists_after_reload(client):
    headers = await account(client)
    year = future_january()
    today = datetime.now(LOCAL_TZ).date()
    first = await say(client, headers, "Спланируй отпуск в Санкт-Петербург на 5 дней")
    assert first["planning_input"] == {"kind": "month", "min": today.isoformat()[:7], "purpose": "travel_month"}
    assert len(first["replies"]) == 12 and first["replies"][0] == today.isoformat()[:7]
    assert first["trusted_quick_replies"] is True
    assert "море" not in first["text"] and "город" not in first["text"]

    second = await say(client, headers, f"январь {year}", onboarding_planning=True)
    bounds = second["planning_input"]
    assert bounds["kind"] == "date" and bounds["max"] == f"{year}-01-31"
    assert bounds["min"] == max(today.isoformat(), f"{year}-01-01")
    persisted = (await client.get("/api/assistant/history", headers=headers)).json()[-1]["reply"]
    assert persisted["planning_input"] == bounds
    assert not (await client.get("/api/events", headers=headers)).json()

    third = await say(client, headers, "5")
    assert third["planning_input"] == {
        "kind": "date", "purpose": "travel_end", "min": f"{year}-01-05", "max": f"{year}-01-31",
    }
    assert len(third["replies"]) == 27 and third["replies"][0] == f"{year}-01-05"
    assert third["replies"][-1] == f"{year}-01-31"
    bad = await say(client, headers, f"{year}-01-04")
    assert bad["planning_input"] == third["planning_input"]
    assert_trip(await say(client, headers, f"{year}-01-09"), year)


async def test_complete_followup_with_city_and_negation_skips_date_prompts(client):
    headers = await account(client)
    year = future_january()
    start = await say(client, headers, f"Санкт-Петербург на 5 дней в январе {year}")
    assert start["planning_input"]["max"] == f"{year}-01-31"
    again = await say(client, headers, "Оставь только Санкт-Петербург")
    assert again["planning_input"] == start["planning_input"]
    assert_trip(await say(client, headers, "Санкт-Петербург, без моря, 5–9 января"), year)


async def test_wide_date_terms_and_exact_named_city_in_legacy_chat(client):
    year = future_january()
    for old_state in (False, True):
        headers = await account(client)
        user_id = (await client.get("/api/me", headers=headers)).json()["id"]
        legacy = {"kind": "answer", "text": "Ничего не менять", "replies": ["Ничего не менять"]}
        if old_state:
            legacy["goal_clarification"] = {
                "goal": f"Спланируй поездку в Турцию в январе {year}",
                "answers": ["на 5 дней", "добавь море"], "field": "travel",
            }
        async with session_factory() as session:
            session.add(ConversationMessage(user_id=user_id, role="assistant", content=legacy["text"], reply=legacy,
                                            created_at=datetime.now(timezone.utc)))
            await session.commit()
        assert_trip(await say(client, headers, f"Оставь только Санкт-Петербург 5–9 января {year}"), year)


async def test_arbitrary_destination_is_preserved_and_no_action_is_not_a_place(client):
    year = future_january()
    headers = await account(client)
    localized = await say(client, headers, f"Спланируй отпуск в Нижний Новгород 5–9 января {year}")
    assert localized["kind"] == "proposal"
    assert "Нижний Новгород" in localized["events"][0]["title"]
    headers = await account(client, "en")
    missing = await say(client, headers, f"Plan a trip from January 5 to January 9 {year}")
    assert missing["text"] == "Where are you going?" and missing["replies"] == []
    assert (await say(client, headers, "No change"))["text"] == missing["text"]
    result = await say(client, headers, "Reykjavik")
    assert result["kind"] == "proposal" and "Reykjavik" in result["events"][0]["title"]


async def test_other_planning_asks_for_only_the_missing_value(client):
    headers = await account(client)
    today = datetime.now(LOCAL_TZ).date()
    question = await say(client, headers, "Составь рабочий план")
    assert question["text"] == "Какой рабочий результат нужно получить?" and question["replies"] == []
    due = await say(client, headers, "Отправить смету клиенту")
    assert due["planning_input"]["min"] == today.isoformat()
    result = await say(client, headers, (today + timedelta(days=4)).isoformat())
    assert result["kind"] == "proposal"
    assert all(item["title"].endswith("Отправить смету клиенту") for item in result["events"])


async def test_too_far_generic_due_date_can_be_corrected_without_a_loop(client):
    headers = await account(client)
    today = datetime.now(LOCAL_TZ).date()
    far = (today + timedelta(days=500)).isoformat()
    prompt = await say(client, headers, f"Цель: подготовить портфолио до {far}")
    assert prompt["planning_input"]["max"] == (today + timedelta(days=365)).isoformat()
    result = await say(client, headers, (today + timedelta(days=7)).isoformat())
    assert result["kind"] == "proposal", result
    assert all(item["date"] <= (today + timedelta(days=7)).isoformat() for item in result["events"])


async def test_complete_range_overrides_a_previously_selected_month(client):
    headers = await account(client)
    year = future_january()
    first = await say(client, headers, f"Спланируй поездку в Санкт-Петербург в июле {year + 1}")
    assert first["planning_input"]["min"] == f"{year + 1}-07-01"
    assert_trip(await say(client, headers, "Санкт-Петербург, без моря, 5–9 января"), year)


async def test_work_uses_known_time_while_waiting_for_a_day(client):
    headers = await account(client)
    today = datetime.now(LOCAL_TZ).date()
    response = await say(client, headers, "Составь рабочий план: подготовить смету к 13:15")
    assert response["planning_input"]["kind"] == "date"
    assert response["guided_prompt"]["time"] == "13:15:00"
    response = await say(client, headers, (today + timedelta(days=4)).isoformat())
    assert response["kind"] == "proposal", response


async def test_telegram_can_use_last_bounded_date_choice_once(client, user):
    from tests.conftest import BOT_HEADERS

    _, chat_id = user
    start = datetime.now(LOCAL_TZ).date() + timedelta(days=45)
    path = f"/internal/bot/chat/{chat_id}"
    prompt = await client.post(path, headers=BOT_HEADERS, json={
        "text": f"Спланируй поездку в Санкт-Петербург с {start.isoformat()}",
    })
    state = prompt.json()
    last = start.replace(day=calendar.monthrange(start.year, start.month)[1])
    assert prompt.status_code == 200 and len(state["replies"]) == (last - start).days + 1
    selected = {"message_id": state["message_id"], "index": len(state["replies"]) - 1}
    response = await client.post(path + "/quick-reply", headers=BOT_HEADERS, json=selected)
    plan = response.json()
    assert response.status_code == 200 and plan["kind"] == "proposal", response.text
    assert last.isoformat() in {item["date"] for item in plan["events"]}
    assert (await client.post(path + "/quick-reply", headers=BOT_HEADERS, json=selected)).status_code == 409


async def test_pasted_january_chat_keeps_destination_and_accepts_daytime(client):
    headers = await account(client)
    year = future_january()
    first = await say(client, headers, "запланируй отпуск в санкт петербург")
    assert first["planning_input"]["purpose"] == "travel_month"
    start = await say(client, headers, "На 5 дней в январе")
    assert start["planning_input"]["purpose"] == "travel_start"
    retry = await say(client, headers, "Другие даты")
    assert retry["planning_input"] == start["planning_input"]
    assert "value" not in retry["planning_input"]
    proposal = await say(client, headers, "10-11")
    assert proposal["travel_options"]["destination"] == "Санкт-Петербург"
    assert {row["date"] for row in proposal["events"]} == {f"{year}-01-10", f"{year}-01-11"}
    repeated = await say(client, headers, "10–11 января")
    assert repeated["draft_id"] == proposal["draft_id"]
    daytime = await say(client, headers, "Днём")
    assert daytime["draft_id"] == proposal["draft_id"]
    assert all("12:00" <= row["time"] < row["end_time"] <= "18:00" for row in daytime["events"])
    assert not (await client.get("/api/events", headers=headers)).json()
    await client.post(f"/api/assistant/drafts/{proposal['draft_id']}/confirm", headers=headers)
    history = (await client.get("/api/assistant/history", headers=headers)).json()
    assert sum(bool((message["reply"] or {}).get("travel_options")) for message in history) == 1


async def test_travel_options_persist_on_edit_and_confirmation(client):
    headers = await account(client)
    year = future_january()
    proposal = await say(client, headers, f"Спланируй отпуск в Санкт-Петербурге 5–9 января {year}, без перелётов")
    options = proposal["travel_options"]
    assert options["origin"] is None and options["nights"] == 4 and options["flights"] == "none"
    assert [option["id"] for option in options["tiers"]] == ["economy", "standard", "premium"]
    assert all("вылет" not in event["title"].lower() for event in proposal["events"])
    draft = f"/api/assistant/drafts/{proposal['draft_id']}"
    selection = {"tier": "premium", "accommodation": "apartment", "flights": "none"}
    other = await account(client)
    assert (await client.put(draft + "/travel-options", json=selection, headers=other)).status_code == 404
    assert (await client.put(draft + "/travel-options", json=selection | {"flights": "private"}, headers=headers)).status_code == 422
    result = await client.put(draft + "/travel-options", json=selection, headers=headers)
    assert result.status_code == 200 and result.json()["travel_options"] == options | selection
    assert (await client.put(draft, headers=headers, json={"items": proposal["events"]})).json()["travel_options"] == options | selection
    assert (await client.get("/api/assistant/history", headers=headers)).json()[-1]["reply"]["travel_options"] == options | selection
    confirmed = await client.post(draft + "/confirm", headers=headers)
    assert confirmed.json()["travel_options"] == options | selection
    events = (await client.get("/api/events", headers=headers)).json()
    assert len(events) == len(proposal["events"])
    assert any("апартаменты" in (item.get("description") or "") for item in events)


async def test_single_day_trip_and_explicit_cross_month_range(client):
    headers = await account(client, "en")
    year = future_january()
    day = await say(client, headers, f"Plan a trip to Paris from January 5 to January 5 {year}")
    assert day["travel_options"]["accommodation"] == "none"
    assert day["travel_options"]["nights"] == 0
    trip = await say(client, headers, f"Plan a trip from Moscow to Paris from January 31 to February 2 {year} by train")
    assert trip["travel_options"]["origin"] == "Moscow"
    assert trip["travel_options"]["flights"] == "none" and trip["travel_options"]["nights"] == 2
