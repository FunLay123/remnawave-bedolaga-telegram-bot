"""A failed subscription write must not keep the balance debit.

``submit_purchase`` used to commit the debit on its own and then write the
subscription.  If that write failed, the user paid for nothing.  The debit now
uses ``commit=False`` and the shared wrapper rolls it back on any failure.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.config import settings
from app.database.models import Base, Subscription, User
from app.services.subscription_purchase_service import MiniAppSubscriptionPurchaseService
from tests.fixtures.sqlite_memory import memory_session


USER_ID = 7
SUB_ID = 10
PRICE = 10_000
BALANCE = 200_000


async def test_submit_purchase_rolls_back_debit_when_subscription_write_fails(monkeypatch):
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(
        'app.services.grace_access_echo.undo_grace_overlay_echo',
        AsyncMock(return_value=set()),
    )
    monkeypatch.setattr(
        'app.database.crud.subscription.get_active_trial_subscriptions_by_user_id',
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        'app.services.subscription_purchase_service.apply_trial_conversion_defaults',
        lambda subscription: None,
    )

    now = datetime.now(UTC)
    async with memory_session(monkeypatch, list(Base.metadata.sorted_tables)) as db:
        user = User(
            id=USER_ID,
            telegram_id=1007,
            first_name='Buyer',
            language='ru',
            balance_kopeks=BALANCE,
            created_at=now,
        )
        subscription = Subscription(
            id=SUB_ID,
            user_id=USER_ID,
            status='active',
            is_trial=False,
            start_date=now - timedelta(days=10),
            end_date=now + timedelta(days=10),
            traffic_limit_gb=50,
            traffic_used_gb=0.0,
            device_limit=1,
        )
        db.add_all([user, subscription])
        await db.commit()

        context = SimpleNamespace(user=user, subscription=subscription, payload={})
        pricing = SimpleNamespace(
            selection=SimpleNamespace(
                period=SimpleNamespace(days=30),
                traffic_value=100,
                servers=[],
                devices=1,
            ),
            server_ids=[],
            server_prices_for_period=[],
            base_original_total=PRICE,
            discounted_total=PRICE,
            promo_discount_value=0,
            promo_discount_percent=0,
            final_total=PRICE,
            months=1,
            details={},
        )

        # The subscription commit is the first commit after the flushed debit.
        monkeypatch.setattr(db, 'commit', AsyncMock(side_effect=RuntimeError('db down')))

        service = MiniAppSubscriptionPurchaseService()
        with pytest.raises(RuntimeError):
            await service.submit_purchase(db, context, pricing)

        refreshed = await db.get(User, USER_ID)
        assert refreshed.balance_kopeks == BALANCE
