"""Экран партнёрки для схемы «только дни».

В этой схеме реферальная программа не платит деньгами: бонус — дни подписки.
Поэтому экран не показывает уровни, комиссии, QR и вывод средств — только
статистику в днях, ссылку, кнопку «Пригласить» и список рефералов. Человеку
без подписки начислять дни некуда, и вместо бесполезной ссылки он получает
CTA триала (или переход в «Мою подписку», если триал уже недоступен).
"""

from __future__ import annotations

import html
from typing import TYPE_CHECKING
from urllib.parse import quote

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import inspect as sa_inspect

from app.config import settings
from app.database.models import SubscriptionStatus
from app.utils.referral_eligibility import is_referral_reward_target
from app.utils.timezone import format_local_datetime


if TYPE_CHECKING:
    from app.services.referral_connection_service import ConnectionBonusStatus


HEADER = '<tg-emoji emoji-id="5235695112419303615">🤝</tg-emoji> <b>Партнёрская программа</b>'
INVITED = '<tg-emoji emoji-id="5116368680279606270">👥</tg-emoji>'
PAID = '<tg-emoji emoji-id="5298988357538328017">💳</tg-emoji>'
RECEIVED = '<tg-emoji emoji-id="5258165702707125574">🎁</tg-emoji>'
TERMS = '<tg-emoji emoji-id="5335020345717973061">🎁</tg-emoji>'
SHARE_ICON = '5334552404736104314'
LIST_ICON = '5258274739041883702'
CTA_ICON = '5314310000531766389'
GIFT_ICON = '5359415772844152891'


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


def _share_url(link: str) -> str:
    return (
        'https://t.me/share/url?url='
        + quote(link, safe='')
        + '&text='
        + quote('Присоединяйся по моей ссылке!', safe='')
    )


def _connection_bonus_block(connection_bonus: ConnectionBonusStatus | None) -> str:
    """Блок «бонус за подключение» — только когда сервис отдал состояние.

    ``None`` означает, что бонус выключен: экран не должен обещать дни,
    которые сервис не начислит. Числа берутся из состояния и настроек, а не
    из текста, чтобы лимит на экране совпадал с лимитом в расчёте.
    """
    if connection_bonus is None:
        return ''

    bonus_days = int(settings.REFERRAL_CONNECTION_BONUS_DAYS)
    if bonus_days <= 0:
        return ''

    window_days = int(connection_bonus.window_days)
    cap_days = int(connection_bonus.cap_days)
    earned_days = int(connection_bonus.earned_days)

    lines = [
        f'  +{bonus_days} {_days_word(bonus_days)} за первое подключение друга',
        f'  За последние {window_days} {_days_word(window_days)}: {earned_days} из {cap_days}',
    ]

    next_slot_at = connection_bonus.next_slot_at
    if connection_bonus.can_earn:
        # Слот свободен: следующее подключение принесёт дни сразу, и обещать
        # дату не нужно — её нет.
        lines.append(
            f'  Следующая награда: +{bonus_days} при первом подключении друга\n     (если устройство не совпадёт с вашим)'
        )
    else:
        slot_date = format_local_datetime(next_slot_at, '%d.%m.%Y') if next_slot_at is not None else None
        if slot_date:
            # Одна строка вместо двух: «следующая награда доступна с» и «лимит
            # исчерпан до» говорят одно и то же и дублируют друг друга.
            lines.append(f'  Лимит исчерпан: новые подключения не приносят дни до {slot_date}.')
        else:
            lines.append('  Лимит исчерпан: новые подключения не приносят дни.')

    return f'{RECEIVED} <b>За подключения друзей</b>\n' + '\n'.join(lines) + '\n\n'


def build_days_only_referral_screen(
    *,
    user,
    summary: dict,
    bot_referral_link: str,
    trial_available: bool,
    connection_bonus: ConnectionBonusStatus | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    """Собирает текст и клавиатуру партнёрки для схемы «только дни».

    Без подписки показывается CTA: сначала триал, а если он недоступен —
    «Моя подписка». Ссылку в этом состоянии не показываем: приглашать друзей
    ради дней, которые некуда начислить, бессмысленно.
    """
    back = InlineKeyboardButton(text='Назад', callback_data='back_to_menu')

    if not has_eligible_subscription(user):
        text = (
            f'<blockquote><tg-emoji emoji-id="{GIFT_ICON}">🎁</tg-emoji> '
            'Бонусные дни начисляются только на подходящую подписку (не суточную).</blockquote>'
        )
        if trial_available:
            cta = InlineKeyboardButton(
                text='Начать триал',
                callback_data='referral_start_trial',
                icon_custom_emoji_id=CTA_ICON,
                style='primary',
            )
        else:
            cta = InlineKeyboardButton(
                text='Моя подписка',
                callback_data='menu_subscription',
                icon_custom_emoji_id=CTA_ICON,
                style='primary',
            )
        return text, InlineKeyboardMarkup(inline_keyboard=[[cta], [back]])

    trial_bonus_days = int(settings.REFERRAL_TRIAL_BONUS_DAYS)
    referee_days = settings.get_referral_first_purchase_referee_days()
    referrer_days = settings.get_referral_first_purchase_referrer_days()
    min_period_days = int(settings.REFERRAL_FIRST_PURCHASE_MIN_PERIOD_DAYS)

    terms_lines = []
    if trial_bonus_days > 0:
        terms_lines.append(f'  +{trial_bonus_days} {_days_word(trial_bonus_days)} к триалу другу')
    if referee_days > 0 or referrer_days > 0:
        if referee_days == referrer_days:
            terms_lines.append(
                f'  +{referee_days} {_days_word(referee_days)} вам и другу\n'
                f'     за первую покупку от {min_period_days} {_days_word(min_period_days)}'
            )
        else:
            # Стороны настроены раздельно: каждая величина подписана явно,
            # чтобы экран не складывал разные числа в одно обещание.
            sides = []
            if referrer_days > 0:
                sides.append(f'+{referrer_days} {_days_word(referrer_days)} вам')
            if referee_days > 0:
                sides.append(f'+{referee_days} {_days_word(referee_days)} другу')
            terms_lines.append(
                f'  {" и ".join(sides)}\n     за первую покупку от {min_period_days} {_days_word(min_period_days)}'
            )
    terms_block = ''
    if terms_lines:
        terms_block = f'{TERMS} <b>За каждого друга</b>\n' + '\n'.join(terms_lines) + '\n\n'

    connection_block = _connection_bonus_block(connection_bonus)

    text = (
        f'{HEADER}\n\n'
        f'{INVITED} Приглашено: <b>{int(summary.get("invited_count") or 0)}</b>\n'
        f'{PAID} Оплатили: <b>{int(summary.get("paid_referrals_count") or 0)}</b>\n'
        f'{RECEIVED} Получено бонусом: <b>+{int(summary.get("total_earned_days") or 0)} дн.</b>\n\n'
        f'{terms_block}'
        f'{connection_block}'
        f'<blockquote><code>{html.escape(bot_referral_link)}</code></blockquote>'
    )

    share = InlineKeyboardButton(
        text='Пригласить',
        url=_share_url(bot_referral_link),
        icon_custom_emoji_id=SHARE_ICON,
        style='primary',
    )
    referrals = InlineKeyboardButton(
        text='Мои рефералы',
        callback_data='referral_list',
        icon_custom_emoji_id=LIST_ICON,
    )
    return text, InlineKeyboardMarkup(inline_keyboard=[[share], [referrals], [back]])
