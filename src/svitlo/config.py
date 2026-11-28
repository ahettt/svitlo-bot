"""Application settings, read from environment variables and `.env`."""

from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
    )

    BOT_TOKEN: SecretStr
    ADMIN_CHAT_ID: int | None = None
    DB_PATH: Path = Path("data/svitlo.db")
    LOG_LEVEL: str = "INFO"
    # DTEK's per-house outage status (getHomeNum): the light check, DTEK notices, the
    # history and the admin /report. DTEK_HOUSE_ENABLED=false stops every request.
    DTEK_HOUSE_ENABLED: bool = True
    # The HMAC key of the DTEK house refs in the history: refs stay the same across
    # restarts, and no export can link one to an address. Never logged, never stored, never
    # rotated (every ref would change); without it the refs change on every restart.
    # Make one: python -c "import secrets; print(secrets.token_hex(32))"
    HISTORY_REF_KEY: SecretStr | None = None
