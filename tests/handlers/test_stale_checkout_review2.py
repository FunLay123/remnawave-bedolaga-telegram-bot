"""Second review: screen/charge parity, stale markers, renewal and read-only restore.

Each test drives a real handler (stale screen, custom tariff render/confirm,
multi-tariff renewal render) instead of asserting on render stubs.
"""

from __future__ import annotations

import fnmatch
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.config import settings
from app.handlers.balance import main as balance_main
from app.handlers.subscription import purchase as purchase_mod, stale_checkout, tariff_purchase
from app.middlewares.checkout_screen import CheckoutScreenMiddleware
from app.services import subscription_invoice as invoice
from app.services.user_cart_service import UserCartService
from app.states import BalanceStates, SubscriptionStates


TOKEN = 'abcdef1234567890'
OTHER_TOKEN = 'bbbbbbbbbbbbbbbb'
USER_ID = 12
SUB_ID = 42
OTHER_SUB_ID = 77
TARIFF_ID = 7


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
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    return service


def _user(balance=100_000, subscription=None):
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
        status='active',
        end_date=datetime(2027, 1, 1, tzinfo=UTC),
        connected_squads=['squad'],
        traffic_limit_gb=100,
        device_limit=1,
    )
    subscription.__dict__.update(overrides)
    return subscription


def _custom_tariff(**overrides):
    tariff = SimpleNamespace(
        id=TARIFF_ID,
        name='Custom',
        description='Описание',
        is_active=True,
        is_daily=False,
        period_prices={'30': 10000, '90': 25000},
        price_per_day=300,
        daily_price_kopeks=0,
        traffic_limit_gb=100,
        device_limit=2,
        allowed_squads=['squad'],
        min_days=7,
        max_days=90,
        min_traffic_gb=1,
        max_traffic_gb=100,
        is_highlighted=False,
        highlight_period_days=None,
        server_traffic_limits=None,
    )
    tariff.__dict__.update(overrides)
    tariff.can_purchase_custom_days = lambda: True
    tariff.can_purchase_custom_traffic = lambda: False
    return tariff


def _period_tariff(**overrides):
    tariff = _custom_tariff(**overrides)
    tariff.can_purchase_custom_days = lambda: False
    tariff.can_purchase_custom_traffic = lambda: False
    return tariff


def _daily_tariff(**overrides):
    tariff = _period_tariff(
        is_daily=True,
        daily_price_kopeks=5000,
        **overrides,
    )
    return tariff


def _pricing(total=10000, base=None):
    return SimpleNamespace(
        final_total=total,
        original_total=base if base is not None else total,
        base_price=base if base is not None else total,
        traffic_price=0,
        promo_offer_discount=0,
        promo_group_discount=0,
        breakdown={'offer_discount_pct': 0},
    )


def _callback_data(markup) -> list[str]:
    return [button.callback_data or '' for row in markup.inline_keyboard for button in row]


def _patch_tariffs(monkeypatch, tariff, *, single=True):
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
    monkeypatch.setattr(
        'app.services.pricing_engine.pricing_engine.calculate_tariff_purchase_price',
        AsyncMock(return_value=_pricing()),
    )
    monkeypatch.setattr(tariff_purchase, 'format_custom_tariff_preview', AsyncMock(return_value='ПРЕВЬЮ'))


# ── 1. Custom tariff: screen parameters, not foreign FSM values ──────────────


@pytest.mark.asyncio
async def test_custom_days_stale_screen_never_offers_a_foreign_fsm_confirmation(cart_service, monkeypatch):
    """A read-only replacement must not expose a confirm button at all.

    It renders the minimum days/traffic without initialising the FSM, so a
    confirmation taken from the old state would charge other parameters and
    other prices than the ones on the screen.
    """
    _patch_tariffs(monkeypatch, _custom_tariff())
    await invoice.remember_checkout_route(USER_ID, _cart(cart_mode='purchase', subscription_id=None), TOKEN)
    state = _State({'custom_days': 90, 'custom_traffic_gb': 100})
    callback = _callback()

    status = await invoice.inspect_checkout(USER_ID, TOKEN)
    assert status.state == invoice.CHECKOUT_EXPIRED
    await stale_checkout.handle_stale_checkout(callback, state, _user(), AsyncMock(), TOKEN, status)

    markup = callback.message.edit_text.await_args.kwargs['reply_markup']
    data = _callback_data(markup)
    assert not any(entry.startswith('custom_confirm:') for entry in data)
    assert not any(entry.startswith('custom_days:') for entry in data)
    assert not any(entry.startswith('custom_traffic:') for entry in data)
    assert f'tariff_select:{TARIFF_ID}' in data
    text = callback.message.edit_text.await_args.args[0]
    assert 'Заказ не создан' in text
    assert await cart_service.get_user_cart(USER_ID) is None
    assert state.data['custom_days'] == 90


# ── 2. Stale markers: the typed-amount token wins ────────────────────────────


@pytest.mark.asyncio
async def test_stale_clear_keeps_the_input_token_of_another_order():
    state = _State(
        {
            'checkout_id': TOKEN,
            'checkout_token': OTHER_TOKEN,
            'awaiting_topup_amount': True,
            'payment_method': 'yookassa',
            '_state': BalanceStates.waiting_for_amount,
        }
    )

    await invoice.clear_checkout_state(state, TOKEN, finish_input=True)

    assert state.data['checkout_token'] == OTHER_TOKEN
    assert state.data['awaiting_topup_amount'] is True
    assert state.data['payment_method'] == 'yookassa'
    assert state.data['_state'] == BalanceStates.waiting_for_amount
    assert state.data.get('checkout_id') is None


@pytest.mark.asyncio
async def test_stale_tap_does_not_end_another_orders_amount_prompt(cart_service, monkeypatch):
    monkeypatch.setattr(type(settings), 'is_tariffs_mode', lambda self: False)
    monkeypatch.setattr(stale_checkout, 'show_subscription_info', AsyncMock())
    await cart_service.save_user_cart(USER_ID, _cart(OTHER_TOKEN))
    await invoice.remember_checkout_route(USER_ID, _cart(cart_mode='purchase', subscription_id=None), TOKEN)
    state = _State(
        {
            'checkout_id': TOKEN,
            'checkout_token': OTHER_TOKEN,
            'awaiting_topup_amount': True,
            'payment_method': 'yookassa',
            '_state': BalanceStates.waiting_for_amount,
        }
    )

    status = await invoice.inspect_checkout(USER_ID, TOKEN)
    await stale_checkout.handle_stale_checkout(_callback(), state, _user(), AsyncMock(), TOKEN, status)

    assert state.data['checkout_token'] == OTHER_TOKEN
    assert state.data['awaiting_topup_amount'] is True
    assert state.data['payment_method'] == 'yookassa'
    assert state.data['_state'] == BalanceStates.waiting_for_amount
    assert await cart_service.get_user_cart(USER_ID) is not None


# ── 3. Multi-tariff renewal with the explicit id in the callback ─────────────


@pytest.mark.asyncio
async def test_multi_tariff_renewal_route_ignores_another_fsm_subscription(cart_service, monkeypatch):
    tariff = _period_tariff()
    subscription = _subscription(tariff_id=TARIFF_ID)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: True)
    monkeypatch.setattr(stale_checkout, 'get_subscription_by_id_for_user', AsyncMock(return_value=subscription))
    monkeypatch.setattr(tariff_purchase, 'get_subscription_by_id_for_user', AsyncMock(return_value=subscription))
    monkeypatch.setattr(tariff_purchase, 'get_tariff_by_id', AsyncMock(return_value=tariff))
    monkeypatch.setattr('app.database.crud.tariff.get_tariff_by_id', AsyncMock(return_value=tariff))
    monkeypatch.setattr(tariff_purchase, 'get_user_active_promo_discount_percent', lambda user: 0)
    safe_screen = AsyncMock()
    monkeypatch.setattr(stale_checkout, 'show_subscription_info', safe_screen)

    await invoice.remember_checkout_route(USER_ID, _cart(cart_mode='extend', subscription_id=SUB_ID), TOKEN)
    state = _State({'active_subscription_id': OTHER_SUB_ID})
    callback = _callback()
    status = await invoice.inspect_checkout(USER_ID, TOKEN)
    assert status.state == invoice.CHECKOUT_EXPIRED

    await stale_checkout.handle_stale_checkout(callback, state, _user(), AsyncMock(), TOKEN, status)

    safe_screen.assert_not_awaited()
    markup = callback.message.edit_text.await_args.kwargs['reply_markup']
    assert any(entry.startswith(f'tariff_extend:{SUB_ID}:{TARIFF_ID}:') for entry in _callback_data(markup)), (
        'экран продления обязан называть подписку в callback'
    )
    assert state.data['active_subscription_id'] == OTHER_SUB_ID


@pytest.mark.asyncio
async def test_classic_renewal_without_the_current_subscription_still_guesses_nothing(cart_service, monkeypatch):
    """The protection for period-only renewal buttons ("extend_period_N") stays."""
    stale = _subscription(SUB_ID)
    current = _subscription(OTHER_SUB_ID)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: True)
    monkeypatch.setattr(stale_checkout, 'get_subscription_by_id_for_user', AsyncMock(return_value=stale))
    safe_screen = AsyncMock()
    monkeypatch.setattr(stale_checkout, 'show_subscription_info', safe_screen)

    await invoice.remember_checkout_route(USER_ID, _cart(cart_mode='extend', subscription_id=SUB_ID), TOKEN)
    callback = _callback()
    status = await invoice.inspect_checkout(USER_ID, TOKEN)

    await stale_checkout.handle_stale_checkout(
        callback,
        _State({'active_subscription_id': OTHER_SUB_ID}),
        _user(subscription=current),
        AsyncMock(),
        TOKEN,
        status,
    )

    safe_screen.assert_awaited_once()
    callback.message.edit_text.assert_not_awaited()


# ── 4. Read-only restore of route A next to a live order B ───────────────────


@pytest.mark.asyncio
async def test_live_newer_order_restores_the_period_screen_without_writes(cart_service, monkeypatch):
    tariff = _period_tariff()
    _patch_tariffs(monkeypatch, tariff)
    safe_screen = AsyncMock()
    monkeypatch.setattr(stale_checkout, 'show_subscription_info', safe_screen)

    await cart_service.save_user_cart(USER_ID, _cart(OTHER_TOKEN))
    await invoice.remember_checkout_route(
        USER_ID,
        _cart(cart_mode='tariff_purchase', subscription_id=None, tariff_id=TARIFF_ID),
        TOKEN,
    )
    original = {
        'checkout_token': OTHER_TOKEN,
        'awaiting_topup_amount': True,
        'payment_method': 'yookassa',
        '_state': BalanceStates.waiting_for_amount,
    }
    state = _State(dict(original))
    callback = _callback()

    status = await invoice.inspect_checkout(USER_ID, TOKEN)
    assert status.state == invoice.CHECKOUT_EXPIRED
    await stale_checkout.handle_stale_checkout(callback, state, _user(), AsyncMock(), TOKEN, status)

    safe_screen.assert_not_awaited()
    markup = callback.message.edit_text.await_args.kwargs['reply_markup']
    assert f'tariff_period:{TARIFF_ID}:30' in _callback_data(markup)
    assert all('topup_' not in entry for entry in _callback_data(markup))
    for key, value in original.items():
        assert state.data.get(key) == value
    survivor = await cart_service.get_user_cart(USER_ID)
    assert survivor is not None and survivor['checkout_id'] == OTHER_TOKEN


@pytest.mark.asyncio
async def test_route_tariff_already_owned_falls_back_to_the_tariff_list(cart_service, monkeypatch):
    """Restoring a period screen for an unbuyable tariff would be a dead end."""
    tariff = _period_tariff()
    _patch_tariffs(monkeypatch, tariff)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: True)
    monkeypatch.setattr(
        'app.database.crud.subscription.get_active_subscriptions_by_user_id',
        AsyncMock(return_value=[_subscription(tariff_id=TARIFF_ID)]),
    )
    await cart_service.save_user_cart(USER_ID, _cart(OTHER_TOKEN))
    await invoice.remember_checkout_route(
        USER_ID,
        _cart(cart_mode='tariff_purchase', subscription_id=None, tariff_id=TARIFF_ID),
        TOKEN,
    )

    status = await invoice.inspect_checkout(USER_ID, TOKEN)
    callback = _callback()
    await stale_checkout.handle_stale_checkout(callback, _State(), _user(), AsyncMock(), TOKEN, status)

    text = callback.message.edit_text.await_args.args[0]
    assert 'Custom' in text
    markup = callback.message.edit_text.await_args.kwargs['reply_markup']
    assert not any(entry.startswith('tariff_period:') for entry in _callback_data(markup))


@pytest.mark.asyncio
async def test_classic_purchase_next_to_a_live_order_shows_period_choice_read_only(cart_service, monkeypatch):
    """Route A's own period screen is restored, and the tap still writes nothing.

    B keeps its typed-amount prompt, payment method and cart.  A's buttons use
    dedicated callbacks, so they work without A being bound in the FSM; only an
    explicit period choice may start A's checkout.
    """
    monkeypatch.setattr(type(settings), 'is_tariffs_mode', lambda self: False)
    safe_screen = AsyncMock()
    monkeypatch.setattr(stale_checkout, 'show_subscription_info', safe_screen)
    monkeypatch.setattr(purchase_mod, '_build_subscription_period_prompt', AsyncMock(return_value='Период'))
    save_checkout = AsyncMock()
    monkeypatch.setattr(invoice, 'save_checkout', save_checkout)

    await cart_service.save_user_cart(USER_ID, _cart(OTHER_TOKEN))
    await invoice.remember_checkout_route(USER_ID, _cart(cart_mode='purchase', subscription_id=None), TOKEN)
    original = {
        'checkout_token': OTHER_TOKEN,
        'awaiting_topup_amount': True,
        'payment_method': 'yookassa',
        '_state': BalanceStates.waiting_for_amount,
    }
    state = _State(dict(original))
    callback = _callback()

    status = await invoice.inspect_checkout(USER_ID, TOKEN)
    assert status.state == invoice.CHECKOUT_EXPIRED
    await stale_checkout.handle_stale_checkout(callback, state, _user(), AsyncMock(), TOKEN, status)

    safe_screen.assert_not_awaited()
    callback.message.edit_text.assert_awaited_once()
    callback.message.answer.assert_not_awaited()
    callback.answer.assert_awaited_once()
    assert callback.answer.await_args.args[0] == stale_checkout.STALE_CHECKOUT_TOAST
    entries = _callback_data(callback.message.edit_text.await_args.kwargs['reply_markup'])
    assert any(entry == f'{purchase_mod.STALE_PERIOD_CALLBACK_PREFIX}30' for entry in entries)
    assert not any(entry.startswith('period_') for entry in entries)
    for key, value in original.items():
        assert state.data.get(key) == value
    survivor = await cart_service.get_user_cart(USER_ID)
    assert survivor is not None and survivor['checkout_id'] == OTHER_TOKEN
    save_checkout.assert_not_awaited()


@pytest.mark.asyncio
async def test_stale_classic_period_choice_starts_a_fresh_checkout(cart_service, monkeypatch):
    """An explicit period choice is the only step that binds A's FSM."""
    monkeypatch.setattr(type(settings), 'is_tariffs_mode', lambda self: False)
    monkeypatch.setattr(type(settings), 'is_traffic_selectable', lambda self: False)
    monkeypatch.setattr(type(settings), 'is_devices_selection_enabled', lambda self: False)
    monkeypatch.setattr(type(settings), 'get_disabled_mode_device_limit', lambda self: None)
    monkeypatch.setattr(purchase_mod, '_should_show_countries_management', AsyncMock(return_value=False))
    monkeypatch.setattr(purchase_mod, '_get_available_countries', AsyncMock(return_value=[]))
    monkeypatch.setattr(purchase_mod, 'present_subscription_summary', AsyncMock(return_value=False))
    pricing = AsyncMock(return_value=_pricing())
    monkeypatch.setattr(purchase_mod.pricing_engine, 'calculate_classic_new_subscription_price', pricing)
    save_checkout = AsyncMock()
    monkeypatch.setattr(invoice, 'save_checkout', save_checkout)

    state = _State(
        {
            'checkout_token': OTHER_TOKEN,
            'awaiting_topup_amount': True,
            'payment_method': 'yookassa',
            '_state': BalanceStates.waiting_for_amount,
        }
    )
    callback = _callback(f'{purchase_mod.STALE_PERIOD_CALLBACK_PREFIX}30')

    await purchase_mod.resume_stale_classic_period(callback, state, _user(), AsyncMock())

    assert state.data['period_days'] == 30
    assert state.data.get('checkout_token') is None
    assert state.data.get('awaiting_topup_amount') is None
    assert state.data.get('payment_method') is None
    assert state.data['_state'] == SubscriptionStates.selecting_period
    pricing.assert_awaited_once()
    save_checkout.assert_not_awaited()


@pytest.mark.asyncio
async def test_stale_classic_period_forged_choice_keeps_the_live_order_intact(cart_service, monkeypatch):
    """A period outside the offered list cannot reset another order's FSM."""
    original = {
        'checkout_token': OTHER_TOKEN,
        'awaiting_topup_amount': True,
        'payment_method': 'yookassa',
        '_state': BalanceStates.waiting_for_amount,
    }
    state = _State(dict(original))
    callback = _callback(f'{purchase_mod.STALE_PERIOD_CALLBACK_PREFIX}1')

    await purchase_mod.resume_stale_classic_period(callback, state, _user(), AsyncMock())

    callback.answer.assert_awaited_once()
    assert callback.answer.await_args.kwargs.get('show_alert') is True
    assert state.data == original


@pytest.mark.asyncio
async def test_middleware_keeps_live_token_when_stale_period_is_rejected(cart_service, monkeypatch):
    """A rejected read-only period choice must not end B's typed-amount prompt.

    The middleware runs the *real* handler; the subsequent amount must still be
    bound to B, not become an ordinary top-up.
    """
    monkeypatch.setattr(type(settings), 'is_tariffs_mode', lambda self: False)
    await cart_service.save_user_cart(USER_ID, _cart(OTHER_TOKEN))
    original = {
        'checkout_token': OTHER_TOKEN,
        'awaiting_topup_amount': True,
        'payment_method': 'yookassa',
        '_state': BalanceStates.waiting_for_amount,
    }
    state = _State(dict(original))
    callback = _callback(f'{purchase_mod.STALE_PERIOD_CALLBACK_PREFIX}1')

    async def handler(event, data):
        await purchase_mod.resume_stale_classic_period(event, state, _user(), AsyncMock())

    await CheckoutScreenMiddleware()(
        handler,
        callback,
        {'state': state, 'db_user': _user(), 'db': AsyncMock()},
    )

    callback.answer.assert_awaited_once()
    assert callback.answer.await_args.kwargs.get('show_alert') is True
    assert state.data == original

    captured = {}

    async def fake_route(message, db_user, amount_kopeks, state_, method):
        captured['token'] = invoice.current_checkout_token()
        return True

    monkeypatch.setattr(balance_main, 'route_payment_by_method', fake_route)
    message = SimpleNamespace(text='500', answer=AsyncMock())
    await balance_main.process_topup_amount(message, _user(), state)

    assert captured['token'] == OTHER_TOKEN


@pytest.mark.asyncio
async def test_middleware_allows_a_valid_stale_period_to_start_classic(cart_service, monkeypatch):
    """The token-preserving route must not block a real explicit choice."""
    monkeypatch.setattr(type(settings), 'is_tariffs_mode', lambda self: False)
    monkeypatch.setattr(type(settings), 'is_traffic_selectable', lambda self: False)
    monkeypatch.setattr(type(settings), 'is_devices_selection_enabled', lambda self: False)
    monkeypatch.setattr(type(settings), 'get_disabled_mode_device_limit', lambda self: None)
    monkeypatch.setattr(purchase_mod, '_should_show_countries_management', AsyncMock(return_value=False))
    monkeypatch.setattr(purchase_mod, '_get_available_countries', AsyncMock(return_value=[]))
    monkeypatch.setattr(purchase_mod, 'present_subscription_summary', AsyncMock(return_value=False))
    monkeypatch.setattr(
        purchase_mod.pricing_engine,
        'calculate_classic_new_subscription_price',
        AsyncMock(return_value=_pricing()),
    )
    await cart_service.save_user_cart(USER_ID, _cart(OTHER_TOKEN))
    state = _State(
        {
            'checkout_token': OTHER_TOKEN,
            'awaiting_topup_amount': True,
            'payment_method': 'yookassa',
            '_state': BalanceStates.waiting_for_amount,
        }
    )
    callback = _callback(f'{purchase_mod.STALE_PERIOD_CALLBACK_PREFIX}30')

    async def handler(event, data):
        await purchase_mod.resume_stale_classic_period(event, state, _user(), AsyncMock())

    await CheckoutScreenMiddleware()(
        handler,
        callback,
        {'state': state, 'db_user': _user(), 'db': AsyncMock()},
    )

    assert state.data['period_days'] == 30
    assert state.data.get('checkout_token') is None
    survivor = await cart_service.get_user_cart(USER_ID)
    assert survivor is not None and survivor['checkout_id'] == OTHER_TOKEN


@pytest.mark.asyncio
async def test_stale_period_after_tariff_switch_follows_current_routing(cart_service, monkeypatch):
    """An old classic button must not bypass tariffs that are active now."""
    tariff = _period_tariff()
    _patch_tariffs(monkeypatch, tariff)
    save_checkout = AsyncMock()
    monkeypatch.setattr(invoice, 'save_checkout', save_checkout)
    original = {
        'checkout_token': OTHER_TOKEN,
        'awaiting_topup_amount': True,
        'payment_method': 'yookassa',
        '_state': BalanceStates.waiting_for_amount,
    }
    state = _State(dict(original))
    callback = _callback(f'{purchase_mod.STALE_PERIOD_CALLBACK_PREFIX}30')

    await purchase_mod.resume_stale_classic_period(callback, state, _user(), AsyncMock())

    assert state.data == original
    save_checkout.assert_not_awaited()
    entries = _callback_data(callback.message.edit_text.await_args.kwargs['reply_markup'])
    assert any(entry.startswith(f'tariff_period:{TARIFF_ID}:') for entry in entries)


@pytest.mark.asyncio
async def test_independent_amount_prompt_keeps_its_fsm_and_a_plain_topup(cart_service, monkeypatch):
    """``waiting_for_amount`` without a token is a live flow, not a stale order.

    add_traffic / add_premium_traffic prompts have no checkout token.  The stale
    A tap must redraw its own screen without touching them, and the next amount
    must stay an ordinary top-up (no A token).
    """
    monkeypatch.setattr(type(settings), 'is_tariffs_mode', lambda self: False)
    safe_screen = AsyncMock()
    monkeypatch.setattr(stale_checkout, 'show_subscription_info', safe_screen)
    monkeypatch.setattr(purchase_mod, '_build_subscription_period_prompt', AsyncMock(return_value='Период'))
    await invoice.remember_checkout_route(
        USER_ID,
        _cart(cart_mode='purchase', subscription_id=None),
        TOKEN,
    )
    original = {
        'checkout_id': TOKEN,
        'awaiting_topup_amount': True,
        'payment_method': 'yookassa',
        '_state': BalanceStates.waiting_for_amount,
    }
    expected = {**original, 'checkout_id': None}
    state = _State(dict(original))
    callback = _callback()

    status = await invoice.inspect_checkout(USER_ID, TOKEN)
    await stale_checkout.handle_stale_checkout(callback, state, _user(), AsyncMock(), TOKEN, status)

    safe_screen.assert_not_awaited()
    assert state.data == expected
    entries = _callback_data(callback.message.edit_text.await_args.kwargs['reply_markup'])
    assert any(entry.startswith(purchase_mod.STALE_PERIOD_CALLBACK_PREFIX) for entry in entries)

    captured = {}

    async def fake_route(message, db_user, amount_kopeks, state_, method):
        captured['token'] = invoice.current_checkout_token()
        return True

    monkeypatch.setattr(balance_main, 'route_payment_by_method', fake_route)
    message = SimpleNamespace(text='500', answer=AsyncMock())
    await balance_main.process_topup_amount(message, _user(), state)

    assert captured['token'] is None
    assert state.data == expected


@pytest.mark.asyncio
async def test_route_tariff_outside_the_users_promo_group_is_not_offered(cart_service, monkeypatch):
    """Restoring a tariff the user cannot buy would be a dead end."""
    tariff = _period_tariff()
    _patch_tariffs(monkeypatch, tariff)
    monkeypatch.setattr(tariff_purchase, 'get_tariffs_for_user', AsyncMock(return_value=[]))
    list_screen = AsyncMock()
    monkeypatch.setattr(tariff_purchase, 'show_tariffs_list', list_screen)

    await cart_service.save_user_cart(USER_ID, _cart(OTHER_TOKEN))
    await invoice.remember_checkout_route(
        USER_ID,
        _cart(cart_mode='tariff_purchase', subscription_id=None, tariff_id=TARIFF_ID),
        TOKEN,
    )

    status = await invoice.inspect_checkout(USER_ID, TOKEN)
    callback = _callback()
    await stale_checkout.handle_stale_checkout(callback, _State(), _user(), AsyncMock(), TOKEN, status)

    list_screen.assert_awaited_once()
    survivor = await cart_service.get_user_cart(USER_ID)
    assert survivor is not None and survivor['checkout_id'] == OTHER_TOKEN


@pytest.mark.asyncio
async def test_stale_classic_without_another_order_is_read_only(cart_service, monkeypatch):
    """No B does not mean the stale screen may bind the FSM.

    The real middleware stops the old payment button; the replacement uses the
    same ``stale_period_*`` callbacks as with a live B, edits once and sends the
    toast once.  No invoice/cart is created.
    """
    monkeypatch.setattr(type(settings), 'is_tariffs_mode', lambda self: False)
    monkeypatch.setattr(purchase_mod, '_build_subscription_period_prompt', AsyncMock(return_value='Период'))
    save_checkout = AsyncMock()
    monkeypatch.setattr(invoice, 'save_checkout', save_checkout)
    await invoice.remember_checkout_route(USER_ID, _cart(cart_mode='purchase', subscription_id=None), TOKEN)
    state = _State()
    callback = _callback(f'topup_yookassa|{TOKEN}')

    async def handler(event, data):
        raise AssertionError('payment handler must not run for a stale order')

    await CheckoutScreenMiddleware()(
        handler,
        callback,
        {'state': state, 'db_user': _user(), 'db': AsyncMock()},
    )

    callback.message.edit_text.assert_awaited_once()
    callback.message.answer.assert_not_awaited()
    callback.answer.assert_awaited_once()
    assert callback.answer.await_args.args[0] == stale_checkout.STALE_CHECKOUT_TOAST
    entries = _callback_data(callback.message.edit_text.await_args.kwargs['reply_markup'])
    assert f'{purchase_mod.STALE_PERIOD_CALLBACK_PREFIX}30' in entries
    assert not any(entry.startswith('period_') for entry in entries)
    assert state.data == {}
    save_checkout.assert_not_awaited()
    assert await cart_service.get_user_cart(USER_ID) is None


@pytest.mark.asyncio
async def test_stale_period_after_switch_redirects_with_exactly_one_answer(cart_service, monkeypatch):
    """Single daily tariff with enough balance returns without answering.

    The redirect answers once itself and renders through the quiet proxy, so the
    callback is not left unanswered and no second answer is produced.  A live
    independent prompt, including its stale ``checkout_id=A``, is untouched.
    """
    _patch_tariffs(monkeypatch, _daily_tariff())
    original = {
        'checkout_id': TOKEN,
        'awaiting_topup_amount': True,
        'payment_method': 'yookassa',
        '_state': BalanceStates.waiting_for_amount,
    }
    state = _State(dict(original))
    callback = _callback(f'{purchase_mod.STALE_PERIOD_CALLBACK_PREFIX}30')

    async def handler(event, data):
        await purchase_mod.resume_stale_classic_period(event, state, _user(), AsyncMock())

    await CheckoutScreenMiddleware()(
        handler,
        callback,
        {'state': state, 'db_user': _user(), 'db': AsyncMock()},
    )

    callback.answer.assert_awaited_once()
    callback.message.edit_text.assert_awaited_once()
    assert state.data == original
    assert 'Суточный' in callback.message.edit_text.await_args.args[0]


@pytest.mark.asyncio
async def test_stale_clear_removes_marker_without_ending_independent_input():
    """``checkout_id`` alone never owns a typed-amount prompt."""
    state = _State(
        {
            'checkout_id': TOKEN,
            'awaiting_topup_amount': True,
            'payment_method': 'yookassa',
            '_state': BalanceStates.waiting_for_amount,
        }
    )

    await invoice.clear_checkout_state(state, TOKEN, finish_input=True)

    assert state.data.get('checkout_id') is None
    assert state.data['awaiting_topup_amount'] is True
    assert state.data['payment_method'] == 'yookassa'
    assert state.data['_state'] == BalanceStates.waiting_for_amount
