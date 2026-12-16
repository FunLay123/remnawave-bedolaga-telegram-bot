"""Общий бонус пригласившему за одного друга: подключение + первая покупка.

Подключение платит аванс, первая покупка — остаток до настроенной награды.
Проверяются оба порядка, повтор, выключенная покупка и гонка двух путей.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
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
from app.services.referral_connection_service import ReferralConnectionService
from app.services.referral_purchase_service import (
    get_referrer_pair_days,
    lock_referral_pair,
    pair_reward_guard,
    register_first_purchase,
)
from app.services.referral_reward_service import (
    REASON_CONNECTION_BONUS,
    REASON_FIRST_PURCHASE,
    REASON_FIRST_PURCHASE_REFEREE,
    REASON_FIRST_PURCHASE_REGISTERED,
    REASON_REGISTRATION_DAYS_ONLY,
)
from tests.fixtures.sqlite_memory import ensure_real_aiosqlite


TABLES = list(Base.metadata.sorted_tables)


def _pin_settings(
    monkeypatch,
    *,
    connection_days: int = 3,
    referrer_days: int = 10,
    referee_days: int = 10,
) -> None:
    monkeypatch.setattr(settings, 'REFERRAL_PROGRAM_ENABLED', True)
    monkeypatch.setattr(settings, 'REFERRAL_REWARD_SCHEME', 'days_only')
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_BONUS_DAYS', connection_days)
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_WINDOW_DAYS', 14)
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_CAP_DAYS', 15)
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_EXPIRY_DAYS', 30)
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_REQUIRE_HWID', True)
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_CLOCK_SKEW_SECONDS', 60)
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_PURCHASE_BONUS_DAYS', 10)
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_PURCHASE_REFEREE_DAYS', referee_days)
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_PURCHASE_REFERRER_DAYS', referrer_days)
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_PURCHASE_MIN_PERIOD_DAYS', 30)


@contextlib.asynccontextmanager
async def _database(monkeypatch, tmp_path):
    ensure_real_aiosqlite(monkeypatch)
    url = f'sqlite+aiosqlite:///{(tmp_path / "referral-pair.db").as_posix()}'
    engine = create_async_engine(url)
    async with engine.begin() as conn:
        await conn.run_sync(lambda connection: Base.metadata.create_all(connection, tables=TABLES))
    maker = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    try:
        yield maker
    finally:
        await engine.dispose()


def _enable_sqlite_wal(engine) -> None:
    """Продовые PRAGMA SQLite: WAL и busy_timeout (см. app/database/database.py)."""
    from sqlalchemy import event

    @event.listens_for(engine.sync_engine, 'connect')
    def _pragmas(dbapi_connection, _record) -> None:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute('PRAGMA busy_timeout=60000')
            cursor.execute('PRAGMA journal_mode=WAL')
        finally:
            cursor.close()


@contextlib.asynccontextmanager
async def _two_connection_database(monkeypatch, tmp_path):
    """Два независимых соединения к одному файлу — как два процесса."""
    ensure_real_aiosqlite(monkeypatch)
    url = f'sqlite+aiosqlite:///{(tmp_path / "referral-pair-processes.db").as_posix()}'
    engines = []
    makers = []
    for _ in range(2):
        engine = create_async_engine(url)
        _enable_sqlite_wal(engine)
        engines.append(engine)
        makers.append(async_sessionmaker(engine, expire_on_commit=False, autoflush=False))
    async with engines[0].begin() as conn:
        await conn.run_sync(lambda connection: Base.metadata.create_all(connection, tables=TABLES))
    try:
        yield makers[0], makers[1]
    finally:
        for engine in engines:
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


def _sub(sub_id: int, user_id: int, *, days: int = 30, trial: bool = False) -> Subscription:
    now = datetime.now(UTC)
    return Subscription(
        id=sub_id,
        user_id=user_id,
        remnawave_short_id=f'sub{sub_id}',
        status=SubscriptionStatus.ACTIVE.value,
        is_trial=trial,
        start_date=now - timedelta(days=1),
        end_date=now + timedelta(days=days),
        traffic_limit_gb=100,
        device_limit=1,
    )


def _anchor(referrer_id: int, referee_id: int, *, created_at: datetime) -> ReferralEarning:
    return ReferralEarning(
        user_id=referrer_id,
        referral_id=referee_id,
        amount_kopeks=0,
        reason=REASON_REGISTRATION_DAYS_ONLY,
        reward_type=ReferralRewardType.DAYS.value,
        level=1,
        days_granted=0,
        created_at=created_at,
    )


def _old_connection_bonus(referrer_id: int, referee_id: int, *, days: int, created_at: datetime) -> ReferralEarning:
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
    def __init__(self, snapshots: dict[int, tuple[datetime | None, list[str]]]) -> None:
        self._snapshots = snapshots

    async def get_user_by_id(self, panel_user_id: int) -> _PanelUser | None:
        snapshot = self._snapshots.get(panel_user_id)
        return _PanelUser(snapshot[0]) if snapshot is not None else None

    async def get_user_devices_all(self, panel_user_id: int) -> dict[str, list[dict[str, Any]]]:
        snapshot = self._snapshots.get(panel_user_id)
        hwids = snapshot[1] if snapshot is not None else []
        return {'devices': [{'hwid': hwid} for hwid in hwids]}

    async def get_subscription_request_history(self, panel_user_id: int) -> dict[str, Any]:
        return {'total': 0, 'records': []}


class _PanelClient:
    def __init__(self, api: Any) -> None:
        self._api = api

    async def __aenter__(self) -> Any:
        return self._api

    async def __aexit__(self, *args: object) -> bool:
        return False


def _service(maker, connected_at: datetime | None, *, notifier=None) -> ReferralConnectionService:
    snapshots = {100: (None, ['referrer-device']), 200: (connected_at, ['referee-device'])}
    api = _PanelApi(snapshots)
    service = ReferralConnectionService(
        session_factory=maker,
        panel_client_factory=lambda: _PanelClient(api),
        notifier=notifier,
    )
    return service


def _wire_actual_issuance_notification(monkeypatch, service, maker, notifier) -> None:
    """Панель и Lava не нужны, а уведомление обязано получить фактическое число."""

    async def fake_effects(*, referrer_id, subscription_id, days, referee_id=None, bot=None):
        async with maker() as db:
            referrer = await db.get(User, referrer_id)
        await service._notify_referrer(referrer=referrer, days=days, bot=bot)

    monkeypatch.setattr(service, '_post_commit_reward_effects', fake_effects)


async def _seed_pair(maker, *, with_referee_subscription: bool = True) -> None:
    now = datetime.now(UTC)
    async with maker() as db:
        db.add_all([_user(1, remnawave_id=100), _user(2, 1, remnawave_id=200)])
        db.add(_sub(11, 1))
        if with_referee_subscription:
            db.add(_sub(12, 2))
        db.add(_anchor(1, 2, created_at=now - timedelta(days=1)))
        await db.commit()


def _purchase(db, *, subscription_id: int = 12, days: int = 90, amount: int = 19_900):
    return register_first_purchase(
        db,
        referee_id=2,
        subscription_id=subscription_id,
        duration_days=days,
        paid_amount_kopeks=amount,
        source='test',
    )


async def _ledger(maker) -> list[ReferralEarning]:
    async with maker() as db:
        return list((await db.execute(select(ReferralEarning).order_by(ReferralEarning.id))).scalars().all())


async def _events(maker) -> list[ReferralConnectionEvent]:
    async with maker() as db:
        return list((await db.execute(select(ReferralConnectionEvent))).scalars().all())


def _days_by_reason(rows: list[ReferralEarning]) -> dict[str, int]:
    totals: dict[str, int] = {}
    for row in rows:
        totals[row.reason] = totals.get(row.reason, 0) + int(row.days_granted or 0)
    return totals


@pytest.mark.asyncio
async def test_connection_first_then_purchase_tops_up_the_reward(monkeypatch, tmp_path):
    """Подключение платит 3, покупка доплачивает 7 — всего 10 пригласившему."""
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        connected = datetime.now(UTC) - timedelta(hours=1)
        await _seed_pair(maker)
        notifier = AsyncMock()
        service = _service(maker, connected, notifier=notifier)
        _wire_actual_issuance_notification(monkeypatch, service, maker, notifier)

        async with maker() as db:
            referrer_end_before = (await db.get(Subscription, 11)).end_date
            referee_end_before = (await db.get(Subscription, 12)).end_date

        connection = await service.process_first_connection(2, source='webhook')
        assert connection.status == 'rewarded'
        assert connection.days_granted == 3

        async with maker() as db:
            result = await _purchase(db)
        assert result.status == 'rewarded'
        assert result.referee_days == 10
        assert result.referrer_days == 7
        assert result.referrer_subscription_id == 11
        # Ответ несёт фактический аванс 3 дня: №8 назовёт остаток и итог 10.
        assert result.referrer_advance_days == 3

        async with maker() as db:
            referrer_sub = await db.get(Subscription, 11)
            referee_sub = await db.get(Subscription, 12)
            pair_days = await get_referrer_pair_days(db, referrer_id=1, referee_id=2)

        assert pair_days == 10
        assert referrer_sub.end_date == referrer_end_before + timedelta(days=10)
        assert referee_sub.end_date == referee_end_before + timedelta(days=10)
        rows = await _ledger(maker)
        totals = _days_by_reason(rows)
        assert totals[REASON_CONNECTION_BONUS] == 3
        assert totals[REASON_FIRST_PURCHASE] == 7
        assert totals[REASON_FIRST_PURCHASE_REFEREE] == 10
        # Уведомление — о фактически выданных 3 днях, а не о полной цели.
        notifier.assert_awaited_once()
        assert notifier.await_args.kwargs['days'] == 3


@pytest.mark.asyncio
async def test_purchase_first_leaves_no_advance_for_connection(monkeypatch, tmp_path):
    """Покупка сначала платит все 10 — подключение больше не оплачивается."""
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        connected = datetime.now(UTC) - timedelta(hours=1)
        await _seed_pair(maker)
        notifier = AsyncMock()
        service = _service(maker, connected, notifier=notifier)
        _wire_actual_issuance_notification(monkeypatch, service, maker, notifier)

        async with maker() as db:
            referrer_end_before = (await db.get(Subscription, 11)).end_date
            result = await _purchase(db)
        assert result.status == 'rewarded'
        assert result.referrer_days == 10
        assert result.referee_days == 10
        assert result.referrer_advance_days == 0

        connection = await service.process_first_connection(2, source='webhook')

        async with maker() as db:
            referrer_sub = await db.get(Subscription, 11)
            pair_days = await get_referrer_pair_days(db, referrer_id=1, referee_id=2)

        assert connection.status == 'pair_covered'
        assert connection.days_granted == 0
        assert pair_days == 10
        assert referrer_sub.end_date == referrer_end_before + timedelta(days=10)
        events = await _events(maker)
        assert [(event.status, event.days_granted) for event in events] == [('pair_covered', 0)]
        totals = _days_by_reason(await _ledger(maker))
        assert REASON_CONNECTION_BONUS not in totals
        notifier.assert_not_awaited()


@pytest.mark.asyncio
async def test_old_connection_bonus_outside_the_window_still_counts(monkeypatch, tmp_path):
    """Старые 3 дня за друга уменьшают покупку до 7, хотя окно 14 дней прошло."""
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        await _seed_pair(maker)
        old_created_at = datetime.now(UTC) - timedelta(days=60)
        async with maker() as db:
            db.add(_old_connection_bonus(1, 2, days=3, created_at=old_created_at))
            await db.commit()

        async with maker() as db:
            result = await _purchase(db)

        assert result.status == 'rewarded'
        assert result.referrer_days == 7
        assert result.referee_days == 10

        rows = await _ledger(maker)
        old_row = next(row for row in rows if row.reason == REASON_CONNECTION_BONUS)
        # Прошлая выдача не переписана: те же 3 дня и та же дата.
        assert old_row.days_granted == 3
        assert old_row.created_at == old_created_at
        assert _days_by_reason(rows)[REASON_FIRST_PURCHASE] == 7


@pytest.mark.asyncio
async def test_advance_is_capped_by_the_target_bonus(monkeypatch, tmp_path):
    """Аванс больше цели не платится: подключение даёт 10 при цели 10."""
    _pin_settings(monkeypatch, connection_days=12, referrer_days=10)
    async with _database(monkeypatch, tmp_path) as maker:
        connected = datetime.now(UTC) - timedelta(hours=1)
        await _seed_pair(maker)
        service = _service(maker, connected)
        monkeypatch.setattr(service, '_post_commit_reward_effects', AsyncMock())

        connection = await service.process_first_connection(2, source='webhook')
        assert connection.status == 'rewarded'
        assert connection.days_granted == 10

        async with maker() as db:
            result = await _purchase(db)

        assert result.status == 'rewarded'
        assert result.referee_days == 10
        assert result.referrer_days == 0
        assert result.referrer_subscription_id is None
        rows = await _ledger(maker)
        assert _days_by_reason(rows)[REASON_CONNECTION_BONUS] == 10
        assert REASON_FIRST_PURCHASE not in _days_by_reason(rows)


@pytest.mark.asyncio
async def test_disabled_purchase_keeps_connection_standalone(monkeypatch, tmp_path):
    """Покупка выключена — подключение платится по своей настройке."""
    _pin_settings(monkeypatch, connection_days=3, referrer_days=0)
    async with _database(monkeypatch, tmp_path) as maker:
        connected = datetime.now(UTC) - timedelta(hours=1)
        await _seed_pair(maker)
        service = _service(maker, connected)
        monkeypatch.setattr(service, '_post_commit_reward_effects', AsyncMock())

        connection = await service.process_first_connection(2, source='webhook')
        assert connection.status == 'rewarded'
        assert connection.days_granted == 3

        async with maker() as db:
            result = await _purchase(db)

        assert result.status == 'rewarded'
        assert result.referee_days == 10
        assert result.referrer_days == 0
        totals = _days_by_reason(await _ledger(maker))
        assert totals[REASON_CONNECTION_BONUS] == 3
        assert REASON_FIRST_PURCHASE not in totals


@pytest.mark.asyncio
async def test_referee_reward_does_not_depend_on_referrer_target(monkeypatch, tmp_path):
    """Стороны настроены отдельно: цель 3 не урезает полную награду другу."""
    _pin_settings(monkeypatch, referrer_days=3, referee_days=10)
    async with _database(monkeypatch, tmp_path) as maker:
        await _seed_pair(maker)
        async with maker() as db:
            result = await _purchase(db)

        assert result.status == 'rewarded'
        assert result.referee_days == 10
        assert result.referrer_days == 3


@pytest.mark.asyncio
async def test_repeated_events_do_not_add_days(monkeypatch, tmp_path):
    """Повтор подключения и повтор покупки не выдают дни второй раз."""
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        connected = datetime.now(UTC) - timedelta(hours=1)
        await _seed_pair(maker)
        service = _service(maker, connected)
        monkeypatch.setattr(service, '_post_commit_reward_effects', AsyncMock())

        first_connection = await service.process_first_connection(2, source='webhook')
        second_connection = await service.process_first_connection(2, source='poll')
        assert first_connection.status == second_connection.status == 'rewarded'
        assert second_connection.days_granted == 3

        async with maker() as db:
            first_purchase = await _purchase(db)
        async with maker() as db:
            repeat_purchase = await _purchase(db)

        assert first_purchase.referrer_days == 7
        assert repeat_purchase.status == 'already_registered'
        assert repeat_purchase.referee_days == 0
        assert repeat_purchase.referrer_days == 0
        assert await _pair_sum(maker) == 10
        totals = _days_by_reason(await _ledger(maker))
        assert totals[REASON_CONNECTION_BONUS] == 3
        assert totals[REASON_FIRST_PURCHASE] == 7
        assert totals[REASON_FIRST_PURCHASE_REFEREE] == 10
        assert totals[REASON_FIRST_PURCHASE_REGISTERED] == 0


@pytest.mark.asyncio
async def test_pair_lock_keeps_user_row_unchanged(monkeypatch, tmp_path):
    """Лок пары не пишет в users: в PostgreSQL нет лишних записей."""
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        await _seed_pair(maker)
        async with maker() as db:
            before = (await db.get(User, 1)).updated_at
            assert await lock_referral_pair(db, referee_id=2, referrer_id=1) is True
            await db.commit()
        async with maker() as db:
            after = (await db.get(User, 1)).updated_at

    assert after == before


@pytest.mark.asyncio
async def test_pair_reward_guard_serializes_the_same_pair():
    """Лок процесса не пускает вторую корутину той же пары внутрь окна."""
    order: list[str] = []

    async def worker(tag: str) -> None:
        async with pair_reward_guard(2):
            order.append(f'{tag}-in')
            await asyncio.sleep(0)
            order.append(f'{tag}-out')

    await asyncio.gather(worker('a'), worker('b'))

    assert order in (
        ['a-in', 'a-out', 'b-in', 'b-out'],
        ['b-in', 'b-out', 'a-in', 'a-out'],
    )


@pytest.mark.asyncio
async def test_concurrent_connection_and_purchase_without_process_guard(monkeypatch, tmp_path):
    """Разные соединения (как разные процессы): SQLite сериализует сам.

    Process-local guard намеренно отключён. Защиту даёт только no-op UPDATE
    строки пригласившего перед чтением — первая запись транзакции в WAL.
    Без повторов оба пути должны выдать ровно 10 дней паре.
    """
    import app.services.referral_connection_service as connection_module
    import app.services.referral_purchase_service as purchase_module

    _pin_settings(monkeypatch)
    async with _two_connection_database(monkeypatch, tmp_path) as (connection_maker, purchase_maker):
        connected = datetime.now(UTC) - timedelta(hours=1)
        await _seed_pair(connection_maker)
        service = _service(connection_maker, connected)
        monkeypatch.setattr(service, '_post_commit_reward_effects', AsyncMock())

        @contextlib.asynccontextmanager
        async def no_guard(referee_id: int):
            yield

        monkeypatch.setattr(purchase_module, 'pair_reward_guard', no_guard)
        monkeypatch.setattr(connection_module, 'pair_reward_guard', no_guard)

        # Держим write-lock покупки заметное время: подключение обязано
        # упереться в него и увидеть уже выданные дни, а не нулевую сумму.
        real_pair_days = purchase_module.get_referrer_pair_days

        async def slow_pair_days(db, *, referrer_id: int, referee_id: int) -> int:
            value = await real_pair_days(db, referrer_id=referrer_id, referee_id=referee_id)
            await asyncio.sleep(0.05)
            return value

        monkeypatch.setattr(purchase_module, 'get_referrer_pair_days', slow_pair_days)

        async def purchase_path():
            async with purchase_maker() as db:
                return await _purchase(db)

        first, second = await asyncio.gather(
            service.process_first_connection(2, source='webhook'),
            purchase_path(),
            return_exceptions=True,
        )

        assert not isinstance(first, Exception), first
        assert not isinstance(second, Exception), second
        assert first.status == 'rewarded'
        assert second.status == 'rewarded'

        events = await _events(connection_maker)
        assert len(events) == 1
        connection_days = int(events[0].days_granted or 0)
        totals = _days_by_reason(await _ledger(connection_maker))
        purchase_days = totals.get(REASON_FIRST_PURCHASE, 0)

        assert (connection_days, purchase_days) in {(3, 7), (0, 10)}
        assert connection_days + purchase_days == 10
        assert totals[REASON_FIRST_PURCHASE_REFEREE] == 10


async def _pair_sum(maker) -> int:
    async with maker() as db:
        rows = list(
            (
                await db.execute(
                    select(ReferralEarning).where(
                        ReferralEarning.user_id == 1,
                        ReferralEarning.referral_id == 2,
                        ReferralEarning.reason.in_((REASON_CONNECTION_BONUS, REASON_FIRST_PURCHASE)),
                    )
                )
            )
            .scalars()
            .all()
        )
    return sum(int(row.days_granted or 0) for row in rows)


@pytest.mark.asyncio
async def test_another_pair_is_not_charged_for_this_reward(monkeypatch, tmp_path):
    """Награда за другого друга не уменьшает бонус этой пары."""
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        await _seed_pair(maker)
        async with maker() as db:
            db.add_all(
                [
                    _user(3, 1, remnawave_id=300),
                    _sub(13, 3),
                    _anchor(1, 3, created_at=datetime.now(UTC) - timedelta(days=1)),
                ]
            )
            db.add(_old_connection_bonus(1, 3, days=8, created_at=datetime.now(UTC) - timedelta(days=2)))
            await db.commit()

        async with maker() as db:
            result = await _purchase(db)

        assert result.referrer_days == 10
        assert await _pair_sum(maker) == 10


@pytest.mark.asyncio
async def test_concurrent_connection_and_purchase_award_the_pair_once(monkeypatch, tmp_path):
    """Оба пути одновременно и без повторов: пара получает 10, а не 13."""
    _pin_settings(monkeypatch)
    async with _database(monkeypatch, tmp_path) as maker:
        connected = datetime.now(UTC) - timedelta(hours=1)
        await _seed_pair(maker)
        service = _service(maker, connected)
        monkeypatch.setattr(service, '_post_commit_reward_effects', AsyncMock())

        async def purchase_path():
            async with maker() as db:
                return await _purchase(db)

        first, second = await asyncio.gather(
            service.process_first_connection(2, source='webhook'),
            purchase_path(),
            return_exceptions=True,
        )

        # Никакого искусственного повтора: оба пути обязаны отработать с
        # первого раза. Лок процесса сериализует SQLite, где FOR UPDATE нет.
        assert not isinstance(first, Exception), first
        assert not isinstance(second, Exception), second
        assert first.status == 'rewarded'
        assert second.status == 'rewarded'

        events = await _events(maker)
        assert len(events) == 1
        connection_days = int(events[0].days_granted or 0)
        totals = _days_by_reason(await _ledger(maker))
        purchase_days = totals.get(REASON_FIRST_PURCHASE, 0)

        assert (connection_days, purchase_days) in {(3, 7), (0, 10)}
        assert connection_days + purchase_days == 10
        assert totals[REASON_FIRST_PURCHASE_REFEREE] == 10
        markers = [row for row in await _ledger(maker) if row.reason == REASON_FIRST_PURCHASE_REGISTERED]
        assert len(markers) == 1
