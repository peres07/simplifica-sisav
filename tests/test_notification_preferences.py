from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from scheduler.monitor import GradeMonitor
from scraper.client import PortalError


class MonitorNotificationPreferencesTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = SimpleNamespace(
            get_user=AsyncMock(return_value=SimpleNamespace(is_active=True)),
            notification_enabled=AsyncMock(),
            update_user=AsyncMock(),
        )
        self.service = SimpleNamespace(fetch_and_compare=AsyncMock())
        self.notifier = SimpleNamespace(
            notify_changes=AsyncMock(), send_plain_message=AsyncMock(return_value=True),
        )
        self.monitor = GradeMonitor(self.db, self.service, None, self.notifier, None)
        self.context = SimpleNamespace(job=SimpleNamespace(user_id=7, data={}))

    async def test_disabling_changes_does_not_stop_scanning_for_grades(self):
        self.service.fetch_and_compare.return_value = (True, ["New grade"])
        self.db.notification_enabled.return_value = False

        await self.monitor._check_grades(self.context)

        self.service.fetch_and_compare.assert_awaited_once_with(7)
        self.db.notification_enabled.assert_awaited_once_with(7, "grades")
        self.notifier.notify_changes.assert_not_awaited()

    async def test_error_alert_is_opt_in_by_default_and_once_per_failed_incident(self):
        self.service.fetch_and_compare.side_effect = [
            PortalError(), PortalError(), (False, []), PortalError(), PortalError(),
        ]
        self.db.notification_enabled.side_effect = [True, False, True]

        for _ in range(5):
            await self.monitor._check_grades(self.context)

        self.assertEqual(self.notifier.send_plain_message.await_count, 2)
