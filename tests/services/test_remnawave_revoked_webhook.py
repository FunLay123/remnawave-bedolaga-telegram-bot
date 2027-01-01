from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.remnawave_webhook_service import RemnaWaveWebhookService


@pytest.mark.parametrize('enabled', [True, False])
@pytest.mark.parametrize(
    ('payload', 'expected'),
    [
        ({'shortUuid': 'new_id-42'}, 'new_id-42'),
        ({'user': {'shortUuid': 'new_id-42'}}, 'new_id-42'),
        ({}, 'old_id-42'),
        ({'shortUuid': '  '}, 'old_id-42'),
        ({'shortUuid': 'bad/value'}, 'old_id-42'),
        ({'shortUuid': 12345678}, 'old_id-42'),
    ],
)
async def test_revoke_commits_url_and_short_uuid_together_without_changing_adblock(payload, expected, enabled):
    service = RemnaWaveWebhookService(MagicMock())
    service._notify_user = AsyncMock()
    user = SimpleNamespace(id=1, language='ru')
    sub = SimpleNamespace(
        id=42,
        subscription_url='https://proxy.example/old_id-42',
        remnawave_short_uuid='old_id-42',
        subscription_crypto_link=None,
        adblock_dns_enabled=enabled,
    )
    url = 'https://proxy.example/new_id-42'
    saved = []

    async def commit():
        saved.append((sub.subscription_url, sub.remnawave_short_uuid, sub.adblock_dns_enabled))

    db = SimpleNamespace(commit=commit)
    await service._handle_user_revoked(db, user, sub, {'subscriptionUrl': url, **payload})
    assert saved == [(url, expected, enabled)]
