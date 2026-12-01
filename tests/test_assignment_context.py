"""Assignment context choices, scoped callbacks and targeted team invitations."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.core.database import session_factory
from app.models.models import ConversationMessage, SendDraft, TeamMember, TeamTask, User
from app.services import agent
from tests.conftest import BOT_HEADERS
from tests.test_friends import befriend, events_of, person, queued, say, send_draft
from tests.test_teams import personal_cards, team_of


async def choose(client, actor, reply, index, *, telegram=False):
    if telegram:
        path, headers = f"/internal/bot/chat/{actor['chat_id']}/quick-reply", BOT_HEADERS
    else:
        path, headers = "/api/assistant/quick-reply", actor["headers"]
    return await client.post(path, headers=headers, json={"message_id": reply["message_id"], "index": index})


async def test_personal_assignment_requires_a_context_and_binds_the_choice(client):
    sender, friend, outsider = await person(client, "Анна"), await person(client, "Иван"), await person(client, "Пётр")
    await befriend(client, sender, friend)
    team_a = await team_of(client, sender, (friend, "Иван"), name="Север")
    team_b = await team_of(client, sender, (friend, "Другой Иван"), name="Юг")
    reply = await say(client, sender, "Поручи Ивану подготовить макет к пятнице", send=False)
    assert [option["kind"] for option in reply["assignment_choices"]] == ["friend", "team", "team", "new_team"]
    assert reply["replies"] == ["Как другу", f"В команде @{team_a['tag']}", f"В команде @{team_b['tag']}", "Создать команду и проект"]
    async with session_factory() as session:
        assert not await session.scalar(select(SendDraft.id).where(SendDraft.user_id == sender["id"]))
    assert (await choose(client, outsider, reply, 1)).status_code == 404
    assert (await choose(client, sender, reply, 23)).status_code == 409

    newer = await say(client, sender, "Поручи Ивану записать видео к пятнице", send=False)
    assert (await choose(client, sender, reply, 1)).status_code == 409
    chosen = await choose(client, sender, newer, 2, telegram=True)
    assert chosen.status_code == 200, chosen.text
    draft = chosen.json()
    assert draft["type"] == "team_task" and draft["title"] == "Записать видео" and draft["to"] == "Другой Иван"
    assert (await choose(client, sender, newer, 1)).status_code == 409
    task = await send_draft(client, sender, draft)
    assert task["team_id"] == team_b["id"]
    [received] = await personal_cards(client, friend)
    assert received["actions"] == ["accept", "reject"] and received["needs_schedule"] is False
    assert received["deadline_at"] and not received["start_at"]
    accept_url = f"/internal/bot/chat/{friend['chat_id']}/team-tasks/{task['task_id']}/accept"
    accepted = await client.post(accept_url, headers=BOT_HEADERS)
    assert accepted.status_code == 200 and accepted.json()["confirm"] == "accepted"
    [event] = await events_of(friend["id"])
    assert event.deadline_at == datetime.fromisoformat(received["deadline_at"])


async def test_new_team_is_confirmed_and_recipient_joins_before_assignment(client):
    sender, friend, outsider = await person(client, "Анна"), await person(client, "Иван"), await person(client, "Пётр")
    await befriend(client, sender, friend)
    original = await team_of(client, sender, (friend, "Иван"))
    question = await say(client, sender, "Поручи Ивану проверить смету", send=False)
    start = await choose(client, sender, question, 2)
    assert start.status_code == 200 and "Команда / Проект" in start.json()["text"]
    draft = await say(client, sender, "Новая команда / Смета", send=False)
    assert draft["type"] == "team_setup" and draft["actions"] == ["send", "cancel"]
    assert [team["id"] for team in (await client.get("/api/teams", headers=sender["headers"])).json()] == [original["id"]]
    result = await send_draft(client, sender, draft)
    assert result["kind"] == "team_setup", result
    assert result["team_id"] != original["id"]
    assert (await client.post(f"/api/send-drafts/{draft['draft_id']}/send", headers=sender["headers"])).status_code == 409

    invitations = [note.payload["card"] for note in await queued(friend["id"])
                   if note.payload["card"]["kind"] == "team_invite"]
    [invite] = invitations
    assert invite["join_url"] == result["join_url"]
    endpoint = "/api/teams/join/" + invite["join_url"].rsplit("/", 1)[1]
    assert (await client.get(endpoint, headers=outsider["headers"])).status_code == 404
    assert (await client.post(endpoint, headers=outsider["headers"], json={"name": "Пётр"})).status_code == 404
    async with session_factory() as session:
        pending = await session.get(TeamTask, result["task_id"])
        assert pending.assignee_id is None and pending.project_id == result["project_id"]
        assert not await session.scalar(select(TeamMember.id).where(
            TeamMember.team_id == result["team_id"], TeamMember.user_id == friend["id"],
        ))
    assert (await client.post(endpoint, headers=friend["headers"], json={"name": "Иван"})).status_code == 200
    assert (await client.post(endpoint, headers=friend["headers"], json={"name": "Иван"})).status_code == 409
    [task] = await personal_cards(client, friend)
    assert task["team_id"] == result["team_id"] and task["needs_schedule"] is True
    declined = await client.post(f"/internal/bot/chat/{friend['chat_id']}/team-tasks/{task['task_id']}/reject", headers=BOT_HEADERS)
    assert declined.status_code == 200 and declined.json()["confirm"] == "rejected"
    assert not await events_of(friend["id"])


async def test_personal_choice_and_model_reply_guard(client):
    sender, friend = await person(client, "Анна"), await person(client, "Иван")
    await befriend(client, sender, friend)
    await team_of(client, sender, (friend, "Иван"))
    reply = await say(client, sender, "Поручи Ивану проверить макет завтра", send=False)
    answer = await choose(client, sender, reply, 0)
    assert answer.status_code == 200 and answer.json()["type"] == "friend_task"
    async with session_factory() as session:
        untrusted = ConversationMessage(user_id=sender["id"], role="assistant", content="Что сделать?",
                                        reply={"kind": "answer", "replies": ["Отправь"]}, created_at=datetime.now(timezone.utc))
        session.add(untrusted)
        await session.commit()
    assert (await choose(client, sender, {"message_id": untrusted.id}, 0)).status_code == 409


async def test_contextless_preference_offer_no_longer_appears_in_history(client):
    actor = await person(client, "Анна")
    async with session_factory() as session:
        message = ConversationMessage(user_id=actor["id"], role="assistant", content="Предложить поход в магазин?",
                                      reply={"kind": "answer", "proactivity": {"status": "offered", "type": "followup"}},
                                      created_at=datetime.now(timezone.utc) + timedelta(seconds=1))
        session.add(message)
        await session.commit()
    history = await client.get("/api/assistant/history", headers=actor["headers"])
    assert message.id not in {row["id"] for row in history.json()}
    assert (await client.post(f"/api/assistant/messages/{message.id}/proposal", headers=actor["headers"])).status_code == 404


async def test_preparation_prompt_needs_outcome_and_has_no_unbound_material_choice(client):
    actor = await person(client, "Анна")
    reply = await say(client, actor, "У меня завтра встреча в 15:00", send=False)
    assert "результата" in reply["text"]
    assert reply["replies"] == []


async def test_model_team_guess_cannot_skip_explicit_context(client):
    sender, friend = await person(client, "Анна"), await person(client, "Иван")
    await befriend(client, sender, friend)
    team = await team_of(client, sender, (friend, "Иван"))
    tz = ZoneInfo("Europe/Moscow")
    member_id = next(member["id"] for member in team["members"] if not member["me"])
    async with session_factory() as session:
        actor = await session.get(User, sender["id"])
        turn = agent.Turn(session=session, user=actor, tz=tz, now=datetime.now(tz),
                          text="Мне нужно, чтобы Иван подготовил макет к пятнице")
        operation = {"action": "delegate", "team_id": team["id"], "team_member_id": member_id,
                     "task_text": "подготовить макет к пятнице"}
        reply = (await agent.social_operation(turn, operation))["reply"]
        assert [option["kind"] for option in reply["assignment_choices"]] == ["friend", "team", "new_team"]
        assert not await session.scalar(select(SendDraft.id).where(SendDraft.user_id == sender["id"]))
