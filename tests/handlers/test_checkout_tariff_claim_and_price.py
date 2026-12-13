"""Real callback-route tests for manual tariff confirmations.

Each test renders the actual confirmation screen/keyboard, takes the button's
``callback_data`` and invokes the registered handler with it.  A confirmation is
only chargeable through the immutable server-side quote embedded in that button:
the handler never trusts mutable FSM state or re-derived callback fields.
"""

from __future__ import annotations

import fnmatch
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.handlers.subscription import purchase as purchase_mod, tariff_purchase as tariff_mod
from app.services import subscription_invoice as invoice
from app.services.user_cart_service import UserCartService


TOKEN = 'aaaaaaaaaaaaaaaa'
OTHER_TOKEN = 'bbbbbbbbbbbbbbbb'
USER_ID = 99
SUB_ID = 11
TARIFF_ID = 3
OTHER_TARIFF_ID = 99
PERIOD = 30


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


@pytest.fixture
def cart_service(monkeypatch):
    service = UserCartService()
    service._redis_client = _MockRedis()
    service._initialized = True
    monkeypatch.setattr(invoice, 'user_cart_service', service)
    return service


class _PanelStub:
    async def create_remnawave_user(self, *args, **kwargs):
        return None

    async def update_remnawave_user(self, *args, **kwargs):
        return None


class _AdminNotifyStub:
    def __init__(self, bot):
        self.bot = bot

    async def send_subscription_purchase_notification(self, *args, **kwargs):
        return None


def _callback(data: str) -> SimpleNamespace:
    return SimpleNamespace(
        data=data,
        bot=AsyncMock(),
        message=SimpleNamespace(edit_text=AsyncMock()),
        answer=AsyncMock(),
    )


def _user(balance: int = 50_000) -> SimpleNamespace:
    return SimpleNamespace(
        id=USER_ID,
        telegram_id=555,
        language='ru',
        balance_kopeks=balance,
        get_primary_promo_group=lambda: None,
    )


def _tariff() -> SimpleNamespace:
    return SimpleNamespace(
        id=TARIFF_ID,
        name='Tariff',
        is_active=True,
        is_daily=False,
        period_prices={str(PERIOD): 10000},
        device_limit=1,
        traffic_limit_gb=0,
        allowed_squads=['squad-1'],
    )


def _daily_tariff() -> SimpleNamespace:
    return SimpleNamespace(
        id=TARIFF_ID,
        name='Daily',
        is_active=True,
        is_daily=True,
        daily_price_kopeks=1000,
        period_prices={'1': 1000},
        device_limit=1,
        traffic_limit_gb=10,
        allowed_squads=['squad-1'],
    )


def _subscription() -> SimpleNamespace:
    return SimpleNamespace(
        id=SUB_ID,
        user_id=USER_ID,
        tariff_id=TARIFF_ID,
        device_limit=1,
        is_trial=False,
        status='active',
        end_date=datetime.now(UTC) + timedelta(days=10),
        traffic_limit_gb=0,
    )


def _pricing(total: int) -> SimpleNamespace:
    return SimpleNamespace(
        final_total=total,
        original_total=total,
        promo_offer_discount=0,
        promo_group_discount=0,
        breakdown={'offer_discount_pct': 0},
    )


def _button(markup, prefix: str) -> str:
    for row in markup.inline_keyboard:
        for button in row:
            data = button.callback_data or ''
            if data.startswith(prefix):
                return data
    raise AssertionError(f'no {prefix} button in {markup.inline_keyboard}')


def _rendered_callback(callback, prefix: str) -> SimpleNamespace:
    markup = callback.message.edit_text.await_args.kwargs['reply_markup']
    return _callback(_button(markup, prefix))


def _patch_common(monkeypatch, *, pricing_total: int):
    user = _user()
    tariff = _tariff()
    subscription = _subscription()
    extended = _subscription()
    extended.end_date = subscription.end_date + timedelta(days=PERIOD)
    debit = AsyncMock(return_value=True)
    extend = AsyncMock(return_value=extended)
    pricing = AsyncMock(return_value=_pricing(pricing_total))

    monkeypatch.setattr(type(tariff_mod.settings), 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(tariff_mod, 'get_tariff_by_id', AsyncMock(return_value=tariff))
    monkeypatch.setattr(tariff_mod, 'get_subscription_by_id_for_user', AsyncMock(return_value=subscription))
    monkeypatch.setattr(tariff_mod, 'get_subscription_by_user_id', AsyncMock(return_value=subscription))
    monkeypatch.setattr('app.database.crud.user.lock_user_for_pricing', AsyncMock(return_value=user))
    monkeypatch.setattr(
        'app.services.pricing_engine.pricing_engine.calculate_tariff_purchase_price',
        pricing,
    )
    monkeypatch.setattr(tariff_mod, 'subtract_user_balance', debit)
    monkeypatch.setattr(tariff_mod, 'extend_subscription', extend)
    monkeypatch.setattr(tariff_mod, 'create_transaction', AsyncMock(return_value=SimpleNamespace(id=1)))
    monkeypatch.setattr(tariff_mod, '_emit_purchase_transaction_side_effects', AsyncMock())
    monkeypatch.setattr(tariff_mod, '_shift_lava_next_charge_after_purchase', AsyncMock())
    monkeypatch.setattr(tariff_mod, 'SubscriptionService', _PanelStub)
    monkeypatch.setattr(tariff_mod, 'should_create_panel_account', AsyncMock(return_value=False))
    monkeypatch.setattr(tariff_mod, 'AdminNotificationService', _AdminNotifyStub)
    monkeypatch.setattr(
        'app.services.referral_purchase_service.register_first_purchase_after_purchase',
        AsyncMock(return_value=SimpleNamespace(status='none')),
    )
    monkeypatch.setattr(purchase_mod, 'show_subscription_info', AsyncMock())
    state = SimpleNamespace(
        get_data=AsyncMock(return_value={}),
        update_data=AsyncMock(),
        clear=AsyncMock(),
    )
    return {
        'user': user,
        'state': state,
        'debit': debit,
        'extend': extend,
        'pricing': pricing,
    }


async def _render_extend(monkeypatch, ctx, cart_service) -> SimpleNamespace:
    callback = _callback(f'tariff_extend:{SUB_ID}:{TARIFF_ID}:{PERIOD}')
    await tariff_mod.select_tariff_extend_period(callback, ctx['user'], AsyncMock(), ctx['state'])
    confirm = _rendered_callback(callback, 'tariff_ext_confirm:')
    # A real render must never fall back to the mutable field format.
    assert confirm.data.count(':') == 1
    return confirm


@pytest.mark.asyncio
async def test_extend_button_is_bound_to_exact_quote_and_claim(monkeypatch, cart_service):
    ctx = _patch_common(monkeypatch, pricing_total=10000)
    await cart_service.save_user_cart(
        USER_ID,
        {
            'checkout_id': TOKEN,
            'cart_mode': 'extend',
            'subscription_id': SUB_ID,
            'tariff_id': TARIFF_ID,
            'period_days': PERIOD,
            'total_price': 10000,
            'user_id': USER_ID,
        },
    )

    confirm = await _render_extend(monkeypatch, ctx, cart_service)
    quote_id = confirm.data.split(':')[1]
    stored = await invoice.load_manual_quote(USER_ID, quote_id)
    assert stored['bound_checkout_token'] == TOKEN
    assert stored['max_price_kopeks'] == 10000

    await tariff_mod.confirm_tariff_extend(confirm, ctx['user'], AsyncMock(), ctx['state'])

    ctx['debit'].assert_awaited_once()
    assert ctx['debit'].await_args.args[2] == 10000
    assert cart_service._redis_client.storage[f'checkout_claim:{USER_ID}:{TOKEN}'] == invoice.CLAIM_DONE
    # The claimed version is gone; no blanket cleanup of other versions.
    assert await cart_service.get_user_cart(USER_ID) is None


@pytest.mark.asyncio
async def test_old_button_after_provider_fulfilment_cannot_charge_again(monkeypatch, cart_service):
    """Finding 1: provider fulfilled and deleted the cart; old button is inert."""
    ctx = _patch_common(monkeypatch, pricing_total=10000)
    await cart_service.save_user_cart(
        USER_ID,
        {
            'checkout_id': TOKEN,
            'cart_mode': 'extend',
            'subscription_id': SUB_ID,
            'tariff_id': TARIFF_ID,
            'period_days': PERIOD,
            'total_price': 10000,
            'user_id': USER_ID,
        },
    )

    confirm = await _render_extend(monkeypatch, ctx, cart_service)
    quote_id = confirm.data.split(':')[1]

    # Provider webhook won the race: claim DONE and cart deleted.
    cart_service._redis_client.storage[f'checkout_claim:{USER_ID}:{TOKEN}'] = invoice.CLAIM_DONE
    await cart_service.delete_cart_version(USER_ID, TOKEN)
    assert await cart_service.get_user_cart(USER_ID) is None
    assert await invoice.load_manual_quote(USER_ID, quote_id) is not None

    await tariff_mod.confirm_tariff_extend(confirm, ctx['user'], AsyncMock(), ctx['state'])

    ctx['debit'].assert_not_awaited()
    assert 'уже обрабатывается' in confirm.answer.await_args.args[0]


@pytest.mark.asyncio
async def test_manual_purchase_never_deletes_a_different_newer_cart(monkeypatch, cart_service):
    """Finding 2: order A must leave a newer cart B untouched."""
    ctx = _patch_common(monkeypatch, pricing_total=10000)
    monkeypatch.setattr(tariff_mod, 'get_subscription_by_user_id', AsyncMock(return_value=None))
    callback = _callback(f'tariff_period:{TARIFF_ID}:{PERIOD}')
    await tariff_mod.select_tariff_period(callback, ctx['user'], AsyncMock(), ctx['state'])
    confirm = _rendered_callback(callback, 'tariff_confirm:')

    other_cart = {
        'checkout_id': OTHER_TOKEN,
        'cart_mode': 'tariff_purchase',
        'tariff_id': OTHER_TARIFF_ID,
        'period_days': PERIOD,
        'total_price': 5000,
        'user_id': USER_ID,
    }
    await cart_service.save_user_cart(USER_ID, other_cart)

    created = SimpleNamespace(id=SUB_ID, last_daily_charge_at=None, is_daily_paused=False)
    monkeypatch.setattr(tariff_mod, 'create_paid_subscription', AsyncMock(return_value=created))
    monkeypatch.setattr(tariff_mod, 'get_active_subscriptions_by_user_id', AsyncMock(return_value=[]))

    await tariff_mod.confirm_tariff_purchase(confirm, ctx['user'], AsyncMock(), ctx['state'])

    ctx['debit'].assert_awaited_once()
    survivor = await cart_service.get_user_cart(USER_ID)
    assert survivor is not None and survivor['checkout_id'] == OTHER_TOKEN


@pytest.mark.asyncio
async def test_price_growth_requires_the_new_button_and_old_edit_failure_is_safe(monkeypatch, cart_service):
    """Finding 3: old button can never authorize the raised price."""
    ctx = _patch_common(monkeypatch, pricing_total=10000)
    confirm = await _render_extend(monkeypatch, ctx, cart_service)
    old_quote = confirm.data.split(':')[1]

    ctx['pricing'].return_value = _pricing(24900)

    # First click: re-render, no debit, and the button changes.
    await tariff_mod.confirm_tariff_extend(confirm, ctx['user'], AsyncMock(), ctx['state'])
    ctx['debit'].assert_not_awaited()
    new_button = _rendered_callback(confirm, 'tariff_ext_confirm:')
    new_quote = new_button.data.split(':')[1]
    assert new_quote != old_quote
    assert (await invoice.load_manual_quote(USER_ID, new_quote))['max_price_kopeks'] == 24900
    # The old quote was not silently raised.
    assert (await invoice.load_manual_quote(USER_ID, old_quote))['max_price_kopeks'] == 10000

    # If the edit fails, the old button is still the only visible one and must
    # still refuse to charge the new price.
    failing = _callback(confirm.data)
    failing.message.edit_text.side_effect = RuntimeError('telegram edit failed')
    await tariff_mod.confirm_tariff_extend(failing, ctx['user'], AsyncMock(), ctx['state'])
    ctx['debit'].assert_not_awaited()

    # The newly rendered button is the only one allowed to charge 24900.
    await tariff_mod.confirm_tariff_extend(new_button, ctx['user'], AsyncMock(), ctx['state'])
    ctx['debit'].assert_awaited_once()
    assert ctx['debit'].await_args.args[2] == 24900


@pytest.mark.asyncio
async def test_replaced_bound_checkout_invalidates_the_old_button(monkeypatch, cart_service):
    """A bound quote cannot pay when another provider checkout replaced it."""
    ctx = _patch_common(monkeypatch, pricing_total=10000)
    await cart_service.save_user_cart(
        USER_ID,
        {
            'checkout_id': TOKEN,
            'cart_mode': 'extend',
            'subscription_id': SUB_ID,
            'tariff_id': TARIFF_ID,
            'period_days': PERIOD,
            'total_price': 10000,
            'user_id': USER_ID,
        },
    )
    confirm = await _render_extend(monkeypatch, ctx, cart_service)

    await cart_service.save_user_cart(
        USER_ID,
        {
            'checkout_id': OTHER_TOKEN,
            'cart_mode': 'extend',
            'subscription_id': SUB_ID,
            'tariff_id': TARIFF_ID,
            'period_days': PERIOD,
            'total_price': 10000,
            'user_id': USER_ID,
        },
    )

    await tariff_mod.confirm_tariff_extend(confirm, ctx['user'], AsyncMock(), ctx['state'])

    ctx['debit'].assert_not_awaited()
    assert 'устарело' in confirm.answer.await_args.args[0].lower()
    survivor = await cart_service.get_user_cart(USER_ID)
    assert survivor is not None and survivor['checkout_id'] == OTHER_TOKEN


@pytest.mark.asyncio
async def test_deleted_quote_and_legacy_button_never_debit(monkeypatch, cart_service):
    """A stale/unknown button (or old field-based format) is not a balance purchase."""
    ctx = _patch_common(monkeypatch, pricing_total=10000)
    confirm = await _render_extend(monkeypatch, ctx, cart_service)
    quote_id = confirm.data.split(':')[1]
    await invoice.delete_manual_quote(USER_ID, quote_id)

    await tariff_mod.confirm_tariff_extend(confirm, ctx['user'], AsyncMock(), ctx['state'])
    ctx['debit'].assert_not_awaited()
    assert 'устарело' in confirm.answer.await_args.args[0].lower()

    legacy = _callback(f'tariff_ext_confirm:{SUB_ID}:{TARIFF_ID}:{PERIOD}')
    await tariff_mod.confirm_tariff_extend(legacy, ctx['user'], AsyncMock(), ctx['state'])
    ctx['debit'].assert_not_awaited()


@pytest.mark.asyncio
async def test_fsm_price_cannot_change_what_the_button_authorized(monkeypatch, cart_service):
    """FSM is UI only; the quote max price is authoritative."""
    ctx = _patch_common(monkeypatch, pricing_total=10000)
    ctx['state'].get_data = AsyncMock(return_value={'final_price': 1})
    confirm = await _render_extend(monkeypatch, ctx, cart_service)

    await tariff_mod.confirm_tariff_extend(confirm, ctx['user'], AsyncMock(), ctx['state'])

    ctx['debit'].assert_awaited_once()
    assert ctx['debit'].await_args.args[2] == 10000


@pytest.mark.asyncio
async def test_subscription_appearing_after_render_invalidates_the_old_button(monkeypatch, cart_service):
    """The quote promised a new subscription; a later active one needs a new button."""
    ctx = _patch_common(monkeypatch, pricing_total=10000)
    monkeypatch.setattr(tariff_mod, 'get_subscription_by_user_id', AsyncMock(return_value=None))
    callback = _callback(f'tariff_period:{TARIFF_ID}:{PERIOD}')
    await tariff_mod.select_tariff_period(callback, ctx['user'], AsyncMock(), ctx['state'])
    confirm = _rendered_callback(callback, 'tariff_confirm:')

    monkeypatch.setattr(tariff_mod, 'get_subscription_by_user_id', AsyncMock(return_value=_subscription()))
    await tariff_mod.confirm_tariff_purchase(confirm, ctx['user'], AsyncMock(), ctx['state'])

    ctx['debit'].assert_not_awaited()
    assert 'устарело' in confirm.answer.await_args.args[0].lower()


@pytest.mark.asyncio
async def test_quote_read_error_or_unknown_quote_never_downgrades(monkeypatch, cart_service):
    """Redis failure and an unknown quote are both stale — never a plain debit."""
    ctx = _patch_common(monkeypatch, pricing_total=10000)
    confirm = await _render_extend(monkeypatch, ctx, cart_service)

    cart_service._redis_client.get = AsyncMock(side_effect=RuntimeError('redis down'))
    await tariff_mod.confirm_tariff_extend(confirm, ctx['user'], AsyncMock(), ctx['state'])
    ctx['debit'].assert_not_awaited()
    assert 'устарело' in confirm.answer.await_args.args[0].lower()

    # Unknown but well-formed quote id (expired/foreign) is equally inert.
    unknown = _callback('tariff_ext_confirm:0123456789abcdef')
    await tariff_mod.confirm_tariff_extend(unknown, ctx['user'], AsyncMock(), ctx['state'])
    ctx['debit'].assert_not_awaited()


@pytest.mark.asyncio
async def test_daily_cart_keeps_period_and_render_binds_original_checkout(monkeypatch, cart_service):
    """Daily cart and daily quote lookup must describe the same order."""
    ctx = _patch_common(monkeypatch, pricing_total=1000)
    daily = _daily_tariff()
    monkeypatch.setattr(tariff_mod, 'get_tariff_by_id', AsyncMock(return_value=daily))
    monkeypatch.setattr(tariff_mod, 'get_subscription_by_user_id', AsyncMock(return_value=_subscription()))

    # Insufficient balance: the handler saves the daily cart for a provider.
    ctx['user'].balance_kopeks = 0
    callback = _callback(f'tariff_select:{TARIFF_ID}')
    await tariff_mod.select_tariff(callback, ctx['user'], AsyncMock(), ctx['state'])
    cart = await cart_service.get_user_cart(USER_ID)
    assert cart is not None and cart['cart_mode'] == 'daily_tariff_purchase'
    assert cart['period_days'] == 1
    original_token = cart['checkout_id']

    # Re-entering the normal purchase screen must bind the existing daily
    # checkout at render time, not create an independent quote.
    ctx['user'].balance_kopeks = 50_000
    fresh = _callback(f'tariff_select:{TARIFF_ID}')
    await tariff_mod.select_tariff(fresh, ctx['user'], AsyncMock(), ctx['state'])
    confirm = _rendered_callback(fresh, 'daily_tariff_confirm:')
    quote = await invoice.load_manual_quote(USER_ID, confirm.data.split(':')[1])
    assert quote['bound_checkout_token'] == original_token


async def test_old_quote_without_binding_does_not_capture_later_same_param_cart(monkeypatch, cart_service):
    """Order A must not adopt cart B created later with identical parameters."""
    ctx = _patch_common(monkeypatch, pricing_total=10000)
    monkeypatch.setattr(tariff_mod, 'get_subscription_by_user_id', AsyncMock(return_value=None))
    callback = _callback(f'tariff_period:{TARIFF_ID}:{PERIOD}')
    await tariff_mod.select_tariff_period(callback, ctx['user'], AsyncMock(), ctx['state'])
    confirm = _rendered_callback(callback, 'tariff_confirm:')
    quote = await invoice.load_manual_quote(USER_ID, confirm.data.split(':')[1])
    assert quote['bound_checkout_token'] is None

    created = SimpleNamespace(id=SUB_ID, last_daily_charge_at=None, is_daily_paused=False)
    monkeypatch.setattr(tariff_mod, 'create_paid_subscription', AsyncMock(return_value=created))
    monkeypatch.setattr(tariff_mod, 'get_active_subscriptions_by_user_id', AsyncMock(return_value=[]))
    await cart_service.save_user_cart(
        USER_ID,
        {
            'checkout_id': TOKEN,
            'cart_mode': 'tariff_purchase',
            'tariff_id': TARIFF_ID,
            'period_days': PERIOD,
            'total_price': 10000,
            'user_id': USER_ID,
        },
    )

    await tariff_mod.confirm_tariff_purchase(confirm, ctx['user'], AsyncMock(), ctx['state'])

    # A plain balance purchase is still allowed; the newer cart survives.
    ctx['debit'].assert_awaited_once()
    survivor = await cart_service.get_user_cart(USER_ID)
    assert survivor is not None and survivor['checkout_id'] == TOKEN


async def test_quote_storage_failure_shows_navigation_not_a_dead_button(monkeypatch, cart_service):
    ctx = _patch_common(monkeypatch, pricing_total=10000)
    cart_service._redis_client.setex = AsyncMock(side_effect=RuntimeError('redis down'))
    callback = _callback(f'tariff_extend:{SUB_ID}:{TARIFF_ID}:{PERIOD}')

    await tariff_mod.select_tariff_extend_period(callback, ctx['user'], AsyncMock(), ctx['state'])

    text = callback.message.edit_text.await_args.args[0]
    assert 'Не удалось подготовить заказ' in text
    markup = callback.message.edit_text.await_args.kwargs['reply_markup']
    callbacks = [button.callback_data for row in markup.inline_keyboard for button in row]
    assert not any((data or '').startswith('tariff_ext_confirm:') for data in callbacks)


@pytest.mark.asyncio
async def test_confirmation_shows_exact_kopecks_instead_of_rounded_roubles(monkeypatch, cart_service):
    ctx = _patch_common(monkeypatch, pricing_total=19949)
    callback = _callback(f'tariff_extend:{SUB_ID}:{TARIFF_ID}:{PERIOD}')

    await tariff_mod.select_tariff_extend_period(callback, ctx['user'], AsyncMock(), ctx['state'])

    text = callback.message.edit_text.await_args.args[0]
    assert '199.49 ₽' in text


@pytest.mark.asyncio
async def test_daily_confirmation_uses_quote_and_reconfirms_growth(monkeypatch, cart_service):
    ctx = _patch_common(monkeypatch, pricing_total=1000)
    daily = _daily_tariff()
    monkeypatch.setattr(tariff_mod, 'get_tariff_by_id', AsyncMock(return_value=daily))
    monkeypatch.setattr(tariff_mod, 'get_subscription_by_user_id', AsyncMock(return_value=None))
    monkeypatch.setattr(
        tariff_mod,
        'create_paid_subscription',
        AsyncMock(return_value=SimpleNamespace(id=SUB_ID, last_daily_charge_at=None, is_daily_paused=False)),
    )

    callback = _callback(f'tariff_select:{TARIFF_ID}')
    await tariff_mod.select_tariff(callback, ctx['user'], AsyncMock(), ctx['state'])
    confirm = _rendered_callback(callback, 'daily_tariff_confirm:')

    # Growth: the old daily button cannot authorize the raised price, a new
    # button carrying a new quote is rendered instead.
    ctx['pricing'].return_value = _pricing(1500)
    await tariff_mod.confirm_daily_tariff_purchase(confirm, ctx['user'], AsyncMock(), ctx['state'])
    ctx['debit'].assert_not_awaited()
    new_confirm = _rendered_callback(confirm, 'daily_tariff_confirm:')
    assert new_confirm.data != confirm.data
    await tariff_mod.confirm_daily_tariff_purchase(new_confirm, ctx['user'], AsyncMock(), ctx['state'])
    ctx['debit'].assert_awaited_once()
    assert ctx['debit'].await_args.args[2] == 1500

    # A fresh normal daily purchase still works at the quoted price.
    ctx['debit'].reset_mock()
    ctx['pricing'].return_value = _pricing(1000)
    fresh = _callback(f'tariff_select:{TARIFF_ID}')
    await tariff_mod.select_tariff(fresh, ctx['user'], AsyncMock(), ctx['state'])
    fresh_confirm = _rendered_callback(fresh, 'daily_tariff_confirm:')
    await tariff_mod.confirm_daily_tariff_purchase(fresh_confirm, ctx['user'], AsyncMock(), ctx['state'])
    ctx['debit'].assert_awaited_once()
    assert ctx['debit'].await_args.args[2] == 1000


async def _render_daily_confirm(monkeypatch, ctx) -> SimpleNamespace:
    daily = _daily_tariff()
    monkeypatch.setattr(tariff_mod, 'get_tariff_by_id', AsyncMock(return_value=daily))
    callback = _callback(f'tariff_select:{TARIFF_ID}')
    await tariff_mod.select_tariff(callback, ctx['user'], AsyncMock(), ctx['state'])
    return _rendered_callback(callback, 'daily_tariff_confirm:')


@pytest.mark.asyncio
async def test_daily_lookup_failure_after_debit_refunds_and_releases_claim(monkeypatch, cart_service):
    """The subscription lookup sits inside the compensation window."""
    ctx = _patch_common(monkeypatch, pricing_total=1000)
    confirm = await _render_daily_confirm(monkeypatch, ctx)

    monkeypatch.setattr(
        tariff_mod,
        'get_subscription_by_user_id',
        AsyncMock(side_effect=RuntimeError('subscription lookup failed after debit')),
    )
    refund = AsyncMock(return_value=True)
    monkeypatch.setattr('app.database.crud.user.add_user_balance', refund)
    release = AsyncMock()
    monkeypatch.setattr(tariff_mod, 'release_manual_checkout', release)
    db = AsyncMock()

    await tariff_mod.confirm_daily_tariff_purchase(confirm, ctx['user'], db, ctx['state'])

    ctx['debit'].assert_awaited_once()
    refund.assert_awaited_once()
    release.assert_awaited_once()
    # Refund succeeded, so the order may be retried; it was not quarantined.
    assert 'Средства пока не удалось вернуть' not in confirm.message.edit_text.await_args.args[0]


@pytest.mark.asyncio
async def test_daily_refresh_failure_after_commit_does_not_refund(monkeypatch, cart_service):
    """A post-commit refresh error must never refund an already delivered day."""
    ctx = _patch_common(monkeypatch, pricing_total=1000)
    confirm = await _render_daily_confirm(monkeypatch, ctx)

    monkeypatch.setattr(tariff_mod, 'get_subscription_by_user_id', AsyncMock(return_value=None))
    created = SimpleNamespace(
        id=SUB_ID,
        user_id=USER_ID,
        last_daily_charge_at=None,
        is_daily_paused=False,
        end_date=datetime.now(UTC) + timedelta(days=1),
    )
    create = AsyncMock(return_value=created)
    monkeypatch.setattr(tariff_mod, 'create_paid_subscription', create)
    refund = AsyncMock(return_value=True)
    monkeypatch.setattr('app.database.crud.user.add_user_balance', refund)
    finish = AsyncMock()
    monkeypatch.setattr(tariff_mod, 'finish_manual_checkout', finish)
    db = AsyncMock()
    db.refresh = AsyncMock(side_effect=RuntimeError('refresh failed after commit'))

    await tariff_mod.confirm_daily_tariff_purchase(confirm, ctx['user'], db, ctx['state'])

    ctx['debit'].assert_awaited_once()
    create.assert_awaited_once()
    # The row is created without its own commit; the handler owns the single commit.
    assert create.await_args.kwargs['commit'] is False
    refund.assert_not_awaited()
    finish.assert_awaited_once()


@pytest.mark.asyncio
async def test_daily_failed_refund_keeps_claim_and_reports_unknown_result(monkeypatch, cart_service):
    """add_user_balance=False is not a refund: keep the order claimed, say so."""
    ctx = _patch_common(monkeypatch, pricing_total=1000)
    confirm = await _render_daily_confirm(monkeypatch, ctx)

    monkeypatch.setattr(
        tariff_mod,
        'get_subscription_by_user_id',
        AsyncMock(side_effect=RuntimeError('subscription lookup failed after debit')),
    )
    refund = AsyncMock(return_value=False)
    monkeypatch.setattr('app.database.crud.user.add_user_balance', refund)
    release = AsyncMock()
    finish = AsyncMock()
    monkeypatch.setattr(tariff_mod, 'release_manual_checkout', release)
    monkeypatch.setattr(tariff_mod, 'finish_manual_checkout', finish)
    persisted = AsyncMock()
    monkeypatch.setattr(tariff_mod, '_persist_failed_refund', persisted)
    db = AsyncMock()

    await tariff_mod.confirm_daily_tariff_purchase(confirm, ctx['user'], db, ctx['state'])

    refund.assert_awaited_once()
    persisted.assert_awaited_once()
    # add_user_balance=False leaves the session dirty; no refund commit follows.
    db.commit.assert_not_awaited()
    release.assert_not_awaited()
    finish.assert_not_awaited()
    text = confirm.message.edit_text.await_args.args[0]
    assert 'Средства пока не удалось вернуть' in text
    assert 'Не оплачивайте заказ повторно' in text


class _ExpiringUser:
    """Proxy whose id raises after the ORM instance is expired by a failed commit."""

    def __init__(self, user):
        self._user = user
        self.expired = False

    def __getattr__(self, name):
        if name == 'id' and self.expired:
            raise RuntimeError('ORM instance is expired')
        return getattr(self._user, name)


@pytest.mark.asyncio
async def test_daily_failed_commit_does_not_read_expired_user_in_error_path(monkeypatch, cart_service):
    """user_id is captured before the debit; a failed commit expires the ORM object."""
    ctx = _patch_common(monkeypatch, pricing_total=1000)
    confirm = await _render_daily_confirm(monkeypatch, ctx)

    user = _ExpiringUser(ctx['user'])
    monkeypatch.setattr('app.database.crud.user.lock_user_for_pricing', AsyncMock(return_value=user))
    monkeypatch.setattr(tariff_mod, 'get_subscription_by_user_id', AsyncMock(return_value=None))
    monkeypatch.setattr(
        tariff_mod,
        'create_paid_subscription',
        AsyncMock(return_value=SimpleNamespace(id=SUB_ID, user_id=USER_ID, is_daily_paused=False)),
    )
    refund = AsyncMock(return_value=True)
    monkeypatch.setattr('app.database.crud.user.add_user_balance', refund)
    release = AsyncMock()
    monkeypatch.setattr(tariff_mod, 'release_manual_checkout', release)
    db = AsyncMock()
    db.get = AsyncMock(return_value=SimpleNamespace(id=USER_ID))

    commit_calls = {'count': 0}

    def fail_first_commit_and_expire():
        commit_calls['count'] += 1
        if commit_calls['count'] == 1:
            user.expired = True
            raise RuntimeError('commit failed after flush')

    db.commit = AsyncMock(side_effect=fail_first_commit_and_expire)

    await tariff_mod.confirm_daily_tariff_purchase(confirm, user, db, ctx['state'])

    # The stale ORM attribute is never touched: compensation still runs.
    refund.assert_awaited_once()
    release.assert_awaited_once()


@pytest.mark.asyncio
async def test_daily_refund_releases_db_lock_before_failed_refund_record(monkeypatch, cart_service):
    """FAILED_REFUND uses another session, so the main lock is released first."""
    ctx = _patch_common(monkeypatch, pricing_total=1000)
    confirm = await _render_daily_confirm(monkeypatch, ctx)

    monkeypatch.setattr(
        tariff_mod,
        'get_subscription_by_user_id',
        AsyncMock(side_effect=RuntimeError('lookup failed after debit')),
    )
    events: list[str] = []
    db = AsyncMock()

    async def rollback():
        events.append('rollback')

    async def refund_attempt(*args, **kwargs):
        events.append('refund_attempt')
        return False

    async def persist_failed_refund(**kwargs):
        events.append('persist')

    db.rollback = AsyncMock(side_effect=rollback)
    monkeypatch.setattr('app.database.crud.user.add_user_balance', AsyncMock(side_effect=refund_attempt))
    monkeypatch.setattr(tariff_mod, '_persist_failed_refund', AsyncMock(side_effect=persist_failed_refund))

    await tariff_mod.confirm_daily_tariff_purchase(confirm, ctx['user'], db, ctx['state'])

    attempt_idx = events.index('refund_attempt')
    persist_idx = events.index('persist')
    assert any(event == 'rollback' for event in events[attempt_idx:persist_idx])


@pytest.mark.asyncio
async def test_daily_refund_exception_releases_db_lock_before_failed_refund_record(monkeypatch, cart_service):
    """An exception during the refund also rolls back before writing FAILED_REFUND."""
    ctx = _patch_common(monkeypatch, pricing_total=1000)
    confirm = await _render_daily_confirm(monkeypatch, ctx)

    monkeypatch.setattr(
        tariff_mod,
        'get_subscription_by_user_id',
        AsyncMock(side_effect=RuntimeError('lookup failed after debit')),
    )
    events: list[str] = []
    db = AsyncMock()

    async def rollback():
        events.append('rollback')

    async def refund_attempt(*args, **kwargs):
        events.append('refund_attempt')
        raise RuntimeError('refund commit failed')

    async def persist_failed_refund(**kwargs):
        events.append('persist')

    db.rollback = AsyncMock(side_effect=rollback)
    monkeypatch.setattr('app.database.crud.user.add_user_balance', AsyncMock(side_effect=refund_attempt))
    monkeypatch.setattr(tariff_mod, '_persist_failed_refund', AsyncMock(side_effect=persist_failed_refund))

    await tariff_mod.confirm_daily_tariff_purchase(confirm, ctx['user'], db, ctx['state'])

    attempt_idx = events.index('refund_attempt')
    persist_idx = events.index('persist')
    assert any(event == 'rollback' for event in events[attempt_idx:persist_idx])


async def _seed_later_cart(cart_service, *, cart_mode: str, subscription_id: int | None = None) -> str:
    await cart_service.save_user_cart(
        USER_ID,
        {
            'checkout_id': OTHER_TOKEN,
            'cart_mode': cart_mode,
            'tariff_id': TARIFF_ID,
            'subscription_id': subscription_id,
            'period_days': 1 if cart_mode == 'daily_tariff_purchase' else PERIOD,
            'total_price': 10000,
            'user_id': USER_ID,
        },
    )
    return OTHER_TOKEN


@pytest.mark.asyncio
async def test_purchase_render_does_not_bind_a_cart_created_after_the_screen(monkeypatch, cart_service):
    """A new quote made from an old button must keep the old (empty) binding."""
    ctx = _patch_common(monkeypatch, pricing_total=10000)
    monkeypatch.setattr(tariff_mod, 'get_subscription_by_user_id', AsyncMock(return_value=None))
    monkeypatch.setattr(tariff_mod, 'get_active_subscriptions_by_user_id', AsyncMock(return_value=[]))
    monkeypatch.setattr(
        tariff_mod,
        'create_paid_subscription',
        AsyncMock(return_value=SimpleNamespace(id=SUB_ID, last_daily_charge_at=None, is_daily_paused=False)),
    )
    callback = _callback(f'tariff_period:{TARIFF_ID}:{PERIOD}')
    await tariff_mod.select_tariff_period(callback, ctx['user'], AsyncMock(), ctx['state'])
    confirm = _rendered_callback(callback, 'tariff_confirm:')
    old_quote = await invoice.load_manual_quote(USER_ID, confirm.data.split(':')[1])
    assert old_quote['bound_checkout_token'] is None

    await _seed_later_cart(cart_service, cart_mode='tariff_purchase')

    # Price growth forces a new button/quote.  The re-render happens during the
    # old click and must not discover the cart created after the screen.
    ctx['pricing'].return_value = _pricing(15000)
    await tariff_mod.confirm_tariff_purchase(confirm, ctx['user'], AsyncMock(), ctx['state'])
    ctx['debit'].assert_not_awaited()
    new_confirm = _rendered_callback(confirm, 'tariff_confirm:')
    new_quote = await invoice.load_manual_quote(USER_ID, new_confirm.data.split(':')[1])
    assert new_quote['bound_checkout_token'] is None

    await tariff_mod.confirm_tariff_purchase(new_confirm, ctx['user'], AsyncMock(), ctx['state'])
    ctx['debit'].assert_awaited_once()
    survivor = await cart_service.get_user_cart(USER_ID)
    assert survivor is not None and survivor['checkout_id'] == OTHER_TOKEN


@pytest.mark.asyncio
async def test_extend_render_does_not_bind_a_cart_created_after_the_screen(monkeypatch, cart_service):
    ctx = _patch_common(monkeypatch, pricing_total=10000)
    callback = _callback(f'tariff_extend:{SUB_ID}:{TARIFF_ID}:{PERIOD}')
    await tariff_mod.select_tariff_extend_period(callback, ctx['user'], AsyncMock(), ctx['state'])
    confirm = _rendered_callback(callback, 'tariff_ext_confirm:')
    old_quote = await invoice.load_manual_quote(USER_ID, confirm.data.split(':')[1])
    assert old_quote['bound_checkout_token'] is None

    await _seed_later_cart(cart_service, cart_mode='extend', subscription_id=SUB_ID)

    ctx['pricing'].return_value = _pricing(15000)
    await tariff_mod.confirm_tariff_extend(confirm, ctx['user'], AsyncMock(), ctx['state'])
    ctx['debit'].assert_not_awaited()
    new_confirm = _rendered_callback(confirm, 'tariff_ext_confirm:')
    new_quote = await invoice.load_manual_quote(USER_ID, new_confirm.data.split(':')[1])
    assert new_quote['bound_checkout_token'] is None

    await tariff_mod.confirm_tariff_extend(new_confirm, ctx['user'], AsyncMock(), ctx['state'])
    ctx['debit'].assert_awaited_once()
    survivor = await cart_service.get_user_cart(USER_ID)
    assert survivor is not None and survivor['checkout_id'] == OTHER_TOKEN


@pytest.mark.asyncio
async def test_daily_render_does_not_bind_a_cart_created_after_the_screen(monkeypatch, cart_service):
    ctx = _patch_common(monkeypatch, pricing_total=1000)
    daily = _daily_tariff()
    monkeypatch.setattr(tariff_mod, 'get_tariff_by_id', AsyncMock(return_value=daily))
    monkeypatch.setattr(tariff_mod, 'get_subscription_by_user_id', AsyncMock(return_value=None))
    monkeypatch.setattr(
        tariff_mod,
        'create_paid_subscription',
        AsyncMock(return_value=SimpleNamespace(id=SUB_ID, last_daily_charge_at=None, is_daily_paused=False)),
    )
    callback = _callback(f'tariff_select:{TARIFF_ID}')
    await tariff_mod.select_tariff(callback, ctx['user'], AsyncMock(), ctx['state'])
    confirm = _rendered_callback(callback, 'daily_tariff_confirm:')
    old_quote = await invoice.load_manual_quote(USER_ID, confirm.data.split(':')[1])
    assert old_quote['bound_checkout_token'] is None

    await _seed_later_cart(cart_service, cart_mode='daily_tariff_purchase')

    ctx['pricing'].return_value = _pricing(1500)
    await tariff_mod.confirm_daily_tariff_purchase(confirm, ctx['user'], AsyncMock(), ctx['state'])
    ctx['debit'].assert_not_awaited()
    new_confirm = _rendered_callback(confirm, 'daily_tariff_confirm:')
    new_quote = await invoice.load_manual_quote(USER_ID, new_confirm.data.split(':')[1])
    assert new_quote['bound_checkout_token'] is None

    await tariff_mod.confirm_daily_tariff_purchase(new_confirm, ctx['user'], AsyncMock(), ctx['state'])
    ctx['debit'].assert_awaited_once()
    survivor = await cart_service.get_user_cart(USER_ID)
    assert survivor is not None and survivor['checkout_id'] == OTHER_TOKEN


@pytest.mark.asyncio
async def test_purchase_quote_storage_failure_shows_navigation_not_a_dead_button(monkeypatch, cart_service):
    ctx = _patch_common(monkeypatch, pricing_total=10000)
    monkeypatch.setattr(tariff_mod, 'save_manual_quote', AsyncMock(return_value=None))
    callback = _callback(f'tariff_period:{TARIFF_ID}:{PERIOD}')

    await tariff_mod.select_tariff_period(callback, ctx['user'], AsyncMock(), ctx['state'])

    text = callback.message.edit_text.await_args.args[0]
    assert 'Не удалось подготовить заказ' in text
    markup = callback.message.edit_text.await_args.kwargs['reply_markup']
    callbacks = [button.callback_data for row in markup.inline_keyboard for button in row]
    assert not any((data or '').startswith('tariff_confirm:') for data in callbacks)


@pytest.mark.asyncio
async def test_daily_quote_storage_failure_shows_navigation_not_a_dead_button(monkeypatch, cart_service):
    ctx = _patch_common(monkeypatch, pricing_total=1000)
    daily = _daily_tariff()
    monkeypatch.setattr(tariff_mod, 'get_tariff_by_id', AsyncMock(return_value=daily))
    monkeypatch.setattr(tariff_mod, 'get_subscription_by_user_id', AsyncMock(return_value=None))
    monkeypatch.setattr(tariff_mod, 'save_manual_quote', AsyncMock(return_value=None))
    callback = _callback(f'tariff_select:{TARIFF_ID}')

    await tariff_mod.select_tariff(callback, ctx['user'], AsyncMock(), ctx['state'])

    text = callback.message.edit_text.await_args.args[0]
    assert 'Не удалось подготовить заказ' in text
    markup = callback.message.edit_text.await_args.kwargs['reply_markup']
    callbacks = [button.callback_data for row in markup.inline_keyboard for button in row]
    assert not any((data or '').startswith('daily_tariff_confirm:') for data in callbacks)


@pytest.mark.asyncio
async def test_tariff_purchase_confirmation_shows_exact_kopecks(monkeypatch, cart_service):
    ctx = _patch_common(monkeypatch, pricing_total=19949)
    monkeypatch.setattr(tariff_mod, 'get_subscription_by_user_id', AsyncMock(return_value=None))
    callback = _callback(f'tariff_period:{TARIFF_ID}:{PERIOD}')

    await tariff_mod.select_tariff_period(callback, ctx['user'], AsyncMock(), ctx['state'])

    text = callback.message.edit_text.await_args.args[0]
    assert '199.49 ₽' in text
