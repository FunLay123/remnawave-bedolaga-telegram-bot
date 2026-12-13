"""Explicit-checkout switch and the shared stale-order validity check."""

from __future__ import annotations

import fnmatch
import re
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.config import settings
from app.handlers.subscription import purchase as purchase_mod, tariff_purchase as tariff_mod
from app.services import subscription_auto_purchase_service as auto, subscription_invoice as invoice
from app.services.user_cart_service import UserCartService


TOKEN = 'abcdef1234567890'
OTHER_TOKEN = 'bbbbbbbbbbbbbbbb'
USER_ID = 12
SUB_ID = 42
PRICE = 10000
BALANCE = 0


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
        deleted = 0
        for key in keys:
            deleted += 1 if self.storage.pop(key, None) is not None else 0
        return deleted

    async def exists(self, key):
        return 1 if key in self.storage else 0

    async def scan(self, cursor=0, match=None, count=50):
        return 0, [k for k in self.storage if match is None or fnmatch.fnmatch(k, match)]


class _BrokenRedis:
    async def get(self, key):
        raise RuntimeError('redis down')

    async def setex(self, key, ttl, value):
        raise RuntimeError('redis down')

    async def scan(self, cursor=0, match=None, count=50):
        raise RuntimeError('redis down')


@pytest.fixture
def cart_service(monkeypatch):
    service = UserCartService()
    service._redis_client = _MockRedis()
    service._initialized = True
    monkeypatch.setattr(invoice, 'user_cart_service', service)
    monkeypatch.setattr(auto, 'user_cart_service', service)
    monkeypatch.setattr(purchase_mod, 'user_cart_service', service)
    monkeypatch.setattr(tariff_mod, 'user_cart_service', service)
    return service


def _state(data=None):
    box = {'data': dict(data or {})}

    async def _get_data():
        return dict(box['data'])

    async def _update_data(**kwargs):
        box['data'].update(kwargs)

    async def _set_data(value):
        box['data'] = dict(value)

    return SimpleNamespace(
        data=box['data'],
        get_data=AsyncMock(side_effect=_get_data),
        update_data=AsyncMock(side_effect=_update_data),
        set_data=AsyncMock(side_effect=_set_data),
        set_state=AsyncMock(),
        clear=AsyncMock(),
    )


def _callback(data='topup_yookassa|' + TOKEN):
    return SimpleNamespace(
        data=data,
        message=SimpleNamespace(edit_text=AsyncMock(), answer=AsyncMock(), message_id=5),
        answer=AsyncMock(),
        bot=AsyncMock(),
    )


def _user(balance=BALANCE):
    return SimpleNamespace(
        id=USER_ID,
        telegram_id=555,
        language='ru',
        balance_kopeks=balance,
        get_primary_promo_group=lambda: None,
    )


def _set_flag(monkeypatch, enabled: bool):
    monkeypatch.setattr(type(settings), 'is_subscription_auto_checkout_enabled', lambda self: enabled)


def _cart(token=TOKEN, **overrides):
    cart = {
        'user_id': USER_ID,
        'checkout_id': token,
        'cart_mode': 'extend',
        'subscription_id': SUB_ID,
        'period_days': 30,
        'total_price': PRICE,
    }
    cart.update(overrides)
    return cart


def _callback_data(markup) -> list[str]:
    return [button.callback_data or '' for row in markup.inline_keyboard for button in row]


def _has_token(markup) -> bool:
    return any(re.search(r'\|[0-9a-f]{16}$', data) for data in _callback_data(markup))


@pytest.mark.asyncio
async def test_config_switch_is_on_by_default_and_parses_strings(monkeypatch):
    monkeypatch.setattr(settings, 'SUBSCRIPTION_AUTO_CHECKOUT_ENABLED', 'false', raising=False)
    assert settings.is_subscription_auto_checkout_enabled() is False
    monkeypatch.setattr(settings, 'SUBSCRIPTION_AUTO_CHECKOUT_ENABLED', 'true', raising=False)
    assert settings.is_subscription_auto_checkout_enabled() is True


@pytest.mark.asyncio
async def test_inspect_checkout_distinguishes_live_expired_paid_and_processing(cart_service):
    assert (await invoice.inspect_checkout(USER_ID, TOKEN)).state == invoice.CHECKOUT_EXPIRED

    await cart_service.save_user_cart(USER_ID, _cart())
    assert (await invoice.inspect_checkout(USER_ID, TOKEN)).state == invoice.CHECKOUT_LIVE

    # A newer cart with a different token means the old order is superseded.
    await cart_service.save_user_cart(USER_ID, _cart(OTHER_TOKEN))
    assert (await invoice.inspect_checkout(USER_ID, TOKEN)).state == invoice.CHECKOUT_EXPIRED

    cart_service._redis_client.storage[f'checkout_claim:{USER_ID}:{TOKEN}'] = invoice.CLAIM_DONE
    assert (await invoice.inspect_checkout(USER_ID, TOKEN)).state == invoice.CHECKOUT_PAID

    cart_service._redis_client.storage[f'checkout_claim:{USER_ID}:{TOKEN}'] = invoice.CLAIM_PROCESSING
    assert (await invoice.inspect_checkout(USER_ID, TOKEN)).state == invoice.CHECKOUT_PROCESSING

    cart_service._redis_client.storage[f'checkout_claim:{USER_ID}:{TOKEN}'] = invoice.CLAIM_UNCERTAIN
    assert (await invoice.inspect_checkout(USER_ID, TOKEN)).state == invoice.CHECKOUT_PROCESSING


@pytest.mark.asyncio
async def test_inspect_checkout_fails_safe_when_redis_is_unavailable(cart_service):
    cart_service._redis_client = None
    assert (await invoice.inspect_checkout(USER_ID, TOKEN)).state == invoice.CHECKOUT_UNKNOWN

    cart_service._redis_client = _BrokenRedis()
    assert (await invoice.inspect_checkout(USER_ID, TOKEN)).state == invoice.CHECKOUT_UNKNOWN


@pytest.mark.asyncio
async def test_route_is_stored_longer_than_the_cart_and_survives_cart_deletion(cart_service):
    token = await invoice.save_checkout(USER_ID, _cart(), message_id=5)
    assert token
    route = await invoice.load_checkout_route(USER_ID, token)
    assert route['action'] == 'extend'
    assert route['subscription_id'] == SUB_ID
    assert route['period_days'] == 30
    assert cart_service._redis_client.ttls[f'checkout_route:{USER_ID}:{token}'] > settings.CART_TTL_SECONDS

    await cart_service.delete_cart_version(USER_ID, token)
    assert await cart_service.get_user_cart(USER_ID) is None
    assert (await invoice.load_checkout_route(USER_ID, token))['subscription_id'] == SUB_ID


@pytest.mark.asyncio
async def test_disabled_switch_does_not_bind_a_new_classic_checkout(monkeypatch, cart_service):
    _set_flag(monkeypatch, False)
    save = AsyncMock(return_value=TOKEN)
    monkeypatch.setattr(purchase_mod, 'save_checkout', save)
    state = _state({'checkout_id': TOKEN, 'checkout_binding': {'action': 'extend'}})
    callback = _callback()

    await purchase_mod._show_insufficient_checkout(
        callback,
        _user(),
        AsyncMock(),
        _cart(),
        500,
        'Недостаточно средств',
        resume_callback=None,
        state=state,
    )

    save.assert_not_awaited()
    text = callback.message.edit_text.await_args.args[0]
    assert 'Не удалось сохранить заказ' not in text
    markup = callback.message.edit_text.await_args.kwargs['reply_markup']
    assert not _has_token(markup)
    state.clear.assert_awaited()


@pytest.mark.asyncio
async def test_disabled_switch_does_not_save_a_cart_in_legacy_redirect(monkeypatch, cart_service):
    _set_flag(monkeypatch, False)
    save = AsyncMock(return_value=TOKEN)
    monkeypatch.setattr(purchase_mod, 'save_checkout', save)
    state = _state()
    callback = _callback('subscription_buy')

    await purchase_mod.save_cart_and_redirect_to_topup(callback, state, _user(), 500)

    save.assert_not_awaited()
    text = callback.message.edit_text.await_args.args[0]
    assert 'продолжится автоматически' not in text
    markup = callback.message.edit_text.await_args.kwargs['reply_markup']
    assert not _has_token(markup)


@pytest.mark.asyncio
async def test_tariff_purchase_shortage_is_unbound_when_disabled(monkeypatch, cart_service):
    _set_flag(monkeypatch, False)
    tariff = SimpleNamespace(
        id=3,
        name='Tariff',
        is_active=True,
        is_daily=False,
        device_limit=1,
        traffic_limit_gb=0,
        allowed_squads=['squad-1'],
    )
    monkeypatch.setattr(tariff_mod, 'get_tariff_by_id', AsyncMock(return_value=tariff))
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(tariff_mod, 'get_subscription_by_user_id', AsyncMock(return_value=None))
    pricing = SimpleNamespace(
        final_total=PRICE,
        original_total=PRICE,
        promo_group_discount=0,
        promo_offer_discount=0,
    )
    monkeypatch.setattr(
        'app.services.pricing_engine.pricing_engine.calculate_tariff_purchase_price',
        AsyncMock(return_value=pricing),
    )
    save = AsyncMock(return_value=TOKEN)
    monkeypatch.setattr(tariff_mod, 'save_checkout', save)
    callback = _callback('tariff_period:3:30')
    state = _state()

    await tariff_mod.select_tariff_period(callback, _user(), AsyncMock(), state)

    save.assert_not_awaited()
    text = callback.message.edit_text.await_args.args[0]
    assert 'Недостаточно средств' in text
    markup = callback.message.edit_text.await_args.kwargs['reply_markup']
    assert not _has_token(markup)


@pytest.mark.asyncio
async def test_daily_tariff_shortage_is_unbound_when_disabled(monkeypatch, cart_service):
    _set_flag(monkeypatch, False)
    daily = SimpleNamespace(
        id=3,
        name='Daily',
        is_active=True,
        is_daily=True,
        daily_price_kopeks=1000,
        period_prices={'1': 1000},
        device_limit=1,
        traffic_limit_gb=10,
        allowed_squads=['squad-1'],
    )
    monkeypatch.setattr(tariff_mod, 'get_tariff_by_id', AsyncMock(return_value=daily))
    monkeypatch.setattr(tariff_mod, 'get_subscription_by_user_id', AsyncMock(return_value=None))
    monkeypatch.setattr(tariff_mod, '_get_user_period_discount', lambda *a, **k: (0, 0, 0))
    save = AsyncMock(return_value=TOKEN)
    monkeypatch.setattr(tariff_mod, 'save_checkout', save)
    callback = _callback('tariff_period:3:1')
    state = _state()

    await tariff_mod._proceed_with_selected_tariff(callback, _user(), AsyncMock(), state, 3)

    save.assert_not_awaited()
    text = callback.message.edit_text.await_args.args[0]
    assert 'Недостаточно средств' in text
    markup = callback.message.edit_text.await_args.kwargs['reply_markup']
    assert not _has_token(markup)


@pytest.mark.asyncio
async def test_issued_bound_invoice_still_settles_when_switch_is_off(monkeypatch, cart_service):
    _set_flag(monkeypatch, False)
    monkeypatch.setattr(type(settings), 'is_notifications_enabled', lambda self: True)
    await cart_service.save_user_cart(USER_ID, _cart())
    user = _user(balance=20000)
    bot = AsyncMock()
    db = AsyncMock()
    called = []

    async def process(db, user, data, *, bot=None, receipt=None, notify_user=True):
        called.append(data['subscription_id'])
        receipt.update(
            renewed=True,
            days=30,
            end_date=datetime(2027, 1, 11, 12, tzinfo=UTC),
            charged=PRICE,
        )
        return True

    monkeypatch.setattr(auto, '_process_single_cart', process)
    result = await invoice.finish_checkout(db, user, bot, 15000, {'checkout_id': TOKEN})

    assert result is True
    assert called == [SUB_ID]
    assert bot.send_message.await_count == 1
    assert 'Подписка продлена' in bot.send_message.await_args.kwargs['text']
