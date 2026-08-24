import json
from datetime import datetime

from sqlalchemy import BigInteger, Boolean, Column, DateTime, Integer, String, Text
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
