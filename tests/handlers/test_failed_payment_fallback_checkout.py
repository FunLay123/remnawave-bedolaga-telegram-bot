"""Failed-payment fallback must not revive a non-live explicit checkout."""

from __future__ import annotations

import fnmatch
import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.handlers.balance import heleket as heleket_handlers, yookassa as yookassa_handlers
from app.services import payment_fallback_service as fallback, subscription_invoice as invoice
from app.services.user_cart_service import UserCartService


TOKEN = 'abcdef1234567890'
USER_ID = 12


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


class _Cache:
    _connected = True

    def __init__(self):
        self.values: dict[str, object] = {}

    async def setnx(self, key, value, expire=None):
        if key in self.values:
            return False
        self.values[key] = value
        return True

    async def delete(self, key):
        self.values.pop(key, None)
        return True


@pytest.fixture
def cart_service(monkeypatch):
    service = UserCartService()
    service._redis_client = _MockRedis()
    service._initialized = True
    monkeypatch.setattr(invoice, 'user_cart_service', service)
    cache = _Cache()
    monkeypatch.setattr(fallback, 'cache', cache)
    return service


@pytest.fixture
def methods_keyboard(monkeypatch):
    calls = []

    def _keyboard(amount_kopeks, language='ru', **kwargs):
        calls.append(kwargs)
        excluded = kwargs.get('exclude_methods') or set()
        rows = [
            [InlineKeyboardButton(text='YooKassa', callback_data='topup_yookassa')],
            [InlineKeyboardButton(text='Heleket', callback_data='topup_heleket')],
            [InlineKeyboardButton(text='Other', callback_data='topup_other')],
        ]
        rows = [row for row in rows if row[0].callback_data.removeprefix('topup_') not in excluded]
        return InlineKeyboardMarkup(inline_keyboard=rows)

    monkeypatch.setattr(fallback, 'get_payment_methods_keyboard', _keyboard)
    return calls


def _user():
    return SimpleNamespace(id=USER_ID, telegram_id=555, language='ru')


def _cart():
    return {
        'user_id': USER_ID,
        'checkout_id': TOKEN,
        'cart_mode': 'extend',
        'subscription_id': 42,
        'period_days': 30,
        'total_price': 10000,
    }


def _payment(metadata_token=TOKEN):
    return SimpleNamespace(
        user=SimpleNamespace(language='ru'),
        user_id=USER_ID,
        amount_kopeks=50000,
        metadata_json=json.dumps({'checkout_id': metadata_token}),
    )


def _callback():
    return SimpleNamespace(
        message=SimpleNamespace(edit_text=AsyncMock(), answer=AsyncMock()),
        answer=AsyncMock(),
    )


def _callbacks(markup) -> list[str]:
    return [button.callback_data or '' for row in markup.inline_keyboard for button in row]


def _bound(markup, method: str) -> bool:
    return any(re.fullmatch(rf'topup_{method}\|{TOKEN}', data) for data in _callbacks(markup))


@pytest.mark.asyncio
async def test_stale_checkout_skips_proactive_fallback_before_cooldown(cart_service):
    bot = SimpleNamespace(send_message=AsyncMock())
    sent = await fallback.send_payment_fallback_once(
        bot,
        _user(),
        50000,
        'yookassa',
        17,
        checkout_token=TOKEN,
    )

    assert sent is False
    bot.send_message.assert_not_awaited()
    assert 'payment_fallback:yookassa:17' not in fallback.cache.values


@pytest.mark.asyncio
async def test_generic_future_method_inherits_the_same_guard(cart_service):
    bot = SimpleNamespace(send_message=AsyncMock())
    sent = await fallback.send_payment_fallback_once(
        bot,
        _user(),
        50000,
        'futurepay',
        18,
        checkout_token=TOKEN,
    )

    assert sent is False
    bot.send_message.assert_not_awaited()
    assert 'payment_fallback:futurepay:18' not in fallback.cache.values


@pytest.mark.asyncio
async def test_live_checkout_proactive_fallback_keeps_amount_token_and_exclusion(cart_service, methods_keyboard):
    await cart_service.save_user_cart(USER_ID, _cart())
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=1)))

    sent = await fallback.send_payment_fallback_once(
        bot,
        _user(),
        50000,
        'yookassa',
        17,
        checkout_token=TOKEN,
    )

    assert sent is True
    kwargs = bot.send_message.await_args.kwargs
    markup = kwargs['reply_markup']
    assert _bound(markup, 'heleket')
    assert _bound(markup, 'other')
    assert not _bound(markup, 'yookassa')
    assert methods_keyboard[0]['exclude_methods'] == {'yookassa'}


@pytest.mark.asyncio
async def test_ordinary_topup_without_token_is_unchanged(cart_service, methods_keyboard):
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=1)))

    sent = await fallback.send_payment_fallback_once(bot, _user(), 50000, 'yookassa', 17)

    assert sent is True
    markup = bot.send_message.await_args.kwargs['reply_markup']
    assert not any('|' in data for data in _callbacks(markup))


@pytest.mark.asyncio
async def test_yookassa_manual_fallback_is_not_rendered_for_a_stale_checkout(cart_service, methods_keyboard):
    callback = _callback()

    await yookassa_handlers._render_payment_fallback(callback, _payment(), 'yookassa')

    callback.message.edit_text.assert_not_awaited()
    callback.message.answer.assert_not_awaited()


@pytest.mark.asyncio
async def test_heleket_manual_fallback_is_not_rendered_for_a_stale_checkout(cart_service, methods_keyboard):
    callback = _callback()

    await heleket_handlers._render_payment_fallback(callback, _payment(), 'heleket')

    callback.message.edit_text.assert_not_awaited()
    callback.message.answer.assert_not_awaited()


@pytest.mark.asyncio
async def test_manual_fallback_for_a_live_checkout_keeps_the_token_and_exclusion(cart_service, methods_keyboard):
    await cart_service.save_user_cart(USER_ID, _cart())
    callback = _callback()

    await yookassa_handlers._render_payment_fallback(callback, _payment(), 'yookassa')

    callback.message.edit_text.assert_awaited_once()
    markup = callback.message.edit_text.await_args.kwargs['reply_markup']
    assert _bound(markup, 'heleket')
    assert not _bound(markup, 'yookassa')
    assert methods_keyboard[0]['exclude_methods'] == {'yookassa'}
