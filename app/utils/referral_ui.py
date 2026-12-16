"""Экран партнёрки для схемы «только дни».

В этой схеме реферальная программа не платит деньгами: бонус — дни подписки.
Поэтому экран не показывает уровни, комиссии, QR и вывод средств — только
статистику в днях, ссылку, кнопку «Пригласить» и список рефералов. Человеку
без подписки начислять дни некуда, и вместо бесполезной ссылки он получает
CTA триала (или переход в «Мою подписку», если триал уже недоступен).
"""

from __future__ import annotations

import html
from collections.abc import Sequence
from typing import TYPE_CHECKING
from urllib.parse import quote

import structlog
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import inspect as sa_inspect

from app.config import settings
from app.database.models import SubscriptionStatus
from app.utils.referral_eligibility import is_referral_reward_target
from app.utils.timezone import format_local_datetime


if TYPE_CHECKING:
    from app.services.referral_connection_service import ConnectionBonusStatus


logger = structlog.get_logger(__name__)

# Название сервиса в тексте приглашения. Бренд в пользовательских текстах бота
# задан строкой (так же, как в TRIAL_EXPIRED), а не настройкой.
SERVICE_NAME = 'Asteria'

# Общий отступ для строк бонусов и статусов рефералов.
BONUS_INDENT = ' ' * 7


def _emoji(emoji_id: str, fallback: str) -> str:
    """Кастомная эмодзи с запасным символом для клиентов без premium."""
    return f'<tg-emoji emoji-id="{emoji_id}">{fallback}</tg-emoji>'


# ID иконок согласованных макетов. Один источник правды: те же значки нужны в
# уведомлениях (№5–6), записях списка рефералов (№12) и главном меню (№1).
ICON_INVITE_ID = '5235695112419303615'
ICON_OWN_ID = '5335020345717973061'
ICON_FRIEND_ID = '5334829606220354437'
ICON_STATS_ID = '5460980668378931880'
ICON_PEOPLE_ID = '5116368680279606270'
ICON_PAID_ID = '5298988357538328017'
ICON_EARNED_ID = '5258165702707125574'
ICON_LINK_ID = '5332588449335628124'
ICON_SHARE_ID = '5334552404736104314'
ICON_LIST_ID = '5258274739041883702'
ICON_NEW_ID = '5296372434692234934'
ICON_HEADER_ID = '5359415772844152891'
ICON_HOME_ID = '5314310000531766389'
ICON_INVITE_BUTTON_ID = '5343636681473935403'
ICON_SUBSCRIPTION_ID = '5431374840332302296'
ICON_CONNECT_ID = '5084923566848213749'
ICON_BULLET_ID = '5307554373457440075'
ICON_SUB_ID = '5276288708054624909'
ICON_CHECK_ID = '5116414868357907335'
ICON_TRIAL_ID = '5123359615727174427'

ICON_INVITE = _emoji(ICON_INVITE_ID, '🤝')
ICON_OWN = _emoji(ICON_OWN_ID, '💠')
ICON_FRIEND = _emoji(ICON_FRIEND_ID, '🎁')
ICON_STATS = _emoji(ICON_STATS_ID, '📊')
ICON_PEOPLE = _emoji(ICON_PEOPLE_ID, '👥')
ICON_PAID = _emoji(ICON_PAID_ID, '💳')
ICON_EARNED = _emoji(ICON_EARNED_ID, '🎁')
ICON_LINK = _emoji(ICON_LINK_ID, '🔗')
ICON_LIST = _emoji(ICON_LIST_ID, '👥')
ICON_NEW = _emoji(ICON_NEW_ID, '❤️')
ICON_HEADER = _emoji(ICON_HEADER_ID, '🎉')
ICON_CONNECT = _emoji(ICON_CONNECT_ID, '🔌')
ICON_BULLET = _emoji(ICON_BULLET_ID, '⚪️')
ICON_SUB = _emoji(ICON_SUB_ID, '💰')
ICON_CHECK = _emoji(ICON_CHECK_ID, '✅')
# №12.1 просит тот же check-ID с подарочным запасным символом: без custom
# emoji клиент должен увидеть подарок, а не галочку.
ICON_CHECK_GIFT = _emoji(ICON_CHECK_ID, '🎁')
ICON_TRIAL = _emoji(ICON_TRIAL_ID, '⏳')


def has_eligible_subscription(user) -> bool:
    """Есть ли подписка, к которой можно применить бонусные дни.

    Требует загруженных связей ``subscriptions`` и ``subscription.tariff``:
    у ORM-объекта иначе будет ленивая подгрузка в async-контексте, поэтому
    вызывающий код обязан вызвать :func:`ensure_subscriptions_loaded`.
    """
    return any(is_referral_reward_target(subscription) for subscription in (getattr(user, 'subscriptions', None) or []))


def is_trial_available_for_referral(user) -> bool:
    """Может ли пользователь получить триал прямо с экрана партнёрки."""
    if settings.TRIAL_DURATION_DAYS <= 0:
        return False
    if settings.is_trial_disabled_for_user(getattr(user, 'auth_type', 'telegram')):
        return False
    if user.is_trial_already_used():
        return False
    return not any(
        (getattr(subscription, 'status', '') or '').lower()
        in {SubscriptionStatus.ACTIVE.value, SubscriptionStatus.TRIAL.value, SubscriptionStatus.LIMITED.value}
        for subscription in (getattr(user, 'subscriptions', None) or [])
    )


async def ensure_subscriptions_loaded(db, user) -> None:
    """Гарантирует загруженные ``subscriptions`` и ``tariff`` до проверки.

    Middleware обычно грузит их через selectinload, но экран не должен на это
    полагаться: незагруженная связь в async-сессии падает при обращении, а при
    неаккуратном чтении выглядит пустой — и действующий подписчик превращается
    в «без подписки». ``tariff`` нужен предикату: по нему отсекается суточный
    тариф, которому бонусные дни не начисляются.
    """
    try:
        unloaded = sa_inspect(user).unloaded
    except Exception:
        # Не ORM-объект (например, тестовый двойник) — проверять нечего.
        return
    if 'subscriptions' in unloaded:
        await db.refresh(user, ['subscriptions'])

    for subscription in getattr(user, 'subscriptions', None) or []:
        try:
            subscription_unloaded = sa_inspect(subscription).unloaded
        except Exception:
            continue
        if 'tariff' in subscription_unloaded:
            await db.refresh(subscription, ['tariff'])


def _days_word(days: int) -> str:
    """Склонение слова «день» для числа в подписи бонуса."""
    days = abs(int(days))
    if days % 10 == 1 and days % 100 != 11:
        return 'день'
    if 2 <= days % 10 <= 4 and not 12 <= days % 100 <= 14:
        return 'дня'
    return 'дней'


def _days_genitive(days: int) -> str:
    """Склонение после «до» и «от»: до 1 дня, до 2 дней, до 21 дня."""
    days = abs(int(days))
    return 'дня' if days % 10 == 1 and days % 100 != 11 else 'дней'


def _trial_base_days(explicit: int | None) -> int:
    """Базовая длительность триала: из действующего тарифа либо из настроек.

    Экран обещает другу базовый срок плюс реферальный бонус, поэтому база
    приходит от вызывающего кода (тарифный ``trial_duration_days``), а
    настройка — лишь запасной вариант.
    """
    if explicit is None:
        return max(0, int(settings.TRIAL_DURATION_DAYS or 0))
    return max(0, int(explicit))


async def load_connection_bonus(db, user_id: int) -> ConnectionBonusStatus | None:
    """Состояние лимита подключений для экрана партнёрки.

    ``None`` — бонус выключен или статистика не загрузилась: экран обходится
    без блока прогресса, правила за друзей от этого не меняются. Единая точка
    нужна, чтобы перерисовка после триала не теряла блок, который виден при
    обычном входе.
    """
    if not settings.is_referral_connection_bonus_enabled():
        return None

    from app.services.referral_connection_service import referral_connection_service

    try:
        return await referral_connection_service.get_bonus_status(db, user_id)
    except Exception as error:
        logger.warning(
            'Не удалось получить состояние бонуса за подключение для экрана партнёрки',
            user_id=user_id,
            error=error,
        )
        return None


def is_trial_promisable(auth_type: str = 'telegram') -> bool:
    """Можно ли обещать триал новому другу (№2, 4, 12, 13).

    ``TRIAL_DISABLED_FOR`` выключает триал всем новым пользователям типа,
    поэтому при положительной базе из тарифа обещать его нельзя. Использованный
    триал пригласившего — личное состояние, а не глобальный запрет: его
    проверяет ``is_trial_available_for_referral``.
    """
    if settings.TRIAL_DURATION_DAYS <= 0:
        return False
    return not settings.is_trial_disabled_for_user(auth_type)


async def resolve_trial_base_days(db, user) -> int:
    """Базовая длительность триала по действующему тарифу, без бонуса другу.

    Собранный срок уже включает реферальный бонус, если он применим к самому
    пользователю; вычитание возвращает базу, которую увидит приглашённый друг.
    Сбой тарифного резолвера не должен ломать экран — тогда берётся настройка.
    """
    from app.services.trial_activation_service import (
        get_base_trial_duration_days,
        get_effective_trial_days_from_db,
    )

    try:
        total_days = await get_effective_trial_days_from_db(db, user)
    except Exception as error:
        logger.warning('Не удалось определить срок триала по тарифу для экрана партнёрки', error=str(error))
        return _trial_base_days(None)
    return max(0, get_base_trial_duration_days(user, total_days))


def _connection_advance_days(pair_target_days: int) -> int:
    """Дни за первое подключение друга.

    Это аванс внутри общего бонуса за друга: больше цели он быть не может,
    иначе остаток за покупку стал бы отрицательным.
    """
    if not settings.is_referral_connection_bonus_enabled():
        return 0
    advance_days = max(0, int(settings.REFERRAL_CONNECTION_BONUS_DAYS or 0))
    if advance_days > 0 and pair_target_days > 0:
        advance_days = min(advance_days, pair_target_days)
    return advance_days


def build_own_bonus_lines(*, pair_target_days: int | None = None) -> list[str]:
    """Бонусы пригласившему — строки блока «Ваши бонусы» (№2, 5, 6, 14).

    Подключение и первая покупка — части одной суммы за друга, поэтому экран
    называет остаток, а не складывает 3 и 10 в 13.
    """
    target_days = (
        settings.get_referral_first_purchase_referrer_days() if pair_target_days is None else max(0, pair_target_days)
    )
    advance_days = _connection_advance_days(target_days)
    min_period_days = max(0, int(settings.REFERRAL_FIRST_PURCHASE_MIN_PERIOD_DAYS or 0))
    purchase_terms = f'за его первую покупку от {min_period_days} {_days_genitive(min_period_days)}'

    lines: list[str] = []
    if advance_days > 0:
        days_text = f'+{advance_days} {_days_word(advance_days)}'
        lines.append(f'{BONUS_INDENT}<b>{days_text}</b> за первое подключение друга')
    if target_days > advance_days:
        if advance_days > 0:
            lines.append(f'{BONUS_INDENT}Оставшиеся дни — {purchase_terms}')
        else:
            days_text = f'+{target_days} {_days_word(target_days)}'
            lines.append(f'{BONUS_INDENT}<b>{days_text}</b> {purchase_terms}')
    return lines


def build_friend_bonus_lines(
    *,
    trial_base_days: int | None = None,
    include_trial: bool = True,
    include_purchase: bool = True,
) -> list[str]:
    """Бонусы приглашённому — строки блока «Бонусы друга» (№2, 5, 6).

    ``include_trial``/``include_purchase`` нужны конкретному другу: уже
    использованный триал или учтённая первая покупка делают строку ложной.
    Экран партнёрки оставляет обе включёнными — это общее предложение.
    """
    base_days = _trial_base_days(trial_base_days)
    trial_bonus_days = max(0, int(settings.REFERRAL_TRIAL_BONUS_DAYS or 0))
    referee_days = settings.get_referral_first_purchase_referee_days()
    min_period_days = max(0, int(settings.REFERRAL_FIRST_PURCHASE_MIN_PERIOD_DAYS or 0))

    lines: list[str] = []
    if include_trial and base_days > 0 and trial_bonus_days > 0 and is_trial_promisable():
        trial_days = base_days + trial_bonus_days
        days_text = f'{trial_days} {_days_word(trial_days)}'
        lines.append(f'{BONUS_INDENT}<b>{days_text}</b> пробного периода вместо {base_days}')
    if include_purchase and referee_days > 0:
        days_text = f'+{referee_days} {_days_word(referee_days)}'
        lines.append(
            f'{BONUS_INDENT}<b>{days_text}</b> за первую покупку от {min_period_days} {_days_genitive(min_period_days)}'
        )
    return lines


def bonus_block(icon: str, title: str, lines: Sequence[str]) -> str:
    """Подзаголовок блока бонусов и его строки без пустой строки между ними."""
    if not lines:
        return ''
    return '\n'.join([f'{icon} <b>{title}</b>', *lines])


def _referrer_has_rewards() -> bool:
    """Есть ли у пригласившего хоть одна награда за друга.

    Обе награды нулевые — экран не имеет права обещать «бонусы за каждого»:
    сервис ничего не начислит.
    """
    return bool(build_own_bonus_lines())


def referrer_pair_total_days(*, purchase_possible: bool = True) -> int:
    """Сколько максимум можно получить за одного друга.

    Обычно это цель за первую покупку. Если покупка уже была учтена, остаётся
    только аванс за подключение — он самостоятелен при нулевой настройке
    покупки.
    """
    target_days = settings.get_referral_first_purchase_referrer_days() if purchase_possible else 0
    target_days = max(0, int(target_days or 0))
    return max(target_days, _connection_advance_days(target_days))


def invite_pitch(*, possessive: bool = False) -> str:
    """Вводная строка: общая сумма за друга из настроек, без выдуманных чисел.

    Одна и та же фраза нужна экрану партнёрки (№2), пустому списку рефералов
    (№12.1), уведомлению покупателя (№9) и объединённому чеку (№14). Форма
    «своих друзей» — только у №9, поэтому она включается явно.
    """
    lead = 'Приглашайте своих друзей' if possessive else 'Приглашайте друзей'
    target_days = settings.get_referral_first_purchase_referrer_days()
    if not _referrer_has_rewards():
        return f'{lead} в {SERVICE_NAME}!'
    if target_days > 0:
        return f'{lead} и получайте до <b>{target_days} {_days_genitive(target_days)}</b> подписки за каждого!'
    return f'{lead} и получайте бонусы за каждого!'


def notification_button(
    text: str,
    callback_data: str,
    icon_id: str | None = None,
    *,
    primary: bool = False,
) -> InlineKeyboardButton:
    """Кнопка уведомления с кастомной иконкой; синяя — только при ``primary``."""
    kwargs: dict[str, object] = {'text': text, 'callback_data': callback_data}
    if icon_id:
        kwargs['icon_custom_emoji_id'] = icon_id
    if primary:
        kwargs['style'] = 'primary'
    return InlineKeyboardButton(**kwargs)


def _bonus_days_phrase(days: int) -> str:
    """«10 бонусных дней», «1 бонусный день», «2 бонусных дня»."""
    days = abs(int(days))
    if days % 10 == 1 and days % 100 != 11:
        return f'{days} бонусный день'
    if 2 <= days % 10 <= 4 and not 12 <= days % 100 <= 14:
        return f'{days} бонусных дня'
    return f'{days} бонусных дней'


def build_referrer_registration_notice(
    referee_name: str,
    *,
    purchase_possible: bool,
    rewards_enabled: bool = True,
) -> str:
    """№5: пригласившему о регистрации друга.

    ``purchase_possible=False`` (покупка уже учтена) оставляет только аванс за
    подключение: обещать остаток за первую покупку нельзя. ``rewards_enabled``
    снимает блок и итог целиком, когда программа выключена.
    """
    own_lines = build_own_bonus_lines(pair_target_days=None if purchase_possible else 0) if rewards_enabled else []
    block = bonus_block(ICON_INVITE, 'Ваши бонусы', own_lines)
    parts = [
        f'{ICON_NEW} <b>Друг присоединился!</b>',
        f'По вашей ссылке зарегистрировался {html.escape(referee_name)}.',
    ]
    if block:
        parts.append(block)
    total_days = referrer_pair_total_days(purchase_possible=purchase_possible) if rewards_enabled else 0
    if total_days > 0:
        parts.append(
            f'Всего за этого друга вы можете получить до <b>{total_days} {_days_genitive(total_days)}</b> подписки.'
        )
    return '\n\n'.join(parts)


def build_referee_welcome_notice(
    referrer_name: str,
    *,
    trial_base_days: int | None = None,
    trial_available: bool = True,
    purchase_possible: bool = True,
    rewards_enabled: bool = True,
) -> str:
    """№6: приветствие приглашённому с его подарками.

    Строки показываются только для реально доступных подарков: использованный
    триал и уже учтённая первая покупка не обещаются.
    """
    lines = (
        build_friend_bonus_lines(
            trial_base_days=trial_base_days,
            include_trial=trial_available,
            include_purchase=purchase_possible,
        )
        if rewards_enabled
        else []
    )
    block = bonus_block(ICON_INVITE, 'Ваши подарки', lines)
    parts = [
        f'{ICON_HEADER} <b>Добро пожаловать!</b>',
        f'Вы присоединились по приглашению пользователя {html.escape(referrer_name)}.',
    ]
    if block:
        parts.append(block)
    return '\n\n'.join(parts)


def build_connection_notice(days: int, *, remaining_days: int = 0) -> str:
    """№7: пригласившему о первом подключении друга.

    ``remaining_days`` — фактический остаток до цели за друга. Ноль означает,
    что доплата за покупку невозможна, и строку обещания печатать нельзя.
    """
    days = max(0, int(days))
    parts = [
        f'{ICON_INVITE} <b>Друг подключился!</b>',
        f'Ваша подписка продлена на <b>{days} {_days_word(days)}</b>.',
    ]
    remaining_days = max(0, int(remaining_days))
    if remaining_days > 0:
        min_period_days = max(0, int(settings.REFERRAL_FIRST_PURCHASE_MIN_PERIOD_DAYS or 0))
        parts.append(
            f'{ICON_OWN} Получите ещё <b>{remaining_days} {_days_word(remaining_days)}</b>, '
            f'когда друг впервые оплатит подписку от {min_period_days} {_days_genitive(min_period_days)}.'
        )
    return '\n\n'.join(parts)


def build_referrer_purchase_notice(referrer_days: int, *, advance_days: int = 0) -> str:
    """№8: пригласившему о первой покупке друга.

    ``advance_days`` — фактически выданный аванс за подключение. С ним сумма
    за друга складывается из двух частей и называется итогом; без него друг
    оплатил полную награду сразу. ``referrer_days=0`` — сообщения нет.
    """
    referrer_days = max(0, int(referrer_days))
    if referrer_days <= 0:
        return ''
    advance_days = max(0, int(advance_days))
    if advance_days > 0:
        total_days = advance_days + referrer_days
        body = (
            f'Ваша подписка продлена ещё на <b>{referrer_days} {_days_word(referrer_days)}</b>.\n\n'
            f'{ICON_OWN} Всего за этого друга вы получили <b>{total_days} {_days_word(total_days)}</b> подписки.'
        )
    else:
        body = (
            f'Ваша подписка продлена на <b>{referrer_days} {_days_word(referrer_days)}</b>.\n\n'
            'Спасибо, что рекомендуете нас!'
        )
    return f'{ICON_INVITE} <b>Друг купил подписку!</b>\n\n{body}'


def build_referee_purchase_notice(days: int) -> str:
    """№9: приглашённому о подарке за первую покупку.

    Это отдельное сообщение, когда чек не объединён с наградой. ``days=0`` —
    сообщения нет; нулевая сумма не обещается.
    """
    days = max(0, int(days))
    if days <= 0:
        return ''
    return (
        f'{ICON_INVITE} Вам начислено <b>{_bonus_days_phrase(days)}</b>!\n\n'
        'Вы получили подарок за первую покупку по приглашению друга.\n\n'
        f'{invite_pitch(possessive=True)}'
    )


def _stats_block(summary: dict) -> str:
    invited_count = int(summary.get('invited_count') or 0)
    paid_count = int(summary.get('paid_referrals_count') or 0)
    earned_days = int(summary.get('total_earned_days') or 0)

    lines = [
        f'{ICON_PEOPLE} Приглашено друзей: <b>{invited_count}</b>',
        f'{ICON_PAID} Оплатили подписку: <b>{paid_count}</b>',
        f'{ICON_EARNED} Получено бонусом: <b>+{earned_days} {_days_word(earned_days)}</b>',
    ]
    return '\n'.join([f'{ICON_STATS} <b>Ваша статистика</b>', *lines])


def _limit_sentence(next_slot_at) -> str:
    """Строка исчерпанного лимита: дата только если сервис её действительно знает."""
    slot_date = format_local_datetime(next_slot_at, '%d.%m.%Y') if next_slot_at is not None else None
    head = f'Лимит исчерпан до {slot_date}.' if slot_date else 'Лимит исчерпан.'
    if settings.get_referral_first_purchase_referrer_days() <= 0:
        # Нулевая награда за покупку не может «продолжать начисляться».
        return head
    return f'{head} Бонусы за покупки друзей продолжают начисляться.'


def _connection_progress_block(connection_bonus: ConnectionBonusStatus | None) -> str:
    """Прогресс окна подключений и состояние лимита.

    ``None`` означает, что статистики нет: правила за друзей от этого не
    меняются, поэтому блок просто исчезает.
    """
    if connection_bonus is None:
        return ''
    # Тот же признак, по которому хендлер вообще запрашивает статистику: экран
    # не должен показывать прогресс выключенного бонуса.
    if not settings.is_referral_connection_bonus_enabled():
        return ''

    window_days = int(connection_bonus.window_days)
    cap_days = int(connection_bonus.cap_days)
    earned_days = int(connection_bonus.earned_days)

    progress_line = (
        f'Бонусы за подключения за последние {window_days} {_days_word(window_days)}: '
        f'<b>{earned_days}</b> из <b>{cap_days}</b> {_days_genitive(cap_days)}'
    )
    lines = [progress_line]
    if not connection_bonus.can_earn:
        lines.append(_limit_sentence(connection_bonus.next_slot_at))
    return '\n'.join(lines)


def _link_block(bot_referral_link: str) -> str:
    if not bot_referral_link:
        return ''
    return f'{ICON_LINK} <b>Ваша ссылка</b>\n<blockquote><code>{html.escape(bot_referral_link)}</code></blockquote>'


def _activation_cta(trial_available: bool) -> str:
    rewards = _referrer_has_rewards()
    if trial_available:
        if rewards:
            return 'Чтобы приглашать друзей и получать бонусы, активируйте пробный период или оформите подписку.'
        return 'Чтобы приглашать друзей, активируйте пробный период или оформите подписку.'
    if rewards:
        return 'Чтобы приглашать друзей и получать бонусы, оформите подписку.'
    return 'Чтобы приглашать друзей, оформите подписку.'


def _activation_button(trial_available: bool) -> InlineKeyboardButton:
    if trial_available:
        return InlineKeyboardButton(
            text='Начать пробный период',
            callback_data='referral_start_trial',
            icon_custom_emoji_id=ICON_HOME_ID,
            style='primary',
        )
    return InlineKeyboardButton(
        text='Моя подписка',
        callback_data='menu_subscription',
        icon_custom_emoji_id=ICON_SUBSCRIPTION_ID,
        style='primary',
    )


def back_button(callback_data: str = 'back_to_menu') -> InlineKeyboardButton:
    """«Назад» без иконки — общий элемент экранов партнёрки.

    Список рефералов возвращает в раздел приглашений (``menu_referrals``),
    остальные экраны — в главное меню (значение по умолчанию).
    """
    return InlineKeyboardButton(text='Назад', callback_data=callback_data)


def _share_text(*, trial_base_days: int | None = None) -> str:
    """Текст приглашения для нативного «Поделиться» (№13).

    Ссылки здесь нет намеренно: она уходит параметром ``url``, и Telegram сам
    дописывает её к сообщению. Второй экземпляр в тексте был бы дублем.
    """
    base_days = _trial_base_days(trial_base_days)
    trial_bonus_days = max(0, int(settings.REFERRAL_TRIAL_BONUS_DAYS or 0))
    trial_days = base_days + trial_bonus_days
    referee_days = settings.get_referral_first_purchase_referee_days()
    min_period_days = max(0, int(settings.REFERRAL_FIRST_PURCHASE_MIN_PERIOD_DAYS or 0))

    gifts: list[str] = []
    # Без базового триала или при глобальном запрете бонус другу не даёт ни
    # дня: обещать нечего.
    if base_days > 0 and is_trial_promisable():
        gifts.append(f'🎁 {trial_days} {_days_word(trial_days)} бесплатно')
    if referee_days > 0:
        gifts.append(
            f'🎁 +{referee_days} {_days_word(referee_days)} за первую покупку '
            f'от {min_period_days} {_days_genitive(min_period_days)}'
        )

    # Ведущий перевод строки — пустая строка между ссылкой и текстом:
    # Telegram кладёт URL первым, затем один перенос, затем text.
    lines = ['', f'Попробуй {SERVICE_NAME} по моей ссылке!']
    if gifts:
        lines.extend(['', *gifts])
    return '\n'.join(lines)


def _share_url(link: str, *, trial_base_days: int | None = None) -> str:
    return (
        'https://t.me/share/url?url='
        + quote(link, safe='')
        + '&text='
        + quote(_share_text(trial_base_days=trial_base_days), safe='')
    )


def share_button(link: str, *, trial_base_days: int | None = None) -> InlineKeyboardButton:
    """Синяя кнопка «Поделиться ссылкой» — общая для №2 и №12."""
    return InlineKeyboardButton(
        text='Поделиться ссылкой',
        url=_share_url(link, trial_base_days=trial_base_days),
        icon_custom_emoji_id=ICON_SHARE_ID,
        style='primary',
    )


def build_days_only_referral_screen(
    *,
    user,
    summary: dict,
    bot_referral_link: str,
    trial_available: bool,
    connection_bonus: ConnectionBonusStatus | None = None,
    trial_base_days: int | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    """Собирает текст и клавиатуру партнёрки для схемы «только дни».

    Без подписки, к которой можно применить дни, показывается CTA: сначала
    триал, а если он недоступен — «Моя подписка». Ссылку в этом состоянии не
    показываем: приглашать друзей ради дней, которые некуда начислить,
    бессмысленно.
    """
    base_days = _trial_base_days(trial_base_days)

    blocks = [
        f'{ICON_INVITE} <b>Пригласить друга</b>',
        invite_pitch(),
        bonus_block(ICON_OWN, 'Ваши бонусы', build_own_bonus_lines()),
        bonus_block(ICON_FRIEND, 'Бонусы друга', build_friend_bonus_lines(trial_base_days=base_days)),
    ]

    if not has_eligible_subscription(user):
        blocks.append(_activation_cta(trial_available))
        text = '\n\n'.join(block for block in blocks if block)
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[[_activation_button(trial_available)], [back_button()]],
        )
        return text, keyboard

    blocks.append(_stats_block(summary))
    blocks.append(_connection_progress_block(connection_bonus))
    blocks.append(_link_block(bot_referral_link))
    text = '\n\n'.join(block for block in blocks if block)

    referrals = InlineKeyboardButton(
        text='Мои рефералы',
        callback_data='referral_list',
        icon_custom_emoji_id=ICON_LIST_ID,
    )
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[[share_button(bot_referral_link, trial_base_days=base_days)], [referrals], [back_button()]],
    )
    return text, keyboard
