"""Review fixes: stale checkout must not create or hijack another order.

These tests exercise the real handlers (stale screen, purchase/tariff flow,
typed-amount handler, insufficient screen), not render stubs alone.
"""

from __future__ import annotations

import fnmatch
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.config import settings
from app.handlers.balance import main as balance_main
from app.handlers.subscription import purchase as purchase_mod, stale_checkout, tariff_purchase
from app.services import subscription_invoice as invoice
from app.services.user_cart_service import UserCartService
from app.states import BalanceStates


TOKEN = 'abcdef1234567890'
OTHER_TOKEN = 'bbbbbbbbbbbbbbbb'
USER_ID = 12
SUB_ID = 42
OTHER_SUB_ID = 77


class _MockRedis:
    def __init__(self):
        self.storage: dict[str, str] = {}

    async def set(self, key, value, *, nx=False, ex=None):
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
        for key in keys:
            self.storage.pop(key, None)
        return 1

    async def exists(self, key):
        return 1 if key in self.storage else 0

    async def scan(self, cursor=0, match=None, count=50):
        return 0, [k for k in self.storage if match is None or fnmatch.fnmatch(k, match)]


class _State:
    def __init__(self, data=None):
        self.data: dict = dict(data or {})

    async def get_data(self):
        return dict(self.data)

    async def update_data(self, **kwargs):
        self.data.update(kwargs)

    async def set_data(self, value):
        self.data = dict(value)

    async def set_state(self, value):
        self.data['_state'] = value

    async def get_state(self):
        value = self.data.get('_state')
        return getattr(value, 'state', value)

    async def clear(self):
        self.data.clear()


@pytest.fixture
def cart_service(monkeypatch):
    service = UserCartService()
    service._redis_client = _MockRedis()
    service._initialized = True
    monkeypatch.setattr(invoice, 'user_cart_service', service)
    monkeypatch.setattr(type(settings), 'is_tariffs_mode', lambda self: False)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(type(settings), 'is_subscription_auto_checkout_enabled', lambda self: True)
    return service


def _user(balance=0, subscription=None):
    return SimpleNamespace(
        id=USER_ID,
        telegram_id=555,
        language='ru',
        balance_kopeks=balance,
        subscription=subscription,
        promo_group_id=None,
        get_primary_promo_group=lambda: None,
        get_promo_group=lambda: None,
        get_promo_discount=lambda category, period_days=None: 0,
        is_trial_already_used=lambda: False,
    )


def _callback(data='menu_buy'):
    return SimpleNamespace(
        data=data,
        message=SimpleNamespace(edit_text=AsyncMock(), answer=AsyncMock(), message_id=5),
        answer=AsyncMock(),
        bot=AsyncMock(),
    )


def _cart(token=TOKEN, **overrides):
    cart = {
        'user_id': USER_ID,
        'checkout_id': token,
        'cart_mode': 'extend',
        'subscription_id': SUB_ID,
        'period_days': 30,
        'total_price': 10000,
    }
    cart.update(overrides)
    return cart


def _subscription(sub_id=SUB_ID, user_id=USER_ID, **overrides):
    subscription = SimpleNamespace(
        id=sub_id,
        user_id=user_id,
        is_trial=False,
        tariff_id=None,
        end_date=datetime(2027, 1, 1, tzinfo=UTC),
        connected_squads=['squad'],
        traffic_limit_gb=100,
        device_limit=1,
    )
    subscription.__dict__.update(overrides)
    return subscription


def _tariff(**overrides):
    tariff = SimpleNamespace(
        id=7,
        name='Daily',
        is_active=True,
        is_daily=True,
        daily_price_kopeks=5000,
        traffic_limit_gb=100,
        device_limit=1,
        allowed_squads=[],
        period_prices={},
        min_days=1,
        max_days=365,
        min_traffic_gb=1,
        max_traffic_gb=100,
        is_highlighted=False,
    )
    tariff.__dict__.update(overrides)
    tariff.can_purchase_custom_days = lambda: False
    tariff.can_purchase_custom_traffic = lambda: False
    return tariff


def _callback_data(markup) -> list[str]:
    return [button.callback_data or '' for row in markup.inline_keyboard for button in row]


def _has_token(markup) -> bool:
    return any('|' in data for data in _callback_data(markup))


def _patch_tariffs(monkeypatch, tariff):
    monkeypatch.setattr(type(settings), 'is_tariffs_mode', lambda self: True)
    monkeypatch.setattr(
        'app.database.crud.tariff.get_all_active_tariffs',
        AsyncMock(return_value=[tariff]),
    )
    monkeypatch.setattr(tariff_purchase, 'get_tariffs_for_user', AsyncMock(return_value=[tariff]))
    monkeypatch.setattr(tariff_purchase, 'get_tariff_by_id', AsyncMock(return_value=tariff))
    monkeypatch.setattr(tariff_purchase, 'get_subscription_by_user_id', AsyncMock(return_value=None))
    monkeypatch.setattr(tariff_purchase, '_get_user_period_discount', lambda user, days: (0, 0, 0))
    monkeypatch.setattr(tariff_purchase, 'get_user_active_promo_discount_percent', lambda user: 0)


@pytest.mark.asyncio
async def test_tariffs_single_daily_stale_render_mints_no_quote(cart_service, monkeypatch):
    _patch_tariffs(monkeypatch, _tariff())
    quote = AsyncMock(return_value='quote-id')
    monkeypatch.setattr(tariff_purchase, '_new_daily_quote', quote)
    await invoice.remember_checkout_route(USER_ID, _cart(cart_mode='purchase', subscription_id=None), TOKEN)
    callback = _callback()

    status = await invoice.inspect_checkout(USER_ID, TOKEN)
    await stale_checkout.handle_stale_checkout(
        callback,
        _State(),
        _user(balance=100000),
        AsyncMock(),
        TOKEN,
        status,
    )

    quote.assert_not_awaited()
    assert await cart_service.get_user_cart(USER_ID) is None
    text = callback.message.edit_text.await_args.args[0]
    assert 'Заказ не создан' in text
    markup = callback.message.edit_text.await_args.kwargs['reply_markup']
    assert 'tariff_select:7' in _callback_data(markup)
    assert not _has_token(markup)


@pytest.mark.asyncio
async def test_tariffs_single_daily_stale_tap_never_overwrites_a_newer_cart(cart_service, monkeypatch):
    _patch_tariffs(monkeypatch, _tariff())
    safe_screen = AsyncMock()
    monkeypatch.setattr(stale_checkout, 'show_subscription_info', safe_screen)

    await cart_service.save_user_cart(USER_ID, _cart(OTHER_TOKEN))
    await invoice.remember_checkout_route(USER_ID, _cart(cart_mode='purchase', subscription_id=None), TOKEN)
    state = _State(
        {
            'checkout_token': OTHER_TOKEN,
            'awaiting_topup_amount': True,
            'payment_method': 'yookassa',
            '_state': BalanceStates.waiting_for_amount,
        }
    )

    status = await invoice.inspect_checkout(USER_ID, TOKEN)
    assert status.state == invoice.CHECKOUT_EXPIRED
    callback = _callback()

    await stale_checkout.handle_stale_checkout(callback, state, _user(), AsyncMock(), TOKEN, status)

    survivor = await cart_service.get_user_cart(USER_ID)
    assert survivor is not None and survivor['checkout_id'] == OTHER_TOKEN
    assert state.data['checkout_token'] == OTHER_TOKEN
    assert state.data['payment_method'] == 'yookassa'
    assert state.data.get('_state') == BalanceStates.waiting_for_amount
    # Второй ревью: маршрут A известен, поэтому вместо общей карточки подписки
    # восстанавливается экран этого заказа — но только для чтения.
    safe_screen.assert_not_awaited()
    assert 'Daily' in callback.message.edit_text.await_args.args[0]
    markup = callback.message.edit_text.await_args.kwargs['reply_markup']
    assert not _has_token(markup)
    assert all('topup_' not in data for data in _callback_data(markup))


@pytest.mark.asyncio
async def test_tariffs_single_daily_stale_render_creates_no_order(cart_service, monkeypatch):
    _patch_tariffs(monkeypatch, _tariff())
    await invoice.remember_checkout_route(USER_ID, _cart(cart_mode='purchase', subscription_id=None), TOKEN)
    state = _State()
    callback = _callback()

    status = await invoice.inspect_checkout(USER_ID, TOKEN)
    assert status.state == invoice.CHECKOUT_EXPIRED

    await stale_checkout.handle_stale_checkout(callback, state, _user(), AsyncMock(), TOKEN, status)

    assert await cart_service.get_user_cart(USER_ID) is None
    callback.message.edit_text.assert_awaited_once()
    text = callback.message.edit_text.await_args.args[0]
    assert 'Daily' in text
    markup = callback.message.edit_text.await_args.kwargs['reply_markup']
    assert not _has_token(markup)
    assert 'balance_topup' in _callback_data(markup)
    assert not any(data.startswith('tariff_select:') for data in _callback_data(markup))


@pytest.mark.asyncio
async def test_stale_tap_keeps_a_newer_fsm_amount_input_alive(cart_service, monkeypatch):
    monkeypatch.setattr(purchase_mod, '_build_subscription_period_prompt', AsyncMock(return_value='Выберите период'))
    safe_screen = AsyncMock()
    monkeypatch.setattr(stale_checkout, 'show_subscription_info', safe_screen)

    await cart_service.save_user_cart(USER_ID, _cart(OTHER_TOKEN))
    await invoice.remember_checkout_route(USER_ID, _cart(cart_mode='purchase', subscription_id=None), TOKEN)
    original = {
        'checkout_token': OTHER_TOKEN,
        'awaiting_topup_amount': True,
        'payment_method': 'yookassa',
        '_state': BalanceStates.waiting_for_amount,
    }
    state = _State(dict(original))

    status = await invoice.inspect_checkout(USER_ID, TOKEN)
    callback = _callback()
    await stale_checkout.handle_stale_checkout(callback, state, _user(), AsyncMock(), TOKEN, status)

    for key, value in original.items():
        assert state.data.get(key) == value
    survivor = await cart_service.get_user_cart(USER_ID)
    assert survivor is not None and survivor['checkout_id'] == OTHER_TOKEN
    # Маршрут A известен: показываем его выбор периода, но только для чтения,
    # поэтому ввод суммы заказа B остаётся нетронутым.
    safe_screen.assert_not_awaited()
    callback.message.edit_text.assert_awaited_once()
    entries = _callback_data(callback.message.edit_text.await_args.kwargs['reply_markup'])
    assert any(entry.startswith(purchase_mod.STALE_PERIOD_CALLBACK_PREFIX) for entry in entries)
    assert not _has_token(callback.message.edit_text.await_args.kwargs['reply_markup'])


@pytest.mark.asyncio
async def test_old_fsm_input_is_finished_even_when_a_newer_cart_is_live(cart_service, monkeypatch):
    safe_screen = AsyncMock()
    monkeypatch.setattr(stale_checkout, 'show_subscription_info', safe_screen)
    monkeypatch.setattr(purchase_mod, '_build_subscription_period_prompt', AsyncMock(return_value='Выберите период'))
    await cart_service.save_user_cart(USER_ID, _cart(OTHER_TOKEN))
    await invoice.remember_checkout_route(USER_ID, _cart(cart_mode='purchase', subscription_id=None), TOKEN)
    state = _State(
        {
            'checkout_token': TOKEN,
            'awaiting_topup_amount': True,
            'payment_method': 'yookassa',
            '_state': BalanceStates.waiting_for_amount,
        }
    )

    status = await invoice.inspect_checkout(USER_ID, TOKEN)
    assert status.state == invoice.CHECKOUT_EXPIRED
    callback = _callback()
    await stale_checkout.handle_stale_checkout(callback, state, _user(), AsyncMock(), TOKEN, status)

    assert state.data == {}
    survivor = await cart_service.get_user_cart(USER_ID)
    assert survivor is not None and survivor['checkout_id'] == OTHER_TOKEN
    safe_screen.assert_not_awaited()
    entries = _callback_data(callback.message.edit_text.await_args.kwargs['reply_markup'])
    assert any(entry.startswith(purchase_mod.STALE_PERIOD_CALLBACK_PREFIX) for entry in entries)


@pytest.mark.asyncio
async def test_stale_renewal_of_non_current_subscription_shows_safe_screen(cart_service, monkeypatch):
    current = _subscription(OTHER_SUB_ID)
    stale = _subscription(SUB_ID)
    monkeypatch.setattr(stale_checkout, 'get_subscription_by_id_for_user', AsyncMock(return_value=stale))
    safe_screen = AsyncMock()
    monkeypatch.setattr(stale_checkout, 'show_subscription_info', safe_screen)
    monkeypatch.setattr(purchase_mod, '_get_promo_offer_discount_percent', lambda user: 0)
    monkeypatch.setattr(purchase_mod, '_build_promo_group_discount_text', AsyncMock(return_value=''))
    monkeypatch.setattr(purchase_mod, '_get_promo_offer_hint', AsyncMock(return_value=''))
    monkeypatch.setattr(
        'app.services.pricing_engine.pricing_engine.calculate_renewal_price',
        AsyncMock(
            return_value=SimpleNamespace(
                original_total=10000,
                final_total=10000,
                promo_offer_discount=0,
                breakdown={},
            )
        ),
    )

    await invoice.remember_checkout_route(USER_ID, _cart(cart_mode='extend', subscription_id=SUB_ID), TOKEN)
    callback = _callback()
    status = await invoice.inspect_checkout(USER_ID, TOKEN)
    assert status.state == invoice.CHECKOUT_EXPIRED

    await stale_checkout.handle_stale_checkout(
        callback,
        _State(),
        _user(subscription=current),
        AsyncMock(),
        TOKEN,
        status,
    )

    safe_screen.assert_awaited_once()
    callback.message.edit_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_stale_renewal_of_current_subscription_still_renders_periods(cart_service, monkeypatch):
    current = _subscription(SUB_ID)
    monkeypatch.setattr(stale_checkout, 'get_subscription_by_id_for_user', AsyncMock(return_value=current))
    safe_screen = AsyncMock()
    monkeypatch.setattr(stale_checkout, 'show_subscription_info', safe_screen)
    monkeypatch.setattr(purchase_mod, '_get_promo_offer_discount_percent', lambda user: 0)
    monkeypatch.setattr(purchase_mod, '_build_promo_group_discount_text', AsyncMock(return_value=''))
    monkeypatch.setattr(purchase_mod, '_get_promo_offer_hint', AsyncMock(return_value=''))
    monkeypatch.setattr(
        'app.services.pricing_engine.pricing_engine.calculate_renewal_price',
        AsyncMock(
            return_value=SimpleNamespace(
                original_total=10000,
                final_total=10000,
                promo_offer_discount=0,
                breakdown={},
            )
        ),
    )

    await invoice.remember_checkout_route(USER_ID, _cart(cart_mode='extend', subscription_id=SUB_ID), TOKEN)
    callback = _callback()
    status = await invoice.inspect_checkout(USER_ID, TOKEN)

    await stale_checkout.handle_stale_checkout(
        callback,
        _State(),
        _user(subscription=current),
        AsyncMock(),
        TOKEN,
        status,
    )

    safe_screen.assert_not_awaited()
    callback.message.edit_text.assert_awaited_once()
    markup = callback.message.edit_text.await_args.kwargs['reply_markup']
    assert any(data.startswith('extend_period_') for data in _callback_data(markup))


@pytest.mark.asyncio
async def test_paid_same_order_finishes_its_amount_input(cart_service, monkeypatch):
    monkeypatch.setattr(stale_checkout, 'show_subscription_info', AsyncMock())
    cart_service._redis_client.storage[f'checkout_claim:{USER_ID}:{TOKEN}'] = invoice.CLAIM_DONE
    state = _State(
        {
            'checkout_token': TOKEN,
            'awaiting_topup_amount': True,
            'payment_method': 'yookassa',
            '_state': BalanceStates.waiting_for_amount,
        }
    )

    status = await invoice.inspect_checkout(USER_ID, TOKEN)
    assert status.state == invoice.CHECKOUT_PAID
    await stale_checkout.handle_stale_checkout(_callback(), state, _user(), AsyncMock(), TOKEN, status)

    assert state.data == {}


@pytest.mark.asyncio
async def test_disabled_switch_uses_tiny_shortage_amount_screen_without_token(monkeypatch):
    monkeypatch.setattr(type(settings), 'is_subscription_auto_checkout_enabled', lambda self: False)
    monkeypatch.setattr(
        balance_main,
        'get_payment_methods_keyboard',
        lambda amount, language='ru', **kwargs: InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text='YooKassa', callback_data='topup_yookassa')]]
        ),
    )
    monkeypatch.setattr(
        balance_main,
        '_get_method_limits_map',
        AsyncMock(return_value={'yookassa': (10000, 100000)}),
    )
    callback = _callback()
    state = _State({'period_days': 30})

    await purchase_mod._show_insufficient_checkout(
        callback,
        _user(),
        AsyncMock(),
        {'period_days': 30, 'cart_mode': 'purchase'},
        100,
        '⚠️ <b>Недостаточно средств</b>',
        resume_callback=None,
        state=state,
    )

    text = callback.message.edit_text.await_args.args[0]
    assert 'Пополнение баланса' in text
    assert state.data.get('_state') == BalanceStates.waiting_for_amount
    assert state.data.get('awaiting_topup_amount') is True
    assert state.data.get('payment_method') is None
    assert not state.data.get('checkout_token')


@pytest.mark.asyncio
async def test_typed_amount_expiry_finishes_input_and_links_to_subscription(cart_service, monkeypatch):
    route = AsyncMock(return_value=True)
    monkeypatch.setattr(balance_main, 'route_payment_by_method', route)
    state = _State(
        {
            'checkout_token': TOKEN,
            'awaiting_topup_amount': False,
            'payment_method': 'yookassa',
            '_state': BalanceStates.waiting_for_amount,
        }
    )
    message = SimpleNamespace(text='500', answer=AsyncMock())

    await balance_main.process_topup_amount(message, _user(), state)

    assert route.assert_not_awaited() is None
    assert state.data == {}
    message.answer.assert_awaited_once()
    assert 'Срок действия заказа истёк' in message.answer.await_args.args[0]
    markup = message.answer.await_args.kwargs['reply_markup']
    assert _callback_data(markup) == ['menu_subscription']
