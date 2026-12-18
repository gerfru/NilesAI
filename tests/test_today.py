"""Tests for the user-scoped Today overview."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest

from niles.actions.today import TodayOverview
from niles.event_store import EventStore
from niles.sources.web._today import _heading

TZ = ZoneInfo("Europe/Vienna")


@pytest.mark.parametrize("hour, greeting", [(8, "Guten Morgen"), (12, "Guten Tag"), (22, "Guten Abend"), (0, "Hallo")])
def test_local_heading(hour, greeting):
    heading = _heading(datetime(2026, 3, 29, hour, tzinfo=TZ))
    assert heading["date_label"] == "Sonntag, 29. März 2026"
    assert heading["greeting"] == greeting


async def test_calendar_separates_finished_running_and_parallel_events():
    now = datetime(2026, 10, 25, 1, 15, tzinfo=UTC)
    earlier = now - timedelta(minutes=40)
    later = now + timedelta(minutes=20)
    store = AsyncMock()
    store.sync_status_for_user.return_value = {"incomplete": False, "oldest_sync": now}
    row = {"dtstart": earlier, "next_start": later, "all_day": False, "finished": False}
    store.overlapping_for_user.return_value = [
        {**row, "all_day": True},
        row,
        {**row, "dtend": later},
        {**row, "dtstart": later},
        {**row, "dtstart": later},
        {**row, "dtend": now, "finished": True},
    ]
    async with httpx.AsyncClient() as client:
        result = await TodayOverview(store, None, client, "Europe/Vienna", "").calendar(42, now)
    assert [e.get("label") for e in result["events"]] == [None, None, "Läuft gerade", "Als Nächstes", "Als Nächstes"]
    assert len(result["past"]) == 1
    assert result["refresh_seconds"] == 1201


async def test_calendar_query_requires_owner_and_overlapping_range():
    pool = AsyncMock()
    store = EventStore(pool)
    start = datetime(2026, 3, 29, 0, tzinfo=TZ)
    end = datetime(2026, 3, 30, 0, tzinfo=TZ)

    await store.overlapping_for_user(start, end, 42, 21, 0, start)

    query, *params = pool.fetch.await_args.args
    assert "cs.user_id = $1 AND cs.enabled" in query
    assert params == [42, start, end, start.replace(tzinfo=UTC), end.replace(tzinfo=UTC), 21, 0, start]


async def test_calendar_uses_local_day_and_user_scope():
    store = AsyncMock()
    store.sync_status_for_user.return_value = {"incomplete": False, "oldest_sync": datetime(2026, 3, 29, 4, tzinfo=TZ)}
    store.overlapping_for_user.return_value = [
        {"summary": "Overnight", "dtstart": datetime(2026, 3, 28, 23, tzinfo=TZ), "all_day": False, "finished": False}
    ]
    async with httpx.AsyncClient() as client:
        overview = TodayOverview(store, None, client, "Europe/Vienna", "")
        result = await overview.calendar(42, datetime(2026, 3, 29, 12, tzinfo=TZ))

    start, end, user_id, limit, offset, instant = store.overlapping_for_user.await_args.args
    assert instant == datetime(2026, 3, 29, 12, tzinfo=TZ)
    assert user_id == 42
    assert start == datetime(2026, 3, 29, 0, tzinfo=TZ)
    assert end == datetime(2026, 3, 30, 0, tzinfo=TZ)
    assert limit == 21
    assert offset == 0
    assert end.astimezone(UTC) - start.astimezone(UTC) == timedelta(hours=23)
    assert result["events"][0]["summary"] == "Overnight"
    assert not result["stale"]


async def test_tasks_distinguish_empty_unavailable_and_truncated():
    credentials = AsyncMock()
    credentials.get_credentials.return_value = {"api_url": "https://tasks.example", "api_token": "token"}

    def handler(request):
        assert request.headers["authorization"] == "Bearer token"
        return httpx.Response(200, json=[{"title": f"Task {i}", "due_date": "2026-03-29T08:00:00Z"} for i in range(20)])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        overview = TodayOverview(AsyncMock(), credentials, client, "Europe/Vienna", "")
        result = await overview.tasks(42, datetime(2026, 3, 29, 12, tzinfo=TZ))
    assert result["state"] == "ready"
    assert result["truncated"]
    assert len(result["tasks"]) == 20
    credentials.get_credentials.assert_awaited_once_with(42, strict=True)

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(503))) as client:
        overview = TodayOverview(AsyncMock(), credentials, client, "Europe/Vienna", "")
        result = await overview.tasks(42, datetime(2026, 3, 29, 12, tzinfo=TZ))
    assert result["state"] == "error"

    credentials.get_credentials.return_value = None
    async with httpx.AsyncClient() as client:
        overview = TodayOverview(AsyncMock(), credentials, client, "Europe/Vienna", "")
        result = await overview.tasks(42, datetime(2026, 3, 29, 12, tzinfo=TZ))
    assert result["state"] == "unconfigured"


async def test_tasks_second_page_uses_absolute_time_in_repeated_hour():
    credentials = AsyncMock()
    credentials.get_credentials.return_value = {"api_url": "", "api_token": "test"}

    def handler(request):
        assert request.url.path == "/api/v1/tasks"
        assert request.url.params["page"] == "2"
        assert "due_date < 2026-10-25T23:00:00Z" in request.url.params["filter"]
        return httpx.Response(
            200,
            headers={"X-Pagination-Total-Pages": "2"},
            json=[
                {"title": "First", "due_date": "2026-10-25T00:40:00Z"},
                {"title": "Second", "due_date": "2026-10-25T01:40:00Z"},
                {"title": "Tomorrow", "due_date": "2026-10-25T23:00:00Z"},
                {"title": "Done", "due_date": "2026-10-24T23:00:00Z", "done": True},
                {"title": "Invalid", "due_date": "not-a-date"},
            ],
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        overview = TodayOverview(AsyncMock(), credentials, client, "Europe/Vienna", "https://tasks.example/api/v1")
        result = await overview.tasks(42, datetime(2026, 10, 25, 2, 15, tzinfo=TZ, fold=1), page=2)
    assert [(t["title"], t["overdue"]) for t in result["tasks"]] == [("First", True), ("Second", False)]
    assert not result["truncated"]
    assert result["invalid"]


@pytest.mark.parametrize("age, incomplete", [(27, False), (1, True)])
async def test_sync_age_and_incomplete_sources_warn_even_when_empty(age, incomplete):
    now = datetime(2026, 10, 25, 12, tzinfo=UTC)
    events = AsyncMock()
    events.sync_status_for_user.return_value = {"oldest_sync": now - timedelta(hours=age), "incomplete": incomplete}
    events.overlapping_for_user.return_value = []
    async with httpx.AsyncClient() as client:
        overview = TodayOverview(events, None, client, "Europe/Vienna", "")
        result = await overview.calendar(42, now)
    assert result["stale"]
    start, end, *_ = events.overlapping_for_user.await_args.args
    assert end.astimezone(UTC) - start.astimezone(UTC) == timedelta(hours=25)
