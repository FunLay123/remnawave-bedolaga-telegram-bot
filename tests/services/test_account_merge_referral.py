"""Слияние аккаунтов не переносит пригласившего на существующий primary.

Раньше secondary.referred_by_id копировался в primary, если у primary своего не
было. Это обходной путь для атрибуции: primary — уже существующий аккаунт, а
поздняя привязка ограничена окном гонки Mini App.
"""

from unittest.mock import AsyncMock, patch

import pytest

from app.services import account_merge_service
from app.services.account_merge_service import execute_merge
from tests.services.test_account_merge_service import _make_db, _make_user


@pytest.fixture(autouse=True)
def _stub_grace_delete_guard(monkeypatch):
    monkeypatch.setattr(
        'app.services.grace_access_runtime.ensure_no_open_grace_for_users',
        AsyncMock(),
    )


def _patch_remnawave_delete():
    return patch.object(
        account_merge_service,
        '_delete_remnawave_user_with_fallback',
        new_callable=AsyncMock,
    )


async def _merge(monkeypatch, primary, secondary):
    db = _make_db()
    monkeypatch.setattr(
        account_merge_service,
        'get_user_by_id',
        AsyncMock(side_effect=[primary, secondary]),
    )
    with _patch_remnawave_delete():
        return await execute_merge(db, primary.id, secondary.id)


async def test_merge_does_not_transfer_referrer(monkeypatch):
    """У primary без реферера привязка secondary не появляется."""
    primary = _make_user(id=1, referred_by_id=None)
    secondary = _make_user(id=2, referred_by_id=99)

    result = await _merge(monkeypatch, primary, secondary)

    assert result.referred_by_id is None
    assert secondary.referred_by_id is None


async def test_merge_keeps_primary_referrer(monkeypatch):
    """Собственная привязка primary остаётся нетронутой."""
    primary = _make_user(id=1, referred_by_id=50)
    secondary = _make_user(id=2, referred_by_id=99)

    result = await _merge(monkeypatch, primary, secondary)

    assert result.referred_by_id == 50
    assert secondary.referred_by_id is None


async def test_merge_does_not_create_self_referral(monkeypatch):
    """secondary, приглашённый самим primary, не оставляет петлю."""
    primary = _make_user(id=1, referred_by_id=None)
    secondary = _make_user(id=2, referred_by_id=1)

    result = await _merge(monkeypatch, primary, secondary)

    assert result.referred_by_id is None
