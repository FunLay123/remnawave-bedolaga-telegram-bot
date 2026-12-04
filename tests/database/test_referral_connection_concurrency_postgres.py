"""Same-referrer concurrency under a real PostgreSQL row lock.

SQLite silently ignores ``FOR UPDATE``, so this is the only place where the
bonus cap is proven to serialize two different referees connecting at the same
time. The SQLite service suite keeps the deterministic sequential version.

Skipped unless ``TEST_DATABASE_URL`` points at a PostgreSQL database.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

import app.services.payment.lava as lava_module
from app.config import settings
from app.database.models import (
    ReferralConnectionEvent,
    ReferralEarning,
    ReferralRewardDevice,
    ReferralRewardType,
    Subscription,
    SubscriptionStatus,
    User,
)
from app.services.referral_connection_service import ReferralConnectionService
from app.services.referral_reward_service import (
    REASON_CONNECTION_BONUS,
    REASON_REGISTRATION_DAYS_ONLY,
)
from app.services.remnawave_retry_queue import remnawave_retry_queue
from app.services.subscription_service import SubscriptionService
from tests.fixtures.postgres_db import postgres_engine


pytestmark = pytest.mark.postgres


TABLES = [
    User.__table__,
    Subscription.__table__,
    ReferralEarning.__table__,
    ReferralConnectionEvent.__table__,
    ReferralRewardDevice.__table__,
]


def _pin_settings(monkeypatch) -> None:
    monkeypatch.setattr(settings, 'REFERRAL_PROGRAM_ENABLED', True)
    monkeypatch.setattr(settings, 'REFERRAL_REWARD_SCHEME', 'days_only')
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_BONUS_DAYS', 3)
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_WINDOW_DAYS', 14)
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_CAP_DAYS', 15)
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_EXPIRY_DAYS', 30)
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_REQUIRE_HWID', True)


class _PanelUser:
    def __init__(self, first_connected_at: datetime | None) -> None:
        self.first_connected_at = first_connected_at


class _PanelApi:
    def __init__(self, snapshots: dict[int, tuple[datetime | None, list[str]]]) -> None:
        self._snapshots = snapshots

    async def get_user_by_id(self, panel_user_id: int) -> _PanelUser | None:
        snapshot = self._snapshots.get(panel_user_id)
        return None if snapshot is None else _PanelUser(snapshot[0])

    async def get_user_devices_all(self, panel_user_id: int) -> dict[str, list[dict[str, str]]]:
        snapshot = self._snapshots.get(panel_user_id)
        hwids = snapshot[1] if snapshot is not None else []
        return {'devices': [{'hwid': hwid} for hwid in hwids]}


class _PanelClient:
    def __init__(self, api: _PanelApi) -> None:
        self._api = api

    async def __aenter__(self) -> _PanelApi:
        return self._api

    async def __aexit__(self, *args: object) -> bool:
        return False


async def _ok_sync(self, db, subscription):
    return object()


@pytest.mark.asyncio
async def test_two_referees_concurrently_never_exceed_cap(postgres_database, monkeypatch):
    _pin_settings(monkeypatch)
    connected = datetime.now(UTC) - timedelta(hours=1)
    snapshots = {
        100: (None, ['referrer-device']),
        200: (connected, ['referee-two-device']),
        300: (connected, ['referee-three-device']),
    }
    panel_factory = lambda: _PanelClient(_PanelApi(snapshots))  # noqa: E731

    async with postgres_engine(postgres_database, TABLES) as engine:
        maker = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
        async with maker() as db:
            db.add_all(
                [
                    User(id=1, telegram_id=7000001, first_name='A', language='ru', remnawave_id=100),
                    User(id=2, telegram_id=7000002, first_name='B2', language='ru', referred_by_id=1, remnawave_id=200),
                    User(id=3, telegram_id=7000003, first_name='B3', language='ru', referred_by_id=1, remnawave_id=300),
                    User(id=4, telegram_id=7000004, first_name='Old', language='ru'),
                ]
            )
            db.add(
                Subscription(
                    id=11,
                    user_id=1,
                    remnawave_short_id='sub11',
                    status=SubscriptionStatus.ACTIVE.value,
                    is_trial=False,
                    start_date=connected - timedelta(days=1),
                    end_date=connected + timedelta(days=30),
                    traffic_limit_gb=100,
                    device_limit=1,
                )
            )
            for referee_id in (2, 3):
                db.add(
                    ReferralEarning(
                        user_id=1,
                        referral_id=referee_id,
                        amount_kopeks=0,
                        reason=REASON_REGISTRATION_DAYS_ONLY,
                        reward_type=ReferralRewardType.DAYS.value,
                        level=1,
                        days_granted=0,
                        created_at=connected - timedelta(days=1),
                    )
                )
            db.add(
                ReferralEarning(
                    user_id=1,
                    referral_id=4,
                    amount_kopeks=0,
                    reason=REASON_CONNECTION_BONUS,
                    reward_type=ReferralRewardType.DAYS.value,
                    level=1,
                    days_granted=12,
                    created_at=connected - timedelta(days=2),
                )
            )
            await db.commit()

        service = ReferralConnectionService(
            session_factory=maker,
            panel_client_factory=panel_factory,
            notifier=AsyncMock(),
        )
        monkeypatch.setattr(SubscriptionService, 'sync_remnawave_user', _ok_sync)
        monkeypatch.setattr(lava_module, 'shift_lava_next_charge_after_manual_extension', AsyncMock())
        monkeypatch.setattr(remnawave_retry_queue, 'enqueue', lambda *args, **kwargs: None)

        results = await asyncio.gather(
            service.process_first_connection(2, source='webhook'),
            service.process_first_connection(3, source='webhook'),
        )

        assert sorted(result.status for result in results) == ['cap_reached', 'rewarded']

        async with maker() as db:
            events = list(
                (await db.execute(select(ReferralConnectionEvent).order_by(ReferralConnectionEvent.referee_id)))
                .scalars()
                .all()
            )
            statuses = sorted(event.status for event in events)
            assert statuses == ['cap_reached', 'rewarded']

            ledger_days = int(
                (
                    await db.execute(
                        select(func.coalesce(func.sum(ReferralEarning.days_granted), 0)).where(
                            ReferralEarning.user_id == 1,
                            ReferralEarning.reason == REASON_CONNECTION_BONUS,
                        )
                    )
                ).scalar_one()
            )
            assert ledger_days == 15
