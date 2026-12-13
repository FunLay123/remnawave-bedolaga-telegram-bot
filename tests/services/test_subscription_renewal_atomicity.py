"""Renewal finalize must never hide a committed debit behind a claim release."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import subscription_renewal_service as renewal_mod
from app.services.subscription_renewal_service import SubscriptionRenewalChargeError, SubscriptionRenewalService


USER_ID = 77
SUB_ID = 88
PRICE = 19900


def _user() -> SimpleNamespace:
    return SimpleNamespace(
        id=USER_ID,
        balance_kopeks=50_000,
        promo_offer_discount_percent=0,
        promo_offer_discount_source=None,
        promo_offer_discount_expires_at=None,
    )


def _subscription() -> SimpleNamespace:
    return SimpleNamespace(
        id=SUB_ID,
        user_id=USER_ID,
        status='active',
        is_trial=False,
        end_date=datetime.now(UTC) + timedelta(days=10),
        remnawave_id=1,
    )


def _pricing() -> SimpleNamespace:
    return SimpleNamespace(
        final_total=PRICE,
        original_total=PRICE,
        period_days=30,
        promo_offer_discount=0,
        breakdown={},
    )


@pytest.mark.asyncio
async def test_failed_lock_after_charge_marks_charge_when_refund_fails(monkeypatch):
    user = _user()
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=RuntimeError('db gone'))
    monkeypatch.setattr(renewal_mod, 'subtract_user_balance', AsyncMock(return_value=True))
    monkeypatch.setattr('app.database.crud.user.add_user_balance', AsyncMock(return_value=False))

    with pytest.raises(SubscriptionRenewalChargeError) as exc_info:
        await SubscriptionRenewalService().finalize(db, user, _subscription(), _pricing())

    assert exc_info.value.charged is True


@pytest.mark.asyncio
async def test_failed_lock_after_refunded_charge_is_safe_to_release(monkeypatch):
    user = _user()
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=RuntimeError('db gone'))
    monkeypatch.setattr(renewal_mod, 'subtract_user_balance', AsyncMock(return_value=True))
    monkeypatch.setattr('app.database.crud.user.add_user_balance', AsyncMock(return_value=True))

    with pytest.raises(SubscriptionRenewalChargeError) as exc_info:
        await SubscriptionRenewalService().finalize(db, user, _subscription(), _pricing())

    assert exc_info.value.charged is False


@pytest.mark.asyncio
async def test_refund_after_rollback_uses_a_freshly_loaded_user(monkeypatch):
    """The rollback expires ``user``; the refund must re-read the row by id."""
    user = _user()
    fresh = _user()
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=RuntimeError('lock failed'))
    db.get = AsyncMock(return_value=fresh)
    refund = AsyncMock(return_value=True)
    monkeypatch.setattr(renewal_mod, 'subtract_user_balance', AsyncMock(return_value=True))
    monkeypatch.setattr('app.database.crud.user.add_user_balance', refund)

    with pytest.raises(SubscriptionRenewalChargeError) as exc_info:
        await SubscriptionRenewalService().finalize(db, user, _subscription(), _pricing())

    assert exc_info.value.charged is False
    db.rollback.assert_awaited()
    db.get.assert_awaited()
    assert db.get.await_args.args[1] == USER_ID
    assert refund.await_args.args[1] is fresh


@pytest.mark.asyncio
async def test_post_commit_refresh_failure_does_not_raise(monkeypatch):
    user = _user()
    subscription = _subscription()
    extended = _subscription()
    extended.end_date = subscription.end_date + timedelta(days=30)

    db = AsyncMock()
    db.execute = AsyncMock(return_value=SimpleNamespace(scalar_one=lambda: subscription))
    db.refresh = AsyncMock(side_effect=RuntimeError('refresh failed'))

    monkeypatch.setattr(renewal_mod, 'subtract_user_balance', AsyncMock(return_value=True))
    monkeypatch.setattr(renewal_mod, 'extend_subscription', AsyncMock(return_value=extended))
    monkeypatch.setattr(renewal_mod, 'create_transaction', AsyncMock(return_value=None))
    monkeypatch.setattr(
        'app.services.referral_purchase_service.register_first_purchase_after_purchase',
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        'app.services.remnawave_retry_queue.remnawave_retry_queue.enqueue',
        lambda **kwargs: None,
    )

    result = await SubscriptionRenewalService().finalize(db, user, subscription, _pricing())

    assert result.subscription is extended
    assert result.charged_from_balance_kopeks == PRICE
    renewal_mod.subtract_user_balance.assert_awaited_once()
