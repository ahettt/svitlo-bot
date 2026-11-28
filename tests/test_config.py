from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError

from svitlo.config import Settings


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "BOT_TOKEN",
        "ADMIN_CHAT_ID",
        "DB_PATH",
        "LOG_LEVEL",
        "ALERTS_IN_UA_TOKEN",  # retired: a leftover in the prod .env must stay harmless
        "ALERTS_ENABLED",
        "DTEK_HOUSE_ENABLED",
        "HISTORY_REF_KEY",
    ):
        monkeypatch.delenv(name, raising=False)


def test_settings_load_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOT_TOKEN", "123:abc")
    monkeypatch.setenv("ADMIN_CHAT_ID", "42")
    monkeypatch.setenv("DB_PATH", "/tmp/x.db")
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")

    settings = Settings(_env_file=None)

    assert settings.BOT_TOKEN.get_secret_value() == "123:abc"
    assert settings.ADMIN_CHAT_ID == 42
    assert settings.DB_PATH == Path("/tmp/x.db")
    assert settings.LOG_LEVEL == "DEBUG"


def test_settings_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOT_TOKEN", "123:abc")

    settings = Settings(_env_file=None)

    assert settings.ADMIN_CHAT_ID is None
    assert settings.DB_PATH == Path("data/svitlo.db")
    assert settings.LOG_LEVEL == "INFO"


def test_empty_optional_values_use_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    # `.env.example` ships `ADMIN_CHAT_ID=` etc. with empty values.
    monkeypatch.setenv("BOT_TOKEN", "123:abc")
    monkeypatch.setenv("ADMIN_CHAT_ID", "")
    monkeypatch.setenv("DB_PATH", "")
    monkeypatch.setenv("LOG_LEVEL", "")

    settings = Settings(_env_file=None)

    assert settings.ADMIN_CHAT_ID is None
    assert settings.DB_PATH == Path("data/svitlo.db")
    assert settings.LOG_LEVEL == "INFO"


def test_missing_bot_token_raises() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_empty_bot_token_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOT_TOKEN", "")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_token_not_in_repr(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOT_TOKEN", "123:supersecret")
    assert "supersecret" not in repr(Settings(_env_file=None))


def test_leftover_alert_settings_are_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    """Air-raid alert collection stopped on 2026-10-24; the prod `.env` may still set its
    variables, and they must neither fail the start nor become settings."""
    monkeypatch.setenv("BOT_TOKEN", "123:abc")
    monkeypatch.setenv("ALERTS_IN_UA_TOKEN", "alerts-supersecret")
    monkeypatch.setenv("ALERTS_ENABLED", "false")

    settings = Settings(_env_file=None)

    assert not hasattr(settings, "ALERTS_IN_UA_TOKEN")
    assert not hasattr(settings, "ALERTS_ENABLED")
    assert "alerts-supersecret" not in repr(settings)


def test_dtek_house_polling_is_on_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOT_TOKEN", "123:abc")

    assert Settings(_env_file=None).DTEK_HOUSE_ENABLED is True


@pytest.mark.parametrize(("value", "enabled"), [("false", False), ("true", True), ("", True)])
def test_dtek_house_polling_can_be_switched_off(
    monkeypatch: pytest.MonkeyPatch, value: str, enabled: bool
) -> None:
    monkeypatch.setenv("BOT_TOKEN", "123:abc")
    monkeypatch.setenv("DTEK_HOUSE_ENABLED", value)

    assert Settings(_env_file=None).DTEK_HOUSE_ENABLED is enabled


def test_the_history_ref_key_defaults_to_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOT_TOKEN", "123:abc")

    assert Settings(_env_file=None).HISTORY_REF_KEY is None  # refs change on every restart


def test_an_empty_history_ref_key_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    # `.env.example` ships `HISTORY_REF_KEY=` with an empty value.
    monkeypatch.setenv("BOT_TOKEN", "123:abc")
    monkeypatch.setenv("HISTORY_REF_KEY", "")

    assert Settings(_env_file=None).HISTORY_REF_KEY is None


def test_the_history_ref_key_is_a_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOT_TOKEN", "123:abc")
    monkeypatch.setenv("HISTORY_REF_KEY", "ref-key-supersecret")

    settings = Settings(_env_file=None)

    assert isinstance(settings.HISTORY_REF_KEY, SecretStr)
    assert settings.HISTORY_REF_KEY.get_secret_value() == "ref-key-supersecret"
    assert "ref-key-supersecret" not in repr(settings)
    assert "ref-key-supersecret" not in str(settings)
