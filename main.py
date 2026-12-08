#!/usr/bin/env python3
"""UEM Grade Bot — Telegram bot for monitoring student grades.

Usage:
    python main.py

Environment variables are loaded from ``.env`` in the project root.
"""

import asyncio
import logging
import sys
from pathlib import Path

from telegram.ext import ApplicationBuilder, ContextTypes
from telegram.error import NetworkError

from bot.handlers import BotHandlers
from bot.telegram_request import TelegramRequest
from config.settings import settings
from database.release_repository import ReleaseRepository
from database.repository import Database
from scraper.client import ScraperClient
from scheduler.changelog import ChangelogScheduler
from scheduler.monitor import GradeMonitor
from services.changelog_service import ChangelogService
from services.grade_service import GradeService
from services.notification import NotificationService
from utils.cryptography import CryptoService
from utils.proxy import ProxyManager

# ---------------------------------------------------------------------------
# Path setup
# ---------------------------------------------------------------------------
_BASE_DIR = Path(__file__).resolve().parent
_BASE_DIR.joinpath("data").mkdir(exist_ok=True)
_BASE_DIR.joinpath("logs").mkdir(exist_ok=True)

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.FileHandler(str(_BASE_DIR / "logs" / "bot.log"), encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)

# Suppress noisy third-party loggers
for lib in ("httpx", "httpcore", "aiohttp", "sqlalchemy.engine", "apscheduler"):
    logging.getLogger(lib).setLevel(logging.WARNING)

logger = logging.getLogger("bot")


# ---------------------------------------------------------------------------
# Error handler
# ---------------------------------------------------------------------------
async def global_error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Uncaught exception handler — log full traceback, inform user."""
    logger.critical("Unhandled error: %s", context.error, exc_info=True)
    if update and hasattr(update, "effective_message") and update.effective_message:
        text = "❌ Ocorreu um erro inesperado. Tente novamente em instantes."
        if isinstance(context.error, NetworkError):
            text = "⚠️ A conexão com o Telegram falhou. Tente novamente em instantes."
        try:
            await update.effective_message.reply_text(text)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Main async entrypoint
# ---------------------------------------------------------------------------
async def main() -> None:
    logger.info("=" * 50)
    logger.info("  UEM Grade Bot — Starting")
    logger.info("=" * 50)

    # ---- Database ---------------------------------------------------------
    logger.info("Connecting to database: %s", settings.DATABASE_URL.rsplit("@", 1)[-1])
    db = Database(settings.DATABASE_URL)
    await db.init()

    # ---- Encryption -------------------------------------------------------
    crypto = CryptoService(settings.ENCRYPTION_KEY)
    if not settings.ENCRYPTION_KEY:
        logger.warning("ENCRYPTION_KEY not set — passwords stored insecurely!")

    # ---- Proxy ------------------------------------------------------------
    proxy_manager = ProxyManager.from_settings(
        settings.PROXY_LIST, settings.USE_PROXY
    )
    if proxy_manager:
        logger.info("Proxy support enabled")
    else:
        logger.info("Proxy support disabled")

    # ---- Scraper ----------------------------------------------------------
    scraper = ScraperClient(proxy_manager)

    # ---- Services ---------------------------------------------------------
    notifier = NotificationService()  # bot will be injected after app creation
    grade_service = GradeService(db, scraper, crypto)
    monitor = GradeMonitor(db, grade_service, scraper, notifier, crypto)

    # ---- Changelog release notifications (opt-in) -------------------------
    release_repository = ReleaseRepository(db)
    changelog_service = ChangelogService(
        release_repository,
        notifier,
        notify_version=settings.CHANGELOG_NOTIFY_VERSION,
    )
    changelog_scheduler = ChangelogScheduler(changelog_service)

    # ---- Telegram Application ---------------------------------------------
    logger.info("Building Telegram application...")
    application = (
        ApplicationBuilder()
        .token(settings.TELEGRAM_BOT_TOKEN)
        .request(TelegramRequest(connect_timeout=10.0))
        .build()
    )

    # Inject bot into notifier now that it exists
    notifier.bot = application.bot

    # Register handlers
    handlers = BotHandlers(db, scraper, crypto, grade_service, monitor)
    handlers.register(application)
    application.add_error_handler(global_error_handler)

    # Start opt-in changelog delivery (no-op unless explicitly enabled)
    changelog_scheduler.start(application)

    # Resume monitoring for previously active users
    await monitor.resume_all(application)

    # ---- Start ------------------------------------------------------------
    await application.initialize()
    await application.updater.start_polling(
        allowed_updates=["message", "callback_query"],
        drop_pending_updates=True,
    )
    await application.start()

    logger.info("Bot is running. Press Ctrl+C to stop.")

    # Block until shutdown signal
    try:
        await asyncio.Event().wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass

    # ---- Cleanup ----------------------------------------------------------
    logger.info("Shutting down...")
    try:
        await application.updater.stop()
        await application.stop()
        await application.shutdown()
    except Exception as exc:
        logger.error("Error during application shutdown: %s", exc)

    await scraper.close()
    await db.close()
    logger.info("Shutdown complete.")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
