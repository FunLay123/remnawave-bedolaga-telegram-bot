"""Pending scan, expiry and scheduler for the referral connection bonus."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.database.models import (
    Base,
    ReferralConnectionEvent,
    ReferralEarning,
    ReferralRewardType,
    Subscription,
    SubscriptionStatus,
    User,
)
from app.services.referral_connection_service import ConnectionResult, ReferralConnectionService
from app.services.referral_reward_service import REASON_REGISTRATION_DAYS_ONLY
from tests.fixtures.sqlite_memory import ensure_real_aiosqlite


TABLES = list(Base.metadata.sorted_tables)


def _pin_settings(monkeypatch) -> None:
    monkeypatch.setattr(settings, 'REFERRAL_PROGRAM_ENABLED', True)
    monkeypatch.setattr(settings, 'REFERRAL_REWARD_SCHEME', 'days_only')
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_BONUS_DAYS', 3)
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_WINDOW_DAYS', 14)
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_CAP_DAYS', 15)
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_EXPIRY_DAYS', 30)
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_REQUIRE_HWID', True)
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_CHECK_INTERVAL_MINUTES', 30)


@contextlib.asynccontextmanager
async def _database(monkeypatch, tmp_path):
    ensure_real_aiosqlite(monkeypatch)
    url = f'sqlite+aiosqlite:///{(tmp_path / "referral-pending.db").as_posix()}'
    engine = create_async_engine(url)
    async with engine.begin() as conn:
        await conn.run_sync(lambda connection: Base.metadata.create_all(connection, tables=TABLES))
    maker = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    try:
        yield maker
    finally:
        await engine.dispose()


def _user(uid: int, referred_by_id: int | None = None, *, remnawave_id: int | None = None) -> User:
    return User(
        id=uid,
        telegram_id=1000 + uid,
        first_name=f'U{uid}',
        language='ru',
        balance_kopeks=0,
        referred_by_id=referred_by_id,
        remnawave_id=remnawave_id,
        created_at=datetime.now(UTC),
    )


def _sub(sub_id: int, user_id: int) -> Subscription:
    now = datetime.now(UTC)
    return Subscription(
        id=sub_id,
        user_id=user_id,
        remnawave_short_id=f'sub{sub_id}',
        status=SubscriptionStatus.ACTIVE.value,
        is_trial=False,
        start_date=now - timedelta(days=1),
        end_date=now + timedelta(days=30),
        traffic_limit_gb=100,
        device_limit=1,
    )


def _anchor(
    referrer_id: int,
    referee_id: int,
    *,
    created_at: datetime | None = None,
    campaign_id: int | None = None,
) -> ReferralEarning:
    return ReferralEarning(
        user_id=referrer_id,
        referral_id=referee_id,
        amount_kopeks=0,
        reason=REASON_REGISTRATION_DAYS_ONLY,
        reward_type=ReferralRewardType.DAYS.value,
        level=1,
        days_granted=0,
        campaign_id=campaign_id,
        created_at=created_at or datetime.now(UTC),
    )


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
    def __init__(self, api: Any) -> None:
        self._api = api

    async def __aenter__(self) -> Any:
        return self._api

    async def __aexit__(self, *args: object) -> bool:
        return False


def _service(maker, snapshots: dict[int, tuple[datetime | None, list[str]]] | None = None):
    snapshots = snapshots or {}
    factory = lambda: _PanelClient(_PanelApi(snapshots))  # noqa: E731
    return ReferralConnectionService(session_factory=maker, panel_client_factory=factory)


async def _seed(
    maker,
    *,
    anchor_created_at: datetime,
    campaign_id: int | None = None,
    referee_remnawave_id: int | None = 200,
    with_referrer_subscription: bool = True,
) -> None:
    async with maker() as db:
        db.add_all(
            [
                _user(1, remnawave_id=100),
                _user(2, 1, remnawave_id=referee_remnawave_id),
            ]
        )
        if with_referrer_subscription:
            db.add(_sub(11, 1))
        db.add(_anchor(1, 2, created_at=anchor_created_at, campaign_id=campaign_id))
        await db.commit()


async def _events(maker) -> list[ReferralConnectionEvent]:
    async with maker() as db:
        return list((await db.execute(select(ReferralConnectionEvent))).scalars().all())


async def _count(maker, model) -> int:
    async with maker() as db:
        return int((await db.execute(select(func.count()).select_from(model))).scalar_one())


@pytest.mark.asyncio
async def test_pending_scan_skips_young_referee_without_panel_user(monkeypatch, tmp_path):
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        await _seed(
            maker,
            anchor_created_at=datetime.now(UTC) - timedelta(days=10),
            referee_remnawave_id=None,
        )
        service = _service(maker, {})

        processed = await service.run_pending_check()

        assert processed == 0
        assert await _events(maker) == []


@pytest.mark.asyncio
async def test_pending_scan_expires_referee_after_window(monkeypatch, tmp_path):
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        await _seed(
            maker,
            anchor_created_at=datetime.now(UTC) - timedelta(days=31),
            referee_remnawave_id=None,
        )
        service = _service(maker, {})

        processed = await service.run_pending_check()

        assert processed == 1
        events = await _events(maker)
        assert len(events) == 1 and events[0].status == 'expired'


@pytest.mark.asyncio
async def test_pending_scan_rewards_referee_with_first_connected_at(monkeypatch, tmp_path):
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        connected = datetime.now(UTC) - timedelta(hours=1)
        await _seed(maker, anchor_created_at=connected - timedelta(days=2))
        service = _service(
            maker,
            {100: (None, ['referrer-device']), 200: (connected, ['referee-device'])},
        )
        monkeypatch.setattr(service, '_post_commit_reward_effects', AsyncMock())

        processed = await service.run_pending_check()

        assert processed == 1
        events = await _events(maker)
        assert len(events) == 1 and events[0].status == 'rewarded'


@pytest.mark.asyncio
async def test_pending_scan_excludes_referee_with_existing_event(monkeypatch, tmp_path):
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        await _seed(maker, anchor_created_at=datetime.now(UTC) - timedelta(days=10))
        async with maker() as db:
            db.add(
                ReferralConnectionEvent(
                    referrer_id=1,
                    referee_id=2,
                    status='no_hwid',
                    checked_at=datetime.now(UTC),
                )
            )
            await db.commit()

        service = _service(maker, {})
        processed = await service.run_pending_check()

        assert processed == 0
        assert await _count(maker, ReferralConnectionEvent) == 1


@pytest.mark.asyncio
async def test_pending_scan_excludes_campaign_anchor(monkeypatch, tmp_path):
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        await _seed(
            maker,
            anchor_created_at=datetime.now(UTC) - timedelta(days=31),
            campaign_id=5,
        )
        service = _service(maker, {})

        processed = await service.run_pending_check()

        assert processed == 0
        assert await _events(maker) == []


@pytest.mark.asyncio
async def test_stop_wakes_sleeping_monitoring_loop(monkeypatch, tmp_path):
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        service = _service(maker, {})
        monkeypatch.setattr(service, 'get_check_interval_seconds', lambda: 3600)

        started = asyncio.Event()

        async def fake_check(**_kwargs):
            started.set()

        monkeypatch.setattr(service, 'run_pending_check', fake_check)

        task = asyncio.create_task(service.start_monitoring())
        await asyncio.wait_for(started.wait(), timeout=1)
        # The loop is now waiting on the wake event with a one-hour timeout.
        await asyncio.sleep(0.05)
        await service.stop()
        await asyncio.wait_for(task, timeout=1)


@pytest.mark.asyncio
async def test_start_monitoring_runs_check_before_first_sleep(monkeypatch, tmp_path):
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        service = _service(maker, {})
        monkeypatch.setattr(service, 'get_check_interval_seconds', lambda: 3600)
        calls: list[dict[str, Any]] = []

        async def fake_check(**kwargs):
            calls.append(kwargs)
            await service.stop()

        monkeypatch.setattr(service, 'run_pending_check', fake_check)

        await asyncio.wait_for(service.start_monitoring(), timeout=2)

        assert calls


@pytest.mark.asyncio
async def test_rotating_cursor_reaches_newer_connected_referral(monkeypatch, tmp_path):
    """A page full of old pending rows must not hide a newer connected referral."""
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        connected = datetime.now(UTC) - timedelta(hours=1)
        async with maker() as db:
            db.add_all(
                [
                    _user(1, remnawave_id=100),
                    _sub(11, 1),
                    # Three old referrals without panel users stay `pending`.
                    _user(2, 1),
                    _user(3, 1),
                    _user(4, 1),
                    # The newer connected referral is inserted last, so its
                    # anchor id is beyond the first `limit` rows.
                    _user(5, 1, remnawave_id=500),
                ]
            )
            await db.flush()
            db.add_all(
                [
                    _anchor(1, 2, created_at=connected - timedelta(days=5)),
                    _anchor(1, 3, created_at=connected - timedelta(days=4)),
                    _anchor(1, 4, created_at=connected - timedelta(days=3)),
                ]
            )
            await db.flush()
            db.add(_anchor(1, 5, created_at=connected - timedelta(days=2)))
            await db.commit()

        service = _service(
            maker,
            {100: (None, ['referrer-device']), 500: (connected, ['new-referee-device'])},
        )
        monkeypatch.setattr(service, '_post_commit_reward_effects', AsyncMock())

        for _ in range(5):
            await service.run_pending_check(limit=2)
            events = await _events(maker)
            if any(event.referee_id == 5 and event.status == 'rewarded' for event in events):
                break

        events = await _events(maker)
        assert [(event.referee_id, event.status) for event in events] == [(5, 'rewarded')]
        assert service._pending_cursor != 0


@pytest.mark.asyncio
async def test_pending_cursor_wraps_after_the_last_page(monkeypatch, tmp_path):
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        async with maker() as db:
            db.add_all([_user(1, remnawave_id=100), _sub(11, 1), _user(2, 1), _user(3, 1)])
            await db.flush()
            db.add_all([_anchor(1, 2), _anchor(1, 3)])
            await db.commit()

        service = _service(maker, {})
        calls: list[int] = []

        async def fake_process(referee_id: int, *, source: str, bot=None):
            calls.append(referee_id)
            return ConnectionResult(status='pending', referee_id=referee_id)

        monkeypatch.setattr(service, 'process_first_connection', fake_process)

        await service.run_pending_check(limit=1)
        await service.run_pending_check(limit=1)
        second_cursor = service._pending_cursor
        await service.run_pending_check(limit=1)

        assert calls == [2, 3, 2]
        assert second_cursor != 0
        assert service._pending_cursor == 1
