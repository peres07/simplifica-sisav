import json
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    select,
)
from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    pass


class User(Base):
    """Represents a registered Telegram user and their portal credentials."""

    __tablename__ = "users"

    telegram_id: int = Column(BigInteger, primary_key=True, autoincrement=False)
    ra: str = Column(String(20), nullable=False, index=True)
    encrypted_password: str = Column(String(512), nullable=False)
    created_at: datetime = Column(DateTime, default=datetime.utcnow, nullable=False)
    last_login: datetime | None = Column(DateTime, nullable=True)
    last_sync: datetime | None = Column(DateTime, nullable=True)
    last_notification: datetime | None = Column(DateTime, nullable=True)
    monitoring_active: bool = Column(Boolean, default=True, nullable=False)
    check_interval: int = Column(Integer, default=300, nullable=False)
    grades_data: str | None = Column(Text, nullable=True)
    consecutive_failures: int = Column(Integer, default=0, nullable=False)
    is_active: bool = Column(Boolean, default=True, nullable=False)

    def get_grades(self) -> dict[str, dict[str, str]]:
        """Deserialize stored grades JSON into a dict."""
        if self.grades_data:
            return json.loads(self.grades_data)
        return {}

    def set_grades(self, grades: dict[str, dict[str, str]]) -> None:
        """Serialize grades dict to JSON and store it."""
        self.grades_data = json.dumps(grades, ensure_ascii=False)

    def __repr__(self) -> str:
        return f"<User telegram_id={self.telegram_id} ra={self.ra}>"


class CourseCurriculumTotal(Base):
    """User-supplied total number of components in the full curriculum.

    Kept in a separate table so existing ``users`` tables can be upgraded
    with ``create_all`` without an ``ALTER TABLE`` migration. The row is
    only valid while it matches the user's current registration (``ra``).
    """

    __tablename__ = "course_curriculum_totals"
    __table_args__ = (
        CheckConstraint(
            "total > 0", name="ck_course_curriculum_total_positive"
        ),
    )

    telegram_id: int = Column(
        BigInteger, primary_key=True, autoincrement=False
    )
    ra: str = Column(String(20), nullable=False, index=True)
    total: int = Column(Integer, nullable=False)
    updated_at: datetime = Column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )

    def __repr__(self) -> str:
        return (
            f"<CourseCurriculumTotal telegram_id={self.telegram_id} "
            f"ra={self.ra} total={self.total}>"
        )


class NotificationOptOut(Base):
    """An absent row means the user receives that category of notification."""

    __tablename__ = "notification_opt_outs"

    telegram_id: int = Column(
        BigInteger, ForeignKey("users.telegram_id", ondelete="CASCADE"), primary_key=True
    )
    category: str = Column(String(16), primary_key=True)

    @classmethod
    def allows(cls, telegram_id, category: str):
        return ~select(cls.telegram_id).where(
            cls.telegram_id == telegram_id, cls.category == category
        ).exists()


class ReleaseState(Base):
    """Tracks activation/seed/completion state for one changelog release."""

    __tablename__ = "release_states"

    version: str = Column(String(32), primary_key=True)
    seeded_at: datetime = Column(DateTime, default=datetime.utcnow, nullable=False)
    completed_at: datetime | None = Column(DateTime, nullable=True)

    def __repr__(self) -> str:
        return f"<ReleaseState version={self.version} completed={self.completed_at}>"


class ReleaseNotification(Base):
    """Per-user delivery state for a changelog release.

    The ``(version, telegram_id)`` uniqueness constraint keeps one delivery
    record for each recipient and prevents retrying confirmed sends.
    """

    __tablename__ = "release_notifications"
    __table_args__ = (
        UniqueConstraint(
            "version", "telegram_id", name="uq_release_notification_version_user"
        ),
    )

    id: int = Column(Integer, primary_key=True, autoincrement=True)
    version: str = Column(String(32), nullable=False, index=True)
    telegram_id: int = Column(BigInteger, nullable=False, index=True)
    status: str = Column(String(16), default="pending", nullable=False)
    attempts: int = Column(Integer, default=0, nullable=False)
    last_error: str | None = Column(Text, nullable=True)
    locked_until: datetime | None = Column(DateTime, nullable=True)
    created_at: datetime = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at: datetime = Column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )
    sent_at: datetime | None = Column(DateTime, nullable=True)

    def __repr__(self) -> str:
        return (
            f"<ReleaseNotification version={self.version} "
            f"telegram_id={self.telegram_id} status={self.status}>"
        )
