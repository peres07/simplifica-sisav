import json
import logging
from datetime import datetime
from typing import AsyncGenerator, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from .models import Base, User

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
        """Update arbitrary fields on a user record."""
        async with self.session_factory() as session:
            user = await session.get(User, telegram_id)
            if user is None:
                return None
            for key, value in kwargs.items():
                setattr(user, key, value)
            await session.commit()
            return user

    async def delete_user(self, telegram_id: int) -> bool:
        """Delete a user record. Returns True if a record was deleted."""
        async with self.session_factory() as session:
            user = await session.get(User, telegram_id)
            if user is None:
                return False
            await session.delete(user)
            await session.commit()
            logger.info("User %s deleted", telegram_id)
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
