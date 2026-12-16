import secrets
import string
from datetime import UTC, datetime, timedelta

import structlog
from sqlalchemy import and_, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import settings
from app.database.crud.referral import not_referee_directed
from app.database.models import (
    ReferralConnectionEvent,
    ReferralEarning,
    Subscription,
    SubscriptionStatus,
    Transaction,
    TransactionType,
    User,
)
from app.utils.formatters import format_username_link
from app.utils.timezone import local_day_start


logger = structlog.get_logger(__name__)


def format_referrer_info(user: User) -> str:
    """Return formatted referrer info for admin notifications."""

    referred_by_id = getattr(user, 'referred_by_id', None)

    if not referred_by_id:
        return 'Нет'

    try:
        # Проверяем, является ли referrer обычным объектом или InstrumentedList
        # getattr default does NOT catch MissingGreenlet (not an AttributeError),
        # so we wrap in try/except to handle lazy-load failures in async context.
        referrer = getattr(user, 'referrer', None)

        # Если referrer это InstrumentedList или None, то возвращаем информацию по ID
        if referrer is None:
            return f'ID {referred_by_id} (не найден)'

        # Пытаемся получить атрибуты referrer, если они доступны
        referrer_username = getattr(referrer, 'username', None)
        referrer_telegram_id = getattr(referrer, 'telegram_id', None)

        if referrer_username:
            # Тот же вид, что и у близнеца AdminNotificationService._get_referrer_info:
            # иначе в одном уведомлении о пополнении плательщик кликабелен, а реферер нет.
            return f'{format_username_link(referrer_username)} (ID: {referred_by_id})'

        return f'ID {referrer_telegram_id or referred_by_id}'

    except Exception:
        # MissingGreenlet is not a subclass of AttributeError/TypeError,
        # so we must catch broadly to handle lazy-load failures in async context.
        return f'ID {referred_by_id} (ошибка загрузки)'


async def generate_unique_referral_code(db: AsyncSession, telegram_id: int) -> str:
    max_attempts = 10

    for _ in range(max_attempts):
        code = f'ref{"".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(8))}'

        result = await db.execute(select(User).where(User.referral_code == code))
        if not result.scalar_one_or_none():
            return code

    timestamp = str(int(datetime.now(UTC).timestamp()))[-6:]
    return f'ref{timestamp}'


def get_effective_referral_commission_percent(user: User) -> int:
    """Возвращает индивидуальный процент комиссии пользователя или дефолтное значение."""

    percent = getattr(user, 'referral_commission_percent', None)
    source = 'user' if percent is not None else 'default'

    if percent is None:
        percent = settings.REFERRAL_COMMISSION_PERCENT

    if percent < 0 or percent > 100:
        user_id_display = (
            getattr(user, 'telegram_id', None) or getattr(user, 'email', None) or f'#{getattr(user, "id", "unknown")}'
        )
        logger.error('❌ Некорректный процент комиссии', user_id_display=user_id_display, percent=percent)
        return max(0, min(100, settings.REFERRAL_COMMISSION_PERCENT))

    logger.debug(
        'Определён процент комиссии',
        user_id=getattr(user, 'id', None),
        commission_percent=percent,
        source=source,
    )
    return percent


async def mark_user_as_had_paid_subscription(db: AsyncSession, user: User) -> bool:
    try:
        if user.has_had_paid_subscription:
            logger.debug('Пользователь уже отмечен как имевший платную подписку', user_id=user.id)
            return True

        async with db.begin_nested():
            await db.execute(
                update(User)
                .where(User.id == user.id)
                .values(has_had_paid_subscription=True, updated_at=datetime.now(UTC))
            )

        logger.info('✅ Пользователь отмечен как имевший платную подписку', user_id=user.id)
        return True

    except Exception as e:
        logger.error('Ошибка отметки пользователя как имевшего платную подписку', user_id=user.id, error=e)
        return False


async def get_user_referral_summary(db: AsyncSession, user_id: int) -> dict:
    try:
        # Якорь регистрации — нулевая отметка идемпотентности, а не награда.
        # В ленте и типах начислений он выглядит как заработок, поэтому
        # исключается из обеих выборок ниже.
        from app.services.referral_reward_service import REASON_REGISTRATION_DAYS_ONLY

        invited_count_result = await db.execute(select(func.count(User.id)).where(User.referred_by_id == user_id))
        invited_count = invited_count_result.scalar() or 0

        # «Оплатил» зависит от схемы. Маркеры пишет только режим «только дни»:
        # в нём оплата подписки не пополняет баланс, и has_made_first_topup у
        # оплатившего навсегда остаётся False. В legacy/levels маркеров нет, и
        # счётчик обязан по-прежнему опираться на флаг пополнения — иначе вся
        # история установки разом покажет ноль оплативших.
        if settings.is_referral_days_only_scheme():
            from app.services.referral_reward_service import REASON_FIRST_PURCHASE_REGISTERED

            # Считаем маркеры только тех приглашённых, кто СЕЙЧАС привязан к
            # этому пригласившему. Иначе после передачи реферала старому
            # пригласившему оставался бы оплативший без приглашённого, и
            # конверсия превышала бы 100%. DISTINCT не нужен: частичный
            # уникальный индекс маркера гарантирует не более одной строки
            # reason=referral_first_purchase_registered на пользователя.
            paid_referrals_result = await db.execute(
                select(func.count(ReferralEarning.user_id))
                .select_from(ReferralEarning)
                .join(User, User.id == ReferralEarning.user_id)
                .where(
                    User.referred_by_id == user_id,
                    ReferralEarning.reason == REASON_FIRST_PURCHASE_REGISTERED,
                )
            )
        else:
            paid_referrals_result = await db.execute(
                select(func.count(User.id)).where(
                    User.referred_by_id == user_id,
                    User.has_made_first_topup.is_(True),
                )
            )
        paid_referrals_count = int(paid_referrals_result.scalar() or 0)

        # Дни идут отдельной суммой: в копейках такая награда равна нулю, и без
        # своего итога пользователь, которому программа платит днями, видит на
        # экране «заработано 0 ₽» при регулярно приходящих начислениях.
        # not_referee_directed() обязателен именно из-за дней. Строка награды
        # ПРИГЛАШЁННОМУ принадлежит ему самому, и без фильтра пользователь,
        # не пригласивший никого, видит «Приглашено: 0 · Заработано: 7 дн.»,
        # где вторая сторона пары — его собственный пригласивший.
        total_earnings_result = await db.execute(
            select(
                func.coalesce(func.sum(ReferralEarning.amount_kopeks), 0),
                func.coalesce(func.sum(ReferralEarning.days_granted), 0),
            ).where(ReferralEarning.user_id == user_id, not_referee_directed())
        )
        total_earned_kopeks, total_earned_days = total_earnings_result.one()

        month_ago = datetime.now(UTC) - timedelta(days=30)
        month_earnings_result = await db.execute(
            select(
                func.coalesce(func.sum(ReferralEarning.amount_kopeks), 0),
                func.coalesce(func.sum(ReferralEarning.days_granted), 0),
            ).where(
                and_(
                    ReferralEarning.user_id == user_id,
                    ReferralEarning.created_at >= month_ago,
                    not_referee_directed(),
                )
            )
        )
        month_earned_kopeks, month_earned_days = month_earnings_result.one()

        recent_earnings_result = await db.execute(
            select(ReferralEarning)
            .options(selectinload(ReferralEarning.referral))
            .where(
                ReferralEarning.user_id == user_id,
                not_referee_directed(),
                # Фильтр в SQL, а не после выборки: LIMIT 5 иначе занимают
                # свежие якоря регистрации, и реальная награда пропадает.
                ReferralEarning.reason != REASON_REGISTRATION_DAYS_ONLY,
            )
            .order_by(ReferralEarning.created_at.desc())
            .limit(5)
        )
        recent_earnings_raw = recent_earnings_result.scalars().all()

        recent_earnings = []
        for earning in recent_earnings_raw:
            if earning.referral:
                recent_earnings.append(
                    {
                        'amount_kopeks': earning.amount_kopeks,
                        'reason': earning.reason,
                        'referral_name': earning.referral.full_name,
                        'created_at': earning.created_at,
                        'days_granted': int(getattr(earning, 'days_granted', 0) or 0),
                        'level': int(getattr(earning, 'level', 1) or 1),
                        'reward_type': getattr(earning, 'reward_type', 'money'),
                        'tariff_id': getattr(earning, 'tariff_id', None),
                    }
                )

        earnings_by_type = {}
        earnings_by_type_result = await db.execute(
            select(
                ReferralEarning.reason,
                func.count(ReferralEarning.id).label('count'),
                func.coalesce(func.sum(ReferralEarning.amount_kopeks), 0).label('total_amount'),
                func.coalesce(func.sum(ReferralEarning.days_granted), 0).label('total_days'),
            )
            .where(
                ReferralEarning.user_id == user_id,
                not_referee_directed(),
                ReferralEarning.reason != REASON_REGISTRATION_DAYS_ONLY,
            )
            .group_by(ReferralEarning.reason)
        )

        for row in earnings_by_type_result:
            earnings_by_type[row.reason] = {
                'count': row.count,
                'total_amount_kopeks': row.total_amount,
                'total_days': int(row.total_days or 0),
            }

        active_result = await db.execute(
            select(func.count(func.distinct(User.id)))
            .join(Subscription, User.id == Subscription.user_id)
            .where(
                User.referred_by_id == user_id,
                Subscription.status == SubscriptionStatus.ACTIVE.value,
                Subscription.end_date > func.now(),
            )
        )
        active_referrals_count = active_result.scalar() or 0

        return {
            'invited_count': invited_count,
            'paid_referrals_count': paid_referrals_count,
            'active_referrals_count': active_referrals_count,
            'total_earned_kopeks': total_earned_kopeks,
            'total_earned_days': int(total_earned_days or 0),
            'month_earned_kopeks': month_earned_kopeks,
            'month_earned_days': int(month_earned_days or 0),
            'recent_earnings': recent_earnings,
            'earnings_by_type': earnings_by_type,
            'conversion_rate': round((paid_referrals_count / invited_count * 100) if invited_count > 0 else 0, 1),
        }

    except Exception as e:
        logger.error('Ошибка получения статистики рефералов для пользователя', user_id=user_id, error=e)
        return {
            'invited_count': 0,
            'paid_referrals_count': 0,
            'active_referrals_count': 0,
            'total_earned_kopeks': 0,
            'total_earned_days': 0,
            'month_earned_kopeks': 0,
            'month_earned_days': 0,
            'recent_earnings': [],
            'earnings_by_type': {},
            'conversion_rate': 0.0,
        }


# Исходы события подключения, которые действительно подтверждают, что реферал
# подключился. Остальные строки — не действие пользователя: not_new
# (подключение до регистрации) и hwid_match (чужое устройство). expired
# неоднозначен: без first_connected_at подключения не было, а с отметкой —
# было, но вне бонусного окна; его проверяем отдельно. В подтверждённых
# исходах дни могли не начислиться: пара уже оплачена покупкой, лимит исчерпан
# или начислять было некуда.
_CONFIRMED_CONNECTION_STATUSES = frozenset(
    {
        'rewarded',
        'pair_covered',
        'cap_reached',
        'no_target',
        'no_hwid',
    }
)


def referral_display_name(referral: User) -> str:
    """Имя для списка без технических fallback-идентификаторов.

    ``User.full_name`` при отсутствии имени отдаёт ``ID{telegram_id}``,
    ``User{id}`` или локальную часть email. Печатать их в Telegram нельзя:
    это внутренние идентификаторы/адрес, а не имя. Поэтому берём только
    настоящее имя или username, иначе нейтральное «Пользователь».
    """
    name = ' '.join(part.strip() for part in (referral.first_name, referral.last_name) if part and part.strip())
    if name:
        return name
    username = (referral.username or '').strip()
    if username:
        return username
    return 'Пользователь'


async def get_detailed_referral_list(db: AsyncSession, user_id: int, limit: int = 20, offset: int = 0) -> dict:
    try:
        referrals_result = await db.execute(
            select(User)
            .where(User.referred_by_id == user_id)
            # created_at может совпасть у пачки регистраций: без второго ключа
            # страницы 10/11 теряли и дублировали записи.
            .order_by(User.created_at.desc(), User.id.desc())
            .offset(offset)
            .limit(limit)
        )
        referrals = referrals_result.scalars().all()

        total_count_result = await db.execute(select(func.count(User.id)).where(User.referred_by_id == user_id))
        total_count = total_count_result.scalar() or 0

        # Все признаки страницы собираются пакетно: число запросов не растёт с
        # числом рефералов. Маркер первой покупки — единственный источник правды
        # об оплате в схеме «только дни»: has_made_first_topup там не
        # выставляется. Маркер ищется по самому рефералу (страница уже содержит
        # только тех, кто сейчас привязан к user_id). Исторический referral_id в
        # маркере не проверяем: после передачи реферала сводка считает оплату по
        # текущей привязке, и список обязан показывать то же самое.
        from app.services.referral_reward_service import (
            REASON_CONNECTION_BONUS,
            REASON_FIRST_PURCHASE_REGISTERED,
        )

        referral_ids = [referral.id for referral in referrals]
        referrals_with_first_purchase: set[int] = set()
        earned_money: dict[int, int] = {}
        earned_days: dict[int, int] = {}
        connection_days: dict[int, int] = {}
        topups_by_referral: dict[int, int] = {}
        trial_activated: set[int] = set()
        confirmed_connections: set[int] = set()

        if referral_ids:
            # DISTINCT не нужен: повторы схлопнет set, а группировка здесь не
            # выполняется — фильтр лишь проверяет наличие маркера у реферала.
            markers_result = await db.execute(
                select(ReferralEarning.user_id).where(
                    ReferralEarning.user_id.in_(referral_ids),
                    ReferralEarning.reason == REASON_FIRST_PURCHASE_REGISTERED,
                )
            )
            referrals_with_first_purchase = set(markers_result.scalars().all())

            earnings_result = await db.execute(
                select(
                    ReferralEarning.referral_id,
                    ReferralEarning.reason,
                    func.coalesce(func.sum(ReferralEarning.amount_kopeks), 0),
                    func.coalesce(func.sum(ReferralEarning.days_granted), 0),
                )
                .where(
                    ReferralEarning.user_id == user_id,
                    ReferralEarning.referral_id.in_(referral_ids),
                    not_referee_directed(),
                )
                .group_by(ReferralEarning.referral_id, ReferralEarning.reason)
            )
            for referral_id, reason, amount_kopeks, days_granted in earnings_result.all():
                earned_money[referral_id] = earned_money.get(referral_id, 0) + int(amount_kopeks or 0)
                earned_days[referral_id] = earned_days.get(referral_id, 0) + int(days_granted or 0)
                if reason == REASON_CONNECTION_BONUS:
                    # Только фактические дни за подключение, а не целевая сумма
                    # пары: в авансе и при нулевой награде они различаются.
                    connection_days[referral_id] = connection_days.get(referral_id, 0) + int(days_granted or 0)

            topups_result = await db.execute(
                select(Transaction.user_id, func.count(Transaction.id))
                .where(
                    Transaction.user_id.in_(referral_ids),
                    Transaction.type == TransactionType.DEPOSIT.value,
                    Transaction.is_completed.is_(True),
                )
                .group_by(Transaction.user_id)
            )
            topups_by_referral = {user_id_: int(count or 0) for user_id_, count in topups_result.all()}

            # Активированный триал — не черновик PENDING: незавершённая оплата
            # не должна выглядеть как действие реферала. Истёкший триал остаётся
            # активированным: он действительно был.
            trials_result = await db.execute(
                select(Subscription.user_id)
                .where(
                    Subscription.user_id.in_(referral_ids),
                    Subscription.is_trial.is_(True),
                    Subscription.status != SubscriptionStatus.PENDING.value,
                )
                .distinct()
            )
            trial_activated = set(trials_result.scalars().all())

            events_result = await db.execute(
                select(
                    ReferralConnectionEvent.referee_id,
                    ReferralConnectionEvent.status,
                    ReferralConnectionEvent.first_connected_at,
                ).where(ReferralConnectionEvent.referee_id.in_(referral_ids))
            )
            for referee_id, status, first_connected_at in events_result.all():
                if status in _CONFIRMED_CONNECTION_STATUSES or (status == 'expired' and first_connected_at is not None):
                    confirmed_connections.add(referee_id)

        detailed_referrals = []
        for referral in referrals:
            days_from_referral = earned_days.get(referral.id, 0)
            # Дни — только фактическая выплата из леджера. Событие подтверждает
            # действие, но не сумму: в pair_covered награды за подключение нет,
            # а после передачи реферала чужие дни приписывать нельзя.
            days_for_connection = connection_days.get(referral.id, 0)
            has_connection = referral.id in confirmed_connections or referral.id in connection_days
            has_first_purchase = referral.id in referrals_with_first_purchase
            is_trial_activated = referral.id in trial_activated

            if has_first_purchase:
                status_kind = 'purchase'
            elif has_connection:
                status_kind = 'connection'
            elif is_trial_activated:
                status_kind = 'trial'
            else:
                status_kind = 'registration'

            days_since_registration = (datetime.now(UTC) - referral.created_at).days

            days_since_activity = None
            if referral.last_activity:
                days_since_activity = (datetime.now(UTC) - referral.last_activity).days

            detailed_referrals.append(
                {
                    'id': referral.id,
                    'telegram_id': referral.telegram_id,
                    'full_name': referral.full_name,
                    'display_name': referral_display_name(referral),
                    'username': referral.username,
                    'created_at': referral.created_at,
                    'days_earned': days_from_referral,
                    'last_activity': referral.last_activity,
                    'has_made_first_topup': referral.has_made_first_topup,
                    'has_first_purchase': has_first_purchase,
                    'has_connection': has_connection,
                    'connection_days': days_for_connection,
                    'is_trial_activated': is_trial_activated,
                    'status_kind': status_kind,
                    'balance_kopeks': referral.balance_kopeks,
                    'total_earned_kopeks': earned_money.get(referral.id, 0),
                    'topups_count': topups_by_referral.get(referral.id, 0),
                    'days_since_registration': days_since_registration,
                    'days_since_activity': days_since_activity,
                    'status': 'active' if days_since_activity is not None and days_since_activity <= 30 else 'inactive',
                }
            )

        return {
            'referrals': detailed_referrals,
            'total_count': total_count,
            'has_next': offset + limit < total_count,
            'has_prev': offset > 0,
            'current_page': (offset // limit) + 1,
            'total_pages': (total_count + limit - 1) // limit,
        }

    except Exception as e:
        logger.error('Ошибка получения списка рефералов для пользователя', user_id=user_id, error=e)
        return {
            'referrals': [],
            'total_count': 0,
            'has_next': False,
            'has_prev': False,
            'current_page': 1,
            'total_pages': 1,
        }


async def get_referral_analytics(db: AsyncSession, user_id: int) -> dict:
    from app.services.referral_reward_service import REASON_REGISTRATION_DAYS_ONLY

    try:
        now = datetime.now(UTC)
        periods = {
            'today': local_day_start(now),
            'week': now - timedelta(days=7),
            'month': now - timedelta(days=30),
            'quarter': now - timedelta(days=90),
        }

        # Дни считаются рядом с деньгами: на «дневной» программе все периоды
        # показывали ноль при регулярно приходящих начислениях.
        earnings_by_period = {}
        days_by_period = {}
        for period_name, start_date in periods.items():
            result = await db.execute(
                select(
                    func.coalesce(func.sum(ReferralEarning.amount_kopeks), 0),
                    func.coalesce(func.sum(ReferralEarning.days_granted), 0),
                ).where(
                    and_(
                        ReferralEarning.user_id == user_id,
                        ReferralEarning.created_at >= start_date,
                        not_referee_directed(),
                    )
                )
            )
            period_money, period_days = result.one()
            earnings_by_period[period_name] = period_money or 0
            days_by_period[period_name] = int(period_days or 0)

        top_referrals_result = await db.execute(
            select(
                ReferralEarning.referral_id,
                func.coalesce(func.sum(ReferralEarning.amount_kopeks), 0).label('total_earned'),
                func.coalesce(func.sum(ReferralEarning.days_granted), 0).label('total_days'),
                func.count(ReferralEarning.id).label('earnings_count'),
            )
            .where(
                ReferralEarning.user_id == user_id,
                not_referee_directed(),
                # Якорь регистрации не награда: без фильтра он даёт нулевого
                # «заработавшего» в топ-5 и ложное «(1 начислений)».
                ReferralEarning.reason != REASON_REGISTRATION_DAYS_ONLY,
            )
            .group_by(ReferralEarning.referral_id)
            # Дни участвуют в сортировке: на «дневной» программе все суммы равны
            # нулю, и в топ-5 попадали случайные пятеро, а реферал, принёсший
            # больше всех дней, из списка выпадал.
            .order_by(
                func.sum(ReferralEarning.amount_kopeks).desc(),
                func.sum(ReferralEarning.days_granted).desc(),
            )
            .limit(5)
        )

        top_referrals = []
        for row in top_referrals_result:
            referral_result = await db.execute(select(User).where(User.id == row.referral_id))
            referral = referral_result.scalar_one_or_none()
            if referral:
                top_referrals.append(
                    {
                        'referral_name': referral.full_name,
                        'total_earned_kopeks': row.total_earned,
                        'total_earned_days': int(row.total_days or 0),
                        'earnings_count': row.earnings_count,
                    }
                )

        return {
            'earnings_by_period': earnings_by_period,
            'days_by_period': days_by_period,
            'top_referrals': top_referrals,
        }

    except Exception as e:
        logger.error('Ошибка получения аналитики рефералов для пользователя', user_id=user_id, error=e)
        return {
            'earnings_by_period': {'today': 0, 'week': 0, 'month': 0, 'quarter': 0},
            'days_by_period': {'today': 0, 'week': 0, 'month': 0, 'quarter': 0},
            'top_referrals': [],
        }
