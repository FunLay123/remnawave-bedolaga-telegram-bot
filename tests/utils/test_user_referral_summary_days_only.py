"""Сводка рефералов считает оплативших по маркерам, а не по пополнениям баланса.

В схеме «только дни» оплата подписки не пополняет баланс, поэтому
``User.has_made_first_topup`` у оплатившего реферала так и остаётся ``False``.
Единственный след покупки — строка-маркер ``referral_first_purchase_registered``
в ledger'е: она принадлежит приглашённому, а ``referral_id`` указывает на
пригласившего.
"""

from datetime import UTC, datetime, timedelta

import pytest

from app.config import settings
from app.database.models import (
    Base,
    ReferralConnectionEvent,
    ReferralEarning,
    Subscription,
    SubscriptionStatus,
    User,
)
from app.services.referral_reward_service import (
    REASON_CONNECTION_BONUS,
    REASON_FIRST_PURCHASE,
    REASON_FIRST_PURCHASE_REGISTERED,
    REASON_REGISTRATION_DAYS_ONLY,
)
from app.utils.user_utils import get_detailed_referral_list, get_user_referral_summary
from tests.fixtures.sqlite_memory import memory_session


TABLES = list(Base.metadata.sorted_tables)


def _user(
    uid: int,
    referred_by_id: int | None = None,
    *,
    has_made_first_topup: bool = False,
    created_at: datetime | None = None,
) -> User:
    user = User(
        id=uid,
        telegram_id=1000 + uid,
        first_name=f'U{uid}',
        language='ru',
        balance_kopeks=0,
        referred_by_id=referred_by_id,
        has_made_first_topup=has_made_first_topup,
    )
    if created_at is not None:
        user.created_at = created_at
    return user


def _marker(user_id: int, referral_id: int) -> ReferralEarning:
    return ReferralEarning(
        user_id=user_id,
        referral_id=referral_id,
        amount_kopeks=0,
        reason=REASON_FIRST_PURCHASE_REGISTERED,
        reward_type='days',
        days_granted=0,
    )


def _connection_event(
    referee_id: int,
    *,
    status: str = 'rewarded',
    days: int = 0,
    connected: bool = True,
) -> ReferralConnectionEvent:
    now = datetime.now(UTC)
    return ReferralConnectionEvent(
        referrer_id=1,
        referee_id=referee_id,
        status=status,
        days_granted=days,
        first_connected_at=now - timedelta(days=1) if connected else None,
        checked_at=now,
    )


def _subscription(
    sub_id: int,
    user_id: int,
    *,
    trial: bool,
    status: str = SubscriptionStatus.ACTIVE.value,
) -> Subscription:
    now = datetime.now(UTC)
    return Subscription(
        id=sub_id,
        user_id=user_id,
        remnawave_short_id=f'sub{sub_id}',
        status=status,
        is_trial=trial,
        start_date=now - timedelta(days=1),
        end_date=now + timedelta(days=30),
        traffic_limit_gb=100,
        device_limit=1,
    )


@pytest.mark.asyncio
async def test_summary_counts_markers_and_referrer_days(monkeypatch):
    monkeypatch.setattr(settings, 'REFERRAL_REWARD_SCHEME', 'days_only')
    async with memory_session(monkeypatch, TABLES) as db:
        # У третьего реферала флаг пополнения True, но маркера нет: в days-only
        # флаг не должен попасть в счётчик. Маркер второго — единственный:
        # уникальный индекс 0136 структурно не даёт продублировать его, поэтому
        # запрос считает строки без COUNT(DISTINCT).
        db.add_all([_user(1), _user(2, referred_by_id=1), _user(3, referred_by_id=1, has_made_first_topup=True)])
        db.add_all(
            [
                _marker(2, 1),
                ReferralEarning(
                    user_id=1,
                    referral_id=2,
                    amount_kopeks=0,
                    reason=REASON_FIRST_PURCHASE,
                    reward_type='days',
                    days_granted=10,
                    created_at=datetime.now(UTC),
                ),
            ]
        )
        await db.commit()

        summary = await get_user_referral_summary(db, 1)

        assert summary['invited_count'] == 2
        assert summary['paid_referrals_count'] == 1
        assert summary['total_earned_days'] == 10
        assert summary['conversion_rate'] == 50.0


@pytest.mark.asyncio
async def test_legacy_summary_keeps_first_topup_counter(monkeypatch):
    """Вне days-only маркеров нет, поэтому счётчик остаётся на флаге пополнения."""
    monkeypatch.setattr(settings, 'REFERRAL_REWARD_SCHEME', 'legacy')
    async with memory_session(monkeypatch, TABLES) as db:
        # Оба реферала с флагом, но маркер только у второго: маркерный счётчик
        # дал бы 1, флаговый — 2. Ожидание 2 доказывает, что режим не перепутан.
        db.add_all(
            [
                _user(1),
                _user(2, referred_by_id=1, has_made_first_topup=True),
                _user(3, referred_by_id=1, has_made_first_topup=True),
            ]
        )
        db.add(_marker(2, 1))
        await db.commit()

        summary = await get_user_referral_summary(db, 1)

        assert summary['invited_count'] == 2
        assert summary['paid_referrals_count'] == 2
        assert summary['conversion_rate'] == 100.0


@pytest.mark.asyncio
async def test_reassigned_referral_moves_paid_count_with_the_invite(monkeypatch):
    """После передачи реферала счётчик оплативших переезжает вместе с ним.

    Раньше маркеры считались по ``referral_id``: старый пригласивший сохранял
    оплатившего, хотя приглашённых у него уже не было, и конверсия превышала
    100%. Теперь оплата считается только у того, к кому реферал привязан сейчас.
    """
    monkeypatch.setattr(settings, 'REFERRAL_REWARD_SCHEME', 'days_only')
    async with memory_session(monkeypatch, TABLES) as db:
        db.add_all([_user(1), _user(2, referred_by_id=1), _user(3)])
        db.add(_marker(2, 1))
        await db.commit()

        before = await get_user_referral_summary(db, 1)
        assert before['invited_count'] == 1
        assert before['paid_referrals_count'] == 1
        assert before['conversion_rate'] == 100.0

        # Админ передал реферала 2 другому пригласившему.
        referred = await db.get(User, 2)
        referred.referred_by_id = 3
        await db.commit()

        old_referrer = await get_user_referral_summary(db, 1)
        new_referrer = await get_user_referral_summary(db, 3)

        assert old_referrer['invited_count'] == 0
        assert old_referrer['paid_referrals_count'] == 0
        assert old_referrer['conversion_rate'] == 0.0
        assert new_referrer['invited_count'] == 1
        assert new_referrer['paid_referrals_count'] == 1
        assert new_referrer['conversion_rate'] == 100.0

        # Список рефералов обязан показывать то же, что сводка: маркер ищется
        # по текущей привязке реферала, а не по историческому referral_id.
        old_list = await get_detailed_referral_list(db, 1)
        new_list = await get_detailed_referral_list(db, 3)

        assert old_list['total_count'] == 0
        assert old_list['referrals'] == []
        assert new_list['total_count'] == 1
        assert new_list['referrals'][0]['id'] == 2
        assert new_list['referrals'][0]['has_first_purchase'] is True


@pytest.mark.asyncio
async def test_detailed_list_marks_first_purchase_per_referral(monkeypatch):
    """В списке рефералов оплата видна по маркеру, а не по флагу пополнения."""
    async with memory_session(monkeypatch, TABLES) as db:
        db.add_all([_user(1), _user(2, referred_by_id=1), _user(3, referred_by_id=1), _user(4)])
        db.add_all(
            [
                _marker(2, 1),
                # Исторический referral_id маркера третьего реферала указывает
                # на прежнего пригласившего, но сам реферал сейчас привязан к
                # user 1 — список обязан показать покупку, как и сводка.
                _marker(3, 4),
                ReferralEarning(
                    user_id=1,
                    referral_id=2,
                    amount_kopeks=0,
                    reason=REASON_FIRST_PURCHASE,
                    reward_type='days',
                    days_granted=10,
                ),
            ]
        )
        await db.commit()

        detailed = await get_detailed_referral_list(db, 1)
        by_id = {row['id']: row for row in detailed['referrals']}

        assert by_id[2]['has_first_purchase'] is True
        assert by_id[3]['has_first_purchase'] is True
        assert by_id[2]['days_earned'] == 10
        # Старое поле остаётся: UI переводится на маркеры отдельной задачей.
        assert by_id[2]['has_made_first_topup'] is False


@pytest.mark.asyncio
async def test_summary_excludes_registration_anchor_from_recent_and_types(monkeypatch):
    """Якорь регистрации — не награда: он не должен вытеснять recent и попадать в типы.

    Фильтр стоит в SQL до LIMIT: иначе пять свежих якорей занимают всю пятёрку,
    и реальная награда исчезает из ленты, хотя она и есть единственная выплата.
    """
    async with memory_session(monkeypatch, TABLES) as db:
        now = datetime.now(UTC)
        # Уникальный индекс 0135 разрешает только один якорь на пару, поэтому
        # пять свежих якорей — это пять разных приглашённых.
        db.add_all([_user(1)] + [_user(uid, referred_by_id=1) for uid in range(2, 7)])
        db.add_all(
            [
                ReferralEarning(
                    user_id=1,
                    referral_id=2 + i,
                    amount_kopeks=0,
                    reason=REASON_REGISTRATION_DAYS_ONLY,
                    reward_type='days',
                    days_granted=0,
                    created_at=now - timedelta(minutes=i),
                )
                for i in range(5)
            ]
            + [
                ReferralEarning(
                    user_id=1,
                    referral_id=2,
                    amount_kopeks=0,
                    reason=REASON_FIRST_PURCHASE,
                    reward_type='days',
                    days_granted=10,
                    created_at=now - timedelta(hours=5),
                )
            ]
        )
        await db.commit()

        summary = await get_user_referral_summary(db, 1)

        assert [row['reason'] for row in summary['recent_earnings']] == [REASON_FIRST_PURCHASE]
        assert REASON_REGISTRATION_DAYS_ONLY not in summary['earnings_by_type']
        assert summary['earnings_by_type'][REASON_FIRST_PURCHASE]['count'] == 1


@pytest.mark.asyncio
async def test_detailed_list_distinguishes_registration_trial_connection_and_purchase(monkeypatch):
    """Один экран различает четыре состояния и ставит их в согласованном порядке."""
    async with memory_session(monkeypatch, TABLES) as db:
        now = datetime.now(UTC)
        db.add_all([_user(1)] + [_user(uid, referred_by_id=1) for uid in range(2, 6)])
        db.add_all(
            [
                # Покупка: маркер и реальные 10 дней награды.
                _marker(2, 1),
                ReferralEarning(
                    user_id=1,
                    referral_id=2,
                    amount_kopeks=0,
                    reason=REASON_FIRST_PURCHASE,
                    reward_type='days',
                    days_granted=10,
                ),
                # Подключение: подтверждённый исход и 3 фактических дня.
                _connection_event(3, status='rewarded', days=3),
                ReferralEarning(
                    user_id=1,
                    referral_id=3,
                    amount_kopeks=0,
                    reason=REASON_CONNECTION_BONUS,
                    reward_type='days',
                    days_granted=3,
                ),
                # Триал: подписка активирована, но платной покупки не было.
                _subscription(10, 4, trial=True, status=SubscriptionStatus.TRIAL.value),
            ]
        )
        await db.commit()

        detailed = await get_detailed_referral_list(db, 1)
        by_id = {row['id']: row for row in detailed['referrals']}

        assert by_id[2]['status_kind'] == 'purchase'
        assert by_id[2]['has_first_purchase'] is True
        assert by_id[2]['days_earned'] == 10
        assert by_id[3]['status_kind'] == 'connection'
        assert by_id[3]['has_connection'] is True
        assert by_id[3]['connection_days'] == 3
        assert by_id[3]['days_earned'] == 3
        assert by_id[4]['status_kind'] == 'trial'
        assert by_id[4]['is_trial_activated'] is True
        assert by_id[5]['status_kind'] == 'registration'
        assert by_id[5]['is_trial_activated'] is False
        assert by_id[5]['has_connection'] is False
        # created_at одинаковый у всех — порядок не проверяем, но все четверо на месте.
        assert len(by_id) == 4
        assert detailed['total_count'] == 4
        assert by_id[2]['created_at'] <= now


@pytest.mark.asyncio
async def test_detailed_list_uses_actual_days_and_purchase_takes_priority(monkeypatch):
    """Сумма — фактические дни, а не цель пары; оплата вытесняет остальные статусы."""
    async with memory_session(monkeypatch, TABLES) as db:
        db.add_all([_user(1), _user(2, referred_by_id=1), _user(3, referred_by_id=1)])
        db.add_all(
            [
                # Аванс 3 + доплата 7 = 10 реальных дней, хотя событие подключения
                # уже закрыто покупкой (pair_covered, 0 дней события).
                _marker(2, 1),
                _connection_event(2, status='pair_covered', days=0),
                ReferralEarning(
                    user_id=1,
                    referral_id=2,
                    amount_kopeks=0,
                    reason=REASON_CONNECTION_BONUS,
                    reward_type='days',
                    days_granted=3,
                ),
                ReferralEarning(
                    user_id=1,
                    referral_id=2,
                    amount_kopeks=0,
                    reason=REASON_FIRST_PURCHASE,
                    reward_type='days',
                    days_granted=7,
                ),
                # Фактическое подключение дало 2 дня (не 10 и не «до 10»).
                _connection_event(3, status='rewarded', days=2),
                ReferralEarning(
                    user_id=1,
                    referral_id=3,
                    amount_kopeks=0,
                    reason=REASON_CONNECTION_BONUS,
                    reward_type='days',
                    days_granted=2,
                ),
            ]
        )
        await db.commit()

        detailed = await get_detailed_referral_list(db, 1)
        by_id = {row['id']: row for row in detailed['referrals']}

        assert by_id[2]['status_kind'] == 'purchase'
        assert by_id[2]['days_earned'] == 10
        assert by_id[2]['connection_days'] == 3
        assert by_id[3]['status_kind'] == 'connection'
        assert by_id[3]['days_earned'] == 2
        assert by_id[3]['connection_days'] == 2


@pytest.mark.asyncio
async def test_detailed_list_refuses_unconfirmed_connection_outcomes(monkeypatch):
    """Технический исход события не выдаёт себя за подтверждённое подключение."""
    async with memory_session(monkeypatch, TABLES) as db:
        db.add_all([_user(1)] + [_user(uid, referred_by_id=1) for uid in range(2, 9)])
        db.add_all(
            [
                # Событие было, но подключение не засчитано: до регистрации,
                # чужое устройство или вне окна. Это не «Подключился».
                _connection_event(2, status='not_new'),
                _connection_event(3, status='hwid_match'),
                _connection_event(4, status='expired', connected=False),
                # А эти исходы доказывают подключение, но бонус не начислен:
                # пара уже оплачена покупкой, лимит исчерпан, цели нет.
                _connection_event(5, status='pair_covered', days=0),
                _connection_event(6, status='cap_reached', days=0),
                _connection_event(7, status='no_target', days=0),
                # Подключение без устройства: факт есть, HWID не подтверждён.
                _connection_event(8, status='no_hwid', days=0),
            ]
        )
        await db.commit()

        detailed = await get_detailed_referral_list(db, 1)
        by_id = {row['id']: row for row in detailed['referrals']}

        for uid in (2, 3, 4):
            assert by_id[uid]['status_kind'] == 'registration'
            assert by_id[uid]['has_connection'] is False
        for uid in (5, 6, 7, 8):
            assert by_id[uid]['status_kind'] == 'connection'
            assert by_id[uid]['has_connection'] is True
            assert by_id[uid]['connection_days'] == 0
            assert by_id[uid]['days_earned'] == 0


@pytest.mark.asyncio
async def test_detailed_list_shows_late_expired_connection(monkeypatch):
    """expired с first_connected_at — подключение вне окна: показываем факт без дней."""
    async with memory_session(monkeypatch, TABLES) as db:
        db.add_all([_user(1), _user(2, referred_by_id=1)])
        db.add(_connection_event(2, status='expired', days=0, connected=True))
        await db.commit()

        detailed = await get_detailed_referral_list(db, 1)
        row = detailed['referrals'][0]

        assert row['status_kind'] == 'connection'
        assert row['has_connection'] is True
        assert row['connection_days'] == 0
        assert row['days_earned'] == 0


@pytest.mark.asyncio
async def test_detailed_list_counts_only_activated_trial(monkeypatch):
    """Черновик PENDING-триала — не активация; оплаченная подписка — не триал."""
    async with memory_session(monkeypatch, TABLES) as db:
        db.add_all([_user(1), _user(2, referred_by_id=1), _user(3, referred_by_id=1), _user(4, referred_by_id=1)])
        db.add_all(
            [
                # Незавершённая покупка триала: человек ещё не активировал его.
                _subscription(10, 2, trial=True, status=SubscriptionStatus.PENDING.value),
                # Истёкший, но настоящий триал: действие было.
                _subscription(11, 3, trial=True, status=SubscriptionStatus.EXPIRED.value),
                # Платная подписка не должна выдаваться за пробный период.
                _subscription(12, 4, trial=False, status=SubscriptionStatus.ACTIVE.value),
            ]
        )
        await db.commit()

        detailed = await get_detailed_referral_list(db, 1)
        by_id = {row['id']: row for row in detailed['referrals']}

        assert by_id[2]['status_kind'] == 'registration'
        assert by_id[2]['is_trial_activated'] is False
        assert by_id[3]['status_kind'] == 'trial'
        assert by_id[3]['is_trial_activated'] is True
        assert by_id[4]['status_kind'] == 'registration'
        assert by_id[4]['is_trial_activated'] is False


@pytest.mark.asyncio
async def test_detailed_list_does_not_mistake_technical_markers_for_actions(monkeypatch):
    """Якорь регистрации, активность и флаг пополнения — не действия реферала."""
    async with memory_session(monkeypatch, TABLES) as db:
        now = datetime.now(UTC)
        active = _user(2, referred_by_id=1, has_made_first_topup=True)
        active.last_activity = now
        db.add_all([_user(1), active])
        db.add(
            ReferralEarning(
                user_id=2,
                referral_id=1,
                amount_kopeks=0,
                reason=REASON_REGISTRATION_DAYS_ONLY,
                reward_type='days',
                days_granted=0,
            )
        )
        await db.commit()

        detailed = await get_detailed_referral_list(db, 1)
        row = detailed['referrals'][0]

        assert row['status_kind'] == 'registration'
        assert row['has_first_purchase'] is False
        assert row['has_connection'] is False
        assert row['is_trial_activated'] is False
        assert row['days_earned'] == 0


@pytest.mark.asyncio
async def test_detailed_list_display_name_never_falls_back_to_generated_id(monkeypatch):
    """Реальный User без имени не печатает ID{telegram_id}/User{id} из full_name."""
    async with memory_session(monkeypatch, TABLES) as db:
        db.add(_user(1))
        nameless = User(
            id=2,
            telegram_id=1002,
            first_name=None,
            last_name=None,
            username=None,
            language='ru',
            balance_kopeks=0,
            referred_by_id=1,
        )
        email_only = User(
            id=3,
            telegram_id=None,
            first_name=None,
            last_name=None,
            username=None,
            email='hidden@example.com',
            auth_type='email',
            language='ru',
            balance_kopeks=0,
            referred_by_id=1,
        )
        db.add_all([nameless, email_only])
        await db.commit()

        detailed = await get_detailed_referral_list(db, 1)
        by_id = {row['id']: row for row in detailed['referrals']}

        # Свойство модели по-прежнему отдаёт технический fallback — именно
        # поэтому UI не должен брать full_name напрямую.
        assert nameless.full_name == 'ID1002'
        assert by_id[2]['full_name'] == 'ID1002'
        assert by_id[2]['display_name'] == 'Пользователь'
        assert email_only.full_name == 'hidden'
        assert by_id[3]['display_name'] == 'Пользователь'


@pytest.mark.asyncio
async def test_detailed_list_loads_flags_in_batches_per_page(monkeypatch):
    """Число запросов не растёт с числом рефералов на странице."""
    async with memory_session(monkeypatch, TABLES) as db:
        db.add_all([_user(1)] + [_user(uid, referred_by_id=1) for uid in range(2, 12)])
        db.add_all([_subscription(uid, uid, trial=True) for uid in range(2, 5)])
        await db.commit()

        original_execute = db.execute
        calls = 0

        async def counting_execute(*args, **kwargs):
            nonlocal calls
            calls += 1
            return await original_execute(*args, **kwargs)

        monkeypatch.setattr(db, 'execute', counting_execute)

        detailed = await get_detailed_referral_list(db, 1, limit=10, offset=0)

        assert len(detailed['referrals']) == 10
        assert detailed['has_next'] is False
        assert detailed['total_pages'] == 1
        # Страница, счётчик, маркеры, начисления, пополнения, триалы, события.
        assert calls == 7


@pytest.mark.asyncio
async def test_detailed_list_eleventh_referral_opens_second_page(monkeypatch):
    """Граница 10/11: десять записей — одна страница, одиннадцатая открывает вторую.

    created_at у всех одинаковый: порядок страниц задаёт User.id.desc(), иначе
    записи могли бы дублироваться или теряться между страницами.
    """
    async with memory_session(monkeypatch, TABLES) as db:
        same_moment = datetime.now(UTC)
        db.add_all([_user(1)] + [_user(uid, referred_by_id=1, created_at=same_moment) for uid in range(2, 13)])
        await db.commit()

        first = await get_detailed_referral_list(db, 1, limit=10, offset=0)
        second = await get_detailed_referral_list(db, 1, limit=10, offset=10)

        assert [row['id'] for row in first['referrals']] == list(range(12, 2, -1))
        assert [row['id'] for row in second['referrals']] == [2]
        assert len(first['referrals']) == 10
        assert first['has_next'] is True
        assert first['total_pages'] == 2
        assert second['has_next'] is False
        assert second['has_prev'] is True
        assert second['current_page'] == 2
