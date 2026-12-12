from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.services import monitoring_service
from app.services.monitoring_service import MonitoringService
from app.services.notification_settings_service import NotificationSettingsService


def _service():
    service = MonitoringService.__new__(MonitoringService)
    service.bot = SimpleNamespace(send_message=AsyncMock())
    return service


async def test_global_switch_stops_monitoring_notification_queries(monkeypatch):
    monkeypatch.setattr(
        NotificationSettingsService,
        'are_notifications_globally_enabled',
        classmethod(lambda cls: False),
    )
    service = _service()
    db = SimpleNamespace(execute=AsyncMock())

    await service._check_expiring_subscriptions(db)
    await service._check_trial_expiring_soon(db)
    await service._check_traffic_warnings(db)
    await service._check_low_balance_alerts(db)

    db.execute.assert_not_awaited()
    service.bot.send_message.assert_not_awaited()


async def test_trial_warning_query_uses_configured_window(monkeypatch):
    now = datetime(2026, 7, 2, 12, tzinfo=UTC)

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(monitoring_service, 'datetime', FixedDatetime)
    monkeypatch.setattr(monitoring_service.settings, 'ENABLE_NOTIFICATIONS', True)
    monkeypatch.setattr(monitoring_service.settings, 'TRIAL_WARNING_HOURS', 4)
    result = SimpleNamespace(scalars=lambda: SimpleNamespace(all=list))
    db = SimpleNamespace(execute=AsyncMock(return_value=result))

    await _service()._check_trial_expiring_soon(db)

    query = db.execute.await_args.args[0]
    date_bounds = {value for value in query.compile().params.values() if isinstance(value, datetime)}
    assert date_bounds == {now, datetime(2026, 7, 2, 16, tzinfo=UTC)}


async def test_expiration_state_updates_even_when_notifications_are_disabled(monkeypatch):
    monkeypatch.setattr(
        NotificationSettingsService,
        'are_notifications_globally_enabled',
        classmethod(lambda cls: False),
    )
    subscription = SimpleNamespace(
        id=7, user_id=42, tariff=None, status='active', end_date=datetime.now(UTC) - timedelta(minutes=1)
    )
    user = SimpleNamespace(id=42, notification_settings={})
    expire_subscription = AsyncMock(return_value=True)

    monkeypatch.setattr(monitoring_service, 'get_expired_subscriptions', AsyncMock(return_value=[subscription]))
    monkeypatch.setattr(monitoring_service, 'get_user_by_id', AsyncMock(return_value=user))
    monkeypatch.setattr(
        'app.database.crud.subscription.is_recently_updated_by_webhook',
        lambda subscription: False,
    )
    monkeypatch.setattr('app.database.crud.subscription.expire_subscription_if_still_due', expire_subscription)

    service = _service()
    service._send_initial_expired_notification = AsyncMock()
    service._log_monitoring_event = AsyncMock()
    db = SimpleNamespace(execute=AsyncMock(), refresh=AsyncMock())

    await service._check_expired_subscriptions(db)

    expire_subscription.assert_awaited_once_with(db, subscription)
    service._send_initial_expired_notification.assert_not_awaited()
