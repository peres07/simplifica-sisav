"""Durable, per-user delivery state for changelog release notifications.

The repository is intentionally small and dialect-agnostic. The default
deployment uses SQLite, where the ``(version, telegram_id)`` unique key
provides durable deduplication across restarts. A short-lived lease
(``locked_until``) plus a conditional claim makes overlapping scheduler
ticks or multiple bot processes safe in practice: only the process that
wins the ``UPDATE`` sends the message.
"""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import and_, case, func, insert, literal, or_, select, update
from sqlalchemy.exc import IntegrityError

from .models import NotificationOptOut, ReleaseNotification, ReleaseState, User
from .repository import Database

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ReleaseDelivery:
    """A single pending delivery row selected for a send attempt."""

    id: int
    telegram_id: int
    attempts: int


def _available_status_filter(now: datetime):
    """Rows that may be claimed: pending/failed, or an expired send lease."""
    return or_(
        ReleaseNotification.status.in_(("pending", "failed")),
        and_(
            ReleaseNotification.status == "sending",
            or_(
                ReleaseNotification.locked_until.is_(None),
                ReleaseNotification.locked_until < now,
            ),
        ),
    )


class ReleaseRepository:
    """Persistence operations for versioned changelog notifications."""

    def __init__(self, db: Database) -> None:
        self._session_factory = db.session_factory

    async def seed_release(self, version: str) -> bool:
        """Create release state and recipient rows exactly once per version.

        Returns ``True`` when this call created the release. The snapshot of
        registered users is taken at seed time, so users who register later do
        not receive an already-completed release.
        """
        async with self._session_factory() as session:
            if await session.get(ReleaseState, version) is not None:
                return False

            recipients = (
                select(literal(version), User.telegram_id)
                .where(User.is_active.is_(True), NotificationOptOut.allows(User.telegram_id, "changelog"))
                .order_by(User.telegram_id)
            )
            try:
                session.add(ReleaseState(version=version))
                await session.flush()
                await session.execute(
                    insert(ReleaseNotification).from_select(
                        ("version", "telegram_id"), recipients
                    )
                )
                await session.commit()
            except IntegrityError:
                await session.rollback()
                if await session.get(ReleaseState, version) is None:
                    raise
                logger.info("Release %s was already seeded by another process", version)
                return False

            return True

    async def get_state(self, version: str) -> Optional[ReleaseState]:
        async with self._session_factory() as session:
            return await session.get(ReleaseState, version)

    async def get_eligible_telegram_ids(
        self, telegram_ids: list[int]
    ) -> set[int]:
        """Return active recipients who still accept changelogs.

        Delivery rows are snapshotted at seed time; this check prevents a
        retry from targeting a user who opted out or removed their account.
        """
        if not telegram_ids:
            return set()
        async with self._session_factory() as session:
            result = await session.execute(
                select(User.telegram_id).where(
                    User.telegram_id.in_(telegram_ids),
                    User.is_active == True,  # noqa: E712
                    NotificationOptOut.allows(User.telegram_id, "changelog"),
                )
            )
            return set(result.scalars().all())

    async def list_pending_after(
        self,
        version: str,
        after_id: int,
        max_attempts: int,
        now: datetime,
        limit: int,
    ) -> list[ReleaseDelivery]:
        """Return pending rows with ``id > after_id`` in ascending order.

        The cursor keeps a single service run from retrying the same failed
        row immediately; retries happen on the next scheduler tick.
        """
        async with self._session_factory() as session:
            result = await session.execute(
                select(
                    ReleaseNotification.id,
                    ReleaseNotification.telegram_id,
                    ReleaseNotification.attempts,
                )
                .where(
                    ReleaseNotification.version == version,
                    ReleaseNotification.id > after_id,
                    ReleaseNotification.attempts < max_attempts,
                    _available_status_filter(now),
                )
                .order_by(ReleaseNotification.id)
                .limit(limit)
            )
            return [
                ReleaseDelivery(
                    id=row.id,
                    telegram_id=row.telegram_id,
                    attempts=row.attempts,
                )
                for row in result.all()
            ]

    async def claim(
        self,
        version: str,
        telegram_id: int,
        max_attempts: int,
        now: datetime,
        lock_ttl_seconds: int,
    ) -> Optional[int]:
        """Atomically claim one delivery.

        Returns the attempt number this claim owns, or ``None`` if another
        worker won. The attempt number is the token callers must present to
        :meth:`mark_sent` / :meth:`mark_failed`; a stale worker that lost its
        lease cannot overwrite a successor's result.
        """
        registered = (
            select(User.telegram_id)
            .where(
                User.telegram_id == ReleaseNotification.telegram_id,
                User.is_active == True,  # noqa: E712
                NotificationOptOut.allows(User.telegram_id, "changelog"),
            )
            .correlate(ReleaseNotification)
            .exists()
        )
        async with self._session_factory() as session:
            result = await session.execute(
                update(ReleaseNotification)
                .where(
                    ReleaseNotification.version == version,
                    ReleaseNotification.telegram_id == telegram_id,
                    ReleaseNotification.attempts < max_attempts,
                    _available_status_filter(now),
                    # Re-check preferences and registration inside the claim.
                    registered,
                )
                .values(
                    status="sending",
                    attempts=ReleaseNotification.attempts + 1,
                    locked_until=now + timedelta(seconds=lock_ttl_seconds),
                    updated_at=now,
                    last_error=None,
                )
                .execution_options(synchronize_session=False)
            )
            if result.rowcount != 1:
                await session.rollback()
                return None

            attempt = await session.scalar(
                select(ReleaseNotification.attempts).where(
                    ReleaseNotification.version == version,
                    ReleaseNotification.telegram_id == telegram_id,
                )
            )
            await session.commit()
            return attempt

    async def mark_sent(
        self,
        version: str,
        telegram_id: int,
        attempt: int,
        now: datetime,
    ) -> bool:
        """Mark a claim sent only if it is still the same attempt.

        ``attempt`` is the value written by :meth:`claim`. If the lease
        expired and another worker claimed the row, attempts has advanced and
        this stale result is ignored.
        """
        async with self._session_factory() as session:
            result = await session.execute(
                update(ReleaseNotification)
                .where(
                    ReleaseNotification.version == version,
                    ReleaseNotification.telegram_id == telegram_id,
                    ReleaseNotification.status == "sending",
                    ReleaseNotification.attempts == attempt,
                )
                .values(
                    status="sent",
                    sent_at=now,
                    locked_until=None,
                    updated_at=now,
                    last_error=None,
                )
                .execution_options(synchronize_session=False)
            )
            await session.commit()
            return result.rowcount == 1

    async def mark_failed(
        self,
        version: str,
        telegram_id: int,
        attempt: int,
        error: str,
        max_attempts: int,
        now: datetime,
    ) -> bool:
        """Release the claim and schedule a retry, or mark terminal failure."""
        async with self._session_factory() as session:
            result = await session.execute(
                update(ReleaseNotification)
                .where(
                    ReleaseNotification.version == version,
                    ReleaseNotification.telegram_id == telegram_id,
                    ReleaseNotification.status == "sending",
                    ReleaseNotification.attempts == attempt,
                )
                .values(
                    status=case(
                        (
                            ReleaseNotification.attempts >= max_attempts,
                            "failed",
                        ),
                        else_="pending",
                    ),
                    last_error=error[:1000],
                    locked_until=None,
                    updated_at=now,
                )
                .execution_options(synchronize_session=False)
            )
            await session.commit()
            return result.rowcount == 1

    async def mark_cancelled(
        self, version: str, telegram_id: int, now: datetime
    ) -> bool:
        """Cancel a delivery for a recipient who is no longer eligible."""
        async with self._session_factory() as session:
            result = await session.execute(
                update(ReleaseNotification)
                .where(
                    ReleaseNotification.version == version,
                    ReleaseNotification.telegram_id == telegram_id,
                    _available_status_filter(now),
                )
                .values(
                    status="cancelled",
                    last_error="user removed, inactive or opted out",
                    locked_until=None,
                    updated_at=now,
                )
                .execution_options(synchronize_session=False)
            )
            await session.commit()
            return result.rowcount == 1

    async def has_unfinished(
        self, version: str, max_attempts: int, now: datetime
    ) -> bool:
        """Whether any row can still be retried or is in a live lease.

        An expired ``sending`` row whose final attempt was used is terminal;
        counting it as unfinished would keep the release incomplete forever.
        """
        async with self._session_factory() as session:
            count = await session.scalar(
                select(func.count())
                .select_from(ReleaseNotification)
                .where(
                    ReleaseNotification.version == version,
                    or_(
                        and_(
                            ReleaseNotification.status == "pending",
                            ReleaseNotification.attempts < max_attempts,
                        ),
                        and_(
                            ReleaseNotification.status == "sending",
                            or_(
                                ReleaseNotification.attempts < max_attempts,
                                ReleaseNotification.locked_until >= now,
                            ),
                        ),
                        and_(
                            ReleaseNotification.status == "failed",
                            ReleaseNotification.attempts < max_attempts,
                        ),
                    ),
                )
            )
            return bool(count)

    async def mark_completed(self, version: str, now: datetime) -> bool:
        async with self._session_factory() as session:
            result = await session.execute(
                update(ReleaseState)
                .where(
                    ReleaseState.version == version,
                    ReleaseState.completed_at.is_(None),
                )
                .values(completed_at=now)
                .execution_options(synchronize_session=False)
            )
            await session.commit()
            return result.rowcount == 1
