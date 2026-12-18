"""Integration tests for CalendarAction (PostgreSQL)."""

from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio

from niles.actions.calendar import CalendarAction
from niles.event_store import EventStore, EventWriteError

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]


async def test_today_orders_before_paging_and_marks_parallel_starts(
    db_conn, pool_in_tx, seed_calendar_source, seed_user
):
    store = EventStore(pool_in_tx)
    day = datetime(2026, 3, 29, tzinfo=timezone.utc)
    now = day + timedelta(hours=12)
    await db_conn.execute(
        """
        INSERT INTO events (summary, dtstart, dtend, all_day, source_id)
        SELECT 'Past', $1::timestamptz - interval '1 hour', $1, false, $2::int FROM generate_series(1, 22)
        UNION ALL SELECT 'Parallel', $1 + interval '1 hour', $1 + interval '2 hours', false, $2
            FROM generate_series(1, 2)
        UNION ALL SELECT 'Later', $1 + interval '3 hours', NULL, false, $2
        """,
        now,
        seed_calendar_source,
    )
    rows = await store.overlapping_for_user(day, day + timedelta(days=1), seed_user, 3, 1, now)
    assert [(r["summary"], r["finished"]) for r in rows] == [("Parallel", False), ("Later", False), ("Past", True)]
    assert all(r["next_start"] == now + timedelta(hours=1) for r in rows)


class TestCalendarWrites:
    async def test_series_rollback_and_empty_window(self, db_conn, pool_in_tx, seed_calendar_source):
        store = EventStore(pool_in_tx)
        master = {"caldav_uid": "a%_b", "rrule": "FREQ=DAILY"}
        occurrence = {
            "caldav_uid": "a%_b@20260101",
            "caldav_url": "/event.ics",
            "summary": "Original",
            "dtstart": datetime(2026, 1, 1, tzinfo=timezone.utc),
            "dtend": None,
            "all_day": True,
            "description": "",
            "location": "",
        }
        await store.save_occurrences(master, [occurrence], seed_calendar_source)
        await store.upsert_event(dict(occurrence, caldav_uid="axyb@20260101"), seed_calendar_source)
        invalid = dict(occurrence, caldav_uid="a%_b@20260102", summary=None)
        with pytest.raises(EventWriteError):
            await store.save_occurrences(master, [dict(occurrence, summary="Changed"), invalid], seed_calendar_source)
        query = "SELECT caldav_uid, summary FROM events WHERE source_id = $1"
        assert dict(await db_conn.fetch(query, seed_calendar_source)) == {
            "a%_b@20260101": "Original",
            "axyb@20260101": "Original",
        }
        await store.save_occurrences(master, [], seed_calendar_source)
        assert dict(await db_conn.fetch(query, seed_calendar_source)) == {"axyb@20260101": "Original"}


class TestFindEvent:
    async def test_find_by_keyword(self, pool_in_tx, seed_events, seed_user):
        action = CalendarAction(EventStore(pool_in_tx), timezone="Europe/Vienna")
        results = await action.find_by_query(query="Meeting", user_id=seed_user)
        assert len(results) >= 1
        assert any("Meeting" in e["summary"] for e in results)

    async def test_find_by_date_range(self, pool_in_tx, seed_events, seed_user):
        now = datetime.now(timezone.utc)
        action = CalendarAction(EventStore(pool_in_tx), timezone="Europe/Vienna")
        results = await action.find_by_query(
            date_from=now.isoformat(),
            date_to=(now + timedelta(days=2)).isoformat(),
            user_id=seed_user,
        )
        assert len(results) >= 1

    async def test_find_no_match(self, pool_in_tx, seed_events, seed_user):
        action = CalendarAction(EventStore(pool_in_tx), timezone="Europe/Vienna")
        results = await action.find_by_query(query="Nonexistent Event XYZ", user_id=seed_user)
        assert results == []

    async def test_result_has_expected_keys(self, pool_in_tx, seed_events, seed_user):
        action = CalendarAction(EventStore(pool_in_tx), timezone="Europe/Vienna")
        results = await action.find_by_query(query="Meeting", user_id=seed_user)
        assert len(results) >= 1
        event = results[0]
        assert "summary" in event
        assert "start" in event
        assert "all_day" in event

    async def test_relative_date_heute(self, pool_in_tx, seed_events, seed_user):
        action = CalendarAction(EventStore(pool_in_tx), timezone="Europe/Vienna")
        results = await action.find_by_query(date_from="heute", user_id=seed_user)
        assert isinstance(results, list)

    async def test_relative_date_morgen(self, pool_in_tx, seed_events, seed_user):
        action = CalendarAction(EventStore(pool_in_tx), timezone="Europe/Vienna")
        results = await action.find_by_query(
            date_from="morgen",
            date_to="morgen",
            user_id=seed_user,
        )
        assert len(results) >= 1
        assert any("Dentist" in e["summary"] for e in results)


class TestCrossUserIsolation:
    """Verify that user B cannot see user A's calendar events."""

    @pytest_asyncio.fixture(loop_scope="session")
    async def second_user(self, db_conn):
        """Insert a second test user."""
        return await db_conn.fetchval(
            """
            INSERT INTO users (email, display_name, auth_method, is_admin)
            VALUES ('other@example.com', 'Other User', 'password', false)
            RETURNING id
            """,
        )

    async def test_source_scope_and_scheduler(self, pool_in_tx, seed_user, second_user):
        store = EventStore(pool_in_tx)
        args = ("Shared", "https://example.org/calendar", "caldav", True, "name", "opaque")
        source = await store.add_source(*args, seed_user)
        assert source and "auth_password" not in source
        assert await store.add_source(*args, seed_user) is None
        for other in (second_user, None):
            assert not await store.get_sources(other, 10, 0)
            assert await store.get_writable_source(other) is None
            assert await store.source_for_sync(source["id"], other) is None
            assert not await store.remove_source(source["id"], other)
        second = await store.add_source(*args, second_user)
        assert {source["id"], second["id"]} <= {row["id"] for row in await store.enabled_sources()}
        assert (await store.get_writable_source(seed_user))["id"] == source["id"]
        assert await store.remove_source(source["id"], seed_user)
        assert await store.source_for_sync(second["id"], second_user)

    async def test_other_user_sees_no_events(self, pool_in_tx, seed_events, seed_user, second_user):
        """User B should not see user A's events."""
        action = CalendarAction(EventStore(pool_in_tx), timezone="Europe/Vienna")

        # User A sees their events
        results_a = await action.find_by_query(query="Meeting", user_id=seed_user)
        assert len(results_a) >= 1

        # User B sees nothing
        results_b = await action.find_by_query(query="Meeting", user_id=second_user)
        assert results_b == []

    async def test_other_user_date_range_isolated(self, pool_in_tx, seed_events, seed_user, second_user):
        """User B should not see user A's events even with a wide date range."""
        now = datetime.now(timezone.utc)
        action = CalendarAction(EventStore(pool_in_tx), timezone="Europe/Vienna")

        results_b = await action.find_by_query(
            date_from=(now - timedelta(days=1)).isoformat(),
            date_to=(now + timedelta(days=7)).isoformat(),
            user_id=second_user,
        )
        assert results_b == []
