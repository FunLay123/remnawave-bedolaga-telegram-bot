"""Условия бесплатного пробного периода в Telegram."""

from aiogram.types import InlineKeyboardButton

from app.config import settings
from app.database.crud.server_squad import get_effective_tariff_squad_uuids
from app.services.trial_activation_service import (
    get_bot_trial_tariff,
    is_trial_available_for_user,
    resolve_bot_trial_days,
)
from app.utils.formatters import format_days_declension
from app.utils.premium_traffic import get_premium_squads_for_tariff


def show_trial_welcome(user) -> bool:
    return (
        not getattr(user, 'subscription', None)
        and not getattr(user, 'has_had_paid_subscription', False)
        and not settings.is_trial_paid_activation_enabled()
        and not settings.is_multi_tariff_enabled()
        and not settings.is_cabinet_mode()
        and not settings.MENU_LAYOUT_ENABLED
        and is_trial_available_for_user(user)
    )


def trial_button(days: int, callback_data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(
        text=f'Попробовать бесплатно — {format_days_declension(days)}',
        callback_data=callback_data,
        icon_custom_emoji_id='5084923566848213749',
        style='primary',
    )


async def trial_welcome_text(db, user) -> str:
    tariff = await get_bot_trial_tariff(db)
    base = getattr(tariff, 'trial_duration_days', None) or settings.TRIAL_DURATION_DAYS
    days = await resolve_bot_trial_days(db, user, base)
    traffic = tariff.traffic_limit_gb if tariff else settings.TRIAL_TRAFFIC_LIMIT_GB
    devices = tariff.device_limit if tariff else settings.TRIAL_DEVICE_LIMIT
    if not tariff and not settings.is_devices_selection_enabled():
        devices = settings.get_disabled_mode_device_limit() or devices
    total = f'{traffic:g} ГБ' if traffic else 'Безлимит'
    lines = [f'<tg-emoji emoji-id="5116444615301399317">⚪</tg-emoji> Трафик: {total}']
    limits = get_premium_squads_for_tariff(tariff)
    if limits:
        squads = await get_effective_tariff_squad_uuids(db, tariff.allowed_squads)
        for uuid in squads:
            if uuid in limits:
                part = f'{limits[uuid].limit_gb} ГБ' + (f' из {total}' if traffic else '')
                lines.append(f'<tg-emoji emoji-id="5449444442056441600">⚪</tg-emoji> Белые списки: {part}')
    lines.append(f'<tg-emoji emoji-id="5237868881267153432">📱</tg-emoji> Устройств: {devices or "Безлимит"}')
    return (
        '<tg-emoji emoji-id="5206508932742269444">☂️</tg-emoji> <b>Добро пожаловать в Asteria!</b>\n\n'
        f'Вам доступен бесплатный пробный период на <b>{format_days_declension(days)}</b>.\n\n'
        + '\n'.join(lines)
        + '\n\nБез привязки карты и автоматических списаний.'
    )
