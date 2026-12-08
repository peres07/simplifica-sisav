from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import Field


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    # Telegram
    TELEGRAM_BOT_TOKEN: str = Field(..., description="Telegram Bot Token from @BotFather")

    # Database
    DATABASE_URL: str = Field(
        default="sqlite+aiosqlite:///data/bot.db",
        description="Database URL (SQLite or PostgreSQL)",
    )

    # Encryption
    ENCRYPTION_KEY: str = Field(
        default="",
        description="Fernet encryption key. Generate with: python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\"",  # noqa: E501
    )

    # Proxy
    USE_PROXY: bool = Field(default=False, description="Enable proxy support")
    PROXY_LIST: str = Field(
        default="",
        description="Comma-separated proxy URLs. Supports http://, https://, socks5://",
    )

    # Scraper
    REQUEST_TIMEOUT: int = Field(default=30, description="HTTP request timeout in seconds", ge=5)
    MAX_RETRIES: int = Field(default=3, description="Max retry attempts for failed requests", ge=1, le=10)

    # Monitoring
    DEFAULT_CHECK_INTERVAL: int = Field(
        default=300, description="Default grade check interval in seconds", ge=60
    )
    MAX_CONSECUTIVE_FAILURES: int = Field(
        default=5, description="Max consecutive failures before disabling monitoring", ge=1
    )

    # Changelog release notifications (opt-in)
    CHANGELOG_NOTIFY_VERSION: str = Field(
        default="",
        description=(
            "Exact release.py VERSION to broadcast (e.g. v0.2.0). Blank "
            "disables notifications; a stale value cannot activate a future "
            "release."
        ),
    )

    # Logging
    LOG_LEVEL: str = Field(default="INFO", description="Logging level (DEBUG, INFO, WARNING, ERROR)")


settings = Settings()  # type: ignore[call-arg]
