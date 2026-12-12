"""Общая подпись статуса остаётся админской; «Пробная» — только в карточке пользователя."""

from datetime import UTC, datetime, timedelta

from app.database.models import Subscription, SubscriptionStatus


def _subscription(*, status: str, is_trial: bool) -> Subscription:
    return Subscription(
        id=1,
        user_id=1,
        status=status,
        is_trial=is_trial,
        start_date=datetime.now(UTC) - timedelta(days=1),
        end_date=datetime.now(UTC) + timedelta(days=3),
        traffic_limit_gb=10,
        traffic_used_gb=0.0,
        device_limit=1,
    )


def test_trial_status_display_keeps_admin_wording():
    active_trial = _subscription(status=SubscriptionStatus.ACTIVE.value, is_trial=True)
    trial_status = _subscription(status=SubscriptionStatus.TRIAL.value, is_trial=True)

    assert active_trial.status_display == '🎯 Тестовая'
    assert trial_status.status_display == '🎯 Тестовая'


def test_paid_status_display_is_not_trial():
    assert _subscription(status=SubscriptionStatus.ACTIVE.value, is_trial=False).status_display == '🟢 Активна'
