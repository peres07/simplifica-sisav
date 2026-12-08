import tempfile
import unittest
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import create_async_engine

from database.models import (
    CourseCurriculumTotal,
    ReleaseNotification,
    ReleaseState,
    User,
)
from database.repository import Database


class DatabaseCurriculumTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.url = f"sqlite+aiosqlite:///{Path(self._tmp.name) / 'bot.db'}"
        self.db = Database(self.url)
        await self.db.init()

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self._tmp.cleanup()

    async def test_notification_categories_default_on_and_preferences_are_independent(self) -> None:
        await self.db.save_user(101, "ra101", "encrypted")
        for category in ("grades", "changelog", "errors"):
            self.assertTrue(await self.db.notification_enabled(101, category))
        self.assertTrue(await self.db.set_notification(101, "grades", False))
        self.assertEqual(await self.db.notification_opt_outs(101), {"grades"})
        self.assertFalse(await self.db.notification_enabled(101, "grades"))
        self.assertTrue(await self.db.notification_enabled(101, "errors"))
        self.assertTrue(await self.db.set_notification(101, "grades", True))
        self.assertTrue(await self.db.notification_enabled(101, "grades"))
        await self.db.set_notification(101, "changelog", False)
        await self.db.delete_user(101)
        self.assertEqual(await self.db.notification_opt_outs(101), set())

    async def test_set_and_get_requires_matching_registration(self) -> None:
        await self.db.save_user(101, "ra101", "encrypted")

        self.assertTrue(await self.db.set_curriculum_total(101, "ra101", 48))
        self.assertEqual(await self.db.get_curriculum_total(101, "ra101"), 48)

        # A stale/incorrect RA must neither read nor write the stored total.
        self.assertIsNone(await self.db.get_curriculum_total(101, "ra-other"))
        self.assertFalse(await self.db.set_curriculum_total(101, "ra-other", 40))
        self.assertFalse(await self.db.set_curriculum_total(999, "ra999", 40))
        self.assertFalse(await self.db.set_curriculum_total(101, "ra101", 0))
        self.assertEqual(await self.db.get_curriculum_total(101, "ra101"), 48)

    async def test_ra_change_clears_curriculum_total(self) -> None:
        await self.db.save_user(102, "ra-old", "encrypted")
        self.assertTrue(await self.db.set_curriculum_total(102, "ra-old", 40))

        await self.db.update_user(102, ra="ra-new")

        self.assertIsNone(await self.db.get_curriculum_total(102, "ra-new"))
        self.assertIsNone(await self.db.get_curriculum_total(102, "ra-old"))
        async with self.db.session_factory() as session:
            count = await session.scalar(
                select(func.count()).select_from(CourseCurriculumTotal)
            )
        self.assertEqual(count, 0)

    async def test_delete_user_removes_personal_data(self) -> None:
        await self.db.save_user(103, "ra103", "encrypted")
        self.assertTrue(await self.db.set_curriculum_total(103, "ra103", 36))
        async with self.db.session_factory() as session:
            session.add(ReleaseState(version="v0.2.0"))
            session.add(
                ReleaseNotification(version="v0.2.0", telegram_id=103)
            )
            await session.commit()

        self.assertTrue(await self.db.delete_user(103))
        self.assertIsNone(await self.db.get_user(103))
        async with self.db.session_factory() as session:
            curriculum = await session.scalar(
                select(func.count()).select_from(CourseCurriculumTotal)
            )
            deliveries = await session.scalar(
                select(func.count())
                .select_from(ReleaseNotification)
                .where(ReleaseNotification.telegram_id == 103)
            )
            states = await session.scalar(
                select(func.count()).select_from(ReleaseState)
            )
        self.assertEqual(curriculum, 0)
        self.assertEqual(deliveries, 0)
        # Global release state is intentionally preserved.
        self.assertEqual(states, 1)

    async def test_init_preserves_existing_sqlite_users(self) -> None:
        # Use a separate file so this is a genuine pre-upgrade database
        # (only the legacy users table exists, not the new tables).
        legacy_url = (
            f"sqlite+aiosqlite:///{Path(self._tmp.name) / 'legacy.db'}"
        )
        engine = create_async_engine(legacy_url)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(User.__table__.create)
                await conn.execute(
                    User.__table__.insert().values(
                        telegram_id=104,
                        ra="ra104",
                        encrypted_password="encrypted",
                        monitoring_active=True,
                        check_interval=300,
                        consecutive_failures=0,
                        is_active=True,
                    )
                )
        finally:
            await engine.dispose()

        upgraded = Database(legacy_url)
        try:
            await upgraded.init()
            user = await upgraded.get_user(104)
            self.assertIsNotNone(user)
            self.assertEqual(user.ra, "ra104")
            self.assertTrue(await upgraded.set_curriculum_total(104, "ra104", 44))
            self.assertEqual(
                await upgraded.get_curriculum_total(104, "ra104"), 44
            )
        finally:
            await upgraded.close()
