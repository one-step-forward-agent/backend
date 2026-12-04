"""Integration tests for anonymous and authenticated browser journeys."""
import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from app.core.auth import create_access_token
from app.core.database import session_factory
from app.models.models import User

pytestmark = pytest.mark.skipif(
    os.getenv("ANALYTICS_DISPOSABLE_DB") != "1", reason="Requires explicitly verified disposable database",
)
INGEST = "/api/journeys/visits"
ANALYTICS = "/api/admin/analytics/journeys"


@pytest.fixture
async def actors():
    async with session_factory() as session:
        users = [User(email=f"roadmap-{uuid4().hex}@example.test", is_admin=index == 0) for index in range(3)]
        session.add_all(users)
        await session.commit()
        return [(user.id, {"Authorization": f"Bearer {create_access_token(user.id)}"}) for user in users]


def snapshot(journey, entered, index, page, route, **extra):
    return {
        "journey_id": str(journey), "entered_at": entered.isoformat(), "visit_index": index,
        "page": page, "route": route, "active_ms": 1_000, **extra,
    }


def filters(day, **extra):
    return {"start_date": day.isoformat(), "end_date": day.isoformat(), "timezone": "UTC", **extra}


async def test_visit_claim_retries_and_admin_access(client, actors):
    (_, admin), (actor_id, actor), (_, other) = actors
    journey = uuid4()
    entered = datetime.now(timezone.utc) - timedelta(seconds=50)
    campaign = uuid4().hex
    start = snapshot(
        journey, entered, 0, "Start", "/", utm={"utm_campaign": campaign},
        active_ms=1_800, transition_action="landing.hero",
    )
    product = snapshot(journey, entered + timedelta(seconds=5), 1, "TodayPage", "/app",
                       expect_authenticated=True, observed_at=(entered + timedelta(seconds=7)).isoformat())
    assert (await client.post(INGEST, json=product)).status_code == 401
    assert (await client.post(INGEST, json=start)).status_code == 204
    assert (await client.post(INGEST, json=product, headers=actor)).status_code == 204
    assert (await client.post(INGEST, json={**start, "active_ms": 9_000})).status_code == 204
    assert (await client.post(INGEST, json={**start, "active_ms": 400, "transition_action": None},
                              headers=actor)).status_code == 204
    assert (await client.post(INGEST, json=product, headers=other)).status_code == 409
    assert (await client.post(INGEST, json={**start, "route": "/app/join?token=hidden"})).status_code == 422

    params = filters(entered.date(), user_id=actor_id, utm_campaign=campaign)
    assert (await client.get(ANALYTICS, params=params)).status_code == 401
    assert (await client.get(ANALYTICS, params=params, headers=actor)).status_code == 403
    reply = await client.get(ANALYTICS, params=params, headers=admin)
    assert reply.status_code == 200, reply.text
    assert reply.headers["Cache-Control"] == "no-store"
    result, = reply.json()["journeys"]
    assert result["id"] != str(journey)
    assert result["user_id"] == actor_id
    assert result["utm"] == {"utm_campaign": campaign}
    assert result["duration_ms"] == 2_800
    assert datetime.fromisoformat(result["ended_at"]) == entered + timedelta(seconds=7)
    assert [visit["page"] for visit in result["visits"]] == ["Start", "TodayPage"]
    assert result["visits"][0]["transition_action"] == "landing.hero"
    assert (await client.get("/api/admin/tables/product_journeys", headers=admin)).status_code == 404


async def test_popular_patterns_and_individual_filters(client, actors):
    (_, admin), (actor_id, actor), (_, other) = actors
    entered = datetime.now(timezone.utc) - timedelta(seconds=120)
    campaign = uuid4().hex
    for offset, headers, duration, returns in [
        (0, actor, 1_000, True), (20, actor, 3_000, True),
        (40, other, 2_000, True), (60, other, 4_000, False),
    ]:
        journey = uuid4()
        pages = [("TodayPage", "/app"), ("TasksPage", "/app/tasks")]
        if returns:
            pages.append(("TodayPage", "/app"))
        for index, (page, route) in enumerate(pages):
            posted = await client.post(INGEST, headers=headers, json=snapshot(
                journey, entered + timedelta(seconds=offset + index), index, page, route,
                utm={"utm_campaign": campaign, "utm_source": "test"},
                active_ms=duration, transition_action="link.TasksPage" if index == 0 else None,
            ))
            assert posted.status_code == 204, posted.text

    params = filters(entered.date(), utm_campaign=campaign)
    reply = await client.get(ANALYTICS, headers=admin, params={**params, "mode": "cohorts", "cohort": "utm_source"})
    assert reply.status_code == 200, reply.text
    pattern, = reply.json()["patterns"]
    assert pattern["cohort"] == "test"
    assert pattern["count"] == 3
    assert pattern["users"] == 2
    assert pattern["share"] == 0.75
    assert [visit["page"] for visit in pattern["visits"]] == ["TodayPage", "TasksPage", "TodayPage"]
    assert [visit["active_ms"] for visit in pattern["visits"]] == [2_000] * 3
    assert datetime.fromisoformat(pattern["visits"][2]["first_seen_at"]) == entered + timedelta(seconds=2)
    assert datetime.fromisoformat(pattern["visits"][2]["last_seen_at"]) == entered + timedelta(seconds=42)
    assert pattern["visits"][0]["transition_actions"] == [{"action": "link.TasksPage", "count": 3}]

    for sort, expected in [
        ("duration_asc", [6_000, 8_000, 9_000]), ("duration_desc", [9_000, 8_000, 6_000]),
        ("steps_asc", [8_000, 6_000, 9_000]), ("steps_desc", [6_000, 9_000, 8_000]),
    ]:
        reply = await client.get(ANALYTICS, headers=admin, params={**params, "limit": 3, "sort": sort})
        assert reply.status_code == 200, reply.text
        assert [item["duration_ms"] for item in reply.json()["journeys"]] == expected

    reply = await client.get(ANALYTICS, headers=admin,
                             params={**params, "mode": "cohorts", "user_id": actor_id})
    assert reply.json()["patterns"] == []


async def test_common_windows_dedupe_journeys_and_never_stitch_missing_visits(client, actors):
    (_, admin), (_, first_user), (_, second_user) = actors
    entered = datetime.now(timezone.utc) - timedelta(minutes=5)
    campaign = uuid4().hex
    start, login = ("Start", "/"), ("LoginPage", "/login")
    today, calendar, tasks = ("TodayPage", "/app"), ("CalendarPage", "/app/calendar"), ("TasksPage", "/app/tasks")
    sequences = [
        (first_user, [start, login, today, tasks, start, login, today]),
        (second_user, [start, login, today, calendar]),
        ({}, [start, None, login, today]),
        ({}, [start]),
    ]
    for offset, (headers, pages) in enumerate(sequences):
        journey = uuid4()
        for index, page in enumerate(pages):
            if page is None:
                continue
            result = await client.post(INGEST, headers=headers, json=snapshot(
                journey, entered + timedelta(seconds=offset * 20 + index), index, *page,
                utm={"utm_campaign": campaign, "utm_source": "test"},
                active_ms=1_000 + index * 100,
                transition_action="go.login" if page == start else None,
            ))
            assert result.status_code == 204, result.text
    params = filters(entered.date(), utm_campaign=campaign, mode="cohorts", cohort="utm_source")
    response = await client.get(ANALYTICS, headers=admin, params=params)
    assert response.status_code == 200, response.text
    assert response.json()["pattern_mode"] == "exact" and response.json()["patterns"] == []

    def signature(pattern):
        return tuple(visit["page"] for visit in pattern["visits"])

    response = await client.get(ANALYTICS, headers=admin, params={**params, "pattern_mode": "transition"})
    assert response.status_code == 200, response.text
    assert response.json()["pattern_mode"] == "transition"
    patterns = {signature(pattern): pattern for pattern in response.json()["patterns"]}
    assert set(patterns) == {("Start", "LoginPage"), ("LoginPage", "TodayPage")}
    entry = patterns["Start", "LoginPage"]
    assert entry["count"] == entry["linked_users"] == entry["users"] == 2
    assert entry["guest_journeys"] == 0 and entry["cohort_journeys"] == 4 and entry["share"] == 0.5
    assert entry["visits"][0]["active_ms"] == 1_000
    assert entry["visits"][0]["transition_actions"] == [{"action": "go.login", "count": 2}]
    assert patterns["LoginPage", "TodayPage"]["guest_journeys"] == 1

    response = await client.get(ANALYTICS, headers=admin, params={**params, "pattern_mode": "fragment"})
    assert response.status_code == 200, response.text
    fragment, = response.json()["patterns"]
    assert signature(fragment) == ("Start", "LoginPage", "TodayPage")
    assert fragment["count"] == 2 and fragment["guest_journeys"] == 0

    # Repetition across different journeys of one account does not make a popular path.
    solo_campaign = uuid4().hex
    for _ in range(2):
        journey = uuid4()
        for index, page in enumerate([start, login, today]):
            result = await client.post(INGEST, headers=first_user, json=snapshot(
                journey, entered + timedelta(seconds=index), index, *page,
                utm={"utm_campaign": solo_campaign},
            ))
            assert result.status_code == 204, result.text
    response = await client.get(ANALYTICS, headers=admin, params={
        **params, "pattern_mode": "transition", "utm_campaign": solo_campaign,
    })
    assert response.status_code == 200 and not response.json()["patterns"]


async def test_coverage_explains_guest_date_and_utm_separately_and_ignores_limit(client, actors):
    (_, admin), (actor_id, actor), (empty_id, _) = actors
    now = datetime.now(timezone.utc)
    entered = now - timedelta(minutes=2)
    yesterday = entered - timedelta(days=1)
    campaign = uuid4().hex
    samples = [(actor, entered), (actor, entered + timedelta(seconds=1)), (actor, yesterday), ({}, entered)]
    for headers, moment in samples:
        response = await client.post(INGEST, headers=headers, json=snapshot(
            uuid4(), moment, 0, "Start", "/", utm={"utm_campaign": campaign},
        ))
        assert response.status_code == 204, response.text

    params = filters(entered.date(), utm_campaign=campaign, limit=1)
    response = await client.get(ANALYTICS, headers=admin, params=params)
    assert response.status_code == 200, response.text
    report = response.json()
    assert len(report["journeys"]) == 1
    stats = report["coverage"]
    assert stats["matched_journeys"] == 3
    assert stats["matched_linked_journeys"] == 2 and stats["matched_guest_journeys"] == 1
    assert stats["matched_linked_users"] == 1 and stats["period_journeys"] >= 3
    assert stats["user_exists"] is None
    assert datetime.fromisoformat(stats["first_recorded_at"]) <= yesterday

    response = await client.get(ANALYTICS, headers=admin, params={
        **params, "user_id": actor_id, "utm_campaign": "no-such-campaign",
    })
    assert response.status_code == 200, response.text
    coverage = response.json()["coverage"]
    assert not response.json()["journeys"]
    assert coverage["user_exists"] is True and coverage["user_total_journeys"] == 3
    assert coverage["user_period_journeys"] == 2 and coverage["matched_journeys"] == 0
    assert coverage["period_journeys"] == stats["period_journeys"]

    response = await client.get(ANALYTICS, headers=admin, params=filters(now.date() + timedelta(days=1), user_id=actor_id))
    coverage = response.json()["coverage"]
    assert coverage["user_total_journeys"] == 3 and coverage["user_period_journeys"] == 0

    for wanted, expected in [(empty_id, True), (2_147_483_647, False)]:
        response = await client.get(ANALYTICS, headers=admin, params={**params, "user_id": wanted})
        coverage = response.json()["coverage"]
        assert coverage["user_exists"] is expected
        assert coverage["user_total_journeys"] == 0 and coverage["matched_journeys"] == 0


async def test_real_registration_cookie_claims_same_tab_landing_and_app_path(client, actors):
    (_, admin), *_ = actors
    entered = datetime.now(timezone.utc) - timedelta(minutes=1)
    journey = uuid4()
    campaign = uuid4().hex
    landing = snapshot(journey, entered, 0, "Start", "/", utm={"utm_campaign": campaign})
    assert (await client.post(INGEST, json=landing)).status_code == 204
    registration = await client.post("/auth/register", json={
        "email": f"journey-cookie-{uuid4().hex}@example.test",
        "password": "portable-test-password-91",
        "timezone": "Europe/Moscow",
    })
    assert registration.status_code == 201, registration.text
    # Same-origin browser transport reads the actual HttpOnly cookie without a bearer header.
    who = await client.get("/api/me")
    assert who.status_code == 200, who.text
    actor_id = who.json()["id"]
    app = snapshot(journey, entered + timedelta(seconds=1), 1, "TodayPage", "/app", expect_authenticated=True)
    assert (await client.post(INGEST, json=app)).status_code == 204
    # An opener-cloned tab sharing the browser's session remains a conflict if it reuses an index.
    assert (await client.post(INGEST, json={**app, "page": "TasksPage", "route": "/app/tasks"})).status_code == 409
    response = await client.get(ANALYTICS, headers=admin, params=filters(
        entered.date(), user_id=actor_id, utm_campaign=campaign,
    ))
    assert response.status_code == 200, response.text
    row, = response.json()["journeys"]
    assert row["user_id"] == actor_id and [page["page"] for page in row["visits"]] == ["Start", "TodayPage"]


async def test_all_journeys_cursor_keeps_equal_start_times_and_filters(client, actors):
    (_, admin), (actor_id, actor), (_, _) = actors
    now = datetime.now(timezone.utc) - timedelta(minutes=5)
    campaign = uuid4().hex
    for index in range(5):
        body = snapshot(uuid4(), now + timedelta(seconds=index // 2), 0, "Start", "/",
                        utm={"utm_campaign": campaign})
        response = await client.post(INGEST, headers=actor if index % 2 else {}, json=body)
        assert response.status_code == 204, response.text

    params = filters(now.date(), utm_campaign=campaign, mode="all", limit=2,
                     sort="duration_asc", user_id=actor_id)
    all_journeys = []
    cursors = []
    for expected in [2, 2, 1]:
        response = await client.get(ANALYTICS, headers=admin, params=params)
        assert response.status_code == 200, response.text
        data = response.json()
        assert len(data["journeys"]) == expected
        assert data["coverage"]["matched_journeys"] == 5
        all_journeys.extend(data["journeys"])
        if data["next_cursor"]:
            cursors.append(data["next_cursor"])
            params["cursor"] = data["next_cursor"]
    assert data["next_cursor"] is None
    assert len({journey["id"] for journey in all_journeys}) == 5
    assert [journey["started_at"] for journey in all_journeys] == sorted(
        (journey["started_at"] for journey in all_journeys), reverse=True,
    )
    assert {journey["user_id"] for journey in all_journeys} == {actor_id, None}
    mismatch = await client.get(ANALYTICS, headers=admin, params={
        **params, "cursor": cursors[0], "utm_campaign": uuid4().hex,
    })
    assert mismatch.status_code == 422


async def test_similar_paths_aggregate_disjoint_routes_and_show_deviation(client, actors):
    (_, admin), (_, first_user), (_, second_user) = actors
    now = datetime.now(timezone.utc) - timedelta(minutes=5)
    campaign = uuid4().hex
    start, login = ("Start", "/"), ("LoginPage", "/login")
    calendar, today = ("CalendarPage", "/app/calendar"), ("TodayPage", "/app")
    task, account = ("TasksPage", "/app/tasks"), ("AccountPage", "/app/account")
    anchor = [start, login, calendar, today]
    routes = [
        (first_user, anchor), ({}, anchor),
        (second_user, [start, login, calendar, task]),
        ({}, [start, login, account, calendar, today]),
        ({}, [account, task]),
    ]
    for offset, (headers, route) in enumerate(routes):
        journey = uuid4()
        for index, page in enumerate(route):
            stamp = now + timedelta(seconds=offset * 20 + index)
            response = await client.post(INGEST, headers=headers, json=snapshot(
                journey, stamp, index, *page, utm={"utm_campaign": campaign},
                active_ms=(offset + 1) * 1_000,
                transition_action="go.calendar" if page == login else None,
            ))
            assert response.status_code == 204, response.text

    response = await client.get(ANALYTICS, headers=admin, params=filters(
        now.date(), mode="cohorts", pattern_mode="similar", utm_campaign=campaign,
    ))
    assert response.status_code == 200, response.text
    group, = response.json()["patterns"]
    assert group["count"] == 4 and group["cohort_journeys"] == 5
    assert group["mean_deviation"] == pytest.approx(0.1125)
    assert group["max_deviation"] == 0.25
    assert group["deviations"] == [
        {"deviation": 0.0, "count": 2}, {"deviation": 0.2, "count": 1},
        {"deviation": 0.25, "count": 1},
    ]
    steps = group["visits"]
    assert [step["page"] for step in steps] == [page for page, _ in anchor]
    assert [step["support"] for step in steps] == [4, 4, 4, 3]
    assert steps[0]["active_ms"] == 2_500
    assert steps[1]["transition_actions"] == [{"action": "go.calendar", "count": 3}]


async def test_landing_actions_stay_on_their_visit_across_retries_claims_and_repeated_edges(client, actors):
    (_, admin), (actor_id, actor), _ = actors
    now = datetime.now(timezone.utc) - timedelta(minutes=3)
    campaign = uuid4().hex
    click, shown, cta = ("landing.demo", "landing.demo.response", "landing.demo.register")
    login = ("LoginPage", "/login")

    async def put(row, headers=None, **extra):
        response = await client.post(INGEST, headers=headers or {}, json={**row, **extra})
        assert response.status_code == 204, response.text

    for offset, owner in ((0, actor), (30, {})):
        journey = uuid4()
        start = snapshot(journey, now + timedelta(seconds=offset), 0, "Start", "/", utm={"utm_campaign": campaign})
        await put(start, start_actions={click: 2, shown: 1})
        await put(start, start_actions={click: 2, shown: 1})
        await put(start, start_actions={click: 1, cta: 1}, transition_action=cta)
        for index, (page, route) in enumerate([login, ("Start", "/"), login], start=1):
            values = {"start_actions": {click: 3}} if index == 2 else {}
            await put(snapshot(journey, now + timedelta(seconds=offset + index), index, page, route), owner, **values)

    params = filters(now.date(), utm_campaign=campaign)
    personal = await client.get(ANALYTICS, headers=admin, params={**params, "user_id": actor_id})
    path, = personal.json()["journeys"]
    def counts(visit):
        return {row["action"]: row["count"] for row in visit["start_actions"]}

    assert counts(path["visits"][0]) == {click: 2, shown: 1, cta: 1}
    assert counts(path["visits"][2]) == {click: 3}
    assert all(not counts(path["visits"][i]) for i in (1, 3))
    for mode in ("exact", "similar", "transition", "fragment"):
        response = await client.get(ANALYTICS, headers=admin, params={**params, "mode": "cohorts", "pattern_mode": mode})
        pattern = next(p for p in response.json()["patterns"] if p["visits"][0]["page"] == "Start")
        assert pattern["linked_users"] == pattern["guest_journeys"] == 1
        visits = pattern["visits"]
        assert counts(visits[0]) == {click: 10 if mode == "transition" else 4, shown: 2, cta: 2}
        if len(visits) > 2:
            assert counts(visits[2]) == {click: 6}
        assert visits[0]["transition_actions"] == [{"action": cta, "count": 2}]


async def test_single_start_reports_without_a_navigation_and_bounds_action_payloads(client, actors):
    (_, admin), *_ = actors
    now = datetime.now(timezone.utc) - timedelta(minutes=1)
    campaign = uuid4().hex
    start = snapshot(uuid4(), now, 0, "Start", "/", utm={"utm_campaign": campaign})
    for invalid in ({"landing.bad key": 1}, {"landing.demo": -1}, {"landing.demo": True},
                    {"landing.demo": 1_000_001}, {f"landing.{i}": 1 for i in range(257)}):
        assert (await client.post(INGEST, json={**start, "start_actions": invalid})).status_code == 422
    assert (await client.post(INGEST, json={**start, "page": "LoginPage", "start_actions": {"landing.demo": 1}})).status_code == 422
    for count in (1, 2):
        response = await client.post(INGEST, json={**start, "journey_id": str(uuid4()), "start_actions": {"landing.demo": count}})
        assert response.status_code == 204
    for mode in ("exact", "similar"):
        result = await client.get(ANALYTICS, headers=admin, params=filters(now.date(), utm_campaign=campaign, mode="cohorts", pattern_mode=mode))
        pattern, = result.json()["patterns"]
        visit, = pattern["visits"]
        assert visit["start_actions"] == [{"action": "landing.demo", "count": 3}]
        assert visit["transition_actions"] == []
