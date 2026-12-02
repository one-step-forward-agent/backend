"""Guided welcome intake against an explicitly disposable PostgreSQL."""
import os
from datetime import datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from app.core.database import session_factory
from app.models.models import ConversationMessage, ProactivityDelivery
from app.services import goal_planning, proactivity

pytestmark = pytest.mark.skipif(
    os.getenv("ANALYTICS_DISPOSABLE_DB") != "1", reason="Requires explicitly verified disposable database",
)


async def account(client, language="ru"):
    headers = {"Accept-Language": language}
    response = await client.post("/auth/register", headers=headers, json={
        "email": f"guided-{uuid4().hex}@example.test", "password": "password-123", "timezone": "Europe/Moscow",
    })
    assert response.status_code == 201, response.text
    return {**headers, "Authorization": f"Bearer {response.json()['access_token']}"}


async def say(client, headers, text, **kwargs):
    response = await client.post("/api/assistant/chat", headers=headers, json={"text": text, **kwargs})
    assert response.status_code == 200, response.text
    return response.json()


async def test_welcome_refresh_and_calendar_controls(client):
    headers = await account(client)
    history = (await client.get("/api/assistant/history", headers=headers)).json()
    welcome = history[0]
    assert "срочное и важное" in welcome["text"]
    assert welcome["reply"]["replies"] == [
        "Подключить календарь", "Составить план тренировок", "Составить рабочий план", "Добавить срочный дедлайн",
    ]

    async with session_factory() as session:
        row = await session.get(ConversationMessage, welcome["id"])
        row.content = "Привет! Я Дейла. Уникальный текст кампании.\n\n" + proactivity.planning_question(False)
        row.reply = {**row.reply, "text": row.content, "replies": ["Позже"], "dialogue_question_id": 123, "trusted_quick_replies": False}
        await session.commit()
    replay = (await client.get("/api/assistant/history", headers=headers)).json()[0]
    assert replay["id"] == welcome["id"]
    assert "Уникальный текст кампании" in replay["text"]
    assert "срочное и важное" in replay["text"]
    assert replay["reply"]["dialogue_question_id"] == 123
    assert replay["reply"]["replies"] == welcome["reply"]["replies"]

    choice = await say(client, headers, "Подключить календарь")
    assert choice["replies"] == ["Google Calendar", "Яндекс Календарь", "Apple Calendar"]
    assert "assistant_form" not in choice
    form = await say(client, headers, "Яндекс Календарь")
    assert form["assistant_form"] == {"kind": "calendar", "provider": "yandex"}
    direct = await say(client, headers, "Я хочу подключить Apple Calendar")
    assert direct["assistant_form"] == {"kind": "calendar", "provider": "apple"}


async def test_deadline_collects_required_values_with_profile_timezone(client):
    headers = await account(client, "en")
    tomorrow = datetime.now(ZoneInfo("Europe/Moscow")).date() + timedelta(days=1)
    replies = [(await say(client, headers, text)) for text in
               ("Add an urgent deadline", "Send the final quote", "February 31, 2027", "tomorrow at 17:30")]
    assert "What exactly" in replies[0]["text"]
    assert "Which day" in replies[1]["text"]
    assert "upcoming date" in replies[2]["text"]
    assert replies[3]["assistant_form"] == {
        "kind": "deadline", "title": "Send the final quote", "date": tomorrow.isoformat(), "time": "17:30", "description": None,
    }
    assert not (await client.get("/api/events", headers=headers)).json()


async def test_dated_workout_plan_is_confirmable_and_refinable(client):
    headers = await account(client)
    question = await say(client, headers, "Составить план тренировок")
    assert "Какой вид тренировок" in question["text"] and question["replies"] == []
    frequency = await say(client, headers, "Бег")
    assert "Сколько раз" in frequency["text"] and frequency["replies"] == list("1234567")
    plan = await say(client, headers, "2")
    assert plan["goal_plan"] is True
    assert len(plan["events"]) == 2
    assert all("бег" in step["explanation"].lower() for step in plan["events"])
    assert not (await client.get("/api/events", headers=headers)).json()
    response = await client.post(f"/api/assistant/drafts/{plan['draft_id']}/confirm", headers=headers)
    assert response.status_code == 200, response.text
    saved = response.json()
    assert saved["kind"] == "created" and saved["goal_plan"] is True
    event_id = saved["events"][0]["id"]
    refined = await say(client, headers, f"/step {event_id}")
    assert refined["text"] == "" and "лёгкий бег" in refined["step_support"]["text"]
    other = await account(client)
    denied = await say(client, other, f"/step {event_id}")
    assert "Не удалось найти" in denied["text"]


async def test_work_plan_accepts_user_phrasing_and_keeps_interrupted_welcome(client):
    headers = await account(client)
    guidance = await say(client, headers, "Составь план выполнения моих работ")
    assert "рабочий результат" in guidance["text"]
    due = (datetime.now(ZoneInfo("Europe/Moscow")).date() + timedelta(days=3)).isoformat()
    plan = await say(client, headers, f"Отправить смету клиенту до {due}")
    assert plan["goal_plan"] is True
    assert len(plan["events"]) == 3
    assert all(item["date"] <= due and item["benefit"] for item in plan["events"])

    async with session_factory() as session:
        me = (await client.get("/api/me", headers=headers)).json()
        row = await session.scalar(select(ConversationMessage).join(ProactivityDelivery, ProactivityDelivery.message_id == ConversationMessage.id)
                                   .where(ProactivityDelivery.user_id == me["id"], ProactivityDelivery.key == "welcome"))
        row.reply = {**row.reply, "replies": ["Позже"]}
        await session.commit()
    history = (await client.get("/api/assistant/history", headers=headers)).json()
    assert history[0]["reply"]["replies"] == ["Позже"]


async def test_deadline_state_yields_to_an_explicit_command(client):
    headers = await account(client)
    await say(client, headers, "Добавить срочный дедлайн")
    command = await say(client, headers, "Сегодня", onboarding_planning=True)
    assert command["kind"] == "agenda"
    assert "assistant_form" not in command and "guided_prompt" not in command


async def test_russian_urgent_title_preserves_infinitive(client):
    headers = await account(client)
    await say(client, headers, "Добавить срочный дедлайн")
    question = await say(client, headers, "Отправить макет клиенту")
    assert "К какому дню" in question["text"]
    answer = await say(client, headers, "завтра в 16:00")
    assert answer["assistant_form"]["title"] == "Отправить макет клиенту"
    assert answer["assistant_form"]["time"] == "16:00"


async def test_telegram_calendar_prompt_links_to_site(client, user):
    _, chat_id = user
    response = await client.post(f"/internal/bot/chat/{chat_id}", headers={"X-Bot-Token": os.environ["BOT_API_TOKEN"]},
                                 json={"text": "Я хочу подключить Google Calendar"})
    assert response.status_code == 200
    assert "https://deyla.tech/app/integrations" in response.json()["text"]
    assert "assistant_form" not in response.json()


@pytest.mark.parametrize(("context", "label"), [
    ("поездка в Стамбул, вылет в 20:00", "Подготовиться к вылету"),
    ("прилет в Париж, обратно поездом", "Подготовиться к отправлению поезда"),
    ("путешествие в Турцию, обратно на пароме", "Подготовиться к отправлению парома"),
])
def test_trip_preparation_names_explicit_return_transport(context, label):
    final = goal_planning.travel_steps(context, datetime.now().date(), 3, "Test")[-1]
    assert final.title == label
    assert "билет" in final.explanation.lower()


async def test_clear_deadline_can_answer_the_welcome_directly(client):
    headers = await account(client)
    answer = await say(client, headers, "Сдать отчёт к пятнице", onboarding_planning=True)
    assert answer["assistant_form"]["title"] == "Сдать отчёт"
    assert datetime.fromisoformat(answer["assistant_form"]["date"]).weekday() == 4
