"""Настройки бонуса за первое подключение реферала."""

from app.config import Settings, settings


def test_connection_bonus_defaults() -> None:
    assert settings.REFERRAL_CONNECTION_BONUS_DAYS == 3
    assert settings.REFERRAL_CONNECTION_WINDOW_DAYS == 14
    assert settings.REFERRAL_CONNECTION_CAP_DAYS == 15
    assert settings.REFERRAL_CONNECTION_EXPIRY_DAYS == 30
    assert settings.REFERRAL_CONNECTION_CHECK_INTERVAL_MINUTES == 30
    assert settings.REFERRAL_CONNECTION_REQUIRE_HWID is True
    assert settings.REFERRAL_RETROACTIVE_WINDOW_MINUTES == 10


def test_connection_bonus_is_enabled_in_days_only(monkeypatch) -> None:
    monkeypatch.setattr(settings, 'REFERRAL_PROGRAM_ENABLED', True)
    monkeypatch.setattr(settings, 'REFERRAL_REWARD_SCHEME', 'days_only')
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_BONUS_DAYS', 3)

    assert settings.is_referral_connection_bonus_enabled() is True


def test_connection_bonus_is_disabled_in_legacy(monkeypatch) -> None:
    monkeypatch.setattr(settings, 'REFERRAL_REWARD_SCHEME', 'legacy')
    assert settings.is_referral_connection_bonus_enabled() is False


def test_connection_bonus_is_disabled_in_levels(monkeypatch) -> None:
    monkeypatch.setattr(settings, 'REFERRAL_REWARD_SCHEME', 'levels')
    assert settings.is_referral_connection_bonus_enabled() is False


def test_connection_bonus_is_disabled_when_days_are_zero(monkeypatch) -> None:
    monkeypatch.setattr(settings, 'REFERRAL_REWARD_SCHEME', 'days_only')
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_BONUS_DAYS', 0)
    assert settings.is_referral_connection_bonus_enabled() is False


def test_connection_bonus_is_disabled_with_the_program(monkeypatch) -> None:
    monkeypatch.setattr(settings, 'REFERRAL_REWARD_SCHEME', 'days_only')
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_BONUS_DAYS', 3)
    monkeypatch.setattr(settings, 'REFERRAL_PROGRAM_ENABLED', False)
    assert settings.is_referral_connection_bonus_enabled() is False


def test_new_settings_are_read_from_env() -> None:
    """Пустая установка получает безопасные значения по умолчанию."""
    config = Settings(
        REFERRAL_CONNECTION_BONUS_DAYS=5,
        REFERRAL_CONNECTION_WINDOW_DAYS=7,
        REFERRAL_CONNECTION_CAP_DAYS=10,
        REFERRAL_CONNECTION_EXPIRY_DAYS=21,
        REFERRAL_CONNECTION_CHECK_INTERVAL_MINUTES=5,
        REFERRAL_CONNECTION_REQUIRE_HWID=False,
        REFERRAL_RETROACTIVE_WINDOW_MINUTES=15,
    )

    assert config.REFERRAL_CONNECTION_BONUS_DAYS == 5
    assert config.REFERRAL_CONNECTION_WINDOW_DAYS == 7
    assert config.REFERRAL_CONNECTION_CAP_DAYS == 10
    assert config.REFERRAL_CONNECTION_EXPIRY_DAYS == 21
    assert config.REFERRAL_CONNECTION_CHECK_INTERVAL_MINUTES == 5
    assert config.REFERRAL_CONNECTION_REQUIRE_HWID is False
    assert config.REFERRAL_RETROACTIVE_WINDOW_MINUTES == 15
