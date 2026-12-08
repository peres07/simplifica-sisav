import asyncio
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import delete, func, select, update

from database.models import ReleaseNotification, ReleaseState, User
from database.release_repository import ReleaseRepository
from database.repository import Database
from services.changelog_service import ChangelogService


class FakeNotifier:
    """Records sends without touching Telegram."""

    def __init__(self, failing: set[int] | None = None) -> None:
        self.failing = set(failing or set())
        self.calls: list[int] = []

    async def send_plain_message(self, chat_id: int, text: str) -> bool:
        self.calls.append(chat_id)
        return chat_id not in self.failing


class ChangelogServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(
            f"sqlite+aiosqlite:///{Path(self._tmp.name) / 'bot.db'}"
        )
        await self.db.init()
        for telegram_id in (1, 2, 3):
            await self.db.save_user(telegram_id, f"ra{telegram_id}", "encrypted")
        self.repository = ReleaseRepository(self.db)

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self._tmp.cleanup()

    def service(
        self,
        notifier: FakeNotifier,
        *,
        notify_version: str | None = None,
        version: str = "v0.2.0",
        max_attempts: int = 3,
        text: str = "Novidades v0.2.0",
    ) -> ChangelogService:
        return ChangelogService(
            self.repository,
            notifier,
            notify_version=notify_version if notify_version is not None else version,
            version=version,
            text=text,
            max_attempts=max_attempts,
            send_delay_seconds=0,
            batch_size=100,
        )

    async def test_blank_activation_version_does_not_seed_or_send(self) -> None:
        notifier = FakeNotifier()
        stats = await self.service(notifier, notify_version="").run_once()

        self.assertTrue(stats["skipped"])
        self.assertEqual(notifier.calls, [])
        async with self.db.session_factory() as session:
            states = await session.scalar(
                select(func.count()).select_from(ReleaseState)
            )
            deliveries = await session.scalar(
                select(func.count()).select_from(ReleaseNotification)
            )
        self.assertEqual(states, 0)
        self.assertEqual(deliveries, 0)

    async def test_mismatched_activation_version_does_not_send(self) -> None:
        notifier = FakeNotifier()
        service = self.service(
            notifier, notify_version="v0.1.0", version="v0.2.0"
        )

        stats = await service.run_once()

        self.assertTrue(stats["skipped"])
        self.assertEqual(notifier.calls, [])
        self.assertEqual(service.notify_version, "v0.1.0")
        self.assertEqual(service.activation_status(), (False, "v0.2.0"))

    async def test_matching_activation_version_is_reported(self) -> None:
        service = self.service(FakeNotifier(), version="v0.2.0")
        self.assertEqual(service.activation_status(), (True, "v0.2.0"))

    async def test_changelog_respects_preferences_at_seed_and_before_delivery(self) -> None:
        await self.db.set_notification(1, "changelog", False)
        await self.repository.seed_release("v0.2.0")
        await self.db.set_notification(2, "changelog", False)
        notifier = FakeNotifier()
        result = await self.service(notifier).run_once()

        self.assertEqual(notifier.calls, [3])
        self.assertTrue(result["completed"])
        self.assertEqual(result["cancelled"], 1)

    async def test_release_sent_once_and_deduped_across_runs(self) -> None:
        notifier = FakeNotifier()
        service = self.service(notifier)

        first = await service.run_once()
        self.assertEqual(notifier.calls, [1, 2, 3])
        self.assertEqual(first["sent"], 3)
        self.assertFalse(first["already_completed"])
        self.assertTrue(first["completed"])

        second = await service.run_once()
        self.assertEqual(notifier.calls, [1, 2, 3])
        self.assertEqual(second["sent"], 0)
        self.assertTrue(second["already_completed"])

    async def test_failed_delivery_retries_on_later_run(self) -> None:
        notifier = FakeNotifier(failing={2})
        service = self.service(notifier)

        first = await service.run_once()
        self.assertEqual(notifier.calls, [1, 2, 3])
        self.assertEqual(first["sent"], 2)
        self.assertEqual(first["failed"], 1)
        self.assertFalse(first["completed"])
        self.assertEqual(await self._row(2), ("pending", 1))

        notifier.failing.clear()
        second = await service.run_once()
        self.assertEqual(notifier.calls, [1, 2, 3, 2])
        self.assertEqual(second["sent"], 1)
        self.assertEqual(await self._row(2), ("sent", 2))

        third = await service.run_once()
        self.assertEqual(notifier.calls, [1, 2, 3, 2])
        self.assertTrue(third["already_completed"])

    async def test_removed_user_is_not_targeted_on_retry(self) -> None:
        notifier = FakeNotifier(failing={2})
        service = self.service(notifier)

        await service.run_once()
        self.assertTrue(await self.db.delete_user(2))

        notifier.failing.clear()
        stats = await service.run_once()

        # Users 1 and 3 were already sent in the first pass; user 2's row was
        # removed with the account, so the retry sends nothing.
        self.assertEqual(notifier.calls, [1, 2, 3])
        self.assertIsNone(await self._row(2))
        self.assertEqual(stats["sent"], 0)
        self.assertTrue(stats["completed"])

    async def test_claim_requires_registered_user(self) -> None:
        self.assertTrue(await self.repository.seed_release("v0.2.0"))
        # Simulate a row selected just before the user was removed. The
        # conditional claim must not send to an unregistered Telegram ID even
        # if a delivery row somehow survived.
        async with self.db.session_factory() as session:
            await session.execute(delete(User).where(User.telegram_id == 1))
            await session.commit()

        attempt = await self.repository.claim(
            "v0.2.0", 1, 3, datetime.utcnow(), 600
        )

        self.assertIsNone(attempt)
        self.assertEqual(await self._row(1), ("pending", 0))

    async def test_new_version_sends_again(self) -> None:
        notifier = FakeNotifier()
        await self.service(notifier, version="v0.2.0").run_once()
        await self.service(notifier, version="v0.3.0").run_once()

        self.assertEqual(notifier.calls, [1, 2, 3, 1, 2, 3])

    async def test_restart_keeps_dedup_state(self) -> None:
        notifier = FakeNotifier()
        await self.service(notifier).run_once()

        # A fresh service instance points at the same SQLite file.
        restarted = self.service(notifier)
        stats = await restarted.run_once()

        self.assertEqual(notifier.calls, [1, 2, 3])
        self.assertTrue(stats["already_completed"])

    async def test_overlapping_ticks_send_only_once(self) -> None:
        notifier = FakeNotifier()
        service = self.service(notifier)

        results = await asyncio.gather(service.run_once(), service.run_once())

        self.assertEqual(notifier.calls, [1, 2, 3])
        self.assertEqual(sum(int(r["sent"]) for r in results), 3)
        self.assertTrue(any(r["skipped"] for r in results))

    async def test_expired_final_lease_does_not_block_completion(self) -> None:
        notifier = FakeNotifier()
        self.assertTrue(await self.repository.seed_release("v0.2.0"))
        async with self.db.session_factory() as session:
            await session.execute(
                update(ReleaseNotification)
                .where(ReleaseNotification.telegram_id == 1)
                .values(
                    status="sending",
                    attempts=3,
                    locked_until=datetime.utcnow() - timedelta(seconds=1),
                )
            )
            await session.commit()

        stats = await self.service(notifier, max_attempts=3).run_once()

        # Only user 1 used its final attempt and has an expired lease; users
        # 2 and 3 are still pending and must be sent normally.
        self.assertEqual(notifier.calls, [2, 3])
        self.assertEqual(stats["sent"], 2)
        self.assertTrue(stats["completed"])
        self.assertEqual(await self._row(1), ("sending", 3))

    async def test_stale_result_cannot_overwrite_successor_lease(self) -> None:
        self.assertTrue(await self.repository.seed_release("v0.2.0"))
        pending = await self.repository.list_pending_after(
            "v0.2.0", 0, 3, datetime.utcnow(), 10
        )
        self.assertTrue(any(d.telegram_id == 1 for d in pending))
        attempt = await self.repository.claim(
            "v0.2.0", 1, 3, datetime.utcnow(), 600
        )
        self.assertEqual(attempt, 1)

        # A stale attempt (previous lease) must not mark the successor sent.
        self.assertFalse(
            await self.repository.mark_sent(
                "v0.2.0", 1, attempt=0, now=datetime.utcnow()
            )
        )
        self.assertEqual(await self._row(1), ("sending", 1))

        self.assertTrue(
            await self.repository.mark_sent(
                "v0.2.0", 1, attempt=attempt, now=datetime.utcnow()
            )
        )
        self.assertEqual(await self._row(1), ("sent", 1))

    async def test_concurrent_seeds_take_one_recipient_snapshot(self) -> None:
        seeds = await asyncio.gather(
            self.repository.seed_release("v0.2.0"),
            self.repository.seed_release("v0.2.0"),
        )
        self.assertCountEqual(seeds, [True, False])
        async with self.db.session_factory() as session:
            deliveries = await session.scalar(
                select(func.count()).select_from(ReleaseNotification)
            )
        self.assertEqual(deliveries, 3)

    async def _row(self, telegram_id: int) -> tuple[str, int] | None:
        async with self.db.session_factory() as session:
            row = await session.scalar(
                select(ReleaseNotification).where(
                    ReleaseNotification.version == "v0.2.0",
                    ReleaseNotification.telegram_id == telegram_id,
                )
            )
        if row is None:
            return None
        return row.status, row.attempts
