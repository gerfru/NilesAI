# SPDX-License-Identifier: AGPL-3.0-only
"""Exclusive ownership of Notion sync and embedding work."""

import asyncio
import logging
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ..config import Settings
from ..notion_store import NotionStore
from ..settings_store import SettingsStore

from ..sync.notion import NotionSync
from ..sync.notion_embeddings import NotionEmbeddingPipeline

if TYPE_CHECKING:
    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    from ..agent.core import NilesAgent

logger = logging.getLogger(__name__)


class NotionJobs:
    """One active pipeline per process, shared by startup, scheduler and web."""

    def __init__(self, sync: NotionSync, pipeline: NotionEmbeddingPipeline, clients: AsyncExitStack):
        self._sync = sync
        self._pipeline = pipeline
        self._clients = clients
        self._task: asyncio.Task[None] | None = None
        self._closed = False

    def start(self, *, reembed: bool = False) -> bool:
        # Reserve the slot before yielding to another trigger.
        if self._closed or (self._task and not self._task.done()):
            return False
        self._task = asyncio.create_task(self._run(reembed))
        self._task.add_done_callback(self._completed)
        return True

    async def scheduled(self) -> None:
        if not self.start():
            logger.info("Notion sync skipped (busy or stopped)")

    async def _run(self, reembed: bool) -> None:
        if reembed:
            await self._pipeline.force_reembed()
        else:
            await self._sync.sync_all()
        await self._pipeline.embed_pending()

    @staticmethod
    def _completed(task: asyncio.Task[None]) -> None:
        if not task.cancelled() and (error := task.exception()):
            logger.error("Notion background job failed", exc_info=error)

    async def close(self) -> None:
        self._closed = True
        if self._task and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        await self._clients.aclose()


@dataclass
class NotionSetupAction:
    """Serialize changes to the active integration, including cleanup retries."""

    settings: Settings
    settings_store: SettingsStore
    store: NotionStore
    agent: "NilesAgent"
    scheduler: "AsyncIOScheduler"
    jobs: NotionJobs | None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def stop_and_clear(self) -> None:
        self.settings.feature_notion = False
        self.settings.notion_token = ""
        self.agent.set_notion_retriever(None)
        if self.scheduler.get_job("notion_sync"):
            self.scheduler.remove_job("notion_sync")
        if self.jobs:
            await self.jobs.close()
            self.jobs = None
        await self.store.clear_all()
