"""Origin-aware back navigation for the two «Продлить» entry buttons.

Main menu «Продлить» and subscription menu «Продлить подписку» open the same
renewal screens, but their back arrows must return to their own previous screen:
main menu vs subscription menu.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Dispatcher

from app.config import settings
from app.database.models import Tariff
from app.handlers.balance import main as balance_main
from app.handlers.subscription import autopay as autopay_mod, purchase as purchase_mod, tariff_purchase
from app.localization.texts import get_texts
from app.services import pricing_engine as pricing_engine_module


MAIN_EXTEND = 'main_menu_subscription_extend'
SUBSCRIPTION_EXTEND = 'subscription_extend'


class _State:
    def __init__(self, data: dict | None = None) -> None:
        self.data = dict(data or {})

    async def get_data(self) -> dict:
        return dict(self.data)

    async def update_data(self, **kwargs) -> None:
        self.data.update(kwargs)

    async def set_data(self, data: dict) -> None:
        self.data = dict(data)

    async def set_state(self, value) -> None:
        self.data['_state'] = value

    async def get_state(self):
        return self.data.get('_state')

    async def clear(self) -> None:
        self.data.clear()


def _callbacks(markup) -> list[str]:
    return [button.callback_data for row in markup.inline_keyboard for button in row]


def _rows(markup) -> list[list[str]]:
    return [[button.callback_data for button in row] for row in markup.inline_keyboard]


def _callback(data: str, action: str = 'edit_text', *, message_id: int = 10) -> SimpleNamespace:
    message = SimpleNamespace(
        edit_text=AsyncMock(),
        answer=AsyncMock(),
        edit_caption=AsyncMock(),
        delete=AsyncMock(),
        message_id=message_id,
        text='',
        caption=None,
    )
    return SimpleNamespace(
        data=data,
        message=message,
        answer=AsyncMock(),
        from_user=SimpleNamespace(id=42),
    )


def _classic_subscription() -> SimpleNamespace:
    return SimpleNamespace(
        id=7,
        user_id=42,
        is_trial=False,
        tariff_id=None,
        connected_squads=[],
        traffic_limit_gb=100,
        device_limit=1,
        end_date=datetime.now(UTC) + timedelta(days=10),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('entry_callback', 'expected_back'),
    [
        (SUBSCRIPTION_EXTEND, 'menu_subscription'),
        (MAIN_EXTEND, 'back_to_menu'),
    ],
)
async def test_classic_renewal_back_returns_to_its_entry_menu(monkeypatch, entry_callback, expected_back):
    settings_cls = type(settings)
    monkeypatch.setattr(settings_cls, 'get_available_renewal_periods', lambda self: [30])
    monkeypatch.setattr(settings_cls, 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(settings_cls, 'is_tariffs_mode', lambda self: False)
    monkeypatch.setattr(settings_cls, 'is_devices_selection_enabled', lambda self: False)
    monkeypatch.setattr(settings_cls, 'is_traffic_fixed', lambda self: False)
    monkeypatch.setattr(purchase_mod, '_get_promo_offer_discount_percent', lambda user: 0)
    monkeypatch.setattr(purchase_mod, '_build_promo_group_discount_text', AsyncMock(return_value=''))
    monkeypatch.setattr(purchase_mod, '_get_promo_offer_hint', AsyncMock(return_value=None))

    async def fake_renewal_price(db, subscription, days, user=None):
        return SimpleNamespace(original_total=60000, final_total=60000)

    fake_pricing_engine = SimpleNamespace(calculate_renewal_price=fake_renewal_price)
    monkeypatch.setattr(pricing_engine_module, 'pricing_engine', fake_pricing_engine)
    subscription = _classic_subscription()
    user = SimpleNamespace(language='ru', subscription=subscription)
    callback = _callback(entry_callback)
    state = _State()

    await purchase_mod.handle_extend_subscription(callback, user, SimpleNamespace(), state)

    markup = callback.message.edit_text.await_args.kwargs['reply_markup']
    assert _callbacks(markup)[-1] == expected_back
    period_callbacks = [entry for entry in _callbacks(markup) if entry.startswith('extend_period_')]
    expected_period_callback = 'extend_period_30:m' if entry_callback == MAIN_EXTEND else 'extend_period_30'
    assert period_callbacks == [expected_period_callback]


def _tariff_extend_setup(monkeypatch):
    monkeypatch.setattr(settings, 'SALES_MODE', 'tariffs')
    monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', False)
    tariff = Tariff(id=1, name='Текущий тариф', is_active=True, is_daily=False, period_prices={'30': 10000})
    current = SimpleNamespace(
        id=7,
        user_id=42,
        is_trial=False,
        tariff_id=tariff.id,
        tariff=tariff,
        device_limit=1,
        end_date=datetime.now(UTC) + timedelta(days=10),
        connected_squads=[],
        traffic_limit_gb=100,
    )
    user = SimpleNamespace(id=42, language='ru', subscription=current, promo_group_id=None)
    db = object()

    from app.database.crud import tariff as tariff_crud

    async def get_owned_subscription(session, subscription_id, user_id):
        return current if (session is db and subscription_id == current.id and user_id == user.id) else None

    get_tariff = AsyncMock(return_value=tariff)
    monkeypatch.setattr(tariff_crud, 'get_tariff_by_id', get_tariff)
    monkeypatch.setattr(tariff_purchase, 'get_tariff_by_id', get_tariff)
    monkeypatch.setattr(tariff_purchase, 'get_subscription_by_id_for_user', get_owned_subscription)
    monkeypatch.setattr(tariff_purchase, 'get_subscription_by_user_id', AsyncMock(return_value=current))
    monkeypatch.setattr(tariff_purchase, 'get_tariffs_for_user', AsyncMock(return_value=[tariff]))
    return user, db, current, tariff


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('entry_callback', 'expected_back'),
    [
        (SUBSCRIPTION_EXTEND, 'menu_subscription'),
        (MAIN_EXTEND, 'back_to_menu'),
    ],
)
async def test_tariff_extend_screen_back_returns_to_its_entry_menu(
    monkeypatch,
    entry_callback,
    expected_back,
):
    user, db, _current, _tariff = _tariff_extend_setup(monkeypatch)
    callback = _callback(entry_callback)
    state = _State()

    await purchase_mod.handle_extend_subscription(callback, user, db, state)

    markup = callback.message.edit_text.await_args.kwargs['reply_markup']
    assert _callbacks(markup)[-1] == expected_back
    period_callbacks = [
        callback_data for callback_data in _callbacks(markup) if callback_data.startswith('tariff_extend:')
    ]
    expected_period_callback = (
        f'tariff_extend:{_current.id}:{_tariff.id}:30:m'
        if entry_callback == MAIN_EXTEND
        else f'tariff_extend:{_current.id}:{_tariff.id}:30'
    )
    assert period_callbacks == [expected_period_callback]
    assert 'extend_entry_callback' not in state.data


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('entry_callback', 'expected_back'),
    [
        (SUBSCRIPTION_EXTEND, 'menu_subscription'),
        (MAIN_EXTEND, 'back_to_menu'),
    ],
)
async def test_tariff_extend_back_keeps_origin_after_returning_from_period_screen(
    monkeypatch,
    entry_callback,
    expected_back,
):
    user, db, current, tariff = _tariff_extend_setup(monkeypatch)
    state = _State()
    first_callback = _callback(entry_callback)
    await purchase_mod.handle_extend_subscription(first_callback, user, db, state)

    origin_suffix = ':m' if entry_callback == MAIN_EXTEND else ''
    callback = _callback(f'tariff_extend:{current.id}:{tariff.id}{origin_suffix}')
    await tariff_purchase.select_tariff_extend_period(callback, user, db, state)

    markup = callback.message.edit_text.await_args.kwargs['reply_markup']
    assert _callbacks(markup)[-1] == expected_back


def test_tariff_extend_confirm_cancel_uses_entry_callback(monkeypatch):
    default = tariff_purchase.get_tariff_extend_confirm_keyboard(
        subscription_id=22,
        tariff_id=2,
        period=30,
        language='ru',
        quote_id='abcdef1234567890',
    )
    main_menu = tariff_purchase.get_tariff_extend_confirm_keyboard(
        subscription_id=22,
        tariff_id=2,
        period=30,
        language='ru',
        quote_id='abcdef1234567890',
        back_callback=MAIN_EXTEND,
    )

    assert _callbacks(default)[-1] == SUBSCRIPTION_EXTEND
    assert _callbacks(main_menu)[-1] == MAIN_EXTEND


def test_tariff_extend_insufficient_balance_back_can_use_entry_callback(monkeypatch):
    monkeypatch.setattr(settings, 'AUTO_PURCHASE_AFTER_TOPUP_ENABLED', False)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)

    keyboard = tariff_purchase.get_tariff_extend_insufficient_balance_keyboard(
        7,
        42,
        30,
        'ru',
        missing_kopeks=50000,
        back_callback=MAIN_EXTEND,
    )

    assert MAIN_EXTEND in _callbacks(keyboard)
    assert SUBSCRIPTION_EXTEND not in _callbacks(keyboard)


def _mock_tariff_pricing(monkeypatch, *, total: int = 10000):
    result = SimpleNamespace(
        final_total=total,
        original_total=total,
        promo_group_discount=0,
        promo_offer_discount=0,
        breakdown={'offer_discount_pct': 0},
    )
    pricing = AsyncMock(return_value=result)
    monkeypatch.setattr(pricing_engine_module.pricing_engine, 'calculate_tariff_purchase_price', pricing)
    return pricing


async def _open_tariff_period_callback(user, db, state, entry_callback: str, *, message_id: int = 10):
    callback = _callback(entry_callback, message_id=message_id)
    await purchase_mod.handle_extend_subscription(callback, user, db, state)
    markup = callback.message.edit_text.await_args.kwargs['reply_markup']
    period_callback = next(entry for entry in _callbacks(markup) if entry.startswith('tariff_extend:'))
    return _callback(period_callback, message_id=message_id)


@pytest.mark.asyncio
@pytest.mark.parametrize('entry_callback', [SUBSCRIPTION_EXTEND, MAIN_EXTEND])
@pytest.mark.parametrize('scenario', ['no_subscription', 'trial_without_tariff'])
async def test_extend_without_paid_tariff_keeps_safe_navigation(monkeypatch, entry_callback, scenario):
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    subscription = None
    if scenario == 'trial_without_tariff':
        subscription = SimpleNamespace(is_trial=True, tariff_id=None)
    user = SimpleNamespace(language='ru', subscription=subscription)
    callback = _callback(entry_callback)

    await purchase_mod.handle_extend_subscription(callback, user, SimpleNamespace(), _State())

    markup = callback.message.edit_text.await_args.kwargs['reply_markup']
    callbacks = _callbacks(markup)
    text = callback.message.edit_text.await_args.args[0]
    assert 'menu_buy' in callbacks
    if entry_callback == MAIN_EXTEND:
        assert 'webhook:close' not in callbacks
        assert callbacks[-1] == 'back_to_menu'
        assert markup.inline_keyboard[-1][0].text == get_texts('ru').BACK
        if scenario == 'no_subscription':
            assert 'Пробный период заканчивается' not in text
            assert 'Нет активной подписки' in text
        else:
            assert 'Пробный период заканчивается' in text
    else:
        assert 'webhook:close' in callbacks
        assert 'Пробный период заканчивается' in text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('entry_callback', 'expected_back'),
    [
        (SUBSCRIPTION_EXTEND, 'menu_subscription'),
        (MAIN_EXTEND, 'back_to_menu'),
    ],
)
async def test_tariff_extend_checkout_save_error_uses_origin_back(
    monkeypatch,
    entry_callback,
    expected_back,
):
    user, db, _current, _tariff = _tariff_extend_setup(monkeypatch)
    user.balance_kopeks = 0
    _mock_tariff_pricing(monkeypatch, total=10000)
    monkeypatch.setattr(type(settings), 'is_subscription_auto_checkout_enabled', lambda self: True)
    monkeypatch.setattr(tariff_purchase, 'save_checkout', AsyncMock(return_value=None))
    state = _State()
    period_callback = await _open_tariff_period_callback(user, db, state, entry_callback)

    await tariff_purchase.select_tariff_extend_period(period_callback, user, db, state)

    text = period_callback.message.edit_text.await_args.args[0]
    assert 'Не удалось сохранить заказ' in text
    markup = period_callback.message.edit_text.await_args.kwargs['reply_markup']
    assert _callbacks(markup) == [expected_back]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('entry_callback', 'expected_back'),
    [
        (SUBSCRIPTION_EXTEND, 'menu_subscription'),
        (MAIN_EXTEND, 'back_to_menu'),
    ],
)
async def test_tariff_extend_insufficient_balance_uses_origin_back(
    monkeypatch,
    entry_callback,
    expected_back,
):
    user, db, _current, _tariff = _tariff_extend_setup(monkeypatch)
    user.balance_kopeks = 0
    _mock_tariff_pricing(monkeypatch, total=10000)
    monkeypatch.setattr(type(settings), 'is_subscription_auto_checkout_enabled', lambda self: False)
    state = _State()
    period_callback = await _open_tariff_period_callback(user, db, state, entry_callback)

    await tariff_purchase.select_tariff_extend_period(period_callback, user, db, state)

    markup = period_callback.message.edit_text.await_args.kwargs['reply_markup']
    callbacks = _callbacks(markup)
    assert expected_back in callbacks
    assert 'subscription_extend' not in callbacks


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('entry_callback', 'expected_back'),
    [
        (SUBSCRIPTION_EXTEND, 'menu_subscription'),
        (MAIN_EXTEND, 'back_to_menu'),
    ],
)
async def test_tariff_extend_quote_unavailable_uses_origin_back(
    monkeypatch,
    entry_callback,
    expected_back,
):
    user, db, _current, _tariff = _tariff_extend_setup(monkeypatch)
    user.balance_kopeks = 50000
    _mock_tariff_pricing(monkeypatch, total=10000)
    monkeypatch.setattr(tariff_purchase, 'find_bound_checkout_token', AsyncMock(return_value=None))
    monkeypatch.setattr(tariff_purchase, 'save_manual_quote', AsyncMock(return_value=None))
    state = _State()
    period_callback = await _open_tariff_period_callback(user, db, state, entry_callback)

    await tariff_purchase.select_tariff_extend_period(period_callback, user, db, state)

    text = period_callback.message.edit_text.await_args.args[0]
    assert 'Не удалось подготовить заказ' in text
    markup = period_callback.message.edit_text.await_args.kwargs['reply_markup']
    assert _callbacks(markup) == [expected_back]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('entry_callback', 'expected_back'),
    [
        (SUBSCRIPTION_EXTEND, 'menu_subscription'),
        (MAIN_EXTEND, 'back_to_menu'),
    ],
)
async def test_tariff_extend_confirmation_uses_origin_back_and_stores_origin_in_quote(
    monkeypatch,
    entry_callback,
    expected_back,
):
    user, db, _current, _tariff = _tariff_extend_setup(monkeypatch)
    user.balance_kopeks = 50000
    _mock_tariff_pricing(monkeypatch, total=10000)
    monkeypatch.setattr(tariff_purchase, 'find_bound_checkout_token', AsyncMock(return_value=None))
    save_quote = AsyncMock(return_value='abcdef1234567890')
    monkeypatch.setattr(tariff_purchase, 'save_manual_quote', save_quote)
    state = _State()
    period_callback = await _open_tariff_period_callback(user, db, state, entry_callback)

    await tariff_purchase.select_tariff_extend_period(period_callback, user, db, state)

    assert save_quote.await_args.kwargs['extend_entry_callback'] == entry_callback
    markup = period_callback.message.edit_text.await_args.kwargs['reply_markup']
    callbacks = _callbacks(markup)
    assert 'tariff_ext_confirm:abcdef1234567890' in callbacks
    assert expected_back in callbacks


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('entry_callback', 'expected_back'),
    [
        (SUBSCRIPTION_EXTEND, 'menu_subscription'),
        (MAIN_EXTEND, 'back_to_menu'),
    ],
)
async def test_tariff_extend_price_reconfirmation_keeps_quote_origin(
    monkeypatch,
    entry_callback,
    expected_back,
):
    user, db, current, tariff = _tariff_extend_setup(monkeypatch)
    user.balance_kopeks = 50000
    _mock_tariff_pricing(monkeypatch, total=15000)
    quote = {
        'user_id': user.id,
        'action': 'tariff_extend',
        'subscription_id': current.id,
        'tariff_id': tariff.id,
        'period_days': 30,
        'max_price_kopeks': 10000,
        'bound_checkout_token': None,
        'extend_entry_callback': entry_callback,
    }
    monkeypatch.setattr(tariff_purchase, 'load_manual_quote', AsyncMock(return_value=quote))
    save_quote = AsyncMock(return_value='newquote12345678')
    monkeypatch.setattr(tariff_purchase, 'save_manual_quote', save_quote)
    monkeypatch.setattr('app.database.crud.user.lock_user_for_pricing', AsyncMock(return_value=user))
    callback = _callback('tariff_ext_confirm:oldquote12345678')

    await tariff_purchase.confirm_tariff_extend(callback, user, db, _State())

    markup = callback.message.edit_text.await_args.kwargs['reply_markup']
    callbacks = _callbacks(markup)
    assert 'tariff_ext_confirm:newquote12345678' in callbacks
    assert expected_back in callbacks
    assert save_quote.await_args.kwargs['extend_entry_callback'] == entry_callback


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('entry_callback', 'expected_back'),
    [
        (SUBSCRIPTION_EXTEND, 'menu_subscription'),
        (MAIN_EXTEND, 'back_to_menu'),
    ],
)
async def test_tariff_extend_price_reconfirmation_quote_error_keeps_quote_origin(
    monkeypatch,
    entry_callback,
    expected_back,
):
    user, db, current, tariff = _tariff_extend_setup(monkeypatch)
    user.balance_kopeks = 50000
    _mock_tariff_pricing(monkeypatch, total=15000)
    quote = {
        'user_id': user.id,
        'action': 'tariff_extend',
        'subscription_id': current.id,
        'tariff_id': tariff.id,
        'period_days': 30,
        'max_price_kopeks': 10000,
        'bound_checkout_token': None,
        'extend_entry_callback': entry_callback,
    }
    monkeypatch.setattr(tariff_purchase, 'load_manual_quote', AsyncMock(return_value=quote))
    monkeypatch.setattr(tariff_purchase, 'save_manual_quote', AsyncMock(return_value=None))
    monkeypatch.setattr('app.database.crud.user.lock_user_for_pricing', AsyncMock(return_value=user))
    callback = _callback('tariff_ext_confirm:oldquote12345678')

    await tariff_purchase.confirm_tariff_extend(callback, user, db, _State())

    text = callback.message.edit_text.await_args.args[0]
    assert 'Не удалось подготовить заказ' in text
    markup = callback.message.edit_text.await_args.kwargs['reply_markup']
    assert _callbacks(markup) == [expected_back]


@pytest.mark.asyncio
async def test_parallel_tariff_extend_messages_keep_their_own_origins(monkeypatch):
    user, db, _current, _tariff = _tariff_extend_setup(monkeypatch)
    user.balance_kopeks = 0
    _mock_tariff_pricing(monkeypatch, total=10000)
    monkeypatch.setattr(type(settings), 'is_subscription_auto_checkout_enabled', lambda self: False)
    state = _State()

    main_period_callback = await _open_tariff_period_callback(user, db, state, MAIN_EXTEND, message_id=10)
    sub_period_callback = await _open_tariff_period_callback(user, db, state, SUBSCRIPTION_EXTEND, message_id=11)
    assert main_period_callback.data.endswith(':m')
    assert not sub_period_callback.data.endswith(':m')

    await tariff_purchase.select_tariff_extend_period(main_period_callback, user, db, state)
    main_markup = main_period_callback.message.edit_text.await_args.kwargs['reply_markup']
    assert 'back_to_menu' in _callbacks(main_markup)
    assert 'menu_subscription' not in _callbacks(main_markup)

    await tariff_purchase.select_tariff_extend_period(sub_period_callback, user, db, state)
    sub_markup = sub_period_callback.message.edit_text.await_args.kwargs['reply_markup']
    assert 'menu_subscription' in _callbacks(sub_markup)
    assert 'back_to_menu' not in _callbacks(sub_markup)


def _patch_classic_renewal(monkeypatch, *, total: int = 60000):
    settings_cls = type(settings)
    monkeypatch.setattr(settings_cls, 'get_available_renewal_periods', lambda self: [30])
    monkeypatch.setattr(settings_cls, 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(settings_cls, 'is_tariffs_mode', lambda self: False)
    monkeypatch.setattr(settings_cls, 'is_devices_selection_enabled', lambda self: False)
    monkeypatch.setattr(settings_cls, 'is_traffic_fixed', lambda self: False)
    monkeypatch.setattr(purchase_mod, 'calculate_months_from_days', lambda days: 1)
    monkeypatch.setattr(purchase_mod, '_get_promo_offer_discount_percent', lambda user: 0)
    monkeypatch.setattr(purchase_mod, '_build_promo_group_discount_text', AsyncMock(return_value=''))
    monkeypatch.setattr(purchase_mod, '_get_promo_offer_hint', AsyncMock(return_value=None))
    pricing = SimpleNamespace(
        original_total=total,
        final_total=total,
        base_price=total,
        servers_price=0,
        traffic_price=0,
        devices_price=0,
        promo_group_discount=0,
        offer_discount=0,
        promo_offer_discount=0,
        breakdown={'offer_discount_pct': 0},
    )
    fake_engine = SimpleNamespace(calculate_renewal_price=AsyncMock(return_value=pricing))
    monkeypatch.setattr(pricing_engine_module, 'pricing_engine', fake_engine)


def _patch_balance_amount_screen(monkeypatch):
    monkeypatch.setattr(settings, 'TELEGRAM_STARS_ENABLED', False)
    monkeypatch.setattr(settings, 'SUPPORT_TOPUP_ENABLED', False)
    monkeypatch.setattr(settings, 'YOOKASSA_ENABLED', True, raising=False)
    monkeypatch.setattr(settings, 'YOOKASSA_SHOP_ID', 'shop', raising=False)
    monkeypatch.setattr(settings, 'YOOKASSA_SECRET_KEY', 'secret', raising=False)
    monkeypatch.setattr(settings, 'YOOKASSA_SBP_ENABLED', False, raising=False)
    monkeypatch.setattr(
        balance_main,
        '_get_method_limits_map',
        AsyncMock(return_value={'yookassa': (5000, 1_000_000)}),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('entry_callback', 'expected_back'),
    [
        (SUBSCRIPTION_EXTEND, 'menu_subscription'),
        (MAIN_EXTEND, 'back_to_menu'),
    ],
)
@pytest.mark.parametrize('auto_checkout', [False, True])
@pytest.mark.parametrize('supports_missing', [True, False])
async def test_classic_renewal_insufficient_balance_uses_origin_back(
    monkeypatch,
    entry_callback,
    expected_back,
    auto_checkout,
    supports_missing,
):
    _patch_classic_renewal(monkeypatch)
    _patch_balance_amount_screen(monkeypatch)
    subscription = _classic_subscription()
    user = SimpleNamespace(
        id=42,
        telegram_id=555,
        language='ru',
        balance_kopeks=0,
        subscription=subscription,
        promo_group_id=None,
    )
    callback_data = 'extend_period_30:m' if entry_callback == MAIN_EXTEND else 'extend_period_30'
    callback = _callback(callback_data)
    monkeypatch.setattr('app.database.crud.user.lock_user_for_pricing', AsyncMock(return_value=user))
    monkeypatch.setattr(type(settings), 'is_subscription_auto_checkout_enabled', lambda self: auto_checkout)
    monkeypatch.setattr(purchase_mod, '_supports_missing_topup_amount', AsyncMock(return_value=supports_missing))
    monkeypatch.setattr(purchase_mod, 'save_checkout', AsyncMock(return_value='abcdef1234567890'))

    await purchase_mod.confirm_extend_subscription(callback, user, SimpleNamespace(), _State())

    markup = callback.message.edit_text.await_args.kwargs['reply_markup']
    callbacks = _callbacks(markup)
    assert expected_back in callbacks
    if expected_back == 'menu_subscription':
        assert 'back_to_menu' not in callbacks
    if not supports_missing:
        assert any(entry.startswith('topup_sum|') for entry in callbacks)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('entry_callback', 'expected_back'),
    [
        (SUBSCRIPTION_EXTEND, 'menu_subscription'),
        (MAIN_EXTEND, 'back_to_menu'),
    ],
)
async def test_classic_cart_restore_insufficient_uses_origin_back(
    monkeypatch,
    entry_callback,
    expected_back,
):
    cart_data = {
        'cart_mode': 'extend',
        'period_days': 30,
        'countries': [],
        'devices': 1,
        'traffic_gb': 0,
        'total_price': 50000,
        'saved_cart': True,
        'user_id': 42,
        'extend_entry_callback': entry_callback,
    }
    user = SimpleNamespace(
        id=42,
        telegram_id=555,
        language='ru',
        balance_kopeks=10000,
        promo_group_id=None,
    )
    callback = _callback('return_to_saved_cart')
    cart_service = SimpleNamespace(
        get_user_cart=AsyncMock(return_value=cart_data),
        save_user_cart=AsyncMock(),
    )
    monkeypatch.setattr(purchase_mod, 'user_cart_service', cart_service)
    monkeypatch.setattr(purchase_mod, '_get_available_countries', AsyncMock(return_value=[]))
    monkeypatch.setattr(purchase_mod, 'format_period_description', lambda days, language: '30 дней')
    monkeypatch.setattr(type(settings), 'is_devices_selection_enabled', lambda self: True)
    monkeypatch.setattr(type(settings), 'is_traffic_fixed', lambda self: False)
    monkeypatch.setattr(type(settings), 'is_subscription_auto_checkout_enabled', lambda self: False)
    monkeypatch.setattr(settings, 'CART_RESUME_ENABLED', True)

    await purchase_mod.return_to_saved_cart(callback, _State(), user, SimpleNamespace())

    markup = callback.message.edit_text.await_args.kwargs['reply_markup']
    callbacks = _callbacks(markup)
    assert expected_back in callbacks
    if expected_back == 'menu_subscription':
        assert 'back_to_menu' not in callbacks


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('entry_callback', 'expected_back'),
    [
        (SUBSCRIPTION_EXTEND, 'menu_subscription'),
        (MAIN_EXTEND, 'back_to_menu'),
    ],
)
async def test_classic_cart_restore_confirmation_uses_origin_back(
    monkeypatch,
    entry_callback,
    expected_back,
):
    cart_data = {
        'cart_mode': 'extend',
        'period_days': 30,
        'countries': [],
        'devices': 1,
        'traffic_gb': 0,
        'total_price': 30000,
        'saved_cart': True,
        'user_id': 42,
        'extend_entry_callback': entry_callback,
    }
    user = SimpleNamespace(
        id=42,
        telegram_id=555,
        language='ru',
        balance_kopeks=50000,
        promo_group_id=None,
    )
    callback = _callback('return_to_saved_cart')
    cart_service = SimpleNamespace(
        get_user_cart=AsyncMock(return_value=cart_data),
        save_user_cart=AsyncMock(),
    )
    monkeypatch.setattr(purchase_mod, 'user_cart_service', cart_service)
    monkeypatch.setattr(purchase_mod, '_get_available_countries', AsyncMock(return_value=[]))
    monkeypatch.setattr(purchase_mod, 'format_period_description', lambda days, language: '30 дней')
    monkeypatch.setattr(type(settings), 'is_devices_selection_enabled', lambda self: True)
    monkeypatch.setattr(type(settings), 'is_traffic_fixed', lambda self: False)
    monkeypatch.setattr(settings, 'CART_RESUME_ENABLED', True)
    state = _State()

    await purchase_mod.return_to_saved_cart(callback, state, user, SimpleNamespace())

    markup = callback.message.edit_text.await_args.kwargs['reply_markup']
    callbacks = _callbacks(markup)
    assert expected_back in callbacks
    if expected_back == 'menu_subscription':
        assert 'back_to_menu' not in callbacks
    assert state.data['extend_entry_callback'] == entry_callback


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('entry_callback', 'expected_back'),
    [
        (SUBSCRIPTION_EXTEND, 'menu_subscription'),
        (MAIN_EXTEND, 'back_to_menu'),
    ],
)
async def test_classic_cart_restore_keeps_origin_after_recalculation(
    monkeypatch,
    entry_callback,
    expected_back,
):
    cart_data = {
        'cart_mode': 'extend',
        'period_days': 30,
        'countries': [],
        'devices': 5,
        'traffic_gb': 0,
        'total_price': 50000,
        'total_devices_price': 15000,
        'saved_cart': True,
        'user_id': 42,
        'extend_entry_callback': entry_callback,
    }
    recalculated = {
        'period_days': 30,
        'countries': [],
        'devices': 1,
        'traffic_gb': 0,
        'total_price': 30000,
        'total_devices_price': 0,
    }
    user = SimpleNamespace(
        id=42,
        telegram_id=555,
        language='ru',
        balance_kopeks=50000,
        promo_group_id=None,
    )
    callback = _callback('return_to_saved_cart')
    cart_service = SimpleNamespace(
        get_user_cart=AsyncMock(return_value=cart_data),
        save_user_cart=AsyncMock(),
    )
    monkeypatch.setattr(purchase_mod, 'user_cart_service', cart_service)
    monkeypatch.setattr(purchase_mod, '_get_available_countries', AsyncMock(return_value=[]))
    monkeypatch.setattr(purchase_mod, 'format_period_description', lambda days, language: '30 дней')
    monkeypatch.setattr(
        purchase_mod,
        '_prepare_subscription_summary',
        AsyncMock(return_value=('ignored', recalculated)),
    )
    monkeypatch.setattr(type(settings), 'is_devices_selection_enabled', lambda self: False)
    monkeypatch.setattr(type(settings), 'is_traffic_fixed', lambda self: False)
    monkeypatch.setattr(settings, 'CART_RESUME_ENABLED', True)
    state = _State()

    await purchase_mod.return_to_saved_cart(callback, state, user, SimpleNamespace())

    saved_payload = cart_service.save_user_cart.await_args.args[1]
    assert saved_payload['extend_entry_callback'] == entry_callback
    assert state.data['extend_entry_callback'] == entry_callback
    markup = callback.message.edit_text.await_args.kwargs['reply_markup']
    assert expected_back in _callbacks(markup)


def _cancel_callback(markup) -> str | None:
    cancel_text = get_texts('ru').CANCEL
    for row in markup.inline_keyboard:
        for button in row:
            if button.text == cancel_text:
                return button.callback_data
    return None


def _classic_pricing_details() -> dict:
    return {
        'base_price': 50_000,
        'base_price_original': 50_000,
        'base_discount_percent': 0,
        'base_discount_total': 0,
        'traffic_price_per_month': 0,
        'traffic_discount_percent': 0,
        'traffic_discount_total': 0,
        'total_traffic_price': 0,
        'servers_price_per_month': 0,
        'servers_discount_percent': 0,
        'servers_discount_total': 0,
        'total_servers_price': 0,
        'devices_price_per_month': 0,
        'devices_discount_percent': 0,
        'devices_discount_total': 0,
        'total_devices_price': 0,
        'months_in_period': 1,
        'servers_individual_prices': [],
    }


class _ConfirmSubscriptionService:
    async def create_remnawave_user(self, *args, **kwargs):
        return SimpleNamespace(id=1)

    async def update_remnawave_user(self, *args, **kwargs):
        return SimpleNamespace(id=1)


class _ConfirmAdminNotifications:
    def __init__(self, *args, **kwargs):
        pass

    async def send_subscription_purchase_notification(self, *args, **kwargs):
        return None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('entry_callback', 'expected_back'),
    [
        (SUBSCRIPTION_EXTEND, 'menu_subscription'),
        (MAIN_EXTEND, 'back_to_menu'),
    ],
)
async def test_resume_subscription_checkout_preserves_origin_and_cancel_route(
    monkeypatch,
    entry_callback,
    expected_back,
):
    draft = {
        'period_days': 30,
        'countries': [],
        'devices': 1,
        'traffic_gb': 0,
        'total_price': 50000,
        'cart_mode': 'extend',
        'extend_entry_callback': entry_callback,
        'saved_cart': True,
        'user_id': 42,
    }
    prepared_without_origin = {
        'period_days': 30,
        'countries': [],
        'devices': 1,
        'traffic_gb': 0,
        'total_price': 50000,
    }
    user = SimpleNamespace(id=42, telegram_id=555, language='ru')
    callback = _callback('subscription_resume_checkout')
    state = _State()
    save_draft = AsyncMock(return_value=True)
    monkeypatch.setattr(purchase_mod, 'get_subscription_checkout_draft', AsyncMock(return_value=draft))
    monkeypatch.setattr(purchase_mod, 'save_subscription_checkout_draft', save_draft)
    monkeypatch.setattr(
        purchase_mod,
        '_prepare_subscription_summary',
        AsyncMock(return_value=('summary', prepared_without_origin)),
    )

    await purchase_mod.resume_subscription_checkout(callback, state, user)

    assert state.data['extend_entry_callback'] == entry_callback
    assert state.data['cart_mode'] == 'extend'
    assert save_draft.await_args.args[1]['extend_entry_callback'] == entry_callback
    markup = callback.message.edit_text.await_args.kwargs['reply_markup']
    cancel_data = _cancel_callback(markup)
    assert cancel_data == f'subscription_cancel:{expected_back}'
    opposite_origin = MAIN_EXTEND if entry_callback == SUBSCRIPTION_EXTEND else SUBSCRIPTION_EXTEND
    opposite_draft = {
        **draft,
        'extend_entry_callback': opposite_origin,
    }
    state.data['extend_entry_callback'] = opposite_origin

    cart_service = SimpleNamespace(
        get_user_cart=AsyncMock(return_value=None),
        delete_user_cart=AsyncMock(return_value=True),
    )
    show_main = AsyncMock()
    show_subscription = AsyncMock()
    monkeypatch.setattr(autopay_mod, 'user_cart_service', cart_service)
    monkeypatch.setattr(autopay_mod, 'clear_subscription_checkout_draft', AsyncMock(return_value=True))
    monkeypatch.setattr(autopay_mod, 'get_subscription_checkout_draft', AsyncMock(return_value=opposite_draft))
    monkeypatch.setattr('app.handlers.menu.show_main_menu', show_main)
    monkeypatch.setattr(purchase_mod, 'show_subscription_info', show_subscription)

    await autopay_mod.handle_subscription_cancel(_callback(cancel_data), state, user, SimpleNamespace())

    if expected_back == 'menu_subscription':
        show_subscription.assert_awaited_once()
        show_main.assert_not_awaited()
    else:
        show_main.assert_awaited_once()
        show_subscription.assert_not_awaited()


@pytest.mark.asyncio
async def test_subscription_cancel_normal_purchase_ignores_old_extend_cart(monkeypatch):
    user = SimpleNamespace(id=42, telegram_id=555, language='ru')
    state = _State(
        {
            'period_days': 30,
            'countries': ['squad'],
            'devices': 1,
            'traffic_gb': 0,
            'total_price': 50000,
        }
    )
    normal_draft = {
        'period_days': 30,
        'countries': ['squad'],
        'devices': 1,
        'traffic_gb': 0,
        'total_price': 50000,
    }
    old_extend_cart = {
        'cart_mode': 'extend',
        'extend_entry_callback': SUBSCRIPTION_EXTEND,
        'period_days': 30,
        'total_price': 50000,
    }
    cart_service = SimpleNamespace(
        get_user_cart=AsyncMock(return_value=old_extend_cart),
        delete_user_cart=AsyncMock(return_value=True),
    )
    show_main = AsyncMock()
    show_subscription = AsyncMock()
    monkeypatch.setattr(autopay_mod, 'user_cart_service', cart_service)
    monkeypatch.setattr(autopay_mod, 'clear_subscription_checkout_draft', AsyncMock(return_value=True))
    monkeypatch.setattr(autopay_mod, 'get_subscription_checkout_draft', AsyncMock(return_value=normal_draft))
    monkeypatch.setattr('app.handlers.menu.show_main_menu', show_main)
    monkeypatch.setattr(purchase_mod, 'show_subscription_info', show_subscription)

    await autopay_mod.handle_subscription_cancel(
        _callback('subscription_cancel'),
        state,
        user,
        SimpleNamespace(),
    )

    show_main.assert_awaited_once()
    show_subscription.assert_not_awaited()
    cart_service.delete_user_cart.assert_awaited_once_with(user.id)


@pytest.mark.asyncio
async def test_subscription_cancel_without_current_context_falls_back_to_cart_origin(monkeypatch):
    user = SimpleNamespace(id=42, telegram_id=555, language='ru')
    old_extend_cart = {
        'cart_mode': 'extend',
        'extend_entry_callback': SUBSCRIPTION_EXTEND,
        'period_days': 30,
        'total_price': 50000,
    }
    cart_service = SimpleNamespace(
        get_user_cart=AsyncMock(return_value=old_extend_cart),
        delete_user_cart=AsyncMock(return_value=True),
    )
    show_main = AsyncMock()
    show_subscription = AsyncMock()
    monkeypatch.setattr(autopay_mod, 'user_cart_service', cart_service)
    monkeypatch.setattr(autopay_mod, 'clear_subscription_checkout_draft', AsyncMock(return_value=True))
    monkeypatch.setattr(autopay_mod, 'get_subscription_checkout_draft', AsyncMock(return_value=None))
    monkeypatch.setattr('app.handlers.menu.show_main_menu', show_main)
    monkeypatch.setattr(purchase_mod, 'show_subscription_info', show_subscription)

    await autopay_mod.handle_subscription_cancel(
        _callback('subscription_cancel'),
        _State(),
        user,
        SimpleNamespace(),
    )

    show_subscription.assert_awaited_once()
    show_main.assert_not_awaited()


def test_subscription_cancel_registration_rejects_unknown_suffixes():
    dispatcher = Dispatcher()
    purchase_mod.register_handlers(dispatcher)
    handler = next(
        item for item in dispatcher.callback_query.handlers if item.callback is autopay_mod.handle_subscription_cancel
    )
    filter_callable = handler.filters[0].callback

    for allowed in (
        'subscription_cancel',
        'subscription_cancel:menu_subscription',
        'subscription_cancel:back_to_menu',
    ):
        assert filter_callable(SimpleNamespace(data=allowed)) is True
    for rejected in (
        'subscription_cancel_other',
        'subscription_cancel:unknown',
    ):
        assert filter_callable(SimpleNamespace(data=rejected)) is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('entry_callback', 'expected_back'),
    [
        (SUBSCRIPTION_EXTEND, 'menu_subscription'),
        (MAIN_EXTEND, 'back_to_menu'),
    ],
)
async def test_subscription_cancel_uses_origin_from_draft_only(
    monkeypatch,
    entry_callback,
    expected_back,
):
    draft = {
        'period_days': 30,
        'countries': [],
        'devices': 1,
        'traffic_gb': 0,
        'total_price': 50000,
        'cart_mode': 'extend',
        'extend_entry_callback': entry_callback,
    }
    user = SimpleNamespace(id=42, telegram_id=555, language='ru')
    cart_service = SimpleNamespace(
        get_user_cart=AsyncMock(return_value=None),
        delete_user_cart=AsyncMock(return_value=True),
    )
    show_main = AsyncMock()
    show_subscription = AsyncMock()
    monkeypatch.setattr(autopay_mod, 'user_cart_service', cart_service)
    monkeypatch.setattr(autopay_mod, 'clear_subscription_checkout_draft', AsyncMock(return_value=True))
    monkeypatch.setattr(autopay_mod, 'get_subscription_checkout_draft', AsyncMock(return_value=draft))
    monkeypatch.setattr('app.handlers.menu.show_main_menu', show_main)
    monkeypatch.setattr(purchase_mod, 'show_subscription_info', show_subscription)

    await autopay_mod.handle_subscription_cancel(
        _callback('subscription_cancel'),
        _State(),
        user,
        SimpleNamespace(),
    )

    if expected_back == 'menu_subscription':
        show_subscription.assert_awaited_once()
        show_main.assert_not_awaited()
    else:
        show_main.assert_awaited_once()
        show_subscription.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('entry_callback', 'expected_back'),
    [
        (SUBSCRIPTION_EXTEND, 'menu_subscription'),
        (MAIN_EXTEND, 'back_to_menu'),
    ],
)
async def test_clear_saved_cart_routes_to_origin(monkeypatch, entry_callback, expected_back):
    cart_data = {
        'cart_mode': 'extend',
        'period_days': 30,
        'total_price': 50000,
        'extend_entry_callback': entry_callback,
    }
    user = SimpleNamespace(id=42, telegram_id=555, language='ru')
    cart_service = SimpleNamespace(
        get_user_cart=AsyncMock(return_value=cart_data),
        delete_user_cart=AsyncMock(return_value=True),
    )
    show_subscription = AsyncMock()
    show_main = AsyncMock()
    monkeypatch.setattr(purchase_mod, 'user_cart_service', cart_service)
    monkeypatch.setattr(purchase_mod, 'show_subscription_info', show_subscription)
    monkeypatch.setattr('app.handlers.menu.show_main_menu', show_main)

    await purchase_mod.clear_saved_cart(_callback('clear_saved_cart'), _State(), user, SimpleNamespace())

    if expected_back == 'menu_subscription':
        show_subscription.assert_awaited_once()
        show_main.assert_not_awaited()
    else:
        show_main.assert_awaited_once()
        show_subscription.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('entry_callback', 'expected_back'),
    [
        (SUBSCRIPTION_EXTEND, 'menu_subscription'),
        (MAIN_EXTEND, 'back_to_menu'),
    ],
)
@pytest.mark.parametrize('auto_checkout', [False, True])
async def test_save_cart_and_redirect_to_topup_uses_origin_back(
    monkeypatch,
    entry_callback,
    expected_back,
    auto_checkout,
):
    _patch_balance_amount_screen(monkeypatch)
    user = SimpleNamespace(id=42, telegram_id=555, language='ru', balance_kopeks=1000)
    state = _State(
        {
            'period_days': 30,
            'countries': [],
            'devices': 1,
            'traffic_gb': 0,
            'total_price': 50000,
            'cart_mode': 'extend',
            'extend_entry_callback': entry_callback,
        }
    )
    callback = _callback('subscription_confirm')
    save_checkout = AsyncMock(return_value='abcdef1234567890')
    monkeypatch.setattr(type(settings), 'is_subscription_auto_checkout_enabled', lambda self: auto_checkout)
    monkeypatch.setattr(purchase_mod, 'save_checkout', save_checkout)
    monkeypatch.setattr(settings, 'CART_RESUME_ENABLED', True)

    await purchase_mod.save_cart_and_redirect_to_topup(callback, state, user, 49000)

    markup = callback.message.edit_text.await_args.kwargs['reply_markup']
    callbacks = _callbacks(markup)
    assert expected_back in callbacks
    if expected_back == 'menu_subscription':
        assert 'back_to_menu' not in callbacks
    if auto_checkout:
        assert save_checkout.await_args.args[1]['extend_entry_callback'] == entry_callback


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('entry_callback', 'expected_back'),
    [
        (SUBSCRIPTION_EXTEND, 'menu_subscription'),
        (MAIN_EXTEND, 'back_to_menu'),
    ],
)
async def test_confirm_purchase_period_error_uses_origin_back(monkeypatch, entry_callback, expected_back):
    user = SimpleNamespace(id=42, telegram_id=555, language='ru', balance_kopeks=10000)
    state = _State({'cart_mode': 'extend', 'extend_entry_callback': entry_callback})
    callback = _callback('subscription_confirm')
    monkeypatch.setattr(purchase_mod, 'save_subscription_checkout_draft', AsyncMock(return_value=True))
    monkeypatch.setattr(purchase_mod, 'should_offer_checkout_resume', lambda *a, **k: False)

    await purchase_mod.confirm_purchase(callback, state, user, SimpleNamespace())

    markup = callback.message.edit_text.await_args.kwargs['reply_markup']
    callbacks = _callbacks(markup)
    assert expected_back in callbacks
    if expected_back == 'menu_subscription':
        assert 'back_to_menu' not in callbacks


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('entry_callback', 'expected_back'),
    [
        (SUBSCRIPTION_EXTEND, 'menu_subscription'),
        (MAIN_EXTEND, 'back_to_menu'),
    ],
)
async def test_confirm_purchase_insufficient_uses_origin_back(monkeypatch, entry_callback, expected_back):
    user = SimpleNamespace(
        id=42,
        telegram_id=555,
        language='ru',
        balance_kopeks=0,
        restriction_subscription=False,
        subscription=None,
        promo_group_id=None,
    )
    state = _State(
        {
            'period_days': 30,
            'countries': [],
            'devices': 1,
            'final_traffic_gb': 0,
            'total_price': 50000,
            'cart_mode': 'extend',
            'extend_entry_callback': entry_callback,
        }
    )
    callback = _callback('subscription_confirm')
    pricing_result = SimpleNamespace(final_total=50000, promo_offer_discount=0, breakdown={'offer_discount_pct': 0})
    monkeypatch.setattr(purchase_mod, 'save_subscription_checkout_draft', AsyncMock(return_value=True))
    monkeypatch.setattr(purchase_mod, 'should_offer_checkout_resume', lambda *a, **k: False)
    monkeypatch.setattr('app.database.crud.user.lock_user_for_pricing', AsyncMock(return_value=user))
    monkeypatch.setattr(
        pricing_engine_module.pricing_engine,
        'calculate_classic_new_subscription_price',
        AsyncMock(return_value=pricing_result),
    )
    monkeypatch.setattr(
        pricing_engine_module.PricingEngine,
        'classic_pricing_to_purchase_details',
        staticmethod(lambda pricing: _classic_pricing_details()),
    )
    monkeypatch.setattr(type(settings), 'is_subscription_auto_checkout_enabled', lambda self: False)
    monkeypatch.setattr(purchase_mod, '_supports_missing_topup_amount', AsyncMock(return_value=True))

    await purchase_mod.confirm_purchase(callback, state, user, SimpleNamespace())

    markup = callback.message.edit_text.await_args.kwargs['reply_markup']
    callbacks = _callbacks(markup)
    assert expected_back in callbacks
    if expected_back == 'menu_subscription':
        assert 'back_to_menu' not in callbacks


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('entry_callback', 'expected_back'),
    [
        (SUBSCRIPTION_EXTEND, 'menu_subscription'),
        (MAIN_EXTEND, 'back_to_menu'),
    ],
)
async def test_confirm_purchase_success_uses_origin_back(monkeypatch, entry_callback, expected_back):
    now = datetime.now(UTC)
    subscription = SimpleNamespace(
        id=7,
        user_id=42,
        is_trial=False,
        start_date=now - timedelta(days=40),
        end_date=now - timedelta(days=1),
        base_trial_end_date=None,
        status='expired',
        traffic_limit_gb=100,
        device_limit=1,
        connected_squads=['squad'],
        updated_at=now,
        traffic_used_gb=0.0,
        remnawave_id=555,
        autopay_enabled=False,
    )
    user = SimpleNamespace(
        id=42,
        telegram_id=555,
        language='ru',
        balance_kopeks=200000,
        remnawave_id=555,
        restriction_subscription=False,
        subscription=subscription,
        promo_group_id=None,
    )
    state = _State(
        {
            'period_days': 30,
            'countries': ['squad'],
            'devices': 1,
            'final_traffic_gb': 100,
            'total_price': 50000,
            'cart_mode': 'extend',
            'extend_entry_callback': entry_callback,
        }
    )
    callback = _callback('subscription_confirm')
    callback.bot = SimpleNamespace()
    db = AsyncMock()
    pricing_result = SimpleNamespace(final_total=50000, promo_offer_discount=0, breakdown={'offer_discount_pct': 0})

    monkeypatch.setattr(purchase_mod, 'save_subscription_checkout_draft', AsyncMock(return_value=True))
    monkeypatch.setattr(purchase_mod, 'clear_subscription_checkout_draft', AsyncMock(return_value=True))
    monkeypatch.setattr(purchase_mod, 'should_offer_checkout_resume', lambda *a, **k: False)
    monkeypatch.setattr('app.database.crud.user.lock_user_for_pricing', AsyncMock(return_value=user))
    monkeypatch.setattr(
        pricing_engine_module.pricing_engine,
        'calculate_classic_new_subscription_price',
        AsyncMock(return_value=pricing_result),
    )
    monkeypatch.setattr(
        pricing_engine_module.PricingEngine,
        'classic_pricing_to_purchase_details',
        staticmethod(lambda pricing: _classic_pricing_details()),
    )
    monkeypatch.setattr(purchase_mod, 'subtract_user_balance', AsyncMock(return_value=True))
    monkeypatch.setattr(purchase_mod, 'create_transaction', AsyncMock(return_value=SimpleNamespace(id=1)))
    monkeypatch.setattr(
        'app.services.grace_access_echo.undo_grace_overlay_echo',
        AsyncMock(return_value=set()),
    )
    monkeypatch.setattr('app.database.crud.server_squad.get_server_ids_by_uuids', AsyncMock(return_value=[]))
    monkeypatch.setattr('app.database.crud.server_squad.add_user_to_servers', AsyncMock())
    monkeypatch.setattr('app.database.crud.subscription.add_subscription_servers', AsyncMock())
    monkeypatch.setattr(
        'app.services.referral_purchase_service.register_first_purchase_after_purchase',
        AsyncMock(),
    )
    monkeypatch.setattr(purchase_mod, 'SubscriptionService', _ConfirmSubscriptionService)
    monkeypatch.setattr(purchase_mod, 'AdminNotificationService', _ConfirmAdminNotifications)
    monkeypatch.setattr(purchase_mod, 'get_display_subscription_link', lambda *a, **k: None)
    monkeypatch.setattr(purchase_mod, 'finish_manual_checkout', AsyncMock())
    monkeypatch.setattr(type(settings), 'is_devices_selection_enabled', lambda self: True)
    monkeypatch.setattr(type(settings), 'is_traffic_fixed', lambda self: False)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(type(settings), 'get_support_contact_url', lambda self: None)
    monkeypatch.setattr(type(settings), 'should_hide_subscription_link', lambda self: False)

    await purchase_mod.confirm_purchase(callback, state, user, db)

    markup = callback.message.edit_text.await_args.kwargs['reply_markup']
    callbacks = _callbacks(markup)
    assert expected_back in callbacks
    if expected_back == 'menu_subscription':
        assert 'back_to_menu' not in callbacks
