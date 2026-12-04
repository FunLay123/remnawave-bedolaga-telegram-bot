"""Таблицы бонуса за первое подключение реферала."""

import pytest
from sqlalchemy.exc import IntegrityError

from app.database.models import ReferralConnectionEvent, ReferralRewardDevice, User
from tests.fixtures.sqlite_memory import memory_session


TABLES = [User.__table__, ReferralConnectionEvent.__table__, ReferralRewardDevice.__table__]


def _users() -> list[User]:
    return [
        User(id=1, telegram_id=1001, language='ru'),
        User(id=2, telegram_id=1002, language='ru', referred_by_id=1),
    ]


async def test_referee_can_have_only_one_connection_event(monkeypatch):
    async with memory_session(monkeypatch, TABLES) as db:
        db.add_all(_users())
        await db.commit()

        db.add(ReferralConnectionEvent(referrer_id=1, referee_id=2, status='rewarded', days_granted=3))
        await db.commit()

        db.add(ReferralConnectionEvent(referrer_id=1, referee_id=2, status='cap_reached'))
        with pytest.raises(IntegrityError):
            await db.commit()


async def test_reward_device_is_unique_per_source(monkeypatch):
    async with memory_session(monkeypatch, TABLES) as db:
        db.add_all(_users())
        await db.commit()

        db.add(
            ReferralRewardDevice(
                referrer_id=1,
                referee_id=2,
                hwid='A' * 16,
                source='connection',
                rewarded=True,
            )
        )
        await db.commit()

        db.add(
            ReferralRewardDevice(
                referrer_id=1,
                referee_id=2,
                hwid='A' * 16,
                source='connection',
                rewarded=True,
            )
        )
        with pytest.raises(IntegrityError):
            await db.commit()


async def test_same_device_counts_separately_per_source(monkeypatch):
    """Один HWID может быть учтён и подключением, и первой покупкой."""
    async with memory_session(monkeypatch, TABLES) as db:
        db.add_all(_users())
        await db.commit()

        db.add_all(
            [
                ReferralRewardDevice(referrer_id=1, referee_id=2, hwid='A' * 16, source='connection', rewarded=True),
                ReferralRewardDevice(
                    referrer_id=1, referee_id=2, hwid='A' * 16, source='first_purchase', rewarded=True
                ),
            ]
        )
        await db.commit()

        rows = (await db.execute(ReferralRewardDevice.__table__.select())).all()
        assert len(rows) == 2


def test_connection_event_indexes_are_declared_in_metadata():
    """Fresh-install parity: индексы объявлены в модели, а не только в миграции."""
    indexes = {index.name: index for index in ReferralConnectionEvent.__table__.indexes}

    referee_index = indexes['uq_referral_connection_events_referee_id']
    assert referee_index.unique is True
    assert [column.name for column in referee_index.columns] == ['referee_id']

    assert [column.name for column in indexes['ix_referral_connection_events_referrer_created'].columns] == [
        'referrer_id',
        'created_at',
    ]
    assert [column.name for column in indexes['ix_referral_connection_events_status_checked'].columns] == [
        'status',
        'checked_at',
    ]
    # PK уже проиндексирован движком — отдельный индекс по id только дублирует его.
    assert 'ix_referral_connection_events_id' not in indexes


def test_reward_device_indexes_are_declared_in_metadata():
    indexes = {index.name: index for index in ReferralRewardDevice.__table__.indexes}

    unique_index = indexes['uq_referral_reward_devices_referee_hwid_source']
    assert unique_index.unique is True
    assert [column.name for column in unique_index.columns] == ['referee_id', 'hwid', 'source']

    assert [column.name for column in indexes['ix_referral_reward_devices_referrer_hwid'].columns] == [
        'referrer_id',
        'hwid',
    ]
    assert [column.name for column in indexes['ix_referral_reward_devices_hwid_created'].columns] == [
        'hwid',
        'created_at',
    ]
    assert 'ix_referral_reward_devices_id' not in indexes
