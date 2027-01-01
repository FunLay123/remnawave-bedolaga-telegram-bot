import math
from collections.abc import Collection
from datetime import UTC, datetime
from pathlib import Path

import structlog
from aiogram import types
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from PIL import ImageFont
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import PERIOD_PRICES, settings
from app.database.models import User
from app.legal_documents import LEGAL_EMOJI_ID
from app.localization.loader import DEFAULT_LANGUAGE
from app.localization.texts import get_texts
from app.utils.device_display import device_display_name
from app.utils.formatters import format_number
from app.utils.legacy_subscription import is_legacy_subscription as _legacy_subscription
from app.utils.miniapp_buttons import (
    MAIN_MENU_SUBSCRIPTION_EXTEND_CALLBACK,
    build_miniapp_or_callback_button,
)
from app.utils.payment_button_styles import apply_button_style
from app.utils.price_display import PriceInfo, format_price_button
from app.utils.pricing_utils import (
    apply_percentage_discount,
    format_period_description,
)
from app.utils.subscription_utils import (
    direct_connect_url,
    get_happ_cryptolink_redirect_link,
)


logger = structlog.get_logger(__name__)

# Иконка кнопок выбора периода («30 дней — 300 ₽»).
PERIOD_BUTTON_ICON_ID = '5334829606220354437'
# Иконка периода с активной скидкой (💠) — заменяет обычную на всех строках.
DISCOUNTED_PERIOD_BUTTON_ICON_ID = '5335020345717973061'


def effective_discount_percent(undiscounted_total_kopeks: int, final_total_kopeks: int) -> int:
    """Эффективная скидка от исходной суммы до итоговой, в процентах.

    Скидки применяются последовательно (промогруппа, затем промо-оффер), поэтому
    проценты нельзя складывать: считаем от реально списанной суммы. Некорректная
    или нулевая база не должна давать деление на ноль — показываем 0%.
    """
    if undiscounted_total_kopeks <= 0 or final_total_kopeks >= undiscounted_total_kopeks:
        return 0
    discount = (undiscounted_total_kopeks - final_total_kopeks) * 100 / undiscounted_total_kopeks
    return max(0, min(100, round(discount)))


def discounted_period_button(
    period_label: str,
    price_text: str,
    undiscounted_total_kopeks: int,
    final_total_kopeks: int,
    *,
    badge: str | None = None,
) -> tuple[str, str] | None:
    """Внешний вид кнопки периода со скидкой: (текст, id кастомной иконки).

    ``None`` означает, что скидки нет: вызывающий код оставляет прежнюю подпись
    и иконку. В скидочном виде на кнопке только итоговая цена и эффективный
    процент — без старой цены, стрелки и «🔥−N%».
    """
    percent = effective_discount_percent(undiscounted_total_kopeks, final_total_kopeks)
    if percent <= 0:
        return None
    label = f'{period_label} — {price_text} · Скидка {percent}%'
    if badge:
        label = f'{badge} · {label}'
    return label, DISCOUNTED_PERIOD_BUTTON_ICON_ID


def pad_button_labels(
    buttons: list[list[InlineKeyboardButton]],
    prefixes: tuple[str, ...],
) -> None:
    """Добить подписи кнопок с кастомной иконкой до равной длины.

    Telegram центрирует содержимое инлайн-кнопки; при разной длине подписей
    иконка уезжает. Хвостовой ZWJ не даёт Telegram срезать padding, из-за
    чего приём и работает на клиенте.
    """
    icon_buttons = [row[0] for row in buttons if row and (row[0].callback_data or '').startswith(prefixes)]
    if not icon_buttons:
        return

    max_len = max(len(button.text) for button in icon_buttons)
    for button in icon_buttons:
        button.text += '\u2007' * (max_len - len(button.text))
        if not button.text.endswith('\u200d'):
            button.text += '\u200d'


# Manrope близок по метрикам к системным шрифтам Telegram (SF Pro / Roboto),
# поэтому по нему можно оценить ширину подписи в em. Размер 100 удобен:
# getlength() сразу даёт em-ширину.
_BUTTON_WIDTH_FONT: ImageFont.FreeTypeFont | None = None
_BUTTON_WIDTH_FONT_UNAVAILABLE = False

# Ширины стандартных Unicode-пробелов в em. Клиент рисует их относительно
# кегля, поэтому суммарная ширина не зависит от конкретного шрифта.
_PAD_SPACES = (
    ('\u2003', 1.0),  # em space
    ('\u2002', 0.5),  # en space
    ('\u2005', 0.25),  # four-per-em space
    ('\u2009', 0.2),  # thin space
    ('\u200a', 0.1),  # hair space
)


def _button_label_em_width(text: str) -> float | None:
    """Ширина подписи в em; None — шрифт недоступен."""
    global _BUTTON_WIDTH_FONT, _BUTTON_WIDTH_FONT_UNAVAILABLE

    if _BUTTON_WIDTH_FONT_UNAVAILABLE:
        return None

    if _BUTTON_WIDTH_FONT is None:
        try:
            font_path = Path(__file__).resolve().parents[1] / 'cabinet' / 'utils' / 'fonts' / 'manrope-variable.ttf'
            # Вариацию не переключаем: дефолтная (ExtraLight) по относительным
            # ширинам ближе всего к SF Pro из скриншотов Telegram на iOS.
            _BUTTON_WIDTH_FONT = ImageFont.truetype(str(font_path), 100)
        except Exception as error:
            _BUTTON_WIDTH_FONT_UNAVAILABLE = True
            logger.warning('Не удалось загрузить шрифт для выравнивания кнопок', error=str(error)[:200])
            return None

    try:
        return _BUTTON_WIDTH_FONT.getlength(text) / 100
    except Exception:
        return None


def _space_padding(width_em: float) -> str:
    """Собрать padding из Unicode-пробелов заданной ширины."""
    if width_em <= 0.05:
        return ''

    parts: list[str] = []
    remaining = width_em
    for char, unit in _PAD_SPACES:
        count = int(remaining / unit + 1e-9)
        if count:
            parts.append(char * count)
            remaining -= count * unit

    # Остаток меньше hair space; добавляем его, только если так точнее.
    if remaining >= 0.05:
        parts.append('\u200a')

    return ''.join(parts)


def pad_button_labels_by_width(
    buttons: list[list[InlineKeyboardButton]],
    prefixes: tuple[str, ...],
) -> None:
    """Выровнять подписи по ширине, а не по количеству символов.

    В пропорциональном шрифте «xiaomi» и семь figure space имеют разную
    ширину, поэтому padding по len() даёт сдвиг. Считаем ширину в em по
    метрикам Manrope и добиваем стандартными Unicode-пробелами, ширина
    которых задана в em и не зависит от клиентского шрифта.
    """
    icon_buttons = [row[0] for row in buttons if row and (row[0].callback_data or '').startswith(prefixes)]
    if not icon_buttons:
        return

    widths: list[float] = []
    for button in icon_buttons:
        width = _button_label_em_width(button.text)
        if width is None:
            # Нет шрифта — не оставляем кнопки без выравнивания вовсе.
            pad_button_labels(buttons, prefixes)
            return
        widths.append(width)

    target = max(widths)
    for button, width in zip(icon_buttons, widths, strict=True):
        button.text += _space_padding(target - width)
        if not button.text.endswith('\u200d'):
            button.text += '\u200d'


async def get_main_menu_keyboard_async(
    db: AsyncSession,
    language: str = DEFAULT_LANGUAGE,
    is_admin: bool = False,
    has_had_paid_subscription: bool = False,
    has_active_subscription: bool = False,
    subscription_is_active: bool = False,
    balance_kopeks: int = 0,
    subscription=None,
    show_resume_checkout: bool = False,
    has_saved_cart: bool = False,
    *,
    is_moderator: bool = False,
    custom_buttons: list[InlineKeyboardButton] | None = None,
    user=None,  # Добавляем параметр пользователя для получения данных
) -> InlineKeyboardMarkup:
    """
    Асинхронная версия get_main_menu_keyboard с поддержкой конструктора меню.

    Если MENU_LAYOUT_ENABLED=True, использует конфигурацию из БД.
    Иначе делегирует в синхронную версию.
    """
    if settings.MENU_LAYOUT_ENABLED:
        from app.services.menu_layout_service import MenuContext, MenuLayoutService

        # Получаем данные для плейсхолдеров
        subscription_days_left = 0
        traffic_used_gb = 0.0
        traffic_left_gb = 0.0
        referral_count = 0
        referral_earnings_kopeks = 0
        registration_days = 0
        promo_group_id = None
        has_autopay = False
        username = ''

        # Заполняем данными из подписки
        if subscription:
            # Дни до окончания подписки
            if hasattr(subscription, 'days_left'):
                # Используем свойство из модели, которое правильно вычисляет дни в UTC
                subscription_days_left = subscription.days_left
            elif hasattr(subscription, 'end_date') and subscription.end_date:
                # Fallback: вычисляем вручную, используя UTC
                now_utc = datetime.now(UTC)
                days_left = (subscription.end_date - now_utc).days
                subscription_days_left = max(0, days_left)

            # Трафик
            if hasattr(subscription, 'traffic_used_gb'):
                traffic_used_gb = subscription.traffic_used_gb or 0.0

            if hasattr(subscription, 'traffic_limit_gb') and subscription.traffic_limit_gb:
                traffic_left_gb = max(0, subscription.traffic_limit_gb - (subscription.traffic_used_gb or 0))

            # Автоплатеж
            if hasattr(subscription, 'autopay_enabled'):
                has_autopay = subscription.autopay_enabled

        # Получаем данные пользователя
        if user:
            # Имя пользователя
            if hasattr(user, 'username') and user.username:
                username = user.username
            elif hasattr(user, 'first_name') and user.first_name:
                username = user.first_name

            # Дни с регистрации
            if hasattr(user, 'created_at') and user.created_at:
                now_utc = datetime.now(UTC)
                registration_days = (now_utc - user.created_at).days

            # ID промо-группы
            if hasattr(user, 'promo_group_id'):
                promo_group_id = user.promo_group_id

        # Получаем данные о рефералах из БД (если нужно)
        try:
            from app.database.crud.referral import get_user_referral_stats

            if user and hasattr(user, 'id'):
                referral_data = await get_user_referral_stats(db, user.id)
                if referral_data:
                    referral_count = referral_data.get('invited_count', 0)
                    referral_earnings_kopeks = referral_data.get('total_earned_kopeks', 0)
        except Exception as e:
            logger.error('Error getting referral data', error=e)

        context = MenuContext(
            language=language,
            is_admin=is_admin,
            is_moderator=is_moderator,
            has_active_subscription=has_active_subscription,
            subscription_is_active=subscription_is_active,
            has_had_paid_subscription=has_had_paid_subscription,
            balance_kopeks=balance_kopeks,
            subscription=subscription,
            show_resume_checkout=show_resume_checkout,
            has_saved_cart=has_saved_cart,
            custom_buttons=custom_buttons or [],
            # Добавляем данные для плейсхолдеров
            username=username,
            subscription_days=subscription_days_left,
            traffic_used_gb=traffic_used_gb,
            traffic_left_gb=traffic_left_gb,
            referral_count=referral_count,
            referral_earnings_kopeks=referral_earnings_kopeks,
            registration_days=registration_days,
            promo_group_id=promo_group_id,
            has_autopay=has_autopay,
        )

        return await MenuLayoutService.build_keyboard(db, context)

    trial_available = False
    trial_days = None
    if not has_active_subscription and user is not None:
        from app.services.trial_activation_service import (
            get_trial_base_days_from_db,
            is_trial_available_for_user,
            resolve_bot_trial_days,
        )
        from app.utils.trial_welcome import show_trial_welcome

        trial_available = is_trial_available_for_user(user)
        if trial_available and show_trial_welcome(user):
            trial_days = await resolve_bot_trial_days(db, user, await get_trial_base_days_from_db(db))

    # Fallback на синхронную версию
    return get_main_menu_keyboard(
        language=language,
        is_admin=is_admin,
        has_had_paid_subscription=has_had_paid_subscription,
        has_active_subscription=has_active_subscription,
        subscription_is_active=subscription_is_active,
        balance_kopeks=balance_kopeks,
        subscription=subscription,
        show_resume_checkout=show_resume_checkout,
        has_saved_cart=has_saved_cart,
        trial_available=trial_available,
        trial_days=trial_days,
        is_moderator=is_moderator,
        custom_buttons=custom_buttons,
    )


_LANGUAGE_DISPLAY_NAMES = {
    'ru': '🇷🇺 Русский',
    'ru-ru': '🇷🇺 Русский',
    'en': '🇬🇧 English',
    'en-us': '🇺🇸 English',
    'en-gb': '🇬🇧 English',
    'ua': '🇺🇦 Українська',
    'uk': '🇺🇦 Українська',
    'uk-ua': '🇺🇦 Українська',
    'kk': '🇰🇿 Қазақша',
    'kk-kz': '🇰🇿 Қазақша',
    'kz': '🇰🇿 Қазақша',
    'uz': '🇺🇿 Oʻzbekcha',
    'uz-uz': '🇺🇿 Oʻzbekcha',
    'tr': '🇹🇷 Türkçe',
    'tr-tr': '🇹🇷 Türkçe',
    'pl': '🇵🇱 Polski',
    'pl-pl': '🇵🇱 Polski',
    'de': '🇩🇪 Deutsch',
    'de-de': '🇩🇪 Deutsch',
    'fr': '🇫🇷 Français',
    'fr-fr': '🇫🇷 Français',
    'es': '🇪🇸 Español',
    'es-es': '🇪🇸 Español',
    'it': '🇮🇹 Italiano',
    'it-it': '🇮🇹 Italiano',
    'pt': '🇵🇹 Português',
    'pt-pt': '🇵🇹 Português',
    'pt-br': '🇧🇷 Português',
    'zh': '🇨🇳 中文',
    'zh-cn': '🇨🇳 中文 (简体)',
    'zh-hans': '🇨🇳 中文 (简体)',
    'zh-tw': '🇹🇼 中文 (繁體)',
    'zh-hant': '🇹🇼 中文 (繁體)',
    'vi': '🇻🇳 Tiếng Việt',
    'vi-vn': '🇻🇳 Tiếng Việt',
    'fa': '🇮🇷 فارسی',
    'fa-ir': '🇮🇷 فارسی',
}


def get_rules_keyboard(language: str = DEFAULT_LANGUAGE) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=texts.RULES_ACCEPT, callback_data='rules_accept'),
                InlineKeyboardButton(text=texts.RULES_DECLINE, callback_data='rules_decline'),
            ]
        ]
    )


def get_privacy_policy_keyboard(language: str = DEFAULT_LANGUAGE) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=texts.PRIVACY_POLICY_ACCEPT, callback_data='privacy_policy_accept'),
                InlineKeyboardButton(text=texts.PRIVACY_POLICY_DECLINE, callback_data='privacy_policy_decline'),
            ]
        ]
    )


def get_channel_sub_keyboard(
    channels: list[dict] | str | None = None,
    language: str = DEFAULT_LANGUAGE,
) -> InlineKeyboardMarkup:
    """Subscription keyboard for required channels.

    Supports Bot API 9.4 colored buttons via ``style`` parameter:
    - subscribed channels → green (``style='success'``)
    - unsubscribed channels → blue (``style='primary'``)

    Args:
        channels: List of dicts with 'channel_link', 'title', and optional
                  'is_subscribed' keys, OR a string (legacy single channel_link).
        language: Locale code for button text.
    """
    texts = get_texts(language)
    buttons: list[list[InlineKeyboardButton]] = []

    if isinstance(channels, str):
        # Legacy: single channel link string
        if channels:
            buttons.append(
                [
                    InlineKeyboardButton(
                        text=texts.t('CHANNEL_SUBSCRIBE_BUTTON', '🔗 Подписаться'),
                        url=channels,
                        style='primary',
                    )
                ]
            )
    elif isinstance(channels, list):
        for ch in channels:
            link = ch.get('channel_link')
            title = ch.get('title')
            is_subscribed = ch.get('is_subscribed', False)
            if link:
                if is_subscribed:
                    label = f'✅ {title}' if title else '✅'
                    buttons.append([InlineKeyboardButton(text=label, url=link, style='success')])
                else:
                    label = title or texts.t('CHANNEL_SUBSCRIBE_BUTTON', '🔗 Подписаться')
                    buttons.append([InlineKeyboardButton(text=label, url=link, style='primary')])

    buttons.append(
        [
            InlineKeyboardButton(
                text=texts.t('CHANNEL_CHECK_BUTTON', '✅ Я подписался'),
                callback_data='sub_channel_check',
            )
        ]
    )

    return InlineKeyboardMarkup(inline_keyboard=buttons)


def get_post_registration_keyboard(language: str = DEFAULT_LANGUAGE) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=texts.t('POST_REGISTRATION_TRIAL_BUTTON', '🚀 Подключиться бесплатно 🚀'),
                    callback_data='trial_activate',
                )
            ],
            [InlineKeyboardButton(text=texts.t('SKIP_BUTTON', 'Пропустить ➡️'), callback_data='back_to_menu')],
        ]
    )


def get_language_selection_keyboard(
    current_language: str | None = None,
    *,
    include_back: bool = False,
    language: str = DEFAULT_LANGUAGE,
) -> InlineKeyboardMarkup:
    available_languages = settings.get_available_languages()

    buttons: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []

    normalized_current = (current_language or '').lower()

    for index, lang_code in enumerate(available_languages, start=1):
        normalized_code = lang_code.lower()
        display_name = _LANGUAGE_DISPLAY_NAMES.get(
            normalized_code,
            normalized_code.upper(),
        )

        prefix = '✅ ' if normalized_code == normalized_current and normalized_current else ''

        row.append(
            InlineKeyboardButton(
                text=f'{prefix}{display_name}',
                callback_data=f'language_select:{normalized_code}',
            )
        )

        if len(row) == 2:
            buttons.append(row)
            row = []

    if row:
        buttons.append(row)

    if include_back:
        texts = get_texts(language)
        buttons.append([InlineKeyboardButton(text=texts.BACK, callback_data='back_to_menu')])

    return InlineKeyboardMarkup(inline_keyboard=buttons)


def _get_balance_text(cached_styles: dict, language: str, texts, balance_kopeks: int) -> str:
    """Build balance button text with formatting."""
    bal_cfg = cached_styles.get('balance', {})
    safe_balance = balance_kopeks or 0

    # Custom label overrides the whole text including balance amount
    custom_bal = bal_cfg.get('labels', {}).get(language, '')
    if custom_bal:
        return custom_bal
    if hasattr(texts, 'BALANCE_BUTTON') and safe_balance > 0:
        return texts.BALANCE_BUTTON.format(balance=texts.format_price(safe_balance))
    return texts.t('BALANCE_BUTTON_DEFAULT', '💰 Баланс: {balance}').format(
        balance=texts.format_price(safe_balance),
    )


def _is_support_enabled() -> bool:
    """Check if support menu is enabled."""
    try:
        from app.services.support_settings_service import SupportSettingsService

        return SupportSettingsService.is_support_menu_enabled()
    except Exception:
        return settings.SUPPORT_MENU_ENABLED


def _build_cabinet_main_menu_keyboard(
    language: str,
    texts,
    *,
    is_admin: bool,
    is_moderator: bool,
    balance_kopeks: int = 0,
) -> InlineKeyboardMarkup:
    """Build the main-menu keyboard for Cabinet mode.

    Row layout and button arrangement are driven by the cached menu layout
    (``get_cached_menu_layout``).  Each row specifies which buttons it contains
    and how many fit per keyboard row (``max_per_row``).
    """
    from app.utils.button_styles_cache import CALLBACK_TO_SECTION, get_cached_button_styles
    from app.utils.menu_layout_cache import get_cached_menu_layout
    from app.utils.miniapp_buttons import (
        CALLBACK_TO_CABINET_STYLE,
        _resolve_style,
        build_cabinet_url,
    )

    global_style = _resolve_style((settings.CABINET_BUTTON_STYLE or '').strip())
    cached_styles = get_cached_button_styles()
    layout = get_cached_menu_layout()
    custom_buttons_cfg: dict[str, dict] = layout.get('custom_buttons', {})

    def _cabinet_button(
        text: str,
        path: str,
        callback_fallback: str,
        *,
        style: str | None = None,
        icon_custom_emoji_id: str | None = None,
    ) -> InlineKeyboardButton:
        url = build_cabinet_url(path)
        if url:
            section = CALLBACK_TO_SECTION.get(callback_fallback)
            section_cfg = cached_styles.get(section or '', {}) if section else {}

            # 'default' in per-section config means "no color" — do not fall through.
            if style:
                resolved = _resolve_style(style)
            elif section_cfg.get('style'):
                resolved = _resolve_style(section_cfg['style'])
            else:
                resolved = global_style or _resolve_style(CALLBACK_TO_CABINET_STYLE.get(callback_fallback))
            resolved_emoji = icon_custom_emoji_id or section_cfg.get('icon_custom_emoji_id') or None

            # При наличии custom emoji стрипаем ведущий юникод-emoji из текста —
            # иначе Telegram нарисует обе иконки.
            from app.utils.miniapp_buttons import strip_leading_emoji

            final_text = strip_leading_emoji(text) if resolved_emoji else text

            return InlineKeyboardButton(
                text=final_text,
                web_app=types.WebAppInfo(url=url),
                style=resolved,
                icon_custom_emoji_id=resolved_emoji or None,
            )
        return InlineKeyboardButton(text=text, callback_data=callback_fallback)

    # -- Collect row definitions sorted by row_N key --
    row_keys = sorted(
        (k for k in layout if k.startswith('row_')),
        key=lambda k: int(k.split('_', 1)[1]) if k.split('_', 1)[1].isdigit() else 0,
    )

    keyboard_rows: list[list[InlineKeyboardButton]] = []

    for row_key in row_keys:
        row_def = layout[row_key]
        btn_ids: list[str] = row_def.get('buttons', [])
        max_per_row: int = row_def.get('max_per_row', 1)
        row_buttons: list[InlineKeyboardButton] = []

        for btn_id in btn_ids:
            # --- Custom URL buttons ---
            if btn_id.startswith('custom_'):
                custom_cfg = custom_buttons_cfg.get(btn_id)
                if not custom_cfg or not custom_cfg.get('url') or not custom_cfg.get('enabled', True):
                    continue
                custom_text = (
                    custom_cfg.get('labels', {}).get(language, '')
                    or custom_cfg.get('labels', {}).get('ru', '')
                    or 'Link'
                )
                resolved_style = _resolve_style(custom_cfg.get('style'))
                resolved_emoji = custom_cfg.get('icon_custom_emoji_id') or None
                if resolved_emoji:
                    from app.utils.miniapp_buttons import strip_leading_emoji

                    custom_text = strip_leading_emoji(custom_text)
                open_in = custom_cfg.get('open_in', 'external')
                link_kwarg = (
                    {'web_app': types.WebAppInfo(url=custom_cfg['url'])}
                    if open_in == 'webapp'
                    else {'url': custom_cfg['url']}
                )
                row_buttons.append(
                    InlineKeyboardButton(
                        text=custom_text,
                        **link_kwarg,
                        style=resolved_style,
                        icon_custom_emoji_id=resolved_emoji,
                    ),
                )
                continue

            # --- Built-in buttons ---
            section_cfg = cached_styles.get(btn_id, {})

            match btn_id:
                case 'home':
                    if not section_cfg.get('enabled', True):
                        continue
                    home_text = section_cfg.get('labels', {}).get(language, '') or texts.t(
                        'MENU_PROFILE', '👤 Личный кабинет'
                    )
                    row_buttons.append(_cabinet_button(home_text, '/', 'menu_profile_unavailable'))

                case 'subscription':
                    if not section_cfg.get('enabled', True):
                        continue
                    default_sub_text = (
                        texts.t('MY_SUBSCRIPTIONS_BUTTON', '📱 Мои подписки')
                        if settings.is_multi_tariff_enabled()
                        else texts.MENU_SUBSCRIPTION
                    )
                    sub_text = section_cfg.get('labels', {}).get(language, '') or default_sub_text
                    row_buttons.append(_cabinet_button(sub_text, '/subscription', 'menu_subscription'))

                case 'balance':
                    if not section_cfg.get('enabled', True):
                        continue
                    balance_text = _get_balance_text(cached_styles, language, texts, balance_kopeks)
                    row_buttons.append(_cabinet_button(balance_text, '/balance', 'menu_balance'))

                case 'referral':
                    if not settings.is_referral_program_enabled():
                        continue
                    if not section_cfg.get('enabled', True):
                        continue
                    ref_text = section_cfg.get('labels', {}).get(language, '') or texts.MENU_REFERRALS
                    row_buttons.append(_cabinet_button(ref_text, '/referral', 'menu_referrals'))

                case 'support':
                    if not _is_support_enabled():
                        continue
                    if not section_cfg.get('enabled', True):
                        continue
                    sup_text = section_cfg.get('labels', {}).get(language, '') or texts.MENU_SUPPORT
                    row_buttons.append(_cabinet_button(sup_text, '/support', 'menu_support'))

                case 'info':
                    if not section_cfg.get('enabled', True):
                        continue
                    info_text = section_cfg.get('labels', {}).get(language, '') or texts.t('MENU_INFO', 'ℹ️ Инфо')
                    row_buttons.append(_cabinet_button(info_text, '/info', 'menu_info'))

                case 'language':
                    if not section_cfg.get('enabled', True):
                        continue
                    if not settings.is_language_selection_enabled():
                        continue
                    lang_text = section_cfg.get('labels', {}).get(language, '') or texts.MENU_LANGUAGE
                    resolved_lang_emoji = section_cfg.get('icon_custom_emoji_id') or None
                    resolved_lang_style = _resolve_style(section_cfg.get('style'))
                    if resolved_lang_emoji:
                        from app.utils.miniapp_buttons import strip_leading_emoji

                        lang_text = strip_leading_emoji(lang_text)
                    row_buttons.append(
                        InlineKeyboardButton(
                            text=lang_text,
                            callback_data='menu_language',
                            style=resolved_lang_style,
                            icon_custom_emoji_id=resolved_lang_emoji,
                        )
                    )

                case 'admin':
                    if not is_admin:
                        continue
                    admin_callback_style = _resolve_style(section_cfg.get('style'))
                    admin_row = [
                        InlineKeyboardButton(
                            text=texts.MENU_ADMIN, callback_data='admin_panel', style=admin_callback_style
                        )
                    ]
                    if section_cfg.get('enabled', True):
                        admin_web_text = section_cfg.get('labels', {}).get(language, '') or '🖥 Веб-Админка'
                        admin_row.append(_cabinet_button(admin_web_text, '/admin', 'admin_panel'))
                    keyboard_rows.append(admin_row)
                    continue  # bypass max_per_row chunking

        # Split collected buttons into keyboard rows respecting max_per_row
        if row_buttons:
            for i in range(0, len(row_buttons), max_per_row):
                keyboard_rows.append(row_buttons[i : i + max_per_row])

    # -- Moderator panel (only when not admin — admin row handled above) --
    if is_moderator and not is_admin:
        keyboard_rows.append([InlineKeyboardButton(text='🧑‍⚖️ Модерация', callback_data='moderator_panel')])

    return InlineKeyboardMarkup(inline_keyboard=keyboard_rows)


def get_main_menu_keyboard(
    language: str = DEFAULT_LANGUAGE,
    is_admin: bool = False,
    has_had_paid_subscription: bool = False,
    has_active_subscription: bool = False,
    subscription_is_active: bool = False,
    balance_kopeks: int = 0,
    subscription=None,
    show_resume_checkout: bool = False,
    has_saved_cart: bool = False,  # Новый параметр для отображения уведомления о сохраненной корзине
    trial_available: bool = False,
    *,
    trial_days: int | None = None,
    is_moderator: bool = False,
    custom_buttons: list[InlineKeyboardButton] | None = None,
) -> InlineKeyboardMarkup:
    texts = get_texts(language)

    if settings.is_cabinet_mode():
        return _build_cabinet_main_menu_keyboard(
            language,
            texts,
            is_admin=is_admin,
            is_moderator=is_moderator,
            balance_kopeks=balance_kopeks,
        )

    if settings.DEBUG:
        logger.debug(
            'DEBUG KEYBOARD',
            language=language,
            is_admin=is_admin,
            has_had_paid=has_had_paid_subscription,
            has_active=has_active_subscription,
            sub_active=subscription_is_active,
            balance=balance_kopeks,
        )

    trial_cta = trial_available and not has_active_subscription
    active_trial = has_active_subscription and getattr(subscription, 'is_trial', False)
    connect_url = None
    if trial_cta:
        connect_text = 'Активировать пробный период'
        connect_callback = 'trial_activate_menu'
    else:
        connect_text = 'Подключиться'
        connect_callback = 'subscription_connect' if has_active_subscription else 'menu_subscription'
        if has_active_subscription and not settings.is_multi_tariff_enabled():
            connect_url = direct_connect_url(getattr(subscription, 'subscription_url', None))

    keyboard: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=connect_text,
                url=connect_url,
                callback_data=None if connect_url else connect_callback,
                icon_custom_emoji_id='5084923566848213749',
                style='primary',
            )
        ],
        [
            InlineKeyboardButton(
                text='Подписка',
                callback_data='menu_subscription',
                icon_custom_emoji_id='5431374840332302296',
            ),
            InlineKeyboardButton(
                text='Продлить',
                callback_data='menu_buy' if active_trial else MAIN_MENU_SUBSCRIPTION_EXTEND_CALLBACK,
                icon_custom_emoji_id='5258466217273871977',
            ),
        ],
    ]

    if trial_cta and trial_days:
        from app.utils.trial_welcome import trial_button

        buy = apply_button_style(
            InlineKeyboardButton(text=texts.MENU_BUY_SUBSCRIPTION, callback_data='menu_buy'), 'subscription:buy'
        )
        keyboard[0] = [trial_button(trial_days, 'trial_activate_menu')]
        keyboard[1] = [buy.model_copy(update={'icon_custom_emoji_id': '5258466217273871977'})]

    if settings.is_referral_program_enabled():
        keyboard.append(
            [
                InlineKeyboardButton(
                    text='Пригласить друга',
                    callback_data='menu_referrals',
                    icon_custom_emoji_id='5343636681473935403',
                )
            ]
        )

    try:
        from app.services.support_settings_service import SupportSettingsService

        support_enabled = SupportSettingsService.is_support_menu_enabled()
    except Exception:
        support_enabled = settings.SUPPORT_MENU_ENABLED

    if support_enabled:
        keyboard.append(
            [
                InlineKeyboardButton(
                    text='Техподдержка',
                    callback_data='menu_support',
                    icon_custom_emoji_id='5988023995125993550',
                )
            ]
        )

    # Не удаляем черновик checkout: оставляем условный пункт восстановления вне основной навигации.
    if settings.CART_RESUME_ENABLED and (show_resume_checkout or has_saved_cart):
        resume_callback = 'return_to_saved_cart' if has_saved_cart else 'subscription_resume_checkout'
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.RETURN_TO_SUBSCRIPTION_CHECKOUT,
                    callback_data=resume_callback,
                )
            ]
        )

    if is_admin:
        keyboard.append([InlineKeyboardButton(text=texts.MENU_ADMIN, callback_data='admin_panel')])
    elif is_moderator:
        keyboard.append([InlineKeyboardButton(text='🧑‍⚖️ Модерация', callback_data='moderator_panel')])

    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_info_menu_keyboard(
    language: str = DEFAULT_LANGUAGE,
    show_privacy_policy: bool = False,
    show_public_offer: bool = False,
    show_faq: bool = False,
    show_promo_groups: bool = False,
    show_rules: bool = True,
    custom_pages: list[tuple[int, str]] | None = None,
) -> InlineKeyboardMarkup:
    texts = get_texts(language)

    buttons: list[list[InlineKeyboardButton]] = []

    if show_faq:
        buttons.append(
            [
                InlineKeyboardButton(
                    text=texts.t('MENU_FAQ', '❓ FAQ'),
                    callback_data='menu_faq',
                )
            ]
        )

    if show_promo_groups:
        buttons.append(
            [
                InlineKeyboardButton(
                    text=texts.t('MENU_PROMO_GROUPS_INFO', '🎯 Промогруппы'),
                    callback_data='menu_info_promo_groups',
                )
            ]
        )

    if show_privacy_policy:
        buttons.append(
            [
                InlineKeyboardButton(
                    text=texts.t('MENU_PRIVACY_POLICY', '🛡️ Политика конф.'),
                    callback_data='menu_privacy_policy',
                )
            ]
        )

    if show_public_offer:
        buttons.append(
            [
                InlineKeyboardButton(
                    text=texts.t('MENU_PUBLIC_OFFER', '📄 Оферта'),
                    callback_data='menu_public_offer',
                )
            ]
        )

    if show_rules:
        buttons.append([InlineKeyboardButton(text=texts.MENU_RULES, callback_data='menu_rules')])

    for page_id, page_title in custom_pages or []:
        buttons.append(
            [
                InlineKeyboardButton(
                    text=page_title,
                    callback_data=f'info_page:{page_id}:1',
                )
            ]
        )

    server_status_mode = settings.get_server_status_mode()
    server_status_text = texts.t('MENU_SERVER_STATUS', '📊 Статус серверов')

    if server_status_mode == 'external_link':
        status_url = settings.get_server_status_external_url()
        if status_url:
            buttons.append([InlineKeyboardButton(text=server_status_text, url=status_url)])
    elif server_status_mode == 'external_link_miniapp':
        status_url = settings.get_server_status_external_url()
        if status_url:
            buttons.append(
                [
                    InlineKeyboardButton(
                        text=server_status_text,
                        web_app=types.WebAppInfo(url=status_url),
                    )
                ]
            )
    elif server_status_mode == 'xray':
        buttons.append(
            [
                InlineKeyboardButton(
                    text=server_status_text,
                    callback_data='menu_server_status',
                )
            ]
        )

    buttons.append([InlineKeyboardButton(text=texts.BACK, callback_data='back_to_menu')])

    return InlineKeyboardMarkup(inline_keyboard=buttons)


def get_happ_download_button_row(texts) -> list[InlineKeyboardButton] | None:
    if not settings.is_happ_download_button_enabled():
        return None

    return [
        InlineKeyboardButton(
            text=texts.t('HAPP_DOWNLOAD_BUTTON', '⬇️ Скачать Happ'), callback_data='subscription_happ_download'
        )
    ]


def get_happ_cryptolink_keyboard(
    subscription_link: str,
    language: str = DEFAULT_LANGUAGE,
    redirect_link: str | None = None,
) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    final_redirect_link = redirect_link or get_happ_cryptolink_redirect_link(subscription_link)

    buttons: list[list[InlineKeyboardButton]] = []

    if final_redirect_link:
        buttons.append(
            [
                InlineKeyboardButton(
                    text=texts.t('CONNECT_BUTTON', '🔗 Подключиться'),
                    url=final_redirect_link,
                )
            ]
        )

    buttons.extend(
        [
            [
                InlineKeyboardButton(
                    text=texts.t('HAPP_PLATFORM_IOS', '🍎 iOS'),
                    callback_data='happ_download_ios',
                )
            ],
            [
                InlineKeyboardButton(
                    text=texts.t('HAPP_PLATFORM_ANDROID', '🤖 Android'),
                    callback_data='happ_download_android',
                )
            ],
            [
                InlineKeyboardButton(
                    text=texts.t('HAPP_PLATFORM_MACOS', '🖥️ Mac OS'),
                    callback_data='happ_download_macos',
                )
            ],
            [
                InlineKeyboardButton(
                    text=texts.t('HAPP_PLATFORM_WINDOWS', '💻 Windows'),
                    callback_data='happ_download_windows',
                )
            ],
            [
                InlineKeyboardButton(
                    text=texts.t('BACK_TO_MAIN_MENU_BUTTON', '⬅️ В главное меню'),
                    callback_data='back_to_menu',
                )
            ],
        ]
    )

    return InlineKeyboardMarkup(inline_keyboard=buttons)


def get_happ_download_platform_keyboard(language: str = DEFAULT_LANGUAGE) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    buttons = [
        [InlineKeyboardButton(text=texts.t('HAPP_PLATFORM_IOS', '🍎 iOS'), callback_data='happ_download_ios')],
        [
            InlineKeyboardButton(
                text=texts.t('HAPP_PLATFORM_ANDROID', '🤖 Android'), callback_data='happ_download_android'
            )
        ],
        [InlineKeyboardButton(text=texts.t('HAPP_PLATFORM_MACOS', '🖥️ Mac OS'), callback_data='happ_download_macos')],
        [
            InlineKeyboardButton(
                text=texts.t('HAPP_PLATFORM_WINDOWS', '💻 Windows'), callback_data='happ_download_windows'
            )
        ],
        [InlineKeyboardButton(text=texts.BACK, callback_data='happ_download_close')],
    ]

    return InlineKeyboardMarkup(inline_keyboard=buttons)


def get_happ_download_link_keyboard(language: str, link: str) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    buttons = [
        [InlineKeyboardButton(text=texts.t('HAPP_DOWNLOAD_OPEN_LINK', '🔗 Открыть ссылку'), url=link)],
        [InlineKeyboardButton(text=texts.BACK, callback_data='happ_download_back')],
    ]

    return InlineKeyboardMarkup(inline_keyboard=buttons)


def get_back_keyboard(language: str = DEFAULT_LANGUAGE, callback_data: str = 'back_to_menu') -> InlineKeyboardMarkup:
    texts = get_texts(language)
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=texts.BACK, callback_data=callback_data)]])


def get_server_status_keyboard(
    language: str,
    current_page: int,
    total_pages: int,
) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    keyboard: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=texts.t('SERVER_STATUS_REFRESH', '🔄 Обновить'),
                callback_data=f'server_status_page:{current_page}',
            )
        ]
    ]

    if total_pages > 1:
        nav_row: list[InlineKeyboardButton] = []

        if current_page > 1:
            nav_row.append(
                InlineKeyboardButton(
                    text=texts.t('SERVER_STATUS_PREV_PAGE', '⬅️ Назад'),
                    callback_data=f'server_status_page:{current_page - 1}',
                )
            )

        if current_page < total_pages:
            nav_row.append(
                InlineKeyboardButton(
                    text=texts.t('SERVER_STATUS_NEXT_PAGE', 'Вперед ➡️'),
                    callback_data=f'server_status_page:{current_page + 1}',
                )
            )

        if nav_row:
            keyboard.append(nav_row)

    keyboard.append([InlineKeyboardButton(text=texts.BACK, callback_data='back_to_menu')])

    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_insufficient_balance_keyboard(
    language: str = DEFAULT_LANGUAGE,
    resume_callback: str | None = None,
    amount_kopeks: int | None = None,
    has_saved_cart: bool = False,
    resume_text: str | None = None,
    back_callback: str | None = None,
) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    resolved_back_callback = back_callback or 'back_to_menu'
    keyboard = get_payment_methods_keyboard(
        amount_kopeks or 0,
        language,
        back_callback=resolved_back_callback,
    )

    back_row_index: int | None = None

    if keyboard.inline_keyboard:
        last_row = keyboard.inline_keyboard[-1]
        if (
            len(last_row) == 1
            and isinstance(last_row[0], InlineKeyboardButton)
            and last_row[0].callback_data in {'menu_balance', 'back_to_menu', 'menu_subscription'}
        ):
            if resolved_back_callback == 'back_to_menu':
                back_button = apply_button_style(
                    InlineKeyboardButton(
                        text=texts.t('PAYMENT_RETURN_HOME_BUTTON', '🏠 На главную'),
                        callback_data='back_to_menu',
                    ),
                    'success:main_menu',
                )
            else:
                back_button = InlineKeyboardButton(
                    text=texts.BACK,
                    callback_data=resolved_back_callback,
                )
            keyboard.inline_keyboard[-1][0] = back_button
            back_row_index = len(keyboard.inline_keyboard) - 1

    # Если есть сохраненная корзина или передан resume_callback, добавляем кнопку возврата.
    # Возврат к подарку — отдельный сценарий, его флаг подписки не выключает.
    button_label = resume_text or texts.RETURN_TO_SUBSCRIPTION_CHECKOUT
    allow_resume = settings.CART_RESUME_ENABLED or resume_callback == 'return_to_gift_cart'
    if allow_resume and has_saved_cart:
        return_row = [
            InlineKeyboardButton(
                text=button_label,
                callback_data=resume_callback or 'return_to_saved_cart',
            )
        ]
        insert_index = back_row_index if back_row_index is not None else len(keyboard.inline_keyboard)
        keyboard.inline_keyboard.insert(insert_index, return_row)
    elif allow_resume and resume_callback:
        return_row = [
            InlineKeyboardButton(
                text=button_label,
                callback_data=resume_callback,
            )
        ]
        insert_index = back_row_index if back_row_index is not None else len(keyboard.inline_keyboard)
        keyboard.inline_keyboard.insert(insert_index, return_row)

    return keyboard


# «Подарить подписку» скрыта по редизайну; хендлеры остались, кнопку можно вернуть.
_GIFT_BUTTON_VISIBLE = False
DEVICES_BUTTON_ICON_ID = '5118590136149345664'


def get_subscription_keyboard(
    language: str = DEFAULT_LANGUAGE,
    has_subscription: bool = False,
    is_trial: bool = False,
    subscription=None,
    gift_enabled: bool = False,
    has_premium_topup: bool = False,
    show_trial: bool = False,
    devices_over_limit: bool = False,
) -> InlineKeyboardMarkup:
    from app.config import settings

    texts = get_texts(language)
    keyboard = []
    topup_button: InlineKeyboardButton | None = None
    hide_dead_actions = False

    # Покупка и пробный период живут не на главном экране, а здесь: человеку
    # без подписки больше некуда нажать, кроме как «Подключиться» → «Подписка».
    if not has_subscription:
        if show_trial:
            keyboard.append(
                [
                    InlineKeyboardButton(
                        text='Активировать пробный период',
                        callback_data='trial_activate_menu',
                        icon_custom_emoji_id='5084923566848213749',
                        style='primary',
                    )
                ]
            )
        keyboard.append(
            [
                apply_button_style(
                    InlineKeyboardButton(
                        text=texts.MENU_BUY_SUBSCRIPTION,
                        callback_data='subscription_buy',
                        style=None if show_trial else 'primary',
                    ),
                    'subscription:buy',
                )
            ]
        )

    # Sub ID suffix for multi-tariff callback routing
    _sub_suffix = (
        f':{subscription.id}'
        if settings.is_multi_tariff_enabled() and subscription and hasattr(subscription, 'id')
        else ''
    )

    if has_subscription:
        actual_status = (getattr(subscription, 'actual_status', None) or '').lower()
        hide_dead_actions = actual_status in ('expired', 'disabled')
        topup_button = InlineKeyboardButton(
            text='Пополнить',
            callback_data='balance_topup',
            icon_custom_emoji_id='5258500422393415126',
        )
        happ_row = get_happ_download_button_row(texts)
        if happ_row and not hide_dead_actions:
            keyboard.append(happ_row)

        if is_trial:
            keyboard.append(
                [
                    apply_button_style(
                        InlineKeyboardButton(
                            text=texts.MENU_BUY_SUBSCRIPTION,
                            callback_data='subscription_upgrade',
                        ),
                        'subscription:upgrade',
                    )
                ]
            )
            if hide_dead_actions:
                keyboard.append([topup_button])
        else:
            # Проверяем, является ли тариф суточным
            tariff = getattr(subscription, 'tariff', None) if subscription else None
            is_daily_tariff = tariff and getattr(tariff, 'is_daily', False)
            # Куплена в классике, потом включили тарифы: продлить нельзя,
            # автоплатёж не работает — в меню один путь, «Перейти на тариф».
            is_legacy_subscription = _legacy_subscription(subscription)

            if is_daily_tariff:
                # Для суточного тарифа: проверяем статус подписки
                from app.database.models import SubscriptionStatus

                sub_status = getattr(subscription, 'status', None)
                is_paused = getattr(subscription, 'is_daily_paused', False)
                is_daily_inactive = sub_status in (
                    SubscriptionStatus.DISABLED.value,
                    SubscriptionStatus.EXPIRED.value,
                    SubscriptionStatus.LIMITED.value,
                )

                if is_daily_inactive or is_paused:
                    # Подписка остановлена (системой или пользователем) — показываем «Возобновить»
                    pause_text = texts.t('RESUME_DAILY_BUTTON', '▶️ Возобновить подписку')
                else:
                    pause_text = texts.t('PAUSE_DAILY_BUTTON', '⏸️ Приостановить подписку')
                keyboard.append(
                    [InlineKeyboardButton(text=pause_text, callback_data='toggle_daily_subscription_pause')]
                )
            elif is_legacy_subscription:
                # Старая подписка (куплена в классике, тарифа нет, а оператор на
                # тарифах): продления и автоплатежа у неё нет, единственный путь —
                # выбрать тариф, он надевается на эту же подписку.
                keyboard.append(
                    [
                        InlineKeyboardButton(
                            text=texts.t('MOVE_TO_TARIFF_BUTTON', '📦 Перейти на тариф'),
                            callback_data='tariff_switch',
                        )
                    ]
                )
            else:
                # Для обычного тарифа: [Продлить подписку], а «Пополнить» встаёт в ряд к «Устройства»
                keyboard.append(
                    [
                        InlineKeyboardButton(
                            text='Продлить подписку',
                            callback_data='subscription_extend',
                            style='primary',
                            icon_custom_emoji_id='5334552404736104314',
                        )
                    ]
                )

            # Истёкшей/отключённой подписке ряд устройств показываем только
            # когда лимит реально превышен — это единственный способ починить 3/1.
            # «Пополнить» при этом доступно в любом состоянии подписки.
            if not hide_dead_actions or devices_over_limit:
                devices_row = [
                    InlineKeyboardButton(
                        text='Устройства',
                        callback_data='subscription_manage_devices',
                        icon_custom_emoji_id=DEVICES_BUTTON_ICON_ID,
                    ),
                    topup_button,
                ]
                keyboard.append(devices_row)
            else:
                keyboard.append([topup_button])
            # Если автоплатёж уже был привязан, на неактивной подписке оставляем
            # вход только чтобы выключить его — иначе привязку не остановить.
            if hide_dead_actions and getattr(subscription, 'autopay_enabled', False):
                keyboard.append(
                    [
                        InlineKeyboardButton(
                            text='Автоплатёж',
                            callback_data='subscription_autopay',
                            icon_custom_emoji_id='5454156248813432363',
                        )
                    ]
                )

            # «Настройки» показываем, только если в них есть что-то кроме «Назад»
            # (управление устройствами и перевыпуск вынесены отдельными пунктами ниже).
            settings_markup = get_updated_subscription_settings_keyboard(
                language,
                True,
                tariff=tariff,
                subscription=subscription,
                is_legacy_subscription=is_legacy_subscription,
            )
            if len(settings_markup.inline_keyboard) > 1 and not hide_dead_actions:
                keyboard.append(
                    [
                        InlineKeyboardButton(
                            text=texts.t('SUBSCRIPTION_SETTINGS_BUTTON', '⚙️ Настройки'),
                            callback_data='subscription_settings',
                        )
                    ]
                )
            # В single-tariff «Продлить» — единственное действие по тарифу;
            # «Купить тариф» дублирует его и вдобавок сбрасывает трафик при
            # покупке. Оставляем кнопку только для мульти-тарифа.
            if (
                settings.is_multi_tariff_enabled()
                and settings.is_tariffs_mode()
                and subscription
                and not is_legacy_subscription
                and getattr(subscription, 'actual_status', None) in ('expired', 'disabled')
            ):
                keyboard.append(
                    [
                        InlineKeyboardButton(
                            text=texts.t('BUY_TARIFF_BUTTON', '📦 Купить тариф'), callback_data='menu_buy'
                        )
                    ]
                )

            # Кнопка докупки трафика для платных подписок
            # В режиме тарифов проверяем can_topup_traffic() у тарифа, в классическом - глобальные настройки
            show_traffic_topup = False
            if subscription and (subscription.traffic_limit_gb or 0) > 0:
                if settings.is_tariffs_mode() and tariff:
                    show_traffic_topup = tariff.can_topup_traffic()
                elif is_legacy_subscription:
                    # Старая подписка: классические пакеты трафика ей не продаём — сперва переход на тариф.
                    show_traffic_topup = False
                elif settings.is_traffic_topup_enabled() and not settings.is_traffic_topup_blocked():
                    show_traffic_topup = True

            # Посквадный премиум-лимит не связан с общим трафиком подписки: тариф
            # бывает безлимитным в целом и при этом ограничивать отдельный сквад.
            # Поэтому вход открывается и тогда, когда обычная докупка недоступна.
            if has_premium_topup:
                show_traffic_topup = True

            if show_traffic_topup and not hide_dead_actions:
                keyboard.append(
                    [
                        InlineKeyboardButton(
                            text=texts.t('BUY_TRAFFIC_BUTTON', 'Докупить трафик'),
                            callback_data='buy_traffic',
                            icon_custom_emoji_id='5303396278179210513',
                        )
                    ]
                )

    # Триалу управление устройствами недоступно: хендлер отклоняет любой trial,
    # поэтому кнопку не показываем даже при превышении лимита.

    actions: list[InlineKeyboardButton] = []
    if has_subscription and settings.is_subscription_revoke_enabled() and not hide_dead_actions:
        actions.append(
            InlineKeyboardButton(
                text='Перевыпустить', callback_data='subscription_revoke', icon_custom_emoji_id='4911241630633165627'
            )
        )
    if not has_subscription:
        actions.append(
            InlineKeyboardButton(
                text='Промокод', callback_data='menu_promocode', icon_custom_emoji_id='5283232570660634549'
            )
        )
    elif adblock := get_subscription_adblock_button(language, subscription):
        actions.append(adblock)
    if actions:
        keyboard.append(actions)

    if gift_enabled and _GIFT_BUTTON_VISIBLE:
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('GIFT_SUBSCRIPTION_BUTTON', '🎁 Подарить подписку'),
                    callback_data='subscription_gift',
                )
            ]
        )

    keyboard.append([InlineKeyboardButton(text=texts.BACK, callback_data='back_to_menu')])

    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_payment_methods_keyboard_with_cart(
    language: str = 'ru',
    amount_kopeks: int = 0,
    back_callback: str = 'back_to_menu',
) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    keyboard = get_payment_methods_keyboard(amount_kopeks, language, back_callback=back_callback)
    if not settings.CART_RESUME_ENABLED:
        return keyboard

    # Добавляем кнопку "Очистить корзину"
    keyboard.inline_keyboard.append(
        [InlineKeyboardButton(text='🗑️ Очистить корзину и вернуться', callback_data='clear_saved_cart')]
    )

    # Добавляем кнопку возврата к оформлению подписки
    keyboard.inline_keyboard.insert(
        -1,
        [  # Вставляем перед кнопкой "назад"
            InlineKeyboardButton(text=texts.RETURN_TO_SUBSCRIPTION_CHECKOUT, callback_data='return_to_saved_cart')
        ],
    )

    return keyboard


def get_subscription_confirm_keyboard_with_cart(
    language: str = 'ru',
    back_callback: str = 'subscription_config_back',
) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    rows = [[InlineKeyboardButton(text='✅ Подтвердить покупку', callback_data='subscription_confirm')]]
    if settings.CART_RESUME_ENABLED:
        rows.append([InlineKeyboardButton(text='🗑️ Очистить корзину', callback_data='clear_saved_cart')])
    rows.append(
        [
            InlineKeyboardButton(
                text=texts.BACK,
                callback_data=back_callback,
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def get_insufficient_balance_keyboard_with_cart(
    language: str = 'ru',
    amount_kopeks: int = 0,
    resume_callback: str | None = None,
    resume_text: str | None = None,
    back_callback: str | None = None,
) -> InlineKeyboardMarkup:
    # Используем обновленную версию с флагом has_saved_cart=True
    keyboard = get_insufficient_balance_keyboard(
        language,
        amount_kopeks=amount_kopeks,
        has_saved_cart=settings.CART_RESUME_ENABLED,
        resume_callback=resume_callback,
        resume_text=resume_text,
        back_callback=back_callback,
    )
    if not settings.CART_RESUME_ENABLED:
        return keyboard

    # Добавляем кнопку очистки корзины в начало
    keyboard.inline_keyboard.insert(
        0,
        [
            InlineKeyboardButton(
                text='🗑️ Очистить корзину и вернуться',
                callback_data='clear_saved_cart',
            )
        ],
    )

    return keyboard


def get_trial_keyboard(language: str = 'ru') -> InlineKeyboardMarkup:
    texts = get_texts(language)
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                apply_button_style(
                    InlineKeyboardButton(
                        text=texts.t('TRIAL_ACTIVATE_BUTTON', '🎁 Активировать'), callback_data='trial_activate'
                    ),
                    'subscription:trial_activate',
                ),
                InlineKeyboardButton(text=texts.BACK, callback_data='back_to_menu'),
            ]
        ]
    )


def get_subscription_period_keyboard(
    language: str = DEFAULT_LANGUAGE,
    user: User | None = None,
    *,
    back_callback: str = 'back_to_menu',
    callback_prefix: str = 'period_',
) -> InlineKeyboardMarkup:
    """
    Generate subscription period selection keyboard with personalized pricing.

    Args:
        language: User's language code
        user: User object for personalized discounts (None = default discounts)
        back_callback: Callback of the back button
        callback_prefix: Prefix of the period callbacks.  The read-only stale
            screen uses its own prefix so that its buttons do not depend on the
            FSM state of a live order.

    Returns:
        InlineKeyboardMarkup with period buttons showing personalized prices
    """
    from app.utils.price_display import calculate_user_price

    texts = get_texts(language)
    keyboard = []

    available_periods = settings.get_available_subscription_periods()

    for days in available_periods:
        # Get base price for this period
        base_price = PERIOD_PRICES.get(days, 0)

        # Calculate personalized price with user's discounts
        price_info = calculate_user_price(user, base_price, days, 'period')

        # Format period description
        period_display = format_period_description(days, language)

        discounted = discounted_period_button(
            period_display,
            texts.format_price(price_info.final_price),
            price_info.base_price,
            price_info.final_price,
        )
        if discounted is not None:
            button_text, button_icon = discounted
        else:
            # Без скидки — прежняя цена и прежняя иконка.
            button_text = format_price_button(
                period_label=period_display,
                price_info=price_info,
                format_price_func=texts.format_price,
                emphasize=False,
                add_exclamation=False,
            )
            button_icon = PERIOD_BUTTON_ICON_ID

        keyboard.append(
            [
                InlineKeyboardButton(
                    text=button_text,
                    callback_data=f'{callback_prefix}{days}',
                    icon_custom_emoji_id=button_icon,
                )
            ]
        )

    # Кнопка "Простая покупка" была убрана из выбора периода подписки

    pad_button_labels(keyboard, (callback_prefix,))
    keyboard.append([InlineKeyboardButton(text=texts.BACK, callback_data=back_callback)])

    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_traffic_packages_keyboard(language: str = DEFAULT_LANGUAGE) -> InlineKeyboardMarkup:
    from app.config import settings

    if settings.is_traffic_topup_blocked():
        return get_back_keyboard(language)

    logger.info('🔍 RAW CONFIG', TRAFFIC_PACKAGES_CONFIG=settings.TRAFFIC_PACKAGES_CONFIG)

    all_packages = settings.get_traffic_packages()
    logger.info('🔍 ALL PACKAGES', all_packages=all_packages)

    enabled_packages = [pkg for pkg in all_packages if pkg['enabled']]
    disabled_packages = [pkg for pkg in all_packages if not pkg['enabled']]

    logger.info('🔍 ENABLED: packages', enabled_packages_count=len(enabled_packages))
    logger.info('🔍 DISABLED: packages', disabled_packages_count=len(disabled_packages))

    for pkg in disabled_packages:
        logger.info('🔍 DISABLED PACKAGE: kopeks, enabled', pkg=pkg['gb'], pkg_2=pkg['price'], pkg_3=pkg['enabled'])

    texts = get_texts(language)
    keyboard = []

    traffic_packages = settings.get_traffic_packages()

    for package in traffic_packages:
        gb = package['gb']
        package['price']
        enabled = package['enabled']

        if not enabled:
            continue

        if gb == 0:
            text = f'♾️ Безлимит - {settings.format_price(package["price"])}'
        else:
            text = f'📊 {gb} ГБ - {settings.format_price(package["price"])}'

        keyboard.append([InlineKeyboardButton(text=text, callback_data=f'traffic_{gb}')])

    if not keyboard:
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('TRAFFIC_PACKAGES_NOT_CONFIGURED', '⚠️ Пакеты трафика не настроены'),
                    callback_data='no_traffic_packages',
                )
            ]
        )

    keyboard.append([InlineKeyboardButton(text=texts.BACK, callback_data='subscription_config_back')])

    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_countries_keyboard(
    countries: list[dict], selected: list[str], language: str = DEFAULT_LANGUAGE
) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    keyboard = []

    for country in countries:
        if not country.get('is_available', True):
            continue

        emoji = '✅' if country['uuid'] in selected else '⚪'

        if country['price_kopeks'] > 0:
            price_text = f' (+{texts.format_price(country["price_kopeks"])})'
        else:
            price_text = ' (Бесплатно)'

        keyboard.append(
            [
                InlineKeyboardButton(
                    text=f'{emoji} {country["name"]}{price_text}', callback_data=f'country_{country["uuid"]}'
                )
            ]
        )

    if not keyboard:
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('NO_SERVERS_AVAILABLE', '❌ Нет доступных серверов'), callback_data='no_servers'
                )
            ]
        )

    keyboard.extend(
        [
            [
                InlineKeyboardButton(
                    text=texts.t('CONTINUE_BUTTON', '✅ Продолжить'), callback_data='countries_continue'
                )
            ],
            [InlineKeyboardButton(text=texts.BACK, callback_data='subscription_config_back')],
        ]
    )

    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_devices_keyboard(current: int, language: str = DEFAULT_LANGUAGE) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    keyboard = []

    start_devices = settings.DEFAULT_DEVICE_LIMIT
    max_devices = settings.MAX_DEVICES_LIMIT if settings.MAX_DEVICES_LIMIT > 0 else 100
    end_devices = min(max_devices + 1, start_devices + 10)

    buttons = []

    for devices in range(start_devices, end_devices):
        price = max(0, devices - settings.DEFAULT_DEVICE_LIMIT) * settings.PRICE_PER_DEVICE
        price_text = f' (+{texts.format_price(price)})' if price > 0 else ' (вкл.)'
        emoji = '✅' if devices == current else '⚪'

        button_text = f'{emoji} {devices}{price_text}'

        buttons.append(InlineKeyboardButton(text=button_text, callback_data=f'devices_{devices}'))

    for i in range(0, len(buttons), 2):
        if i + 1 < len(buttons):
            keyboard.append([buttons[i], buttons[i + 1]])
        else:
            keyboard.append([buttons[i]])

    keyboard.extend(
        [
            [InlineKeyboardButton(text=texts.t('CONTINUE_BUTTON', '✅ Продолжить'), callback_data='devices_continue')],
            [InlineKeyboardButton(text=texts.BACK, callback_data='subscription_config_back')],
        ]
    )

    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def _get_device_declension(count: int) -> str:
    if count % 10 == 1 and count % 100 != 11:
        return 'устройство'
    if count % 10 in [2, 3, 4] and count % 100 not in [12, 13, 14]:
        return 'устройства'
    return 'устройств'


def get_subscription_confirm_keyboard(
    language: str = DEFAULT_LANGUAGE,
    cancel_callback: str = 'subscription_cancel',
) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=texts.CONFIRM, callback_data='subscription_confirm'),
                InlineKeyboardButton(text=texts.CANCEL, callback_data=cancel_callback),
            ]
        ]
    )


def get_balance_keyboard(language: str = DEFAULT_LANGUAGE) -> InlineKeyboardMarkup:
    texts = get_texts(language)

    keyboard = [
        [
            InlineKeyboardButton(text=texts.BALANCE_HISTORY, callback_data='balance_history'),
            InlineKeyboardButton(text=texts.BALANCE_TOP_UP, callback_data='balance_topup'),
        ],
    ]
    if settings.YOOKASSA_RECURRENT_ENABLED:
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('SAVED_CARDS_BUTTON', '💳 Привязанные карты'),
                    callback_data='saved_cards_list',
                )
            ]
        )
    keyboard.append([InlineKeyboardButton(text=texts.BACK, callback_data='back_to_menu')])

    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def _apply_payment_name_overrides(keyboard: list[list[InlineKeyboardButton]]) -> None:
    """Replace payment-method button labels with cabinet-set display names.

    Bot keyboards build labels from locale strings / ``*_DISPLAY_NAME`` settings,
    which ignore the per-method overrides operators set in the cabinet
    (``PaymentMethodConfig.display_name``). Here we decode the method_id from each
    ``topup_*`` callback and, when an override exists, show it — so bot button
    labels stay in sync with the cabinet. No override -> the original label is kept.
    """
    from app.services.payment_method_config_service import get_display_name_override

    for row in keyboard:
        for idx, button in enumerate(row):
            data = button.callback_data or ''
            if data.startswith('topup_amount|'):
                parts = data.split('|')
                method = parts[1] if len(parts) > 1 else ''
            elif data.startswith('topup_'):
                method = data[len('topup_') :]
            else:
                continue
            override = get_display_name_override(method) if method else None
            if override:
                row[idx] = button.model_copy(update={'text': override})


def _apply_payment_method_button_styles(keyboard: list[list[InlineKeyboardButton]]) -> None:
    """Точечные иконки/primary для способов оплаты и «Назад».

    Ключи реестра: ``method:<id>``, ``method:support``, ``nav:back``.
    """
    for row in keyboard:
        for idx, button in enumerate(row):
            data = button.callback_data or ''
            if data == 'back_to_menu':
                row[idx] = apply_button_style(button, 'nav:back')
                continue
            if data.startswith('topup_amount|'):
                parts = data.split('|')
                method = parts[1] if len(parts) > 1 else ''
            elif data.startswith('topup_'):
                method = data[len('topup_') :]
            else:
                continue
            if method:
                row[idx] = apply_button_style(button, f'method:{method}')


def get_payment_methods_keyboard(
    amount_kopeks: int,
    language: str = DEFAULT_LANGUAGE,
    *,
    back_callback: str = 'back_to_menu',
    exclude_methods: Collection[str] | None = None,
    include_support: bool = True,
) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    keyboard = []

    amount_kopeks = max(0, int(amount_kopeks or 0))

    def _build_callback(method: str) -> str:
        if amount_kopeks > 0:
            return f'topup_amount|{method}|{amount_kopeks}'
        return f'topup_{method}'

    if settings.TELEGRAM_STARS_ENABLED:
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_TELEGRAM_STARS', '⭐ Telegram Stars'), callback_data=_build_callback('stars')
                )
            ]
        )

    if settings.is_yookassa_enabled():
        if settings.YOOKASSA_SBP_ENABLED:
            keyboard.append(
                [
                    InlineKeyboardButton(
                        text=texts.t('PAYMENT_SBP_YOOKASSA', '🏦 Оплатить по СБП (YooKassa)'),
                        callback_data=_build_callback('yookassa_sbp'),
                    )
                ]
            )

        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_CARD_YOOKASSA', '💳 Банковская карта (YooKassa)'),
                    callback_data=_build_callback('yookassa'),
                )
            ]
        )

    if settings.TRIBUTE_ENABLED:
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_CARD_TRIBUTE', '💳 Банковская карта (Tribute)'),
                    callback_data=_build_callback('tribute'),
                )
            ]
        )

    if settings.is_mulenpay_enabled():
        mulenpay_name = settings.get_mulenpay_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t(
                        'PAYMENT_CARD_MULENPAY',
                        '💳 Банковская карта ({mulenpay_name})',
                    ).format(mulenpay_name=mulenpay_name),
                    callback_data=_build_callback('mulenpay'),
                )
            ]
        )

    if settings.is_wata_enabled():
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_CARD_WATA', '💳 Банковская карта (WATA)'),
                    callback_data=_build_callback('wata'),
                )
            ]
        )

    if settings.is_pal24_enabled():
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_CARD_PAL24', '🏦 СБП (PayPalych)'), callback_data=_build_callback('pal24')
                )
            ]
        )

    if settings.is_platega_enabled() and settings.get_platega_active_methods():
        platega_name = settings.get_platega_display_name()
        if settings.PLATEGA_INLINE_METHODS:
            for method_code in settings.get_platega_active_methods():
                title = settings.get_platega_method_display_title(method_code)
                keyboard.append(
                    [
                        InlineKeyboardButton(
                            text=f'{title} ({platega_name})',
                            callback_data=_build_callback(f'platega_m{method_code}'),
                        )
                    ]
                )
        else:
            keyboard.append(
                [
                    InlineKeyboardButton(
                        text=texts.t('PAYMENT_PLATEGA', f'💳 {platega_name}'),
                        callback_data=_build_callback('platega'),
                    )
                ]
            )

    if settings.is_cryptobot_enabled():
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_CRYPTOBOT', '🪙 Криптовалюта (CryptoBot)'),
                    callback_data=_build_callback('cryptobot'),
                )
            ]
        )

    if settings.is_heleket_enabled():
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_HELEKET', '🪙 Криптовалюта (Heleket)'),
                    callback_data=_build_callback('heleket'),
                )
            ]
        )

    if settings.is_cloudpayments_enabled():
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_CLOUDPAYMENTS', '💳 Банковская карта (CloudPayments)'),
                    callback_data=_build_callback('cloudpayments'),
                )
            ]
        )

    if settings.is_freekassa_sbp_enabled():
        sbp_name = settings.get_freekassa_sbp_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_FREEKASSA_SBP', f'📱 {sbp_name}'),
                    callback_data=_build_callback('freekassa_sbp'),
                )
            ]
        )

    if settings.is_freekassa_card_enabled():
        card_name = settings.get_freekassa_card_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_FREEKASSA_CARD', f'💳 {card_name}'),
                    callback_data=_build_callback('freekassa_card'),
                )
            ]
        )

    if (
        settings.is_freekassa_enabled()
        and not settings.is_freekassa_sbp_enabled()
        and not settings.is_freekassa_card_enabled()
    ):
        freekassa_name = settings.get_freekassa_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_FREEKASSA', f'💳 {freekassa_name}'),
                    callback_data=_build_callback('freekassa'),
                )
            ]
        )

    if settings.is_kassa_ai_sbp_enabled():
        sbp_name = settings.get_kassa_ai_sbp_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_KASSA_AI_SBP', f'📱 {sbp_name}'),
                    callback_data=_build_callback('kassa_ai_sbp'),
                )
            ]
        )

    if settings.is_kassa_ai_card_enabled():
        card_name = settings.get_kassa_ai_card_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_KASSA_AI_CARD', f'💳 {card_name}'),
                    callback_data=_build_callback('kassa_ai_card'),
                )
            ]
        )

    if settings.is_kassa_ai_sberpay_enabled():
        sberpay_name = settings.get_kassa_ai_sberpay_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_KASSA_AI_SBERPAY', f'💳 {sberpay_name}'),
                    callback_data=_build_callback('kassa_ai_sberpay'),
                )
            ]
        )

    if (
        settings.is_kassa_ai_enabled()
        and not settings.is_kassa_ai_sbp_enabled()
        and not settings.is_kassa_ai_card_enabled()
        and not settings.is_kassa_ai_sberpay_enabled()
    ):
        kassa_ai_name = settings.get_kassa_ai_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_KASSA_AI', f'💳 {kassa_ai_name}'), callback_data=_build_callback('kassa_ai')
                )
            ]
        )

    if settings.is_riopay_enabled():
        riopay_name = settings.get_riopay_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_RIOPAY', f'💳 Банковская карта ({riopay_name})'),
                    callback_data=_build_callback('riopay'),
                )
            ]
        )

    if settings.is_severpay_enabled():
        severpay_name = settings.get_severpay_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_SEVERPAY', f'💳 Банковская карта ({severpay_name})'),
                    callback_data=_build_callback('severpay'),
                )
            ]
        )

    if settings.is_paypear_enabled():
        paypear_name = settings.get_paypear_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_PAYPEAR', f'💳 Оплата ({paypear_name})'),
                    callback_data=_build_callback('paypear'),
                )
            ]
        )

    if settings.is_rollypay_enabled():
        rollypay_name = settings.get_rollypay_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_ROLLYPAY', f'💳 {rollypay_name}'),
                    callback_data=_build_callback('rollypay'),
                )
            ]
        )

    if settings.is_overpay_enabled():
        overpay_name = settings.get_overpay_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_OVERPAY', f'💳 {overpay_name}'),
                    callback_data=_build_callback('overpay'),
                )
            ]
        )

    if settings.is_aurapay_sbp_enabled():
        sbp_name = settings.get_aurapay_sbp_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_AURAPAY_SBP', f'📱 {sbp_name}'),
                    callback_data=_build_callback('aurapay_sbp'),
                )
            ]
        )

    if settings.is_aurapay_card_enabled():
        card_name = settings.get_aurapay_card_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_AURAPAY_CARD', f'💳 {card_name}'),
                    callback_data=_build_callback('aurapay_card'),
                )
            ]
        )

    if (
        settings.is_aurapay_enabled()
        and not settings.is_aurapay_sbp_enabled()
        and not settings.is_aurapay_card_enabled()
    ):
        aurapay_name = settings.get_aurapay_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_AURAPAY', f'💳 {aurapay_name}'),
                    callback_data=_build_callback('aurapay'),
                )
            ]
        )

    if settings.is_etoplatezhi_sbp_enabled():
        sbp_name = settings.get_etoplatezhi_sbp_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_ETOPLATEZHI_SBP', f'📱 {sbp_name}'),
                    callback_data=_build_callback('etoplatezhi_sbp'),
                )
            ]
        )

    if settings.is_etoplatezhi_card_enabled():
        card_name = settings.get_etoplatezhi_card_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_ETOPLATEZHI_CARD', f'💳 {card_name}'),
                    callback_data=_build_callback('etoplatezhi_card'),
                )
            ]
        )

    if (
        settings.is_etoplatezhi_enabled()
        and not settings.is_etoplatezhi_sbp_enabled()
        and not settings.is_etoplatezhi_card_enabled()
    ):
        etoplatezhi_name = settings.get_etoplatezhi_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_ETOPLATEZHI', f'💳 {etoplatezhi_name}'),
                    callback_data=_build_callback('etoplatezhi'),
                )
            ]
        )

    if settings.is_antilopay_sbp_enabled():
        sbp_name = settings.get_antilopay_sbp_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_ANTILOPAY_SBP', f'📱 {sbp_name}'),
                    callback_data=_build_callback('antilopay_sbp'),
                )
            ]
        )

    if settings.is_antilopay_card_enabled():
        card_name = settings.get_antilopay_card_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_ANTILOPAY_CARD', f'💳 {card_name}'),
                    callback_data=_build_callback('antilopay_card'),
                )
            ]
        )

    if settings.is_antilopay_sberpay_enabled():
        sberpay_name = settings.get_antilopay_sberpay_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_ANTILOPAY_SBERPAY', f'💳 {sberpay_name}'),
                    callback_data=_build_callback('antilopay_sberpay'),
                )
            ]
        )

    if (
        settings.is_antilopay_enabled()
        and not settings.is_antilopay_sbp_enabled()
        and not settings.is_antilopay_card_enabled()
        and not settings.is_antilopay_sberpay_enabled()
    ):
        antilopay_name = settings.get_antilopay_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_ANTILOPAY', f'💳 {antilopay_name}'),
                    callback_data=_build_callback('antilopay'),
                )
            ]
        )

    if settings.is_jupiter_sbp_enabled():
        jupiter_sbp_name = settings.get_jupiter_sbp_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_JUPITER_SBP', f'📱 {jupiter_sbp_name}'),
                    callback_data=_build_callback('jupiter_sbp'),
                )
            ]
        )

    if settings.is_jupiter_enabled() and not settings.is_jupiter_sbp_enabled():
        jupiter_name = settings.get_jupiter_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_JUPITER', f'🪐 {jupiter_name}'),
                    callback_data=_build_callback('jupiter'),
                )
            ]
        )

    if settings.is_donut_card_enabled():
        donut_card_name = settings.get_donut_card_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_DONUT_CARD', f'💳 {donut_card_name}'),
                    callback_data=_build_callback('donut_card'),
                )
            ]
        )

    if settings.is_donut_sbp_enabled():
        donut_sbp_name = settings.get_donut_sbp_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_DONUT_SBP', f'📱 {donut_sbp_name}'),
                    callback_data=_build_callback('donut_sbp'),
                )
            ]
        )

    if settings.is_donut_sbp_qr_enabled():
        donut_qr_name = settings.get_donut_sbp_qr_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_DONUT_SBP_QR', f'🏦 {donut_qr_name}'),
                    callback_data=_build_callback('donut_sbp_qr'),
                )
            ]
        )

    if (
        settings.is_donut_enabled()
        and not settings.is_donut_card_enabled()
        and not settings.is_donut_sbp_enabled()
        and not settings.is_donut_sbp_qr_enabled()
    ):
        donut_name = settings.get_donut_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_DONUT', f'🍩 {donut_name}'),
                    callback_data=_build_callback('donut'),
                )
            ]
        )

    if settings.is_lava_card_enabled():
        lava_card_name = settings.get_lava_card_display_name()
        lava_name = settings.get_lava_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_LAVA_CARD', f'💳 {lava_card_name} - через {lava_name}'),
                    callback_data=_build_callback('lava_card'),
                )
            ]
        )

    if settings.is_lava_sbp_enabled():
        lava_sbp_name = settings.get_lava_sbp_display_name()
        lava_name = settings.get_lava_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_LAVA_SBP', f'📱 {lava_sbp_name} - через {lava_name}'),
                    callback_data=_build_callback('lava_sbp'),
                )
            ]
        )

    if settings.is_lava_enabled() and not settings.is_lava_card_enabled() and not settings.is_lava_sbp_enabled():
        lava_name = settings.get_lava_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_LAVA', f'🌋 {lava_name}'),
                    callback_data=_build_callback('lava'),
                )
            ]
        )

    if settings.is_cispay_card_enabled():
        cispay_card_name = settings.get_cispay_card_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_CISPAY_CARD', f'💳 {cispay_card_name}'),
                    callback_data=_build_callback('cispay_card'),
                )
            ]
        )

    if settings.is_cispay_sbp_enabled():
        cispay_sbp_name = settings.get_cispay_sbp_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_CISPAY_SBP', f'📱 {cispay_sbp_name}'),
                    callback_data=_build_callback('cispay_sbp'),
                )
            ]
        )

    if settings.is_cispay_enabled() and not settings.is_cispay_card_enabled() and not settings.is_cispay_sbp_enabled():
        cispay_name = settings.get_cispay_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_CISPAY', f'💳 {cispay_name}'),
                    callback_data=_build_callback('cispay'),
                )
            ]
        )

    if settings.is_cashera_enabled():
        cashera_name = settings.get_cashera_display_name()
        if settings.CASHERA_INLINE_METHODS:
            for method_code in settings.get_cashera_active_methods():
                title = settings.get_cashera_method_display_title(method_code)
                keyboard.append(
                    [
                        InlineKeyboardButton(
                            text=f'{title} ({cashera_name})',
                            callback_data=_build_callback(f'cashera_m_{method_code}'),
                        )
                    ]
                )
        else:
            keyboard.append(
                [
                    InlineKeyboardButton(
                        text=texts.t('PAYMENT_CASHERA', f'💳 {cashera_name}'),
                        callback_data=_build_callback('cashera'),
                    )
                ]
            )

    if settings.is_tabpay_card_enabled():
        tabpay_card_name = settings.get_tabpay_card_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_TABPAY_CARD', f'💳 {tabpay_card_name}'),
                    callback_data=_build_callback('tabpay_card'),
                )
            ]
        )

    if settings.is_tabpay_sbp_enabled():
        tabpay_sbp_name = settings.get_tabpay_sbp_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_TABPAY_SBP', f'📱 {tabpay_sbp_name}'),
                    callback_data=_build_callback('tabpay_sbp'),
                )
            ]
        )

    if settings.is_tabpay_enabled() and not settings.is_tabpay_card_enabled() and not settings.is_tabpay_sbp_enabled():
        tabpay_name = settings.get_tabpay_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_TABPAY', f'💳 {tabpay_name}'),
                    callback_data=_build_callback('tabpay'),
                )
            ]
        )

    if settings.is_paritypay_card_enabled():
        paritypay_card_name = settings.get_paritypay_card_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_PARITYPAY_CARD', f'💳 {paritypay_card_name}'),
                    callback_data=_build_callback('paritypay_card'),
                )
            ]
        )

    if settings.is_paritypay_sbp_enabled():
        paritypay_sbp_name = settings.get_paritypay_sbp_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_PARITYPAY_SBP', f'📱 {paritypay_sbp_name}'),
                    callback_data=_build_callback('paritypay_sbp'),
                )
            ]
        )

    if (
        settings.is_paritypay_enabled()
        and not settings.is_paritypay_card_enabled()
        and not settings.is_paritypay_sbp_enabled()
    ):
        paritypay_name = settings.get_paritypay_display_name()
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_PARITYPAY', f'💳 {paritypay_name}'),
                    callback_data=_build_callback('paritypay'),
                )
            ]
        )

    if exclude_methods:
        excluded = {str(method).strip() for method in exclude_methods}

        def _row_method(row: list[InlineKeyboardButton]) -> str | None:
            if len(row) != 1:
                return None
            callback_data = row[0].callback_data or ''
            if callback_data.startswith('topup_amount|'):
                parts = callback_data.split('|')
                return parts[1] if len(parts) > 1 else None
            if callback_data.startswith('topup_') and callback_data != 'topup_support':
                return callback_data[len('topup_') :]
            return None

        keyboard[:] = [row for row in keyboard if _row_method(row) not in excluded]

    if include_support and settings.is_support_topup_enabled():
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('PAYMENT_VIA_SUPPORT', '🛠️ Через поддержку'), callback_data='topup_support'
                )
            ]
        )

    keyboard.append([InlineKeyboardButton(text=texts.BACK, callback_data=back_callback)])

    _apply_payment_name_overrides(keyboard)
    _apply_payment_method_button_styles(keyboard)

    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_yookassa_payment_keyboard(
    payment_id: str, amount_kopeks: int, confirmation_url: str, language: str = DEFAULT_LANGUAGE
) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=texts.t('PAY_NOW_BUTTON', '💳 Оплатить'), url=confirmation_url)],
            [
                InlineKeyboardButton(
                    text=texts.t('CHECK_STATUS_BUTTON', '📊 Проверить статус'),
                    callback_data=f'check_yookassa_status_{payment_id}',
                )
            ],
            [InlineKeyboardButton(text=texts.t('MY_BALANCE_BUTTON', '💰 Мой баланс'), callback_data='menu_balance')],
        ]
    )


def get_autopay_notification_keyboard(subscription_id: int, language: str = DEFAULT_LANGUAGE) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    sub_btn_text = (
        texts.t('MY_SUBSCRIPTIONS_BUTTON', '📱 Мои подписки')
        if settings.is_multi_tariff_enabled()
        else texts.t('MY_SUBSCRIPTION_BUTTON', '📱 Моя подписка')
    )

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                build_miniapp_or_callback_button(
                    text=texts.t('TOPUP_BALANCE_BUTTON', '💳 Пополнить баланс'), callback_data='balance_topup'
                )
            ],
            [build_miniapp_or_callback_button(text=sub_btn_text, callback_data='menu_subscription')],
        ]
    )


def get_referral_keyboard(language: str = DEFAULT_LANGUAGE) -> InlineKeyboardMarkup:
    texts = get_texts(language)

    keyboard = [
        [
            InlineKeyboardButton(
                text=texts.t('CREATE_INVITE_BUTTON', '📝 Создать приглашение'), callback_data='referral_create_invite'
            )
        ],
        [InlineKeyboardButton(text=texts.t('SHOW_QR_BUTTON', '📱 Показать QR код'), callback_data='referral_show_qr')],
        [
            InlineKeyboardButton(
                text=texts.t('REFERRAL_LIST_BUTTON', '👥 Список рефералов'), callback_data='referral_list'
            )
        ],
        [
            InlineKeyboardButton(
                text=texts.t('REFERRAL_ANALYTICS_BUTTON', '📊 Аналитика'), callback_data='referral_analytics'
            )
        ],
    ]

    # Кнопка появляется, только когда админ разрешил хотя бы одну из настроек:
    # экран, на котором нечего менять, обещает влияние, которого нет.
    if settings.is_referral_reward_kind_choice_enabled() or settings.is_referral_days_target_choice_enabled():
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('REFERRAL_REWARD_SETTINGS_BUTTON', '⚙️ Настройки наград'),
                    callback_data='referral_reward_settings',
                )
            ]
        )

    # Добавляем кнопку вывода, если включена
    if settings.is_referral_withdrawal_enabled():
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('REFERRAL_WITHDRAWAL_BUTTON', '💸 Запросить вывод'),
                    callback_data='referral_withdrawal',
                )
            ]
        )

    keyboard.append([InlineKeyboardButton(text=texts.BACK, callback_data='back_to_menu')])

    return InlineKeyboardMarkup(inline_keyboard=keyboard)


SUPPORT_URL = 'https://t.me/FunLay123'
SUPPORT_BUTTON_ICON_ID = '5332588449335628124'


def get_support_keyboard(language: str = DEFAULT_LANGUAGE) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text='Документы',
                    callback_data='legal_docs',
                    icon_custom_emoji_id=LEGAL_EMOJI_ID,
                )
            ],
            [
                InlineKeyboardButton(
                    text='Написать в поддержку',
                    url=SUPPORT_URL,
                    icon_custom_emoji_id=SUPPORT_BUTTON_ICON_ID,
                    style='primary',
                )
            ],
            [InlineKeyboardButton(text=texts.BACK, callback_data='back_to_menu')],
        ]
    )


def _legal_contacts_rows(origin: str) -> list[list[InlineKeyboardButton]]:
    if settings.LEGAL_HIDE_PERSONAL_DATA:
        return []
    return [[InlineKeyboardButton(text='Контакты', callback_data=f'legal_contacts:{origin}')]]


def get_legal_gate_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text='Публичная оферта', callback_data='legal_doc:offer:1:gate'),
                InlineKeyboardButton(text='Правила сервиса', callback_data='legal_doc:rules:1:gate'),
            ],
            [
                InlineKeyboardButton(text='Политика возвратов', callback_data='legal_doc:refund:1:gate'),
                InlineKeyboardButton(text='Политика конфиденциальности', callback_data='legal_doc:privacy:1:gate'),
            ],
            *_legal_contacts_rows('gate'),
            [
                InlineKeyboardButton(
                    text='Принимаю',
                    callback_data='legal_accept',
                    icon_custom_emoji_id='5460980668378931880',
                    style='primary',
                )
            ],
        ]
    )


def get_legal_documents_keyboard(language: str = DEFAULT_LANGUAGE) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text='Публичная оферта', callback_data='legal_doc:offer:1:hub')],
            [InlineKeyboardButton(text='Политика возвратов', callback_data='legal_doc:refund:1:hub')],
            [InlineKeyboardButton(text='Политика конфиденциальности', callback_data='legal_doc:privacy:1:hub')],
            [InlineKeyboardButton(text='Правила сервиса', callback_data='legal_doc:rules:1:hub')],
            *_legal_contacts_rows('hub'),
            [InlineKeyboardButton(text=texts.BACK, callback_data='back_to_menu')],
        ]
    )


def get_contacts_keyboard(origin: str = 'hub', language: str = DEFAULT_LANGUAGE) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    back = 'legal_gate' if origin == 'gate' else 'legal_docs'
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=texts.BACK, callback_data=back)]])


def get_legal_document_keyboard(
    key: str,
    page: int,
    total: int,
    origin: str,
    language: str = DEFAULT_LANGUAGE,
) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    back = 'legal_gate' if origin == 'gate' else 'legal_docs'
    rows: list[list[InlineKeyboardButton]] = []
    if total > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 1:
            nav.append(
                InlineKeyboardButton(
                    text='‹',
                    callback_data=f'legal_doc:{key}:{page - 1}:{origin}',
                )
            )
        nav.append(InlineKeyboardButton(text=f'{page}/{total}', callback_data='noop'))
        if page < total:
            nav.append(
                InlineKeyboardButton(
                    text='›',
                    callback_data=f'legal_doc:{key}:{page + 1}:{origin}',
                )
            )
        rows.append(nav)
    rows.append([InlineKeyboardButton(text=texts.BACK, callback_data=back)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def get_pagination_keyboard(
    current_page: int, total_pages: int, callback_prefix: str, language: str = DEFAULT_LANGUAGE
) -> list[list[InlineKeyboardButton]]:
    texts = get_texts(language)
    keyboard = []

    if total_pages > 1:
        row = []

        if current_page > 1:
            row.append(
                InlineKeyboardButton(
                    text=texts.t('PAGINATION_PREV', '⬅️'), callback_data=f'{callback_prefix}_page_{current_page - 1}'
                )
            )

        row.append(InlineKeyboardButton(text=f'{current_page}/{total_pages}', callback_data='current_page'))

        if current_page < total_pages:
            row.append(
                InlineKeyboardButton(
                    text=texts.t('PAGINATION_NEXT', '➡️'), callback_data=f'{callback_prefix}_page_{current_page + 1}'
                )
            )

        keyboard.append(row)

    return keyboard


def get_confirmation_keyboard(
    confirm_data: str, cancel_data: str = 'cancel', language: str = DEFAULT_LANGUAGE
) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=texts.YES, callback_data=confirm_data),
                InlineKeyboardButton(text=texts.NO, callback_data=cancel_data),
            ]
        ]
    )


def get_autopay_keyboard(
    language: str = DEFAULT_LANGUAGE,
    sub_id: int | None = None,
    *,
    enabled: bool = False,
) -> InlineKeyboardMarkup:
    """Экран автоплатежа: статус и один переключатель.

    ``enabled`` — текущее состояние подписки, от него зависит надпись на
    кнопке: показывать «Включить» рядом с «Выключить» бессмысленно, одна из
    двух кнопок всегда не соответствует состоянию. Направление переключения
    берёт обработчик из самого состояния, а не из callback_data.
    """
    texts = get_texts(language)
    back_cb = f'sm:{sub_id}' if sub_id and settings.is_multi_tariff_enabled() else 'menu_subscription'
    toggle_text = (
        texts.t('AUTOPAY_DISABLE_TOGGLE', 'Выключить автоплатеж')
        if enabled
        else texts.t('AUTOPAY_ENABLE_TOGGLE', 'Включить автоплатеж')
    )
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=toggle_text,
                    callback_data='autopay_toggle',
                    icon_custom_emoji_id='5258466217273871977',
                )
            ],
            [InlineKeyboardButton(text=texts.BACK, callback_data=back_cb)],
        ]
    )


_PAYMENT_METHOD_LOCALE_KEYS: dict[str, tuple[str, str]] = {
    'bank_card': ('PAYMENT_METHOD_BANK_CARD', '💳 Банковская карта'),
    'yoo_money': ('PAYMENT_METHOD_YOO_MONEY', '🟣 ЮMoney'),
    'sberbank': ('PAYMENT_METHOD_SBERBANK', '🟢 СберPay'),
    'tinkoff_bank': ('PAYMENT_METHOD_TINKOFF_BANK', '🟡 Т-Банк'),
    'sbp': ('PAYMENT_METHOD_SBP', '🏦 СБП'),
    'mir_pay': ('PAYMENT_METHOD_MIR_PAY', '🟦 Mir Pay'),
}


def _get_payment_method_display_name(card, language: str = DEFAULT_LANGUAGE) -> str:
    """Локализованное название метода оплаты + реквизиты."""
    texts = get_texts(language)

    # Для банковских карт title уже содержит тип + маску (например "Visa *4444")
    if card.method_type == 'bank_card' or (not card.method_type and card.card_last4):
        if card.title:
            return card.title
        if card.card_last4:
            return f'{card.card_type or "Card"} *{card.card_last4}'

    # Для остальных методов: локализованное название + реквизиты из title
    locale_entry = _PAYMENT_METHOD_LOCALE_KEYS.get(card.method_type)
    if locale_entry:
        key, default = locale_entry
        method_name = texts.t(key, default)
    else:
        method_name = card.method_type or 'Card'

    if card.title:
        return f'{method_name} {card.title}'
    return method_name


def get_saved_cards_keyboard(cards: list, language: str = DEFAULT_LANGUAGE) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    keyboard = []
    for card in cards:
        card_label = f'🗑 {_get_payment_method_display_name(card, language)}'
        keyboard.append([InlineKeyboardButton(text=card_label, callback_data=f'unlink_card_{card.id}')])
    keyboard.append([InlineKeyboardButton(text=texts.BACK, callback_data='menu_balance')])
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_confirm_unlink_keyboard(card_id: int, language: str = DEFAULT_LANGUAGE) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=texts.t('SAVED_CARDS_CONFIRM_YES', '✅ Да, отвязать'),
                    callback_data=f'confirm_unlink_{card_id}',
                ),
                InlineKeyboardButton(
                    text=texts.t('CANCEL', '❌ Отмена'),
                    callback_data='saved_cards_list',
                ),
            ]
        ]
    )


def get_autopay_days_keyboard(language: str = DEFAULT_LANGUAGE) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    keyboard = []

    for days in [1, 3, 7, 14]:
        keyboard.append(
            [InlineKeyboardButton(text=f'{days} {_get_days_word(days)}', callback_data=f'autopay_days_{days}')]
        )

    keyboard.append([InlineKeyboardButton(text=texts.BACK, callback_data='subscription_autopay')])

    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_autopay_period_keyboard(
    available_periods: list[int],
    current_period: int | None,
    language: str = DEFAULT_LANGUAGE,
) -> InlineKeyboardMarkup:
    """Period picker for autopay. `current_period=None` means "use default"."""
    texts = get_texts(language)
    keyboard = []

    default_label = texts.t('AUTOPAY_PERIOD_DEFAULT_BUTTON', '⚙️ По умолчанию (самый дешёвый)')
    if current_period is None:
        default_label = f'✅ {default_label}'
    keyboard.append([InlineKeyboardButton(text=default_label, callback_data='autopay_period_default')])

    for days in sorted(available_periods):
        label = f'{days} {_get_days_word(days)}'
        if current_period == days:
            label = f'✅ {label}'
        keyboard.append([InlineKeyboardButton(text=label, callback_data=f'autopay_period_{days}')])

    keyboard.append([InlineKeyboardButton(text=texts.BACK, callback_data='subscription_autopay')])

    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def _get_days_word(days: int) -> str:
    if days % 10 == 1 and days % 100 != 11:
        return 'день'
    if 2 <= days % 10 <= 4 and not (12 <= days % 100 <= 14):
        return 'дня'
    return 'дней'


# Deprecated: get_extend_subscription_keyboard() was removed.
# Use get_extend_subscription_keyboard_with_prices() instead for personalized pricing.


def get_add_traffic_keyboard(
    language: str = DEFAULT_LANGUAGE,
    subscription_end_date: datetime = None,
    discount_percent: int = 0,
    sub_id: int | None = None,
    has_premium_topup: bool = False,
    ordinary_enabled: bool = True,
    back_callback: str | None = None,
) -> InlineKeyboardMarkup:
    """
    Args:
        ordinary_enabled: Показывать ли обычные пакеты трафика вообще. `False` —
            общий трафик уже безлимитный или обычная докупка сейчас отключена;
            экран не должен предлагать пакеты, которые всё равно будут
            отклонены — это состояние отдельно от премиум-докупки
            (`has_premium_topup`), которая от него не зависит.
        back_callback: Куда ведёт «Назад». По умолчанию — меню подписки
            (в мульти-тарифе — карточка подписки).
    """
    from app.config import settings

    texts = get_texts(language)
    language_code = (language or DEFAULT_LANGUAGE).split('-')[0].lower()
    use_russian_fallback = language_code in {'ru', 'fa'}
    back_cb = back_callback or (
        f'sm:{sub_id}' if sub_id and settings.is_multi_tariff_enabled() else 'menu_subscription'
    )

    premium_button = (
        [
            InlineKeyboardButton(
                text='Белые списки',
                callback_data='premium_traffic_topup',
                icon_custom_emoji_id='5335020345717973061',
            )
        ]
        if has_premium_topup
        else None
    )

    # Считаем по дням (как в кабинете и подтверждении)
    if subscription_end_date:
        now = datetime.now(UTC)
        days_left = max(1, math.ceil((subscription_end_date - now).total_seconds() / 86400))
        price_multiplier = days_left / 30
        period_text = f' (за {days_left} дн.)' if days_left > 1 else ' (за 1 день)'
    else:
        price_multiplier = 1
        period_text = ''

    packages = settings.get_traffic_topup_packages() if ordinary_enabled else []
    enabled_packages = [pkg for pkg in packages if pkg['enabled'] and pkg['price'] > 0]

    if not enabled_packages:
        # Пакетов нет — раздел просто не предлагаем; мёртвая кнопка
        # «Нет доступных пакетов» вела только в алерт и больше не нужна.
        buttons = [premium_button] if premium_button else []
        buttons.append([InlineKeyboardButton(text=texts.BACK, callback_data=back_cb)])
        return InlineKeyboardMarkup(inline_keyboard=buttons)

    buttons = []

    for package in enabled_packages:
        gb = package['gb']
        price_per_month = package['price']
        discounted_per_month, discount_per_month = apply_percentage_discount(
            price_per_month,
            discount_percent,
        )
        total_price = int(discounted_per_month * price_multiplier)
        total_price = max(100, total_price) if total_price > 0 else 0
        total_discount = int(discount_per_month * price_multiplier)

        if gb == 0:
            if use_russian_fallback:
                text = f'Безлимитный трафик - {total_price // 100} ₽{period_text}'
            else:
                text = f'Unlimited traffic - {total_price // 100} ₽{period_text}'
        elif use_russian_fallback:
            text = f'+{gb} ГБ трафика - {total_price // 100} ₽{period_text}'
        else:
            text = f'+{gb} GB traffic - {total_price // 100} ₽{period_text}'

        if discount_percent > 0 and total_discount > 0:
            if use_russian_fallback:
                text += f' (скидка {discount_percent}%: -{total_discount // 100}₽)'
            else:
                text += f' (discount {discount_percent}%: -{total_discount // 100}₽)'

        buttons.append(
            [
                InlineKeyboardButton(
                    text=text,
                    callback_data=f'add_traffic_{gb}',
                    style='primary',
                    icon_custom_emoji_id='5334552404736104314',
                )
            ]
        )

    pad_button_labels(buttons, ('add_traffic_',))

    if premium_button:
        buttons.append(premium_button)

    buttons.append([InlineKeyboardButton(text=texts.BACK, callback_data=back_cb)])

    return InlineKeyboardMarkup(inline_keyboard=buttons)


def get_add_traffic_keyboard_from_tariff(
    language: str,
    packages: dict,  # {gb: price_kopeks}
    subscription_end_date: datetime = None,
    discount_percent: int = 0,
    sub_id: int | None = None,
    has_premium_topup: bool = False,
    back_callback: str | None = None,
) -> InlineKeyboardMarkup:
    """
    Клавиатура для докупки трафика из настроек тарифа.

    Args:
        language: Язык интерфейса
        packages: Словарь {ГБ: цена_в_копейках} из тарифа
        subscription_end_date: Дата окончания подписки для расчета цены
        discount_percent: Процент скидки
        sub_id: ID подписки для формирования обратной ссылки в multi-tariff режиме
        has_premium_topup: показывать ли кнопку докупки премиум-трафика (посквадных лимитов)
        back_callback: Куда ведёт «Назад» (по умолчанию — меню подписки)
    """
    texts = get_texts(language)
    language_code = (language or DEFAULT_LANGUAGE).split('-')[0].lower()
    use_russian_fallback = language_code in {'ru', 'fa'}
    back_cb = back_callback or (
        f'sm:{sub_id}' if sub_id and settings.is_multi_tariff_enabled() else 'menu_subscription'
    )

    premium_button = (
        [
            InlineKeyboardButton(
                text='Белые списки',
                callback_data='premium_traffic_topup',
                icon_custom_emoji_id='5335020345717973061',
            )
        ]
        if has_premium_topup
        else None
    )

    if not packages:
        # Пакетов нет — раздел просто не предлагаем; мёртвая кнопка
        # «Нет доступных пакетов» вела только в алерт и больше не нужна.
        buttons = [premium_button] if premium_button else []
        buttons.append([InlineKeyboardButton(text=texts.BACK, callback_data=back_cb)])
        return InlineKeyboardMarkup(inline_keyboard=buttons)

    buttons = []

    # Сортируем пакеты по размеру, исключаем пакеты с нулевой ценой
    sorted_packages = sorted(((gb, p) for gb, p in packages.items() if p > 0), key=lambda x: x[0])

    # Пакеты трафика на тарифах покупаются на 1 месяц (30 дней),
    # цена в тарифе уже месячная — не умножаем на оставшиеся месяцы подписки
    for gb, price_per_month in sorted_packages:
        discounted_price, discount_value = apply_percentage_discount(
            price_per_month,
            discount_percent,
        )

        period_text = ' /мес' if use_russian_fallback else ' /mo'

        if use_russian_fallback:
            text = f'+{gb} ГБ трафика - {discounted_price // 100} ₽{period_text}'
        else:
            text = f'+{gb} GB traffic - {discounted_price // 100} ₽{period_text}'

        if discount_percent > 0 and discount_value > 0:
            if use_russian_fallback:
                text += f' (скидка {discount_percent}%: -{discount_value // 100}₽)'
            else:
                text += f' (discount {discount_percent}%: -{discount_value // 100}₽)'

        buttons.append(
            [
                InlineKeyboardButton(
                    text=text,
                    callback_data=f'add_traffic_{gb}',
                    style='primary',
                    icon_custom_emoji_id='5334552404736104314',
                )
            ]
        )

    # Без этого блока кнопка докупки премиум-трафика пропадала бы всякий раз,
    # когда в тарифе настроены обычные пакеты трафика — то есть в основном
    # рабочем случае режима тарифов, а не только в пустом списке пакетов выше.
    pad_button_labels(buttons, ('add_traffic_',))

    if premium_button:
        buttons.append(premium_button)

    buttons.append([InlineKeyboardButton(text=texts.BACK, callback_data=back_cb)])

    return InlineKeyboardMarkup(inline_keyboard=buttons)


def get_premium_traffic_squads_keyboard(
    language: str,
    rows: list[dict],
    *,
    back_callback: str,
    show_ordinary: bool = False,
) -> InlineKeyboardMarkup:
    """Клавиатура выбора сервера для докупки премиум-трафика (посквадных лимитов).

    ``rows`` — результат `_get_purchasable_premium_squads`, уже отфильтрованный
    от закрытых администратором сквадов и от выключенного рубильника: здесь
    только отображение, без повторных проверок.
    """
    texts = get_texts(language)

    buttons = [
        [InlineKeyboardButton(text=f'💠 {row["name"]}', callback_data=f'premium_traffic_squad_{idx}')]
        for idx, row in enumerate(rows)
    ]
    if show_ordinary:
        buttons.append(
            [
                InlineKeyboardButton(
                    text=texts.t('ORDINARY_TRAFFIC_BUTTON', '📊 Обычный трафик'), callback_data='ordinary_traffic'
                )
            ]
        )
    buttons.append([InlineKeyboardButton(text=texts.BACK, callback_data=back_callback)])

    return InlineKeyboardMarkup(inline_keyboard=buttons)


def get_premium_traffic_packages_keyboard(
    language: str,
    idx: int,
    packages: list[tuple[int, int]],
    discount_percent: int = 0,
    *,
    back_callback: str,
    show_ordinary: bool = False,
) -> InlineKeyboardMarkup:
    """Клавиатура выбора объёма докупки премиум-трафика для одного сервера.

    ``packages`` — `PremiumSquadConfig.available_packages()`: список
    `(ГБ, цена в копейках)`, уже отсортированный и без нулевых/выключенных
    записей. ``idx`` — позиция сервера в списке, который построил вызывающий
    (`_get_purchasable_premium_squads`) — тот же список перечитывается перед
    списанием, поэтому индекс должен указывать туда же.
    """
    texts = get_texts(language)
    language_code = (language or DEFAULT_LANGUAGE).split('-')[0].lower()
    use_russian_fallback = language_code in {'ru', 'fa'}

    buttons = []
    for gb, price_kopeks in packages:
        discounted_price, discount_value = apply_percentage_discount(price_kopeks, discount_percent)

        if use_russian_fallback:
            text = f'+{gb} ГБ - {discounted_price // 100} ₽'
        else:
            text = f'+{gb} GB - {discounted_price // 100} ₽'

        if discount_percent > 0 and discount_value > 0:
            if use_russian_fallback:
                text += f' (скидка {discount_percent}%: -{discount_value // 100}₽)'
            else:
                text += f' (discount {discount_percent}%: -{discount_value // 100}₽)'

        buttons.append(
            [
                InlineKeyboardButton(
                    text=text,
                    callback_data=f'premium_traffic_buy_{idx}_{gb}',
                    style='primary',
                    icon_custom_emoji_id='5334552404736104314',
                )
            ]
        )

    pad_button_labels(buttons, ('premium_traffic_buy_',))

    if show_ordinary:
        buttons.append(
            [
                InlineKeyboardButton(
                    text=texts.t('ORDINARY_TRAFFIC_BUTTON', '📊 Обычный трафик'), callback_data='ordinary_traffic'
                )
            ]
        )
    buttons.append([InlineKeyboardButton(text=texts.BACK, callback_data=back_callback)])

    return InlineKeyboardMarkup(inline_keyboard=buttons)


def _format_device_price(price_rub: int | None) -> str:
    """Цена доплаты для подписи кнопки: «+44 433 ₽», бесплатно — «0 ₽»."""
    if price_rub is None:
        return '0\u00a0₽'
    return f'+{format_number(price_rub)}\u00a0₽'


def get_change_devices_keyboard(
    current_devices: int,
    language: str = DEFAULT_LANGUAGE,
    subscription_end_date: datetime = None,
    discount_percent: int = 0,
    tariff=None,  # Тариф для цены за устройство
    back_callback: str = 'subscription_settings',
) -> InlineKeyboardMarkup:
    from app.config import settings

    texts = get_texts(language)

    # Считаем по дням (как в кабинете и подтверждении)
    if subscription_end_date:
        now = datetime.now(UTC)
        days_left = max(1, math.ceil((subscription_end_date - now).total_seconds() / 86400))
        price_multiplier = days_left / 30
    else:
        price_multiplier = 1

    # Используем цену из тарифа если есть, иначе глобальную настройку
    tariff_device_price = getattr(tariff, 'device_price_kopeks', None) if tariff else None
    if tariff and tariff_device_price:
        device_price_per_month = tariff_device_price
        # Устройства в пределах тарифного лимита — бесплатные
        default_device_limit = tariff.device_limit if tariff else 0
    else:
        device_price_per_month = settings.PRICE_PER_DEVICE
        default_device_limit = settings.DEFAULT_DEVICE_LIMIT

    buttons = []

    # Потолок — не выше 10 устройств, даже если тариф или MAX_DEVICES_LIMIT
    # разрешают больше.
    #
    # По умолчанию ниже включённого в тариф опускать нельзя — кнопки с меньшими
    # значениями просто не показываем (ALLOW_DEVICES_BELOW_TARIFF_LIMIT=True
    # возвращает прежний минимум 1).
    from app.utils.subscription_utils import resolve_max_device_limit, resolve_min_device_limit

    max_devices = resolve_max_device_limit(tariff)
    min_devices = resolve_min_device_limit(tariff)

    # До 10 вариантов вокруг текущего значения (по 5 в каждую сторону).
    # У нижней/верхней границы окно сдвигается, чтобы кнопок осталось столько же.
    visible_options = 10
    half = visible_options // 2

    start_range = max(
        min_devices,
        min(current_devices - half, max_devices - visible_options),
    )
    end_range = min(
        max_devices + 1,
        max(current_devices + half + 1, min_devices + visible_options + 1),
    )

    # Номер добиваем figure space до ширины двух цифр; цену не сдвигаем
    # отдельным полем — иначе между «3 ·» и «0₽» появляется огромный зазор.
    # Хвостовой padding и ZWJ добавляет pad_button_labels.
    nbsp = '\u00a0'
    figure_space = '\u2007'
    entries = []  # (devices_count, price_rub | None, is_free)
    for devices_count in range(start_range, end_range):
        # Кнопки текущего значения нет: она ведёт на тот же экран и ничего
        # не меняет. Текущее значение видно в тексте сообщения.
        if devices_count == current_devices:
            continue

        if devices_count > current_devices:
            current_chargeable = max(0, current_devices - default_device_limit)
            new_chargeable = max(0, devices_count - default_device_limit)
            chargeable_devices = new_chargeable - current_chargeable

            if chargeable_devices > 0:
                price_per_month = chargeable_devices * device_price_per_month
                discounted_per_month, _ = apply_percentage_discount(
                    price_per_month,
                    discount_percent,
                )
                total_price = int(discounted_per_month * price_multiplier)
                total_price = max(100, total_price)  # Минимум 1 рубль
                entries.append((devices_count, total_price // 100, False))
            else:
                entries.append((devices_count, None, True))
        else:
            # Про «без возврата» сказано в blockquote текста, дублировать
            # в каждой кнопке нечего.
            entries.append((devices_count, None, False))

    max_number_width = max(len(str(count)) for count, _, _ in entries)
    price_texts = [_format_device_price(price_rub) for _, price_rub, _ in entries]
    max_price_width = max(len(text) for text in price_texts)

    labels = []
    for (devices_count, _, _), price_text in zip(entries, price_texts, strict=True):
        number = str(devices_count).rjust(max_number_width, figure_space)
        # Цену прижимаем к правому краю: столбец сумм читается ровно даже
        # при разной длине чисел.
        price = price_text.rjust(max_price_width, figure_space)
        # Срок одинаков для всех вариантов — не дублируем его в каждой кнопке.
        # Иначе «за N дн.» уезжает вслед за длиной цены.
        labels.append(f'{number}{nbsp}·{nbsp}{price}')

    for (devices_count, _, _), label in zip(entries, labels, strict=True):
        buttons.append(
            [
                InlineKeyboardButton(
                    text=label,
                    callback_data=f'change_devices_{devices_count}',
                )
            ]
        )

    pad_button_labels(buttons, ('change_devices_',))
    buttons.append([InlineKeyboardButton(text=texts.BACK, callback_data=back_callback)])

    return InlineKeyboardMarkup(inline_keyboard=buttons)


def get_confirm_change_devices_keyboard(
    new_devices_count: int,
    price: int,
    language: str = DEFAULT_LANGUAGE,
    back_callback: str = 'subscription_settings',
) -> InlineKeyboardMarkup:
    texts = get_texts(language)

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=texts.t('CONFIRM_CHANGE_BUTTON', 'Подтвердить'),
                    callback_data=f'confirm_change_devices_{new_devices_count}_{price}',
                    style='primary',
                    icon_custom_emoji_id='5334552404736104314',
                )
            ],
            [InlineKeyboardButton(text=texts.CANCEL, callback_data=back_callback)],
        ]
    )


def get_confirm_traffic_purchase_keyboard(
    language: str = DEFAULT_LANGUAGE,
    *,
    confirm_callback: str,
    back_callback: str,
) -> InlineKeyboardMarkup:
    """Подтверждение покупки трафика — как у изменения лимита устройств."""
    texts = get_texts(language)

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=texts.t('CONFIRM_PURCHASE_BUTTON', 'Подтвердить'),
                    callback_data=confirm_callback,
                    style='primary',
                    icon_custom_emoji_id='5334552404736104314',
                )
            ],
            [InlineKeyboardButton(text=texts.CANCEL, callback_data=back_callback)],
        ]
    )


def get_reset_traffic_confirm_keyboard(
    price_kopeks: int,
    language: str = DEFAULT_LANGUAGE,
    has_enough_balance: bool = True,
    missing_kopeks: int = 0,
) -> InlineKeyboardMarkup:
    from app.config import settings

    if settings.is_traffic_topup_blocked():
        return get_back_keyboard(language)

    texts = get_texts(language)
    buttons = []

    if has_enough_balance:
        # Достаточно средств - показываем кнопку сброса
        buttons.append(
            [
                InlineKeyboardButton(
                    text=f'✅ Сбросить за {settings.format_price(price_kopeks)}', callback_data='confirm_reset_traffic'
                )
            ]
        )
    else:
        # Не хватает средств - показываем кнопку пополнения
        buttons.append(
            [
                InlineKeyboardButton(
                    text=texts.t('TOPUP_BALANCE_BUTTON', '💳 Пополнить баланс'),
                    callback_data='balance_topup',
                )
            ]
        )

    buttons.append(
        [
            InlineKeyboardButton(
                text=texts.BACK,
                callback_data='subscription_settings',
            )
        ]
    )

    return InlineKeyboardMarkup(inline_keyboard=buttons)


def get_manage_countries_keyboard(
    countries: list[dict],
    selected: list[str],
    current_subscription_countries: list[str],
    language: str = DEFAULT_LANGUAGE,
    subscription_end_date: datetime = None,
    discount_percent: int = 0,
    sub_id: int | None = None,
) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    back_cb = f'sm:{sub_id}' if sub_id and settings.is_multi_tariff_enabled() else 'menu_subscription'

    # Считаем по дням (как в кабинете и подтверждении)
    if subscription_end_date:
        now = datetime.now(UTC)
        days_left = max(1, math.ceil((subscription_end_date - now).total_seconds() / 86400))
        price_multiplier = days_left / 30
        logger.info(
            '🔍 Расчет для управления странами: осталось дней до',
            days_left=days_left,
            subscription_end_date=subscription_end_date,
        )
    else:
        price_multiplier = 1
        days_left = 30

    buttons = []
    total_cost = 0

    for country in countries:
        if not country.get('is_available', True):
            continue

        uuid = country['uuid']
        name = country['name']
        price_per_month = country['price_kopeks']

        discounted_per_month, discount_per_month = apply_percentage_discount(
            price_per_month,
            discount_percent,
        )

        if uuid in current_subscription_countries:
            if uuid in selected:
                icon = '✅'
            else:
                icon = '➖'
        elif uuid in selected:
            icon = '➕'
            total_cost += int(discounted_per_month * price_multiplier)
        else:
            icon = '⚪'

        if uuid not in current_subscription_countries and uuid in selected:
            total_price = int(discounted_per_month * price_multiplier)
            total_price = max(100, total_price) if total_price > 0 else 0
            if days_left > 30:
                price_text = f' ({discounted_per_month // 100}₽/мес × {days_left} дн. = {total_price // 100}₽)'
                logger.info(
                    '🔍 Стоимость сервера',
                    name=name,
                    discounted_per_month=discounted_per_month / 100,
                    days_left=days_left,
                    total_price=total_price / 100,
                    discount_per_month=int(discount_per_month * price_multiplier) / 100,
                )
            else:
                price_text = f' ({total_price // 100}₽)'
            total_discount_for_server = int(discount_per_month * price_multiplier)
            if discount_percent > 0 and total_discount_for_server > 0:
                price_text += f' (скидка {discount_percent}%: -{total_discount_for_server // 100}₽)'
            display_name = f'{icon} {name}{price_text}'
        else:
            display_name = f'{icon} {name}'

        buttons.append([InlineKeyboardButton(text=display_name, callback_data=f'country_manage_{uuid}')])

    if total_cost > 0:
        apply_text = f'✅ Применить изменения ({total_cost // 100} ₽)'
        logger.info('🔍 Общая стоимость новых серверов: ₽', total_cost=total_cost / 100)
    else:
        apply_text = '✅ Применить изменения'

    buttons.append([InlineKeyboardButton(text=apply_text, callback_data='countries_apply')])

    buttons.append([InlineKeyboardButton(text=texts.BACK, callback_data=back_cb)])

    return InlineKeyboardMarkup(inline_keyboard=buttons)


ADBLOCK_BUTTON_OFF_ICON = '5334829606220354437'
ADBLOCK_BUTTON_ON_ICON = '5335020345717973061'
ADBLOCK_ACTION_ICON = '5332588449335628124'


def get_subscription_adblock_button(language: str, subscription) -> InlineKeyboardButton | None:
    if not subscription or not settings.is_adblock_dns_enabled() or not settings.is_subscription_proxy_enabled():
        return None
    return get_adblock_button(
        language,
        getattr(subscription, 'id', None),
        bool(getattr(subscription, 'adblock_dns_enabled', False)),
        style=None,
    )


def get_adblock_button(
    language: str = DEFAULT_LANGUAGE,
    sub_id: int | None = None,
    enabled: bool = False,
    *,
    style: str | None = 'primary',
) -> InlineKeyboardButton:
    texts = get_texts(language)
    callback_data = f'sub_adblock:{sub_id}' if sub_id and settings.is_multi_tariff_enabled() else 'sub_adblock'
    if enabled:
        return InlineKeyboardButton(
            text=texts.t('SUBSCRIPTION_ADBLOCK_BUTTON_ON', 'Реклама отключена'),
            callback_data=callback_data,
            style=style,
            icon_custom_emoji_id=ADBLOCK_BUTTON_ON_ICON,
        )
    return InlineKeyboardButton(
        text=texts.t('SUBSCRIPTION_ADBLOCK_BUTTON_OFF', 'Отключить рекламу'),
        callback_data=callback_data,
        style=style,
        icon_custom_emoji_id=ADBLOCK_BUTTON_OFF_ICON,
    )


def get_device_selection_keyboard(
    language: str = DEFAULT_LANGUAGE,
    platforms: list[dict] | None = None,
    sub_id: int | None = None,
    adblock_visible: bool = False,
    adblock_enabled: bool = False,
) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    back_cb = f'sm:{sub_id}' if sub_id and settings.is_multi_tariff_enabled() else 'menu_subscription'

    keyboard: list[list[InlineKeyboardButton]] = []

    if platforms:
        row: list[InlineKeyboardButton] = []
        for p in platforms:
            display_name = p.get('displayName', p['key'])
            if isinstance(display_name, dict):
                display_name = get_localized_value(display_name, language)
            emoji = p.get('icon_emoji', '📱')
            device_type = p.get('device_type', p['key'])
            btn = InlineKeyboardButton(
                text=f'{emoji} {display_name}',
                callback_data=f'device_guide_{device_type}',
            )
            row.append(btn)
            if len(row) == 2:
                keyboard.append(row)
                row = []
        if row:
            keyboard.append(row)

    if settings.CONNECT_BUTTON_MODE == 'guide':
        _osl_cb = (
            f'open_subscription_link:{sub_id}'
            if sub_id and settings.is_multi_tariff_enabled()
            else 'open_subscription_link'
        )
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('SHOW_SUBSCRIPTION_LINK', '📋 Показать ссылку подписки'),
                    callback_data=_osl_cb,
                )
            ]
        )

    if adblock_visible:
        keyboard.append([get_adblock_button(language, sub_id, adblock_enabled)])

    keyboard.append([InlineKeyboardButton(text=texts.BACK, callback_data=back_cb)])

    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_connection_guide_keyboard(
    subscription_url: str,
    app: dict,
    device_type: str,
    language: str = DEFAULT_LANGUAGE,
    has_other_apps: bool = False,
    sub_id: int | None = None,
) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    back_cb = f'sm:{sub_id}' if sub_id and settings.is_multi_tariff_enabled() else 'back_to_menu'

    keyboard: list[list[InlineKeyboardButton]] = []

    for block in app.get('blocks', []):
        if not isinstance(block, dict):
            continue
        for btn in block.get('buttons', []):
            if not isinstance(btn, dict):
                continue
            btn_type = btn.get('type', '')
            # Support both 'external' and 'externalLink' for backward compatibility
            if btn_type == 'external':
                btn_type = 'externalLink'

            btn_text = btn.get('text', {})
            if isinstance(btn_text, dict):
                btn_text = get_localized_value(btn_text, language)
            if not btn_text:
                continue

            btn_url = btn.get('url', '') or btn.get('link', '')
            resolved_url = btn.get('resolvedUrl', '')

            if btn_type == 'externalLink':
                if btn_url:
                    keyboard.append(
                        [
                            InlineKeyboardButton(
                                text=f'📥 {btn_text}',
                                url=btn_url,
                                style='primary',
                            )
                        ]
                    )
            elif btn_type == 'subscriptionLink':
                # First try to resolve the button's URL template
                url = resolved_url or resolve_button_url(btn_url, subscription_url)

                # If button has no template, try deep link
                if not btn_url or '{{SUBSCRIPTION_LINK}}' not in btn_url:
                    deep_link = create_deep_link(app.get('_raw', app), subscription_url)
                    final_url = deep_link or url or subscription_url
                else:
                    final_url = url or subscription_url

                # Telegram doesn't support custom URL schemes — wrap with redirect
                if final_url and not final_url.startswith(('http://', 'https://')):
                    template = settings.get_happ_cryptolink_redirect_template()
                    if template:
                        wrapped_url = build_redirect_link(final_url, template)
                        if wrapped_url:
                            final_url = wrapped_url
                    else:
                        final_url = subscription_url

                if final_url:
                    keyboard.append(
                        [
                            InlineKeyboardButton(
                                text=texts.t('CONNECT_BUTTON', '🔗 Подключиться'),
                                url=final_url,
                                style='success',
                            )
                        ]
                    )
                elif settings.is_happ_cryptolink_mode():
                    _osl_cb = (
                        f'open_subscription_link:{sub_id}'
                        if sub_id and settings.is_multi_tariff_enabled()
                        else 'open_subscription_link'
                    )
                    keyboard.append(
                        [
                            InlineKeyboardButton(
                                text=texts.t('CONNECT_BUTTON', '🔗 Подключиться'),
                                callback_data=_osl_cb,
                                style='success',
                            )
                        ]
                    )
                else:
                    keyboard.append(
                        [
                            InlineKeyboardButton(
                                text=texts.t('CONNECT_BUTTON', '🔗 Подключиться'),
                                url=subscription_url,
                                style='success',
                            )
                        ]
                    )
            elif btn_type == 'copyButton':
                url = resolved_url or resolve_button_url(btn_url, subscription_url)
                if url:
                    keyboard.append(
                        [
                            InlineKeyboardButton(
                                text=f'📋 {btn_text}',
                                url=url,
                            )
                        ]
                    )

    if has_other_apps:
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('OTHER_APPS_BUTTON', '📋 Другие приложения'),
                    callback_data=f'app_list_{device_type}',
                )
            ]
        )

    _sc_cb = (
        f'subscription_connect:{sub_id}' if sub_id and settings.is_multi_tariff_enabled() else 'subscription_connect'
    )
    keyboard.extend(
        [
            [
                InlineKeyboardButton(
                    text=texts.t('CHOOSE_ANOTHER_DEVICE', '📱 Выбрать другое устройство'),
                    callback_data=_sc_cb,
                )
            ],
            [InlineKeyboardButton(text=texts.t('BACK_TO_SUBSCRIPTION', '⬅️ К подписке'), callback_data=back_cb)],
        ]
    )

    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_app_selection_keyboard(device_type: str, apps: list, language: str = DEFAULT_LANGUAGE) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    keyboard = []

    for app in apps:
        app_name = app['name']
        if app.get('isFeatured', False):
            app_name = f'⭐ {app_name}'

        keyboard.append([InlineKeyboardButton(text=app_name, callback_data=f'app_{device_type}_{app["id"]}')])

    keyboard.extend(
        [
            [
                InlineKeyboardButton(
                    text=texts.t('CHOOSE_ANOTHER_DEVICE', '📱 Выбрать другое устройство'),
                    callback_data='subscription_connect',
                )
            ],
            [
                InlineKeyboardButton(
                    text=texts.t('BACK_TO_SUBSCRIPTION', '⬅️ К подписке'), callback_data='menu_subscription'
                )
            ],
        ]
    )

    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_specific_app_keyboard(
    subscription_url: str,
    app: dict,
    device_type: str,
    language: str = DEFAULT_LANGUAGE,
    sub_id: int | None = None,
) -> InlineKeyboardMarkup:
    # Reuse the connection guide keyboard logic — same buttons, just always shows "Other apps"
    return get_connection_guide_keyboard(
        subscription_url,
        app,
        device_type,
        language,
        has_other_apps=True,
        sub_id=sub_id,
    )


def _append_extend_origin_suffix(callback_data: str, entry_callback: str | None) -> str:
    if entry_callback in (MAIN_MENU_SUBSCRIPTION_EXTEND_CALLBACK, 'm'):
        return f'{callback_data}:m'
    return callback_data


def get_extend_subscription_keyboard_with_prices(
    language: str,
    prices: dict,
    back_callback: str = 'menu_subscription',
    entry_callback: str | None = None,
) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    keyboard = []

    available_periods = settings.get_available_renewal_periods()

    for days in available_periods:
        if days not in prices:
            continue

        price_info = prices[days]

        if isinstance(price_info, dict):
            final_price = price_info.get('final')
            original_price = price_info.get('original', 0)
            if final_price is None:
                final_price = price_info.get('original', 0)
        else:
            final_price = price_info
            original_price = price_info

        period_display = format_period_description(days, language)

        # Active discount: итоговая цена и эффективный процент без старой цены.
        discounted = discounted_period_button(
            period_display,
            texts.format_price(final_price),
            original_price,
            final_price,
        )
        if discounted is not None:
            button_text, button_icon = discounted
        else:
            # Create PriceInfo from already calculated prices
            # Note: original_price and final_price are calculated in the handler
            discount_percent = 0
            if original_price > final_price and original_price > 0:
                discount_percent = ((original_price - final_price) * 100) // original_price

            price_info_obj = PriceInfo(
                base_price=original_price, final_price=final_price, discount_percent=discount_percent
            )

            # Format button using unified system
            button_text = format_price_button(
                period_label=period_display,
                price_info=price_info_obj,
                format_price_func=texts.format_price,
                emphasize=False,
                add_exclamation=False,
            )
            button_icon = PERIOD_BUTTON_ICON_ID

        keyboard.append(
            [
                InlineKeyboardButton(
                    text=button_text,
                    callback_data=_append_extend_origin_suffix(f'extend_period_{days}', entry_callback),
                    icon_custom_emoji_id=button_icon,
                )
            ]
        )

    pad_button_labels(keyboard, ('extend_period_',))
    keyboard.append([InlineKeyboardButton(text=texts.BACK, callback_data=back_callback)])

    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_cryptobot_payment_keyboard(
    payment_id: str,
    local_payment_id: int,
    amount_usd: float,
    asset: str,
    bot_invoice_url: str,
    language: str = DEFAULT_LANGUAGE,
) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=texts.t('PAY_WITH_COINS_BUTTON', '🪙 Оплатить'), url=bot_invoice_url)],
            [
                InlineKeyboardButton(
                    text=texts.t('CHECK_STATUS_BUTTON', '📊 Проверить статус'),
                    callback_data=f'check_cryptobot_{local_payment_id}',
                )
            ],
            [InlineKeyboardButton(text=texts.t('MY_BALANCE_BUTTON', '💰 Мой баланс'), callback_data='menu_balance')],
        ]
    )


def get_devices_management_keyboard(
    devices: list[dict],
    pagination,
    language: str = DEFAULT_LANGUAGE,
    back_callback: str = 'subscription_settings',
    *,
    show_buy_devices: bool = False,
) -> InlineKeyboardMarkup:
    """Кнопки списка устройств: одна полная кнопка на устройство.

    Тап по устройству сбрасывает его сразу, без подтверждения. Отдельной
    кнопки переименования нет — хендлеры остались, но из UI выведены.
    Докупка устройств идёт последней строкой и показывается только когда
    она доступна подписке (``show_buy_devices``).
    """
    texts = get_texts(language)

    keyboard = []

    for i, device in enumerate(devices):
        device_info = device_display_name(device)
        if len(device_info) > 45:
            device_info = device_info[:42] + '...'

        # Тап = сброс устройства. Кнопка одна в ряду — на всю ширину.
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=device_info,
                    callback_data=f'reset_device_{i}_{pagination.page}',
                    icon_custom_emoji_id='5258466217273871977',
                )
            ]
        )

    # Выравниваем иконки по реальной ширине подписи, а не по числу символов:
    # «xiaomi» и семь figure space имеют разную ширину. ZWJ внутри helper'а
    # не даёт Telegram срезать хвостовой padding.
    pad_button_labels_by_width(keyboard, ('reset_device_',))

    if pagination.total_pages > 1:
        nav_row = []

        if pagination.has_prev:
            nav_row.append(
                InlineKeyboardButton(
                    text=texts.t('PAGINATION_PREV', '⬅️'), callback_data=f'devices_page_{pagination.prev_page}'
                )
            )

        nav_row.append(
            InlineKeyboardButton(text=f'{pagination.page}/{pagination.total_pages}', callback_data='current_page')
        )

        if pagination.has_next:
            nav_row.append(
                InlineKeyboardButton(
                    text=texts.t('PAGINATION_NEXT', '➡️'), callback_data=f'devices_page_{pagination.next_page}'
                )
            )

        keyboard.append(nav_row)

    if show_buy_devices:
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('DEVICES_LIMIT_BUTTON', 'Лимит устройств'),
                    callback_data='subscription_change_devices',
                    style='primary',
                )
            ]
        )

    keyboard.append([InlineKeyboardButton(text=texts.BACK, callback_data=back_callback)])

    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_updated_subscription_settings_keyboard(
    language: str = DEFAULT_LANGUAGE,
    show_countries_management: bool = True,
    tariff=None,  # Тариф подписки (если есть - ограничиваем настройки)
    subscription=None,  # Подписка (для проверки суточной паузы)
    is_legacy_subscription: bool = False,  # Старая подписка: без тарифа при включённых тарифах
) -> InlineKeyboardMarkup:
    from app.config import settings

    texts = get_texts(language)
    keyboard = []

    # Если подписка на тарифе - отключаем страны, модем, трафик
    has_tariff = tariff is not None
    # Классические докупки (страны, пакеты трафика, устройства по PRICE_PER_DEVICE)
    # доступны только настоящей классической подписке. У старой подписки при
    # включённых тарифах тарифа нет, но и классических цен для неё нет —
    # единственный путь: перейти на тариф.
    classic_addons_allowed = not has_tariff and not is_legacy_subscription

    # Для суточных тарифов кнопка паузы теперь в главном меню подписки

    if show_countries_management and classic_addons_allowed:
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('ADD_COUNTRIES_BUTTON', '🌐 Добавить страны'),
                    callback_data='subscription_add_countries',
                )
            ]
        )

    if settings.is_traffic_selectable() and classic_addons_allowed:
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('RESET_TRAFFIC_BUTTON', '🔄 Сбросить трафик'),
                    callback_data='subscription_reset_traffic',
                )
            ]
        )
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('SWITCH_TRAFFIC_BUTTON', '🔄 Переключить трафик'),
                    callback_data='subscription_switch_traffic',
                )
            ]
        )

    # Устройства: только для классической подписки. У тарифа управление
    # устройствами уже вынесено отдельной кнопкой на экран подписки, и дубль
    # здесь включал бы пункт «Настройки», который ведёт на экран из одной
    # кнопки «Изменить устройства».
    if not has_tariff and classic_addons_allowed and settings.is_devices_selection_enabled():
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('CHANGE_DEVICES_BUTTON', '📱 Изменить устройства'),
                    callback_data='subscription_change_devices',
                )
            ]
        )

    keyboard.append([InlineKeyboardButton(text=texts.BACK, callback_data='menu_subscription')])

    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_device_management_help_keyboard(language: str = DEFAULT_LANGUAGE) -> InlineKeyboardMarkup:
    texts = get_texts(language)

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=texts.t('DEVICE_CONNECTION_HELP', '❓ Как подключить устройство заново?'),
                    callback_data='device_connection_help',
                )
            ],
            [
                InlineKeyboardButton(
                    text=texts.t('MANAGE_DEVICES_BUTTON', '🔧 Управление устройствами'),
                    callback_data='subscription_manage_devices',
                )
            ],
            [
                InlineKeyboardButton(
                    text=texts.t('BACK_TO_SUBSCRIPTION', '⬅️ К подписке'), callback_data='menu_subscription'
                )
            ],
        ]
    )


# ==================== TICKET KEYBOARDS ====================


def get_ticket_cancel_keyboard(language: str = DEFAULT_LANGUAGE) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=texts.t('CANCEL_TICKET_CREATION', '❌ Отменить создание тикета'),
                    callback_data='cancel_ticket_creation',
                )
            ]
        ]
    )


def get_my_tickets_keyboard(
    tickets: list[dict],
    current_page: int = 1,
    total_pages: int = 1,
    language: str = DEFAULT_LANGUAGE,
    page_prefix: str = 'my_tickets_page_',
) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    keyboard = []

    for ticket in tickets:
        status_emoji = ticket.get('status_emoji', '❓')
        # Override status emoji for closed tickets in admin list
        if ticket.get('is_closed', False):
            status_emoji = '✅'
        title = ticket.get('title', 'Без названия')[:25]
        button_text = f'{status_emoji} #{ticket["id"]} {title}'

        keyboard.append([InlineKeyboardButton(text=button_text, callback_data=f'view_ticket_{ticket["id"]}')])

    # Пагинация
    if total_pages > 1:
        nav_row = []

        if current_page > 1:
            nav_row.append(
                InlineKeyboardButton(
                    text=texts.t('PAGINATION_PREV', '⬅️'), callback_data=f'{page_prefix}{current_page - 1}'
                )
            )

        nav_row.append(InlineKeyboardButton(text=f'{current_page}/{total_pages}', callback_data='current_page'))

        if current_page < total_pages:
            nav_row.append(
                InlineKeyboardButton(
                    text=texts.t('PAGINATION_NEXT', '➡️'), callback_data=f'{page_prefix}{current_page + 1}'
                )
            )

        keyboard.append(nav_row)

    keyboard.append([InlineKeyboardButton(text=texts.BACK, callback_data='menu_support')])

    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_ticket_view_keyboard(
    ticket_id: int, is_closed: bool = False, language: str = DEFAULT_LANGUAGE
) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    keyboard = []

    if not is_closed:
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('REPLY_TO_TICKET', '💬 Ответить'), callback_data=f'reply_ticket_{ticket_id}'
                )
            ]
        )

    if not is_closed:
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('CLOSE_TICKET', '🔒 Закрыть тикет'), callback_data=f'close_ticket_{ticket_id}'
                )
            ]
        )

    keyboard.append([InlineKeyboardButton(text=texts.BACK, callback_data='my_tickets')])

    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_ticket_reply_cancel_keyboard(language: str = DEFAULT_LANGUAGE) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=texts.t('CANCEL_REPLY', '❌ Отменить ответ'), callback_data='cancel_ticket_reply'
                )
            ]
        ]
    )


# ==================== ADMIN TICKET KEYBOARDS ====================


def get_admin_tickets_keyboard(
    tickets: list[dict],
    current_page: int = 1,
    total_pages: int = 1,
    language: str = DEFAULT_LANGUAGE,
    scope: str = 'all',
    *,
    back_callback: str = 'admin_submenu_support',
) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    keyboard = []

    # Разделяем открытые/закрытые
    open_rows = []
    closed_rows = []
    for ticket in tickets:
        status_emoji = ticket.get('status_emoji', '❓')
        if ticket.get('is_closed', False):
            status_emoji = '✅'
        user_name = ticket.get('user_name', 'Unknown')
        username = ticket.get('username')
        telegram_id = ticket.get('telegram_id')
        # Сформируем компактное отображение: Имя (@username | ID)
        name_parts = [user_name[:15]]
        contact_parts = []
        if username:
            contact_parts.append(f'@{username}')
        if telegram_id:
            contact_parts.append(str(telegram_id))
        if contact_parts:
            name_parts.append(f'({" | ".join(contact_parts)})')
        name_display = ' '.join(name_parts)
        title = ticket.get('title', 'Без названия')[:20]
        locked_emoji = ticket.get('locked_emoji', '')
        button_text = f'{status_emoji} #{ticket["id"]} {locked_emoji} {name_display}: {title}'.replace('  ', ' ')
        row = [InlineKeyboardButton(text=button_text, callback_data=f'admin_view_ticket_{ticket["id"]}')]
        if ticket.get('is_closed', False):
            closed_rows.append(row)
        else:
            open_rows.append(row)

    # Scope switcher
    switch_row = []
    switch_row.append(
        InlineKeyboardButton(text=texts.t('OPEN_TICKETS', '🔴 Открытые'), callback_data='admin_tickets_scope_open')
    )
    switch_row.append(
        InlineKeyboardButton(text=texts.t('CLOSED_TICKETS', '🟢 Закрытые'), callback_data='admin_tickets_scope_closed')
    )
    keyboard.append(switch_row)

    if open_rows and scope in ('all', 'open'):
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('ADMIN_CLOSE_ALL_OPEN_TICKETS', '🔒 Закрыть все открытые'),
                    callback_data='admin_tickets_close_all_open',
                )
            ]
        )
        keyboard.append(
            [InlineKeyboardButton(text=texts.t('OPEN_TICKETS_HEADER', 'Открытые тикеты'), callback_data='noop')]
        )
        keyboard.extend(open_rows)
    if closed_rows and scope in ('all', 'closed'):
        keyboard.append(
            [InlineKeyboardButton(text=texts.t('CLOSED_TICKETS_HEADER', 'Закрытые тикеты'), callback_data='noop')]
        )
        keyboard.extend(closed_rows)

    # Пагинация
    if total_pages > 1:
        nav_row = []

        if current_page > 1:
            nav_row.append(
                InlineKeyboardButton(
                    text=texts.t('PAGINATION_PREV', '⬅️'), callback_data=f'admin_tickets_page_{scope}_{current_page - 1}'
                )
            )

        nav_row.append(InlineKeyboardButton(text=f'{current_page}/{total_pages}', callback_data='current_page'))

        if current_page < total_pages:
            nav_row.append(
                InlineKeyboardButton(
                    text=texts.t('PAGINATION_NEXT', '➡️'), callback_data=f'admin_tickets_page_{scope}_{current_page + 1}'
                )
            )

        keyboard.append(nav_row)

    keyboard.append([InlineKeyboardButton(text=texts.BACK, callback_data=back_callback)])

    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_admin_ticket_view_keyboard(
    ticket_id: int, is_closed: bool = False, language: str = DEFAULT_LANGUAGE, *, is_user_blocked: bool = False
) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    keyboard = []

    if not is_closed:
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('REPLY_TO_TICKET', '💬 Ответить'), callback_data=f'admin_reply_ticket_{ticket_id}'
                )
            ]
        )

    if not is_closed:
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('CLOSE_TICKET', '🔒 Закрыть тикет'), callback_data=f'admin_close_ticket_{ticket_id}'
                )
            ]
        )

    # Блок-контролы: когда не заблокирован — показать два варианта, когда заблокирован — только "Разблокировать"
    if is_user_blocked:
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('UNBLOCK', '✅ Разблокировать'), callback_data=f'admin_unblock_user_ticket_{ticket_id}'
                )
            ]
        )
    else:
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('BLOCK_FOREVER', '🚫 Заблокировать'),
                    callback_data=f'admin_block_user_perm_ticket_{ticket_id}',
                ),
                InlineKeyboardButton(
                    text=texts.t('BLOCK_BY_TIME', '⏳ Блок по времени'),
                    callback_data=f'admin_block_user_ticket_{ticket_id}',
                ),
            ]
        )

    keyboard.append([InlineKeyboardButton(text=texts.BACK, callback_data='admin_tickets')])

    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def _coerce_tg_user_id(telegram_id: str | int | None) -> int | None:
    """Приводит telegram_id к положительному int или возвращает None.

    URL `tg://user?id=` принимает только числовой ID, поэтому строки вроде
    email или нечисловые значения отбрасываются.
    """
    try:
        numeric_id = int(telegram_id)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return numeric_id if numeric_id > 0 else None


def get_ticket_notification_keyboard(
    ticket_id: int,
    *,
    user_id: int | None = None,
    telegram_id: str | int | None = None,
    username: str | None = None,
    is_closed: bool = False,
    is_user_blocked: bool = False,
    is_admin: bool = False,
    fsm_enabled: bool = True,
    cabinet_button: InlineKeyboardButton | None = None,
    language: str = DEFAULT_LANGUAGE,
) -> InlineKeyboardMarkup:
    """Клавиатура для уведомления о тикете (личный или групповой админ-чат).

    Отображает кнопки действий без «⬅️ Назад» — она не имеет смысла вне
    контекста админки. Набор кнопок зависит от роли получателя:
    - is_admin=True  → полный набор (включая «👤 К пользователю»);
    - is_admin=False → набор без «👤 К пользователю» (@admin_required).

    Args:
        ticket_id: ID тикета.
        user_id: DB-id пользователя (для callback «К пользователю»).
        telegram_id: Telegram-id автора тикета (для URL-кнопки «Профиль»).
        username: username автора тикета без @ (для URL-кнопки «ЛС»).
        is_closed: тикет уже закрыт — скрываем «Ответить» и «Закрыть».
        is_user_blocked: показываем «Разблокировать» вместо блок-контролов.
        is_admin: получатель — полный админ (не модератор).
        fsm_enabled: показывать ли кнопки, запускающие ввод текста через FSM
            («Ответить», «Блок по времени»). В групповом/супергруппа-чате бот
            из-за privacy mode не видит обычный текст ответа, поэтому туда
            передаём ``False`` — остаются только надёжные callback/URL-кнопки.
        cabinet_button: готовая кнопка «открыть тикет в кабинете» (web_app в личке
            или t.me Mini App диплинк в группе). Размещается самым верхом. ``None`` —
            не cabinet-режим / кабинет не настроен.
        language: язык локализации.
    """
    texts = get_texts(language)
    keyboard: list[list[InlineKeyboardButton]] = []

    # Кнопка кабинета — самым верхом, чтобы была заметна (если передана).
    if cabinet_button is not None:
        keyboard.append([cabinet_button])

    # URL-кнопки: не требуют прав, опциональны по наличию данных
    url_row: list[InlineKeyboardButton] = []
    if username:
        safe_username = username.lstrip('@')
        url_row.append(InlineKeyboardButton(text='✉ ЛС', url=f'tg://resolve?domain={safe_username}'))
    if (tg_id := _coerce_tg_user_id(telegram_id)) is not None:
        url_row.append(InlineKeyboardButton(text='👤 Профиль', url=f'tg://user?id={tg_id}'))
    if url_row:
        keyboard.append(url_row)

    # «К пользователю» — только для полного админа (@admin_required)
    if is_admin and user_id:
        keyboard.append(
            [
                InlineKeyboardButton(
                    text='👤 К пользователю',
                    callback_data=f'admin_user_manage_{user_id}_from_ticket_{ticket_id}',
                )
            ]
        )

    # «Ответить» запускает FSM (ввод текста) — в группе/канале ненадёжно
    # (privacy mode бота не пропускает обычный текст), поэтому только при fsm_enabled.
    if not is_closed and fsm_enabled:
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('REPLY_TO_TICKET', '💬 Ответить'),
                    callback_data=f'admin_reply_ticket_{ticket_id}',
                )
            ]
        )
    # «Закрыть» — обычный callback, работает везде, включая группу.
    if not is_closed:
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('CLOSE_TICKET', '🔒 Закрыть тикет'),
                    callback_data=f'admin_close_ticket_{ticket_id}',
                )
            ]
        )

    # Блок-контролы
    if is_user_blocked:
        keyboard.append(
            [
                InlineKeyboardButton(
                    text=texts.t('UNBLOCK', '✅ Разблокировать'),
                    callback_data=f'admin_unblock_user_ticket_{ticket_id}',
                )
            ]
        )
    else:
        # «Заблокировать навсегда» — обычный callback (работает в группе);
        # «Блок по времени» запускает FSM → только при fsm_enabled.
        block_row = [
            InlineKeyboardButton(
                text=texts.t('BLOCK_FOREVER', '🚫 Заблокировать'),
                callback_data=f'admin_block_user_perm_ticket_{ticket_id}',
            )
        ]
        if fsm_enabled:
            block_row.append(
                InlineKeyboardButton(
                    text=texts.t('BLOCK_BY_TIME', '⏳ Блок по времени'),
                    callback_data=f'admin_block_user_ticket_{ticket_id}',
                )
            )
        keyboard.append(block_row)

    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_admin_ticket_reply_cancel_keyboard(language: str = DEFAULT_LANGUAGE) -> InlineKeyboardMarkup:
    texts = get_texts(language)
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=texts.t('CANCEL_REPLY', '❌ Отменить ответ'), callback_data='cancel_admin_ticket_reply'
                )
            ]
        ]
    )


# Late-bound imports — placed at the bottom to break the
# `keyboards.inline` ↔ `handlers.subscription.__init__` ↔ `autopay.py`
# circular import chain. `autopay.py` imports `_get_payment_method_display_name`
# (and other helpers) from inline.py at its module top level; by deferring
# this import until inline.py finishes loading, those symbols are guaranteed
# to exist when subscription/__init__.py loads autopay.
# Function bodies above reference these names; Python resolves module-level
# globals at call time, not definition time, so the late binding works.
from app.handlers.subscription.common import (
    build_redirect_link,
    create_deep_link,
    get_localized_value,
    resolve_button_url,
)
