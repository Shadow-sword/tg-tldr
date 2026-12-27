"""Scheduled task management using APScheduler."""

import asyncio
import logging
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from .collector import MessageCollector
from .config import Config
from .summarizer import Summarizer

logger = logging.getLogger(__name__)


class SummaryScheduler:
    """Schedules daily summary generation and delivery."""

    def __init__(
        self,
        config: Config,
        summarizer: Summarizer,
        collector: MessageCollector,
    ):
        self.config = config
        self.summarizer = summarizer
        self.collector = collector
        self.scheduler = AsyncIOScheduler()
        self._summary_lock = asyncio.Lock()

    def start(self) -> None:
        """Start the scheduler with configured schedule."""
        schedule_time = self.config.summary.schedule
        hour, minute = map(int, schedule_time.split(":"))

        trigger = CronTrigger(
            hour=hour,
            minute=minute,
            timezone=self.config.summary.timezone,
        )

        self.scheduler.add_job(
            self._run_daily_summary,
            trigger=trigger,
            id="daily_summary",
            replace_existing=True,
        )

        self.scheduler.start()
        logger.info(
            f"Scheduler started, daily summary at {schedule_time} ({self.config.summary.timezone})"
        )

    def stop(self) -> None:
        """Stop the scheduler."""
        self.scheduler.shutdown(wait=False)
        logger.info("Scheduler stopped")

    async def _run_daily_summary(self) -> None:
        """Run the daily summary job for all groups."""
        timezone = ZoneInfo(self.config.summary.timezone)
        yesterday = datetime.now(timezone).date() - timedelta(days=1)
        logger.info(f"Running daily summary for {yesterday}")

        await self._run_summaries(yesterday, reuse_existing=True)

    async def run_startup_catchup(self) -> None:
        """Deliver yesterday's summary after a post-schedule startup."""
        timezone = ZoneInfo(self.config.summary.timezone)
        now = datetime.now(timezone)
        hour, minute = map(int, self.config.summary.schedule.split(":"))
        scheduled_at = now.replace(hour=hour, minute=minute, second=0, microsecond=0)

        if now < scheduled_at:
            return

        yesterday = now.date() - timedelta(days=1)
        logger.info(f"Checking missed daily summary for {yesterday}")
        await self._run_summaries(yesterday, reuse_existing=True)

    async def _run_summaries(self, target_date: date, *, reuse_existing: bool) -> str:
        """Generate and deliver summaries, reusing undelivered content when requested."""
        output: list[str] = []
        failed = False
        async with self._summary_lock:
            for group in self.config.groups:
                try:
                    stored = None
                    if reuse_existing:
                        stored = await self.summarizer.db.get_summary(group.id, target_date)
                        if stored is not None and stored.sent_at is not None:
                            logger.info(f"Summary for {group.name} on {target_date} already sent")
                            continue

                    summary = (
                        stored.summary
                        if stored is not None
                        else await self.summarizer.summarize_group(group, target_date)
                    )

                    if not summary:
                        output.append(f"No messages for {group.name} on {target_date}")
                        continue

                    target = self.config.get_summary_target(group)
                    if target:
                        header = f"📋 【{group.name}】{target_date} 群聊总结\n\n"
                        await self.collector.send_message(target, header + summary)
                        await self.summarizer.db.mark_summary_sent(group.id, target_date)
                        message = f"Sent summary for {group.name} to {target}"
                    elif not reuse_existing:
                        message = f"Summary for {group.name}:\n{summary}"
                    else:
                        continue
                    logger.info(message)
                except Exception as e:
                    message = f"Failed to summarize {group.name}: {e}"
                    logger.exception(message)
                    failed = True
                output.append(message)

        report = "\n".join(output)
        if failed and not reuse_existing:
            raise RuntimeError(report)
        return report

    async def run_manual_summary(self, target_date: date | None = None) -> str:
        """Manually trigger summary generation."""
        if target_date is None:
            target_date = date.today() - timedelta(days=1)

        logger.info(f"Manual summary triggered for {target_date}")
        return await self._run_summaries(target_date, reuse_existing=False)
