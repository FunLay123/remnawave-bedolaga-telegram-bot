"""Мерж аккаунтов сохраняет события подключения и HWID-награды.

Обе таблицы ссылаются на пользователя двумя колонками. Мерж обязан перенести
строки secondary на primary по обеим сторонам, снять кросс-реферальные
(после переноса они стали бы self-referential) и не упасть на уникальных
индексах: ``referee_id`` у события и ``(referee_id, hwid, source)`` у устройства.
"""

import pytest
from sqlalchemy import select

from app.database.models import (
    Base,
    ReferralConnectionEvent,
    ReferralEarning,
    ReferralRewardDevice,
    ReferralRewardType,
    User,
)
from app.services.account_merge_service import execute_merge
from app.services.referral_reward_service import REASON_CONNECTION_BONUS
from tests.fixtures.sqlite_memory import memory_session


TABLES = list(Base.metadata.sorted_tables)


def _user(uid: int, **kwargs) -> User:
    return User(id=uid, telegram_id=9000 + uid, language='ru', **kwargs)


async def _merge(db, primary_id: int, secondary_id: int) -> None:
    await execute_merge(db, primary_id, secondary_id, deferred_remnawave_deletions=[])
    await db.commit()


async def _events(db) -> list[ReferralConnectionEvent]:
    result = await db.execute(select(ReferralConnectionEvent).order_by(ReferralConnectionEvent.id))
    return list(result.scalars().all())


async def _devices(db) -> list[ReferralRewardDevice]:
    result = await db.execute(select(ReferralRewardDevice).order_by(ReferralRewardDevice.id))
    return list(result.scalars().all())


async def test_event_and_device_of_referrer_move_to_primary(monkeypatch):
    """secondary был пригласившим: обе колонки строки указывают на перенос."""
    async with memory_session(monkeypatch, TABLES) as db:
        db.add_all([_user(1), _user(2), _user(3, referred_by_id=2)])
        await db.flush()
        db.add_all(
            [
                ReferralConnectionEvent(referrer_id=2, referee_id=3, status='rewarded', days_granted=3),
                ReferralRewardDevice(
                    referrer_id=2, referee_id=3, hwid='dev-referrer', source='connection', rewarded=True
                ),
            ]
        )
        await db.commit()

        await _merge(db, 1, 2)

        events = await _events(db)
        assert len(events) == 1
        assert (events[0].referrer_id, events[0].referee_id) == (1, 3)

        devices = await _devices(db)
        assert len(devices) == 1
        assert (devices[0].referrer_id, devices[0].referee_id) == (1, 3)


async def test_event_and_device_of_referee_move_to_primary(monkeypatch):
    """secondary был приглашённым: событие и устройство переезжают на primary."""
    async with memory_session(monkeypatch, TABLES) as db:
        db.add_all([_user(1), _user(2, referred_by_id=4), _user(4)])
        await db.flush()
        db.add_all(
            [
                ReferralConnectionEvent(referrer_id=4, referee_id=2, status='rewarded', days_granted=3),
                ReferralRewardDevice(
                    referrer_id=4, referee_id=2, hwid='dev-referee', source='connection', rewarded=True
                ),
            ]
        )
        await db.commit()

        await _merge(db, 1, 2)

        events = await _events(db)
        assert len(events) == 1
        assert (events[0].referrer_id, events[0].referee_id) == (4, 1)

        devices = await _devices(db)
        assert len(devices) == 1
        assert (devices[0].referrer_id, devices[0].referee_id) == (4, 1)


async def test_event_collision_keeps_primary_terminal_state(monkeypatch):
    """Одно событие на реферала: терминальный статус primary не перезаписывается."""
    async with memory_session(monkeypatch, TABLES) as db:
        db.add_all([_user(1), _user(2, referred_by_id=4), _user(4)])
        await db.flush()
        db.add_all(
            [
                ReferralConnectionEvent(referrer_id=4, referee_id=1, status='rewarded', days_granted=3),
                ReferralConnectionEvent(referrer_id=4, referee_id=2, status='cap_reached'),
            ]
        )
        await db.commit()

        await _merge(db, 1, 2)

        events = await _events(db)
        assert len(events) == 1
        assert events[0].referee_id == 1
        assert events[0].status == 'rewarded'


async def test_event_collision_does_not_touch_other_referrers_ledger(monkeypatch):
    """Удаляется только парная награда, а не все награды реферала.

    У secondary может быть награда за подключение от ДРУГОГО пригласившего —
    она легитимна и должна остаться в его лимите.
    """
    async with memory_session(monkeypatch, TABLES) as db:
        db.add_all([_user(1), _user(2, referred_by_id=4), _user(4), _user(5)])
        await db.flush()
        db.add_all(
            [
                ReferralConnectionEvent(referrer_id=4, referee_id=1, status='rewarded', days_granted=3),
                ReferralEarning(
                    user_id=4,
                    referral_id=1,
                    amount_kopeks=0,
                    reason=REASON_CONNECTION_BONUS,
                    reward_type=ReferralRewardType.DAYS.value,
                    level=1,
                    days_granted=3,
                ),
                ReferralConnectionEvent(referrer_id=4, referee_id=2, status='rewarded', days_granted=3),
                ReferralEarning(
                    user_id=4,
                    referral_id=2,
                    amount_kopeks=0,
                    reason=REASON_CONNECTION_BONUS,
                    reward_type=ReferralRewardType.DAYS.value,
                    level=1,
                    days_granted=3,
                ),
                # Чужая награда: другой пригласивший (5) за того же secondary.
                ReferralEarning(
                    user_id=5,
                    referral_id=2,
                    amount_kopeks=0,
                    reason=REASON_CONNECTION_BONUS,
                    reward_type=ReferralRewardType.DAYS.value,
                    level=1,
                    days_granted=3,
                ),
            ]
        )
        await db.commit()

        await _merge(db, 1, 2)

        earnings = list(
            (
                await db.execute(
                    select(ReferralEarning)
                    .where(ReferralEarning.reason == REASON_CONNECTION_BONUS)
                    .order_by(ReferralEarning.id)
                )
            )
            .scalars()
            .all()
        )
        assert [(row.user_id, row.referral_id) for row in earnings] == [(4, 1), (5, 1)]


async def test_event_collision_also_removes_duplicate_ledger_row(monkeypatch):
    """Коллизия события не оставляет вторую награду: окно 15 дней считает ledger.

    Раньше событие secondary удалялось, а его строка ``referral_connection_bonus``
    переносилась на primary — на одну пару оставались две награды без второго
    события, и лимит съедался дважды.
    """
    async with memory_session(monkeypatch, TABLES) as db:
        db.add_all([_user(1), _user(2, referred_by_id=4), _user(4)])
        await db.flush()
        db.add_all(
            [
                ReferralConnectionEvent(referrer_id=4, referee_id=1, status='rewarded', days_granted=3),
                ReferralEarning(
                    user_id=4,
                    referral_id=1,
                    amount_kopeks=0,
                    reason=REASON_CONNECTION_BONUS,
                    reward_type=ReferralRewardType.DAYS.value,
                    level=1,
                    days_granted=3,
                ),
                ReferralConnectionEvent(referrer_id=4, referee_id=2, status='rewarded', days_granted=3),
                ReferralEarning(
                    user_id=4,
                    referral_id=2,
                    amount_kopeks=0,
                    reason=REASON_CONNECTION_BONUS,
                    reward_type=ReferralRewardType.DAYS.value,
                    level=1,
                    days_granted=3,
                ),
            ]
        )
        await db.commit()

        await _merge(db, 1, 2)

        events = await _events(db)
        assert len(events) == 1
        assert events[0].referee_id == 1

        earnings = list(
            (await db.execute(select(ReferralEarning).where(ReferralEarning.reason == REASON_CONNECTION_BONUS)))
            .scalars()
            .all()
        )
        assert len(earnings) == 1
        assert earnings[0].referral_id == 1
        assert sum(row.days_granted for row in earnings) == 3


async def test_device_collision_keeps_primary_rows_and_transfers_the_rest(monkeypatch):
    """Устройство переносится, только если пары (hwid, source) у primary ещё нет."""
    async with memory_session(monkeypatch, TABLES) as db:
        db.add_all([_user(1), _user(2, referred_by_id=4), _user(4)])
        await db.flush()
        db.add_all(
            [
                ReferralRewardDevice(
                    referrer_id=4, referee_id=1, hwid='shared-hwid', source='connection', rewarded=True
                ),
                ReferralRewardDevice(
                    referrer_id=4, referee_id=2, hwid='shared-hwid', source='connection', rewarded=True
                ),
                ReferralRewardDevice(
                    referrer_id=4, referee_id=2, hwid='unique-hwid', source='connection', rewarded=True
                ),
            ]
        )
        await db.commit()

        await _merge(db, 1, 2)

        devices = await _devices(db)
        assert {(d.referee_id, d.hwid, d.source) for d in devices} == {
            (1, 'shared-hwid', 'connection'),
            (1, 'unique-hwid', 'connection'),
        }
        assert [d.hwid for d in devices].count('shared-hwid') == 1


async def test_cross_referral_rows_become_self_referential_and_are_removed(monkeypatch):
    """Строки между участниками мержа после переноса ссылались бы сами на себя."""
    async with memory_session(monkeypatch, TABLES) as db:
        db.add_all([_user(1), _user(2)])
        await db.flush()
        db.add_all(
            [
                # primary был приглашён secondary.
                ReferralConnectionEvent(referrer_id=2, referee_id=1, status='rewarded', days_granted=3),
                # устройство secondary принесло награду primary.
                ReferralRewardDevice(
                    referrer_id=1, referee_id=2, hwid='cross-hwid', source='connection', rewarded=True
                ),
            ]
        )
        await db.commit()

        await _merge(db, 1, 2)

        assert await _events(db) == []
        assert await _devices(db) == []


@pytest.mark.parametrize('reverse', [False, True])
async def test_merge_direction_does_not_violate_unique_indexes(monkeypatch, reverse):
    """Любое направление мержа проходит без IntegrityError на обоих индексах."""
    async with memory_session(monkeypatch, TABLES) as db:
        db.add_all([_user(1), _user(2, referred_by_id=4), _user(4)])
        await db.flush()
        db.add_all(
            [
                ReferralConnectionEvent(referrer_id=4, referee_id=1, status='rewarded', days_granted=3),
                ReferralConnectionEvent(referrer_id=4, referee_id=2, status='rewarded', days_granted=3),
                ReferralRewardDevice(referrer_id=4, referee_id=1, hwid='same-hwid', source='connection', rewarded=True),
                ReferralRewardDevice(referrer_id=4, referee_id=2, hwid='same-hwid', source='connection', rewarded=True),
            ]
        )
        await db.commit()

        if reverse:
            await _merge(db, 1, 2)
        else:
            await _merge(db, 2, 1)

        events = await _events(db)
        devices = await _devices(db)
        survivor_id = 1 if reverse else 2
        assert [event.referee_id for event in events] == [survivor_id]
        assert [(device.referee_id, device.hwid) for device in devices] == [(survivor_id, 'same-hwid')]
