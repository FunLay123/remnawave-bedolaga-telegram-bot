"""Поздняя привязка реферала ограничена окном гонки Mini App.

/start по реферальной ссылке может обогнать создание строки пользователя в
веб-приложении — только этот короткий промежуток и разрешает ретро-привязку.
Обычное нажатие ссылки старым аккаунтом пригласившего не привязывает.
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.handlers import start
from app.handlers.start import _within_retroactive_referral_window
from app.services import referral_service


NOW = datetime(2026, 10, 20, 10, tzinfo=UTC)


def _account(created_at: datetime | None) -> SimpleNamespace:
    return SimpleNamespace(created_at=created_at)


def test_young_account_is_within_window() -> None:
    assert _within_retroactive_referral_window(_account(NOW - timedelta(seconds=30)), now=NOW) is True


def test_ten_minute_old_account_is_within_window() -> None:
    assert _within_retroactive_referral_window(_account(NOW - timedelta(minutes=10)), now=NOW) is True


def test_ten_minute_plus_one_second_is_outside() -> None:
    assert _within_retroactive_referral_window(_account(NOW - timedelta(minutes=10, seconds=1)), now=NOW) is False


def test_missing_created_at_is_outside() -> None:
    assert _within_retroactive_referral_window(_account(None), now=NOW) is False


def test_future_created_at_is_outside() -> None:
    """Отрицательный возраст — не гонка, а мусор в данных."""
    assert _within_retroactive_referral_window(_account(NOW + timedelta(seconds=1)), now=NOW) is False


def test_naive_created_at_is_treated_as_utc() -> None:
    """SQLite отдаёт naive datetime; окно не должно падать на вычитании."""
    naive = (NOW - timedelta(seconds=30)).replace(tzinfo=None)
    assert _within_retroactive_referral_window(_account(naive), now=NOW) is True


class _AfterReferral(BaseException):
    """Останавливаем /start сразу после проверяемой атрибуции."""


class _Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW


def _message() -> SimpleNamespace:
    return SimpleNamespace(
        text='/start ref_partner',
        from_user=SimpleNamespace(id=42, username='test', first_name=None, last_name=None),
        bot=object(),
    )


def _state() -> SimpleNamespace:
    return SimpleNamespace(get_data=AsyncMock(return_value={}), update_data=AsyncMock())


def _patch_start(monkeypatch, *, db_user) -> AsyncMock:
    monkeypatch.setattr(start, 'datetime', _Clock)
    monkeypatch.setattr(start, 'get_pending_payload_from_redis', AsyncMock(return_value=None))
    monkeypatch.setattr(
        start,
        '_evaluate_telegram_registration_access',
        AsyncMock(return_value=SimpleNamespace(allowed=True, reason=None)),
    )
    monkeypatch.setattr(start, 'get_campaign_by_start_parameter', AsyncMock(return_value=None))
    monkeypatch.setattr(start, 'get_registered_campaign_trial_days', AsyncMock(return_value=None))
    monkeypatch.setattr(
        start, 'get_user_by_referral_code', AsyncMock(return_value=SimpleNamespace(id=77, telegram_id=77))
    )
    monkeypatch.setattr(start, 'find_phantom_user_by_username', AsyncMock(side_effect=_AfterReferral))
    attach = AsyncMock()
    monkeypatch.setattr(referral_service, 'attach_referrer_if_missing', attach)
    return attach


@pytest.mark.parametrize(
    ('age', 'attached'),
    [
        (timedelta(seconds=30), True),
        (timedelta(minutes=10), True),
        (timedelta(minutes=10, seconds=1), False),
        (timedelta(days=200), False),
        (timedelta(seconds=-1), False),
    ],
)
async def test_start_referral_respects_account_age(monkeypatch, age, attached):
    user = SimpleNamespace(
        id=42,
        telegram_id=42,
        created_at=NOW - age,
        referred_by_id=None,
        status='active',
        language='ru',
    )
    attach = _patch_start(monkeypatch, db_user=user)

    with pytest.raises(_AfterReferral):
        await start.cmd_start(_message(), _state(), AsyncMock(), db_user=user)

    assert attach.await_count == int(attached)
    if attached:
        assert attach.await_args.kwargs['referral_code'] == 'ref_partner'
        assert attach.await_args.kwargs['source'] == 'bot_start_retroactive'


async def test_new_user_still_saves_pending_referral(monkeypatch):
    """Новый пользователь по-прежнему попадает в Redis, а не в окно."""
    monkeypatch.setattr(start, 'get_pending_payload_from_redis', AsyncMock(return_value=None))
    monkeypatch.setattr(
        start,
        '_evaluate_telegram_registration_access',
        AsyncMock(return_value=SimpleNamespace(allowed=True, reason=None)),
    )
    monkeypatch.setattr(start, 'get_campaign_by_start_parameter', AsyncMock(return_value=None))
    monkeypatch.setattr(start, 'get_user_by_telegram_id', AsyncMock(side_effect=[None, _AfterReferral]))
    monkeypatch.setattr(
        start, 'get_user_by_referral_code', AsyncMock(return_value=SimpleNamespace(id=77, telegram_id=77))
    )
    save = AsyncMock()
    monkeypatch.setattr(start, 'save_pending_referral', save)

    with pytest.raises(_AfterReferral):
        await start.cmd_start(_message(), _state(), AsyncMock())

    save.assert_awaited_once_with(42, 'ref_partner', 77)


class _RestoreReached(BaseException):
    """Останавливаем restore-ветку сразу после подготовки к восстановлению."""


async def test_deleted_user_restore_via_start_ignores_referral(monkeypatch):
    """DELETED-аккаунт уже был в боте: /start refXXX не привязывает реферера.

    Даже свежий ``created_at`` не делает восстановление «новой» регистрацией.
    """
    user = SimpleNamespace(
        id=42,
        telegram_id=42,
        created_at=NOW - timedelta(seconds=30),
        referred_by_id=None,
        status='deleted',
        language='ru',
        subscriptions=[],
        balance_kopeks=0,
        username=None,
        first_name=None,
        last_name=None,
    )
    attach = _patch_start(monkeypatch, db_user=user)
    monkeypatch.setattr(
        'app.utils.user_utils.generate_unique_referral_code',
        AsyncMock(return_value='OWN-CODE'),
    )

    db = AsyncMock()
    db.commit = AsyncMock(side_effect=_RestoreReached)

    with pytest.raises(_RestoreReached):
        await start.cmd_start(_message(), _state(), db, db_user=user)

    attach.assert_not_awaited()
    assert user.referred_by_id is None


def _completion_user(created_at: datetime) -> SimpleNamespace:
    return SimpleNamespace(
        id=42,
        telegram_id=42,
        created_at=created_at,
        referred_by_id=None,
        # Ни ACTIVE, ни DELETED: это ветка «обновляем существующего пользователя».
        status='blocked',
        language='ru',
        balance_kopeks=0,
        subscriptions=[],
        username=None,
        first_name=None,
        last_name=None,
    )


async def _run_existing_user_completion(flow: str, user, monkeypatch) -> None:
    db = AsyncMock()
    db.commit = AsyncMock(side_effect=_AfterReferral)
    state = SimpleNamespace(
        get_data=AsyncMock(return_value={'referrer_id': 77, 'language': 'ru'}),
    )
    monkeypatch.setattr(start, 'datetime', _Clock)
    monkeypatch.setattr(start, 'get_user_by_telegram_id', AsyncMock(return_value=user))
    monkeypatch.setattr(start, 'get_registered_campaign_trial_days', AsyncMock(return_value=None))
    monkeypatch.setattr(
        start,
        '_prepare_telegram_completion_access',
        AsyncMock(return_value=(SimpleNamespace(allowed=True), None)),
    )
    monkeypatch.setattr(start, '_bind_registration_invite', AsyncMock(return_value=True))

    if flow == 'message':
        message = SimpleNamespace(from_user=SimpleNamespace(id=42), answer=AsyncMock(), bot=object())
        with pytest.raises(_AfterReferral):
            await start.complete_registration(message, state, db)
    else:
        callback = SimpleNamespace(
            from_user=SimpleNamespace(id=42),
            message=SimpleNamespace(answer=AsyncMock()),
            bot=object(),
        )
        with pytest.raises(_AfterReferral):
            await start.complete_registration_from_callback(callback, state, db)


@pytest.mark.parametrize('flow', ['message', 'callback'])
@pytest.mark.parametrize(
    ('age', 'attached'),
    [
        (timedelta(days=30), False),
        (timedelta(minutes=10), True),
        (timedelta(seconds=30), True),
        (timedelta(minutes=10, seconds=1), False),
    ],
)
async def test_existing_user_completion_respects_window(monkeypatch, flow, age, attached):
    """Обе ветки завершения регистрации подчиняются тому же окну, что и /start."""
    user = _completion_user(NOW - age)

    await _run_existing_user_completion(flow, user, monkeypatch)

    assert (user.referred_by_id == 77) is attached
