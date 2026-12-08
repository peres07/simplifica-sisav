import json
import logging
from datetime import datetime
from typing import AsyncGenerator, Optional

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.exc import IntegrityError

from .models import (
    Base,
    CourseCurriculumTotal,
    NotificationOptOut,
    ReleaseNotification,
    User,
)

logger = logging.getLogger(__name__)


class Database:
    """Async database wrapper with connection pooling and session factory.

    Uses SQLAlchemy 2.0 async mode. Default backend is SQLite via aiosqlite,
    but any async-compatible driver (e.g. asyncpg for PostgreSQL) works
    by changing DATABASE_URL.
    """

    def __init__(self, url: str) -> None:
        self.engine = create_async_engine(
            url,
            echo=False,
            pool_pre_ping=True,
            connect_args={"check_same_thread": False} if "sqlite" in url else {},
        )
        self.session_factory = async_sessionmaker(
            self.engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )

    async def init(self) -> None:
        """Create all tables if they don't exist."""
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        logger.info("Database tables initialized")

    async def close(self) -> None:
        """Dispose of the connection pool."""
        await self.engine.dispose()
        logger.info("Database connection closed")

    async def get_session(self) -> AsyncGenerator[AsyncSession, None]:
        """Yield an async session (context manager)."""
        async with self.session_factory() as session:
            yield session

    # ------------------------------------------------------------------
    # User CRUD
    # ------------------------------------------------------------------

    async def get_user(self, telegram_id: int) -> Optional[User]:
        """Get a user by Telegram ID."""
        async with self.session_factory() as session:
            return await session.get(User, telegram_id)

    async def save_user(
        self, telegram_id: int, ra: str, encrypted_password: str
    ) -> User:
        """Create a new user record."""
        async with self.session_factory() as session:
            user = User(
                telegram_id=telegram_id,
                ra=ra,
                encrypted_password=encrypted_password,
            )
            session.add(user)
            await session.commit()
            logger.info("User %s registered (RA: %s)", telegram_id, ra)
            return user

    async def update_user(self, telegram_id: int, **kwargs) -> Optional[User]:
        """Update arbitrary fields on a user record.

        If the RA changes, the user-supplied curriculum total is removed in
        the same transaction because it belonged to the previous registration.
        """
        async with self.session_factory() as session:
            user = await session.get(User, telegram_id)
            if user is None:
                return None

            if "ra" in kwargs and kwargs["ra"] != user.ra:
                curriculum = await session.get(CourseCurriculumTotal, telegram_id)
                if curriculum is not None:
                    await session.delete(curriculum)

            for key, value in kwargs.items():
                setattr(user, key, value)
            await session.commit()
            return user

    async def delete_user(self, telegram_id: int) -> bool:
        """Delete a user record and their derived data in one transaction."""
        async with self.session_factory() as session:
            user = await session.get(User, telegram_id)
            if user is None:
                return False
            curriculum = await session.get(CourseCurriculumTotal, telegram_id)
            if curriculum is not None:
                await session.delete(curriculum)
            # Release delivery rows contain the Telegram ID; remove them in
            # the same transaction so /remover actually erases personal data.
            # The global ReleaseState rows are intentionally kept.
            await session.execute(
                delete(ReleaseNotification).where(
                    ReleaseNotification.telegram_id == telegram_id
                )
            )
            await session.execute(delete(NotificationOptOut).where(
                NotificationOptOut.telegram_id == telegram_id
            ))
            await session.delete(user)
            await session.commit()
            logger.info("User %s deleted", telegram_id)
            return True

    async def notification_opt_outs(self, telegram_id: int) -> set[str]:
        async with self.session_factory() as session:
            result = await session.scalars(select(NotificationOptOut.category).where(
                NotificationOptOut.telegram_id == telegram_id
            ))
            return set(result)

    async def notification_enabled(self, telegram_id: int, category: str) -> bool:
        async with self.session_factory() as session:
            return await session.scalar(select(User.telegram_id).where(
                User.telegram_id == telegram_id,
                User.is_active.is_(True),
                NotificationOptOut.allows(User.telegram_id, category),
            )) is not None

    async def set_notification(self, telegram_id: int, category: str, enabled: bool) -> bool:
        async with self.session_factory() as session:
            if await session.get(User, telegram_id) is None:
                return False
            existing = await session.get(NotificationOptOut, (telegram_id, category))
            if enabled and existing is not None:
                await session.delete(existing)
            if not enabled and existing is None:
                session.add(NotificationOptOut(telegram_id=telegram_id, category=category))
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                # A concurrent identical request may have disabled it first.
                if enabled or await session.get(NotificationOptOut, (telegram_id, category)) is None:
                    return False
            return True

    # ------------------------------------------------------------------
    # User-supplied curriculum total
    # ------------------------------------------------------------------

    async def get_curriculum_total(
        self, telegram_id: int, ra: str
    ) -> Optional[int]:
        """Return the stored curriculum total only for a matching registration."""
        async with self.session_factory() as session:
            user = await session.get(User, telegram_id)
            if user is None or user.ra != ra:
                return None
            curriculum = await session.get(CourseCurriculumTotal, telegram_id)
            if curriculum is None or curriculum.ra != ra:
                return None
            return curriculum.total

    async def set_curriculum_total(
        self, telegram_id: int, ra: str, total: int
    ) -> bool:
        """Persist a curriculum total for an existing, matching registration.

        Returns ``False`` when the user is unknown, the RA does not match the
        current registration, or the total is invalid.
        """
        if total <= 0:
            return False

        async with self.session_factory() as session:
            user = await session.get(User, telegram_id)
            if user is None or user.ra != ra:
                return False

            curriculum = await session.get(CourseCurriculumTotal, telegram_id)
            if curriculum is None:
                curriculum = CourseCurriculumTotal(
                    telegram_id=telegram_id, ra=ra, total=total
                )
                session.add(curriculum)
            else:
                curriculum.ra = ra
                curriculum.total = total
            await session.commit()
            logger.info(
                "Curriculum total for user %s set to %d (RA: %s)",
                telegram_id,
                total,
                ra,
            )
            return True

    async def get_active_users(self) -> list[User]:
        """Return all users with active monitoring enabled."""
        async with self.session_factory() as session:
            result = await session.execute(
                select(User).where(
                    User.is_active == True,  # noqa: E712
                    User.monitoring_active == True,  # noqa: E712
                )
            )
            return list(result.scalars().all())

    # ------------------------------------------------------------------
    # Convenience helpers
    # ------------------------------------------------------------------

    async def update_last_login(self, telegram_id: int) -> None:
        await self.update_user(telegram_id, last_login=datetime.utcnow())

    async def update_last_sync(self, telegram_id: int) -> None:
        await self.update_user(telegram_id, last_sync=datetime.utcnow())

    async def update_grades(
        self, telegram_id: int, grades: dict[str, dict[str, str]]
    ) -> None:
        """Atomically update stored grades and sync timestamp."""
        async with self.session_factory() as session:
            user = await session.get(User, telegram_id)
            if user is None:
                return
            user.grades_data = json.dumps(grades, ensure_ascii=False)
            user.last_sync = datetime.utcnow()
            await session.commit()
