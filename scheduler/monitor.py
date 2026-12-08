import logging
from datetime import datetime

from telegram.ext import Application, ContextTypes

from config.settings import settings
from database.repository import Database
from scraper.client import LoginError, PortalError, ScraperClient
from services.grade_service import GradeService
from services.notification import NotificationService
from utils.cryptography import CryptoService

logger = logging.getLogger(__name__)

JOB_PREFIX = "monitor_"


class GradeMonitor:
    """Manages per-user grade monitoring jobs via the Telegram JobQueue.

    On startup, `resume_all()` re-creates jobs for every active user.
    Jobs are interval-based with a per-user configurable interval.
    """

    def __init__(
        self,
        db: Database,
        grade_service: GradeService,
        scraper: ScraperClient,
        notifier: NotificationService,
        crypto: CryptoService,
    ) -> None:
        self.db = db
        self.grade_service = grade_service
        self.scraper = scraper
        self.notifier = notifier
        self.crypto = crypto

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def resume_all(self, application: Application) -> None:
        """Re-create monitoring jobs for all active users on bot startup."""
        users = await self.db.get_active_users()
        if not users:
            logger.info("No active users to resume monitoring for")
            return

        jq = application.job_queue
        if jq is None:
            logger.error("JobQueue is not available — monitoring disabled")
            return

        count = 0
        for idx, user in enumerate(users):
            job_name = f"{JOB_PREFIX}{user.telegram_id}"
            # Schedule with staggered first run to avoid thundering herd
            first_delay = 30 + idx * 5  # 30s, 35s, 40s, ...
            jq.run_repeating(
                self._check_grades,
                interval=user.check_interval,
                first=first_delay,
                name=job_name,
                user_id=user.telegram_id,
                data={"failures": user.consecutive_failures},
            )
            count += 1

        logger.info("Resumed monitoring for %d users", count)

    async def start_monitoring(
        self, application: Application, telegram_id: int
    ) -> None:
        """Start (or restart) monitoring for a single user."""
        user = await self.db.get_user(telegram_id)
        if user is None:
            logger.warning("User %s not found — cannot start monitoring", telegram_id)
            return

        jq = application.job_queue
        if jq is None:
            return

        # Remove any existing job for this user
        self._remove_jobs(jq, telegram_id)

        job_name = f"{JOB_PREFIX}{telegram_id}"
        jq.run_repeating(
            self._check_grades,
            interval=user.check_interval,
            first=10,
            name=job_name,
            user_id=telegram_id,
            data={"failures": 0},
        )

        await self.db.update_user(telegram_id, monitoring_active=True)
        logger.info("Started monitoring for user %s", telegram_id)

    async def stop_monitoring(
        self, application: Application, telegram_id: int
    ) -> None:
        """Stop monitoring for a user."""
        jq = application.job_queue
        if jq is not None:
            self._remove_jobs(jq, telegram_id)

        await self.db.update_user(telegram_id, monitoring_active=False)
        logger.info("Stopped monitoring for user %s", telegram_id)

    # ------------------------------------------------------------------
    # Job callback
    # ------------------------------------------------------------------

    async def _check_grades(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Job queue callback — fetch grades and notify on changes."""
        job = context.job
        if job is None or job.user_id is None:
            return

        telegram_id = job.user_id

        try:
            user = await self.db.get_user(telegram_id)
            if user is None or not user.is_active:
                await self.stop_monitoring(context.application, telegram_id)
                return

            changed, changes = await self.grade_service.fetch_and_compare(
                telegram_id
            )
            job.data.pop("error_notified", None)

            if changed and changes and await self.db.notification_enabled(telegram_id, "grades"):
                await self.notifier.notify_changes(telegram_id, changes)
                await self.db.update_user(
                    telegram_id,
                    last_notification=datetime.utcnow(),
                    consecutive_failures=0,
                )
            else:
                await self.db.update_user(telegram_id, consecutive_failures=0)

        except LoginError as exc:
            logger.warning("Login failed for user %s: %s", telegram_id, exc)
            await self._handle_failure(telegram_id, context.application)

        except PortalError as exc:
            logger.error("Portal error for user %s: %s", telegram_id, exc)
            await self._notify_system_failure(job, telegram_id)

        except Exception as exc:
            logger.error(
                "Unexpected error in monitor job for user %s: %s",
                telegram_id,
                exc,
                exc_info=True,
            )
            await self._notify_system_failure(job, telegram_id)

    async def _notify_system_failure(self, job, telegram_id: int) -> None:
        if job.data.get("error_notified") or not await self.db.notification_enabled(telegram_id, "errors"):
            return
        job.data["error_notified"] = await self.notifier.send_plain_message(
            telegram_id,
            "⚠️ Não foi possível verificar suas notas automaticamente. "
            "O bot vai tentar novamente na próxima verificação.",
        )

    async def _handle_failure(
        self, telegram_id: int, application: Application
    ) -> None:
        """Increment failure counter and disable monitoring if threshold hit."""
        user = await self.db.get_user(telegram_id)
        if user is None:
            return

        failures = user.consecutive_failures + 1
        await self.db.update_user(telegram_id, consecutive_failures=failures)

        if failures >= settings.MAX_CONSECUTIVE_FAILURES:
            await self.stop_monitoring(application, telegram_id)
            if await self.db.notification_enabled(telegram_id, "errors"):
                await self.notifier.send_message(
                    telegram_id,
                    "❌ *Monitoramento desativado!*\n\n"
                    "Muitas falhas de login consecutivas. Suas credenciais "
                    "podem estar incorretas.\n"
                    "Use /perfil para atualizar seus dados.",
                )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _remove_jobs(jq, telegram_id: int) -> None:
        """Remove all monitor jobs for a given user."""
        job_name = f"{JOB_PREFIX}{telegram_id}"
        for job in jq.get_jobs_by_name(job_name):
            job.schedule_removal()
