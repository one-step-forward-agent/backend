from collections import Counter, defaultdict
from collections.abc import Callable
from datetime import datetime
from itertools import groupby

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.journey_schemas import (
    ActionCount, CohortKey, Journey, JourneyAnalytics, JourneyPattern,
    JourneySort, PatternVisit, Visit, VisitSnapshot,
)
from app.models.models import ProductJourney, ProductJourneyVisit

MAX_PATTERN_VISITS = 50_000
MAX_PATTERNS = 100


class JourneyConflict(Exception):
    pass


class JourneyRangeTooLarge(Exception):
    pass


async def record_visit(session: AsyncSession, snapshot: VisitSnapshot, user_id: int | None) -> None:
    # Serialize claims and visit writes for the same capability, including its initial insert.
    await session.execute(insert(ProductJourney).values(
        id=snapshot.journey_id, started_at=snapshot.entered_at, user_id=user_id, utm=snapshot.utm,
    ).on_conflict_do_nothing())
    journey = await session.get(ProductJourney, snapshot.journey_id, with_for_update=True)
    assert journey is not None
    if journey.user_id is not None and journey.user_id != user_id:
        if user_id is not None:
            raise JourneyConflict
        return
    if journey.user_id is None:
        journey.user_id = user_id

    current = await session.get(ProductJourneyVisit, (snapshot.journey_id, snapshot.visit_index))
    if current is None:
        session.add(ProductJourneyVisit(**snapshot.model_dump(exclude={"utm", "expect_authenticated"})))
    else:
        if (current.page, current.route, current.entered_at) != (snapshot.page, snapshot.route, snapshot.entered_at):
            raise JourneyConflict
        current.active_ms = max(current.active_ms, snapshot.active_ms)
        current.observed_at = max(current.observed_at, snapshot.observed_at)
        # A late heartbeat may omit the action recorded by the navigation request.
        if current.transition_action is None:
            current.transition_action = snapshot.transition_action

    journey.started_at = min(journey.started_at, snapshot.entered_at)
    if not journey.utm and snapshot.utm:
        journey.utm = snapshot.utm
    await session.commit()


def _to_visit(visit, next_visit) -> Visit:
    consecutive = next_visit is not None and visit.visit_index + 1 == next_visit.visit_index
    return Visit(
        visit_index=visit.visit_index, page=visit.page, route=visit.route,
        entered_at=visit.entered_at, active_ms=visit.active_ms,
        transition_action=visit.transition_action if consecutive else None,
    )


def _sort_journeys(journeys: list[Journey], sort: JourneySort) -> None:
    if sort.startswith("duration"):
        journeys.sort(key=lambda journey: journey.duration_ms, reverse=sort.endswith("desc"))
    elif sort.startswith("steps"):
        journeys.sort(key=lambda journey: len(journey.visits), reverse=sort.endswith("desc"))


def _popular_patterns(rows, cohort: CohortKey, limit: int) -> JourneyAnalytics:
    totals = Counter()
    groups = defaultdict(list)
    for _, batch in groupby(rows, key=lambda row: row.id):
        items = list(batch)
        first = items[0]
        key = None if cohort == "all" else first.utm.get(cohort)
        totals[key] += 1
        visits = [row.ProductJourneyVisit for row in items]
        if len(visits) < 2 or any(visit.visit_index != index for index, visit in enumerate(visits)):
            continue
        signature = tuple((visit.page, visit.route) for visit in visits)
        groups[key, signature].append((first.user_id or first.id, first.started_at, visits))

    ranked = []
    for (key, signature), occurrences in groups.items():
        users = len({item[0] for item in occurrences})
        if users >= 2:
            ranked.append((key, signature, occurrences, users))
    ranked.sort(key=lambda item: (-len(item[2]), -item[3], item[0] or "", item[1]))

    patterns = []
    shown = Counter()
    for key, signature, occurrences, users in ranked:
        if shown[key] >= limit:
            continue
        if len(patterns) == MAX_PATTERNS:
            return JourneyAnalytics(patterns=patterns, patterns_truncated=True)
        shown[key] += 1
        timestamps = [item[1] for item in occurrences]
        visits = []
        for index, (page, route) in enumerate(signature):
            steps = [item[2][index] for item in occurrences]
            actions = Counter()
            if index + 1 < len(signature):
                actions.update(step.transition_action for step in steps if step.transition_action)
            visits.append(PatternVisit(
                page=page, route=route, active_ms=round(sum(step.active_ms for step in steps) / len(steps)),
                first_seen_at=min(step.entered_at for step in steps),
                last_seen_at=max(step.entered_at for step in steps),
                transition_actions=[
                    ActionCount(action=action, count=count)
                    for action, count in sorted(actions.items(), key=lambda item: (-item[1], item[0]))
                ],
            ))
        patterns.append(JourneyPattern(
            cohort=key, count=len(occurrences), users=users, share=len(occurrences) / totals[key],
            first_seen_at=min(timestamps), last_seen_at=max(timestamps), visits=visits,
        ))
    return JourneyAnalytics(patterns=patterns)


async def read_journeys(
    session: AsyncSession,
    lower: datetime,
    upper: datetime,
    user_id: int | None,
    utm: dict[str, str],
    sort: JourneySort,
    limit: int,
    cohort: CohortKey | None,
    display_id: Callable[[str], str],
) -> JourneyAnalytics:
    matching = select(ProductJourney).where(
        ProductJourney.started_at >= lower, ProductJourney.started_at < upper,
    ).order_by(ProductJourney.started_at.desc(), ProductJourney.id)
    if user_id is not None:
        matching = matching.where(ProductJourney.user_id == user_id)
    if utm:
        matching = matching.where(ProductJourney.utm.contains(utm))
    if cohort is None:
        matching = matching.limit(limit)
    selected = matching.cte("selected_journeys")
    query = select(selected, ProductJourneyVisit).join(
        ProductJourneyVisit, ProductJourneyVisit.journey_id == selected.c.id,
    ).order_by(selected.c.started_at.desc(), selected.c.id, ProductJourneyVisit.visit_index)
    if cohort is not None:
        query = query.limit(MAX_PATTERN_VISITS + 1)
    await session.execute(select(func.set_config("statement_timeout", "15000", True)))
    rows = (await session.execute(query)).all()
    if cohort is not None:
        if len(rows) > MAX_PATTERN_VISITS:
            raise JourneyRangeTooLarge
        return _popular_patterns(rows, cohort, limit)

    journeys = []
    for journey_id, batch in groupby(rows, key=lambda row: row.id):
        items = list(batch)
        first = items[0]
        visits = [row.ProductJourneyVisit for row in items]
        journeys.append(Journey(
            id=display_id(str(journey_id)), user_id=first.user_id, started_at=first.started_at,
            ended_at=max(visit.observed_at for visit in visits),
            duration_ms=sum(visit.active_ms for visit in visits), utm=first.utm,
            visits=[_to_visit(visit, visits[index + 1] if index + 1 < len(visits) else None)
                    for index, visit in enumerate(visits)],
        ))
    _sort_journeys(journeys, sort)
    return JourneyAnalytics(journeys=journeys)
