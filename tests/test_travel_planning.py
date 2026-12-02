"""Calendar intake and legacy conversation recovery for guided planning."""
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
    assert first["planning_input"] == {"kind": "month", "min": today.isoformat()[:7]}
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
        "kind": "date", "min": f"{year}-01-05", "max": f"{year}-02-13", "value": f"{year}-01-09",
    }
    assert len(third["replies"]) == 40 and third["replies"][0] == f"{year}-01-05"
    assert third["replies"][-1] == f"{year}-02-13"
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
    assert prompt.status_code == 200 and len(state["replies"]) == 40
    selected = {"message_id": state["message_id"], "index": 39}
    response = await client.post(path + "/quick-reply", headers=BOT_HEADERS, json=selected)
    plan = response.json()
    assert response.status_code == 200 and plan["kind"] == "proposal", response.text
    assert (start + timedelta(days=39)).isoformat() in {item["date"] for item in plan["events"]}
    assert (await client.post(path + "/quick-reply", headers=BOT_HEADERS, json=selected)).status_code == 409
