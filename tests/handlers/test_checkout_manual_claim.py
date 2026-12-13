"""Manual renewal from balance consumes an already-bound checkout once.

A provider invoice for the same cart may be paid after the user renews from
balance.  The manual path must claim the checkout, so the late payment only
credits the balance instead of extending the subscription twice.
"""

from __future__ import annotations

import fnmatch
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage

from app.config import settings
from app.handlers.subscription import purchase as purchase_mod
from app.services import subscription_invoice as invoice
from app.services.user_cart_service import UserCartService


TOKEN = 'abcdef1234567890'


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


def _callback():
    return SimpleNamespace(
        data='extend_period_30',
        message=SimpleNamespace(edit_text=AsyncMock()),
        answer=AsyncMock(),
    )


def _user():
    return SimpleNamespace(
        id=7,
        telegram_id=777,
        language='ru',
        balance_kopeks=50_000,
        subscription=SimpleNamespace(id=11, device_limit=2, traffic_limit_gb=100, connected_squads=[]),
    )


def _pricing():
    return SimpleNamespace(
        final_total=10_000,
        promo_offer_discount=0,
        breakdown={},
        base_price=10_000,
        servers_price=0,
        traffic_price=0,
        devices_price=0,
        promo_group_discount=0,
        offer_discount=0,
    )


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    monkeypatch.setattr(type(settings), 'is_tariffs_mode', lambda self: False)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(type(settings), 'is_traffic_fixed', lambda self: False)
    monkeypatch.setattr(type(settings), 'get_available_renewal_periods', lambda self: [30])
    monkeypatch.setattr(purchase_mod, 'calculate_months_from_days', lambda days: 1)
    monkeypatch.setattr(
        purchase_mod.pricing_engine,
        'calculate_renewal_price',
        AsyncMock(return_value=_pricing()),
    )


async def test_manual_extend_claims_bound_checkout_and_finishes_it(monkeypatch):
    events: list[str] = []
    user = _user()
    monkeypatch.setattr(
        'app.database.crud.user.lock_user_for_pricing',
        AsyncMock(return_value=user),
    )

    async def fake_begin(user_id, token):
        events.append(f'begin:{token}')
        return token, False

    async def fake_finish(user_id, token):
        events.append(f'finish:{token}')

    monkeypatch.setattr(purchase_mod, 'begin_manual_checkout', fake_begin)
    monkeypatch.setattr(purchase_mod, 'resolve_manual_checkout_token', AsyncMock(return_value=TOKEN))
    monkeypatch.setattr(purchase_mod, 'finish_manual_checkout', fake_finish)
    monkeypatch.setattr(purchase_mod, 'release_manual_checkout', AsyncMock())

    class _RenewalService:
        async def finalize(self, *args, **kwargs):
            events.append('debit')
            return SimpleNamespace(
                subscription=SimpleNamespace(
                    end_date=datetime.now(UTC) + timedelta(days=30),
                    traffic_limit_gb=100,
                )
            )

    monkeypatch.setattr(
        'app.services.subscription_renewal_service.SubscriptionRenewalService',
        _RenewalService,
    )
    callback = _callback()
    db = AsyncMock()

    await purchase_mod.confirm_extend_subscription(callback, user, db)

    assert events == [f'begin:{TOKEN}', 'debit', f'finish:{TOKEN}']
    callback.message.edit_text.assert_awaited()


async def test_manual_extend_stops_when_provider_already_owns_the_checkout(monkeypatch):
    user = _user()
    monkeypatch.setattr(
        'app.database.crud.user.lock_user_for_pricing',
        AsyncMock(return_value=user),
    )
    monkeypatch.setattr(
        purchase_mod,
        'begin_manual_checkout',
        AsyncMock(return_value=(TOKEN, True)),
    )
    monkeypatch.setattr(purchase_mod, 'resolve_manual_checkout_token', AsyncMock(return_value=TOKEN))
    finalize = AsyncMock()
    monkeypatch.setattr(
        'app.services.subscription_renewal_service.SubscriptionRenewalService',
        lambda: SimpleNamespace(finalize=finalize),
    )
    callback = _callback()

    await purchase_mod.confirm_extend_subscription(callback, user, AsyncMock())

    finalize.assert_not_awaited()
    callback.message.edit_text.assert_not_awaited()
    assert 'уже обрабатывается' in callback.answer.await_args.args[0]


async def test_manual_extend_keeps_claim_when_finalize_raises_unexpectedly(monkeypatch):
    """A committed debit may be hiding behind any exception: do not release."""
    user = _user()
    monkeypatch.setattr(
        'app.database.crud.user.lock_user_for_pricing',
        AsyncMock(return_value=user),
    )
    monkeypatch.setattr(purchase_mod, 'resolve_manual_checkout_token', AsyncMock(return_value=TOKEN))
    monkeypatch.setattr(purchase_mod, 'begin_manual_checkout', AsyncMock(return_value=(TOKEN, False)))
    release = AsyncMock()
    finish = AsyncMock()
    monkeypatch.setattr(purchase_mod, 'release_manual_checkout', release)
    monkeypatch.setattr(purchase_mod, 'finish_manual_checkout', finish)

    class _ExplodingService:
        async def finalize(self, *args, **kwargs):
            raise RuntimeError('db connection lost after commit')

    monkeypatch.setattr(
        'app.services.subscription_renewal_service.SubscriptionRenewalService',
        _ExplodingService,
    )

    callback = _callback()
    await purchase_mod.confirm_extend_subscription(callback, user, AsyncMock())

    release.assert_not_awaited()
    finish.assert_not_awaited()
    callback.message.edit_text.assert_awaited()
    assert 'не оплачивайте заказ повторно' in callback.message.edit_text.await_args.args[0]


async def test_manual_extend_keeps_claim_when_charge_was_not_refunded(monkeypatch):
    """charged=True means the refund failed, so a late payment must stay blocked."""
    from app.services.subscription_renewal_service import SubscriptionRenewalChargeError

    user = _user()
    monkeypatch.setattr(
        'app.database.crud.user.lock_user_for_pricing',
        AsyncMock(return_value=user),
    )
    monkeypatch.setattr(purchase_mod, 'resolve_manual_checkout_token', AsyncMock(return_value=TOKEN))
    monkeypatch.setattr(purchase_mod, 'begin_manual_checkout', AsyncMock(return_value=(TOKEN, False)))
    release = AsyncMock()
    finish = AsyncMock()
    monkeypatch.setattr(purchase_mod, 'release_manual_checkout', release)
    monkeypatch.setattr(purchase_mod, 'finish_manual_checkout', finish)

    class _ChargedService:
        async def finalize(self, *args, **kwargs):
            raise SubscriptionRenewalChargeError('post-charge failure', charged=True)

    monkeypatch.setattr(
        'app.services.subscription_renewal_service.SubscriptionRenewalService',
        _ChargedService,
    )

    callback = _callback()
    await purchase_mod.confirm_extend_subscription(callback, user, AsyncMock())

    release.assert_not_awaited()
    finish.assert_not_awaited()
    assert 'Ошибка списания средств' in callback.answer.await_args.args[0]


async def test_manual_extend_releases_claim_when_charge_was_refunded(monkeypatch):
    """charged=False means the balance is intact, so the order can be retried."""
    from app.services.subscription_renewal_service import SubscriptionRenewalChargeError

    user = _user()
    monkeypatch.setattr(
        'app.database.crud.user.lock_user_for_pricing',
        AsyncMock(return_value=user),
    )
    monkeypatch.setattr(purchase_mod, 'resolve_manual_checkout_token', AsyncMock(return_value=TOKEN))
    monkeypatch.setattr(purchase_mod, 'begin_manual_checkout', AsyncMock(return_value=(TOKEN, False)))
    release = AsyncMock()
    monkeypatch.setattr(purchase_mod, 'release_manual_checkout', release)
    monkeypatch.setattr(purchase_mod, 'finish_manual_checkout', AsyncMock())

    class _RefundedService:
        async def finalize(self, *args, **kwargs):
            raise SubscriptionRenewalChargeError('post-charge failure', charged=False)

    monkeypatch.setattr(
        'app.services.subscription_renewal_service.SubscriptionRenewalService',
        _RefundedService,
    )

    callback = _callback()
    await purchase_mod.confirm_extend_subscription(callback, user, AsyncMock())

    release.assert_awaited_once_with(user.id, TOKEN)


async def test_cleared_fsm_does_not_turn_fulfilled_extend_into_plain_renewal(monkeypatch, cart_service):
    """Provider already fulfilled and deleted the cart; the old screen is inert.

    The FSM is empty (cleared after navigation), so the only link to the order is
    the durable render-time offer.  It must resolve the done claim and block the
    charge instead of falling back to a plain balance renewal.
    """
    user = _user()
    monkeypatch.setattr(
        'app.database.crud.user.lock_user_for_pricing',
        AsyncMock(return_value=user),
    )
    cart = {
        'cart_mode': 'extend',
        'subscription_id': user.subscription.id,
        'period_days': 30,
        'total_price': 10_000,
        'user_id': user.id,
    }
    token = await invoice.save_checkout(user.id, cart)
    assert token
    cart_service._redis_client.storage[f'checkout_claim:{user.id}:{token}'] = invoice.CLAIM_DONE
    await cart_service.delete_cart_version(user.id, token)
    assert await cart_service.get_user_cart(user.id) is None

    finalize = AsyncMock()
    monkeypatch.setattr(
        'app.services.subscription_renewal_service.SubscriptionRenewalService',
        lambda: SimpleNamespace(finalize=finalize),
    )

    callback = _callback()
    await purchase_mod.confirm_extend_subscription(callback, user, AsyncMock())

    finalize.assert_not_awaited()
    assert 'уже обрабатывается' in callback.answer.await_args.args[0]


async def test_cleared_fsm_simple_renewal_after_provider_is_blocked(monkeypatch, cart_service):
    """The simplified renewal path has the same one-shot rule as classic."""
    user = _user()
    monkeypatch.setattr(
        'app.database.crud.user.lock_user_for_pricing',
        AsyncMock(return_value=user),
    )
    monkeypatch.setattr(
        purchase_mod,
        '_calculate_simple_subscription_price',
        AsyncMock(return_value=(10_000, {})),
    )
    debit = AsyncMock(return_value=True)
    monkeypatch.setattr('app.database.crud.user.subtract_user_balance', debit)

    cart = {
        'cart_mode': 'extend',
        'subscription_id': user.subscription.id,
        'period_days': 30,
        'total_price': 10_000,
        'user_id': user.id,
    }
    token = await invoice.save_checkout(user.id, cart)
    assert token
    cart_service._redis_client.storage[f'checkout_claim:{user.id}:{token}'] = invoice.CLAIM_DONE
    await cart_service.delete_cart_version(user.id, token)

    callback = _callback()
    await purchase_mod._extend_existing_subscription(
        callback=callback,
        db_user=user,
        db=AsyncMock(),
        current_subscription=user.subscription,
        period_days=30,
        device_limit=2,
        traffic_limit_gb=100,
        squad_uuid='squad-1',
        state=None,
    )

    debit.assert_not_awaited()
    assert 'уже обрабатывается' in callback.answer.await_args.args[0]


async def test_shortage_replay_is_scoped_to_the_original_message(monkeypatch, cart_service):
    user = _user()
    user.balance_kopeks = 0
    monkeypatch.setattr('app.database.crud.user.lock_user_for_pricing', AsyncMock(return_value=user))
    monkeypatch.setattr('app.handlers.balance.main._get_method_limits_map', AsyncMock(return_value={}))
    callback = _callback()
    callback.message.message_id = 101
    state = AsyncMock()
    state.get_data.return_value = {}
    await purchase_mod.confirm_extend_subscription(callback, user, AsyncMock(), state)
    cart = await cart_service.get_user_cart(user.id)
    token = cart['checkout_id']
    assert state.update_data.await_args_list[0].kwargs['checkout_id'] == token
    await invoice.finish_manual_checkout(user.id, token)
    user.balance_kopeks = 50_000
    finalize = AsyncMock(side_effect=RuntimeError('stop at debit boundary'))
    monkeypatch.setattr(
        'app.services.subscription_renewal_service.SubscriptionRenewalService',
        lambda: SimpleNamespace(finalize=finalize),
    )
    await purchase_mod.confirm_extend_subscription(callback, user, AsyncMock())
    finalize.assert_not_awaited()
    fresh = _callback()
    fresh.message.message_id = 102
    await purchase_mod.confirm_extend_subscription(fresh, user, AsyncMock())
    finalize.assert_awaited_once()


async def test_old_renewal_button_does_not_capture_a_newer_same_param_cart(monkeypatch, cart_service):
    """A plain renewal click must not adopt a cart created after its screen.

    The screen had no binding of its own.  A newer cart (same subscription and
    period) belongs to a newer order and must survive this older click; the
    renewal itself is still an ordinary balance renewal.
    """
    user = _user()
    monkeypatch.setattr(
        'app.database.crud.user.lock_user_for_pricing',
        AsyncMock(return_value=user),
    )
    await cart_service.save_user_cart(
        user.id,
        {
            'checkout_id': 'bbbbbbbbbbbbbbbb',
            'cart_mode': 'extend',
            'subscription_id': user.subscription.id,
            'period_days': 30,
            'total_price': 10_000,
            'user_id': user.id,
        },
    )

    finalize = AsyncMock(
        return_value=SimpleNamespace(
            subscription=SimpleNamespace(
                end_date=datetime.now(UTC) + timedelta(days=30),
                traffic_limit_gb=100,
            )
        )
    )
    monkeypatch.setattr(
        'app.services.subscription_renewal_service.SubscriptionRenewalService',
        lambda: SimpleNamespace(finalize=finalize),
    )
    callback = _callback()
    callback.message.message_id = 101

    await purchase_mod.confirm_extend_subscription(callback, user, AsyncMock(), state=None)

    finalize.assert_awaited_once()
    survivor = await cart_service.get_user_cart(user.id)
    assert survivor is not None
    assert survivor['checkout_id'] == 'bbbbbbbbbbbbbbbb'


async def test_old_screen_does_not_claim_the_token_stored_for_another_message(monkeypatch, cart_service):
    """Real FSM B must not lend its token to an older screen A with same order.

    A stale button rendered in message A has no durable offer of its own.  Even
    when the live FSM describes checkout B for the same subscription and period,
    confirming A is a plain renewal: B's claim stays free and its cart survives.
    """
    user = _user()
    monkeypatch.setattr(
        'app.database.crud.user.lock_user_for_pricing',
        AsyncMock(return_value=user),
    )

    cart_b = {
        'cart_mode': 'extend',
        'subscription_id': user.subscription.id,
        'period_days': 30,
        'total_price': 10_000,
        'user_id': user.id,
    }
    token_b = await invoice.save_checkout(user.id, cart_b, message_id=202)
    assert token_b

    # A genuine FSMContext holding the state written when screen B was rendered.
    state = FSMContext(
        storage=MemoryStorage(),
        key=StorageKey(bot_id=1, chat_id=user.telegram_id, user_id=user.id),
    )
    await state.set_data(
        {
            'checkout_id': token_b,
            'checkout_binding': invoice.checkout_screen_binding(cart_b, 202),
        }
    )

    finalize = AsyncMock(
        return_value=SimpleNamespace(
            subscription=SimpleNamespace(
                end_date=datetime.now(UTC) + timedelta(days=30),
                traffic_limit_gb=100,
            )
        )
    )
    monkeypatch.setattr(
        'app.services.subscription_renewal_service.SubscriptionRenewalService',
        lambda: SimpleNamespace(finalize=finalize),
    )
    callback = _callback()
    callback.message.message_id = 101

    await purchase_mod.confirm_extend_subscription(callback, user, AsyncMock(), state)

    finalize.assert_awaited_once()
    # B was not claimed and was not deleted by A's manual confirmation.
    assert cart_service._redis_client.storage.get(f'checkout_claim:{user.id}:{token_b}') is None
    survivor = await cart_service.get_user_cart(user.id)
    assert survivor is not None
    assert survivor['checkout_id'] == token_b
