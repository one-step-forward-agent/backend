"""Resolve a friend's assignment context before creating any sending draft."""
import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.core.lang import tr
from app.models.models import ConversationMessage, FriendStatus, Team, TeamMember, User
from app.services import friends, goal_planning, send_drafts, teams

CHOICE = "assignment_context"
FRIEND_LABEL = ("Как другу", "As a friend")
NEW_LABEL = ("Создать команду и проект", "Create a team and project")
CANCEL_LABEL = ("Отмена", "Cancel")
FRIEND_SCOPE = re.compile(r"^(?:(?:как\s+)?(?:моему\s+|моей\s+)?(?:другу|подруге)|(?:to\s+)?my\s+friend)\s+", re.I)
TEAM_SELECTION = re.compile(r"(?:в команде|in team)\s+@([\w-]{2,40})", re.I)
TEAM_NAMES = re.compile(r"^([^/\n]{1,100})\s*(?:/|\n)\s*([^/\n]{1,200})$")
WINDOW = timedelta(hours=6)


class StaleChoice(ValueError):
    pass


async def shared_teams(session, user_id: int, friend_id: int) -> list[tuple[Team, TeamMember]]:
    mine = select(TeamMember.team_id).where(TeamMember.user_id == user_id)
    rows = await session.execute(select(Team, TeamMember).join(TeamMember, TeamMember.team_id == Team.id).where(
        Team.id.in_(mine), TeamMember.user_id == friend_id,
    ).order_by(Team.id))
    return list(rows.all())


def names_team(text: str, team: Team) -> bool:
    if any(teams.key_of(match["tag"]) == team.tag_key for match in teams.TEAM_MENTION.finditer(text)):
        return True
    name = re.escape(team.name)
    return bool(re.search(rf'(?:\bв команд[еу]|\bin (?:the )?team)\s+[«"“]?{name}(?![\w-])', text, re.I))


def _answer(text: str, **fields) -> dict:
    return {"kind": "answer", "text": text, "replies": [], **fields}


async def offer(session, user, friend, name, words, item, now, *, shared=False, check=None, description=None):
    """Offer an explicit personal/team context for an existing friend with overlapping memberships."""
    choices = await shared_teams(session, user.id, friend.id)
    if not choices:
        return None
    team_request = teams.parse_assignment(f"Поручи задачу {words}", [], now)
    if not team_request or not team_request["title"]:
        return None
    start, end, all_day = friends.bounds(item, now.tzinfo)
    state = {
        "stage": "context", "friend_id": friend.id, "title": team_request["title"],
        "friend_start": start.isoformat(), "friend_end": end.isoformat(),
        "all_day": all_day, "shared": bool(shared), "check": check,
        "deadline": team_request["deadline"].isoformat() if team_request["deadline"] else None,
        "start": team_request["start"].isoformat() if team_request["start"] else None,
        "project": team_request["project"], "description": description,
    }
    options = [
        {"kind": "friend", "label": tr(*FRIEND_LABEL)},
        *({"kind": "team", "team_id": team.id, "team_tag": team.tag, "team_name": team.name,
           "label": tr(f"В команде @{team.tag}", f"In team @{team.tag}")} for team, _ in choices),
        {"kind": "new_team", "label": tr(*NEW_LABEL)},
    ]
    return _answer(tr(f"Как поручить задачу «{state['title']}» получателю {name}?",
                      f"How should I assign “{state['title']}” to {name}?"),
                   replies=[option["label"] for option in options], trusted_quick_replies=True, assignment_choices=options, **{CHOICE: state})


async def _source(session, user, message_id: int, index: int):
    if message_id > 2_147_483_647:
        raise LookupError
    source = await session.scalar(select(ConversationMessage).where(
        ConversationMessage.id == message_id, ConversationMessage.user_id == user.id,
        ConversationMessage.role == "assistant", ConversationMessage.hidden_at.is_(None),
    ).with_for_update())
    if not source:
        raise LookupError
    reply = source.reply or {}
    labels = reply.get("replies") or []
    trusted = reply.get("trusted_quick_replies") is True
    stale = source.created_at < datetime.now(timezone.utc) - WINDOW or await session.scalar(
        select(ConversationMessage.id).where(
            ConversationMessage.user_id == user.id, ConversationMessage.role == "user",
            ConversationMessage.id > source.id,
        ).limit(1),
    )
    if not trusted or stale or index >= len(labels) or not isinstance(labels[index], str):
        raise StaleChoice
    return labels[index]


async def quick_reply(session, user, message_id: int, index: int, *, channel="web"):
    from app.services import chat

    label = await _source(session, user, message_id, index)
    return await chat.handle_message(session, user, label, channel=channel)


async def _friend(session, user, state):
    mine, theirs = await friends.pair(session, user.id, state["friend_id"])
    friend = await session.get(User, state["friend_id"])
    if not friend or not friend.is_active or not mine or not theirs or mine.status != FriendStatus.ACCEPTED or theirs.status != FriendStatus.ACCEPTED:
        raise LookupError(tr("Друг больше недоступен", "This friend is no longer available"))
    return mine, friend


def _moment(state, key):
    return datetime.fromisoformat(state[key]) if state.get(key) else None


async def respond(session, user, text: str):
    normalized = text.casefold().strip(" .!")
    cancel = normalized in {label.casefold() for label in CANCEL_LABEL}
    new_team = normalized in {label.casefold() for label in NEW_LABEL}
    use_friend = normalized in {label.casefold() for label in FRIEND_LABEL}
    tag = TEAM_SELECTION.fullmatch(normalized)
    names = TEAM_NAMES.fullmatch(text)
    if not (cancel or new_team or use_friend or tag or names):
        return None
    state = await goal_planning.pending(session, user, key=CHOICE, within=WINDOW)
    if not state:
        return None
    if cancel:
        return _answer(tr("Поручение отменено.", "Assignment cancelled."))
    if state["stage"] == "new_team":
        if not names:
            return None
        name, project = (part.strip() for part in names.groups())
        if not name or not project:
            return None
        try:
            mine, friend = await _friend(session, user, state)
        except LookupError as error:
            return _answer(str(error))
        return await send_drafts.team_setup(session, user, friend, friends.display_name(mine, friend), name, project, state)
    if new_team:
        return _answer(tr("Напишите название команды и проекта в формате «Команда / Проект».",
                          "Enter the team and project names as “Team / Project”."),
                       replies=[tr(*CANCEL_LABEL)], trusted_quick_replies=True, **{CHOICE: {**state, "stage": "new_team"}})

    if not use_friend and not tag:
        return None
    try:
        mine, friend = await _friend(session, user, state)
    except LookupError as error:
        return _answer(str(error))
    if use_friend:
        return await send_drafts.friend_task(session, user, friend, friends.display_name(mine, friend), state["title"],
                                             _moment(state, "friend_start"), _moment(state, "friend_end"),
                                             state["all_day"], state["shared"], state["check"])
    found = next(((team, member) for team, member in await shared_teams(session, user.id, friend.id) if team.tag_key == tag[1]), None)
    if not found:
        return _answer(tr("Этот получатель больше не состоит с вами в выбранной команде.",
                          "This person is no longer in the selected team with you."), **{CHOICE: state})
    team, member = found
    project = await teams.named_project(session, team, state["project"]) if state.get("project") else None
    if state.get("project") and not project:
        return _answer(tr("В выбранной команде не найден указанный проект. Уточните команду или проект в новом запросе.",
                          "The named project was not found in the selected team. Clarify the team or project in a new request."))
    return await send_drafts.team_task(session, user, team, member, state["title"], _moment(state, "deadline"),
                                      _moment(state, "start"), project.id if project else None, state["check"], state.get("description"))
