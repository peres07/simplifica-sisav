"""Scheduler wiring for changelog release notifications."""

import logging

from telegram.ext import Application, ContextTypes

from services.changelog_service import ChangelogService, RELEASE_JOB_NAME

logger = logging.getLogger(__name__)

# Fixed operational cadence; the public configuration surface is only the
# exact-version activation gate.
RELEASE_CHECK_INTERVAL_SECONDS = 300


class ChangelogScheduler:
    """Runs changelog delivery when explicitly enabled for this version."""

    def __init__(
        self,
        service: ChangelogService,
        interval_seconds: int = RELEASE_CHECK_INTERVAL_SECONDS,
    ) -> None:
        self.service = service
        self.interval_seconds = max(30, interval_seconds)

    def start(self, application: Application) -> None:
        if not self.service.notify_version:
            logger.info(
                "Changelog notifications disabled "
                "(CHANGELOG_NOTIFY_VERSION is blank)"
            )
            return

        active, current_version = self.service.activation_status()
        if not active:
            logger.info(
                "Changelog notifications not scheduled: "
                "CHANGELOG_NOTIFY_VERSION=%r does not match release.VERSION=%r",
                self.service.notify_version,
                current_version,
            )
            return

        job_queue = application.job_queue
        if job_queue is None:
            logger.error(
                "JobQueue is not available — changelog notifications disabled"
            )
            return

        job_queue.run_repeating(
            self._tick,
            interval=self.interval_seconds,
            first=15,
            name=RELEASE_JOB_NAME,
            job_kwargs={"max_instances": 1, "coalesce": True},
        )
        logger.info(
            "Changelog notifications enabled; first check in 15s, then every %ds",
            self.interval_seconds,
        )

    async def _tick(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        try:
            stats = await self.service.run_once()
            logger.info(
                "Changelog tick: version=%s sent=%s failed=%s "
                "cancelled=%s stale=%s completed=%s",
                stats["version"],
                stats["sent"],
                stats["failed"],
                stats["cancelled"],
                stats["stale"],
                stats["completed"],
            )
        except Exception:
            logger.exception("Unexpected changelog scheduler error")
