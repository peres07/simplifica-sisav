"""Versioned, opt-in changelog broadcast to registered Telegram users.

The release text lives in the project-root ``release.py`` module (single
source of truth). This service only handles delivery: it snapshots eligible
users once per version, deduplicates sends in SQLite via
``(version, telegram_id)``, and retries failed attempts on later scheduler
ticks. Nothing is sent unless ``CHANGELOG_NOTIFY_VERSION`` exactly matches the
current ``release.VERSION``, so a value left in production cannot broadcast a
future release automatically.
"""

import asyncio
import logging
from datetime import datetime
from typing import Protocol

from database.release_repository import ReleaseRepository
from release import CHANGELOG, VERSION
from services.notification import MAX_MSG_LEN

logger = logging.getLogger(__name__)

RELEASE_JOB_NAME = "changelog_release_notifications"

MAX_VERSION_LENGTH = 32


class ChangelogNotifier(Protocol):
    async def send_plain_message(self, chat_id: int, text: str) -> bool: ...


class ChangelogService:
    """Send one changelog release per version, with durable retries."""

    def __init__(
        self,
        repository: ReleaseRepository,
        notifier: ChangelogNotifier,
        *,
        notify_version: str,
        version: str = VERSION,
        text: str = CHANGELOG,
        max_attempts: int = 5,
        send_delay_seconds: float = 0.05,
        batch_size: int = 100,
        lock_ttl_seconds: int = 600,
    ) -> None:
        self.repository = repository
        self.notifier = notifier
        self.notify_version = (notify_version or "").strip()
        self.version = (version or "").strip()
        self.text = (text or "").strip()
        self.max_attempts = max(1, max_attempts)
        self.send_delay_seconds = max(0.0, send_delay_seconds)
        self.batch_size = max(1, batch_size)
        self.lock_ttl_seconds = max(1, lock_ttl_seconds)
        self._lock = asyncio.Lock()

    def activation_status(self) -> tuple[bool, str]:
        """Return ``(is_active_for_current_release, current_version)``."""
        if not self.notify_version:
            return False, ""
        return self.notify_version == self.version, self.version

    async def run_once(self) -> dict[str, object]:
        """Run one delivery pass.

        Returns counters for logging/tests. Overlapping local ticks return
        immediately; cross-process overlap is handled by the repository's
        conditional claim.
        """
        if not self.notify_version:
            logger.debug(
                "Changelog notifications disabled "
                "(CHANGELOG_NOTIFY_VERSION is blank)"
            )
            return self._stats(version="", skipped=True)

        if self._lock.locked():
            logger.info("Changelog delivery already running; skipping overlap")
            return self._stats(version="", skipped=True)

        async with self._lock:
            return await self._run_locked()

    async def _run_locked(self) -> dict[str, object]:
        version = self.version
        text = self.text
        if not version:
            logger.warning("Changelog release skipped: release.py VERSION is empty")
            return self._stats(version=version)
        if len(version) > MAX_VERSION_LENGTH:
            logger.error(
                "Changelog release skipped: VERSION is longer than %d characters",
                MAX_VERSION_LENGTH,
            )
            return self._stats(version=version)
        if self.notify_version != version:
            logger.info(
                "Changelog notifications not active: CHANGELOG_NOTIFY_VERSION=%r "
                "does not match current VERSION=%r",
                self.notify_version,
                version,
            )
            return self._stats(version=version, skipped=True)
        if not text or len(text) > MAX_MSG_LEN:
            logger.warning(
                "Changelog release skipped: CHANGELOG must fit in one Telegram message"
            )
            return self._stats(version=version)

        stats = self._stats(version=version)
        stats["seeded"] = await self.repository.seed_release(version)
        if stats["seeded"]:
            logger.info("Seeded changelog release %s for registered users", version)

        state = await self.repository.get_state(version)
        if state is not None and state.completed_at is not None:
            logger.debug("Changelog release %s already completed", version)
            stats["already_completed"] = True
            return stats

        cursor = 0
        while True:
            deliveries = await self.repository.list_pending_after(
                version=version,
                after_id=cursor,
                max_attempts=self.max_attempts,
                now=datetime.utcnow(),
                limit=self.batch_size,
            )
            if not deliveries:
                break

            eligible = await self.repository.get_eligible_telegram_ids(
                [delivery.telegram_id for delivery in deliveries]
            )
            for delivery in deliveries:
                if delivery.telegram_id not in eligible:
                    cancelled = await self.repository.mark_cancelled(
                        version, delivery.telegram_id, datetime.utcnow()
                    )
                    if cancelled:
                        stats["cancelled"] += 1
                        logger.info(
                            "Skipping changelog %s for removed user %s",
                            version,
                            delivery.telegram_id,
                        )
                    continue

                now = datetime.utcnow()
                attempt = await self.repository.claim(
                    version=version,
                    telegram_id=delivery.telegram_id,
                    max_attempts=self.max_attempts,
                    now=now,
                    lock_ttl_seconds=self.lock_ttl_seconds,
                )
                if attempt is None:
                    # Another process owns this row, or it just became
                    # terminal. It will be revisited on a later tick.
                    continue

                stats["processed"] += 1
                try:
                    sent = await self.notifier.send_plain_message(
                        delivery.telegram_id, text
                    )
                    if not sent:
                        raise RuntimeError("notification service reported failure")
                except Exception as exc:
                    marked = await self.repository.mark_failed(
                        version=version,
                        telegram_id=delivery.telegram_id,
                        attempt=attempt,
                        error=str(exc),
                        max_attempts=self.max_attempts,
                        now=datetime.utcnow(),
                    )
                    stats["failed" if marked else "stale"] += 1
                    logger.warning(
                        "Changelog %s failed for user %s (attempt %d/%d): %s",
                        version,
                        delivery.telegram_id,
                        attempt,
                        self.max_attempts,
                        exc,
                    )
                else:
                    marked = await self.repository.mark_sent(
                        version=version,
                        telegram_id=delivery.telegram_id,
                        attempt=attempt,
                        now=datetime.utcnow(),
                    )
                    stats["sent" if marked else "stale"] += 1
                    if not marked:
                        logger.warning(
                            "Changelog %s result for user %s was superseded",
                            version,
                            delivery.telegram_id,
                        )

                if self.send_delay_seconds:
                    await asyncio.sleep(self.send_delay_seconds)

            cursor = deliveries[-1].id
            if len(deliveries) < self.batch_size:
                break

        unfinished = await self.repository.has_unfinished(
            version, self.max_attempts, datetime.utcnow()
        )
        if not unfinished:
            completed = await self.repository.mark_completed(
                version, datetime.utcnow()
            )
            stats["completed"] = completed
            logger.info(
                "Changelog release %s completed: %d sent, %d failed",
                version,
                stats["sent"],
                stats["failed"],
            )

        return stats

    @staticmethod
    def _stats(
        *,
        version: str,
        skipped: bool = False,
        failed: int = 0,
    ) -> dict[str, object]:
        return {
            "version": version,
            "skipped": skipped,
            "seeded": False,
            "processed": 0,
            "sent": 0,
            "failed": failed,
            "cancelled": 0,
            "stale": 0,
            "completed": False,
            "already_completed": False,
        }
