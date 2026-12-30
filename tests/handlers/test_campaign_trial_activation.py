"""Бесплатный Telegram-триал: срок кампании и учёт заработанных реферальных дней."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import func, select

import app.database.crud.subscription as subscription_crud
import app.handlers.subscription.purchase as purchase_module
from app.config import settings
from app.database.crud.subscription import (
    add_reward_days,
    create_trial_subscription,
    extend_subscription,
    get_trial_carry_over_delta,
)
from app.database.models import (
    AdvertisingCampaign,
    AdvertisingCampaignRegistration,
    Base,
    ReferralEarning,
    ReferralRewardType,
    ServerSquad,
    Subscription,
    SubscriptionStatus,
    Tariff,
    User,
)
from app.handlers import start
from app.handlers.subscription import tariff_purchase
from app.handlers.subscription.purchase import activate_trial, show_trial_offer
from app.localization.texts import get_texts
from app.services import referral_service
from app.services.referral_purchase_service import register_first_purchase
from app.services.referral_reward_service import (
    REASON_CONNECTION_BONUS,
    REASON_FIRST_PURCHASE,
    REASON_FIRST_PURCHASE_REFEREE,
    REASON_REGISTRATION_DAYS_ONLY,
)
from app.services.trial_activation_service import (
    get_effective_trial_days_from_db,
    resolve_bot_trial_days,
)
from app.utils.timezone import format_local_datetime
from tests.fixtures.sqlite_memory import memory_session


TABLES = list(Base.metadata.sorted_tables)
NOW = datetime(2026, 12, 31, 12, tzinfo=UTC)


class _Stop(BaseException):
    pass


class _State:
    def __init__(self, data: dict | None = None):
        self.data = dict(data or {})
        self.state = None

    async def get_data(self):
        return dict(self.data)

    async def update_data(self, **kwargs):
        self.data.update(kwargs)

    async def set_data(self, data):
        self.data = dict(data)

    async def set_state(self, state):
        self.state = state

    async def clear(self):
        self.state = None
        self.data = {}


class _Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW


def _texts():
    texts = MagicMock()
    texts.t.side_effect = lambda key, default, **kwargs: default
    texts.TRIAL_ACTIVATED = '✅ Триал активирован'
    texts.TRIAL_AVAILABLE = '🎁 Триал {days} дн. | {traffic} | {devices} | {server_name}'
    texts.ERROR = 'ERROR'
    texts.BACK = 'Назад'
    texts.format_traffic.side_effect = lambda value: f'{value} GB'
    return texts


def _enable_days_only(monkeypatch, *, trial_days: int = 3, bonus_days: int = 3) -> None:
    monkeypatch.setattr(settings, 'REFERRAL_PROGRAM_ENABLED', True)
    monkeypatch.setattr(settings, 'REFERRAL_REWARD_SCHEME', 'days_only')
    monkeypatch.setattr(settings, 'REFERRAL_TRIAL_BONUS_DAYS', bonus_days)
    monkeypatch.setattr(settings, 'TRIAL_DURATION_DAYS', trial_days)
    monkeypatch.setattr(settings, 'TRIAL_DISABLED_FOR', 'none')
    monkeypatch.setattr(settings, 'TRIAL_PAYMENT_ENABLED', False)
    monkeypatch.setattr(settings, 'TRIAL_ACTIVATION_PRICE', 0)
    monkeypatch.setattr(type(settings), 'is_tariffs_mode', lambda self: False)
    monkeypatch.setattr(type(settings), 'is_devices_selection_enabled', lambda self: True)
    monkeypatch.setattr(type(settings), 'should_hide_subscription_link', lambda self: False)


def _user(user_id: int = 1, telegram_id: int | None = None, **overrides) -> User:
    values = {
        'id': user_id,
        'telegram_id': 1000 + user_id if telegram_id is None else telegram_id,
        'first_name': f'U{user_id}',
        'language': 'ru',
        'balance_kopeks': 0,
        'referred_by_id': None,
        'created_at': NOW,
    }
    values.update(overrides)
    return User(**values)


def _tariff_row() -> Tariff:
    return Tariff(
        id=1,
        name='Test',
        description='',
        is_active=True,
        traffic_limit_gb=50,
        device_limit=1,
        allowed_squads=['squad-x'],
        period_prices={'30': 10_000},
        display_order=1,
    )


def _trial_tariff_row() -> Tariff:
    return Tariff(
        id=7,
        name='Триальный тариф',
        description='',
        is_active=False,
        is_trial_available=True,
        trial_duration_days=5,
        traffic_limit_gb=77,
        device_limit=5,
        allowed_squads=['squad-tariff'],
        period_prices={'30': 10_000},
        display_order=1,
    )


def _server_squad_row() -> ServerSquad:
    return ServerSquad(
        id=1,
        squad_uuid='squad-tariff',
        display_name='Тарифный сервер',
        is_available=True,
        is_trial_eligible=True,
    )


def _campaign(campaign_id: int = 1, *, days: int = 6) -> AdvertisingCampaign:
    return AdvertisingCampaign(
        id=campaign_id,
        name='main',
        start_parameter=f'camp{campaign_id}',
        bonus_type='none',
        subscription_duration_days=days,
        is_active=True,
        subscription_squads=[],
    )


def _callback() -> MagicMock:
    callback = MagicMock()
    callback.data = 'trial_activate'
    callback.message = MagicMock()
    callback.message.edit_text = AsyncMock()
    callback.answer = AsyncMock()
    callback.bot.get_me = AsyncMock(return_value=SimpleNamespace(username='bot'))
    return callback


def _patch_activation_downstream(monkeypatch) -> AsyncMock:
    created = AsyncMock()
    monkeypatch.setattr(purchase_module, 'get_texts', lambda language: _texts())
    monkeypatch.setattr(
        'app.database.crud.server_squad.get_random_trial_squad_uuid',
        AsyncMock(return_value='squad-uuid'),
    )
    monkeypatch.setattr(purchase_module, 'create_trial_subscription', created)
    monkeypatch.setattr(
        purchase_module,
        'charge_trial_activation_if_required',
        AsyncMock(return_value=0),
    )
    monkeypatch.setattr(purchase_module, 'SubscriptionService', MagicMock())
    monkeypatch.setattr(purchase_module, 'AdminNotificationService', MagicMock())
    monkeypatch.setattr(purchase_module, 'get_display_subscription_link', lambda subscription: None)
    monkeypatch.setattr(purchase_module, 'get_back_keyboard', lambda language: MagicMock())
    service = purchase_module.SubscriptionService.return_value
    service.create_remnawave_user = AsyncMock(return_value=MagicMock())
    notify = purchase_module.AdminNotificationService.return_value
    notify.send_trial_activation_notification = AsyncMock()
    return created


def _created_subscription_stub() -> MagicMock:
    subscription = MagicMock()
    subscription.id = 1
    return subscription


def _freeze_crud_clock(monkeypatch) -> None:
    monkeypatch.setattr(subscription_crud, 'datetime', _Clock)


async def _activate_real_trial(monkeypatch, db, source: str, *, user_id: int = 1):
    """Реальная активация бесплатного триала из одного из трёх источников."""
    if source == 'referral':
        db.add(_user(900 + user_id))
        user = _user(user_id, referred_by_id=900 + user_id)
    elif source == 'campaign':
        user = _user(user_id)
        campaign_id = 800 + user_id
        db.add(_campaign(campaign_id, days=6))
        db.add(
            AdvertisingCampaignRegistration(
                campaign_id=campaign_id,
                user_id=user_id,
                bonus_type='none',
                subscription_duration_days=6,
                created_at=NOW,
            )
        )
    else:
        user = _user(user_id)
    db.add(user)
    await db.commit()
    await db.refresh(user, ['subscriptions'])

    _patch_activation_downstream(monkeypatch)
    monkeypatch.setattr(purchase_module, 'create_trial_subscription', create_trial_subscription)
    await activate_trial(_callback(), user, db)
    await db.refresh(user, ['subscriptions'])
    trial = await db.scalar(select(Subscription).where(Subscription.user_id == user.id))
    assert trial is not None
    return user, trial


@pytest.mark.asyncio
async def test_bot_trial_days(monkeypatch):
    """base 3: обычный 3, приглашённый 6, кампания 6/10; всё поверх 3 дней."""
    _enable_days_only(monkeypatch, trial_days=3, bonus_days=3)
    async with memory_session(monkeypatch, TABLES) as db:
        direct = _user(1)
        referred = _user(2, referred_by_id=1)
        campaign6 = _user(3)
        campaign10 = _user(4)
        db.add_all([direct, referred, campaign6, campaign10, _campaign(1, days=6), _campaign(2, days=10)])
        db.add_all(
            [
                AdvertisingCampaignRegistration(
                    campaign_id=1,
                    user_id=campaign6.id,
                    bonus_type='none',
                    subscription_duration_days=6,
                    created_at=NOW,
                ),
                AdvertisingCampaignRegistration(
                    campaign_id=2,
                    user_id=campaign10.id,
                    bonus_type='none',
                    subscription_duration_days=10,
                    created_at=NOW,
                ),
            ]
        )
        await db.commit()

        assert await resolve_bot_trial_days(db, direct, 3) == 3
        assert await resolve_bot_trial_days(db, referred, 3) == 6
        assert await resolve_bot_trial_days(db, campaign6, 3) == 6
        assert await resolve_bot_trial_days(db, campaign10, 3) == 10
        # Сроки кампании не меняют глобальный/реферальный резолвер.
        assert await get_effective_trial_days_from_db(db, referred) == 6


@pytest.mark.asyncio
async def test_invitee_screen_keeps_standard_bonus_not_campaign_days(monkeypatch):
    """Экран приглашённого без кампании остаётся 3+3, а не 10 дней кампании."""
    _enable_days_only(monkeypatch, trial_days=3, bonus_days=3)
    async with memory_session(monkeypatch, TABLES) as db:
        campaign_user = _user(1)
        invitee = _user(2, referred_by_id=1)
        db.add_all([campaign_user, invitee, _campaign(1, days=10)])
        db.add(
            AdvertisingCampaignRegistration(
                campaign_id=1,
                user_id=campaign_user.id,
                bonus_type='none',
                subscription_duration_days=10,
                created_at=NOW,
            )
        )
        await db.commit()
        await db.refresh(campaign_user, ['subscriptions'])
        await db.refresh(invitee, ['subscriptions'])

        callback = _callback()
        monkeypatch.setattr(purchase_module, 'get_texts', lambda language: _texts())
        monkeypatch.setattr(purchase_module, 'get_trial_keyboard', lambda language: MagicMock())
        await show_trial_offer(callback, invitee, db)

        rendered = callback.message.edit_text.await_args.args[0]
        assert '6 дн.' in rendered
        assert '10 дн.' not in rendered


@pytest.mark.asyncio
async def test_pending_trial_respects_restriction(monkeypatch):
    """/start trial не создаёт подписку пользователю с restriction_subscription."""
    _enable_days_only(monkeypatch)
    monkeypatch.setattr('app.database.crud.tariff.get_trial_tariff', AsyncMock(return_value=None))
    monkeypatch.setattr(
        'app.database.crud.server_squad.get_random_trial_squad_uuid',
        AsyncMock(return_value='squad-uuid'),
    )
    created = AsyncMock(return_value=SimpleNamespace(id=1))
    monkeypatch.setattr('app.database.crud.subscription.create_trial_subscription', created)
    monkeypatch.setattr(
        'app.services.trial_activation_service.resolve_bot_trial_days',
        AsyncMock(return_value=3),
    )
    monkeypatch.setattr(start, 'SubscriptionService', MagicMock())
    start.SubscriptionService.return_value.is_configured = False

    user = SimpleNamespace(
        id=1,
        telegram_id=1001,
        language='ru',
        auth_type='telegram',
        restriction_subscription=True,
        is_trial_already_used=lambda: False,
    )
    answer = AsyncMock()
    await start._activate_pending_trial(
        MagicMock(), _State({'pending_trial': True}), user, answer, bot=None
    )

    created.assert_not_awaited()
    answer.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'case',
    ['disabled', 'restricted', 'already_used'],
)
async def test_unavailable_trial_does_not_create_subscription(monkeypatch, case):
    _enable_days_only(monkeypatch)
    if case == 'disabled':
        monkeypatch.setattr(settings, 'TRIAL_DURATION_DAYS', 0)

    user = SimpleNamespace(
        id=1,
        telegram_id=1001,
        language='ru',
        auth_type='telegram',
        restriction_subscription=(case == 'restricted'),
        is_trial_already_used=lambda: case == 'already_used',
    )
    callback = _callback()
    db = MagicMock()
    created = AsyncMock()

    with (
        patch.object(purchase_module, 'get_texts', return_value=_texts()),
        patch.object(purchase_module, 'create_trial_subscription', created),
        patch.object(purchase_module, 'get_back_keyboard', return_value=MagicMock()),
        patch.object(purchase_module, 'get_effective_trial_days'),
        patch.object(purchase_module, 'resolve_bot_trial_days'),
        patch.object(type(settings), 'get_support_contact_url', lambda self: None),
    ):
        await activate_trial(callback, user, db)

    created.assert_not_awaited()


@pytest.mark.asyncio
async def test_same_tariff_all_bot_entrypoints(monkeypatch):
    """activate_trial, /start trial и карточка предложения берут один триальный тариф."""
    _enable_days_only(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_tariffs_mode', lambda self: True)
    monkeypatch.setattr(settings, 'TRIAL_TRAFFIC_LIMIT_GB', 11)
    monkeypatch.setattr(settings, 'TRIAL_DEVICE_LIMIT', 2)
    monkeypatch.setattr(referral_service, 'clear_pending_campaign', AsyncMock())
    async with memory_session(monkeypatch, TABLES) as db:
        users = [_user(i) for i in range(1, 5)]
        db.add_all(users)
        db.add_all([_campaign(1, days=6), _trial_tariff_row(), _server_squad_row()])
        await db.commit()

        # Регистрация в кампании не запускает триал сама.
        for index in (1, 3):
            assert await start._apply_campaign_bonus_if_needed(
                db, users[index], {'campaign_id': 1}, get_texts('ru')
            ) is None
        assert await db.scalar(select(func.count(Subscription.id))) == 0
        for item in users:
            await db.refresh(item, ['subscriptions'])

        monkeypatch.setattr(purchase_module, 'get_texts', lambda language: _texts())
        monkeypatch.setattr(purchase_module, 'get_trial_keyboard', lambda language: MagicMock())
        ordinary_offer_callback = _callback()
        await show_trial_offer(ordinary_offer_callback, users[0], db)
        ordinary_offer = ordinary_offer_callback.message.edit_text.await_args.args[0]
        campaign_offer_callback = _callback()
        await show_trial_offer(campaign_offer_callback, users[1], db)
        campaign_offer = campaign_offer_callback.message.edit_text.await_args.args[0]
        assert ordinary_offer == '🎁 Триал 5 дн. | 77 GB | 5 | Тарифный сервер'
        assert campaign_offer == '🎁 Триал 6 дн. | 77 GB | 5 | Тарифный сервер'

        expected = {
            'duration_days': 5,
            'device_limit': 5,
            'traffic_limit_gb': 77,
            'connected_squads': ['squad-tariff'],
            'tariff_id': 7,
            'trial_referral_days': 0,
        }
        generated = _created_subscription_stub()
        created = _patch_activation_downstream(monkeypatch)
        created.return_value = generated
        ordinary_callback = _callback()
        await activate_trial(ordinary_callback, users[0], db)
        ordinary = created.await_args.kwargs
        campaign_callback = _callback()
        await activate_trial(campaign_callback, users[1], db)
        campaign = created.await_args.kwargs
        assert ordinary == expected
        assert campaign == {**expected, 'duration_days': 6}

        pending_created = AsyncMock(return_value=generated)
        monkeypatch.setattr('app.database.crud.subscription.create_trial_subscription', pending_created)
        monkeypatch.setattr(start, 'SubscriptionService', MagicMock())
        start.SubscriptionService.return_value.is_configured = False

        def options(kwargs):
            return {key: value for key, value in kwargs.items() if key not in ('db', 'user_id')}

        await start._activate_pending_trial(
            db, _State({'pending_trial': True}), users[2], AsyncMock(), bot=None
        )
        pending_ordinary = options(pending_created.await_args.kwargs)
        await start._activate_pending_trial(
            db, _State({'pending_trial': True}), users[3], AsyncMock(), bot=None
        )
        pending_campaign = options(pending_created.await_args.kwargs)
        assert pending_ordinary == expected
        assert pending_campaign == {**expected, 'duration_days': 6}


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['direct', 'referral', 'campaign'])
async def test_initial_free_trial_has_no_referral_tail(monkeypatch, source):
    """До начислений за друзей: база=конец, учтено 0 секунд, к переносу 0."""
    _enable_days_only(monkeypatch)
    _freeze_crud_clock(monkeypatch)
    expected_initial_days = {'direct': 3, 'referral': 6, 'campaign': 6}[source]
    async with memory_session(monkeypatch, TABLES) as db:
        _, trial = await _activate_real_trial(monkeypatch, db, source)

        assert trial.start_date == NOW
        assert trial.end_date == trial.start_date + timedelta(days=expected_initial_days)
        assert trial.base_trial_end_date == trial.end_date
        assert trial.trial_referral_seconds == 0
        assert get_trial_carry_over_delta(trial, NOW) == timedelta()

        earned = await add_reward_days(db, trial, 3)
        assert earned.trial_referral_seconds == 3 * 86400
        assert earned.end_date - earned.start_date == timedelta(days=expected_initial_days + 3)
        assert get_trial_carry_over_delta(earned, NOW) == timedelta(days=3)


def _pin_referral_pair(monkeypatch) -> None:
    _enable_days_only(monkeypatch)
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_PURCHASE_BONUS_DAYS', 3)
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_PURCHASE_REFEREE_DAYS', 0)
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_PURCHASE_REFERRER_DAYS', 3)
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_PURCHASE_MIN_PERIOD_DAYS', 30)
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_BONUS_DAYS', 1)
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_CAP_DAYS', 15)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('source', 'initial_days', 'expected_total_days'),
    [
        ('direct', 3, 6),
        ('referral', 6, 9),
        ('campaign', 6, 9),
    ],
)
async def test_invitee_earns_days_as_referrer(
    monkeypatch, source, initial_days, expected_total_days
):
    """Реально активированный триал (обычный, реферальный, кампанейский) получает дни за друга."""
    _pin_referral_pair(monkeypatch)
    _freeze_crud_clock(monkeypatch)
    async with memory_session(monkeypatch, TABLES) as db:
        db.add(_tariff_row())
        await db.commit()
        user, trial = await _activate_real_trial(monkeypatch, db, source, user_id=1)
        friend = _user(100, referred_by_id=user.id)
        db.add(friend)

        # Аванс за подключение уже оплачен и учтён в триале пригласившего.
        previous_advance = 1
        db.add(
            ReferralEarning(
                user_id=user.id,
                referral_id=friend.id,
                amount_kopeks=0,
                reason=REASON_CONNECTION_BONUS,
                reward_type=ReferralRewardType.DAYS.value,
                level=1,
                days_granted=previous_advance,
                created_at=NOW,
            )
        )
        db.add(
            ReferralEarning(
                user_id=user.id,
                referral_id=friend.id,
                amount_kopeks=0,
                reason=REASON_REGISTRATION_DAYS_ONLY,
                reward_type=ReferralRewardType.DAYS.value,
                level=1,
                days_granted=0,
                created_at=NOW,
            )
        )
        await db.commit()
        await add_reward_days(db, trial, previous_advance)
        friend_sub = Subscription(
            id=20,
            user_id=friend.id,
            remnawave_short_id='sub20',
            status=SubscriptionStatus.ACTIVE.value,
            is_trial=False,
            start_date=NOW,
            end_date=NOW + timedelta(days=30),
            traffic_limit_gb=100,
            device_limit=1,
        )
        db.add(friend_sub)
        await db.commit()

        result = await register_first_purchase(
            db,
            referee_id=friend.id,
            subscription_id=20,
            duration_days=30,
            paid_amount_kopeks=10_000,
            source='test',
        )
        assert result.referrer_days == 2
        assert result.referrer_advance_days == 1

        refreshed = await db.get(Subscription, trial.id)
        assert refreshed.trial_referral_seconds == 3 * 86400
        assert refreshed.end_date - refreshed.start_date == timedelta(days=expected_total_days)
        assert refreshed.start_date == NOW
        assert refreshed.end_date == NOW + timedelta(days=initial_days + 3)
        assert get_trial_carry_over_delta(refreshed, NOW) == timedelta(days=3)

        result_purchase = await extend_subscription(db, refreshed, 30, tariff_id=1, traffic_limit_gb=50)
        assert result_purchase.is_trial is False
        assert result_purchase.end_date == NOW + timedelta(days=33)


@pytest.mark.asyncio
async def test_own_first_purchase_bonus_is_independent(monkeypatch):
    """После покупки свой бонус +10 добавляется отдельно от переноса заработанных дней."""
    _pin_referral_pair(monkeypatch)
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_PURCHASE_REFEREE_DAYS', 10)
    _freeze_crud_clock(monkeypatch)
    monkeypatch.setattr(referral_service, 'clear_pending_campaign', AsyncMock())
    async with memory_session(monkeypatch, TABLES) as db:
        referrer = _user(1)
        referee = _user(2, referred_by_id=1)
        db.add_all([referrer, referee, _tariff_row()])
        await db.commit()
        await db.refresh(referrer, ['subscriptions'])
        await db.refresh(referee, ['subscriptions'])

        _patch_activation_downstream(monkeypatch)
        monkeypatch.setattr(purchase_module, 'create_trial_subscription', create_trial_subscription)
        await activate_trial(_callback(), referrer, db)
        await activate_trial(_callback(), referee, db)
        referrer_trial = await db.scalar(select(Subscription).where(Subscription.user_id == 1))
        referee_trial = await db.scalar(select(Subscription).where(Subscription.user_id == 2))
        assert referrer_trial is not None and referee_trial is not None
        assert referee_trial.trial_referral_seconds == 0

        await add_reward_days(db, referee_trial, 3)
        converted = await extend_subscription(db, referee_trial, 30, tariff_id=1, traffic_limit_gb=50)
        assert converted.is_trial is False
        assert converted.end_date == NOW + timedelta(days=33)
        assert converted.trial_referral_seconds is None

        db.add(
            ReferralEarning(
                user_id=1,
                referral_id=2,
                amount_kopeks=0,
                reason=REASON_REGISTRATION_DAYS_ONLY,
                reward_type=ReferralRewardType.DAYS.value,
                level=1,
                days_granted=0,
                created_at=NOW,
            )
        )
        await db.commit()

        result = await register_first_purchase(
            db,
            referee_id=2,
            subscription_id=converted.id,
            duration_days=30,
            paid_amount_kopeks=10_000,
            source='test',
        )
        assert result.referee_days == 10
        assert result.referrer_days == 3

        await db.refresh(converted)
        await db.refresh(referrer_trial)
        # Свой бонус +10 добавлен в уже оплаченную подписку поверх 30 + 3 переноса.
        assert converted.is_trial is False
        assert converted.trial_referral_seconds is None
        assert converted.end_date == NOW + timedelta(days=43)
        # Бонус пригласившего независимо учтён в его живом триале.
        assert referrer_trial.trial_referral_seconds == 3 * 86400
        assert referrer_trial.end_date - referrer_trial.start_date == timedelta(days=6)
        rows = list((await db.execute(select(ReferralEarning))).scalars().all())
        reasons = {row.reason: row.days_granted for row in rows}
        assert reasons[REASON_FIRST_PURCHASE_REFEREE] == 10
        assert reasons[REASON_FIRST_PURCHASE] == 3


def _tariff() -> SimpleNamespace:
    return SimpleNamespace(
        id=42,
        name='Базовый',
        is_active=True,
        is_daily=False,
        device_limit=1,
        traffic_limit_gb=0,
        period_prices={'30': 10000},
        can_purchase_custom_days=MagicMock(return_value=False),
        can_purchase_custom_traffic=MagicMock(return_value=False),
    )


def _patch_tariff_screens(monkeypatch, subscription) -> None:
    from app.services.pricing_engine import pricing_engine

    monkeypatch.setattr(tariff_purchase, 'get_tariff_by_id', AsyncMock(return_value=_tariff()))
    monkeypatch.setattr(tariff_purchase, 'get_subscription_by_user_id', AsyncMock(return_value=subscription))
    monkeypatch.setattr(
        tariff_purchase,
        'get_subscription_by_id_for_user',
        AsyncMock(return_value=subscription),
    )
    monkeypatch.setattr(tariff_purchase, 'format_tariff_info_for_user', MagicMock(return_value='INFO'))
    monkeypatch.setattr(tariff_purchase, 'get_tariff_periods_keyboard', MagicMock(return_value='KB'))
    monkeypatch.setattr(
        tariff_purchase,
        'get_tariff_extend_confirm_keyboard',
        MagicMock(return_value='KB'),
    )
    monkeypatch.setattr(tariff_purchase, 'get_tariff_confirm_keyboard', MagicMock(return_value='KB'))
    monkeypatch.setattr(tariff_purchase, 'save_manual_quote', AsyncMock(return_value='abcdef1234567890'))
    monkeypatch.setattr(
        pricing_engine,
        'calculate_tariff_purchase_price',
        AsyncMock(
            return_value=SimpleNamespace(
                final_total=10_000,
                original_total=10_000,
                promo_group_discount=0,
                promo_offer_discount=0,
            )
        ),
    )
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)


async def _run_period_selection(monkeypatch, subscription) -> str:
    _patch_tariff_screens(monkeypatch, subscription)
    callback = SimpleNamespace(
        data='tariff_select:42',
        message=SimpleNamespace(edit_text=AsyncMock()),
        answer=AsyncMock(),
    )
    state = MagicMock()
    state.get_data = AsyncMock(return_value={})
    state.update_data = AsyncMock()
    await tariff_purchase._proceed_with_selected_tariff(
        callback,
        SimpleNamespace(id=1, language='ru'),
        AsyncMock(),
        state,
        42,
        skip_selection=True,
    )
    return callback.message.edit_text.await_args.args[0]


async def _run_confirmation(monkeypatch, subscription) -> str:
    _patch_tariff_screens(monkeypatch, subscription)
    callback = SimpleNamespace(
        data='tariff_period:42:30',
        message=SimpleNamespace(edit_text=AsyncMock()),
        answer=AsyncMock(),
    )
    state = MagicMock()
    state.update_data = AsyncMock()
    await tariff_purchase.select_tariff_period(
        callback,
        SimpleNamespace(id=1, language='ru', balance_kopeks=200_000),
        AsyncMock(),
        state,
    )
    return callback.message.edit_text.await_args.args[0]


@pytest.mark.asyncio
async def test_purchase_note_matches_earned_days(monkeypatch):
    """0 заработанных — без строки; 3 дня — строка на обоих экранах и дата с переносом."""
    _enable_days_only(monkeypatch)
    monkeypatch.setattr(settings, 'TRIAL_ADD_REMAINING_DAYS_TO_PAID', False)
    monkeypatch.setattr(settings, 'TARIFF_SWITCH_RESET_FREE_DAYS', False)
    async with memory_session(monkeypatch, TABLES) as db:
        user = _user(1)
        db.add_all([user, _campaign(1, days=6), _tariff_row()])
        await db.commit()

        zero = await create_trial_subscription(
            db, 1, duration_days=6, connected_squads=['squad-x'], tariff_id=1, trial_referral_days=0
        )
        assert tariff_purchase._format_referral_carry_over_note(zero, 'ru', now=datetime.now(UTC)) == ''
        period_zero = await _run_period_selection(monkeypatch, zero)
        confirm_zero = await _run_confirmation(monkeypatch, zero)
        assert 'Реферальные дни перенесутся' not in period_zero
        assert 'Реферальные дни перенесутся' not in confirm_zero

        await add_reward_days(db, zero, 3)
        await db.commit()
        trial = await db.get(Subscription, zero.id)
        before = datetime.now(UTC)
        period = await _run_period_selection(monkeypatch, trial)
        confirm = await _run_confirmation(monkeypatch, trial)
        after = datetime.now(UTC)
        quote = 'Реферальные дни перенесутся в основной тариф — 3 дня'
        assert quote in period
        assert quote in confirm
        expected = {
            format_local_datetime(moment + timedelta(days=33), '%d.%m.%Y')
            for moment in (before - timedelta(seconds=5), after + timedelta(seconds=5))
        }
        assert any(f'(До {date})' in confirm for date in expected), confirm


@pytest.mark.asyncio
async def test_less_than_day_remaining_hides_quote_but_still_counts(monkeypatch):
    """Остаток меньше суток не показывается в подписи, но входит в дату покупки."""
    _enable_days_only(monkeypatch)
    monkeypatch.setattr(settings, 'TRIAL_ADD_REMAINING_DAYS_TO_PAID', False)
    monkeypatch.setattr(settings, 'TARIFF_SWITCH_RESET_FREE_DAYS', False)
    fixed_now = datetime(2026, 11, 17, 12, 0, tzinfo=UTC)

    class _FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now

    monkeypatch.setattr(tariff_purchase, 'datetime', _FixedClock)
    async with memory_session(monkeypatch, TABLES) as db:
        db.add_all([_user(1), _tariff_row()])
        await db.commit()

        trial = await create_trial_subscription(
            db, 1, duration_days=6, connected_squads=['squad-x'], tariff_id=1, trial_referral_days=0
        )
        await add_reward_days(db, trial, 3)
        trial.end_date = fixed_now + timedelta(hours=12)
        await db.commit()
        refreshed = await db.get(Subscription, trial.id)
        assert tariff_purchase._format_referral_carry_over_note(refreshed, 'ru', now=fixed_now) == ''
        assert tariff_purchase._referral_carry_over_delta(refreshed, fixed_now) > timedelta(hours=11)
        period = await _run_period_selection(monkeypatch, refreshed)
        confirm = await _run_confirmation(monkeypatch, refreshed)
        assert 'Реферальные дни перенесутся' not in period
        assert 'Реферальные дни перенесутся' not in confirm
        expected_date = format_local_datetime(fixed_now + timedelta(days=30) + timedelta(hours=12), '%d.%m.%Y')
        assert f'(До {expected_date})' in confirm, confirm
