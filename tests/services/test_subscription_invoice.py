"""Explicit checkout: one paid invoice buys the saved cart, ordinary top-ups don't.

Two layers are covered:

* ``finish_checkout`` unit tests (claiming, stale carts, failure copy, replay);
* real end-to-end runs on SQLite: the Stars provider credits the deposit and the
  bound extend cart is actually fulfilled (balance debited, subscription
  extended), with only the agreed receipt notification sent.
"""

from __future__ import annotations

import asyncio
import fnmatch
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.config import settings
from app.database.models import Base, Subscription, Transaction, TransactionType, User
from app.services import subscription_auto_purchase_service as auto, subscription_invoice as invoice
from app.services.user_cart_service import UserCartService
from tests.fixtures.sqlite_memory import memory_session


TOKEN = 'abcdef1234567890'
USER_ID = 12
SUB_ID = 42
PRICE = 19900
BALANCE = 20000


class _MockRedis:
    def __init__(self):
        self.storage: dict[str, str] = {}
        self.set_calls: list[tuple[str, bool]] = []

    async def set(self, key, value, *, nx=False, ex=None):
        self.set_calls.append((key, nx))
        if nx and key in self.storage:
            return None
        self.storage[key] = value
        return True

    async def setex(self, key, ttl, value):
        self.storage[key] = value
        return True

    async def get(self, key):
        return self.storage.get(key)

    async def delete(self, *keys):
        deleted = 0
        for key in keys:
            deleted += 1 if self.storage.pop(key, None) is not None else 0
        return deleted

    async def exists(self, key):
        return 1 if key in self.storage else 0

    async def scan(self, cursor=0, match=None, count=50):
        return 0, [k for k in self.storage if match is None or fnmatch.fnmatch(k, match)]


@pytest.fixture
def cart_service(monkeypatch):
    service = UserCartService()
    service._redis_client = _MockRedis()
    service._initialized = True
    monkeypatch.setattr(invoice, 'user_cart_service', service)
    monkeypatch.setattr(auto, 'user_cart_service', service)
    return service


def _accepted(**overrides):
    """Показать, что тест гоняет ровно то, что записано выше."""
    return overrides


@pytest.mark.parametrize('renewed', [False, True])
async def test_invoice_is_one_shot_and_reports_final_balance(monkeypatch, cart_service, renewed):
    user = SimpleNamespace(id=USER_ID, telegram_id=45, language='ru', balance_kopeks=BALANCE)
    bot = AsyncMock()
    db = AsyncMock()
    cart = dict(
        user_id=USER_ID,
        cart_mode='extend',
        total_price=PRICE,
        period_days=30,
        subscription_id=8,
    )
    monkeypatch.setattr(type(invoice.settings), 'is_notifications_enabled', lambda self: True)
    calls = []

    async def process(db, user, data, *, bot=None, receipt=None, notify_user=True):
        assert notify_user is False
        calls.append((data['subscription_id'], notify_user))
        user.balance_kopeks -= PRICE
        receipt.update(
            renewed=renewed,
            days=30,
            end_date=datetime(2027, 1, 11, 12, tzinfo=UTC),
            charged=PRICE,
        )
        return True

    monkeypatch.setattr(auto, '_process_single_cart', process)
    token = await invoice.save_checkout(user.id, cart)
    assert token and cart['user_id'] == USER_ID and cart['return_to_cart'] is False
    assert not await invoice.finish_checkout(db, user, bot, 15000, {})

    with invoice.invoice_context(token):
        metadata = invoice.invoice_metadata({'order': 'A'})
    assert invoice.invoice_metadata({}) == {}
    assert metadata['order'] == 'A'

    assert await invoice.finish_checkout(db, user, bot, 15000, metadata)
    # A second call for the same checkout is a replay/second invoice: it is
    # credited (already), never debited twice, and gets a duplicate notice.
    assert await invoice.finish_checkout(db, user, bot, 15000, metadata)
    assert calls == [(8, False)]
    assert bot.send_message.await_count == 2
    message = bot.send_message.await_args_list[0].kwargs
    text = message['text']
    assert ('Подписка продлена' if renewed else 'Подписка активирована') in text
    assert '11.01.2027' in text and '199 ₽' in text and 'Баланс: 1 ₽' in text
    assert message['reply_markup'].inline_keyboard[0][0].callback_data == (
        'menu_subscription' if renewed else 'subscription_connect'
    )
    assert message['reply_markup'].inline_keyboard[1][0].callback_data == 'back_to_menu'
    assert 'Этот заказ уже обрабатывается' in bot.send_message.await_args_list[1].kwargs['text']


async def test_kopeck_amounts_are_not_dropped_in_receipt(monkeypatch, cart_service):
    user = SimpleNamespace(id=USER_ID, telegram_id=45, balance_kopeks=20000, language='ru')
    bot = AsyncMock()
    db = AsyncMock()
    cart = dict(user_id=USER_ID, cart_mode='extend', total_price=19999, period_days=30, subscription_id=8)
    token = await invoice.save_checkout(user.id, cart)

    async def process(db, user, data, *, bot=None, receipt=None, notify_user=True):
        user.balance_kopeks = 1  # 0,01 ₽ after a 199,99 ₽ charge
        receipt.update(
            renewed=True,
            days=30,
            end_date=datetime(2027, 1, 11, 12, tzinfo=UTC),
            charged=19999,
        )
        return True

    monkeypatch.setattr(auto, '_process_single_cart', process)
    assert await invoice.finish_checkout(db, user, bot, 15000, {'checkout_id': token})
    text = bot.send_message.await_args.kwargs['text']
    assert '199,99 ₽' in text and 'Баланс: 0,01 ₽' in text


async def test_replaced_cart_is_credit_only_and_never_falls_into_legacy(monkeypatch, cart_service):
    bot = AsyncMock()
    user = SimpleNamespace(id=1, telegram_id=2, balance_kopeks=PRICE, language='ru')
    monkeypatch.setattr(type(invoice.settings), 'is_notifications_enabled', lambda self: True)
    monkeypatch.setattr(invoice.user_cart_service, 'get_user_cart', AsyncMock(return_value={'checkout_id': 'other'}))
    called = []

    async def legacy(*args, **kwargs):
        called.append(1)
        return False

    from app.services.payment import common

    monkeypatch.setattr(common, 'send_cart_notification_after_topup', legacy)

    # Token-bound, but the live cart is a newer selection: only the deposit is
    # reported.  It must not return False (which would run legacy auto-buy).
    assert await invoice.finish_checkout(AsyncMock(), user, bot, PRICE, {'checkout_id': TOKEN})
    assert not called
    bot.send_message.assert_awaited_once()
    assert 'Баланс пополнен' in bot.send_message.await_args.kwargs['text']
    assert user.balance_kopeks == PRICE


async def test_complete_topup_for_bound_invoice_never_runs_legacy(monkeypatch, cart_service):
    """Просроченный/заменённый привязанный счёт — только зачисление, без legacy-покупки."""
    from app.services.payment import common

    legacy = AsyncMock(return_value=False)
    monkeypatch.setattr(common, 'send_cart_notification_after_topup', legacy)
    monkeypatch.setattr(invoice.user_cart_service, 'get_user_cart', AsyncMock(return_value=None))
    bot = AsyncMock()
    user = SimpleNamespace(id=USER_ID, telegram_id=45, balance_kopeks=15000, language='ru')

    handled = await common.complete_topup_after_credit(AsyncMock(), user, 15000, bot, {'checkout_id': TOKEN})

    assert handled is True
    legacy.assert_not_awaited()
    bot.send_message.assert_awaited_once()
    assert 'Баланс пополнен' in bot.send_message.await_args.kwargs['text']


async def test_claimed_checkout_sends_a_duplicate_notice_without_debiting(monkeypatch, cart_service):
    """A concurrent/second invoice for the same checkout is credited, not bought."""
    bot = AsyncMock()
    user = SimpleNamespace(id=USER_ID, telegram_id=45, balance_kopeks=0, language='ru')
    await cart_service.save_user_cart(USER_ID, {'checkout_id': TOKEN, 'user_id': USER_ID, 'cart_mode': 'extend'})
    cart_service._redis_client.storage[f'checkout_claim:{USER_ID}:{TOKEN}'] = invoice.CLAIM_PROCESSING
    called = []

    async def process(*args, **kwargs):
        called.append(1)
        return True

    monkeypatch.setattr(auto, '_process_single_cart', process)
    assert await invoice.finish_checkout(AsyncMock(), user, bot, PRICE, {'checkout_id': TOKEN})
    assert not called
    bot.send_message.assert_awaited_once()
    assert 'Этот заказ уже обрабатывается' in bot.send_message.await_args.kwargs['text']


async def test_concurrent_finish_checkout_fulfils_once(monkeypatch, cart_service):
    """Two webhooks racing for the same token: one debit, one result screen."""
    bot = AsyncMock()
    user = SimpleNamespace(id=USER_ID, telegram_id=45, balance_kopeks=BALANCE, language='ru')
    await cart_service.save_user_cart(USER_ID, _bound_extend_cart())
    started = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def process(db, user, data, *, bot=None, receipt=None, notify_user=True):
        calls.append(1)
        started.set()
        await release.wait()
        user.balance_kopeks -= PRICE
        receipt.update(
            renewed=True,
            days=30,
            end_date=datetime(2027, 1, 11, 12, tzinfo=UTC),
            charged=PRICE,
        )
        return True

    monkeypatch.setattr(auto, '_process_single_cart', process)
    first = asyncio.create_task(invoice.finish_checkout(AsyncMock(), user, bot, 15000, {'checkout_id': TOKEN}))
    await started.wait()
    second = asyncio.create_task(invoice.finish_checkout(AsyncMock(), user, bot, 15000, {'checkout_id': TOKEN}))
    await asyncio.sleep(0)
    release.set()
    assert await asyncio.gather(first, second) == [True, True]

    assert calls == [1]
    assert bot.send_message.await_count == 2
    texts = [call.kwargs['text'] for call in bot.send_message.await_args_list]
    assert any('Подписка продлена' in t for t in texts)
    assert any('уже обрабатывается' in t for t in texts)


async def test_checkout_ownership_is_a_pure_metadata_decision(cart_service):
    """Providers skip their generic screen for any token-bound invoice."""
    assert await invoice.checkout_owns_result(USER_ID, {'checkout_id': TOKEN}) is True
    assert await invoice.checkout_owns_result(USER_ID, {}) is False
    assert await invoice.checkout_owns_result(USER_ID, {'checkout_id': 'not-a-token'}) is False


async def test_payload_owner_must_match_the_credited_user(cart_service):
    """A foreign Stars/CryptoBot payload cannot claim someone else's checkout."""
    payload = f'balance_{USER_ID}_15000_checkout_{TOKEN}'
    assert invoice.payload_metadata(payload, USER_ID) == {'checkout_id': TOKEN}
    assert invoice.payload_metadata(payload, USER_ID + 1) == {}
    assert invoice.payload_metadata(f'balance_999_15000_checkout_{TOKEN}', USER_ID) == {}


async def test_cryptobot_payload_metadata_fulfils_and_owns_the_result(monkeypatch, cart_service):
    """CryptoBot кладёт токен в payload — этот же путь должен завершить чек."""
    payload = f'balance_{USER_ID}_15000_checkout_{TOKEN}'
    metadata = invoice.payload_metadata(payload, USER_ID)
    assert metadata == {'checkout_id': TOKEN}
    await cart_service.save_user_cart(USER_ID, _bound_extend_cart())
    assert await invoice.checkout_owns_result(USER_ID, metadata) is True

    bot = AsyncMock()
    user = SimpleNamespace(id=USER_ID, telegram_id=555000111, balance_kopeks=BALANCE, language='ru')

    async def process(db, user, data, *, bot=None, receipt=None, notify_user=True):
        user.balance_kopeks -= PRICE
        receipt.update(renewed=True, days=30, end_date=datetime(2027, 1, 11, 12, tzinfo=UTC), charged=PRICE)
        return True

    monkeypatch.setattr(auto, '_process_single_cart', process)
    assert await invoice.finish_checkout(AsyncMock(), user, bot, 15000, metadata)
    bot.send_message.assert_awaited_once()
    assert 'Подписка продлена' in bot.send_message.await_args.kwargs['text']


async def test_payment_method_keeps_checkout_only_for_selected_invoice(monkeypatch):
    from app.handlers.balance import main

    orders = []

    async def route(message, db_user, amount, state, method):
        orders.append((amount, method, invoice.invoice_metadata({})))
        return True

    monkeypatch.setattr(main, 'route_payment_by_method', route)
    callback = AsyncMock()
    state = AsyncMock()
    for suffix in [f'|{TOKEN}', '']:
        callback.data = f'topup_amount|stars|14900{suffix}'
        await main.handle_topup_amount_callback(callback, SimpleNamespace(id=12), state)
    assert orders == [(14900, 'stars', {'checkout_id': TOKEN}), (14900, 'stars', {})]


def test_bind_buttons_covers_quick_sums_all_methods_and_submenus():
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text='500', callback_data='topup_sum|50000')],
            [InlineKeyboardButton(text='Stars', callback_data='topup_amount|stars|50000')],
            [InlineKeyboardButton(text='YooKassa', callback_data='topup_yookassa')],
            [InlineKeyboardButton(text='Platega', callback_data='topup_platega_m2')],
            [InlineKeyboardButton(text='Platega method', callback_data='platega_method_2')],
            [InlineKeyboardButton(text='Cashera', callback_data='topup_cashera_m_card')],
            [InlineKeyboardButton(text='Домой', callback_data='back_to_menu')],
        ]
    )

    invoice.bind_buttons(keyboard, TOKEN)

    callbacks = [row[0].callback_data for row in keyboard.inline_keyboard]
    assert callbacks == [
        f'topup_sum|50000|{TOKEN}',
        f'topup_amount|stars|50000|{TOKEN}',
        f'topup_yookassa|{TOKEN}',
        f'topup_platega_m2|{TOKEN}',
        f'platega_method_2|{TOKEN}',
        f'topup_cashera_m_card|{TOKEN}',
        'back_to_menu',
    ]
    assert invoice.split_checkout(callbacks[0]) == ('topup_sum|50000', TOKEN)
    assert invoice.split_checkout('back_to_menu') == ('back_to_menu', None)


async def test_delete_cart_version_never_removes_a_newer_selection(cart_service):
    await cart_service.save_user_cart(USER_ID, {'checkout_id': 'aaaaaaaaaaaaaaaa', 'user_id': USER_ID})
    await cart_service.save_user_cart(
        USER_ID,
        {'checkout_id': 'bbbbbbbbbbbbbbbb', 'user_id': USER_ID, 'subscription_id': SUB_ID},
    )
    assert await cart_service.delete_cart_version(USER_ID, 'aaaaaaaaaaaaaaaa') is False
    assert (await cart_service.get_user_cart(USER_ID))['checkout_id'] == 'bbbbbbbbbbbbbbbb'
    assert await cart_service.delete_cart_version(USER_ID, 'bbbbbbbbbbbbbbbb') is True
    assert await cart_service.get_user_cart(USER_ID) is None


async def test_manual_claim_blocks_provider_fulfilment_and_cleans_only_its_version(cart_service, monkeypatch):
    user = SimpleNamespace(id=USER_ID, telegram_id=45, balance_kopeks=BALANCE, language='ru')
    await cart_service.save_user_cart(USER_ID, _bound_extend_cart())
    token, busy = await invoice.begin_manual_checkout(USER_ID, TOKEN)
    assert token == TOKEN and busy is False

    # Provider webhook for the same checkout loses the race: no purchase.
    assert await invoice.finish_checkout(AsyncMock(), user, AsyncMock(), 15000, {'checkout_id': TOKEN})
    assert user.balance_kopeks == BALANCE

    # Manual success consumes the exact version, not a newer cart B.
    await cart_service.save_user_cart(USER_ID, {'checkout_id': 'bbbbbbbbbbbbbbbb', 'user_id': USER_ID})
    await invoice.finish_manual_checkout(USER_ID, token)
    assert (await cart_service.get_user_cart(USER_ID))['checkout_id'] == 'bbbbbbbbbbbbbbbb'
    assert cart_service._redis_client.storage[f'checkout_claim:{USER_ID}:{TOKEN}'] == invoice.CLAIM_DONE

    # A late provider payment after manual success is credited, not re-bought.
    from app.services import subscription_auto_purchase_service as auto_mod

    async def process(*args, **kwargs):
        raise AssertionError('manual checkout must not be bought twice')

    monkeypatch.setattr(auto_mod, '_process_single_cart', process)
    bot = AsyncMock()
    assert await invoice.finish_checkout(AsyncMock(), user, bot, 15000, {'checkout_id': TOKEN})
    assert 'уже обрабатывается' in bot.send_message.await_args.kwargs['text']

    # A released manual claim allows a retry (for a different, unfinished cart).
    token2 = 'cccccccccccccccc'
    await cart_service.save_user_cart(USER_ID, {'checkout_id': token2, 'user_id': USER_ID})
    claimed_token, busy2 = await invoice.begin_manual_checkout(USER_ID, token2)
    assert claimed_token == token2 and busy2 is False
    await invoice.release_manual_checkout(USER_ID, token2)
    assert f'checkout_claim:{USER_ID}:{token2}' not in cart_service._redis_client.storage


@pytest.fixture(autouse=True)
def _classic_mode(monkeypatch):
    monkeypatch.setattr(settings, 'SALES_MODE', 'classic')
    monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', False)
    monkeypatch.setattr(type(settings), 'is_notifications_enabled', lambda self: True)
    monkeypatch.setattr(type(settings), 'get_available_renewal_periods', lambda self: [30])
    monkeypatch.setattr(auto, '_notify_email_user_auto_purchase', AsyncMock(return_value=None))
    monkeypatch.setattr('app.cabinet.routes.websocket.notify_user_subscription_renewed', AsyncMock(return_value=None))
    monkeypatch.setattr('app.cabinet.routes.websocket.notify_user_subscription_activated', AsyncMock(return_value=None))


class _PanelStub:
    async def update_remnawave_user(self, db, subscription, **kwargs):
        return None

    async def create_remnawave_user(self, db, subscription, **kwargs):
        return None


class _AdminNotifyStub:
    def __init__(self, bot):
        self.bot = bot

    async def send_subscription_purchase_notification(self, *args, **kwargs):
        return None

    async def send_subscription_extension_notification(self, *args, **kwargs):
        return None


def _bot() -> AsyncMock:
    return AsyncMock()


async def _seed(db, *, balance=BALANCE, end_days=15, is_trial=False):
    now = datetime.now(UTC)
    user = User(
        id=USER_ID,
        telegram_id=555000111,
        first_name='U',
        status='active',
        language='ru',
        balance_kopeks=balance,
        created_at=now,
    )
    subscription = Subscription(
        id=SUB_ID,
        user_id=USER_ID,
        status='active',
        is_trial=is_trial,
        start_date=now - timedelta(days=15),
        end_date=now + timedelta(days=end_days),
        traffic_limit_gb=100,
        traffic_used_gb=0.0,
        device_limit=1,
    )
    db.add_all([user, subscription])
    await db.commit()
    return user, subscription


def _bound_extend_cart(token=TOKEN, price=PRICE) -> dict:
    return {
        'cart_mode': 'extend',
        'subscription_id': SUB_ID,
        'period_days': 30,
        'total_price': price,
        'user_id': USER_ID,
        'checkout_id': token,
        'saved_cart': True,
        'return_to_cart': False,
        'description': 'Продление подписки на 30 дней',
    }


def _patch_fulfilment(monkeypatch, *, price=PRICE):
    from app.services.pricing_engine import pricing_engine

    monkeypatch.setattr(
        pricing_engine,
        'calculate_renewal_price',
        AsyncMock(return_value=SimpleNamespace(final_total=price, original_total=price)),
    )
    monkeypatch.setattr(auto, 'SubscriptionService', _PanelStub)
    monkeypatch.setattr(auto, 'AdminNotificationService', _AdminNotifyStub)


async def test_real_stars_invoice_fulfils_bound_extend_cart(monkeypatch, cart_service):
    """Stars-провайдер начисляет депозит, и привязанная корзина реально продлевается."""
    from app.services.payment.stars import TelegramStarsService
    from app.services.payment_service import PaymentService

    monkeypatch.setattr(
        TelegramStarsService,
        'calculate_rubles_from_stars',
        staticmethod(lambda stars: Decimal(150)),
    )
    monkeypatch.setattr('app.services.payment.stars.emit_transaction_side_effects', AsyncMock(return_value=None))
    monkeypatch.setattr('app.services.referral_service.process_referral_topup', AsyncMock(return_value=None))
    monkeypatch.setattr('app.services.admin_notification_service.AdminNotificationService', _AdminNotifyStub)
    _patch_fulfilment(monkeypatch)

    bot = _bot()
    async with memory_session(monkeypatch, list(Base.metadata.sorted_tables)) as db:
        user, subscription = await _seed(db)
        old_end = subscription.end_date
        await cart_service.save_user_cart(USER_ID, _bound_extend_cart())

        service = PaymentService.__new__(PaymentService)
        service.bot = bot
        result = await service.process_stars_payment(
            db=db,
            user_id=USER_ID,
            stars_amount=15000,
            payload=f'balance_{USER_ID}_15000_checkout_{TOKEN}',
            telegram_payment_charge_id='stars_charge_1',
        )

        db.expire_all()
        after_user = await db.get(User, USER_ID)
        after_sub = await db.get(Subscription, SUB_ID)
        payments = (
            (
                await db.execute(
                    select(Transaction).where(
                        Transaction.user_id == USER_ID,
                        Transaction.type == TransactionType.SUBSCRIPTION_PAYMENT.value,
                    )
                )
            )
            .scalars()
            .all()
        )

    assert result.success is True
    assert result.already_processed is False
    assert after_user.balance_kopeks == BALANCE + 15000 - PRICE
    assert after_sub.end_date >= old_end + timedelta(days=29)
    assert [abs(p.amount_kopeks) for p in payments] == [PRICE]
    assert await cart_service.get_user_cart(USER_ID) is None
    # Сервис провайдера сам не шлёт экран пополнения (это делает внешний хендлер);
    # из пост-обработки приходит ровно один итоговый экран подписки.
    bot.send_message.assert_awaited_once()
    receipt = bot.send_message.await_args.kwargs['text']
    assert 'Подписка продлена' in receipt and '199 ₽' in receipt


async def test_trial_conversion_is_reported_as_activation(monkeypatch, cart_service):
    _patch_fulfilment(monkeypatch)
    bot = _bot()
    async with memory_session(monkeypatch, list(Base.metadata.sorted_tables)) as db:
        user, subscription = await _seed(db, is_trial=True)
        old_end = subscription.end_date
        await cart_service.save_user_cart(USER_ID, _bound_extend_cart())

        assert await invoice.finish_checkout(db, user, bot, 15000, {'checkout_id': TOKEN})
        db.expire_all()
        after = await db.get(Subscription, SUB_ID)

    assert after.is_trial is False
    assert after.end_date > old_end
    text = bot.send_message.await_args.kwargs['text']
    assert 'Подписка активирована' in text
    assert (
        bot.send_message.await_args.kwargs['reply_markup'].inline_keyboard[0][0].callback_data == 'subscription_connect'
    )


async def test_real_fulfilment_reports_credit_when_price_grew(monkeypatch, cart_service):
    """Цена выросла после оформления: молча не списываем, оставляем деньги и кнопку повтора."""
    _patch_fulfilment(monkeypatch, price=PRICE + 5000)
    bot = _bot()
    async with memory_session(monkeypatch, list(Base.metadata.sorted_tables)) as db:
        user, _ = await _seed(db)
        await cart_service.save_user_cart(USER_ID, _bound_extend_cart())

        handled = await invoice.finish_checkout(db, user, bot, 15000, {'checkout_id': TOKEN})
        db.expire_all()
        after = await db.get(User, USER_ID)

    assert handled is True
    assert after.balance_kopeks == BALANCE
    message = bot.send_message.await_args.kwargs
    assert 'Баланс пополнен' in message['text'] and 'Не удалось автоматически оформить подписку' in message['text']
    assert message['reply_markup'].inline_keyboard[0][0].callback_data == 'return_to_saved_cart'
    assert cart_service._redis_client.storage.get(f'checkout_claim:{USER_ID}:{TOKEN}') is None
    assert await cart_service.get_user_cart(USER_ID) is not None


async def test_real_fulfilment_extends_and_second_call_does_not_double_charge(monkeypatch, cart_service):
    _patch_fulfilment(monkeypatch)
    bot = _bot()
    async with memory_session(monkeypatch, list(Base.metadata.sorted_tables)) as db:
        user, subscription = await _seed(db)
        old_end = subscription.end_date
        await cart_service.save_user_cart(USER_ID, _bound_extend_cart())

        assert await invoice.finish_checkout(db, user, bot, 15000, {'checkout_id': TOKEN})
        assert await invoice.finish_checkout(db, user, bot, 15000, {'checkout_id': TOKEN})
        db.expire_all()
        after = await db.get(User, USER_ID)
        after_sub = await db.get(Subscription, SUB_ID)

    assert after.balance_kopeks == BALANCE - PRICE
    assert after_sub.end_date >= old_end + timedelta(days=29)
    assert bot.send_message.await_count == 2
    texts = [call.kwargs['text'] for call in bot.send_message.await_args_list]
    assert sum('Подписка продлена' in t for t in texts) == 1
    assert sum('уже обрабатывается' in t for t in texts) == 1


async def test_plain_topup_does_not_consume_bound_cart(monkeypatch, cart_service):
    """Обычное пополнение при живой привязанной корзине остаётся обычным."""
    from app.services.payment import common

    monkeypatch.setattr(common, 'notify_email_user_topup', AsyncMock(return_value=None))
    monkeypatch.setattr(common, 'user_cart_service', cart_service)
    monkeypatch.setattr(auto, 'SubscriptionService', _PanelStub)
    monkeypatch.setattr(auto, 'AdminNotificationService', _AdminNotifyStub)
    async with memory_session(monkeypatch, list(Base.metadata.sorted_tables)) as db:
        user, _ = await _seed(db)
        await cart_service.save_user_cart(USER_ID, _bound_extend_cart())

        await common.send_cart_notification_after_topup(user, 15000, db, None)
        db.expire_all()
        after = await db.get(User, USER_ID)

    assert after.balance_kopeks == BALANCE
    assert await cart_service.get_user_cart(USER_ID) is not None


async def test_claim_ttl_outlives_the_cart(monkeypatch):
    monkeypatch.setattr(settings, 'CART_TTL_SECONDS', 3600)
    assert invoice._claim_ttl() > 3600


async def test_find_bound_checkout_token_matches_only_the_same_order(cart_service):
    """A manual purchase must not adopt a cart for another subscription/tariff."""
    await cart_service.save_user_cart(
        USER_ID,
        {
            **_bound_extend_cart('bbbbbbbbbbbbbbbb'),
            'tariff_id': 3,
        },
    )

    assert (
        await invoice.find_bound_checkout_token(
            USER_ID,
            subscription_id=SUB_ID,
            tariff_id=3,
            period_days=30,
            cart_modes={'extend'},
        )
        == 'bbbbbbbbbbbbbbbb'
    )
    assert (
        await invoice.find_bound_checkout_token(
            USER_ID,
            subscription_id=SUB_ID + 1,
            tariff_id=3,
            period_days=30,
            cart_modes={'extend'},
        )
        is None
    )
    assert (
        await invoice.find_bound_checkout_token(
            USER_ID,
            subscription_id=SUB_ID,
            tariff_id=4,
            period_days=30,
            cart_modes={'extend'},
        )
        is None
    )


async def test_manual_claim_is_bound_to_the_confirmed_order_not_newer_cart(cart_service):
    """Confirming order A must not consume (or block) a newer checkout B."""
    older = 'aaaaaaaaaaaaaaaa'
    newer = 'bbbbbbbbbbbbbbbb'
    await cart_service.save_user_cart(USER_ID, {'checkout_id': newer, 'user_id': USER_ID})

    # A is not even live any more (provider may have deleted it), but the
    # manual confirmation still names A explicitly and claims exactly A.
    claimed, busy = await invoice.begin_manual_checkout(USER_ID, older)
    assert (claimed, busy) == (older, False)
    assert (await cart_service.get_user_cart(USER_ID))['checkout_id'] == newer

    # The newer cart B is untouched by finishing A.
    await invoice.finish_manual_checkout(USER_ID, older)
    assert (await cart_service.get_user_cart(USER_ID))['checkout_id'] == newer
    assert cart_service._redis_client.storage[f'checkout_claim:{USER_ID}:{older}'] == invoice.CLAIM_DONE

    # A late manual confirmation of the already-fulfilled A sees DONE even
    # though the live cart is B (this was the double-debit window).
    claimed_again, busy_again = await invoice.begin_manual_checkout(USER_ID, older)
    assert (claimed_again, busy_again) == (older, True)


async def test_saved_offer_survives_cart_deletion_and_blocks_replay(cart_service):
    """A rendered order keeps its identity after the provider consumed the cart."""
    cart = {
        'cart_mode': 'extend',
        'subscription_id': SUB_ID,
        'period_days': 30,
        'total_price': PRICE,
        'user_id': USER_ID,
    }
    token = await invoice.save_checkout(USER_ID, cart)
    assert token
    cart_service._redis_client.storage[f'checkout_claim:{USER_ID}:{token}'] = invoice.CLAIM_DONE
    await cart_service.delete_cart_version(USER_ID, token)
    assert await cart_service.get_user_cart(USER_ID) is None

    resolved = await invoice.resolve_manual_checkout_token(
        USER_ID,
        action='extend',
        subscription_id=SUB_ID,
        period_days=30,
        cart_modes={'extend'},
    )
    assert resolved == token
    claimed, busy = await invoice.begin_manual_checkout(USER_ID, resolved)
    assert (claimed, busy) == (token, True)


async def test_unpaid_offer_does_not_block_a_plain_purchase(cart_service):
    """An abandoned checkout (no claim, no cart) is safe to replace with balance."""
    cart = {
        'cart_mode': 'extend',
        'subscription_id': SUB_ID,
        'period_days': 30,
        'total_price': PRICE,
        'user_id': USER_ID,
    }
    token = await invoice.save_checkout(USER_ID, cart)
    assert token
    await cart_service.delete_cart_version(USER_ID, token)

    assert (
        await invoice.resolve_manual_checkout_token(
            USER_ID,
            action='extend',
            subscription_id=SUB_ID,
            period_days=30,
            cart_modes={'extend'},
        )
        is None
    )


async def test_offer_identity_does_not_adopt_a_newer_cart(cart_service):
    """An old order must not capture a newer cart with the same parameters."""
    older = {
        'cart_mode': 'extend',
        'subscription_id': SUB_ID,
        'period_days': 30,
        'total_price': PRICE,
        'user_id': USER_ID,
    }
    older_token = await invoice.save_checkout(USER_ID, older)
    assert older_token
    await cart_service.delete_cart_version(USER_ID, older_token)

    newer = 'bbbbbbbbbbbbbbbb'
    await cart_service.save_user_cart(
        USER_ID,
        {
            'checkout_id': newer,
            'cart_mode': 'extend',
            'subscription_id': SUB_ID + 1,
            'period_days': 30,
            'total_price': PRICE,
            'user_id': USER_ID,
        },
    )

    # The old order's offer is gone; a live cart for a different subscription
    # must not be adopted as a compatibility fallback.
    assert (
        await invoice.resolve_manual_checkout_token(
            USER_ID,
            action='extend',
            subscription_id=SUB_ID,
            period_days=30,
            cart_modes={'extend'},
        )
        is None
    )
    survivor = await cart_service.get_user_cart(USER_ID)
    assert survivor is not None and survivor['checkout_id'] == newer


class _FlakyBot:
    """Fails its first N sends, then records successful messages."""

    def __init__(self, failures: int):
        self.failures = failures
        self.calls = 0
        self.sent: list[dict] = []

    async def send_message(self, **kwargs):
        self.calls += 1
        if self.calls <= self.failures:
            raise RuntimeError('telegram is down')
        self.sent.append(kwargs)


async def test_delivery_failure_falls_back_without_second_debit(monkeypatch, cart_service):
    """Provider-level fallback delivers the result after a Telegram failure.

    The primary HTML message and the local plain-text retry both fail; the
    fallback in ``complete_topup_after_credit`` must send again, never buy the
    cart a second time.
    """
    from app.services.payment import common

    _patch_fulfilment(monkeypatch)
    legacy = AsyncMock(return_value=False)
    monkeypatch.setattr(common, 'send_cart_notification_after_topup', legacy)

    async with memory_session(monkeypatch, list(Base.metadata.sorted_tables)) as db:
        user, subscription = await _seed(db)
        old_end = subscription.end_date
        # Providers credit the balance before calling complete_topup_after_credit.
        user.balance_kopeks += 15000
        await db.commit()
        await cart_service.save_user_cart(USER_ID, _bound_extend_cart())

        bot = _FlakyBot(failures=2)
        handled = await common.complete_topup_after_credit(db, user, 15000, bot, {'checkout_id': TOKEN})

        db.expire_all()
        after_user = await db.get(User, USER_ID)
        after_sub = await db.get(Subscription, SUB_ID)

    assert handled is True
    legacy.assert_not_awaited()
    assert bot.calls == 3
    assert len(bot.sent) == 1
    assert 'Платёж получен' in bot.sent[0]['text']
    assert 'Проверьте статус подписки' in bot.sent[0]['text']
    assert after_user.balance_kopeks == BALANCE + 15000 - PRICE
    assert after_sub.end_date >= old_end + timedelta(days=29)
    assert cart_service._redis_client.storage[f'checkout_claim:{USER_ID}:{TOKEN}'] == invoice.CLAIM_DONE
    assert await cart_service.get_user_cart(USER_ID) is None
