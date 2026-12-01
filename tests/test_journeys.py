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
