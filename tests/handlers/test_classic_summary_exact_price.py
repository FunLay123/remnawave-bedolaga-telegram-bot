"""The classic order summary must show exact kopecks, not rounded roubles."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.config import settings
from app.handlers.subscription import pricing as pricing_mod
from app.localization.texts import get_texts
from app.services.pricing_engine import PricingEngine, pricing_engine


class _FakeSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False


def _details(*, base: int) -> dict:
    return {
        'months_in_period': 1,
        'base_price': base,
        'base_price_original': base,
        'base_discount_total': 0,
        'base_discount_percent': 0,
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
        'servers_individual_prices': [],
    }


@pytest.mark.asyncio
async def test_classic_summary_shows_exact_kopecks(monkeypatch):
    monkeypatch.setattr(type(settings), 'is_devices_selection_enabled', lambda self: False)
    monkeypatch.setattr(type(settings), 'is_traffic_fixed', lambda self: False)
    monkeypatch.setattr(type(settings), 'get_disabled_mode_device_limit', lambda self: None)
    monkeypatch.setattr('app.database.database.AsyncSessionLocal', lambda: _FakeSession())
    monkeypatch.setattr(
        pricing_engine,
        'calculate_classic_new_subscription_price',
        AsyncMock(return_value=SimpleNamespace(final_total=19_949, promo_offer_discount=0, breakdown={})),
    )
    monkeypatch.setattr(
        PricingEngine,
        'classic_pricing_to_purchase_details',
        staticmethod(lambda pricing: _details(base=19_949)),
    )
    monkeypatch.setattr(pricing_mod, '_get_available_countries', AsyncMock(return_value=[]))

    user = SimpleNamespace(id=1, language='ru', promo_group_id=None)
    texts = get_texts('ru')

    summary_text, summary_data = await pricing_mod._prepare_subscription_summary(
        user,
        {'period_days': 30, 'countries': [], 'traffic_gb': 0, 'devices': 1},
        texts,
    )

    assert summary_data['total_price'] == 19_949
    assert '199.49 ₽' in summary_text
    assert '199 ₽' not in summary_text
