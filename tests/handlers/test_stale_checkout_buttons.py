"""Stale Telegram payment buttons are stopped before a new invoice is created."""

from __future__ import annotations

import fnmatch
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Dispatcher
from aiogram.exceptions import TelegramBadRequest

from app.config import settings
from app.handlers.balance import main as balance_main
from app.handlers.subscription import purchase as purchase_mod, stale_checkout
from app.middlewares.checkout_screen import CheckoutScreenMiddleware
from app.services import subscription_invoice as invoice
from app.services.user_cart_service import UserCartService


TOKEN = 'abcdef1234567890'
OTHER_TOKEN = 'bbbbbbbbbbbbbbbb'
USER_ID = 12
SUB_ID = 42


class _MockRedis:
    def __init__(self):
        self.storage: dict[str, str] = {}
        self.ttls: dict[str, int] = {}

    async def set(self, key, value, *, nx=False, ex=None):
        if nx and key in self.storage:
            return None
        self.storage[key] = value
        return True

    async def setex(self, key, ttl, value):
        self.storage[key] = value
        self.ttls[key] = ttl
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
        self.data = dict(data or {})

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
    monkeypatch.setattr(stale_checkout, 'get_subscription_by_id_for_user', AsyncMock(return_value=None))
    monkeypatch.setattr(stale_checkout, 'handle_extend_subscription', AsyncMock())
    monkeypatch.setattr(stale_checkout, 'show_subscription_info', AsyncMock())
    monkeypatch.setattr(purchase_mod, '_build_subscription_period_prompt', AsyncMock(return_value='Выберите период'))
    monkeypatch.setattr(type(settings), 'is_tariffs_mode', lambda self: False)
    return service


def _user(subscription=None):
    return SimpleNamespace(
        id=USER_ID,
        telegram_id=555,
        language='ru',
        balance_kopeks=0,
        subscription=subscription,
        get_promo_group=lambda: None,
        get_promo_discount=lambda category, period_days=None: 0,
    )


def _callback(data):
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


def _callback_data(markup) -> list[str]:
    return [button.callback_data or '' for row in markup.inline_keyboard for button in row]


def _has_token(markup) -> bool:
    return any(re.search(r'\|[0-9a-f]{16}$', data) for data in _callback_data(markup))


async def _run_middleware(cart_service, callback, handler, *, state=None, user=None):
    state = state or _State()
    return await CheckoutScreenMiddleware()(
        handler,
        callback,
        {'state': state, 'db_user': user or _user(), 'db': AsyncMock()},
    )


@pytest.mark.asyncio
async def test_expired_button_answers_exact_toast_once_and_edits_the_old_message(cart_service):
    await invoice.remember_checkout_route(
        USER_ID,
        _cart(cart_mode='purchase', subscription_id=None),
        TOKEN,
    )
    callback = _callback(f'topup_yookassa|{TOKEN}')
    handler = AsyncMock()

    await _run_middleware(cart_service, callback, handler)

    handler.assert_not_awaited()
    callback.answer.assert_awaited_once_with(stale_checkout.STALE_CHECKOUT_TOAST)
    assert callback.answer.await_args.kwargs.get('show_alert') is not True
    callback.message.edit_text.assert_awaited_once()
    callback.message.answer.assert_not_awaited()
    markup = callback.message.edit_text.await_args.kwargs['reply_markup']
    assert not _has_token(markup)
    assert all('topup_' not in data for data in _callback_data(markup))


@pytest.mark.asyncio
async def test_replaced_cart_is_stale_and_the_newer_cart_is_untouched(cart_service):
    await cart_service.save_user_cart(USER_ID, _cart(OTHER_TOKEN))
    await invoice.remember_checkout_route(USER_ID, _cart(), TOKEN)
    callback = _callback(f'topup_yookassa|{TOKEN}')
    handler = AsyncMock()

    await _run_middleware(cart_service, callback, handler)

    handler.assert_not_awaited()
    callback.answer.assert_awaited_once_with(stale_checkout.STALE_CHECKOUT_TOAST)
    survivor = await cart_service.get_user_cart(USER_ID)
    assert survivor is not None and survivor['checkout_id'] == OTHER_TOKEN


@pytest.mark.asyncio
async def test_paid_checkout_shows_subscription_instead_of_periods(cart_service):
    cart_service._redis_client.storage[f'checkout_claim:{USER_ID}:{TOKEN}'] = invoice.CLAIM_DONE
    await invoice.remember_checkout_route(USER_ID, _cart(), TOKEN)
    callback = _callback(f'topup_yookassa|{TOKEN}')
    handler = AsyncMock()

    await _run_middleware(cart_service, callback, handler)

    handler.assert_not_awaited()
    callback.answer.assert_awaited_once_with(stale_checkout.PAID_CHECKOUT_TOAST)
    stale_checkout.show_subscription_info.assert_awaited_once()
    assert callback.message.edit_text.await_count == 0


@pytest.mark.asyncio
async def test_processing_checkout_never_offers_a_new_payment(cart_service):
    cart_service._redis_client.storage[f'checkout_claim:{USER_ID}:{TOKEN}'] = invoice.CLAIM_PROCESSING
    callback = _callback(f'topup_yookassa|{TOKEN}')
    handler = AsyncMock()

    await _run_middleware(cart_service, callback, handler)

    handler.assert_not_awaited()
    callback.answer.assert_awaited_once_with(stale_checkout.PROCESSING_CHECKOUT_TOAST)
    text = callback.message.edit_text.await_args.args[0]
    assert 'обрабатывается' in text
    markup = callback.message.edit_text.await_args.kwargs['reply_markup']
    assert all('topup_' not in data for data in _callback_data(markup))
    assert all('tariff_period' not in data for data in _callback_data(markup))


@pytest.mark.asyncio
async def test_redis_failure_blocks_the_payment_and_shows_a_safe_screen(cart_service):
    cart_service._redis_client = None
    callback = _callback(f'topup_yookassa|{TOKEN}')
    handler = AsyncMock()

    await _run_middleware(cart_service, callback, handler)

    handler.assert_not_awaited()
    callback.answer.assert_awaited_once_with(stale_checkout.UNVERIFIABLE_CHECKOUT_TOAST)
    stale_checkout.show_subscription_info.assert_awaited_once()


@pytest.mark.asyncio
async def test_live_checkout_still_reaches_the_handler_with_the_token(cart_service):
    await cart_service.save_user_cart(USER_ID, _cart())
    callback = _callback(f'topup_yookassa|{TOKEN}')
    seen = {}

    async def handler(event, data):
        seen['token'] = invoice.current_checkout_token()
        return 'ok'

    result = await _run_middleware(cart_service, callback, handler)

    assert result == 'ok'
    assert seen['token'] == TOKEN
    callback.answer.assert_not_awaited()


@pytest.mark.asyncio
async def test_expired_renewal_route_renders_the_owned_subscription(cart_service):
    subscription = SimpleNamespace(id=SUB_ID, user_id=USER_ID, is_trial=False, tariff_id=None)
    stale_checkout.get_subscription_by_id_for_user = AsyncMock(return_value=subscription)
    await invoice.remember_checkout_route(USER_ID, _cart(), TOKEN)
    callback = _callback(f'topup_yookassa|{TOKEN}')

    await _run_middleware(cart_service, callback, AsyncMock(), user=_user(subscription=subscription))

    stale_checkout.handle_extend_subscription.assert_awaited_once()
    args = stale_checkout.handle_extend_subscription.await_args
    assert args.kwargs['target_subscription'] is subscription
    assert args.args[1].id == USER_ID
    assert stale_checkout.show_subscription_info.await_count == 0


@pytest.mark.asyncio
async def test_expired_renewal_route_keeps_saved_extend_origin(cart_service):
    subscription = SimpleNamespace(id=SUB_ID, user_id=USER_ID, is_trial=False, tariff_id=None)
    stale_checkout.get_subscription_by_id_for_user = AsyncMock(return_value=subscription)
    await invoice.remember_checkout_route(
        USER_ID,
        _cart(extend_entry_callback='main_menu_subscription_extend'),
        TOKEN,
    )
    callback = _callback(f'topup_yookassa|{TOKEN}')

    await _run_middleware(cart_service, callback, AsyncMock(), user=_user(subscription=subscription))

    stale_checkout.handle_extend_subscription.assert_awaited_once()
    args = stale_checkout.handle_extend_subscription.await_args
    assert args.kwargs['target_subscription'] is subscription
    assert args.kwargs['entry_callback'] == 'main_menu_subscription_extend'


@pytest.mark.asyncio
async def test_renewal_route_never_guesses_another_subscription(cart_service):
    foreign = SimpleNamespace(id=SUB_ID, user_id=USER_ID + 1, is_trial=False, tariff_id=None)
    stale_checkout.get_subscription_by_id_for_user = AsyncMock(return_value=foreign)
    await invoice.remember_checkout_route(USER_ID, _cart(), TOKEN)
    callback = _callback(f'topup_yookassa|{TOKEN}')

    await _run_middleware(cart_service, callback, AsyncMock())

    stale_checkout.handle_extend_subscription.assert_not_awaited()
    stale_checkout.show_subscription_info.assert_awaited_once()


@pytest.mark.asyncio
async def test_unknown_route_uses_a_safe_screen_not_a_guessed_purchase(cart_service):
    callback = _callback(f'topup_yookassa|{TOKEN}')
    handler = AsyncMock()

    await _run_middleware(cart_service, callback, handler)

    handler.assert_not_awaited()
    stale_checkout.show_subscription_info.assert_awaited_once()
    callback.message.edit_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_typed_amount_with_an_expired_token_never_creates_an_invoice(monkeypatch, cart_service):
    state = _State({'checkout_token': TOKEN, 'payment_method': 'yookassa', 'awaiting_topup_amount': False})
    message = SimpleNamespace(text='500', answer=AsyncMock())
    route = AsyncMock(return_value=True)
    monkeypatch.setattr(balance_main, 'route_payment_by_method', route)

    await balance_main.process_topup_amount(message, _user(), state)

    route.assert_not_awaited()
    message.answer.assert_awaited_once()
    assert 'Срок действия заказа истёк' in message.answer.await_args.args[0]
    assert state.data == {}
    markup = message.answer.await_args.kwargs['reply_markup']
    assert [button.callback_data for row in markup.inline_keyboard for button in row] == ['menu_subscription']


@pytest.mark.asyncio
async def test_stale_screen_never_sends_a_new_chat_message(cart_service):
    await invoice.remember_checkout_route(
        USER_ID,
        _cart(cart_mode='purchase', subscription_id=None),
        TOKEN,
    )
    message = SimpleNamespace(
        edit_text=AsyncMock(
            side_effect=TelegramBadRequest(
                method=None,
                message='Bad Request: there is no text in the message to edit',
            )
        ),
        answer=AsyncMock(),
        delete=AsyncMock(),
        caption=None,
        message_id=5,
    )
    callback = SimpleNamespace(data=f'topup_yookassa|{TOKEN}', message=message, answer=AsyncMock(), bot=AsyncMock())

    await _run_middleware(cart_service, callback, AsyncMock())

    callback.answer.assert_awaited_once_with(stale_checkout.STALE_CHECKOUT_TOAST)
    message.edit_text.assert_awaited_once()
    message.answer.assert_not_awaited()
    message.delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_real_middleware_is_registered_on_the_dispatcher():
    dp = Dispatcher()
    balance_main.register_balance_handlers(dp)
    assert any(isinstance(item, CheckoutScreenMiddleware) for item in dp.callback_query.middleware._middlewares)
