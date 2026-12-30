"""Снимок срока рекламного пробника и приоритет первого источника в Telegram.

Только сценарий новой кампании ``none`` с положительным сроком 1–730 дней.
Legacy ``none`` без срока и остальные типы бонусов должны вести себя как раньше.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm.attributes import set_committed_value

from app.database.models import (
    AdvertisingCampaign,
    AdvertisingCampaignRegistration,
    Base,
    Subscription,
    Transaction,
    User,
)
from app.handlers import start
from app.localization.texts import get_texts
from app.services import referral_service
from app.services.campaign_service import (
    AdvertisingCampaignService,
    get_registered_campaign_trial_days,
)
from tests.fixtures.sqlite_memory import memory_session


TABLES = list(Base.metadata.sorted_tables)
NOW = datetime(2026, 12, 31, 12, tzinfo=UTC)


class _Stop(BaseException):
    """Останавливаем обработчик сразу после проверяемой ветки."""


class _Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW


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


def _user(user_id: int = 1, telegram_id: int = 1001, **overrides) -> User:
    values = {
        'id': user_id,
        'telegram_id': telegram_id,
        'first_name': 'U',
        'username': None,
        'language': 'ru',
        'balance_kopeks': 0,
        'referred_by_id': None,
        'created_at': NOW,
    }
    values.update(overrides)
    return User(**values)


def _campaign(campaign_id: int = 1, slug: str = 'camp1', days: int | None = 6, **overrides) -> AdvertisingCampaign:
    values = {
        'id': campaign_id,
        'name': 'main',
        'start_parameter': slug,
        'bonus_type': 'none',
        'subscription_duration_days': days,
        'is_active': True,
        'subscription_squads': [],
    }
    values.update(overrides)
    return AdvertisingCampaign(**values)


async def _registrations(db, user_id: int = 1) -> list[AdvertisingCampaignRegistration]:
    result = await db.execute(
        select(AdvertisingCampaignRegistration).where(AdvertisingCampaignRegistration.user_id == user_id)
    )
    return list(result.scalars().all())


@pytest.mark.asyncio
async def test_registration_snapshots_days_and_is_silent(monkeypatch):
    monkeypatch.setattr(referral_service, 'clear_pending_campaign', AsyncMock())
    async with memory_session(monkeypatch, TABLES) as db:
        user = _user()
        campaign = _campaign()
        db.add_all([user, campaign])
        await db.commit()

        campaign_message = await start._apply_campaign_bonus_if_needed(
            db, user, {'campaign_id': campaign.id}, get_texts('ru')
        )

        assert campaign_message is None
        registrations = await _registrations(db)
        assert len(registrations) == 1
        reg = registrations[0]
        assert (reg.bonus_type, reg.subscription_duration_days) == ('none', 6)
        assert await get_registered_campaign_trial_days(db, user.id) == 6

        subs = await db.scalar(select(func.count(Subscription.id)).where(Subscription.user_id == user.id))
        transactions = await db.scalar(select(func.count(Transaction.id)).where(Transaction.user_id == user.id))
        await db.refresh(user)
        assert subs == 0
        assert transactions == 0
        assert not user.has_had_paid_subscription
        assert not user.has_made_first_topup


@pytest.mark.asyncio
async def test_legacy_none_without_days_has_no_snapshot(monkeypatch):
    monkeypatch.setattr(referral_service, 'clear_pending_campaign', AsyncMock())
    async with memory_session(monkeypatch, TABLES) as db:
        user = _user()
        campaign = _campaign(days=None)
        db.add_all([user, campaign])
        await db.commit()

        message = await start._apply_campaign_bonus_if_needed(db, user, {'campaign_id': campaign.id}, get_texts('ru'))

        assert message is None
        reg = (await _registrations(db))[0]
        assert (reg.bonus_type, reg.subscription_duration_days) == ('none', None)
        assert await get_registered_campaign_trial_days(db, user.id) is None


@pytest.mark.asyncio
async def test_first_registration_wins_over_type_and_out_of_range(monkeypatch):
    """Если первая регистрация пользователя — другой тип или срок вне 1–730, срок не берём."""
    async with memory_session(monkeypatch, TABLES) as db:
        user = _user()
        other_campaign_user = _user(user_id=2, telegram_id=1002)
        campaign = _campaign()
        camp2 = _campaign(campaign_id=2, slug='camp2', days=6)
        db.add_all([user, other_campaign_user, campaign, camp2])
        await db.commit()
        db.add_all(
            [
                AdvertisingCampaignRegistration(
                    id=1,
                    campaign_id=campaign.id,
                    user_id=user.id,
                    bonus_type='balance',
                    subscription_duration_days=6,
                ),
                AdvertisingCampaignRegistration(
                    id=2,
                    campaign_id=camp2.id,
                    user_id=user.id,
                    bonus_type='none',
                    subscription_duration_days=6,
                ),
                AdvertisingCampaignRegistration(
                    id=3,
                    campaign_id=campaign.id,
                    user_id=other_campaign_user.id,
                    bonus_type='none',
                    subscription_duration_days=731,
                ),
            ]
        )
        await db.commit()

        assert await get_registered_campaign_trial_days(db, user.id) is None
        assert await get_registered_campaign_trial_days(db, other_campaign_user.id) is None


@pytest.mark.asyncio
async def test_snapshot_survives_edit_disable_and_retry(monkeypatch):
    monkeypatch.setattr(referral_service, 'clear_pending_campaign', AsyncMock())
    async with memory_session(monkeypatch, TABLES) as db:
        user = _user()
        campaign = _campaign()
        second = _campaign(campaign_id=2, slug='camp2', days=10)
        db.add_all([user, campaign, second])
        await db.commit()

        await start._apply_campaign_bonus_if_needed(db, user, {'campaign_id': campaign.id}, get_texts('ru'))

        campaign.subscription_duration_days = 10
        campaign.is_active = False
        await db.commit()

        await start._apply_campaign_bonus_if_needed(db, user, {'campaign_id': campaign.id}, get_texts('ru'))
        await start._apply_campaign_bonus_if_needed(db, user, {'campaign_id': second.id}, get_texts('ru'))

        assert await get_registered_campaign_trial_days(db, user.id) == 6
        assert len(await _registrations(db)) == 1


def _patch_start_common(monkeypatch):
    monkeypatch.setattr(start, 'datetime', _Clock)
    monkeypatch.setattr(start, 'get_pending_payload_from_redis', AsyncMock(return_value=None))
    monkeypatch.setattr(
        start,
        '_evaluate_telegram_registration_access',
        AsyncMock(return_value=SimpleNamespace(allowed=True, reason=None)),
    )
    monkeypatch.setattr(start, 'find_phantom_user_by_username', AsyncMock(side_effect=_Stop))
    attach = AsyncMock()
    process = AsyncMock()
    monkeypatch.setattr(referral_service, 'attach_referrer_if_missing', attach)
    monkeypatch.setattr(start, 'process_referral_registration', process)
    monkeypatch.setattr(start, 'save_pending_referral', AsyncMock())
    return attach, process


@pytest.mark.asyncio
async def test_campaign_then_referral_within_window(monkeypatch):
    attach, process = _patch_start_common(monkeypatch)
    async with memory_session(monkeypatch, TABLES) as db:
        referrer = _user(user_id=77, telegram_id=77, referral_code='ref_partner')
        user = _user(username='u', status='active')
        campaign = _campaign()
        db.add_all([referrer, user, campaign])
        await db.commit()
        db.add(
            AdvertisingCampaignRegistration(
                campaign_id=campaign.id,
                user_id=user.id,
                bonus_type='none',
                subscription_duration_days=6,
            )
        )
        await db.commit()

        state = _State({'language': 'ru'})
        message = SimpleNamespace(
            text='/start ref_partner',
            from_user=SimpleNamespace(id=user.telegram_id, username='u', first_name='U', last_name=None),
            bot=object(),
            answer=AsyncMock(),
        )
        with pytest.raises(_Stop):
            await start.cmd_start(message, state, db, db_user=user)

        assert user.referred_by_id is None
        process.assert_not_awaited()
        attach.assert_not_awaited()


@pytest.mark.asyncio
async def test_campaign_then_referral_before_completion(monkeypatch):
    attach, process = _patch_start_common(monkeypatch)
    monkeypatch.setattr(start, 'get_user_by_referral_code', AsyncMock(return_value=SimpleNamespace(id=77)))
    get_user = AsyncMock(side_effect=[None, _Stop])
    monkeypatch.setattr(start, 'get_user_by_telegram_id', get_user)
    async with memory_session(monkeypatch, TABLES) as db:
        campaign = _campaign()
        db.add(campaign)
        await db.commit()

        state = _State({'campaign_id': campaign.id, 'language': 'ru'})
        message = SimpleNamespace(
            text='/start ref_partner',
            from_user=SimpleNamespace(id=1001, username=None, first_name='U', last_name=None),
            bot=object(),
            answer=AsyncMock(),
        )
        with pytest.raises(_Stop):
            await start.cmd_start(message, state, db)

        assert state.data['campaign_id'] == campaign.id
        assert 'referral_code' not in state.data
        assert 'referrer_id' not in state.data
        start.get_user_by_referral_code.assert_not_awaited()
        attach.assert_not_awaited()
        process.assert_not_awaited()


@pytest.mark.asyncio
async def test_referral_then_campaign(monkeypatch):
    attach, process = _patch_start_common(monkeypatch)
    get_user = AsyncMock(side_effect=[None, _Stop])
    monkeypatch.setattr(start, 'get_user_by_telegram_id', get_user)
    async with memory_session(monkeypatch, TABLES) as db:
        campaign = _campaign()
        db.add(campaign)
        await db.commit()

        state = _State({'referral_code': 'ref_partner', 'referrer_id': 77, 'language': 'ru'})
        message = SimpleNamespace(
            text='/start camp1',
            from_user=SimpleNamespace(id=1001, username=None, first_name='U', last_name=None),
            bot=object(),
            answer=AsyncMock(),
        )
        with pytest.raises(_Stop):
            await start.cmd_start(message, state, db)

        assert state.data['referral_code'] == 'ref_partner'
        assert state.data['referrer_id'] == 77
        assert 'campaign_id' not in state.data
        count = await db.scalar(select(func.count(AdvertisingCampaignRegistration.id)))
        assert count == 0
        attach.assert_not_awaited()
        process.assert_not_awaited()


@pytest.mark.asyncio
async def test_referral_then_campaign_keeps_referrer_after_registration(monkeypatch):
    attach, process = _patch_start_common(monkeypatch)
    async with memory_session(monkeypatch, TABLES) as db:
        user = _user(username='u', status='blocked', referred_by_id=77)
        campaign = _campaign()
        db.add_all([user, campaign])
        await db.commit()

        state = _State({'language': 'ru'})
        message = SimpleNamespace(
            text='/start camp1',
            from_user=SimpleNamespace(id=user.telegram_id, username='u', first_name='U', last_name=None),
            bot=object(),
            answer=AsyncMock(),
        )
        with pytest.raises(_Stop):
            await start.cmd_start(message, state, db, db_user=user)

        await db.refresh(user)
        assert user.referred_by_id == 77
        assert 'campaign_id' not in state.data
        assert await get_registered_campaign_trial_days(db, user.id) is None
        process.assert_not_awaited()


@pytest.mark.asyncio
async def test_late_referral_blocked_for_registered_campaign_trial(monkeypatch):
    attach, process = _patch_start_common(monkeypatch)
    async with memory_session(monkeypatch, TABLES) as db:
        user = _user(username='u', status='blocked')
        campaign = _campaign()
        db.add_all([user, campaign])
        await db.commit()
        db.add(
            AdvertisingCampaignRegistration(
                campaign_id=campaign.id,
                user_id=user.id,
                bonus_type='none',
                subscription_duration_days=6,
            )
        )
        await db.commit()

        db.commit = AsyncMock(side_effect=_Stop)
        state = _State({'referrer_id': 77, 'language': 'ru'})
        message = SimpleNamespace(
            from_user=SimpleNamespace(id=user.telegram_id, username='u', first_name='U', last_name=None),
            answer=AsyncMock(),
            bot=object(),
        )
        monkeypatch.setattr(start, 'get_user_by_telegram_id', AsyncMock(return_value=user))
        monkeypatch.setattr(
            start,
            '_prepare_telegram_completion_access',
            AsyncMock(return_value=(SimpleNamespace(allowed=True), None)),
        )
        monkeypatch.setattr(start, '_bind_registration_invite', AsyncMock(return_value=True))

        with pytest.raises(_Stop):
            await start.complete_registration(message, state, db)

        assert user.referred_by_id is None
        process.assert_not_awaited()


# --- Раунд 1: замечания #3–#10 -------------------------------------------


@pytest.mark.asyncio
async def test_common_service_call_does_not_snapshot_trial_days(monkeypatch):
    """#4: общий вызов (кабинет/лендинг) сохраняет прежнее поведение."""
    monkeypatch.setattr('app.services.campaign_service.SubscriptionService', lambda: SimpleNamespace())
    async with memory_session(monkeypatch, TABLES) as db:
        user = _user()
        campaign = _campaign()
        db.add_all([user, campaign])
        await db.commit()

        result = await AdvertisingCampaignService().apply_campaign_bonus(db, user, campaign)

        assert result.success is True
        reg = (await _registrations(db))[0]
        assert (reg.bonus_type, reg.subscription_duration_days) == ('none', None)
        assert await get_registered_campaign_trial_days(db, user.id) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('first_bonus_type', 'first_bonus_days'),
    [('balance', None), ('none', None)],
)
async def test_trial_not_recorded_after_other_first_registration(monkeypatch, first_bonus_type, first_bonus_days):
    """#5: любая первая регистрация закрывает вторую кампанию нового пробника."""
    monkeypatch.setattr(referral_service, 'clear_pending_campaign', AsyncMock())
    async with memory_session(monkeypatch, TABLES) as db:
        user = _user()
        old_campaign = _campaign(campaign_id=1, slug='oldcamp', bonus_type=first_bonus_type)
        new_campaign = _campaign(campaign_id=2, slug='newcamp', days=6)
        db.add_all([user, old_campaign, new_campaign])
        await db.commit()
        db.add(
            AdvertisingCampaignRegistration(
                campaign_id=old_campaign.id,
                user_id=user.id,
                bonus_type=first_bonus_type,
                subscription_duration_days=first_bonus_days,
            )
        )
        await db.commit()

        message = await start._apply_campaign_bonus_if_needed(
            db, user, {'campaign_id': new_campaign.id}, get_texts('ru')
        )

        assert message is None
        regs = await _registrations(db)
        assert len(regs) == 1
        assert regs[0].campaign_id == old_campaign.id
        assert await get_registered_campaign_trial_days(db, user.id) is None


@pytest.mark.asyncio
async def test_invalid_code_does_not_block_following_campaign(monkeypatch):
    """#6: неизвестный параметр не становится закреплённым реферальным источником."""
    attach, process = _patch_start_common(monkeypatch)
    monkeypatch.setattr(start, 'get_user_by_referral_code', AsyncMock(return_value=None))
    async with memory_session(monkeypatch, TABLES) as db:
        campaign = _campaign()
        db.add(campaign)
        await db.commit()
        state = _State({'language': 'ru'})
        first_message = SimpleNamespace(
            text='/start unknown_code',
            from_user=SimpleNamespace(id=1001, username=None, first_name='U', last_name=None),
            bot=object(),
            answer=AsyncMock(),
        )
        monkeypatch.setattr(start, 'get_user_by_telegram_id', AsyncMock(side_effect=[None, _Stop]))
        with pytest.raises(_Stop):
            await start.cmd_start(first_message, state, db)

        monkeypatch.setattr(start, 'get_user_by_telegram_id', AsyncMock(side_effect=[None, _Stop]))
        second_message = SimpleNamespace(
            text='/start camp1',
            from_user=SimpleNamespace(id=1001, username=None, first_name='U', last_name=None),
            bot=object(),
            answer=AsyncMock(),
        )
        with pytest.raises(_Stop):
            await start.cmd_start(second_message, state, db)

        assert state.data.get('campaign_id') == campaign.id
        attach.assert_not_awaited()
        process.assert_not_awaited()


@pytest.mark.asyncio
async def test_self_referral_does_not_block_following_campaign(monkeypatch):
    """#6: самоприглашение не считается подтверждённым пригласившим."""
    _patch_start_common(monkeypatch)
    async with memory_session(monkeypatch, TABLES) as db:
        user = _user(user_id=1, telegram_id=1001, referral_code='SELFREF', status='blocked')
        campaign = _campaign()
        db.add_all([user, campaign])
        await db.commit()
        monkeypatch.setattr(start, 'get_user_by_referral_code', AsyncMock(return_value=user))
        state = _State({'referral_code': 'SELFREF', 'language': 'ru'})
        message = SimpleNamespace(
            text='/start camp1',
            from_user=SimpleNamespace(id=1001, username='u', first_name='U', last_name=None),
            bot=object(),
            answer=AsyncMock(),
        )
        monkeypatch.setattr(start, 'find_phantom_user_by_username', AsyncMock(side_effect=_Stop))
        with pytest.raises(_Stop):
            await start.cmd_start(message, state, db, db_user=user)

        assert state.data.get('campaign_id') == campaign.id


async def _run_channel_payload(monkeypatch, db, state_data):
    state = _State({'language': 'ru', 'pending_start_payload': 'camp_payload', **state_data})
    query = SimpleNamespace(
        from_user=SimpleNamespace(id=1001),
        message=SimpleNamespace(delete=AsyncMock()),
        answer=AsyncMock(),
    )
    bot = object()
    monkeypatch.setattr(start.settings, 'SKIP_RULES_ACCEPT', True)
    monkeypatch.setattr(
        start.channel_subscription_service,
        'invalidate_user_cache',
        AsyncMock(),
    )
    monkeypatch.setattr(
        start.channel_subscription_service,
        'is_user_subscribed_to_all',
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(start, 'get_user_by_telegram_id', AsyncMock(return_value=None))
    monkeypatch.setattr(start, 'delete_pending_payload_from_redis', AsyncMock())
    monkeypatch.setattr(start, 'save_pending_campaign', AsyncMock())
    monkeypatch.setattr(start, 'complete_registration_from_callback', AsyncMock(side_effect=_Stop))
    with pytest.raises(_Stop):
        await start.required_sub_channel_check(query, bot, state, db)
    return state.data


@pytest.mark.asyncio
async def test_channel_restore_old_campaign_with_referrer_id(monkeypatch):
    """#7: для старого типа кампании восстановление payload работает как раньше."""
    async with memory_session(monkeypatch, TABLES) as db:
        campaign = _campaign(bonus_type='balance', days=None, slug='camp_payload')
        db.add(campaign)
        await db.commit()

        state_data = await _run_channel_payload(monkeypatch, db, {'referrer_id': 77})

        assert state_data.get('campaign_id') == campaign.id


@pytest.mark.asyncio
async def test_channel_restore_trial_conflicts_with_referrer_id(monkeypatch):
    """#7: только новая пробная кампания уступает уже подтверждённому рефереру."""
    async with memory_session(monkeypatch, TABLES) as db:
        campaign = _campaign(days=6, slug='camp_payload')
        db.add(campaign)
        await db.commit()

        state_data = await _run_channel_payload(monkeypatch, db, {'referrer_id': 77})

        assert 'campaign_id' not in state_data


@pytest.mark.asyncio
async def test_repeated_same_referral_code_allows_late_attach(monkeypatch):
    """Раунд 3: повторный /start тем же кодом не блокирует штатную позднюю привязку."""
    attach, process = _patch_start_common(monkeypatch)
    async with memory_session(monkeypatch, TABLES) as db:
        referrer = _user(user_id=77, telegram_id=77, referral_code='REF123')
        user = _user(username='u', status='blocked', created_at=NOW)
        db.add_all([referrer, user])
        await db.commit()

        async def fake_attach(db_arg, user_obj, *, referral_code, bot, source):
            assert referral_code == 'REF123'
            assert source == 'bot_start_retroactive'
            user_obj.referred_by_id = 77
            await db_arg.commit()
            return 77

        attach.side_effect = fake_attach
        state = _State({'language': 'ru', 'referral_code': 'REF123'})
        message = SimpleNamespace(
            text='/start REF123',
            from_user=SimpleNamespace(id=user.telegram_id, username='u', first_name='U', last_name=None),
            bot=object(),
            answer=AsyncMock(),
        )
        with pytest.raises(_Stop):
            await start.cmd_start(message, state, db, db_user=user)

        attach.assert_awaited_once()
        assert user.referred_by_id == 77
        process.assert_not_awaited()


@pytest.mark.asyncio
async def test_repeated_same_referral_code_does_not_bypass_check_error(monkeypatch):
    """Ошибка проверки по-прежнему запрещает позднюю привязку даже для того же кода."""
    attach, process = _patch_start_common(monkeypatch)
    monkeypatch.setattr(
        start,
        'get_registered_campaign_trial_days',
        AsyncMock(side_effect=RuntimeError('db check failed')),
    )
    async with memory_session(monkeypatch, TABLES) as db:
        referrer = _user(user_id=77, telegram_id=77, referral_code='REF123')
        user = _user(username='u', status='blocked', created_at=NOW)
        db.add_all([referrer, user])
        await db.commit()
        state = _State({'language': 'ru', 'referral_code': 'REF123'})
        message = SimpleNamespace(
            text='/start REF123',
            from_user=SimpleNamespace(id=user.telegram_id, username='u', first_name='U', last_name=None),
            bot=object(),
            answer=AsyncMock(),
        )
        with pytest.raises(_Stop):
            await start.cmd_start(message, state, db, db_user=user)

        attach.assert_not_awaited()
        assert user.referred_by_id is None
        process.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('flow', ['message', 'callback'])
async def test_deleted_restore_does_not_grant_campaign_trial(monkeypatch, flow):
    """Финал #1: восстановление DELETED не получает новый рекламный пробник."""
    process = AsyncMock()
    monkeypatch.setattr(start, 'process_referral_registration', process)
    async with memory_session(monkeypatch, TABLES) as db:
        user = _user(username='u', status='deleted', created_at=NOW)
        campaign = _campaign()
        db.add_all([user, campaign])
        await db.commit()

        await _run_completion_with_state(
            monkeypatch,
            flow,
            db,
            user,
            {'language': 'ru', 'campaign_id': campaign.id},
        )

        await db.refresh(user)
        assert user.status == 'active'
        assert await _registrations(db, user.id) == []
        process.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('flow', ['message', 'callback'])
async def test_deleted_restore_keeps_other_campaign_types(monkeypatch, flow):
    """Финал #1: восстановление DELETED не ломает прежние типы кампаний."""
    async with memory_session(monkeypatch, TABLES) as db:
        user = _user(username='u', status='deleted', created_at=NOW)
        campaign = _campaign(bonus_type='balance', days=None)
        campaign.balance_bonus_kopeks = 500
        db.add_all([user, campaign])
        await db.commit()

        await _run_completion_with_state(
            monkeypatch,
            flow,
            db,
            user,
            {'language': 'ru', 'campaign_id': campaign.id},
        )

        regs = await _registrations(db, user.id)
        assert len(regs) == 1
        assert regs[0].bonus_type == 'balance'


@pytest.mark.asyncio
@pytest.mark.parametrize('flow', ['message', 'callback'])
async def test_deleted_restore_race_status_becomes_active_does_not_grant_trial(monkeypatch, flow):
    """P2: смена DELETED→ACTIVE во время завершения не выдаёт рекламный пробник."""
    async with memory_session(monkeypatch, TABLES) as db:
        user = _user(
            username='u',
            status='deleted',
            created_at=NOW,
            balance_kopeks=1234,
            has_had_paid_subscription=True,
        )
        campaign = _campaign()
        db.add_all([user, campaign])
        await db.commit()

        original_resolve = start._resolve_registration_referrer_id

        async def racing_resolve(db_arg, existing_user_arg, data_arg):
            result = await original_resolve(db_arg, existing_user_arg, data_arg)
            existing_user_arg.status = 'active'
            return result

        monkeypatch.setattr(start, '_resolve_registration_referrer_id', racing_resolve)

        await _run_completion_with_state(
            monkeypatch,
            flow,
            db,
            user,
            {'language': 'ru', 'campaign_id': campaign.id},
        )

        await db.refresh(user)
        assert user.status == 'active'
        assert user.balance_kopeks == 1234
        assert user.has_had_paid_subscription is True
        assert await _registrations(db, user.id) == []


@pytest.mark.asyncio
async def test_stale_user_link_does_not_get_campaign_trial(monkeypatch):
    """#3: связь перечитывается под блокировкой перед записью пробника."""
    monkeypatch.setattr(referral_service, 'clear_pending_campaign', AsyncMock())
    async with memory_session(monkeypatch, TABLES) as db:
        referrer = _user(user_id=77, telegram_id=77, referral_code='REF77')
        user = _user(user_id=1, telegram_id=1001, referred_by_id=77)
        campaign = _campaign()
        db.add_all([referrer, user, campaign])
        await db.commit()
        # Имитируем устаревший ORM-объект: в памяти None, в БД уже 77.
        set_committed_value(user, 'referred_by_id', None)

        await start._apply_campaign_bonus_if_needed(db, user, {'campaign_id': campaign.id}, get_texts('ru'))

        assert await _registrations(db, user.id) == []


@pytest.mark.asyncio
async def test_late_referral_rechecks_trial_registration_under_lock(monkeypatch):
    """#3: поздняя привязка повторно проверяет регистрацию под блокировкой."""
    attach, process = _patch_start_common(monkeypatch)
    monkeypatch.setattr(start, 'get_user_by_referral_code', AsyncMock(return_value=SimpleNamespace(id=77)))
    monkeypatch.setattr(start, '_has_registered_campaign_trial', AsyncMock(return_value=False))
    async with memory_session(monkeypatch, TABLES) as db:
        referrer = _user(user_id=77, telegram_id=77, referral_code='ref_partner')
        user = _user(username='u', status='active')
        campaign = _campaign()
        db.add_all([referrer, user, campaign])
        await db.commit()
        db.add(
            AdvertisingCampaignRegistration(
                campaign_id=campaign.id,
                user_id=user.id,
                bonus_type='none',
                subscription_duration_days=6,
            )
        )
        await db.commit()

        state = _State({'language': 'ru'})
        message = SimpleNamespace(
            text='/start ref_partner',
            from_user=SimpleNamespace(id=user.telegram_id, username='u', first_name='U', last_name=None),
            bot=object(),
            answer=AsyncMock(),
        )
        with pytest.raises(_Stop):
            await start.cmd_start(message, state, db, db_user=user)

        assert user.referred_by_id is None
        attach.assert_not_awaited()
        process.assert_not_awaited()


@pytest.mark.asyncio
async def test_late_referral_check_error_blocks_binding(monkeypatch):
    """#9: ошибка проверки не разрешает спорную реферальную привязку."""
    attach, process = _patch_start_common(monkeypatch)
    monkeypatch.setattr(start, 'get_user_by_referral_code', AsyncMock(return_value=SimpleNamespace(id=77)))
    monkeypatch.setattr(
        start,
        'get_registered_campaign_trial_days',
        AsyncMock(side_effect=RuntimeError('db check failed')),
    )
    async with memory_session(monkeypatch, TABLES) as db:
        referrer = _user(user_id=77, telegram_id=77, referral_code='ref_partner')
        user = _user(username='u', status='active', created_at=NOW)
        db.add_all([referrer, user])
        await db.commit()
        state = _State({'language': 'ru'})
        message = SimpleNamespace(
            text='/start ref_partner',
            from_user=SimpleNamespace(id=user.telegram_id, username='u', first_name='U', last_name=None),
            bot=object(),
            answer=AsyncMock(),
        )
        with pytest.raises(_Stop):
            await start.cmd_start(message, state, db, db_user=user)

        assert user.referred_by_id is None
        attach.assert_not_awaited()
        process.assert_not_awaited()


@pytest.mark.asyncio
async def test_campaign_check_error_blocks_trial_binding(monkeypatch):
    """#9: ошибка проверки не разрешает запись рекламного пробника."""
    monkeypatch.setattr(referral_service, 'clear_pending_campaign', AsyncMock())
    async with memory_session(monkeypatch, TABLES) as db:
        user = _user()
        campaign = _campaign()
        db.add_all([user, campaign])
        await db.commit()
        monkeypatch.setattr(
            start,
            'get_registered_campaign_trial_days',
            AsyncMock(side_effect=RuntimeError('db check failed')),
        )

        result = await start._apply_campaign_bonus_if_needed(
            db, user, {'campaign_id': campaign.id}, get_texts('ru')
        )

        assert result is None
        assert await _registrations(db, user.id) == []


async def _run_completion_with_state(monkeypatch, flow, db, user, state_data):
    state = _State(state_data)
    sender = SimpleNamespace(id=user.telegram_id, username='u', first_name='U', last_name=None)
    if flow == 'message':
        event = SimpleNamespace(from_user=sender, answer=AsyncMock(), bot=object())
        complete = start.complete_registration
    else:
        event = SimpleNamespace(from_user=sender, message=SimpleNamespace(answer=AsyncMock()), bot=object())
        complete = start.complete_registration_from_callback
    monkeypatch.setattr(start, 'datetime', _Clock)
    monkeypatch.setattr(start, 'get_user_by_telegram_id', AsyncMock(return_value=user))
    monkeypatch.setattr(
        start,
        '_prepare_telegram_completion_access',
        AsyncMock(return_value=(SimpleNamespace(allowed=True), None)),
    )
    monkeypatch.setattr(start, '_bind_registration_invite', AsyncMock(return_value=True))
    monkeypatch.setattr(start, 'delete_pending_payload_from_redis', AsyncMock(side_effect=_Stop))
    with pytest.raises(_Stop):
        await complete(event, state, db)
    return state


@pytest.mark.asyncio
@pytest.mark.parametrize('flow', ['message', 'callback'])
async def test_completion_keeps_first_source_referral_over_campaign(monkeypatch, flow):
    """#10: оба завершения регистрации не смешивают реферал и рекламу."""
    process = AsyncMock()
    monkeypatch.setattr(start, 'process_referral_registration', process)
    async with memory_session(monkeypatch, TABLES) as db:
        referrer = _user(user_id=77, telegram_id=77, referral_code='ref_partner')
        user = _user(username='u', status='blocked', created_at=NOW)
        campaign = _campaign()
        db.add_all([referrer, user, campaign])
        await db.commit()
        monkeypatch.setattr(
            start,
            'get_user_by_referral_code',
            AsyncMock(return_value=referrer),
        )

        await _run_completion_with_state(
            monkeypatch,
            flow,
            db,
            user,
            {
                'language': 'ru',
                'referral_code': 'ref_partner',
                'referrer_id': referrer.id,
                'campaign_id': campaign.id,
            },
        )

        assert user.referred_by_id == referrer.id
        process.assert_awaited_once()
        assert await _registrations(db, user.id) == []


@pytest.mark.asyncio
@pytest.mark.parametrize('flow', ['message', 'callback'])
async def test_completion_blocks_late_referral_after_campaign_trial(monkeypatch, flow):
    """#10: валидный реферер не привязывается после рекламного пробника (оба flow)."""
    process = AsyncMock()
    monkeypatch.setattr(start, 'process_referral_registration', process)
    async with memory_session(monkeypatch, TABLES) as db:
        referrer = _user(user_id=77, telegram_id=77, referral_code='ref_partner')
        user = _user(username='u', status='blocked', created_at=NOW)
        campaign = _campaign()
        db.add_all([referrer, user, campaign])
        await db.commit()
        db.add(
            AdvertisingCampaignRegistration(
                campaign_id=campaign.id,
                user_id=user.id,
                bonus_type='none',
                subscription_duration_days=6,
            )
        )
        await db.commit()
        monkeypatch.setattr(
            start,
            'get_user_by_referral_code',
            AsyncMock(return_value=referrer),
        )

        await _run_completion_with_state(
            monkeypatch,
            flow,
            db,
            user,
            {'language': 'ru', 'referral_code': 'ref_partner', 'referrer_id': referrer.id},
        )

        assert user.referred_by_id is None
        process.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('flow', ['message', 'callback'])
async def test_ad_user_can_still_invite_friend(monkeypatch, flow):
    """#10: рекламный пользователь регистрирует друга без предварительной связи."""
    process = AsyncMock()
    monkeypatch.setattr(start, 'process_referral_registration', process)
    async with memory_session(monkeypatch, TABLES) as db:
        ad_user = _user(user_id=77, telegram_id=77, referral_code='ADREF', username='ad')
        friend = _user(user_id=1, telegram_id=1001, referred_by_id=None, username='f', status='blocked')
        campaign = _campaign()
        db.add_all([ad_user, friend, campaign])
        await db.commit()
        db.add(
            AdvertisingCampaignRegistration(
                campaign_id=campaign.id,
                user_id=ad_user.id,
                bonus_type='none',
                subscription_duration_days=6,
            )
        )
        await db.commit()
        assert friend.referred_by_id is None

        await _run_completion_with_state(
            monkeypatch,
            flow,
            db,
            friend,
            {'language': 'ru', 'referrer_id': ad_user.id},
        )

        await db.refresh(friend)
        assert friend.referred_by_id == ad_user.id
        process.assert_awaited_once()
        assert process.await_args.args[1:3] == (friend.id, ad_user.id)
        await db.refresh(ad_user)
        assert ad_user.has_made_first_topup is False
        assert ad_user.has_had_paid_subscription is False


@pytest.mark.asyncio
async def test_valid_referral_unknown_param_then_campaign_keeps_first_source(monkeypatch):
    """#6: последовательность из трёх /start не теряет первый валидный реферер."""
    attach, process = _patch_start_common(monkeypatch)
    save_pending = AsyncMock()
    monkeypatch.setattr(start, 'save_pending_referral', save_pending)
    monkeypatch.setattr(start, 'save_pending_campaign', AsyncMock())
    async with memory_session(monkeypatch, TABLES) as db:
        referrer = _user(user_id=77, telegram_id=77, referral_code='REF123')
        campaign = _campaign()
        db.add_all([referrer, campaign])
        await db.commit()
        state = _State({'language': 'ru'})

        first_message = SimpleNamespace(
            text='/start REF123',
            from_user=SimpleNamespace(id=1001, username=None, first_name='U', last_name=None),
            bot=object(),
            answer=AsyncMock(),
        )
        monkeypatch.setattr(start, 'get_user_by_telegram_id', AsyncMock(side_effect=[None, _Stop]))
        with pytest.raises(_Stop):
            await start.cmd_start(first_message, state, db)
        assert state.data.get('referral_code') == 'REF123'
        save_pending.assert_awaited_once_with(1001, 'REF123', 77)

        second_message = SimpleNamespace(
            text='/start unknown_param',
            from_user=SimpleNamespace(id=1001, username=None, first_name='U', last_name=None),
            bot=object(),
            answer=AsyncMock(),
        )
        monkeypatch.setattr(start, 'get_user_by_telegram_id', AsyncMock(side_effect=[None, _Stop]))
        with pytest.raises(_Stop):
            await start.cmd_start(second_message, state, db)
        assert state.data.get('referral_code') == 'REF123'
        assert save_pending.await_count == 1

        third_message = SimpleNamespace(
            text='/start camp1',
            from_user=SimpleNamespace(id=1001, username=None, first_name='U', last_name=None),
            bot=object(),
            answer=AsyncMock(),
        )
        monkeypatch.setattr(start, 'get_user_by_telegram_id', AsyncMock(side_effect=[None, _Stop]))
        with pytest.raises(_Stop):
            await start.cmd_start(third_message, state, db)
        assert 'campaign_id' not in state.data
        assert state.data.get('referral_code') == 'REF123'
        attach.assert_not_awaited()
        process.assert_not_awaited()


@pytest.mark.asyncio
async def test_existing_campaign_lookup_error_blocks_competing_referral(monkeypatch):
    """#9: ошибка определения сохранённой кампании не пускает реферала в FSM/Redis."""
    attach, process = _patch_start_common(monkeypatch)
    save_pending = AsyncMock()
    monkeypatch.setattr(start, 'save_pending_referral', save_pending)
    async with memory_session(monkeypatch, TABLES) as db:
        referrer = _user(user_id=77, telegram_id=77, referral_code='REF123')
        campaign = _campaign()
        db.add_all([referrer, campaign])
        await db.commit()
        monkeypatch.setattr(
            start,
            'get_campaign_by_id',
            AsyncMock(side_effect=RuntimeError('campaign lookup failed')),
        )
        monkeypatch.setattr(start, 'get_campaign_by_start_parameter', AsyncMock(return_value=None))
        state = _State({'campaign_id': campaign.id, 'language': 'ru'})
        message = SimpleNamespace(
            text='/start REF123',
            from_user=SimpleNamespace(id=1001, username=None, first_name='U', last_name=None),
            bot=object(),
            answer=AsyncMock(),
        )
        monkeypatch.setattr(start, 'get_user_by_telegram_id', AsyncMock(side_effect=[None, _Stop]))
        with pytest.raises(_Stop):
            await start.cmd_start(message, state, db)

        assert state.data.get('campaign_id') == campaign.id
        assert 'referral_code' not in state.data
        assert 'referrer_id' not in state.data
        save_pending.assert_not_awaited()
        attach.assert_not_awaited()
        process.assert_not_awaited()


@pytest.mark.asyncio
async def test_campaign_trial_lock_refresh_write_order(monkeypatch):
    """#10: FOR UPDATE → refresh → чтение регистрации → запись в одной транзакции."""
    import app.services.campaign_service as campaign_service_module

    monkeypatch.setattr(campaign_service_module, 'SubscriptionService', lambda: SimpleNamespace())
    async with memory_session(monkeypatch, TABLES) as db:
        user = _user()
        campaign = _campaign()
        db.add_all([user, campaign])
        await db.commit()

        events: list[tuple] = []
        orig_execute = db.execute
        orig_refresh = db.refresh
        orig_commit = db.commit
        orig_record = campaign_service_module.record_campaign_registration

        async def tracked_execute(statement, *args, **kwargs):
            is_lock = getattr(statement, '_for_update_arg', None) is not None
            events.append(('execute', is_lock, str(statement).lower()))
            return await orig_execute(statement, *args, **kwargs)

        async def tracked_refresh(obj, *args, **kwargs):
            events.append(('refresh', getattr(obj, 'id', None)))
            return await orig_refresh(obj, *args, **kwargs)

        async def tracked_commit():
            events.append(('commit',))
            return await orig_commit()

        async def tracked_record(*args, **kwargs):
            events.append(('write',))
            return await orig_record(*args, **kwargs)

        monkeypatch.setattr(db, 'execute', tracked_execute)
        monkeypatch.setattr(db, 'refresh', tracked_refresh)
        monkeypatch.setattr(db, 'commit', tracked_commit)
        monkeypatch.setattr(campaign_service_module, 'record_campaign_registration', tracked_record)

        await campaign_service_module.AdvertisingCampaignService()._apply_none_bonus(
            db, user, campaign, telegram_campaign_trial=True
        )

        lock_idx = next(
            i for i, e in enumerate(events) if e[0] == 'execute' and e[1] and 'users' in e[2]
        )
        refresh_idx = next(
            i for i, e in enumerate(events) if i > lock_idx and e[0] == 'refresh'
        )
        reg_idx = next(
            i
            for i, e in enumerate(events)
            if i > refresh_idx
            and e[0] == 'execute'
            and not e[1]
            and 'advertising_campaign_registrations' in e[2]
        )
        write_idx = next(i for i, e in enumerate(events) if e[0] == 'write')
        assert lock_idx < refresh_idx < reg_idx < write_idx
        assert not any(e[0] == 'commit' for e in events[lock_idx:write_idx])
        await db.refresh(user)


@pytest.mark.asyncio
async def test_late_referral_lock_recheck_write_order(monkeypatch):
    """#10: поздняя привязка берёт тот же FOR UPDATE и перечитывает регистрацию до записи."""
    attach, process = _patch_start_common(monkeypatch)
    async with memory_session(monkeypatch, TABLES) as db:
        referrer = _user(user_id=77, telegram_id=77, referral_code='ref_partner')
        user = _user(username='u', status='active', created_at=NOW)
        db.add_all([referrer, user])
        await db.commit()

        events: list[tuple] = []
        orig_execute = db.execute
        orig_refresh = db.refresh
        orig_commit = db.commit

        async def tracked_execute(statement, *args, **kwargs):
            is_lock = getattr(statement, '_for_update_arg', None) is not None
            events.append(('execute', is_lock, str(statement).lower()))
            return await orig_execute(statement, *args, **kwargs)

        async def tracked_refresh(obj, *args, **kwargs):
            events.append(('refresh', getattr(obj, 'id', None)))
            return await orig_refresh(obj, *args, **kwargs)

        async def tracked_commit():
            events.append(('commit',))
            return await orig_commit()

        async def tracked_attach(*args, **kwargs):
            events.append(('write',))
            return 77

        attach.side_effect = tracked_attach
        monkeypatch.setattr(db, 'execute', tracked_execute)
        monkeypatch.setattr(db, 'refresh', tracked_refresh)
        monkeypatch.setattr(db, 'commit', tracked_commit)

        state = _State({'language': 'ru'})
        message = SimpleNamespace(
            text='/start ref_partner',
            from_user=SimpleNamespace(id=user.telegram_id, username='u', first_name='U', last_name=None),
            bot=object(),
            answer=AsyncMock(),
        )
        with pytest.raises(_Stop):
            await start.cmd_start(message, state, db, db_user=user)

        lock_idx = next(
            i for i, e in enumerate(events) if e[0] == 'execute' and e[1] and 'users' in e[2]
        )
        refresh_idx = next(
            i for i, e in enumerate(events) if i > lock_idx and e[0] == 'refresh'
        )
        reg_idx = next(
            i
            for i, e in enumerate(events)
            if i > refresh_idx
            and e[0] == 'execute'
            and not e[1]
            and 'advertising_campaign_registrations' in e[2]
        )
        write_idx = next(i for i, e in enumerate(events) if e[0] == 'write')
        assert lock_idx < refresh_idx < reg_idx < write_idx
        assert not any(e[0] == 'commit' for e in events[lock_idx:write_idx])
        process.assert_not_awaited()


@pytest.mark.asyncio
async def test_redis_pending_campaign_restored_without_partner_for_trial(monkeypatch):
    """#10: отложенный payload из Redis восстанавливает новую кампанию без партнёра."""
    _patch_start_common(monkeypatch)
    monkeypatch.setattr(start, 'get_pending_payload_from_redis', AsyncMock(return_value='camp1'))
    monkeypatch.setattr(start, 'save_pending_campaign', AsyncMock())
    async with memory_session(monkeypatch, TABLES) as db:
        partner = _user(user_id=77, telegram_id=77, referral_code='P77')
        campaign = _campaign(partner_user_id=77)
        db.add_all([partner, campaign])
        await db.commit()
        state = _State({'language': 'ru'})
        message = SimpleNamespace(
            text='/start',
            from_user=SimpleNamespace(id=1001, username=None, first_name='U', last_name=None),
            bot=object(),
            answer=AsyncMock(),
        )
        monkeypatch.setattr(start, 'get_user_by_telegram_id', AsyncMock(side_effect=[None, _Stop]))
        with pytest.raises(_Stop):
            await start.cmd_start(message, state, db)

        assert state.data.get('campaign_id') == campaign.id
        assert state.data.get('campaign_trial') is True
        assert 'referrer_id' not in state.data
        start.save_pending_campaign.assert_awaited_once_with(1001, 'camp1', campaign.id)
