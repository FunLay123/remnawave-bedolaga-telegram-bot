"""First-connection referral bonus: eligibility, anti-fraud, window and grant."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.services.payment.lava as lava_module
from app.config import settings
from app.database.models import (
    AdvertisingCampaign,
    AdvertisingCampaignRegistration,
    Base,
    ReferralConnectionEvent,
    ReferralEarning,
    ReferralRewardDevice,
    ReferralRewardType,
    Subscription,
    SubscriptionStatus,
    User,
)
from app.services.referral_connection_service import (
    PanelDeviceSnapshot,
    ReferralConnectionService,
)
from app.services.referral_reward_service import (
    REASON_CONNECTION_BONUS,
    REASON_FIRST_PURCHASE_REGISTERED,
    REASON_REGISTRATION_DAYS_ONLY,
)
from app.services.remnawave_retry_queue import remnawave_retry_queue
from app.services.subscription_service import SubscriptionService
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
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_CLOCK_SKEW_SECONDS', 60)
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_CHECK_INTERVAL_MINUTES', 30)


@contextlib.asynccontextmanager
async def _database(monkeypatch, tmp_path):
    ensure_real_aiosqlite(monkeypatch)
    url = f'sqlite+aiosqlite:///{(tmp_path / "referral-connection.db").as_posix()}'
    engine = create_async_engine(url)
    async with engine.begin() as conn:
        await conn.run_sync(lambda connection: Base.metadata.create_all(connection, tables=TABLES))
    maker = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    try:
        yield maker
    finally:
        await engine.dispose()


def _user(
    uid: int,
    referred_by_id: int | None = None,
    *,
    remnawave_id: int | None = None,
    created_at: datetime | None = None,
) -> User:
    return User(
        id=uid,
        telegram_id=1000 + uid,
        first_name=f'U{uid}',
        language='ru',
        balance_kopeks=0,
        referred_by_id=referred_by_id,
        remnawave_id=remnawave_id,
        created_at=created_at or datetime.now(UTC),
    )


def _sub(
    sub_id: int,
    user_id: int,
    *,
    status: str = SubscriptionStatus.ACTIVE.value,
    trial: bool = False,
    days: int = 30,
) -> Subscription:
    now = datetime.now(UTC)
    return Subscription(
        id=sub_id,
        user_id=user_id,
        remnawave_short_id=f'sub{sub_id}',
        status=status,
        is_trial=trial,
        start_date=now - timedelta(days=1),
        end_date=now + timedelta(days=days),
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


def _bonus_row(referrer_id: int, referee_id: int, *, days: int, created_at: datetime) -> ReferralEarning:
    return ReferralEarning(
        user_id=referrer_id,
        referral_id=referee_id,
        amount_kopeks=0,
        reason=REASON_CONNECTION_BONUS,
        reward_type=ReferralRewardType.DAYS.value,
        level=1,
        days_granted=days,
        created_at=created_at,
    )


class _PanelUser:
    def __init__(self, first_connected_at: datetime | None) -> None:
        self.first_connected_at = first_connected_at


class _PanelApi:
    """Ответы панели по panel_user_id.

    ``snapshots`` — пары ``(first_connected_at, hwids)``, из которых
    собирается список устройств без отпечатка. ``devices``/``history``
    переопределяют устройства и историю запросов там, где тесту нужен
    отпечаток или IP; ``history_error`` имитирует недоступную ручку истории.
    """

    def __init__(
        self,
        snapshots: dict[int, tuple[datetime | None, list[str]]],
        *,
        devices: dict[int, list[dict[str, Any]]] | None = None,
        history: dict[int, dict[str, Any]] | None = None,
        history_error: Exception | None = None,
    ) -> None:
        self._snapshots = snapshots
        self._devices = devices or {}
        self._history = history or {}
        self._history_error = history_error

    async def get_user_by_id(self, panel_user_id: int) -> _PanelUser | None:
        snapshot = self._snapshots.get(panel_user_id)
        if snapshot is None:
            return None
        return _PanelUser(snapshot[0])

    async def get_user_devices_all(self, panel_user_id: int) -> dict[str, list[dict[str, Any]]]:
        if panel_user_id in self._devices:
            return {'devices': self._devices[panel_user_id]}
        snapshot = self._snapshots.get(panel_user_id)
        hwids = snapshot[1] if snapshot is not None else []
        return {'devices': [{'hwid': hwid} for hwid in hwids]}

    async def get_subscription_request_history(self, panel_user_id: int) -> dict[str, Any]:
        if self._history_error is not None:
            raise self._history_error
        return self._history.get(panel_user_id, {'total': 0, 'records': []})


class _PanelClient:
    def __init__(self, api: Any) -> None:
        self._api = api

    async def __aenter__(self) -> Any:
        return self._api

    async def __aexit__(self, *args: object) -> bool:
        return False


def _service(
    maker,
    snapshots: dict[int, tuple[datetime | None, list[str]]] | None = None,
    *,
    panel: _PanelApi | None = None,
    **kwargs,
):
    if snapshots is None:
        snapshots = {}
    api = panel if panel is not None else _PanelApi(snapshots)
    factory = lambda: _PanelClient(api)  # noqa: E731
    return ReferralConnectionService(session_factory=maker, panel_client_factory=factory, **kwargs)


async def _seed_pair(
    maker,
    *,
    anchor_created_at: datetime | None = None,
    campaign_id: int | None = None,
    referee_remnawave_id: int | None = 200,
    referrer_remnawave_id: int | None = 100,
    with_referrer_subscription: bool = True,
    referee_referred_by: int | object | None = ...,
    referrer_days: int = 30,
) -> None:
    """Create A (referrer) and B (referee) with the days-only registration anchor."""
    now = datetime.now(UTC)
    async with maker() as db:
        referrer = _user(1, remnawave_id=referrer_remnawave_id)
        referred_by = 1 if referee_referred_by is ... else referee_referred_by
        referee = _user(2, referred_by, remnawave_id=referee_remnawave_id)
        db.add_all([referrer, referee])
        if with_referrer_subscription:
            db.add(_sub(11, 1, days=referrer_days))
        db.add(_anchor(1, 2, created_at=anchor_created_at or now, campaign_id=campaign_id))
        await db.commit()


async def _count(maker, model) -> int:
    async with maker() as db:
        return int((await db.execute(select(func.count()).select_from(model))).scalar_one())


async def _events(maker) -> list[ReferralConnectionEvent]:
    async with maker() as db:
        return list((await db.execute(select(ReferralConnectionEvent))).scalars().all())


async def _connection_ledger(maker) -> list[ReferralEarning]:
    async with maker() as db:
        return list(
            (await db.execute(select(ReferralEarning).where(ReferralEarning.reason == REASON_CONNECTION_BONUS)))
            .scalars()
            .all()
        )


@pytest.mark.asyncio
async def test_fresh_referral_with_distinct_hwids_is_rewarded(monkeypatch, tmp_path):
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        connected = datetime.now(UTC) - timedelta(hours=1)
        snaps = {100: (connected, ['referrer-device']), 200: (connected, ['referee-device'])}
        await _seed_pair(maker, anchor_created_at=connected - timedelta(days=1))

        service = _service(maker, snaps)
        monkeypatch.setattr(service, '_post_commit_reward_effects', AsyncMock())

        result = await service.process_first_connection(2, source='webhook')

        assert result.status == 'rewarded'
        assert result.days_granted == 3
        assert result.referrer_id == 1

        events = await _events(maker)
        assert len(events) == 1 and events[0].status == 'rewarded'
        ledger = await _connection_ledger(maker)
        assert len(ledger) == 1 and ledger[0].days_granted == 3
        devices = await _count(maker, ReferralRewardDevice)
        assert devices == 1

        async with maker() as db:
            subscription = await db.get(Subscription, 11)
            assert subscription.end_date > datetime.now(UTC) + timedelta(days=32)


@pytest.mark.asyncio
async def test_user_without_referrer_is_not_referred_and_stores_nothing(monkeypatch, tmp_path):
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        await _seed_pair(maker, referee_referred_by=None)
        service = _service(maker, {200: (datetime.now(UTC), ['referee-device'])})

        result = await service.process_first_connection(2, source='webhook')

        assert result.status == 'not_referred'
        assert await _events(maker) == []


@pytest.mark.asyncio
async def test_self_referral_is_not_referred(monkeypatch, tmp_path):
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        await _seed_pair(maker, referee_referred_by=2)
        service = _service(maker, {200: (datetime.now(UTC), ['referee-device'])})

        result = await service.process_first_connection(2, source='webhook')

        assert result.status == 'not_referred'
        assert await _events(maker) == []


@pytest.mark.asyncio
async def test_campaign_anchor_is_not_referred(monkeypatch, tmp_path):
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        await _seed_pair(maker, campaign_id=5)
        service = _service(maker, {200: (datetime.now(UTC), ['referee-device'])})

        result = await service.process_first_connection(2, source='webhook')

        assert result.status == 'not_referred'
        assert await _events(maker) == []


@pytest.mark.asyncio
async def test_campaign_registration_after_anchor_is_not_referred(monkeypatch, tmp_path):
    """Кампания появляется ПОЗЖЕ якоря — так происходит в реальном потоке.

    Бот и кабинет вызывают реферальную регистрацию раньше бонуса кампании,
    поэтому ``anchor.campaign_id`` остаётся NULL. Исключение обязано смотреть на
    фактическую запись кампании на момент решения, иначе кампанийный реферал
    получает +3.
    """
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        await _seed_pair(maker)
        async with maker() as db:
            db.add(AdvertisingCampaign(id=7, name='C', start_parameter='c7', bonus_type='balance'))
            await db.flush()
            db.add(AdvertisingCampaignRegistration(campaign_id=7, user_id=2, bonus_type='balance'))
            await db.commit()

        service = _service(maker, {200: (datetime.now(UTC), ['referee-device'])})
        result = await service.process_first_connection(2, source='webhook')

        assert result.status == 'not_referred'
        assert await _events(maker) == []


@pytest.mark.asyncio
async def test_existing_event_is_returned_without_double_grant(monkeypatch, tmp_path):
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        await _seed_pair(maker)
        async with maker() as db:
            db.add(
                ReferralConnectionEvent(
                    referrer_id=1,
                    referee_id=2,
                    status='hwid_match',
                    checked_at=datetime.now(UTC),
                )
            )
            await db.commit()

        service = _service(maker, {200: (datetime.now(UTC), ['referee-device'])})
        result = await service.process_first_connection(2, source='webhook')

        assert result.status == 'hwid_match'
        assert await _connection_ledger(maker) == []
        assert await _count(maker, ReferralConnectionEvent) == 1


@pytest.mark.asyncio
async def test_referee_without_hwid_is_blocked(monkeypatch, tmp_path):
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        connected = datetime.now(UTC) - timedelta(hours=1)
        await _seed_pair(maker, anchor_created_at=connected - timedelta(days=1))
        service = _service(maker, {100: (None, ['referrer-device']), 200: (connected, [])})

        result = await service.process_first_connection(2, source='webhook')

        assert result.status == 'no_hwid'
        events = await _events(maker)
        assert len(events) == 1 and events[0].status == 'no_hwid'
        assert await _connection_ledger(maker) == []


@pytest.mark.asyncio
async def test_referee_hwid_matching_referrer_is_blocked(monkeypatch, tmp_path):
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        connected = datetime.now(UTC) - timedelta(hours=1)
        await _seed_pair(maker, anchor_created_at=connected - timedelta(days=1))
        service = _service(
            maker,
            {100: (None, ['shared-device']), 200: (connected, ['shared-device'])},
        )

        result = await service.process_first_connection(2, source='webhook')

        assert result.status == 'hwid_match'
        assert result.matched_hwid == 'shared-device'
        events = await _events(maker)
        assert events[0].status == 'hwid_match'
        assert await _connection_ledger(maker) == []


@pytest.mark.asyncio
async def test_referee_hwid_matching_rewarded_cluster_is_blocked(monkeypatch, tmp_path):
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        connected = datetime.now(UTC) - timedelta(hours=1)
        await _seed_pair(maker, anchor_created_at=connected - timedelta(days=1))
        async with maker() as db:
            db.add(
                ReferralRewardDevice(
                    referrer_id=1,
                    referee_id=3,
                    hwid='cluster-device',
                    source='connection',
                    rewarded=True,
                )
            )
            await db.commit()

        service = _service(
            maker,
            {100: (None, ['referrer-device']), 200: (connected, ['cluster-device'])},
        )
        result = await service.process_first_connection(2, source='webhook')

        assert result.status == 'hwid_match'
        assert result.matched_hwid == 'cluster-device'
        assert await _connection_ledger(maker) == []


@pytest.mark.asyncio
async def test_no_connection_before_expiry_is_pending(monkeypatch, tmp_path):
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        await _seed_pair(maker, anchor_created_at=datetime.now(UTC) - timedelta(days=10))
        service = _service(maker, {})

        result = await service.process_first_connection(2, source='poll')

        assert result.status == 'pending'
        assert await _events(maker) == []


@pytest.mark.asyncio
async def test_no_connection_after_expiry_is_expired(monkeypatch, tmp_path):
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        await _seed_pair(maker, anchor_created_at=datetime.now(UTC) - timedelta(days=31))
        service = _service(maker, {})

        result = await service.process_first_connection(2, source='poll')

        assert result.status == 'expired'
        events = await _events(maker)
        assert len(events) == 1 and events[0].status == 'expired'


@pytest.mark.asyncio
async def test_connection_older_than_registration_is_not_new(monkeypatch, tmp_path):
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        registered = datetime.now(UTC) - timedelta(days=5)
        await _seed_pair(maker, anchor_created_at=registered)
        service = _service(
            maker,
            {100: (None, ['referrer-device']), 200: (registered - timedelta(days=1), ['referee-device'])},
        )

        result = await service.process_first_connection(2, source='webhook')

        assert result.status == 'not_new'
        assert await _connection_ledger(maker) == []


@pytest.mark.asyncio
async def test_connection_inside_clock_skew_is_accepted(monkeypatch, tmp_path):
    """Панель и БД расходятся на секунды — легитимная пара не должна закрываться."""
    _pin_settings(monkeypatch)
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_CLOCK_SKEW_SECONDS', 60)
    async with _database(monkeypatch, tmp_path) as maker:
        registered = datetime.now(UTC) - timedelta(days=5)
        await _seed_pair(maker, anchor_created_at=registered)
        service = _service(
            maker,
            {100: (None, ['referrer-device']), 200: (registered - timedelta(seconds=30), ['referee-device'])},
        )

        result = await service.process_first_connection(2, source='webhook')

        assert result.status == 'rewarded'
        assert result.days_granted == 3


@pytest.mark.asyncio
async def test_connection_beyond_clock_skew_is_not_new(monkeypatch, tmp_path):
    """Расхождение больше допуска — это уже существующий аккаунт, не новый."""
    _pin_settings(monkeypatch)
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_CLOCK_SKEW_SECONDS', 60)
    async with _database(monkeypatch, tmp_path) as maker:
        registered = datetime.now(UTC) - timedelta(days=5)
        await _seed_pair(maker, anchor_created_at=registered)
        service = _service(
            maker,
            {100: (None, ['referrer-device']), 200: (registered - timedelta(seconds=61), ['referee-device'])},
        )

        result = await service.process_first_connection(2, source='webhook')

        assert result.status == 'not_new'


@pytest.mark.asyncio
async def test_referrer_without_eligible_subscription_gets_no_target(monkeypatch, tmp_path):
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        connected = datetime.now(UTC) - timedelta(hours=1)
        await _seed_pair(
            maker,
            anchor_created_at=connected - timedelta(days=1),
            with_referrer_subscription=False,
        )
        service = _service(
            maker,
            {100: (None, ['referrer-device']), 200: (connected, ['referee-device'])},
        )

        result = await service.process_first_connection(2, source='webhook')

        assert result.status == 'no_target'
        events = await _events(maker)
        assert events[0].status == 'no_target'
        assert await _connection_ledger(maker) == []


@pytest.mark.asyncio
async def test_twelve_days_in_window_still_awards_three(monkeypatch, tmp_path):
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        connected = datetime.now(UTC) - timedelta(hours=1)
        await _seed_pair(maker, anchor_created_at=connected - timedelta(days=1))
        async with maker() as db:
            db.add(_bonus_row(1, 3, days=12, created_at=datetime.now(UTC) - timedelta(days=2)))
            await db.commit()

        service = _service(
            maker,
            {100: (None, ['referrer-device']), 200: (connected, ['referee-device'])},
        )
        monkeypatch.setattr(service, '_post_commit_reward_effects', AsyncMock())

        result = await service.process_first_connection(2, source='webhook')

        assert result.status == 'rewarded'
        ledger = await _connection_ledger(maker)
        assert sum(row.days_granted for row in ledger) == 15


@pytest.mark.asyncio
async def test_fifteen_days_in_window_reaches_cap(monkeypatch, tmp_path):
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        connected = datetime.now(UTC) - timedelta(hours=1)
        await _seed_pair(maker, anchor_created_at=connected - timedelta(days=1))
        async with maker() as db:
            db.add(_bonus_row(1, 3, days=15, created_at=datetime.now(UTC) - timedelta(days=2)))
            await db.commit()

        service = _service(
            maker,
            {100: (None, ['referrer-device']), 200: (connected, ['referee-device'])},
        )
        result = await service.process_first_connection(2, source='webhook')

        assert result.status == 'cap_reached'
        ledger = await _connection_ledger(maker)
        assert len(ledger) == 1  # только заранее созданная строка
        assert sum(row.days_granted for row in ledger) == 15


@pytest.mark.asyncio
async def test_bonus_exactly_window_old_is_outside(monkeypatch, tmp_path):
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        await _seed_pair(maker)
        fixed_now = datetime(2026, 6, 1, 12, tzinfo=UTC)
        async with maker() as db:
            db.add(_bonus_row(1, 3, days=3, created_at=fixed_now - timedelta(days=14)))
            await db.commit()

        service = _service(maker)
        async with maker() as db:
            status = await service.get_bonus_status(db, 1, now=fixed_now)

        assert status.earned_days == 0
        assert status.can_earn is True
        assert status.next_slot_at is None


@pytest.mark.asyncio
async def test_bonus_just_inside_window_counts(monkeypatch, tmp_path):
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        await _seed_pair(maker)
        fixed_now = datetime(2026, 6, 1, 12, tzinfo=UTC)
        async with maker() as db:
            db.add(
                _bonus_row(
                    1,
                    3,
                    days=3,
                    created_at=fixed_now - timedelta(days=13, hours=23),
                )
            )
            await db.commit()

        service = _service(maker)
        async with maker() as db:
            status = await service.get_bonus_status(db, 1, now=fixed_now)

        assert status.earned_days == 3
        assert status.can_earn is True


@pytest.mark.asyncio
async def test_cap_status_reports_next_slot(monkeypatch, tmp_path):
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        await _seed_pair(maker)
        fixed_now = datetime(2026, 6, 1, 12, tzinfo=UTC)
        oldest = fixed_now - timedelta(days=13)
        async with maker() as db:
            db.add(_bonus_row(1, 3, days=12, created_at=oldest))
            db.add(_bonus_row(1, 4, days=3, created_at=fixed_now - timedelta(days=1)))
            await db.commit()

        service = _service(maker)
        async with maker() as db:
            status = await service.get_bonus_status(db, 1, now=fixed_now)

        assert status.earned_days == 15
        assert status.can_earn is False
        assert status.next_slot_at == oldest + timedelta(days=14)


@pytest.mark.asyncio
async def test_second_referee_with_twelve_days_never_exceeds_cap(monkeypatch, tmp_path):
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        connected = datetime.now(UTC) - timedelta(hours=1)
        async with maker() as db:
            db.add_all([_user(1, remnawave_id=100)])
            db.add_all(
                [
                    _user(2, 1, remnawave_id=200),
                    _user(3, 1, remnawave_id=300),
                ]
            )
            db.add(_sub(11, 1))
            db.add_all(
                [
                    _anchor(1, 2, created_at=connected - timedelta(days=1)),
                    _anchor(1, 3, created_at=connected - timedelta(days=1)),
                    _bonus_row(1, 4, days=12, created_at=datetime.now(UTC) - timedelta(days=2)),
                ]
            )
            await db.commit()

        snaps = {
            100: (None, ['referrer-device']),
            200: (connected, ['referee-two']),
            300: (connected, ['referee-three']),
        }
        service = _service(maker, snaps)
        monkeypatch.setattr(service, '_post_commit_reward_effects', AsyncMock())

        first = await service.process_first_connection(2, source='webhook')
        second = await service.process_first_connection(3, source='webhook')

        assert first.status == 'rewarded'
        assert second.status == 'cap_reached'
        ledger = await _connection_ledger(maker)
        assert sum(row.days_granted for row in ledger) <= 15


@pytest.mark.asyncio
async def test_panel_error_returns_error_and_creates_no_event(monkeypatch, tmp_path):
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        await _seed_pair(maker)

        def broken_factory():
            raise RuntimeError('panel is down')

        service = ReferralConnectionService(session_factory=maker, panel_client_factory=broken_factory)
        result = await service.process_first_connection(2, source='webhook')

        assert result.status == 'error'
        assert await _events(maker) == []


@pytest.mark.asyncio
async def test_concurrent_calls_for_same_referee_grant_once(monkeypatch, tmp_path):
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        connected = datetime.now(UTC) - timedelta(hours=1)
        await _seed_pair(maker, anchor_created_at=connected - timedelta(days=1))
        service = _service(
            maker,
            {100: (None, ['referrer-device']), 200: (connected, ['referee-device'])},
        )
        monkeypatch.setattr(service, '_post_commit_reward_effects', AsyncMock())

        await asyncio.gather(
            service.process_first_connection(2, source='webhook'),
            service.process_first_connection(2, source='poll'),
            return_exceptions=True,
        )

        events = await _events(maker)
        assert len(events) == 1
        assert events[0].status == 'rewarded'
        ledger = await _connection_ledger(maker)
        assert len(ledger) == 1
        assert sum(row.days_granted for row in ledger) == 3


async def _ok_sync(self, db, subscription):
    return object()


@pytest.mark.asyncio
async def test_referrer_push_text(monkeypatch):
    """Пуш не должен обещать «к VPN»: друг мог подключиться и не к VPN-клиенту."""
    captured: dict[str, Any] = {}

    async def fake_send(bot, telegram_id, message, **kwargs):
        captured['message'] = message

    import app.services.referral_service as referral_service_module

    monkeypatch.setattr(referral_service_module, 'send_referral_notification', fake_send)

    service = ReferralConnectionService()
    await service._notify_referrer(referrer=SimpleNamespace(telegram_id=1001), days=3, bot=object())

    assert 'Друг подключился' in captured['message']
    assert 'к VPN' not in captured['message']
    assert 'Ваша подписка продлена на <b>3 дня</b>.' in captured['message']
    assert 'Получите ещё' not in captured['message']


@pytest.mark.asyncio
async def test_referrer_push_offers_remaining_purchase_days(monkeypatch):
    """В №7 остаток за первую покупку считается от фактически выданного аванса."""
    captured: dict[str, Any] = {}

    async def fake_send(bot, telegram_id, message, **kwargs):
        captured['message'] = message

    import app.services.referral_service as referral_service_module

    monkeypatch.setattr(referral_service_module, 'send_referral_notification', fake_send)

    service = ReferralConnectionService()
    await service._notify_referrer(
        referrer=SimpleNamespace(telegram_id=1001),
        days=3,
        bot=object(),
        remaining_days=7,
    )

    assert 'Получите ещё <b>7 дней</b>, когда друг впервые оплатит подписку от 30 дней.' in captured['message']


@pytest.mark.asyncio
async def test_post_commit_computes_remaining_days_after_advance(monkeypatch, tmp_path):
    """№7 показывает остаток до цели, а не предполагаемый максимум."""
    _pin_settings(monkeypatch)
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_PURCHASE_REFERRER_DAYS', 10)
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_BONUS_DAYS', 3)
    async with _database(monkeypatch, tmp_path) as maker:
        await _seed_pair(maker)
        now = datetime.now(UTC)
        async with maker() as db:
            db.add(_bonus_row(1, 2, days=3, created_at=now))
            await db.commit()
        service = _service(maker)
        notify = AsyncMock()
        monkeypatch.setattr(service, '_notify_referrer', notify)
        monkeypatch.setattr(SubscriptionService, 'sync_remnawave_user', _ok_sync)
        monkeypatch.setattr(lava_module, 'shift_lava_next_charge_after_manual_extension', AsyncMock())

        await service._post_commit_reward_effects(
            referrer_id=1,
            subscription_id=11,
            days=3,
            referee_id=2,
            bot=object(),
        )

        notify.assert_awaited_once()
        assert notify.await_args.kwargs['days'] == 3
        assert notify.await_args.kwargs['remaining_days'] == 7


@pytest.mark.asyncio
async def test_post_commit_without_remainder_has_no_purchase_line(monkeypatch, tmp_path):
    _pin_settings(monkeypatch)
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_PURCHASE_REFERRER_DAYS', 0)
    async with _database(monkeypatch, tmp_path) as maker:
        await _seed_pair(maker)
        service = _service(maker)
        notify = AsyncMock()
        monkeypatch.setattr(service, '_notify_referrer', notify)
        monkeypatch.setattr(SubscriptionService, 'sync_remnawave_user', _ok_sync)
        monkeypatch.setattr(lava_module, 'shift_lava_next_charge_after_manual_extension', AsyncMock())

        await service._post_commit_reward_effects(
            referrer_id=1,
            subscription_id=11,
            days=3,
            referee_id=2,
            bot=object(),
        )

        notify.assert_awaited_once()
        assert notify.await_args.kwargs['remaining_days'] == 0


@pytest.mark.asyncio
async def test_post_commit_with_used_first_purchase_marker_does_not_promise_remainder(monkeypatch, tmp_path):
    """Короткая покупка уже сожгла маркер: остаток за покупку не появится."""
    _pin_settings(monkeypatch)
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_PURCHASE_REFERRER_DAYS', 10)
    async with _database(monkeypatch, tmp_path) as maker:
        await _seed_pair(maker)
        now = datetime.now(UTC)
        async with maker() as db:
            db.add(
                ReferralEarning(
                    user_id=2,
                    referral_id=1,
                    amount_kopeks=0,
                    reason=REASON_FIRST_PURCHASE_REGISTERED,
                    reward_type=ReferralRewardType.DAYS.value,
                    level=1,
                    days_granted=0,
                    created_at=now,
                )
            )
            await db.commit()
        service = _service(maker)
        notify = AsyncMock()
        monkeypatch.setattr(service, '_notify_referrer', notify)
        monkeypatch.setattr(SubscriptionService, 'sync_remnawave_user', _ok_sync)
        monkeypatch.setattr(lava_module, 'shift_lava_next_charge_after_manual_extension', AsyncMock())

        await service._post_commit_reward_effects(
            referrer_id=1,
            subscription_id=11,
            days=3,
            referee_id=2,
            bot=object(),
        )

        notify.assert_awaited_once()
        assert notify.await_args.kwargs['days'] == 3
        assert notify.await_args.kwargs['remaining_days'] == 0


@pytest.mark.asyncio
async def test_panel_sync_failure_enqueues_retry(monkeypatch, tmp_path):
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        await _seed_pair(maker)
        notification = AsyncMock()
        service = _service(maker, notifier=notification)
        enqueue = MagicMock()

        async def failing_sync(self, db, subscription):
            raise RuntimeError('panel down')

        monkeypatch.setattr(SubscriptionService, 'sync_remnawave_user', failing_sync)
        monkeypatch.setattr(lava_module, 'shift_lava_next_charge_after_manual_extension', AsyncMock())
        monkeypatch.setattr(remnawave_retry_queue, 'enqueue', enqueue)

        await service._post_commit_reward_effects(referrer_id=1, subscription_id=11, days=3, bot=object())

        enqueue.assert_called_once_with(subscription_id=11, user_id=1, action='update')


@pytest.mark.asyncio
async def test_sync_failure_does_not_prevent_lava_or_notification(monkeypatch, tmp_path):
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        await _seed_pair(maker)
        notification = AsyncMock()
        service = _service(maker, notifier=notification)
        lava = AsyncMock()

        async def failing_sync(self, db, subscription):
            raise RuntimeError('panel down')

        monkeypatch.setattr(SubscriptionService, 'sync_remnawave_user', failing_sync)
        monkeypatch.setattr(lava_module, 'shift_lava_next_charge_after_manual_extension', lava)
        monkeypatch.setattr(remnawave_retry_queue, 'enqueue', MagicMock())

        await service._post_commit_reward_effects(referrer_id=1, subscription_id=11, days=3, bot=object())

        assert lava.await_count == 1
        notification.assert_awaited_once()


@pytest.mark.asyncio
async def test_lava_failure_does_not_prevent_notification(monkeypatch, tmp_path):
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        await _seed_pair(maker)
        notification = AsyncMock()
        service = _service(maker, notifier=notification)

        async def failing_lava(db, subscription_id, days):
            raise RuntimeError('lava down')

        monkeypatch.setattr(SubscriptionService, 'sync_remnawave_user', _ok_sync)
        monkeypatch.setattr(lava_module, 'shift_lava_next_charge_after_manual_extension', failing_lava)

        await service._post_commit_reward_effects(referrer_id=1, subscription_id=11, days=3, bot=object())

        notification.assert_awaited_once()


@pytest.mark.asyncio
async def test_notification_failure_keeps_committed_rows(monkeypatch, tmp_path):
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        connected = datetime.now(UTC) - timedelta(hours=1)
        await _seed_pair(maker, anchor_created_at=connected - timedelta(days=1))

        async def failing_notifier(**kwargs):
            raise RuntimeError('telegram down')

        service = _service(
            maker,
            {100: (None, ['referrer-device']), 200: (connected, ['referee-device'])},
            notifier=failing_notifier,
        )
        monkeypatch.setattr(SubscriptionService, 'sync_remnawave_user', _ok_sync)
        monkeypatch.setattr(lava_module, 'shift_lava_next_charge_after_manual_extension', AsyncMock())

        result = await service.process_first_connection(2, source='webhook')

        assert result.status == 'rewarded'
        events = await _events(maker)
        assert len(events) == 1 and events[0].status == 'rewarded'
        ledger = await _connection_ledger(maker)
        assert len(ledger) == 1 and ledger[0].days_granted == 3
        assert await _count(maker, ReferralRewardDevice) == 1
        async with maker() as db:
            subscription = await db.get(Subscription, 11)
            assert subscription.end_date > datetime.now(UTC) + timedelta(days=32)


@pytest.mark.asyncio
async def test_notifier_receives_usable_user_after_session_closes(monkeypatch, tmp_path):
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        connected = datetime.now(UTC) - timedelta(hours=1)
        await _seed_pair(maker, anchor_created_at=connected - timedelta(days=1))
        captured: dict[str, Any] = {}

        async def capture(*, referrer, days, bot):
            captured['referrer'] = referrer
            captured['days'] = days

        service = _service(
            maker,
            {100: (None, ['referrer-device']), 200: (connected, ['referee-device'])},
            notifier=capture,
        )
        monkeypatch.setattr(SubscriptionService, 'sync_remnawave_user', _ok_sync)
        monkeypatch.setattr(lava_module, 'shift_lava_next_charge_after_manual_extension', AsyncMock())

        result = await service.process_first_connection(2, source='webhook')

        assert result.status == 'rewarded'
        assert captured['days'] == 3
        assert captured['referrer'].telegram_id == 1001
        assert captured['referrer'].language == 'ru'


@pytest.mark.asyncio
async def test_first_purchase_device_blocks_connection_bonus_for_new_account(monkeypatch, tmp_path):
    """REGRESSION: устройство, уже принёсшее +10 за покупку, блокирует +3.

    ``ReferralRewardDevice`` пишется и бонусом за подключение, и бонусом за
    первую покупку. Второй аккаунт на том же девайсе не должен получить +3.
    """
    import app.database.database as database_module
    import app.services.remnawave_service as remnawave_module

    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        connected = datetime.now(UTC) - timedelta(hours=1)
        async with maker() as db:
            db.add_all(
                [
                    _user(1, remnawave_id=100),
                    _user(2, 1, remnawave_id=200),
                    _user(3, 1, remnawave_id=300),
                    _sub(11, 1),
                ]
            )
            await db.flush()
            db.add_all(
                [
                    _anchor(1, 2, created_at=connected - timedelta(days=2)),
                    _anchor(1, 3, created_at=connected - timedelta(days=1)),
                ]
            )
            await db.commit()

        class _Api:
            async def get_user_devices_all(self, panel_user_id: int):
                return {'devices': [{'hwid': 'shared-device'}] if panel_user_id == 200 else []}

        class _Client:
            async def __aenter__(self):
                return _Api()

            async def __aexit__(self, *args):
                return False

        monkeypatch.setattr(database_module, 'AsyncSessionLocal', maker)
        monkeypatch.setattr(
            remnawave_module,
            'RemnaWaveService',
            lambda: type('S', (), {'get_api_client': staticmethod(lambda: _Client())})(),
        )

        from app.services.referral_purchase_service import (
            FirstPurchaseResult,
            record_first_purchase_reward_devices,
        )

        created = await record_first_purchase_reward_devices(
            FirstPurchaseResult(status='rewarded', referee_id=2, referrer_id=1, referee_days=10, referrer_days=10)
        )
        assert created == 1

        service = _service(
            maker,
            {100: (None, []), 200: (connected, ['shared-device']), 300: (connected, ['shared-device'])},
        )
        monkeypatch.setattr(service, '_post_commit_reward_effects', AsyncMock())

        result = await service.process_first_connection(3, source='webhook')

        assert result.status == 'hwid_match'
        assert result.matched_hwid == 'shared-device'
        assert await _connection_ledger(maker) == []


# ------------------------------------------------- device fingerprint storage

_DEVICE_SEQ = [0]

_FINGERPRINT_DEVICE: dict[str, Any] = {
    'hwid': 'referee-hwid-1',
    'platform': 'Android',
    'deviceModel': 'Pixel 8',
    'osVersion': '15',
    'userAgent': 'Happ/4.7.1',
}

_LATEST_IP_HISTORY: list[dict[str, Any]] = [
    {'requestAt': '2026-12-01T10:00:00Z', 'requestIp': '10.0.0.1'},
    {'requestAt': '2026-12-05T10:00:00Z', 'requestIp': '10.0.0.2'},
]


async def _add_rewarded_device(
    maker,
    *,
    referee_id: int,
    hwid: str,
    platform: str | None = None,
    device_model: str | None = None,
    os_version: str | None = None,
    request_ip: str | None = None,
    rewarded: bool = True,
    referrer_id: int = 1,
) -> None:
    async with maker() as db:
        db.add(
            ReferralRewardDevice(
                referrer_id=referrer_id,
                referee_id=referee_id,
                hwid=hwid,
                source='connection',
                rewarded=rewarded,
                platform=platform,
                device_model=device_model,
                os_version=os_version,
                request_ip=request_ip,
            )
        )
        await db.commit()


async def _rewarded_devices(maker) -> list[ReferralRewardDevice]:
    async with maker() as db:
        return list((await db.execute(select(ReferralRewardDevice))).scalars().all())


@pytest.mark.asyncio
async def test_reward_device_row_stores_fingerprint(monkeypatch, tmp_path):
    """Строка награды несёт отпечаток и IP — иначе расследование невозможно."""
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        connected = datetime.now(UTC) - timedelta(hours=1)
        await _seed_pair(maker, anchor_created_at=connected - timedelta(days=1))
        panel = _PanelApi(
            {100: (None, ['referrer-device']), 200: (connected, ['referee-hwid-1'])},
            devices={200: [dict(_FINGERPRINT_DEVICE)]},
            history={200: {'records': list(_LATEST_IP_HISTORY)}},
        )
        service = _service(maker, panel=panel)
        monkeypatch.setattr(service, '_post_commit_reward_effects', AsyncMock())

        result = await service.process_first_connection(2, source='webhook')

        assert result.status == 'rewarded'
        async with maker() as db:
            row = (await db.execute(select(ReferralRewardDevice))).scalars().one()
        assert row.platform == 'Android'
        assert row.device_model == 'Pixel 8'
        assert row.os_version == '15'
        assert row.user_agent == 'Happ/4.7.1'
        assert row.request_ip == '10.0.0.2'


@pytest.mark.asyncio
async def test_reward_device_row_keeps_nulls_when_panel_has_no_fingerprint(monkeypatch, tmp_path):
    """Панель отдала только HWID — колонки остаются NULL, а не пустыми строками."""
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        connected = datetime.now(UTC) - timedelta(hours=1)
        await _seed_pair(maker, anchor_created_at=connected - timedelta(days=1))
        service = _service(
            maker,
            {100: (None, ['referrer-device']), 200: (connected, ['referee-device'])},
        )
        monkeypatch.setattr(service, '_post_commit_reward_effects', AsyncMock())

        result = await service.process_first_connection(2, source='webhook')

        assert result.status == 'rewarded'
        row = (await _rewarded_devices(maker))[0]
        assert row.request_ip is None
        assert row.platform is None
        assert row.device_model is None
        assert row.os_version is None
        assert row.user_agent is None


@pytest.mark.asyncio
async def test_history_failure_still_rewards_without_ip(monkeypatch, tmp_path):
    """История запросов — обогащение: её сбой не откладывает награду."""
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        connected = datetime.now(UTC) - timedelta(hours=1)
        await _seed_pair(maker, anchor_created_at=connected - timedelta(days=1))
        panel = _PanelApi(
            {100: (None, ['referrer-device']), 200: (connected, ['referee-hwid-1'])},
            devices={200: [dict(_FINGERPRINT_DEVICE)]},
            history_error=RuntimeError('history endpoint is down'),
        )
        service = _service(maker, panel=panel)
        monkeypatch.setattr(service, '_post_commit_reward_effects', AsyncMock())

        result = await service.process_first_connection(2, source='webhook')

        assert result.status == 'rewarded'
        row = (await _rewarded_devices(maker))[0]
        assert row.request_ip is None
        assert row.platform == 'Android'


@pytest.mark.asyncio
async def test_first_purchase_rows_keep_fingerprint_columns_null(monkeypatch, tmp_path):
    """+10 за первую покупку идёт своим путём и отпечаток не собирает."""
    import app.database.database as database_module
    import app.services.remnawave_service as remnawave_module

    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        async with maker() as db:
            db.add_all([_user(1, remnawave_id=100), _user(2, 1, remnawave_id=200)])
            await db.commit()

        class _Api:
            async def get_user_devices_all(self, panel_user_id: int):
                return {'devices': [{'hwid': 'purchase-device', 'platform': 'Android'}]}

        class _Client:
            async def __aenter__(self):
                return _Api()

            async def __aexit__(self, *args):
                return False

        monkeypatch.setattr(database_module, 'AsyncSessionLocal', maker)
        monkeypatch.setattr(
            remnawave_module,
            'RemnaWaveService',
            lambda: type('S', (), {'get_api_client': staticmethod(lambda: _Client())})(),
        )

        from app.services.referral_purchase_service import (
            FirstPurchaseResult,
            record_first_purchase_reward_devices,
        )

        created = await record_first_purchase_reward_devices(
            FirstPurchaseResult(status='rewarded', referee_id=2, referrer_id=1, referee_days=10, referrer_days=10)
        )
        assert created == 1

        row = (await _rewarded_devices(maker))[0]
        assert row.source == 'first_purchase'
        assert row.platform is None
        assert row.request_ip is None
        assert row.user_agent is None


def _enable_admin_notifications(monkeypatch) -> None:
    """Админ-чат «настроен»: без этого сервис уведомлений тихо выключается."""
    monkeypatch.setattr(settings, 'ADMIN_NOTIFICATIONS_ENABLED', True)
    monkeypatch.setattr(settings, 'ADMIN_NOTIFICATIONS_CHAT_ID', '1')


async def _seed_two_referees(maker, *, connected: datetime) -> None:
    """A с двумя рефералами: B уже награждён, C подключается сейчас."""
    async with maker() as db:
        db.add_all(
            [
                _user(1, remnawave_id=100),
                _user(2, 1, remnawave_id=200),
                _user(5, 1, remnawave_id=500),
                _sub(11, 1),
            ]
        )
        await db.flush()
        db.add_all(
            [
                _anchor(1, 2, created_at=connected - timedelta(days=5)),
                _anchor(1, 5, created_at=connected - timedelta(days=1)),
            ]
        )
        await db.commit()


async def _seed_rewarded_device(maker, *, referee_id: int, **fingerprint) -> None:
    """Уже награждённое устройство реферала — источник сигналов пересечения.

    HWID уникален в паре (referee_id, hwid, source): несколько устройств у
    одного реферала должны получать разные HWID, иначе INSERT падает.
    """
    _DEVICE_SEQ[0] += 1
    async with maker() as db:
        db.add(
            ReferralRewardDevice(
                referrer_id=fingerprint.get('referrer_id', 1),
                referee_id=referee_id,
                hwid=f'old-device-{referee_id}-{_DEVICE_SEQ[0]}',
                source='connection',
                rewarded=fingerprint.get('rewarded', True),
                platform=fingerprint.get('platform'),
                device_model=fingerprint.get('device_model'),
                os_version=fingerprint.get('os_version'),
                request_ip=fingerprint.get('request_ip'),
            )
        )
        await db.commit()


def _panel_with_device(
    snapshots: dict[int, tuple[datetime | None, list[str]]],
    *new_devices: dict[str, Any],
) -> _PanelApi:
    """Новые устройства вешаются на последний панельный id в ``snapshots``.

    ``ip`` — не поле панели, а сокращение для записи в истории запросов.
    """
    new_panel_id = max(snapshots)
    history: dict[int, dict[str, Any]] = {}
    for device in new_devices:
        ip = device.pop('ip', None)
        if ip:
            history[new_panel_id] = {'records': [{'requestAt': '2026-12-05T10:00:00Z', 'requestIp': ip}]}
    return _PanelApi(snapshots, devices={new_panel_id: list(new_devices)}, history=history)


def _snapshot(**fields: Any) -> PanelDeviceSnapshot:
    values: dict[str, Any] = {
        'hwid': 'new',
        'platform': None,
        'device_model': None,
        'os_version': None,
        'user_agent': None,
        'request_ip': None,
    }
    values.update(fields)
    return PanelDeviceSnapshot(**values)


@pytest.mark.asyncio
async def test_fingerprint_match_notifies_admins_and_still_rewards(monkeypatch, tmp_path):
    """Совпадение отпечатка — сигнал админам: +3 всё равно выдаются."""
    import app.services.admin_notification_service as notifications_module

    _pin_settings(monkeypatch)
    _enable_admin_notifications(monkeypatch)
    send = AsyncMock()
    monkeypatch.setattr(notifications_module.AdminNotificationService, 'send_admin_notification', send)

    async with _database(monkeypatch, tmp_path) as maker:
        connected = datetime.now(UTC) - timedelta(hours=1)
        await _seed_two_referees(maker, connected=connected)
        await _seed_rewarded_device(
            maker,
            referee_id=2,
            platform='Android',
            device_model='Pixel 8',
            os_version='15',
            request_ip='10.0.0.2',
        )
        panel = _panel_with_device(
            {100: (None, ['referrer-device']), 500: (connected, [])},
            {'hwid': 'new-device', 'platform': 'Android', 'deviceModel': 'Pixel 8', 'osVersion': '15'},
        )
        service = _service(maker, panel=panel)
        monkeypatch.setattr(service, '_post_commit_reward_effects', AsyncMock())

        result = await service.process_first_connection(5, source='webhook', bot=object())

        assert result.status == 'rewarded'
        assert result.days_granted == 3
        assert len(await _connection_ledger(maker)) == 1
        send.assert_awaited_once()
        text = send.await_args.args[0]
        assert 'Совпадение устройства' in text
        assert '<code>1</code>' in text  # пригласивший
        assert '<code>5</code>' in text  # новый реферал
        assert send.await_args.kwargs['category'] is notifications_module.NotificationCategory.PARTNERS


@pytest.mark.asyncio
async def test_ip_match_alone_is_enough_for_a_notification(monkeypatch, tmp_path):
    import app.services.admin_notification_service as notifications_module

    _pin_settings(monkeypatch)
    _enable_admin_notifications(monkeypatch)
    send = AsyncMock()
    monkeypatch.setattr(notifications_module.AdminNotificationService, 'send_admin_notification', send)

    async with _database(monkeypatch, tmp_path) as maker:
        connected = datetime.now(UTC) - timedelta(hours=1)
        await _seed_two_referees(maker, connected=connected)
        await _seed_rewarded_device(maker, referee_id=2, request_ip='10.0.0.2')
        panel = _panel_with_device(
            {100: (None, ['referrer-device']), 500: (connected, [])},
            {'hwid': 'new-device', 'ip': '10.0.0.2'},
        )
        service = _service(maker, panel=panel)
        monkeypatch.setattr(service, '_post_commit_reward_effects', AsyncMock())

        result = await service.process_first_connection(5, source='webhook', bot=object())

        assert result.status == 'rewarded'
        send.assert_awaited_once()
        assert 'IP' in send.await_args.args[0]


@pytest.mark.asyncio
async def test_notification_never_leaks_user_agent(monkeypatch, tmp_path):
    import app.services.admin_notification_service as notifications_module

    _pin_settings(monkeypatch)
    _enable_admin_notifications(monkeypatch)
    send = AsyncMock()
    monkeypatch.setattr(notifications_module.AdminNotificationService, 'send_admin_notification', send)

    async with _database(monkeypatch, tmp_path) as maker:
        connected = datetime.now(UTC) - timedelta(hours=1)
        await _seed_two_referees(maker, connected=connected)
        await _seed_rewarded_device(
            maker,
            referee_id=2,
            platform='Android',
            device_model='Pixel 8',
            os_version='15',
        )
        panel = _panel_with_device(
            {100: (None, ['referrer-device']), 500: (connected, [])},
            {
                'hwid': 'new-device',
                'platform': 'Android',
                'deviceModel': 'Pixel 8',
                'osVersion': '15',
                'userAgent': 'Happ/4.7.1 <script>alert(1)</script>',
            },
        )
        service = _service(maker, panel=panel)
        monkeypatch.setattr(service, '_post_commit_reward_effects', AsyncMock())

        await service.process_first_connection(5, source='webhook', bot=object())

        send.assert_awaited_once()
        text = send.await_args.args[0]
        assert 'Happ' not in text
        assert '<script>' not in text


@pytest.mark.asyncio
async def test_no_notification_for_a_different_fingerprint(monkeypatch, tmp_path):
    import app.services.admin_notification_service as notifications_module

    _pin_settings(monkeypatch)
    _enable_admin_notifications(monkeypatch)
    send = AsyncMock()
    monkeypatch.setattr(notifications_module.AdminNotificationService, 'send_admin_notification', send)

    async with _database(monkeypatch, tmp_path) as maker:
        connected = datetime.now(UTC) - timedelta(hours=1)
        await _seed_two_referees(maker, connected=connected)
        await _seed_rewarded_device(
            maker,
            referee_id=2,
            platform='Android',
            device_model='Pixel 8',
            os_version='15',
            request_ip='10.0.0.2',
        )
        panel = _panel_with_device(
            {100: (None, ['referrer-device']), 500: (connected, [])},
            {'hwid': 'new-device', 'platform': 'iOS', 'deviceModel': 'iPhone 15', 'osVersion': '18', 'ip': '10.0.0.3'},
        )
        service = _service(maker, panel=panel)
        monkeypatch.setattr(service, '_post_commit_reward_effects', AsyncMock())

        result = await service.process_first_connection(5, source='webhook', bot=object())

        assert result.status == 'rewarded'
        send.assert_not_awaited()


@pytest.mark.asyncio
async def test_notification_failure_does_not_turn_reward_into_error(monkeypatch, tmp_path):
    """Админ-чат упал — награда и терминальный статус уже записаны."""
    import app.services.admin_notification_service as notifications_module

    _pin_settings(monkeypatch)
    _enable_admin_notifications(monkeypatch)
    monkeypatch.setattr(
        notifications_module.AdminNotificationService,
        'send_admin_notification',
        AsyncMock(side_effect=RuntimeError('telegram down')),
    )

    async with _database(monkeypatch, tmp_path) as maker:
        connected = datetime.now(UTC) - timedelta(hours=1)
        await _seed_two_referees(maker, connected=connected)
        await _seed_rewarded_device(
            maker,
            referee_id=2,
            platform='Android',
            device_model='Pixel 8',
            os_version='15',
        )
        panel = _panel_with_device(
            {100: (None, ['referrer-device']), 500: (connected, [])},
            {'hwid': 'new-device', 'platform': 'Android', 'deviceModel': 'Pixel 8', 'osVersion': '15'},
        )
        service = _service(maker, panel=panel)
        monkeypatch.setattr(service, '_post_commit_reward_effects', AsyncMock())

        result = await service.process_first_connection(5, source='webhook', bot=object())

        assert result.status == 'rewarded'
        events = await _events(maker)
        assert [(event.referee_id, event.status) for event in events] == [(5, 'rewarded')]
        assert len(await _connection_ledger(maker)) == 1


@pytest.mark.asyncio
async def test_disabled_partners_category_silences_the_notification(monkeypatch, tmp_path):
    import app.services.admin_notification_service as notifications_module

    _pin_settings(monkeypatch)
    _enable_admin_notifications(monkeypatch)
    monkeypatch.setattr(settings, 'ADMIN_NOTIFICATIONS_PARTNERS_ENABLED', False)
    send = AsyncMock()
    monkeypatch.setattr(notifications_module.AdminNotificationService, 'send_admin_notification', send)

    async with _database(monkeypatch, tmp_path) as maker:
        connected = datetime.now(UTC) - timedelta(hours=1)
        await _seed_two_referees(maker, connected=connected)
        await _seed_rewarded_device(
            maker,
            referee_id=2,
            platform='Android',
            device_model='Pixel 8',
            os_version='15',
        )
        panel = _panel_with_device(
            {100: (None, ['referrer-device']), 500: (connected, [])},
            {'hwid': 'new-device', 'platform': 'Android', 'deviceModel': 'Pixel 8', 'osVersion': '15'},
        )
        service = _service(maker, panel=panel)
        monkeypatch.setattr(service, '_post_commit_reward_effects', AsyncMock())

        result = await service.process_first_connection(5, source='webhook', bot=object())

        assert result.status == 'rewarded'
        send.assert_not_awaited()


@pytest.mark.asyncio
async def test_empty_values_never_match(monkeypatch, tmp_path):
    """``None`` на обеих сторонах — «неизвестно», а не «совпало»."""
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        async with maker() as db:
            db.add_all([_user(1), _user(2, 1), _user(3, 1)])
            await db.commit()
        await _seed_rewarded_device(maker, referee_id=2)

        service = _service(maker)
        async with maker() as db:
            matches = await service._find_fingerprint_matches(
                referrer_id=1,
                referee_id=3,
                devices=[_snapshot()],
            )

        assert matches == []


@pytest.mark.asyncio
async def test_partial_fingerprint_never_matches(monkeypatch, tmp_path):
    """Отпечаток — все три поля: совпадения двух из трёх недостаточно."""
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        async with maker() as db:
            db.add_all([_user(1), _user(2, 1), _user(3, 1)])
            await db.commit()
        await _seed_rewarded_device(maker, referee_id=2, platform='Android', device_model='Pixel 8')
        await _seed_rewarded_device(maker, referee_id=2, platform='Android', os_version='15')

        service = _service(maker)
        async with maker() as db:
            matches = await service._find_fingerprint_matches(
                referrer_id=1,
                referee_id=3,
                devices=[_snapshot(platform='Android', device_model='Pixel 8', os_version='15')],
            )

        assert matches == []


@pytest.mark.asyncio
async def test_other_referrers_referee_is_not_a_match(monkeypatch, tmp_path):
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        async with maker() as db:
            db.add_all([_user(1), _user(2, 1), _user(3, 1), _user(4, 1)])
            await db.commit()
        await _seed_rewarded_device(
            maker,
            referee_id=4,
            referrer_id=2,
            platform='Android',
            device_model='Pixel 8',
            os_version='15',
            request_ip='10.0.0.2',
        )

        service = _service(maker)
        async with maker() as db:
            matches = await service._find_fingerprint_matches(
                referrer_id=1,
                referee_id=3,
                devices=[_snapshot(platform='Android', device_model='Pixel 8', os_version='15', request_ip='10.0.0.2')],
            )

        assert matches == []


@pytest.mark.asyncio
async def test_current_referee_is_excluded_from_matches(monkeypatch, tmp_path):
    """Своя же строка не считается пересечением: иначе сигнал был бы вечным."""
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        async with maker() as db:
            db.add_all([_user(1), _user(2, 1)])
            await db.commit()
        await _seed_rewarded_device(
            maker,
            referee_id=2,
            platform='Android',
            device_model='Pixel 8',
            os_version='15',
            request_ip='10.0.0.2',
        )

        service = _service(maker)
        async with maker() as db:
            matches = await service._find_fingerprint_matches(
                referrer_id=1,
                referee_id=2,
                devices=[_snapshot(platform='Android', device_model='Pixel 8', os_version='15', request_ip='10.0.0.2')],
            )

        assert matches == []


@pytest.mark.asyncio
async def test_unrewarded_rows_are_not_matched(monkeypatch, tmp_path):
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        async with maker() as db:
            db.add_all([_user(1), _user(2, 1), _user(3, 1)])
            await db.commit()
        await _seed_rewarded_device(
            maker,
            referee_id=2,
            platform='Android',
            device_model='Pixel 8',
            os_version='15',
            rewarded=False,
        )

        service = _service(maker)
        async with maker() as db:
            matches = await service._find_fingerprint_matches(
                referrer_id=1,
                referee_id=3,
                devices=[_snapshot(platform='Android', device_model='Pixel 8', os_version='15')],
            )

        assert matches == []


@pytest.mark.asyncio
async def test_no_devices_make_no_query(monkeypatch, tmp_path):
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        service = _service(maker)
        matches = await service._find_fingerprint_matches(referrer_id=1, referee_id=2, devices=[])
        assert matches == []


@pytest.mark.asyncio
async def test_both_signals_are_reported_separately(monkeypatch, tmp_path):
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        async with maker() as db:
            db.add_all([_user(1), _user(2, 1), _user(3, 1)])
            await db.commit()
        await _seed_rewarded_device(
            maker,
            referee_id=2,
            platform='Android',
            device_model='Pixel 8',
            os_version='15',
            request_ip='10.0.0.2',
        )

        service = _service(maker)
        async with maker() as db:
            matches = await service._find_fingerprint_matches(
                referrer_id=1,
                referee_id=3,
                devices=[_snapshot(platform='Android', device_model='Pixel 8', os_version='15', request_ip='10.0.0.2')],
            )

        assert set(matches) == {(2, 'ip'), (2, 'fingerprint')}


@pytest.mark.asyncio
async def test_matcher_failure_does_not_break_the_reward(monkeypatch, tmp_path):
    """Сбой аудита не имеет права отменить награду.

    На PostgreSQL упавший запрос переводит транзакцию в ``aborted``, после чего
    в ней падает всё: лок, чтение лимита, начисление дней. Матчер поэтому читает
    в собственной сессии — проверяем, что награда всё равно выдана, а третья
    сторона получила только предупреждение.
    """
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        await _seed_two_referees(maker, connected=datetime.now(UTC))
        panel = _panel_with_device(
            {100: (None, ['referrer-device']), 500: (datetime.now(UTC), [])},
            {'hwid': 'new-device', 'platform': 'Android', 'deviceModel': 'Pixel 8', 'osVersion': '15'},
        )
        service = _service(maker, panel=panel)
        monkeypatch.setattr(service, '_post_commit_reward_effects', AsyncMock())

        async def failing_matcher(**_kwargs):
            raise RuntimeError('audit query failed')

        monkeypatch.setattr(service, '_find_fingerprint_matches', failing_matcher)
        notify = AsyncMock()
        monkeypatch.setattr(service, '_notify_fingerprint_matches', notify)

        result = await service.process_first_connection(5, source='webhook', bot=object())

        assert result.status == 'rewarded'
        assert result.days_granted == 3
        assert len(await _connection_ledger(maker)) == 1
        notify.assert_not_awaited()


@pytest.mark.asyncio
async def test_matcher_reads_in_its_own_session(monkeypatch, tmp_path):
    """Матчер не должен видеть незакоммиченные строки вызывающей транзакции.

    Проверяем именно изоляцию: матчер открывает свою сессию, поэтому награда,
    добавленная, но не закоммиченная в родительской сессии, ему не видна.
    """
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        async with maker() as db:
            db.add_all([_user(1), _user(2, 1), _user(3, 1)])
            await db.commit()
        await _seed_rewarded_device(
            maker,
            referee_id=2,
            platform='Android',
            device_model='Pixel 8',
            os_version='15',
            request_ip='10.0.0.2',
        )

        service = _service(maker)
        async with maker() as db:
            matches = await service._find_fingerprint_matches(
                referrer_id=1,
                referee_id=3,
                devices=[_snapshot(platform='Android', device_model='Pixel 8', os_version='15')],
            )
            # Сессия вызывающего кода остаётся рабочей: запрос матчера её не тронул.
            assert (await db.execute(select(func.count()).select_from(ReferralRewardDevice))).scalar_one() == 1

        assert matches == [(2, 'fingerprint')]


@pytest.mark.asyncio
async def test_no_fingerprint_means_no_query(monkeypatch, tmp_path):
    """Без отпечатка и IP матчер не ходит в базу вовсе."""
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        service = _service(maker)
        assert await service._find_fingerprint_matches(referrer_id=1, referee_id=3, devices=[_snapshot()]) == []
