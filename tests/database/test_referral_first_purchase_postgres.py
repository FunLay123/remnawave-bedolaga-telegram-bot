"""Конкурентная проверка: первая покупка реферала награждается ровно один раз.

Тест идёт только на настоящем PostgreSQL: SQLite молча игнорирует ``FOR UPDATE``,
поэтому на нём гонка выглядит проверенной, не будучи проверенной вовсе. База
берётся из ``TEST_POSTGRES_DSN`` (явное переопределение) или из общей тестовой
переменной ``TEST_DATABASE_URL``; без базы тест пропускается, а под
``REQUIRE_POSTGRES_TESTS=1`` — падает, чтобы CI не считал пропуск успехом.

База обязана быть выделенной тестовой: тест сносит и создаёт схему заново.
DSN, совпавший с боевым ``DATABASE_URL``, отвергается до любых DDL.
"""

import asyncio
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.database.models import (
    Base,
    ReferralEarning,
    Subscription,
    SubscriptionStatus,
    Transaction,
    TransactionType,
    User,
)
from app.services.referral_purchase_service import (
    ensure_marker_for_already_paid_referral,
    register_first_purchase,
)
from app.services.referral_reward_service import (
    REASON_FIRST_PURCHASE,
    REASON_FIRST_PURCHASE_REFEREE,
    REASON_FIRST_PURCHASE_REGISTERED,
)
from tests.fixtures.postgres_db import real_asyncpg, require_postgres_dsn


pytestmark = pytest.mark.postgres


def _same_database(left: URL, right: URL) -> bool:
    """Одна и та же база, даже если драйвер в URL записан по-разному."""
    return (
        left.get_backend_name() == right.get_backend_name()
        and left.username == right.username
        and left.password == right.password
        and left.host == right.host
        and left.port == right.port
        and left.database == right.database
    )


def _concurrency_dsn() -> str:
    """DSN выделенной тестовой базы для конкурентной проверки."""
    override = os.environ.get('TEST_POSTGRES_DSN', '').strip()
    # require_postgres_dsn() = TEST_DATABASE_URL, иначе skip; под
    # REQUIRE_POSTGRES_TESTS=1 — падение. Так CI без базы не зеленеет.
    raw = override or require_postgres_dsn()

    test_url = make_url(raw)
    if test_url.get_backend_name() != 'postgresql':
        pytest.fail(f'Для конкурентной проверки нужен PostgreSQL, а не {test_url.get_backend_name()}')

    configured = settings.DATABASE_URL
    if configured and _same_database(test_url, make_url(str(configured))):
        pytest.fail('Тестовая база совпадает с DATABASE_URL: тест пересоздаёт схему и не должен идти по боевой базе')

    return raw


@pytest.mark.asyncio
async def test_concurrent_first_purchase_grants_once(monkeypatch):
    monkeypatch.setattr(settings, 'REFERRAL_REWARD_SCHEME', 'days_only')
    # Значения фиксируем: локальный .env не должен менять ожидаемые +10 дней
    # и порог в 30 дней, от которых зависят утверждения теста.
    monkeypatch.setattr(settings, 'REFERRAL_PROGRAM_ENABLED', True)
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_PURCHASE_BONUS_DAYS', 10)
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_PURCHASE_REFEREE_DAYS', 10)
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_PURCHASE_REFERRER_DAYS', 10)
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_PURCHASE_MIN_PERIOD_DAYS', 30)
    now = datetime.now(UTC)

    # NullPool: два конкурентных вызова обязаны получить два разных соединения,
    # иначе блокировка строки проверялась бы на соединении самой себя.
    with real_asyncpg():
        engine = create_async_engine(_concurrency_dsn(), poolclass=NullPool)
    maker = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)

    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
            await conn.run_sync(Base.metadata.create_all)

        async with maker() as db:
            db.add_all(
                [
                    User(id=1, telegram_id=1001, first_name='R', language='ru', balance_kopeks=0),
                    User(id=2, telegram_id=1002, first_name='F', language='ru', balance_kopeks=0, referred_by_id=1),
                    # short_id уникален и ограничен 16 символами.
                    Subscription(
                        id=10,
                        user_id=2,
                        remnawave_short_id='conc-referee',
                        status=SubscriptionStatus.ACTIVE.value,
                        is_trial=False,
                        start_date=now - timedelta(days=1),
                        end_date=now + timedelta(days=30),
                        traffic_limit_gb=100,
                        device_limit=1,
                    ),
                    Subscription(
                        id=11,
                        user_id=1,
                        remnawave_short_id='conc-referrer',
                        status=SubscriptionStatus.ACTIVE.value,
                        is_trial=False,
                        start_date=now - timedelta(days=1),
                        end_date=now + timedelta(days=30),
                        traffic_limit_gb=100,
                        device_limit=1,
                    ),
                ]
            )
            await db.commit()

        async def call() -> object:
            async with maker() as db:
                return await register_first_purchase(
                    db,
                    referee_id=2,
                    subscription_id=10,
                    duration_days=30,
                    paid_amount_kopeks=10_000,
                    source='concurrency-test',
                )

        results = await asyncio.gather(call(), call())

        async with maker() as db:
            rows = (
                (
                    await db.execute(
                        select(ReferralEarning).where(
                            ReferralEarning.reason.in_(
                                (
                                    REASON_FIRST_PURCHASE_REGISTERED,
                                    REASON_FIRST_PURCHASE_REFEREE,
                                    REASON_FIRST_PURCHASE,
                                )
                            )
                        )
                    )
                )
                .scalars()
                .all()
            )
            referee_sub = await db.get(Subscription, 10)
            referrer_sub = await db.get(Subscription, 11)

        markers = [row for row in rows if row.reason == REASON_FIRST_PURCHASE_REGISTERED]
        referee_rewards = [row for row in rows if row.reason == REASON_FIRST_PURCHASE_REFEREE]
        referrer_rewards = [row for row in rows if row.reason == REASON_FIRST_PURCHASE]

        assert len(markers) == 1
        # Маркер и дни пишутся одной транзакцией: дубль маркера означал бы и
        # дубль награды, но проверяем оба инварианта явно.
        assert len(referee_rewards) == 1
        assert len(referrer_rewards) == 1
        assert sorted(result.status for result in results) == ['already_registered', 'rewarded']
        # Дни продлили подписки ровно один раз: +10 к исходным 30.
        assert referee_sub.end_date == now + timedelta(days=40)
        assert referrer_sub.end_date == now + timedelta(days=40)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_concurrent_already_paid_marker_created_once(monkeypatch):
    """Две сессии одновременно дописывают маркер уже платившему рефералу.

    ``ensure_marker_for_already_paid_referral`` берёт ``FOR UPDATE`` на строке
    пользователя и сериализует проверку маркера с вставкой. Гонка должна дать
    ровно одну строку маркера: победитель возвращает ``True``, проигравший
    после снятия блокировки видит маркер и возвращает ``False``. Уникальный
    индекс — вторая линия защиты, поэтому падение теста означало бы и дубль.
    """
    monkeypatch.setattr(settings, 'REFERRAL_REWARD_SCHEME', 'days_only')
    with real_asyncpg():
        engine = create_async_engine(_concurrency_dsn(), poolclass=NullPool)
        # NullPool: две конкурентные сессии обязаны получить два разных
        # соединения, иначе блокировка проверялась бы на соединении самой себя.
        maker = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.drop_all)
                await conn.run_sync(Base.metadata.create_all)

            async with maker() as db:
                db.add_all(
                    [
                        User(id=1, telegram_id=1001, first_name='R', language='ru', balance_kopeks=0),
                        User(
                            id=2,
                            telegram_id=1002,
                            first_name='F',
                            language='ru',
                            balance_kopeks=0,
                            referred_by_id=1,
                        ),
                        # Настоящая не-daily оплата: только она делает пользователя
                        # «уже оплатившим» для записи маркера.
                        Transaction(
                            id=100,
                            user_id=2,
                            type=TransactionType.SUBSCRIPTION_PAYMENT.value,
                            amount_kopeks=-10_000,
                            description='Оплата подписки',
                            is_completed=True,
                        ),
                    ]
                )
                await db.commit()

            async def call() -> bool:
                async with maker() as db:
                    return await ensure_marker_for_already_paid_referral(db, 2)

            results = await asyncio.gather(call(), call())

            async with maker() as db:
                markers = (
                    (
                        await db.execute(
                            select(ReferralEarning).where(
                                ReferralEarning.reason == REASON_FIRST_PURCHASE_REGISTERED,
                            )
                        )
                    )
                    .scalars()
                    .all()
                )

            assert sorted(results) == [False, True]
            assert len(markers) == 1
            assert markers[0].user_id == 2
            assert markers[0].referral_id == 1
        finally:
            await engine.dispose()


class _PairPanelUser:
    def __init__(self, first_connected_at: datetime | None) -> None:
        self.first_connected_at = first_connected_at


class _PairPanelApi:
    """Минимальная панель: подключение и HWID, без сети."""

    def __init__(self, connected_at: datetime) -> None:
        self._connected_at = connected_at

    async def get_user_by_id(self, panel_user_id: int) -> _PairPanelUser | None:
        return _PairPanelUser(self._connected_at)

    async def get_user_devices_all(self, panel_user_id: int) -> dict[str, list[dict[str, str]]]:
        return {'devices': [{'hwid': f'device-{panel_user_id}'}]}

    async def get_subscription_request_history(self, panel_user_id: int) -> dict[str, object]:
        return {'total': 0, 'records': []}


class _PairPanelClient:
    def __init__(self, api: _PairPanelApi) -> None:
        self._api = api

    async def __aenter__(self) -> _PairPanelApi:
        return self._api

    async def __aexit__(self, *args: object) -> bool:
        return False


@pytest.mark.asyncio
async def test_concurrent_connection_and_purchase_share_one_pair_reward(monkeypatch):
    """Подключение и покупка одновременно: пара получает 10, а не 13.

    Проверка идёт на настоящем PostgreSQL, поэтому process-local guard
    отключается: иначе он сериализовал бы корутины и настоящие row locks
    пары не проверялись бы вовсе. Без базы тест пропускается по принятому
    шаблону (``REQUIRE_POSTGRES_TESTS=1`` превращает пропуск в падение).
    """
    from unittest.mock import AsyncMock

    import app.services.referral_connection_service as connection_module
    import app.services.referral_purchase_service as purchase_module
    from app.database.models import ReferralConnectionEvent, ReferralEarning, ReferralRewardType
    from app.services.referral_connection_service import ReferralConnectionService
    from app.services.referral_reward_service import (
        REASON_CONNECTION_BONUS,
        REASON_FIRST_PURCHASE,
        REASON_FIRST_PURCHASE_REFEREE,
        REASON_FIRST_PURCHASE_REGISTERED,
        REASON_REGISTRATION_DAYS_ONLY,
    )

    monkeypatch.setattr(settings, 'REFERRAL_REWARD_SCHEME', 'days_only')
    monkeypatch.setattr(settings, 'REFERRAL_PROGRAM_ENABLED', True)
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_BONUS_DAYS', 3)
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_WINDOW_DAYS', 14)
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_CAP_DAYS', 15)
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_EXPIRY_DAYS', 30)
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_REQUIRE_HWID', True)
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_CLOCK_SKEW_SECONDS', 60)
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_PURCHASE_BONUS_DAYS', 10)
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_PURCHASE_REFEREE_DAYS', 10)
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_PURCHASE_REFERRER_DAYS', 10)
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_PURCHASE_MIN_PERIOD_DAYS', 30)
    now = datetime.now(UTC)
    connected_at = now - timedelta(hours=1)

    with real_asyncpg():
        engine = create_async_engine(_concurrency_dsn(), poolclass=NullPool)
    maker = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)

    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
            await conn.run_sync(Base.metadata.create_all)

        async with maker() as db:
            db.add_all(
                [
                    User(id=1, telegram_id=1001, first_name='R', language='ru', balance_kopeks=0, remnawave_id=100),
                    User(
                        id=2,
                        telegram_id=1002,
                        first_name='F',
                        language='ru',
                        balance_kopeks=0,
                        referred_by_id=1,
                        remnawave_id=200,
                    ),
                    Subscription(
                        id=10,
                        user_id=2,
                        remnawave_short_id='pg-pair-referee',
                        status=SubscriptionStatus.ACTIVE.value,
                        is_trial=False,
                        start_date=now - timedelta(days=1),
                        end_date=now + timedelta(days=30),
                        traffic_limit_gb=100,
                        device_limit=1,
                    ),
                    Subscription(
                        id=11,
                        user_id=1,
                        remnawave_short_id='pg-pair-referrer',
                        status=SubscriptionStatus.ACTIVE.value,
                        is_trial=False,
                        start_date=now - timedelta(days=1),
                        end_date=now + timedelta(days=30),
                        traffic_limit_gb=100,
                        device_limit=1,
                    ),
                    ReferralEarning(
                        user_id=1,
                        referral_id=2,
                        amount_kopeks=0,
                        reason=REASON_REGISTRATION_DAYS_ONLY,
                        reward_type=ReferralRewardType.DAYS.value,
                        level=1,
                        days_granted=0,
                        created_at=connected_at - timedelta(days=1),
                    ),
                ]
            )
            await db.commit()

        api = _PairPanelApi(connected_at)

        @asynccontextmanager
        async def no_process_guard(referee_id: int):
            yield

        monkeypatch.setattr(purchase_module, 'pair_reward_guard', no_process_guard)
        monkeypatch.setattr(connection_module, 'pair_reward_guard', no_process_guard)

        service = ReferralConnectionService(
            session_factory=maker,
            panel_client_factory=lambda: _PairPanelClient(api),
        )
        monkeypatch.setattr(service, '_post_commit_reward_effects', AsyncMock())

        async def purchase_call():
            async with maker() as db:
                return await register_first_purchase(
                    db,
                    referee_id=2,
                    subscription_id=10,
                    duration_days=90,
                    paid_amount_kopeks=19_900,
                    source='pg-pair-test',
                )

        connection_result, purchase_result = await asyncio.gather(
            service.process_first_connection(2, source='pg-pair-test'),
            purchase_call(),
        )

        async with maker() as db:
            rows = (await db.execute(select(ReferralEarning))).scalars().all()
            events = (await db.execute(select(ReferralConnectionEvent))).scalars().all()

        connection_days = sum(row.days_granted for row in rows if row.reason == REASON_CONNECTION_BONUS)
        purchase_days = sum(row.days_granted for row in rows if row.reason == REASON_FIRST_PURCHASE)
        referee_days = sum(row.days_granted for row in rows if row.reason == REASON_FIRST_PURCHASE_REFEREE)
        markers = [row for row in rows if row.reason == REASON_FIRST_PURCHASE_REGISTERED]

        assert connection_result.status in {'rewarded', 'pair_covered'}
        assert purchase_result.status == 'rewarded'
        assert (connection_days, purchase_days) in {(3, 7), (0, 10)}
        assert connection_days + purchase_days == 10
        assert referee_days == 10
        assert len(markers) == 1
        assert len(events) == 1
    finally:
        await engine.dispose()
