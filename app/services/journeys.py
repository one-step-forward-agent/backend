import base64
import hashlib
import json
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from itertools import groupby
from uuid import UUID

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import and_, distinct, func, or_, select, true
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.journey_schemas import (
    MAX_START_ACTIONS, ActionCount, CohortKey, Journey, JourneyAnalytics, JourneyCoverage, JourneyPattern,
    JourneySort, PatternDeviation, PatternMode, PatternVisit, Visit, VisitSnapshot,
)
from app.models.models import ProductJourney, ProductJourneyVisit, User
from app.services.journey_similarity import Signature, SignatureSupport, align, similar_groups

MAX_PATTERN_VISITS = 50_000
MAX_PATTERNS = 100
_CURSOR_CIPHER = Fernet(base64.urlsafe_b64encode(
    hashlib.sha256(f"deyla-journey-cursor-v1:{settings.secret_key}".encode()).digest(),
))


class JourneyActionsLimit(Exception):
    pass


class JourneyConflict(Exception):
    pass


class JourneyRangeTooLarge(Exception):
    pass


class JourneyCursorInvalid(Exception):
    pass


def _cursor_scope(lower: datetime, upper: datetime, utm: dict[str, str]) -> str:
    scope = json.dumps([lower.isoformat(), upper.isoformat(), utm], sort_keys=True)
    return hashlib.sha256(scope.encode()).hexdigest()


def _encode_cursor(started_at: datetime, journey_id: UUID, scope: str) -> str:
    value = json.dumps([started_at.isoformat(), journey_id.hex, scope]).encode()
    return _CURSOR_CIPHER.encrypt(value).decode()


def _decode_cursor(cursor: str, scope: str) -> tuple[datetime, UUID]:
    try:
        started, journey, saved_scope = json.loads(_CURSOR_CIPHER.decrypt(cursor.encode()))
        if saved_scope != scope:
            raise ValueError
        return datetime.fromisoformat(started), UUID(hex=journey)
    except (InvalidToken, ValueError, TypeError):
        raise JourneyCursorInvalid from None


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
        if snapshot.start_actions:
            # Counts are cumulative within this visit. A retried or delayed snapshot cannot add clicks twice.
            merged = dict(current.start_actions)
            for code, count in snapshot.start_actions.items():
                merged[code] = max(merged.get(code, 0), count)
            if len(merged) > MAX_START_ACTIONS:
                raise JourneyActionsLimit
            current.start_actions = merged
        current.active_ms = max(current.active_ms, snapshot.active_ms)
        current.observed_at = max(current.observed_at, snapshot.observed_at)
        # A late heartbeat may omit the action recorded by the navigation request.
        if current.transition_action is None:
            current.transition_action = snapshot.transition_action

    journey.started_at = min(journey.started_at, snapshot.entered_at)
    if not journey.utm and snapshot.utm:
        journey.utm = snapshot.utm
    await session.commit()


def _action_counts(counts: dict[str, int]) -> list[ActionCount]:
    return [ActionCount(action=code, count=count)
            for code, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))]


def _to_visit(visit, next_visit) -> Visit:
    consecutive = next_visit is not None and visit.visit_index + 1 == next_visit.visit_index
    return Visit(
        visit_index=visit.visit_index, page=visit.page, route=visit.route,
        entered_at=visit.entered_at, active_ms=visit.active_ms,
        transition_action=visit.transition_action if consecutive else None,
        start_actions=_action_counts(visit.start_actions),
    )


def _sort_journeys(journeys: list[Journey], sort: JourneySort) -> None:
    if sort.startswith("duration"):
        journeys.sort(key=lambda journey: journey.duration_ms, reverse=sort.endswith("desc"))
    elif sort.startswith("steps"):
        journeys.sort(key=lambda journey: len(journey.visits), reverse=sort.endswith("desc"))


def _windows(visits: list[ProductJourneyVisit], mode: PatternMode):
    if mode in ("exact", "similar"):
        if (len(visits) >= 2 or (len(visits) == 1 and visits[0].page == "Start")) and all(
            visit.visit_index == index for index, visit in enumerate(visits)
        ):
            yield visits
        return
    size = 2 if mode == "transition" else 3
    for start in range(len(visits) - size + 1):
        window = visits[start:start + size]
        if window[-1].visit_index - window[0].visit_index == size - 1:
            yield window


@dataclass
class _Observation:
    user_id: int | None
    visits: list[ProductJourneyVisit]
    repeated_actions: dict[int, Counter[str]] = field(default_factory=dict)


type Observations = list[_Observation]


@dataclass(frozen=True)
class _Candidate:
    cohort: str | None
    signature: Signature
    variants: dict[Signature, float]
    support: SignatureSupport


def _support(observations: Observations) -> SignatureSupport:
    return SignatureSupport(
        journeys=len(observations),
        accounts=frozenset(o.user_id for o in observations if o.user_id is not None),
        guests=sum(o.user_id is None for o in observations),
    )


def _ranked_patterns(groups, mode: PatternMode) -> list[_Candidate]:
    supported = {cohort: {signature: _support(observations) for signature, observations in cohort_groups.items()}
                 for cohort, cohort_groups in groups.items()}
    ranked = []
    if mode == "similar":
        for cohort, clusters in similar_groups(supported).items():
            for cluster in clusters:
                observations = [item for member in cluster.deviations for item in groups[cohort][member]]
                ranked.append(_Candidate(cohort, cluster.representative, cluster.deviations, _support(observations)))
    else:
        for cohort, variants in supported.items():
            for signature, support in variants.items():
                if len(support.accounts) + support.guests >= 2:
                    ranked.append(_Candidate(cohort, signature, {signature: 0.0}, support))
    ranked.sort(key=lambda item: (-item.support.journeys, -(len(item.support.accounts) + item.support.guests),
                                  item.cohort or "", item.signature))
    return ranked


def _pattern_view(candidate: _Candidate, groups: dict[Signature, Observations], total: int, mode: PatternMode) -> JourneyPattern:
    positions: list[list[ProductJourneyVisit]] = [[] for _ in candidate.signature]
    actions: list[Counter[str]] = [Counter() for _ in candidate.signature]
    start_actions: list[Counter[str]] = [Counter() for _ in candidate.signature]
    deviations: Counter[float] = Counter()
    starts = []
    for signature, deviation in candidate.variants.items():
        observations = groups[signature]
        deviations[deviation] += len(observations)
        alignment = align(candidate.signature, signature)
        for observation in observations:
            observed = observation.visits
            starts.append(observed[0].entered_at)
            for position, index in enumerate(alignment):
                if index is None:
                    continue
                visit = observed[index]
                positions[position].append(visit)
                start_actions[position].update(visit.start_actions)
                start_actions[position].update(observation.repeated_actions.get(index, {}))
                if (position + 1 < len(alignment) and alignment[position + 1] == index + 1
                        and visit.transition_action):
                    actions[position][visit.transition_action] += 1
    visits = [
        PatternVisit(
            page=page, route=route, support=len(steps),
            active_ms=round(sum(step.active_ms for step in steps) / len(steps)),
            first_seen_at=min(step.entered_at for step in steps), last_seen_at=max(step.entered_at for step in steps),
            transition_actions=_action_counts(actions[position]),
            start_actions=_action_counts(start_actions[position]),
        )
        for position, ((page, route), steps) in enumerate(zip(candidate.signature, positions))
    ]
    linked_users = len(candidate.support.accounts)
    count = candidate.support.journeys
    variation = {}
    if mode == "similar":
        variation = {
            "mean_deviation": sum(deviation * frequency for deviation, frequency in deviations.items()) / count,
            "max_deviation": max(deviations),
            "deviations": [PatternDeviation(deviation=deviation, count=frequency)
                           for deviation, frequency in sorted(deviations.items())],
        }
    return JourneyPattern(
        cohort=candidate.cohort, count=count, users=linked_users + candidate.support.guests,
        linked_users=linked_users, guest_journeys=candidate.support.guests, cohort_journeys=total, share=count / total,
        first_seen_at=min(starts), last_seen_at=max(starts), visits=visits, **variation,
    )


def _popular_patterns(rows, cohort: CohortKey, limit: int, mode: PatternMode):
    totals = Counter()
    groups = defaultdict(lambda: defaultdict(list))
    for _, batch in groupby(rows, key=lambda row: row.id):
        items = list(batch)
        first = items[0]
        key = None if cohort == "all" else first.utm.get(cohort)
        totals[key] += 1
        visits = [row.ProductJourneyVisit for row in items]
        seen: dict[Signature, _Observation] = {}
        for window in _windows(visits, mode):
            signature = tuple((visit.page, visit.route) for visit in window)
            if signature in seen:
                # A repeated fragment still has one supporting journey, but its later Start visits contributed more clicks.
                for index, visit in enumerate(window):
                    if visit.start_actions:
                        seen[signature].repeated_actions.setdefault(index, Counter()).update(visit.start_actions)
                continue
            observation = _Observation(first.user_id, window)
            seen[signature] = observation
            groups[key][signature].append(observation)

    patterns = []
    shown = Counter()
    for candidate in _ranked_patterns(groups, mode):
        key = candidate.cohort
        if shown[key] >= limit:
            continue
        if len(patterns) == MAX_PATTERNS:
            return patterns, True
        shown[key] += 1
        patterns.append(_pattern_view(candidate, groups[key], totals[key], mode))
    return patterns, False


async def _coverage(session: AsyncSession, period, matching, user_id: int | None) -> JourneyCoverage:
    linked = ProductJourney.user_id.is_not(None)
    guest = ProductJourney.user_id.is_(None)
    matches = and_(true(), *matching)
    journey_count = func.count()
    users = func.count(distinct(ProductJourney.user_id))
    first_recorded = select(func.min(ProductJourney.started_at)).correlate(None).scalar_subquery()
    columns = [
        first_recorded.label("first_recorded_at"),
        journey_count.label("period_journeys"),
        journey_count.filter(linked).label("period_linked_journeys"),
        journey_count.filter(guest).label("period_guest_journeys"),
        users.label("period_linked_users"),
        journey_count.filter(matches).label("matched_journeys"),
        journey_count.filter(matches, linked).label("matched_linked_journeys"),
        journey_count.filter(matches, guest).label("matched_guest_journeys"),
        users.filter(matches).label("matched_linked_users"),
    ]
    if user_id is not None:
        belongs_to_user = ProductJourney.user_id == user_id
        columns.extend((
            select(User.id).where(User.id == user_id).exists().label("user_exists"),
            select(journey_count).select_from(ProductJourney).where(belongs_to_user)
            .correlate(None).scalar_subquery().label("user_total_journeys"),
            journey_count.filter(belongs_to_user).label("user_period_journeys"),
        ))
    row = (await session.execute(select(*columns).select_from(ProductJourney).where(*period))).mappings().one()
    return JourneyCoverage(**row)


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
    pattern_mode: PatternMode = "exact",
    *,
    list_all: bool = False,
    cursor: str | None = None,
) -> JourneyAnalytics:
    if cursor and not list_all:
        raise JourneyCursorInvalid
    if list_all:
        user_id, sort = None, "recent"
    cursor_scope = _cursor_scope(lower, upper, utm) if list_all else ""
    boundary = _decode_cursor(cursor, cursor_scope) if cursor else None
    period = ProductJourney.started_at >= lower, ProductJourney.started_at < upper
    filters = []
    if user_id is not None:
        filters.append(ProductJourney.user_id == user_id)
    if utm:
        filters.append(ProductJourney.utm.contains(utm))
    await session.execute(select(func.set_config("statement_timeout", "15000", True)))
    coverage = await _coverage(session, period, filters, user_id)
    matching = select(ProductJourney).where(*period, *filters).order_by(
        ProductJourney.started_at.desc(), ProductJourney.id,
    )
    if boundary:
        started, journey_id = boundary
        matching = matching.where(or_(
            ProductJourney.started_at < started,
            and_(ProductJourney.started_at == started, ProductJourney.id > journey_id),
        ))
    if cohort is None:
        matching = matching.limit(limit + int(list_all))
    selected = matching.cte("selected_journeys")
    query = select(selected, ProductJourneyVisit).join(
        ProductJourneyVisit, ProductJourneyVisit.journey_id == selected.c.id,
    ).order_by(selected.c.started_at.desc(), selected.c.id, ProductJourneyVisit.visit_index)
    if cohort is not None:
        query = query.limit(MAX_PATTERN_VISITS + 1)
    rows = (await session.execute(query)).all()
    if cohort is not None:
        if len(rows) > MAX_PATTERN_VISITS:
            raise JourneyRangeTooLarge
        patterns, truncated = _popular_patterns(rows, cohort, limit, pattern_mode)
        return JourneyAnalytics(coverage=coverage, pattern_mode=pattern_mode, patterns=patterns, patterns_truncated=truncated)

    journeys = []
    next_cursor = None
    previous = None
    for journey_id, batch in groupby(rows, key=lambda row: row.id):
        if len(journeys) == limit and list_all:
            next_cursor = _encode_cursor(*previous, cursor_scope)
            break
        items = list(batch)
        first = items[0]
        previous = first.started_at, journey_id
        visits = [row.ProductJourneyVisit for row in items]
        journeys.append(Journey(
            id=display_id(str(journey_id)), user_id=first.user_id, started_at=first.started_at,
            ended_at=max(visit.observed_at for visit in visits),
            duration_ms=sum(visit.active_ms for visit in visits), utm=first.utm,
            visits=[_to_visit(visit, visits[index + 1] if index + 1 < len(visits) else None)
                    for index, visit in enumerate(visits)],
        ))
    _sort_journeys(journeys, sort)
    return JourneyAnalytics(coverage=coverage, pattern_mode=pattern_mode, journeys=journeys, next_cursor=next_cursor)
