"""Preserve private planning context for a saved assistant step."""
import json

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.models import EventMetadata

_PREFIX = "goal-step-support:v1:"
_CONTEXT_FIELDS = ("location", "origin", "destination", "transport")
_LEGACY_FILLER = {
    "Опишите результат, по которому поймёте, что шаг завершён. Выберите первое действие и проверьте, что может его заблокировать.",
    "Describe how you will know the step is complete. Pick the first action and check what could block it.",
    "Отдельное дело из вашего списка.", "A separate commitment from your list.",
    "Этот пункт списка будет закрыт.", "This commitment will be complete.",
    "Запишите проверяемый результат и необходимые материалы.", "Write down a checkable outcome and the required materials.",
    "Понятно, когда задача выполнена.", "You can tell when the goal is complete.",
    "Выполните основной объём и сохраните результат для проверки.", "Do the core work and save the result for review.",
    "Есть конкретный результат для улучшения.", "You have a concrete result to improve.",
    "Сверьте выполненное с критерием готовности и исправьте пробелы.", "Compare the result with your criterion and fix gaps.",
    "Можно оценить, достигнута ли цель.", "You can assess whether you reached your goal.",
}


def legacy_comment(text: str | None) -> str | None:
    if not text:
        return text
    lines = text.splitlines(keepends=True)
    remaining = [line for line in lines if line.strip() not in _LEGACY_FILLER]
    return text if len(remaining) == len(lines) else ("".join(remaining).strip() or None)


def _context(value: object) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    return {key: value[key].strip()[:500] for key in _CONTEXT_FIELDS
            if isinstance(value.get(key), str) and value[key].strip()}


def encode(item: dict) -> str | None:
    if "goal_step_id" not in item:
        return None
    context = _context(item.get("support_context"))
    guidance = legacy_comment(item.get("explanation"))
    if context or guidance or item.get("itinerary_detail"):
        payload = {"title": item["title"], "context": context, "guidance": guidance}
        if item.get("itinerary_detail"):
            payload["itinerary_detail"] = item["itinerary_detail"]
        return _PREFIX + json.dumps(payload, ensure_ascii=False)
    return None


def decode(notes: str | None, title: str) -> dict:
    if not notes or not notes.startswith(_PREFIX):
        return {}
    try:
        value = json.loads(notes[len(_PREFIX):])
    except ValueError:
        return {}
    # Do not keep recommendations for the old plan after the event title is changed.
    return value if isinstance(value, dict) and value.get("title") == title else {}


async def for_events(session: AsyncSession, event_ids: list[int]) -> dict[int, str]:
    if not event_ids:
        return {}
    rows = await session.execute(select(EventMetadata.event_id, EventMetadata.notes).where(
        EventMetadata.event_id.in_(event_ids),
    ))
    return {event_id: notes for event_id, notes in rows if notes}


def fields(title: str, location: str | None, context: object = None, guidance: str | None = None) -> dict:
    from app.services import step_support

    data = _context(context)
    if location:
        data["location"] = location
    support = step_support.build(title, **data)
    if support is None and guidance:
        support = {"text": guidance, "links": []}
    return {**({"support_context": data} if data else {}), **({"step_support": support} if support else {})}


def itinerary_for(saved, start, end, all_day=False):
    from app.services.travel_itinerary import render_stops

    return render_stops(saved.get("itinerary_detail"), start, end, all_day)
