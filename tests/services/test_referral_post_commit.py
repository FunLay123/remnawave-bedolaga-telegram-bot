from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import app.services.payment.lava as lava_module
import app.services.referral_purchase_service as purchase_module
import app.services.remnawave_retry_queue as retry_module
import app.services.subscription_service as subscription_module
from app.config import settings
from app.services.referral_purchase_service import FirstPurchaseResult, _post_commit_effects


class _ExpiringSubscription:
    """Подписка, которая становится expired после rollback внутри sync.

    Чтение ``user_id`` у неё после sync — это ровно тот MissingGreenlet, который
    получает enqueue, если снимать user_id не заранее.
    """

    def __init__(self, subscription_id: int, user_id: int) -> None:
        self.id = subscription_id
        self._user_id = user_id
        self.expired = False

    @property
    def user_id(self) -> int:
        if self.expired:
            raise RuntimeError('MissingGreenlet: expired subscription attribute read')
        return self._user_id


@pytest.mark.asyncio
async def test_post_commit_syncs_both_subscriptions(monkeypatch):
    subscriptions = {
        10: SimpleNamespace(id=10, user_id=2),
        11: SimpleNamespace(id=11, user_id=1),
    }
    fake_db = SimpleNamespace()
    fake_db.get = AsyncMock(side_effect=lambda model, subscription_id: subscriptions[subscription_id])

    @asynccontextmanager
    async def fake_session():
        yield fake_db

    sync = AsyncMock(return_value=object())
    shift = AsyncMock()
    enqueue = MagicMock()

    monkeypatch.setattr('app.database.database.AsyncSessionLocal', fake_session)
    monkeypatch.setattr(
        subscription_module,
        'SubscriptionService',
        lambda: SimpleNamespace(sync_remnawave_user=sync),
    )
    monkeypatch.setattr(lava_module, 'shift_lava_next_charge_after_manual_extension', shift)
    monkeypatch.setattr(retry_module.remnawave_retry_queue, 'enqueue', enqueue)

    result = FirstPurchaseResult(
        status='rewarded',
        referee_days=10,
        referrer_days=10,
        referee_subscription_id=10,
        referrer_subscription_id=11,
    )

    await _post_commit_effects(result, referee_id=2)

    assert sync.await_count == 2
    assert shift.await_count == 2
    enqueue.assert_not_called()


@pytest.mark.asyncio
async def test_post_commit_shifts_lava_by_side_specific_days(monkeypatch):
    """Lava сдвигается ровно на дни своей стороны (7/3), а не на общий бонус."""
    subscriptions = {
        10: SimpleNamespace(id=10, user_id=2),
        11: SimpleNamespace(id=11, user_id=1),
    }
    fake_db = SimpleNamespace()
    fake_db.get = AsyncMock(side_effect=lambda model, subscription_id: subscriptions[subscription_id])

    @asynccontextmanager
    async def fake_session():
        yield fake_db

    sync = AsyncMock(return_value=object())
    shift = AsyncMock()
    enqueue = MagicMock()

    monkeypatch.setattr('app.database.database.AsyncSessionLocal', fake_session)
    monkeypatch.setattr(
        subscription_module,
        'SubscriptionService',
        lambda: SimpleNamespace(sync_remnawave_user=sync),
    )
    monkeypatch.setattr(lava_module, 'shift_lava_next_charge_after_manual_extension', shift)
    monkeypatch.setattr(retry_module.remnawave_retry_queue, 'enqueue', enqueue)

    result = FirstPurchaseResult(
        status='rewarded',
        referee_days=7,
        referrer_days=3,
        referee_subscription_id=10,
        referrer_subscription_id=11,
    )

    await _post_commit_effects(result, referee_id=2)

    assert [args.args[1:] for args in shift.await_args_list] == [(10, 7), (11, 3)]
    enqueue.assert_not_called()


@pytest.mark.asyncio
async def test_post_commit_enqueues_sync_failure_without_raising(monkeypatch):
    subscriptions = {10: SimpleNamespace(id=10, user_id=2)}
    fake_db = SimpleNamespace()
    fake_db.get = AsyncMock(side_effect=lambda model, subscription_id: subscriptions[subscription_id])

    @asynccontextmanager
    async def fake_session():
        yield fake_db

    sync = AsyncMock(side_effect=RuntimeError('panel down'))
    enqueue = MagicMock()

    monkeypatch.setattr('app.database.database.AsyncSessionLocal', fake_session)
    monkeypatch.setattr(
        subscription_module,
        'SubscriptionService',
        lambda: SimpleNamespace(sync_remnawave_user=sync),
    )
    monkeypatch.setattr(lava_module, 'shift_lava_next_charge_after_manual_extension', AsyncMock())
    monkeypatch.setattr(retry_module.remnawave_retry_queue, 'enqueue', enqueue)

    result = FirstPurchaseResult(
        status='rewarded',
        referee_days=10,
        referrer_days=0,
        referee_subscription_id=10,
    )

    await _post_commit_effects(result, referee_id=2)

    enqueue.assert_called_once_with(subscription_id=10, user_id=2, action='update')


@pytest.mark.asyncio
async def test_post_commit_enqueues_sync_returning_none(monkeypatch):
    """sync_remnawave_user вернул None — панель не применила изменения, нужен retry."""
    subscriptions = {10: SimpleNamespace(id=10, user_id=2)}
    fake_db = SimpleNamespace()
    fake_db.get = AsyncMock(side_effect=lambda model, subscription_id: subscriptions[subscription_id])

    @asynccontextmanager
    async def fake_session():
        yield fake_db

    sync = AsyncMock(return_value=None)
    shift = AsyncMock()
    enqueue = MagicMock()

    monkeypatch.setattr('app.database.database.AsyncSessionLocal', fake_session)
    monkeypatch.setattr(
        subscription_module,
        'SubscriptionService',
        lambda: SimpleNamespace(sync_remnawave_user=sync),
    )
    monkeypatch.setattr(lava_module, 'shift_lava_next_charge_after_manual_extension', shift)
    monkeypatch.setattr(retry_module.remnawave_retry_queue, 'enqueue', enqueue)

    result = FirstPurchaseResult(
        status='rewarded',
        referee_days=10,
        referrer_days=0,
        referee_subscription_id=10,
    )

    await _post_commit_effects(result, referee_id=2)

    sync.assert_awaited_once()
    enqueue.assert_called_once_with(subscription_id=10, user_id=2, action='update')
    shift.assert_awaited_once()


@pytest.mark.parametrize('sync_outcome', ['none', 'raise'])
@pytest.mark.asyncio
async def test_post_commit_snapshots_user_id_before_sync(monkeypatch, sync_outcome):
    """rollback внутри sync экспайрит подписку: user_id для retry снимается заранее.

    SimpleNamespace этого не ловит — его поля читаются всегда. Здесь же после
    sync обращение к ``subscription.user_id`` падает, как у настоящего expired
    объекта в async-сессии, и enqueue обязан обойтись снимком.
    """
    subscription = _ExpiringSubscription(10, 2)
    fake_db = SimpleNamespace()
    fake_db.get = AsyncMock(return_value=subscription)

    @asynccontextmanager
    async def fake_session():
        yield fake_db

    async def fake_sync(_db, target):
        target.expired = True
        if sync_outcome == 'raise':
            raise RuntimeError('panel down')

    sync = AsyncMock(side_effect=fake_sync)
    shift = AsyncMock()
    enqueue = MagicMock()

    monkeypatch.setattr('app.database.database.AsyncSessionLocal', fake_session)
    monkeypatch.setattr(
        subscription_module,
        'SubscriptionService',
        lambda: SimpleNamespace(sync_remnawave_user=sync),
    )
    monkeypatch.setattr(lava_module, 'shift_lava_next_charge_after_manual_extension', shift)
    monkeypatch.setattr(retry_module.remnawave_retry_queue, 'enqueue', enqueue)

    result = FirstPurchaseResult(
        status='rewarded',
        referee_days=10,
        referrer_days=0,
        referee_subscription_id=10,
    )

    await _post_commit_effects(result, referee_id=2)

    enqueue.assert_called_once_with(subscription_id=10, user_id=2, action='update')
    shift.assert_awaited_once()


@pytest.mark.asyncio
async def test_wrapper_runs_post_commit_only_for_rewarded_result(monkeypatch):
    """Маркер короткой покупки не должен трогать панель и расписание Lava."""
    effects = AsyncMock()

    @asynccontextmanager
    async def fake_session():
        yield SimpleNamespace()

    monkeypatch.setattr('app.database.database.AsyncSessionLocal', fake_session)
    monkeypatch.setattr(purchase_module, '_post_commit_effects', effects)

    registered = AsyncMock(return_value=FirstPurchaseResult(status='registered'))
    monkeypatch.setattr(purchase_module, 'register_first_purchase', registered)
    result = await purchase_module.register_first_purchase_after_purchase(
        referee_id=2,
        subscription_id=10,
        duration_days=14,
        paid_amount_kopeks=5_000,
        source='test',
    )
    assert result.status == 'registered'
    effects.assert_not_awaited()

    rewarded = AsyncMock(return_value=FirstPurchaseResult(status='rewarded', referee_days=10))
    monkeypatch.setattr(purchase_module, 'register_first_purchase', rewarded)
    result = await purchase_module.register_first_purchase_after_purchase(
        referee_id=2,
        subscription_id=10,
        duration_days=30,
        paid_amount_kopeks=10_000,
        source='test',
    )
    assert result.status == 'rewarded'
    effects.assert_awaited_once()


@pytest.mark.asyncio
async def test_wrapper_keeps_rewarded_when_post_commit_raises(monkeypatch):
    """Сбой панели/сети после коммита не превращает покупку в ошибку."""

    @asynccontextmanager
    async def fake_session():
        yield SimpleNamespace()

    monkeypatch.setattr('app.database.database.AsyncSessionLocal', fake_session)
    monkeypatch.setattr(
        purchase_module,
        'register_first_purchase',
        AsyncMock(return_value=FirstPurchaseResult(status='rewarded', referee_days=10, referrer_days=10)),
    )
    monkeypatch.setattr(
        purchase_module,
        '_post_commit_effects',
        AsyncMock(side_effect=RuntimeError('panel down')),
    )

    result = await purchase_module.register_first_purchase_after_purchase(
        referee_id=2,
        subscription_id=10,
        duration_days=30,
        paid_amount_kopeks=10_000,
        source='test',
    )

    assert result.status == 'rewarded'
    assert result.referee_days == 10
    assert result.referrer_days == 10


@pytest.mark.parametrize('setting_name', ['ENABLE_NOTIFICATIONS', 'REFERRAL_NOTIFICATIONS_ENABLED'])
@pytest.mark.asyncio
async def test_post_commit_skips_notifications_when_disabled(monkeypatch, setting_name):
    """Выключенные уведомления глушат сообщения, а не синхронизацию и Lava."""
    monkeypatch.setattr(settings, setting_name, False)
    bot = SimpleNamespace(send_message=AsyncMock())

    result = FirstPurchaseResult(
        status='rewarded',
        referee_days=10,
        referrer_days=10,
        referee_id=2,
        referrer_id=1,
    )

    await _post_commit_effects(result, referee_id=2, bot=bot)

    bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_post_commit_notifies_with_actual_granted_days(monkeypatch):
    """В тексте стоят реально выданные дни, а не захардкоженные 10."""

    @asynccontextmanager
    async def fake_session():
        yield SimpleNamespace()

    async def fake_get_user_by_id(db, user_id):
        return SimpleNamespace(id=user_id, telegram_id=1000 + user_id, language='ru')

    monkeypatch.setattr('app.database.database.AsyncSessionLocal', fake_session)
    monkeypatch.setattr('app.database.crud.user.get_user_by_id', fake_get_user_by_id)
    bot = SimpleNamespace(send_message=AsyncMock())

    result = FirstPurchaseResult(
        status='rewarded',
        referee_days=7,
        referrer_days=3,
        referee_id=2,
        referrer_id=1,
    )

    await _post_commit_effects(result, referee_id=2, bot=bot)

    assert bot.send_message.await_count == 2
    referee_text = bot.send_message.await_args_list[0].kwargs['text']
    referrer_text = bot.send_message.await_args_list[1].kwargs['text']
    assert 'Вам начислено <b>7 бонусных дней</b>!' in referee_text
    assert 'Друг купил подписку!' in referrer_text
    assert 'Ваша подписка продлена на <b>3 дня</b>.' in referrer_text
    referee_button = bot.send_message.await_args_list[0].kwargs['reply_markup'].inline_keyboard[0][0]
    referrer_button = bot.send_message.await_args_list[1].kwargs['reply_markup'].inline_keyboard[0][0]
    assert (referee_button.text, referee_button.callback_data, referee_button.icon_custom_emoji_id) == (
        'Пригласить друга',
        'menu_referrals',
        '5343636681473935403',
    )
    assert (referrer_button.text, referrer_button.callback_data, referrer_button.icon_custom_emoji_id) == (
        'Пригласить ещё друга',
        'menu_referrals',
        '5343636681473935403',
    )


@pytest.mark.asyncio
async def test_post_commit_purchase_notice_with_advance_reports_total(monkeypatch):
    """Аванс за подключение превращает остаток в «ещё N» и фактический итог."""

    @asynccontextmanager
    async def fake_session():
        yield SimpleNamespace()

    async def fake_get_user_by_id(db, user_id):
        return SimpleNamespace(id=user_id, telegram_id=1000 + user_id, language='ru')

    monkeypatch.setattr('app.database.database.AsyncSessionLocal', fake_session)
    monkeypatch.setattr('app.database.crud.user.get_user_by_id', fake_get_user_by_id)
    bot = SimpleNamespace(send_message=AsyncMock())

    result = FirstPurchaseResult(
        status='rewarded',
        referee_days=10,
        referrer_days=7,
        referrer_advance_days=3,
        referee_id=2,
        referrer_id=1,
    )

    await _post_commit_effects(result, referee_id=2, bot=bot)

    referrer_text = bot.send_message.await_args_list[1].kwargs['text']
    assert 'Ваша подписка продлена ещё на <b>7 дней</b>.' in referrer_text
    assert 'Всего за этого друга вы получили <b>10 дней</b> подписки.' in referrer_text


@pytest.mark.asyncio
async def test_post_commit_defers_referee_notice_to_combined_receipt(monkeypatch):
    """При явном владельце чека покупатель получает только чек, а не ещё и №9."""

    @asynccontextmanager
    async def fake_session():
        yield SimpleNamespace()

    async def fake_get_user_by_id(db, user_id):
        return SimpleNamespace(id=user_id, telegram_id=1000 + user_id, language='ru')

    monkeypatch.setattr('app.database.database.AsyncSessionLocal', fake_session)
    monkeypatch.setattr('app.database.crud.user.get_user_by_id', fake_get_user_by_id)
    bot = SimpleNamespace(send_message=AsyncMock())

    result = FirstPurchaseResult(
        status='rewarded',
        referee_days=10,
        referrer_days=10,
        referee_id=2,
        referrer_id=1,
    )

    await _post_commit_effects(result, referee_id=2, bot=bot, notify_referee=False)

    assert bot.send_message.await_count == 1
    assert bot.send_message.await_args.kwargs['chat_id'] == 1001
    assert 'Друг купил подписку!' in bot.send_message.await_args.kwargs['text']


@pytest.mark.asyncio
async def test_post_commit_notifies_only_side_with_days(monkeypatch):
    """Настройки сторон независимы: нулевая сторона не получает сообщение."""

    @asynccontextmanager
    async def fake_session():
        yield SimpleNamespace()

    async def fake_get_user_by_id(db, user_id):
        return SimpleNamespace(id=user_id, telegram_id=1000 + user_id, language='ru')

    monkeypatch.setattr('app.database.database.AsyncSessionLocal', fake_session)
    monkeypatch.setattr('app.database.crud.user.get_user_by_id', fake_get_user_by_id)

    for referee_days, referrer_days, expected_chat in [(10, 0, 1002), (0, 10, 1001)]:
        bot = SimpleNamespace(send_message=AsyncMock())
        result = FirstPurchaseResult(
            status='rewarded',
            referee_days=referee_days,
            referrer_days=referrer_days,
            referee_id=2,
            referrer_id=1,
        )

        await _post_commit_effects(result, referee_id=2, bot=bot)

        assert bot.send_message.await_count == 1
        assert bot.send_message.await_args.kwargs['chat_id'] == expected_chat


@pytest.mark.asyncio
async def test_post_commit_zero_days_sends_no_reward_notices(monkeypatch):
    @asynccontextmanager
    async def fake_session():
        yield SimpleNamespace()

    async def fake_get_user_by_id(db, user_id):
        return SimpleNamespace(id=user_id, telegram_id=1000 + user_id, language='ru')

    monkeypatch.setattr('app.database.database.AsyncSessionLocal', fake_session)
    monkeypatch.setattr('app.database.crud.user.get_user_by_id', fake_get_user_by_id)
    bot = SimpleNamespace(send_message=AsyncMock())

    result = FirstPurchaseResult(status='registered', referee_id=2, referrer_id=1)

    await _post_commit_effects(result, referee_id=2, bot=bot)

    bot.send_message.assert_not_awaited()
