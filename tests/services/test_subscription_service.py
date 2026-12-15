"""Снимок панели в SubscriptionService: один GET вместо двух на открытие экрана.

Экран подписки раньше делал GET пользователя дважды — в
``sync_subscription_usage`` и в ``ensure_subscription_synced``. Сервис теперь
умеет отдать готовый снимок и применить из него трафик, а синхронизация —
доверять загруженному пользователю вместо повторной проверки существования.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config import settings
from app.database.models import Base, Subscription, SubscriptionStatus, User
from app.external.remnawave_api import RemnaWaveAPIError, UserStatus
from app.services import panel_snapshot_cache
from app.services.subscription_service import SubscriptionService
from tests.fixtures.sqlite_memory import memory_session


TABLES = list(Base.metadata.sorted_tables)


@pytest.fixture(autouse=True)
def _clear_snapshot_cache():
    panel_snapshot_cache.invalidate_all()
    yield
    panel_snapshot_cache.invalidate_all()


def _panel_user(used_traffic_bytes: int = 5 * 1024**3):
    return SimpleNamespace(used_traffic_bytes=used_traffic_bytes)


def _patch_api(monkeypatch, api) -> None:
    @asynccontextmanager
    async def fake_client(self):
        yield api

    monkeypatch.setattr(SubscriptionService, 'get_api_client', fake_client)


def _forbid_api(monkeypatch) -> list[int]:
    calls: list[int] = []

    @asynccontextmanager
    async def fake_client(self):
        calls.append(1)
        yield SimpleNamespace()

    monkeypatch.setattr(SubscriptionService, 'get_api_client', fake_client)
    return calls


def _api(user: object, devices: object) -> SimpleNamespace:
    return SimpleNamespace(
        get_user_by_id=AsyncMock(return_value=user),
        get_user_devices=AsyncMock(return_value=devices),
    )


@pytest.mark.asyncio
async def test_snapshot_fetches_panel_once_and_serves_repeat_from_cache(monkeypatch):
    user = _panel_user()
    devices = {'total': 1, 'devices': []}
    api = _api(user, devices)
    _patch_api(monkeypatch, api)
    service = SubscriptionService()

    first = await service.get_panel_snapshot(42)
    second = await service.get_panel_snapshot(42)

    assert first == (user, devices)
    assert second == (user, devices)
    api.get_user_by_id.assert_awaited_once_with(42)
    api.get_user_devices.assert_awaited_once_with(42)


@pytest.mark.asyncio
async def test_snapshot_refetches_after_invalidate_all(monkeypatch):
    user = _panel_user()
    api = _api(user, {'total': 0, 'devices': []})
    _patch_api(monkeypatch, api)
    service = SubscriptionService()

    await service.get_panel_snapshot(42)
    panel_snapshot_cache.invalidate_all()
    await service.get_panel_snapshot(42)

    assert api.get_user_by_id.await_count == 2
    assert api.get_user_devices.await_count == 2


@pytest.mark.asyncio
async def test_devices_failure_caches_user_without_devices(monkeypatch):
    user = _panel_user()
    api = _api(user, None)
    api.get_user_devices.side_effect = RuntimeError('panel devices down')
    _patch_api(monkeypatch, api)
    service = SubscriptionService()

    first = await service.get_panel_snapshot(42)
    second = await service.get_panel_snapshot(42)

    assert first == (user, None)
    assert second == (user, None)
    api.get_user_by_id.assert_awaited_once_with(42)
    api.get_user_devices.assert_awaited_once_with(42)


@pytest.mark.asyncio
async def test_missing_panel_user_is_cached_without_devices(monkeypatch):
    api = _api(None, None)
    _patch_api(monkeypatch, api)
    service = SubscriptionService()

    first = await service.get_panel_snapshot(42)
    second = await service.get_panel_snapshot(42)

    assert first == (None, None)
    assert second == (None, None)
    api.get_user_by_id.assert_awaited_once_with(42)
    api.get_user_devices.assert_not_awaited()


@pytest.mark.asyncio
async def test_panel_error_propagates_and_is_not_cached(monkeypatch):
    api = _api(None, None)
    api.get_user_by_id.side_effect = RuntimeError('panel down')
    _patch_api(monkeypatch, api)
    service = SubscriptionService()

    with pytest.raises(RuntimeError, match='panel down'):
        await service.get_panel_snapshot(42)

    assert panel_snapshot_cache.get(42) is None


@pytest.mark.asyncio
async def test_apply_panel_user_usage_writes_traffic_without_panel_access():
    db = SimpleNamespace(commit=AsyncMock())
    subscription = SimpleNamespace(id=7, traffic_used_gb=0.0)

    applied = await SubscriptionService().apply_panel_user_usage(db, subscription, _panel_user(3 * 1024**3))

    assert applied is True
    assert subscription.traffic_used_gb == pytest.approx(3.0)
    db.commit.assert_awaited_once()


def _user(remnawave_id: int | None = 4242) -> User:
    return User(
        id=1,
        telegram_id=1001,
        first_name='U',
        language='ru',
        status='active',
        balance_kopeks=0,
        remnawave_id=remnawave_id,
    )


def _subscription(*, remnawave_id: int | None = 4242, subscription_url: str | None = 'https://panel.test/sub'):
    now = datetime.now(UTC)
    return Subscription(
        remnawave_short_id='snap1',
        user_id=1,
        status=SubscriptionStatus.ACTIVE.value,
        is_trial=False,
        start_date=now,
        end_date=now + timedelta(days=3),
        traffic_limit_gb=10,
        device_limit=1,
        connected_squads=[],
        remnawave_id=remnawave_id,
        subscription_url=subscription_url,
    )


def _multi_tariff(monkeypatch, enabled: bool) -> None:
    monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', enabled)
    monkeypatch.setattr(settings, 'SALES_MODE', 'tariffs' if enabled else 'classic')


@pytest.mark.asyncio
async def test_loaded_panel_user_skips_existence_get(monkeypatch):
    _multi_tariff(monkeypatch, False)
    api_calls = _forbid_api(monkeypatch)

    async with memory_session(monkeypatch, TABLES) as db:
        db.add(_user())
        subscription = _subscription()
        db.add(subscription)
        await db.commit()

        result = await SubscriptionService().ensure_subscription_synced(
            db,
            subscription,
            panel_user=_panel_user(),
            panel_user_loaded=True,
        )

    assert result == (True, None)
    assert api_calls == []


@pytest.mark.asyncio
async def test_loaded_missing_panel_user_triggers_sync(monkeypatch):
    _multi_tariff(monkeypatch, False)
    _forbid_api(monkeypatch)
    update = AsyncMock(return_value='updated')
    monkeypatch.setattr(SubscriptionService, 'update_remnawave_user', update)

    async with memory_session(monkeypatch, TABLES) as db:
        db.add(_user())
        subscription = _subscription()
        db.add(subscription)
        await db.commit()

        result = await SubscriptionService().ensure_subscription_synced(
            db,
            subscription,
            panel_user=None,
            panel_user_loaded=True,
        )

    assert result == (True, None)
    update.assert_awaited_once()


@pytest.mark.asyncio
async def test_default_path_still_checks_panel_user(monkeypatch):
    _multi_tariff(monkeypatch, False)
    api = _api(_panel_user(), None)
    _patch_api(monkeypatch, api)

    async with memory_session(monkeypatch, TABLES) as db:
        db.add(_user())
        subscription = _subscription()
        db.add(subscription)
        await db.commit()

        result = await SubscriptionService().ensure_subscription_synced(db, subscription)

    assert result == (True, None)
    api.get_user_by_id.assert_awaited_once_with(4242)


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _boundary_api(*, update_error: Exception | None = None, created_status: UserStatus = UserStatus.ACTIVE):
    created = SimpleNamespace(
        id=9001,
        short_uuid='newshort',
        status=created_status,
        subscription_url='https://panel.test/new',
        happ_crypto_link=None,
    )
    return SimpleNamespace(
        get_user_by_id=AsyncMock(return_value=None),
        get_user_by_short_uuid=AsyncMock(return_value=None),
        find_users_by_telegram_id=AsyncMock(return_value=[]),
        find_users_by_email=AsyncMock(return_value=[]),
        update_user=(
            AsyncMock(side_effect=update_error) if update_error is not None else AsyncMock(return_value=created)
        ),
        create_user=AsyncMock(return_value=created),
        reset_user_devices=AsyncMock(return_value=True),
    )


def _logged_events(logger: MagicMock) -> list[str]:
    events = []
    for method_name in ('debug', 'info', 'warning', 'error'):
        for call in getattr(logger, method_name).call_args_list:
            if call.args:
                events.append(str(call.args[0]))
    return events


def _assert_recovery_result_logged(logger: MagicMock, expected_status: UserStatus) -> None:
    info_calls = [call for call in logger.info.call_args_list if call.args]
    create_calls = [call for call in info_calls if 'создан/обновлен' in str(call.args[0]).lower()]
    assert len(create_calls) == 1
    assert create_calls[0].kwargs.get('panel_status') == expected_status.value

    sync_calls = [call for call in info_calls if 'синхронизирована' in str(call.args[0]).lower()]
    assert len(sync_calls) == 1
    assert 'url' not in str(sync_calls[0].args[0]).lower()
    assert 'subscription_url' not in sync_calls[0].kwargs
    assert 'panel_status' not in sync_calls[0].kwargs

    # Статус результата пишется один раз — из подтверждённого ответа панели.
    assert sum('panel_status' in call.kwargs for call in info_calls) == 1
    logged = str([(call.args, call.kwargs) for call in info_calls])
    assert 'https://panel.test/new' not in logged


@pytest.mark.asyncio
async def test_snapshot_expired_deleted_subscription_recreates_with_expired_and_original_date(monkeypatch):
    _multi_tariff(monkeypatch, False)
    now = datetime.now(UTC)
    original_end = now - timedelta(days=5)
    api = _boundary_api(
        update_error=RemnaWaveAPIError('User not found', 404, {'errorCode': 'A025'}),
        created_status=UserStatus.EXPIRED,
    )
    _patch_api(monkeypatch, api)
    logger = MagicMock()
    monkeypatch.setattr('app.services.subscription_service.logger', logger)

    async with memory_session(monkeypatch, TABLES) as db:
        db.add(_user())
        subscription = _subscription()
        subscription.status = SubscriptionStatus.EXPIRED.value
        subscription.end_date = original_end
        db.add(subscription)
        await db.commit()

        result = await SubscriptionService().ensure_subscription_synced(
            db,
            subscription,
            panel_user=None,
            panel_user_loaded=True,
        )
        await db.refresh(subscription)
        end_date_after = _as_utc(subscription.end_date)

    assert result == (True, None)
    api.update_user.assert_awaited_once()
    api.create_user.assert_awaited_once()
    create_kwargs = api.create_user.await_args.kwargs
    assert create_kwargs['status'] is UserStatus.EXPIRED
    assert _as_utc(create_kwargs['expire_at']) == original_end
    assert end_date_after == original_end
    events = _logged_events(logger)
    assert not any('пересозда' in event.lower() and 'не требуется' in event.lower() for event in events)
    assert not any('не пересозда' in event.lower() for event in events)
    _assert_recovery_result_logged(logger, UserStatus.EXPIRED)


@pytest.mark.asyncio
async def test_snapshot_active_deleted_subscription_recreates_active(monkeypatch):
    _multi_tariff(monkeypatch, False)
    api = _boundary_api(
        update_error=RemnaWaveAPIError('User not found', 404, {'errorCode': 'A063'}),
        created_status=UserStatus.ACTIVE,
    )
    _patch_api(monkeypatch, api)
    logger = MagicMock()
    monkeypatch.setattr('app.services.subscription_service.logger', logger)

    async with memory_session(monkeypatch, TABLES) as db:
        db.add(_user())
        subscription = _subscription()
        db.add(subscription)
        await db.commit()

        result = await SubscriptionService().ensure_subscription_synced(
            db,
            subscription,
            panel_user=None,
            panel_user_loaded=True,
        )

    assert result == (True, None)
    api.update_user.assert_awaited_once()
    api.create_user.assert_awaited_once()
    assert api.create_user.await_args.kwargs['status'] is UserStatus.ACTIVE
    events = [event.lower() for event in _logged_events(logger)]
    assert any('пробуем пересоздать' in event for event in events)
    assert any('создан/обновлен' in event for event in events)
    assert not any('не пересозда' in event for event in events)
    _assert_recovery_result_logged(logger, UserStatus.ACTIVE)


@pytest.mark.asyncio
async def test_snapshot_read_failure_does_not_create_panel_user(monkeypatch):
    _multi_tariff(monkeypatch, False)
    api = _boundary_api()
    api.get_user_by_id = AsyncMock(side_effect=TimeoutError('panel down'))
    _patch_api(monkeypatch, api)

    async with memory_session(monkeypatch, TABLES) as db:
        db.add(_user())
        subscription = _subscription()
        db.add(subscription)
        await db.commit()

        result = await SubscriptionService().ensure_subscription_synced(
            db,
            subscription,
            panel_user=None,
            panel_user_loaded=False,
        )
        await db.refresh(subscription)
        remnawave_id_after = subscription.remnawave_id

    assert result == (True, None)
    api.get_user_by_id.assert_awaited_once_with(4242)
    api.update_user.assert_not_awaited()
    api.create_user.assert_not_awaited()
    assert remnawave_id_after == 4242


@pytest.mark.asyncio
async def test_linked_existing_panel_user_with_manual_extension_keeps_term(monkeypatch):
    _multi_tariff(monkeypatch, False)
    api_calls = _forbid_api(monkeypatch)
    now = datetime.now(UTC)
    db_end = now + timedelta(days=3)
    manual_panel_end = now + timedelta(days=30)
    panel_user = SimpleNamespace(id=4242, expire_at=manual_panel_end)

    async with memory_session(monkeypatch, TABLES) as db:
        db.add(_user())
        subscription = _subscription()
        subscription.end_date = db_end
        db.add(subscription)
        await db.commit()

        result = await SubscriptionService().ensure_subscription_synced(
            db,
            subscription,
            panel_user=panel_user,
            panel_user_loaded=True,
        )
        await db.refresh(subscription)
        db_end_after = _as_utc(subscription.end_date)

    assert result == (True, None)
    assert api_calls == []
    assert db_end_after == db_end
    assert panel_user.expire_at == manual_panel_end


@pytest.mark.asyncio
async def test_update_logs_only_confirmed_panel_status(monkeypatch):
    monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', False)
    monkeypatch.setattr(settings, 'SALES_MODE', 'classic')
    monkeypatch.setattr(
        'app.services.subscription_service.get_user_by_id',
        AsyncMock(return_value=_user()),
    )
    monkeypatch.setattr(
        'app.services.subscription_service.resolve_hwid_device_limit_for_payload',
        lambda _subscription: None,
    )
    api = _boundary_api()
    api.update_user = AsyncMock(
        return_value=SimpleNamespace(
            subscription_url='https://panel.test/u',
            happ_crypto_link=None,
            status=UserStatus.EXPIRED,
        )
    )
    _patch_api(monkeypatch, api)
    db = AsyncMock()
    db.execute.return_value.first = MagicMock(return_value=None)
    logger = MagicMock()
    monkeypatch.setattr('app.services.subscription_service.logger', logger)

    result = await SubscriptionService().update_remnawave_user(db, _subscription())

    assert result is not None
    status_events = [
        call for call in logger.info.call_args_list if call.args and 'пользовател' in str(call.args[0]).lower()
    ]
    assert status_events
    logged_status = status_events[-1].kwargs.get('panel_status', status_events[-1].kwargs.get('status'))
    assert logged_status in (UserStatus.EXPIRED, UserStatus.EXPIRED.value)
    assert status_events[-1].kwargs.get('status_text') is None
