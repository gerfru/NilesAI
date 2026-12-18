# SPDX-License-Identifier: AGPL-3.0-only
"""Read-only, user-scoped data for the Today workspace."""

import logging
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

import httpx

from ..event_store import EventStore
from ..today_store import TodayDataError, TodayStore
from ..vikunja_store import VikunjaCredentialStore

logger = logging.getLogger(__name__)

_LIMIT = 20


class TodayOverview:
    def __init__(
        self,
        events: EventStore,
        credentials: VikunjaCredentialStore | None,
        client: httpx.AsyncClient,
        timezone: str,
        default_api_url: str,
    ) -> None:
        self.store = TodayStore(events, credentials)
        self.client = client
        self.tz = ZoneInfo(timezone)
        self.default_api_url = default_api_url

    def _day(self, now: datetime) -> tuple[datetime, datetime]:
        start = datetime.combine(now.astimezone(self.tz).date(), time.min, tzinfo=self.tz)
        return start, start + timedelta(days=1)

    async def calendar(self, user_id: int, now: datetime, page: int = 1) -> dict:
        start, end = self._day(now)
        try:
            status, rows = await self.store.calendar(user_id, start, end, _LIMIT + 1, (page - 1) * _LIMIT, now)
            if status is None:
                return {"state": "unconfigured", "events": []}
        except TodayDataError:
            logger.warning("Could not load calendar overview")
            return {"state": "error", "events": []}

        synced = status["oldest_sync"]
        # The scheduled sync is daily; allow for the 25-hour autumn day.
        stale = status["incomplete"] or not synced or now.astimezone(UTC) - synced.astimezone(UTC) > timedelta(hours=26)
        events = []
        past = []
        instant = now.astimezone(UTC)
        changes = [end.astimezone(UTC)]
        for row in rows[:_LIMIT]:
            event = dict(row)
            event["local_start"] = event["dtstart"].astimezone(self.tz)
            if event["finished"]:
                past.append(event)
                continue
            if not event["all_day"]:
                begins = event["dtstart"].astimezone(UTC)
                if begins > instant:
                    changes.append(begins)
                    if not stale and begins == event["next_start"].astimezone(UTC):
                        event["label"] = "Als Nächstes"
                elif event.get("dtend") and event["dtend"].astimezone(UTC) > instant:
                    event["label"] = "Läuft gerade"
                    changes.append(event["dtend"].astimezone(UTC))
            events.append(event)
        return {
            "state": "ready",
            "events": events,
            "past": past,
            "refresh_seconds": int((min(changes) - instant).total_seconds()) + 1,
            "truncated": len(rows) > _LIMIT,
            "stale": stale,
            "synced": synced.astimezone(self.tz) if synced else None,
        }

    async def tasks(self, user_id: int, now: datetime, page: int = 1) -> dict:
        try:
            credentials = await self.store.task_credentials(user_id)
        except TodayDataError:
            logger.warning("Could not load task credentials")
            return {"state": "error", "tasks": []}
        if not credentials or not credentials["api_token"]:
            return {"state": "unconfigured", "tasks": []}
        api_url = credentials["api_url"] or self.default_api_url
        if not api_url:
            return {"state": "unconfigured", "tasks": []}
        _, end = self._day(now)
        cutoff = end.astimezone(UTC).isoformat().replace("+00:00", "Z")
        instant = now.astimezone(UTC)
        try:
            response = await self.client.get(
                f"{api_url.rstrip('/')}/tasks",
                headers={"Authorization": f"Bearer {credentials['api_token']}"},
                params={
                    "filter": f"done = false && due_date < {cutoff}",
                    "filter_timezone": "UTC",
                    "filter_include_nulls": "false",
                    "sort_by": ["due_date", "id"],
                    "order_by": ["asc", "asc"],
                    "per_page": _LIMIT,
                    "page": page,
                },
                timeout=10,
            )
            response.raise_for_status()
            raw = response.json()
            if not isinstance(raw, list):
                raise ValueError("Unexpected task response")
            pages = response.headers.get("X-Pagination-Total-Pages")
            truncated = page < int(pages) if pages is not None else len(raw) >= _LIMIT
            result = []
            invalid = False
            for item in raw[:_LIMIT]:
                due = item.get("due_date")
                if item.get("done") or not due or due == "0001-01-01T00:00:00Z":
                    continue
                try:
                    date = datetime.fromisoformat(due)
                    if date.tzinfo is None:
                        raise ValueError("Task date has no timezone")
                    local_due = date.astimezone(self.tz)
                    utc_due = date.astimezone(UTC)
                except TypeError, ValueError, OverflowError:
                    invalid = True
                    continue
                if local_due.date() < end.date():
                    result.append({"title": item["title"], "due": local_due, "overdue": utc_due < instant})
        except httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError, TypeError, AttributeError:
            logger.warning("Could not load task overview")
            return {"state": "error", "tasks": []}
        return {"state": "ready", "tasks": result, "truncated": truncated, "invalid": invalid}
