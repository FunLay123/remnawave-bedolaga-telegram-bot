import html
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from aiogram import Dispatcher, F, types
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import InaccessibleMessage, InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.crud.subscription import (
    apply_trial_conversion_defaults,
    create_paid_subscription,
    create_pending_trial_subscription,
    create_trial_subscription,
    get_trial_carry_over_delta,
)
from app.database.crud.transaction import create_transaction
from app.database.crud.user import subtract_user_balance
from app.database.models import PaymentMethod, Subscription, SubscriptionStatus, TransactionType, User
from app.keyboards.inline import (
    get_back_keyboard,
    get_countries_keyboard,
    get_devices_keyboard,
    get_extend_subscription_keyboard_with_prices,
    get_happ_download_button_row,
    get_insufficient_balance_keyboard,
    get_insufficient_balance_keyboard_with_cart,
    get_payment_methods_keyboard,
    get_payment_methods_keyboard_with_cart,
    get_subscription_confirm_keyboard,
    get_subscription_confirm_keyboard_with_cart,
    get_subscription_keyboard,
    get_subscription_period_keyboard,
    get_traffic_packages_keyboard,
    get_trial_keyboard,
    get_updated_subscription_settings_keyboard,
)
from app.localization.texts import Texts, get_texts
from app.services.admin_notification_service import AdminNotificationService
from app.services.pricing_engine import pricing_engine
from app.services.remnawave_service import RemnaWaveConfigurationError
from app.services.subscription_auto_purchase_service import ADDON_CART_MODES
from app.services.subscription_checkout_service import (
    clear_subscription_checkout_draft,
    get_subscription_checkout_draft,
    save_subscription_checkout_draft,
    should_offer_checkout_resume,
)
from app.services.subscription_invoice import (
    begin_manual_checkout,
    bind_buttons,
    checkout_screen_binding,
    clear_checkout_state,
    finish_manual_checkout,
    release_manual_checkout,
    resolve_manual_checkout_token,
    save_checkout,
)
from app.services.subscription_service import SubscriptionService
from app.services.trial_activation_service import (
    TrialPaymentChargeFailed,
    TrialPaymentInsufficientFunds,
    charge_trial_activation_if_required,
    get_effective_trial_days,
    is_trial_available_for_user,
    resolve_bot_trial_days,
    revert_trial_activation,
    rollback_trial_subscription_activation,
)
from app.services.user_cart_service import user_cart_service
from app.utils.decorators import error_handler
from app.utils.legacy_subscription import is_legacy_subscription as _legacy_subscription
from app.utils.miniapp_buttons import (
    MAIN_MENU_SUBSCRIPTION_EXTEND_CALLBACK,
    SUBSCRIPTION_EXTEND_CALLBACK,
)
from app.utils.photo_message import edit_or_answer_photo


logger = structlog.get_logger(__name__)


class _QuietCallback:
    """Delegate to a real callback but swallow its ``answer`` calls.

    A screen that answers exactly once outside the reused handlers wraps the
    real callback in this proxy; the handlers keep their normal
    ``await callback.answer()`` and stay unchanged.
    """

    def __init__(self, callback):
        self._callback = callback

    def __getattr__(self, name):
        return getattr(self._callback, name)

    async def answer(self, *args, **kwargs):
        return None


def _same_optional_int(left: object, right: object) -> bool:
    """Compare an FSM/mutable value with the captured order identity."""
    if left is None or right is None:
        return left is None and right is None
    try:
        return int(left) == int(right)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False


def _binding_matches(stored: dict | None, expected: dict) -> bool:
    if not isinstance(stored, dict):
        return False
    return (
        stored.get('action') == expected.get('action')
        and _same_optional_int(stored.get('subscription_id'), expected.get('subscription_id'))
        and _same_optional_int(stored.get('tariff_id'), expected.get('tariff_id'))
        and _same_optional_int(stored.get('period_days'), expected.get('period_days'))
        and _same_optional_int(stored.get('message_id'), expected.get('message_id'))
    )


async def _claim_screen_checkout(callback, user_id, data, binding, *, renewal=False):
    message_id = getattr(callback.message, 'message_id', None)
    expected = {**binding, 'message_id': message_id}
    stored_token = data.get('checkout_id') if _binding_matches(data.get('checkout_binding'), expected) else None
    try:
        token = await resolve_manual_checkout_token(
            user_id,
            **binding,
            stored_token=stored_token,
            message_id=message_id,
            cart_modes={'extend'} if renewal else None,
        )
    except Exception:
        logger.exception('Не удалось проверить заказ перед списанием', user_id=user_id)
        return None, True
    return await begin_manual_checkout(user_id, token)


async def _resolve_subscription(callback, db_user, db, state=None):
    """Resolve subscription — delegates to shared resolve_subscription_from_context."""
    from .common import resolve_subscription_from_context

    return await resolve_subscription_from_context(callback, db_user, db, state)


def _serialize_markup(markup: InlineKeyboardMarkup | None) -> Any | None:
    if markup is None:
        return None

    model_dump = getattr(markup, 'model_dump', None)
    if callable(model_dump):
        try:
            return model_dump(exclude_none=True)
        except TypeError:
            return model_dump()

    to_python = getattr(markup, 'to_python', None)
    if callable(to_python):
        return to_python()

    return markup


def _message_needs_update(
    message: types.Message,
    new_text: str,
    new_markup: InlineKeyboardMarkup | None,
) -> bool:
    current_text = getattr(message, 'text', None)

    if current_text != new_text:
        return True

    current_markup = getattr(message, 'reply_markup', None)

    return _serialize_markup(current_markup) != _serialize_markup(new_markup)


from app.handlers.simple_subscription import (
    _calculate_simple_subscription_price,
    _get_simple_subscription_payment_keyboard,
)
from app.states import BalanceStates, SubscriptionStates
from app.utils.price_display import PriceInfo, format_price_text
from app.utils.pricing_utils import (
    calculate_months_from_days,
    format_period_description,
)
from app.utils.subscription_time import format_time_left
from app.utils.subscription_utils import (
    get_display_subscription_link,
    resolve_simple_subscription_device_limit,
)
from app.utils.timezone import format_local_datetime

from .adblock import handle_adblock_disable, handle_adblock_enable, handle_adblock_menu
from .autopay import (
    handle_autopay_menu,
    handle_cashera_recurring_cancel,
    handle_cashera_recurring_enable,
    handle_sbp_recurring_cancel,
    handle_sbp_recurring_enable,
    handle_sbp_recurring_menu,
    handle_subscription_cancel,
    handle_subscription_config_back,
    set_autopay_days,
    set_autopay_period,
    show_autopay_days,
    show_autopay_period,
    toggle_autopay,
)
from .common import (
    SUBSCRIPTION_CANCEL_CALLBACKS,
    _get_promo_offer_discount_percent,
    extend_back_callback,
    extend_back_callback_from_data,
    normalize_extend_entry_callback,
    preserve_extend_origin,
    resolve_extend_entry_callback,
    subscription_cancel_callback,
    update_traffic_prices,
)
from .countries import (
    _build_countries_selection_text,
    _get_available_countries,
    _get_preselected_free_countries,
    _should_show_countries_management,
    apply_countries_changes,
    countries_continue,
    handle_add_countries,
    handle_manage_country,
    select_country,
)
from .devices import (
    confirm_add_devices,
    confirm_change_devices,
    execute_change_devices,
    get_current_devices_count,
    handle_app_selection,
    handle_change_devices,
    handle_device_guide,
    handle_device_management,
    handle_devices_page,
    handle_single_device_reset,
    handle_specific_app_guide,
    show_device_connection_help,
)
from .happ import (
    handle_happ_download_back,
    handle_happ_download_close,
    handle_happ_download_platform_choice,
    handle_happ_download_request,
)
from .links import handle_connect_subscription, handle_open_subscription_link
from .pricing import _build_subscription_period_prompt, _prepare_subscription_summary
from .promo import (
    _build_promo_group_discount_text,
    _get_promo_offer_hint,
    claim_discount_offer,
    handle_promo_offer_close,
)
from .summary import present_subscription_summary
from .traffic import (
    confirm_reset_traffic,
    confirm_switch_traffic,
    execute_switch_traffic,
    handle_no_traffic_packages,
    handle_reset_traffic,
    handle_switch_traffic,
    select_traffic,
)


def is_trial_offered(db_user: User) -> bool:
    """Показывать ли кнопку «Пробный период» (раньше это решало главное меню)."""
    return is_trial_available_for_user(db_user)


# Блок «Подключённые устройства» скрыт с экрана подписки по редизайну.
# Список устройств, экран управления и хендлеры остаются в коде.
_SHOW_CONNECTED_DEVICES = False


async def show_subscription_info(
    callback: types.CallbackQuery,
    db_user: User,
    db: AsyncSession,
    state: FSMContext | None = None,
):
    if state is not None:
        await state.clear()

    # Multi-tariff: redirect to "My subscriptions" list
    if settings.is_multi_tariff_enabled():
        from app.handlers.subscription.my_subscriptions import show_my_subscriptions

        await show_my_subscriptions(callback, db_user, db)
        return

    # Проверяем, доступно ли сообщение для редактирования
    if isinstance(callback.message, InaccessibleMessage):
        await callback.answer()
        return

    await db.refresh(db_user)
    # refresh() без имён атрибутов истекает и связи: после покупки коллекция
    # subscriptions осталась бы пустой/старой, а ленивая подгрузка упала бы
    # с MissingGreenlet. Перечитываем её явно.
    await db.refresh(db_user, ['subscriptions'])

    texts = get_texts(db_user.language)
    gift_enabled = True
    # Multi-tariff: this branch is only reached in single-tariff mode (multi-tariff
    # is redirected to show_my_subscriptions above). db_user.subscription returns
    # the first active or most recent subscription, which is correct here.
    subscription = db_user.subscription

    if not subscription:
        from app.utils.trial_welcome import show_trial_welcome

        if show_trial_welcome(db_user):
            from app.handlers.menu import show_main_menu

            await show_main_menu(callback, db_user, db)
            return

        trial_offered = is_trial_offered(db_user)
        if trial_offered:
            no_subscription_body = (
                'Активной подписки пока нет. Можно активировать пробный период или сразу купить подписку.'
            )
        elif db_user.is_trial_already_used():
            no_subscription_body = (
                'Активной подписки пока нет. Пробный период уже использован — выберите период, чтобы оформить доступ.'
            )
        else:
            no_subscription_body = 'Активной подписки пока нет. Выберите период — доступ откроется сразу после оплаты.'

        await callback.message.edit_text(
            (
                '<tg-emoji emoji-id="5359415772844152891">📄</tg-emoji> '
                '<b>Подписка</b>\n\n'
                f'<blockquote>{no_subscription_body}</blockquote>'
            ),
            reply_markup=get_subscription_keyboard(
                db_user.language,
                has_subscription=False,
                gift_enabled=gift_enabled,
                show_trial=trial_offered,
            ),
            parse_mode='HTML',
        )
        await callback.answer()
        return

    from app.database.crud.subscription import check_and_update_subscription_status

    subscription = await check_and_update_subscription_status(db, subscription)

    subscription_service = SubscriptionService()

    # Один идентификатор панели на весь экран: снимок, синхронизация и
    # подсчёт устройств должны смотреть на одного и того же пользователя.
    panel_user_id = (
        getattr(subscription, 'remnawave_id', None) if settings.is_multi_tariff_enabled() else None
    ) or db_user.remnawave_id

    panel_user = None
    devices_info = None
    snapshot_loaded = False
    if panel_user_id:
        try:
            panel_user, devices_info = await subscription_service.get_panel_snapshot(panel_user_id)
            snapshot_loaded = True
        except Exception as e:
            logger.warning('Не удалось получить снимок панели для экрана подписки', error=e)

    if snapshot_loaded and panel_user is not None:
        await subscription_service.apply_panel_user_usage(db, subscription, panel_user)
    else:
        await subscription_service.sync_subscription_usage(db, subscription)

    # Проверяем и синхронизируем подписку с RemnaWave если необходимо.
    # Загруженный снимок избавляет ensure_subscription_synced от повторного GET.
    sync_success, sync_error = await subscription_service.ensure_subscription_synced(
        db, subscription, panel_user=panel_user, panel_user_loaded=snapshot_loaded
    )
    if not sync_success:
        logger.warning(
            'Не удалось синхронизировать подписку с RemnaWave', subscription_id=subscription.id, sync_error=sync_error
        )

    await db.refresh(subscription)
    await db.refresh(db_user)
    await db.refresh(db_user, ['subscriptions'])

    # Синхронизация выше могла создать/перепривязать панельный аккаунт.
    # Ключ снимка (panel_user_id) остаётся снятым до синхронизации, а для
    # устройств id считаем заново — уже по обновлённым строкам, иначе свежий
    # аккаунт, заведённый только что, остался бы без счётчика устройств.
    device_panel_id = (
        getattr(subscription, 'remnawave_id', None) if settings.is_multi_tariff_enabled() else None
    ) or db_user.remnawave_id

    current_time = datetime.now(UTC)

    if subscription.status == 'limited':
        actual_status = 'limited'
    elif subscription.status == 'disabled':
        actual_status = 'disabled'
    elif subscription.status == 'expired' or subscription.end_date <= current_time:
        actual_status = 'expired'
    elif subscription.status == 'active' and subscription.end_date > current_time:
        actual_status = 'trial_active' if subscription.is_trial else 'paid_active'
    else:
        actual_status = 'unknown'

    used_traffic = f'{subscription.traffic_used_gb:.1f}'
    if subscription.traffic_limit_gb == 0:
        traffic_used_display = texts.t(
            'SUBSCRIPTION_TRAFFIC_UNLIMITED',
            '∞ (безлимит) | Использовано: {used} ГБ',
        ).format(used=used_traffic)
    else:
        traffic_used_display = texts.t(
            'SUBSCRIPTION_TRAFFIC_LIMITED',
            '{used} / {limit} ГБ',
        ).format(used=used_traffic, limit=subscription.traffic_limit_gb)

    devices_used_str = '—'
    devices_list = []
    devices_count = 0

    show_devices = settings.is_devices_selection_enabled()
    devices_used_str = ''
    devices_list: list[dict[str, Any]] = []

    if show_devices:
        try:
            # Снимок уже содержит устройства; отдельный GET нужен, только если
            # снимок не загрузился или устройства в нём не получены. Панельный
            # id берём после синхронизации: она могла завести аккаунт только что.
            if devices_info is None and device_panel_id:
                from app.services.remnawave_service import RemnaWaveService

                service = RemnaWaveService()

                async with service.get_api_client() as api:
                    devices_info = await api.get_user_devices(device_panel_id)

            if isinstance(devices_info, dict):
                devices_count = devices_info.get('total', 0)
                devices_list = devices_info.get('devices', [])
                devices_used_str = str(devices_count)
                logger.info(
                    'Найдено устройств для пользователя',
                    devices_count=devices_count,
                    telegram_id=db_user.telegram_id,
                )
            elif devices_info is not None:
                logger.warning('Не удалось получить информацию об устройствах для', telegram_id=db_user.telegram_id)

        except Exception as e:
            logger.error('Ошибка получения устройств для отображения', error=e)
            devices_used = await get_current_devices_count(db_user)
            devices_used_str = str(devices_used)
            try:
                devices_count = int(devices_used or 0)
            except (TypeError, ValueError):
                devices_count = 0

    device_limit_value = int(subscription.device_limit or 0)
    devices_over_limit = device_limit_value > 0 and devices_count > device_limit_value

    # Получаем информацию о тарифе для режима тарифов
    tariff = None
    if settings.is_tariffs_mode() and subscription.tariff_id:
        try:
            from app.database.crud.tariff import get_tariff_by_id

            tariff = await get_tariff_by_id(db, subscription.tariff_id)
            if tariff:
                # Прикрепляем тариф к подписке для использования в клавиатуре
                subscription.tariff = tariff
        except Exception as e:
            logger.warning('Ошибка получения тарифа', error=e, exc_info=True)

    # Определяем, суточный ли тариф для выбора шаблона
    is_daily_tariff = tariff and getattr(tariff, 'is_daily', False)

    # Белые списки: расход по каждому подключённому премиум-скваду отдельной
    # строкой под общим трафиком. Сборщик общий с главным меню, чтобы форматы
    # не разъезжались.
    premium_lines: list[str] = []
    if tariff is not None and subscription.tariff_id:
        try:
            from app.utils.rich_menu import premium_squad_lines

            premium_lines = await premium_squad_lines(subscription, tariff, texts, db)
        except Exception as premium_error:
            logger.debug('Не удалось собрать белые списки для экрана подписки', error=str(premium_error))

    # Известное ограничение (docs/premium-traffic-limits.md): панель считает
    # расход на весь аккаунт, и в общем трафике сидит трафик премиум-сквадов.
    # Пока учёт не разделён, честно говорим об этом рядом с цифрой — строки
    # сквадов ниже показывают, из чего она складывается.
    current_trial = (subscription.is_trial or subscription.status == 'trial') and actual_status not in {
        'expired', 'disabled'
    }
    if premium_lines and not current_trial:
        traffic_used_display += texts.t('SUBSCRIPTION_TRAFFIC_INCLUDES_PREMIUM', ' — включая белые списки')

    # Минималистичный экран: заголовок, срок, устройства, трафик. Шаблон зашит в коде —
    # ключи SUBSCRIPTION_*_OVERVIEW_TEMPLATE из локалей его больше не перекрывают.
    # Юникод-эмодзи внутри <tg-emoji> — фолбэк для клиентов без премиума.
    heading = '<tg-emoji emoji-id="5359415772844152891">📋</tg-emoji> <b>Информация о подписке</b>'
    devices_line = '<tg-emoji emoji-id="5237868881267153432">📱</tg-emoji> Устройства: {devices_used} / {device_limit}'

    from app.utils.rich_menu import general_traffic_exhausted_line, is_general_traffic_exhausted

    general_exhausted = is_general_traffic_exhausted(subscription)
    if general_exhausted and premium_lines:
        # Общий лимит и белые списки — один счётчик панели. Когда общий лимит
        # выбран, отдельные цифры не нужны: панель уже заблокировала аккаунт.
        total_line = general_traffic_exhausted_line(texts)
        premium_block = ''
        devices_sep = '\n\n'
    else:
        total_line = '        Трафик: {traffic}'
        # Белые списки идут в одной группе со строкой трафика — они её и объясняют, —
        # а от устройств отбиваются пустой строкой: иначе строки сквадов липнут к
        # «Устройствам» и всё читается одним блоком.
        premium_block = ('\n' + '\n'.join(premium_lines)) if premium_lines else ''
        devices_sep = '\n\n' if premium_lines else '\n'

    end_date_text = ''
    if is_daily_tariff:
        # Для суточных тарифов без "Действует до" и срока
        message_template = f'{heading}\n\n{total_line}{premium_block}{devices_sep}{devices_line}'
    else:
        end_date_text = format_local_datetime(subscription.end_date, '%d.%m.%Y %H:%M')
        message_template = (
            f'{heading}\n\n'
            '<tg-emoji emoji-id="5222148368955877900">📅</tg-emoji> Действует до: {end_date}\n'
            f'{total_line}{premium_block}{devices_sep}{devices_line}'
        )

    # Безлимитный общий трафик при белых списках — строку общего трафика не
    # показываем (как в главном меню): общего лимита нет, а у сквадов он есть,
    # и цифра «безлимит» над конкретными квотами только путает.
    if premium_lines and not subscription.traffic_limit_gb:
        message_template = message_template.replace(total_line + '\n', '')

    if not show_devices:
        message_template = message_template.replace(devices_sep + devices_line, '')

    device_limit_display = Texts.format_device_limit(subscription.device_limit)

    message = message_template.format(
        end_date=end_date_text,
        traffic=traffic_used_display,
        devices_used=devices_used_str,
        device_limit=device_limit_display,
    )

    if _SHOW_CONNECTED_DEVICES and show_devices and devices_list:
        message += '\n\n' + texts.t(
            'SUBSCRIPTION_CONNECTED_DEVICES_TITLE',
            '<blockquote>📱 <b>Подключенные устройства:</b>\n',
        )
        for device in devices_list[:5]:
            platform = device.get('platform', 'Unknown')
            device_model = device.get('deviceModel', 'Unknown')
            device_info = f'{platform} - {device_model}'

            if len(device_info) > 35:
                device_info = device_info[:32] + '...'
            message += f'• {device_info}\n'
        message += texts.t('SUBSCRIPTION_CONNECTED_DEVICES_FOOTER', '</blockquote>')

    # Отображаем докупленный трафик
    if subscription.traffic_limit_gb > 0:  # Только для лимитированных тарифов
        from sqlalchemy import select as sql_select

        from app.database.models import TrafficPurchase

        now = datetime.now(UTC)
        purchases_query = (
            sql_select(TrafficPurchase)
            .where(TrafficPurchase.subscription_id == subscription.id)
            .where(TrafficPurchase.expires_at > now)
            .order_by(TrafficPurchase.expires_at.asc())
        )
        purchases_result = await db.execute(purchases_query)
        purchases = purchases_result.scalars().all()

        if purchases:
            message += '\n\n' + texts.t(
                'SUBSCRIPTION_PURCHASED_TRAFFIC_TITLE',
                '<blockquote>📦 <b>Докупленный трафик:</b>\n',
            )

            for purchase in purchases:
                time_remaining = purchase.expires_at - now
                days_remaining = max(0, int(time_remaining.total_seconds() / 86400))

                # Генерируем прогресс-бар
                total_duration_seconds = (purchase.expires_at - purchase.created_at).total_seconds()
                elapsed_seconds = (now - purchase.created_at).total_seconds()
                progress_percent = min(
                    100.0,
                    max(0.0, (elapsed_seconds / total_duration_seconds * 100) if total_duration_seconds > 0 else 0),
                )

                bar_length = 10
                filled = int((progress_percent / 100) * bar_length)
                bar = '▰' * filled + '▱' * (bar_length - filled)

                # Форматируем дату истечения
                expire_date = format_local_datetime(purchase.expires_at, '%d.%m.%Y')

                # Формируем текст о времени
                if days_remaining == 0:
                    time_text = 'истекает сегодня'
                elif days_remaining == 1:
                    time_text = 'остался 1 день'
                elif days_remaining < 5:
                    time_text = f'осталось {days_remaining} дня'
                else:
                    time_text = f'осталось {days_remaining} дней'

                message += f'• {purchase.traffic_gb} ГБ — {time_text}\n'
                message += f'  {bar} {progress_percent:.0f}% | до {expire_date}\n'

            message += texts.t('SUBSCRIPTION_PURCHASED_TRAFFIC_FOOTER', '</blockquote>')

    subscription_link = get_display_subscription_link(subscription)
    hide_subscription_link = settings.should_hide_subscription_link()

    if subscription_link and actual_status in ['trial_active', 'paid_active'] and not hide_subscription_link:
        # Ссылка в <code> (копируется нажатием), блок — в цитате; у длинной cryptolink цитата сворачивается.
        quote_tag = 'blockquote expandable' if settings.is_happ_cryptolink_mode() else 'blockquote'
        message += f'\n\n<{quote_tag}><code>{subscription_link}</code></blockquote>'

    # Доступность премиум-докупки считаем здесь: клавиатура строится без сессии,
    # а решение требует запроса к состояниям посквадных лимитов.
    from app.handlers.subscription.traffic import _get_purchasable_premium_squads

    has_premium_topup = bool(await _get_purchasable_premium_squads(db, subscription))

    await callback.message.edit_text(
        message,
        reply_markup=get_subscription_keyboard(
            db_user.language,
            has_subscription=True,
            is_trial=subscription.is_trial,
            subscription=subscription,
            gift_enabled=gift_enabled,
            has_premium_topup=has_premium_topup,
            devices_over_limit=devices_over_limit,
        ),
        parse_mode='HTML',
    )
    await callback.answer()


async def show_trial_offer(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    # Проверяем, доступно ли сообщение для редактирования
    if isinstance(callback.message, InaccessibleMessage):
        await callback.answer()
        return

    texts = get_texts(db_user.language)

    # Триал отключён глобально (нулевая длительность) либо для этого типа пользователя
    if settings.TRIAL_DURATION_DAYS <= 0 or settings.is_trial_disabled_for_user(
        getattr(db_user, 'auth_type', 'telegram')
    ):
        await callback.message.edit_text(
            texts.t('TRIAL_DISABLED_FOR_USER_TYPE', 'Пробный период недоступен'),
            reply_markup=get_back_keyboard(db_user.language),
        )
        await callback.answer()
        return

    # Проверяем, использовал ли пользователь триал
    # PENDING триальные подписки не считаются - пользователь может повторить оплату
    # Multi-tariff note: db_user.subscription returns the first active/most recent
    # subscription. In multi-tariff mode a user can have multiple subscriptions, but
    # trial eligibility is still "has any subscription" so this check is correct.
    if db_user.is_trial_already_used():
        await callback.message.edit_text(texts.TRIAL_ALREADY_USED, reply_markup=get_back_keyboard(db_user.language))
        await callback.answer()
        return

    # Получаем параметры триала (из тарифа или из глобальных настроек)
    trial_days = settings.TRIAL_DURATION_DAYS
    trial_traffic = settings.TRIAL_TRAFFIC_LIMIT_GB
    trial_device_limit = settings.TRIAL_DEVICE_LIMIT
    trial_tariff = None
    trial_server_name = texts.t('TRIAL_SERVER_DEFAULT_NAME', '🎯 Тестовый сервер')

    # Проверяем триальный тариф
    if settings.is_tariffs_mode():
        try:
            from app.database.crud.tariff import get_tariff_by_id as get_tariff, get_trial_tariff

            trial_tariff = await get_trial_tariff(db)
            if not trial_tariff:
                trial_tariff_id = settings.get_trial_tariff_id()
                if trial_tariff_id > 0:
                    trial_tariff = await get_tariff(db, trial_tariff_id)

            if trial_tariff:
                trial_traffic = trial_tariff.traffic_limit_gb
                trial_device_limit = trial_tariff.device_limit
                tariff_trial_days = getattr(trial_tariff, 'trial_duration_days', None)
                if tariff_trial_days:
                    trial_days = tariff_trial_days
                logger.info('Показываем триал с тарифом', trial_tariff_name=trial_tariff.name)
        except Exception as e:
            logger.error('Ошибка получения триального тарифа', error=e)

    # Приглашённый получает бонусные дни поверх базовой длительности (тарифной
    # или глобальной) — в предпросмотре показываем то же, что выдадим.
    trial_days = await resolve_bot_trial_days(db, db_user, trial_days)

    try:
        from app.database.crud.server_squad import get_trial_eligible_server_squads

        # Для тарифа используем его сервера
        if trial_tariff and trial_tariff.allowed_squads:
            from app.database.crud.server_squad import get_server_squads_by_uuids

            tariff_squads = await get_server_squads_by_uuids(db, trial_tariff.allowed_squads)
            if tariff_squads:
                if len(tariff_squads) == 1:
                    trial_server_name = html.escape(tariff_squads[0].display_name)
                else:
                    trial_server_name = texts.t(
                        'TRIAL_SERVER_RANDOM_POOL',
                        '🎲 Случайный из {count} серверов',
                    ).format(count=len(tariff_squads))
        else:
            trial_squads = await get_trial_eligible_server_squads(db, include_unavailable=True)
            if trial_squads:
                if len(trial_squads) == 1:
                    trial_server_name = html.escape(trial_squads[0].display_name)
                else:
                    trial_server_name = texts.t(
                        'TRIAL_SERVER_RANDOM_POOL',
                        '🎲 Случайный из {count} серверов',
                    ).format(count=len(trial_squads))
            else:
                logger.warning('Не настроены сквады для выдачи триалов')

    except Exception as e:
        logger.error('Ошибка получения триального сервера', error=e)

    if not settings.is_devices_selection_enabled():
        forced_limit = settings.get_disabled_mode_device_limit()
        if forced_limit is not None:
            trial_device_limit = forced_limit

    devices_line = ''
    if settings.is_devices_selection_enabled() or trial_tariff:
        devices_line_template = texts.t(
            'TRIAL_AVAILABLE_DEVICES_LINE',
            '\n📱 <b>Устройства:</b> {devices} шт.',
        )
        devices_line = devices_line_template.format(
            devices=trial_device_limit,
        )

    price_line = ''
    if settings.is_trial_paid_activation_enabled():
        trial_price = settings.get_trial_activation_price()
        if trial_price > 0:
            price_line = texts.t(
                'TRIAL_PAYMENT_PRICE_LINE',
                '\n💳 <b>Стоимость активации:</b> {price}',
            ).format(price=settings.format_price(trial_price))

    trial_text = texts.TRIAL_AVAILABLE.format(
        days=trial_days,
        traffic=texts.format_traffic(trial_traffic),
        devices=trial_device_limit if trial_device_limit is not None else '',
        devices_line=devices_line,
        server_name=trial_server_name,
        price_line=price_line,
    )

    await callback.message.edit_text(trial_text, reply_markup=get_trial_keyboard(db_user.language))
    await callback.answer()


def _get_trial_payment_keyboard(language: str, can_pay_from_balance: bool = False) -> types.InlineKeyboardMarkup:
    """Создает клавиатуру с методами оплаты для платного триала."""
    texts = get_texts(language)
    keyboard = []

    # Кнопка оплаты с баланса (если хватает средств)
    if can_pay_from_balance:
        keyboard.append(
            [types.InlineKeyboardButton(text='✅ Оплатить с баланса', callback_data='trial_pay_with_balance')]
        )

    # Добавляем доступные методы оплаты
    if settings.TELEGRAM_STARS_ENABLED:
        keyboard.append([types.InlineKeyboardButton(text='⭐ Telegram Stars', callback_data='trial_payment_stars')])

    if settings.is_yookassa_enabled():
        yookassa_methods = []
        if settings.YOOKASSA_SBP_ENABLED:
            yookassa_methods.append(
                types.InlineKeyboardButton(text='🏦 YooKassa (СБП)', callback_data='trial_payment_yookassa_sbp')
            )
        yookassa_methods.append(
            types.InlineKeyboardButton(text='💳 YooKassa (Карта)', callback_data='trial_payment_yookassa')
        )
        if yookassa_methods:
            keyboard.append(yookassa_methods)

    if settings.is_cryptobot_enabled():
        keyboard.append([types.InlineKeyboardButton(text='🪙 CryptoBot', callback_data='trial_payment_cryptobot')])

    if settings.is_heleket_enabled():
        keyboard.append([types.InlineKeyboardButton(text='🪙 Heleket', callback_data='trial_payment_heleket')])

    if settings.is_mulenpay_enabled():
        mulenpay_name = settings.get_mulenpay_display_name()
        keyboard.append(
            [types.InlineKeyboardButton(text=f'💳 {mulenpay_name}', callback_data='trial_payment_mulenpay')]
        )

    if settings.is_pal24_enabled():
        keyboard.append([types.InlineKeyboardButton(text='💳 PayPalych', callback_data='trial_payment_pal24')])

    if settings.is_wata_enabled():
        keyboard.append([types.InlineKeyboardButton(text='💳 WATA', callback_data='trial_payment_wata')])

    if settings.is_platega_enabled():
        platega_name = settings.get_platega_display_name()
        keyboard.append([types.InlineKeyboardButton(text=f'💳 {platega_name}', callback_data='trial_payment_platega')])

    # Кнопка назад
    keyboard.append([types.InlineKeyboardButton(text=texts.BACK, callback_data='menu_trial')])

    return types.InlineKeyboardMarkup(inline_keyboard=keyboard)


async def activate_trial(
    callback: types.CallbackQuery,
    db_user: User,
    db: AsyncSession,
    *,
    from_referral: bool = False,
    refresh_menu: bool = False,
):
    from app.services.trial_activation_service import get_trial_activation_charge_amount

    texts = get_texts(db_user.language)
    refresh_menu = refresh_menu or getattr(callback, 'data', None) == 'trial_activate_menu'

    # Проверка ограничения на покупку/продление подписки
    if getattr(db_user, 'restriction_subscription', False):
        reason = html.escape(getattr(db_user, 'restriction_reason', None) or 'Действие ограничено администратором')
        support_url = settings.get_support_contact_url()
        keyboard = []
        if support_url:
            keyboard.append([types.InlineKeyboardButton(text='🆘 Обжаловать', url=support_url)])
        keyboard.append([types.InlineKeyboardButton(text=texts.BACK, callback_data='subscription')])

        await _edit_message_text_or_caption(
            callback.message,
            f'🚫 <b>Активация подписки ограничена</b>\n\n{reason}\n\n'
            'Если вы считаете это ошибкой, вы можете обжаловать решение.',
            types.InlineKeyboardMarkup(inline_keyboard=keyboard),
        )
        await callback.answer()
        return

    # Триал отключён глобально (нулевая длительность) либо для этого типа пользователя
    if settings.TRIAL_DURATION_DAYS <= 0 or settings.is_trial_disabled_for_user(
        getattr(db_user, 'auth_type', 'telegram')
    ):
        await _edit_message_text_or_caption(
            callback.message,
            texts.t('TRIAL_DISABLED_FOR_USER_TYPE', 'Пробный период недоступен'),
            get_back_keyboard(db_user.language),
        )
        await callback.answer()
        return

    # Проверяем, использовал ли пользователь триал
    # PENDING триальные подписки не считаются - пользователь может повторить оплату
    # Multi-tariff note: db_user.subscription returns the first active/most recent
    # subscription. Trial eligibility is "has any subscription" so this check is correct.
    if db_user.is_trial_already_used():
        await _edit_message_text_or_caption(
            callback.message,
            texts.TRIAL_ALREADY_USED,
            get_back_keyboard(db_user.language),
        )
        await callback.answer()
        return

    # Проверяем, платный ли триал
    trial_price_kopeks = get_trial_activation_charge_amount()

    if trial_price_kopeks > 0:
        # Платный триал - показываем экран с выбором метода оплаты
        user_balance_kopeks = getattr(db_user, 'balance_kopeks', 0) or 0
        can_pay_from_balance = user_balance_kopeks >= trial_price_kopeks

        # Берём параметры из триального тарифа если доступен
        paid_trial_days = settings.TRIAL_DURATION_DAYS
        paid_trial_traffic = settings.TRIAL_TRAFFIC_LIMIT_GB
        paid_trial_devices = settings.TRIAL_DEVICE_LIMIT
        if settings.is_tariffs_mode():
            try:
                from app.database.crud.tariff import get_tariff_by_id as get_tariff, get_trial_tariff

                paid_trial_tariff = await get_trial_tariff(db)
                if not paid_trial_tariff:
                    trial_tariff_id = settings.get_trial_tariff_id()
                    if trial_tariff_id > 0:
                        paid_trial_tariff = await get_tariff(db, trial_tariff_id)
                if paid_trial_tariff:
                    paid_trial_traffic = paid_trial_tariff.traffic_limit_gb
                    paid_trial_devices = paid_trial_tariff.device_limit
                    tariff_trial_days = getattr(paid_trial_tariff, 'trial_duration_days', None)
                    if tariff_trial_days:
                        paid_trial_days = tariff_trial_days
            except Exception as e:
                logger.error('Ошибка получения триального тарифа для платного триала', error=e)

        # Бонус приглашённому — поверх тарифной либо глобальной длительности.
        paid_trial_days = get_effective_trial_days(db_user, paid_trial_days)

        traffic_label = 'Безлимит' if paid_trial_traffic == 0 else f'{paid_trial_traffic} ГБ'

        message_lines = [
            texts.t('PAID_TRIAL_HEADER', '⚡ <b>Пробная подписка</b>'),
            '',
            f'📅 {texts.t("PERIOD", "Период")}: {paid_trial_days} {texts.t("DAYS", "дней")}',
            f'📊 {texts.t("TRAFFIC", "Трафик")}: {traffic_label}',
            f'📱 {texts.t("DEVICES", "Устройства")}: {paid_trial_devices}',
            '',
            f'💰 {texts.t("PRICE", "Стоимость")}: {settings.format_price(trial_price_kopeks)}',
            f'💳 {texts.t("YOUR_BALANCE", "Ваш баланс")}: {settings.format_price(user_balance_kopeks)}',
            '',
        ]

        if can_pay_from_balance:
            message_lines.append(
                texts.t(
                    'PAID_TRIAL_CAN_PAY_BALANCE',
                    'Вы можете оплатить пробную подписку с баланса или выбрать другой способ оплаты.',
                )
            )
        else:
            message_lines.append(texts.t('PAID_TRIAL_SELECT_PAYMENT', 'Выберите подходящий способ оплаты:'))

        message_text = '\n'.join(message_lines)
        keyboard = _get_trial_payment_keyboard(db_user.language, can_pay_from_balance)

        # Экран партнёрки в режиме логотипа — фото-сообщение: edit_text на нём
        # падает с «there is no text in the message», помощник уходит в caption
        # или пере-отправку.
        await _edit_message_text_or_caption(callback.message, message_text, keyboard, parse_mode='HTML')
        await callback.answer()
        return

    # Бесплатный триал - текущее поведение
    charged_amount = 0
    subscription: Subscription | None = None
    remnawave_user = None

    try:
        forced_devices = None
        if not settings.is_devices_selection_enabled():
            forced_devices = settings.get_disabled_mode_device_limit()

        # Проверяем, настроен ли триальный тариф для режима тарифов
        trial_tariff = None
        trial_traffic_limit = None
        trial_device_limit = forced_devices
        trial_squads = None
        tariff_id_for_trial = None
        trial_duration = None  # None = использовать TRIAL_DURATION_DAYS

        if settings.is_tariffs_mode():
            try:
                from app.database.crud.tariff import get_tariff_by_id, get_trial_tariff

                # Сначала проверяем тариф из БД с флагом is_trial_available
                # Триальный тариф может быть неактивным — используется для отдельных лимитов
                trial_tariff = await get_trial_tariff(db)

                # Если не найден в БД, проверяем настройку TRIAL_TARIFF_ID
                if not trial_tariff:
                    trial_tariff_id = settings.get_trial_tariff_id()
                    if trial_tariff_id > 0:
                        trial_tariff = await get_tariff_by_id(db, trial_tariff_id)

                if trial_tariff:
                    from app.database.crud.server_squad import get_effective_tariff_squad_uuids

                    trial_traffic_limit = trial_tariff.traffic_limit_gb
                    trial_device_limit = trial_tariff.device_limit
                    trial_squads = await get_effective_tariff_squad_uuids(db, trial_tariff.allowed_squads)
                    tariff_id_for_trial = trial_tariff.id
                    tariff_trial_days = getattr(trial_tariff, 'trial_duration_days', None)
                    if tariff_trial_days:
                        trial_duration = tariff_trial_days
                    logger.info(
                        'Используем триальный тариф (ID: )',
                        trial_tariff_name=trial_tariff.name,
                        trial_tariff_id=trial_tariff.id,
                    )
            except Exception as e:
                logger.error('Ошибка получения триального тарифа', error=e)

        # No trial tariff configured, use the legacy random trial squad fallback.
        if not trial_squads:
            from app.database.crud.server_squad import get_random_trial_squad_uuid

            trial_squad_uuid = await get_random_trial_squad_uuid(db)
            trial_squads = [trial_squad_uuid] if trial_squad_uuid else []

        base_trial_days = trial_duration or settings.TRIAL_DURATION_DAYS
        effective_trial_days = await resolve_bot_trial_days(db, db_user, base_trial_days)

        subscription = await create_trial_subscription(
            db,
            db_user.id,
            duration_days=effective_trial_days,
            device_limit=trial_device_limit,
            traffic_limit_gb=trial_traffic_limit,
            connected_squads=trial_squads,
            tariff_id=tariff_id_for_trial,
            trial_referral_days=0,
        )

        await db.refresh(db_user)

        try:
            charged_amount = await charge_trial_activation_if_required(
                db,
                db_user,
                description='Активация пробного периода через бота',
            )
        except TrialPaymentInsufficientFunds as error:
            rollback_success = await rollback_trial_subscription_activation(db, subscription)
            await db.refresh(db_user)
            if not rollback_success:
                await callback.answer(
                    texts.t(
                        'TRIAL_ROLLBACK_FAILED',
                        'Не удалось отменить активацию пробного периода. Попробуйте позже.',
                    ),
                    show_alert=True,
                )
                return

            logger.error(
                'Insufficient funds detected after trial creation for user', db_user_id=db_user.id, error=error
            )
            # Без округления — копейки критичны, чтобы юзер понял что именно не хватает.
            required_label = settings.format_price(error.required_amount, round_kopeks=False)
            balance_label = settings.format_price(error.balance_amount, round_kopeks=False)
            missing_label = settings.format_price(error.missing_amount, round_kopeks=False)
            message = texts.t(
                'TRIAL_PAYMENT_INSUFFICIENT_FUNDS',
                '⚠️ Недостаточно средств для активации пробного периода.\n'
                'Необходимо: {required}\nНа балансе: {balance}\n'
                'Не хватает: {missing}\n\nПополните баланс и попробуйте снова.',
            ).format(
                required=required_label,
                balance=balance_label,
                missing=missing_label,
            )

            await _edit_message_text_or_caption(
                callback.message,
                message,
                get_insufficient_balance_keyboard(
                    db_user.language,
                    amount_kopeks=error.required_amount,
                ),
            )
            await callback.answer()
            return
        except TrialPaymentChargeFailed:
            rollback_success = await rollback_trial_subscription_activation(db, subscription)
            await db.refresh(db_user)
            if not rollback_success:
                await callback.answer(
                    texts.t(
                        'TRIAL_ROLLBACK_FAILED',
                        'Не удалось отменить активацию пробного периода. Попробуйте позже.',
                    ),
                    show_alert=True,
                )
                return

            await callback.answer(
                texts.t(
                    'TRIAL_PAYMENT_FAILED',
                    'Не удалось списать средства для активации пробного периода. Попробуйте позже.',
                ),
                show_alert=True,
            )
            return

        subscription_service = SubscriptionService()
        try:
            remnawave_user = await subscription_service.create_remnawave_user(
                db,
                subscription,
            )
        except RemnaWaveConfigurationError as error:
            logger.error('RemnaWave update skipped due to configuration error', error=error)
            revert_result = await revert_trial_activation(
                db,
                db_user,
                subscription,
                charged_amount,
                refund_description='Возврат оплаты за активацию пробного периода через бота',
            )
            if not revert_result.subscription_rolled_back:
                failure_text = texts.t(
                    'TRIAL_ROLLBACK_FAILED',
                    'Не удалось отменить активацию пробного периода после ошибки списания. Свяжитесь с поддержкой и попробуйте позже.',
                )
            elif charged_amount > 0 and not revert_result.refunded:
                failure_text = texts.t(
                    'TRIAL_REFUND_FAILED',
                    'Не удалось вернуть оплату за активацию пробного периода. Немедленно свяжитесь с поддержкой.',
                )
            else:
                failure_text = texts.t(
                    'TRIAL_PROVISIONING_FAILED',
                    'Не удалось завершить активацию пробного периода. Средства возвращены на баланс. Попробуйте позже.',
                )

            await _edit_message_text_or_caption(
                callback.message,
                failure_text,
                get_back_keyboard(db_user.language),
            )
            await callback.answer()
            return
        except Exception as error:
            logger.error(
                'Failed to create RemnaWave user for trial subscription',
                getattr=getattr(subscription, 'id', '<unknown>'),
                error=error,
            )
            revert_result = await revert_trial_activation(
                db,
                db_user,
                subscription,
                charged_amount,
                refund_description='Возврат оплаты за активацию пробного периода через бота',
            )
            if not revert_result.subscription_rolled_back:
                failure_text = texts.t(
                    'TRIAL_ROLLBACK_FAILED',
                    'Не удалось отменить активацию пробного периода после ошибки списания. Свяжитесь с поддержкой и попробуйте позже.',
                )
            elif charged_amount > 0 and not revert_result.refunded:
                failure_text = texts.t(
                    'TRIAL_REFUND_FAILED',
                    'Не удалось вернуть оплату за активацию пробного периода. Немедленно свяжитесь с поддержкой.',
                )
            else:
                failure_text = texts.t(
                    'TRIAL_PROVISIONING_FAILED',
                    'Не удалось завершить активацию пробного периода. Средства возвращены на баланс. Попробуйте позже.',
                )

            await _edit_message_text_or_caption(
                callback.message,
                failure_text,
                get_back_keyboard(db_user.language),
            )
            await callback.answer()
            return

        await db.refresh(db_user)

        try:
            notification_service = AdminNotificationService(callback.bot)
            await notification_service.send_trial_activation_notification(
                db,
                db_user,
                subscription,
                charged_amount_kopeks=charged_amount,
            )
        except Exception as e:
            logger.error('Ошибка отправки уведомления о триале', error=e)

        if refresh_menu:
            try:
                await db.refresh(db_user, attribute_names=['subscriptions'])
                from app.handlers.menu import show_main_menu

                await show_main_menu(callback, db_user, db, skip_callback_answer=True)
            except Exception as ui_error:
                logger.warning(
                    'Не удалось обновить главное меню после активации триала',
                    error=ui_error,
                )
            await callback.answer(texts.t('TRIAL_ACTIVATED_TOAST', 'Пробный период активирован'))
            return

        subscription_link = get_display_subscription_link(subscription)
        hide_subscription_link = settings.should_hide_subscription_link()

        payment_note = ''
        if charged_amount > 0:
            payment_note = '\n\n' + texts.t(
                'TRIAL_PAYMENT_CHARGED_NOTE',
                '💳 С вашего баланса списано {amount}.',
            ).format(amount=settings.format_price(charged_amount))

        if remnawave_user and subscription_link:
            if settings.is_happ_cryptolink_mode():
                trial_success_text = (
                    f'{texts.TRIAL_ACTIVATED}\n\n'
                    + texts.t(
                        'SUBSCRIPTION_HAPP_LINK_PROMPT',
                        '🔒 Ссылка на подписку создана. Нажмите кнопку "Подключиться" ниже, чтобы открыть её в Happ.',
                    )
                    + '\n\n'
                    + texts.t(
                        'SUBSCRIPTION_IMPORT_INSTRUCTION_PROMPT',
                        '📱 Нажмите кнопку ниже, чтобы получить инструкцию по настройке VPN на вашем устройстве',
                    )
                )
            elif hide_subscription_link:
                trial_success_text = (
                    f'{texts.TRIAL_ACTIVATED}\n\n'
                    + texts.t(
                        'SUBSCRIPTION_LINK_HIDDEN_NOTICE',
                        'ℹ️ Ссылка подписки доступна по кнопкам ниже или в разделе "Моя подписка".',
                    )
                    + '\n\n'
                    + texts.t(
                        'SUBSCRIPTION_IMPORT_INSTRUCTION_PROMPT',
                        '📱 Нажмите кнопку ниже, чтобы получить инструкцию по настройке VPN на вашем устройстве',
                    )
                )
            else:
                subscription_import_link = texts.t(
                    'SUBSCRIPTION_IMPORT_LINK_SECTION',
                    '🔗 <b>Ваша ссылка для импорта в VPN приложение:</b>\n<code>{subscription_url}</code>',
                ).format(subscription_url=subscription_link)

                trial_success_text = (
                    f'{texts.TRIAL_ACTIVATED}\n\n'
                    f'{subscription_import_link}\n\n'
                    f'{texts.t("SUBSCRIPTION_IMPORT_INSTRUCTION_PROMPT", "📱 Нажмите кнопку ниже, чтобы получить инструкцию по настройке VPN на вашем устройстве")}'
                )

            trial_success_text += payment_note

            connect_mode = settings.CONNECT_BUTTON_MODE

            if connect_mode == 'miniapp_subscription':
                connect_keyboard = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=texts.t('CONNECT_BUTTON', '🔗 Подключиться'),
                                web_app=types.WebAppInfo(url=subscription_link),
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
            elif connect_mode == 'miniapp_custom':
                if not settings.MINIAPP_CUSTOM_URL:
                    await callback.answer(
                        texts.t(
                            'CUSTOM_MINIAPP_URL_NOT_SET',
                            '⚠ Кастомная ссылка для мини-приложения не настроена',
                        ),
                        show_alert=True,
                    )
                    return

                connect_keyboard = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=texts.t('CONNECT_BUTTON', '🔗 Подключиться'),
                                web_app=types.WebAppInfo(url=settings.MINIAPP_CUSTOM_URL),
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
            elif connect_mode == 'link':
                rows = [
                    [
                        InlineKeyboardButton(
                            text=texts.t('CONNECT_BUTTON', '🔗 Подключиться'),
                            url=subscription_link,
                        )
                    ]
                ]
                happ_row = get_happ_download_button_row(texts)
                if happ_row:
                    rows.append(happ_row)
                rows.append(
                    [
                        InlineKeyboardButton(
                            text=texts.t('BACK_TO_MAIN_MENU_BUTTON', '⬅️ В главное меню'),
                            callback_data='back_to_menu',
                        )
                    ]
                )
                connect_keyboard = InlineKeyboardMarkup(inline_keyboard=rows)
            elif connect_mode == 'happ_cryptolink':
                rows = [
                    [
                        InlineKeyboardButton(
                            text=texts.t('CONNECT_BUTTON', '🔗 Подключиться'),
                            callback_data='open_subscription_link',
                        )
                    ]
                ]
                happ_row = get_happ_download_button_row(texts)
                if happ_row:
                    rows.append(happ_row)
                rows.append(
                    [
                        InlineKeyboardButton(
                            text=texts.t('BACK_TO_MAIN_MENU_BUTTON', '⬅️ В главное меню'),
                            callback_data='back_to_menu',
                        )
                    ]
                )
                connect_keyboard = InlineKeyboardMarkup(inline_keyboard=rows)
            else:
                connect_keyboard = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=texts.t('CONNECT_BUTTON', '🔗 Подключиться'),
                                callback_data='subscription_connect',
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

            await _edit_message_text_or_caption(
                callback.message,
                trial_success_text,
                connect_keyboard,
                parse_mode='HTML',
            )
        else:
            trial_success_text = f"{texts.TRIAL_ACTIVATED}\n\n⚠️ Ссылка генерируется, попробуйте перейти в раздел 'Моя подписка' через несколько секунд."
            trial_success_text += payment_note
            await _edit_message_text_or_caption(
                callback.message,
                trial_success_text,
                get_back_keyboard(db_user.language),
            )

        logger.info('✅ Активирована тестовая подписка для пользователя', telegram_id=db_user.telegram_id)

    except Exception as e:
        logger.error('Ошибка активации триала', error=e)
        failure_text = texts.ERROR

        if subscription and remnawave_user is None:
            revert_result = await revert_trial_activation(
                db,
                db_user,
                subscription,
                charged_amount,
                refund_description='Возврат оплаты за активацию пробного периода через бота',
            )
            if not revert_result.subscription_rolled_back:
                failure_text = texts.t(
                    'TRIAL_ROLLBACK_FAILED',
                    'Не удалось отменить активацию пробного периода после ошибки списания. Свяжитесь с поддержкой и попробуйте позже.',
                )
            elif charged_amount > 0 and not revert_result.refunded:
                failure_text = texts.t(
                    'TRIAL_REFUND_FAILED',
                    'Не удалось вернуть оплату за активацию пробного периода. Немедленно свяжитесь с поддержкой.',
                )
            else:
                failure_text = texts.t(
                    'TRIAL_PROVISIONING_FAILED',
                    'Не удалось завершить активацию пробного периода. Средства возвращены на баланс. Попробуйте позже.',
                )

        await _edit_message_text_or_caption(
            callback.message,
            failure_text,
            get_back_keyboard(db_user.language),
        )
        await callback.answer()
        return

    if from_referral:
        toast_text = 'Пробный период активирован'
        try:
            # Кнопка CTA могла пережить переключение схемы: перерисовывать экран
            # в days-only в levels/legacy нельзя.
            if settings.is_referral_days_only_scheme() and getattr(db_user, 'referral_code', None):
                from app.utils.referral_ui import (
                    build_days_only_referral_screen,
                    ensure_subscriptions_loaded,
                    is_trial_available_for_referral,
                    load_connection_bonus,
                    resolve_trial_base_days,
                )
                from app.utils.user_utils import get_user_referral_summary

                # После активации в объекте пользователя может ещё не быть новой
                # подписки: без перезагрузки экран показал бы «нет подписки» и
                # предложил триал, который только что выдали. Заодно грузим
                # tariff каждой подписки — по нему отсекается суточный тариф.
                await db.refresh(db_user, ['subscriptions'])
                await ensure_subscriptions_loaded(db, db_user)
                summary = await get_user_referral_summary(db, db_user.id)
                bot_username = (await callback.bot.get_me()).username
                link = settings.get_bot_referral_link(db_user.referral_code, bot_username)
                text, keyboard = build_days_only_referral_screen(
                    user=db_user,
                    summary=summary,
                    bot_referral_link=link,
                    trial_available=is_trial_available_for_referral(db_user),
                    # Статистика лимита — как при обычном входе в №2: без неё
                    # восстановленный экран терял блок прогресса. Сбой хелпера
                    # даёт None, а не ошибку перерисовки.
                    connection_bonus=await load_connection_bonus(db, db_user.id),
                    # Триал только что выдан: базу берём по тарифу, чтобы экран
                    # не обещал другу срок из устаревшей настройки.
                    trial_base_days=await resolve_trial_base_days(db, db_user),
                )
                # force_text: экран партнёрки текстовый, иначе в режиме логотипа
                # пользователь останется на старом фото без ссылки.
                await edit_or_answer_photo(callback, text, keyboard, force_text=True)
        except Exception as error:
            # Триал уже активирован. Сбой перерисовки не должен превращаться в
            # ошибку активации: хотя бы подтверждаем callback без тоста.
            toast_text = None
            logger.warning(
                'Не удалось обновить экран партнёрки после активации триала',
                user_id=getattr(db_user, 'id', None),
                error=error,
            )

        try:
            await callback.answer(toast_text)
        except Exception as error:
            # Callback query мог истечь, пока шла синхронизация с панелью.
            # Экран уже обновлён, и ронять активацию из-за тоста нельзя.
            logger.warning('Не удалось показать уведомление о триале из партнёрки', error=error)
        return

    await callback.answer()


STALE_PERIOD_CALLBACK_PREFIX = 'stale_period_'


def _initial_classic_purchase_data(db_user: User) -> dict:
    """FSM data of a fresh classic purchase before a period is chosen."""
    subscription = getattr(db_user, 'subscription', None)

    if settings.is_devices_selection_enabled():
        initial_devices = settings.DEFAULT_DEVICE_LIMIT
        if subscription and getattr(subscription, 'device_limit', None) is not None:
            initial_devices = max(settings.DEFAULT_DEVICE_LIMIT, subscription.device_limit)
    else:
        forced_limit = settings.get_disabled_mode_device_limit()
        if forced_limit is None:
            initial_devices = settings.DEFAULT_DEVICE_LIMIT
        else:
            initial_devices = forced_limit

    initial_data = {'period_days': None, 'countries': [], 'devices': initial_devices, 'total_price': 0}

    if settings.is_traffic_fixed():
        initial_data['traffic_gb'] = settings.get_fixed_traffic_limit()
    else:
        initial_data['traffic_gb'] = None

    return initial_data


async def _classic_days_are_available(db_user: User, db: AsyncSession) -> bool:
    """Whether a fresh purchase currently goes to classic day selection.

    In tariffs mode the tariff screens win whenever they can show something:
    multi-tariff, a tariff-bound subscription, or at least one active tariff.
    Only an empty tariff catalogue falls back to classic days.  Read-only: no
    FSM, cart or quote is touched.
    """
    if not settings.is_tariffs_mode():
        return True

    existing_subscription = getattr(db_user, 'subscription', None)
    has_tariff_bound_subscription = bool(getattr(existing_subscription, 'tariff_id', None))
    if settings.is_multi_tariff_enabled() or has_tariff_bound_subscription:
        return False

    from app.database.crud.tariff import get_all_active_tariffs

    try:
        active_tariffs = await get_all_active_tariffs(db)
    except Exception as error:
        logger.warning(
            'Не удалось проверить наличие тарифов, показываем классические дни',
            telegram_id=getattr(db_user, 'telegram_id', None),
            error=error,
        )
        return True

    return not active_tariffs


async def start_subscription_purchase(
    callback: types.CallbackQuery,
    state: FSMContext,
    db_user: User,
    db: AsyncSession,
    *,
    allow_new_message: bool = True,
    create_checkout: bool = True,
    bind_state: bool = True,
    route_tariff_id: int | None = None,
) -> bool:
    """Show the entry of the classic/tariff purchase flow.

    ``bind_state=False`` forbids FSM writes: it is used to redraw the screen of
    an expired order.  The classic period screen then uses dedicated callbacks
    (``STALE_PERIOD_CALLBACK_PREFIX``) so its buttons stay functional without
    binding this flow until the user explicitly picks a period.

    ``route_tariff_id`` restores the exact tariff period screen of the expired
    order instead of starting from the tariff list.
    """
    texts = get_texts(db_user.language)
    back_callback = (
        'menu_subscription'
        if getattr(callback, 'data', None) in {'subscription_buy', 'subscription_upgrade'}
        else 'back_to_menu'
    )

    # В режиме тарифов показываем тарифы, если они реально есть.
    # Если оператор включил tariffs, но активных тарифов не создал, не оставляем
    # пользователя на пустом экране «Нет доступных тарифов»: ведём в классический
    # выбор дней. Подписку/триал с tariff_id не трогаем — для неё тарифный поток
    # остаётся единственным корректным.
    if settings.is_tariffs_mode():
        if route_tariff_id is not None:
            # Restore the exact period screen of the expired order.
            from .tariff_purchase import show_tariff_period_screen

            if await show_tariff_period_screen(
                callback,
                db_user,
                db,
                state,
                route_tariff_id,
                create_checkout=create_checkout,
                back_callback=back_callback,
            ):
                return True

        if not await _classic_days_are_available(db_user, db):
            from .tariff_purchase import show_tariffs_list

            await show_tariffs_list(
                callback,
                db_user,
                db,
                state,
                back_callback=back_callback,
                create_checkout=create_checkout,
            )
            return True

        logger.warning(
            'SALES_MODE=tariffs, но активных тарифов нет — показываем классический выбор дней',
            telegram_id=db_user.telegram_id,
        )

    if not bind_state:
        # Stale button of an expired order while another order is live.  The
        # normal period screen is bound to ``SubscriptionStates.selecting_period``;
        # writing that state would end the live order's typed-amount prompt and
        # rebuild its cart.  Render the same periods with dedicated callbacks
        # instead: the tap itself writes nothing, and an explicit period choice
        # starts a fresh checkout (``resume_stale_classic_period``).
        keyboard = get_subscription_period_keyboard(
            db_user.language,
            db_user,
            back_callback=back_callback,
            callback_prefix=STALE_PERIOD_CALLBACK_PREFIX,
        )
        prompt_text = await _build_subscription_period_prompt(db_user, texts, db)
        await _edit_message_text_or_caption(
            callback.message,
            prompt_text,
            keyboard,
            allow_new_message=allow_new_message,
        )
        return True

    keyboard = get_subscription_period_keyboard(db_user.language, db_user, back_callback=back_callback)
    prompt_text = await _build_subscription_period_prompt(db_user, texts, db)

    await _edit_message_text_or_caption(
        callback.message,
        prompt_text,
        keyboard,
        allow_new_message=allow_new_message,
    )

    # This path is reached in classic mode, or in tariffs mode when there are no
    # active tariffs to show. Multi-tariff always redirects to show_tariffs_list
    # above, so db_user.subscription is safe for the single-subscription fallback.
    initial_data = _initial_classic_purchase_data(db_user)

    await state.set_data(initial_data)
    await state.set_state(SubscriptionStates.selecting_period)
    await callback.answer()
    return True


async def _edit_message_text_or_caption(
    message: types.Message,
    text: str,
    reply_markup: InlineKeyboardMarkup,
    parse_mode: str | None = 'HTML',
    *,
    allow_new_message: bool = True,
) -> None:
    """Edits message text when possible.

    ``allow_new_message=False`` is used by the stale-checkout screen: the old
    message must be replaced in place, never duplicated by a new chat message.
    """

    # Если сообщение недоступно, отправляем новое
    if isinstance(message, InaccessibleMessage):
        if allow_new_message:
            await message.answer(
                text,
                reply_markup=reply_markup,
                parse_mode=parse_mode,
            )
        return

    try:
        await message.edit_text(
            text,
            reply_markup=reply_markup,
            parse_mode=parse_mode,
        )
    except TelegramBadRequest as error:
        error_message = str(error).lower()

        if 'message is not modified' in error_message:
            return

        if 'there is no text in the message to edit' in error_message:
            if message.caption is not None:
                await message.edit_caption(
                    caption=text,
                    reply_markup=reply_markup,
                    parse_mode=parse_mode,
                )
                return

            if not allow_new_message:
                return
            await message.delete()
            await message.answer(
                text,
                reply_markup=reply_markup,
                parse_mode=parse_mode,
            )
            return

        raise


async def save_cart_and_redirect_to_topup(
    callback: types.CallbackQuery, state: FSMContext, db_user: User, missing_amount: int
):
    texts = get_texts(db_user.language)
    data = await state.get_data()
    extend_origin_present = bool(data.get('cart_mode') == 'extend' or data.get('extend_entry_callback'))
    origin_back_callback = (
        extend_back_callback(normalize_extend_entry_callback(data.get('extend_entry_callback')))
        if extend_origin_present
        else 'back_to_menu'
    )

    if not settings.is_subscription_auto_checkout_enabled():
        # Ordinary deposit UI: no cart, no checkout marker, no promise that the
        # purchase resumes by itself.  Already-issued invoices are handled
        # elsewhere and stay unaffected by this switch.
        await clear_checkout_state(state, finish_input=True)
        await callback.message.edit_text(
            f'💰 Недостаточно средств для оформления подписки\n\n'
            f'Требуется: {texts.format_price(missing_amount, round_kopeks=False)}\n'
            f'У вас: {texts.format_price(db_user.balance_kopeks, round_kopeks=False)}\n\n'
            f'Пополните баланс и вернитесь к оформлению подписки.\n\n'
            f'Выберите способ пополнения:',
            reply_markup=get_payment_methods_keyboard(
                missing_amount,
                db_user.language,
                back_callback=origin_back_callback,
            ),
            parse_mode='HTML',
        )
        return

    # Сохраняем данные корзины в Redis
    cart_data = {
        **data,
        'saved_cart': True,
        'missing_amount': missing_amount,
        'return_to_cart': True,
        'user_id': db_user.id,
    }

    token = await save_checkout(db_user.id, cart_data, message_id=getattr(callback.message, 'message_id', None))
    if not token:
        await callback.message.edit_text(
            '⚠️ Не удалось сохранить заказ для оплаты. Попробуйте ещё раз через минуту.',
            reply_markup=get_back_keyboard(db_user.language, callback_data=origin_back_callback),
            parse_mode='HTML',
        )
        return

    await state.update_data(
        checkout_id=token,
        checkout_binding=checkout_screen_binding(cart_data, getattr(callback.message, 'message_id', None)),
    )

    await callback.message.edit_text(
        f'💰 Недостаточно средств для оформления подписки\n\n'
        f'Требуется: {texts.format_price(missing_amount, round_kopeks=False)}\n'
        f'У вас: {texts.format_price(db_user.balance_kopeks, round_kopeks=False)}\n\n'
        f'После пополнения оформление продолжится автоматически.\n\n'
        f'Выберите способ пополнения:',
        reply_markup=bind_buttons(
            get_payment_methods_keyboard_with_cart(
                db_user.language,
                missing_amount,
                back_callback=origin_back_callback,
            ),
            token,
        ),
        parse_mode='HTML',
    )


async def return_to_saved_cart(callback: types.CallbackQuery, state: FSMContext, db_user: User, db: AsyncSession):
    # Получаем данные корзины из Redis
    cart_data = await user_cart_service.get_user_cart(db_user.id)

    if not cart_data:
        await callback.answer('❌ Сохраненная корзина не найдена', show_alert=True)
        return

    texts = get_texts(db_user.language)

    # Проверяем режим корзины - если это тарифная корзина, перенаправляем на соответствующий обработчик
    cart_mode = cart_data.get('cart_mode')
    if cart_mode in ('tariff_purchase', 'daily_tariff_purchase', 'extend') and cart_data.get('tariff_id'):
        from .tariff_purchase import return_to_saved_tariff_cart

        await return_to_saved_tariff_cart(callback, state, db_user, db, cart_data)
        return

    # Докупка трафика/устройств — не подписка: у такой корзины нет period_days,
    # и общая ветка ниже объявляла её «повреждённой» и удаляла.
    if cart_mode in ADDON_CART_MODES:
        from .addon_cart import resume_addon_cart_from_button

        await resume_addon_cart_from_button(callback, db_user, db, cart_data)
        return

    preserved_metadata_keys = {
        'saved_cart',
        'missing_amount',
        'return_to_cart',
        'user_id',
        'extend_entry_callback',
    }
    preserved_metadata = {key: cart_data[key] for key in preserved_metadata_keys if key in cart_data}

    prepared_cart_data = dict(cart_data)
    classic_extend_back_callback: str | None = None
    if cart_mode == 'extend':
        extend_entry_callback = normalize_extend_entry_callback(prepared_cart_data.get('extend_entry_callback'))
        prepared_cart_data['extend_entry_callback'] = extend_entry_callback
        classic_extend_back_callback = extend_back_callback(extend_entry_callback)

    if 'period_days' not in prepared_cart_data:
        await callback.answer('❌ Корзина повреждена. Оформите подписку заново.', show_alert=True)
        # Multi-tariff safe: try per-subscription deletion to avoid nuking other carts
        corrupted_sub_id = None
        try:
            raw = cart_data.get('subscription_id')
            if raw is not None:
                corrupted_sub_id = int(raw)
        except (TypeError, ValueError):
            pass

        if corrupted_sub_id is not None:
            await user_cart_service.delete_subscription_cart(db_user.id, corrupted_sub_id)
            global_cart = await user_cart_service.get_user_cart(db_user.id)
            if global_cart and global_cart.get('subscription_id') is not None:
                try:
                    if int(global_cart['subscription_id']) == corrupted_sub_id:
                        await user_cart_service.delete_global_cart_only(db_user.id)
                except (TypeError, ValueError):
                    pass
        else:
            # Cart corrupted beyond reading subscription_id -- global cleanup
            await user_cart_service.delete_user_cart(db_user.id)
        return

    if not settings.is_devices_selection_enabled():
        try:
            _, recalculated_data = await _prepare_subscription_summary(
                db_user,
                prepared_cart_data,
                texts,
            )
        except ValueError as recalculation_error:
            logger.error(
                'Не удалось пересчитать сохраненную корзину пользователя',
                telegram_id=db_user.telegram_id,
                recalculation_error=recalculation_error,
            )
            forced_limit = settings.get_disabled_mode_device_limit()
            if forced_limit is None:
                forced_limit = settings.DEFAULT_DEVICE_LIMIT
            prepared_cart_data['devices'] = forced_limit
            removed_devices_total = prepared_cart_data.pop('total_devices_price', 0) or 0
            if removed_devices_total:
                prepared_cart_data['total_price'] = max(
                    0,
                    prepared_cart_data.get('total_price', 0) - removed_devices_total,
                )
            prepared_cart_data.pop('devices_discount_percent', None)
            prepared_cart_data.pop('devices_discount_total', None)
            prepared_cart_data.pop('devices_discounted_price_per_month', None)
            prepared_cart_data.pop('devices_price_per_month', None)
        else:
            normalized_cart_data = dict(prepared_cart_data)
            normalized_cart_data.update(recalculated_data)

            for key, value in preserved_metadata.items():
                normalized_cart_data[key] = value

            prepared_cart_data = normalized_cart_data

        if prepared_cart_data != cart_data:
            await user_cart_service.save_user_cart(db_user.id, prepared_cart_data)

    total_price = prepared_cart_data.get('total_price', 0)

    if total_price > 0 and db_user.balance_kopeks < total_price:
        missing_amount = total_price - db_user.balance_kopeks
        insufficient_keyboard = bind_buttons(
            get_insufficient_balance_keyboard_with_cart(
                db_user.language,
                missing_amount,
                back_callback=classic_extend_back_callback,
            ),
            cart_data.get('checkout_id'),
        )
        insufficient_text = (
            f'❌ Все еще недостаточно средств\n\n'
            f'Требуется: {texts.format_price(total_price, round_kopeks=False)}\n'
            f'У вас: {texts.format_price(db_user.balance_kopeks, round_kopeks=False)}\n'
            f'Не хватает: {texts.format_price(missing_amount, round_kopeks=False)}'
        )

        if _message_needs_update(callback.message, insufficient_text, insufficient_keyboard):
            await callback.message.edit_text(
                insufficient_text,
                reply_markup=insufficient_keyboard,
            )
        else:
            await callback.answer('ℹ️ Пополните баланс, чтобы завершить оформление.')
        return

    countries = await _get_available_countries(db_user.promo_group_id)
    selected_countries_names = []

    period_display = format_period_description(prepared_cart_data['period_days'], db_user.language)

    # Проверяем наличие ключа 'countries' в данных корзины
    cart_countries = prepared_cart_data.get('countries', [])
    for country in countries:
        if country['uuid'] in cart_countries:
            selected_countries_names.append(country['name'])

    if settings.is_traffic_fixed():
        traffic_value = prepared_cart_data.get('traffic_gb')
        if traffic_value is None:
            traffic_value = prepared_cart_data.get('traffic_limit_gb')
        if traffic_value is None:
            traffic_value = settings.get_fixed_traffic_limit()
        traffic_display = 'Безлимитный' if traffic_value == 0 else f'{traffic_value} ГБ'
    else:
        traffic_value = prepared_cart_data.get('traffic_gb')
        if traffic_value is None:
            traffic_value = prepared_cart_data.get('traffic_limit_gb', 0)
        traffic_display = 'Безлимитный' if traffic_value == 0 else f'{traffic_value} ГБ'

    summary_lines = [
        '🛒 Восстановленная корзина',
        '',
        f'📅 Период: {period_display}',
        f'📊 Трафик: {traffic_display}',
        f'🌍 Страны: {", ".join(selected_countries_names)}',
    ]

    if settings.is_devices_selection_enabled():
        devices_value = prepared_cart_data.get('devices')
        if devices_value is None:
            devices_value = prepared_cart_data.get('device_limit')
        if devices_value is not None:
            summary_lines.append(f'📱 Устройства: {devices_value}')

    summary_lines.extend(
        [
            '',
            f'💎 Общая стоимость: {texts.format_price(total_price, round_kopeks=False)}',
            '',
            'Подтверждаете покупку?',
        ]
    )

    summary_text = '\n'.join(summary_lines)

    # Устанавливаем данные в FSM для продолжения процесса.  A resumed cart may
    # already carry its own provider checkout; keep that identity together with
    # the token so the confirm handler does not have to search live carts.
    if prepared_cart_data.get('checkout_id'):
        prepared_cart_data['checkout_binding'] = checkout_screen_binding(
            prepared_cart_data, getattr(callback.message, 'message_id', None)
        )
    await state.set_data(prepared_cart_data)
    await state.set_state(SubscriptionStates.confirming_purchase)

    confirm_keyboard = get_subscription_confirm_keyboard_with_cart(
        db_user.language,
        back_callback=classic_extend_back_callback or 'subscription_config_back',
    )

    if _message_needs_update(callback.message, summary_text, confirm_keyboard):
        await callback.message.edit_text(summary_text, reply_markup=confirm_keyboard, parse_mode='HTML')

    await callback.answer('✅ Корзина восстановлена!')


async def handle_extend_subscription(
    callback: types.CallbackQuery,
    db_user: User,
    db: AsyncSession,
    state: FSMContext = None,
    *,
    target_subscription: Subscription | None = None,
    entry_callback: str | None = None,
):
    # Проверяем, доступно ли сообщение для редактирования
    if isinstance(callback.message, InaccessibleMessage):
        await callback.answer()
        return

    texts = get_texts(db_user.language)
    if entry_callback is not None:
        entry_callback = normalize_extend_entry_callback(entry_callback)
    else:
        entry_callback = resolve_extend_entry_callback(getattr(callback, 'data', None))
    back_callback = extend_back_callback(entry_callback)

    def _no_paid_tariff_keyboard() -> types.InlineKeyboardMarkup:
        rows = [
            [types.InlineKeyboardButton(text=texts.MENU_BUY_SUBSCRIPTION, callback_data='menu_buy')],
        ]
        if entry_callback == MAIN_MENU_SUBSCRIPTION_EXTEND_CALLBACK:
            rows.append([types.InlineKeyboardButton(text=texts.BACK, callback_data=back_callback)])
        else:
            rows.append(
                [
                    types.InlineKeyboardButton(
                        text=texts.t('WEBHOOK_CLOSE_BUTTON', '✖️ Закрыть'),
                        callback_data='webhook:close',
                    )
                ]
            )
        return types.InlineKeyboardMarkup(inline_keyboard=rows)

    if target_subscription is not None:
        # Stale payment button: the route names the exact subscription whose
        # renewal screen was on that message.  Never resolve another one.
        subscription = target_subscription
    elif settings.is_multi_tariff_enabled():
        subscription, _sub_id = await _resolve_subscription(callback, db_user, db, state)
        if subscription is None:
            return
    else:
        subscription = db_user.subscription

    if not subscription:
        if entry_callback == MAIN_MENU_SUBSCRIPTION_EXTEND_CALLBACK:
            no_subscription_text = (
                f'<b>{texts.t("SUBSCRIPTION_NONE", "❌ Нет активной подписки")}</b>\n\n'
                'Оформите подписку, чтобы начать пользоваться VPN.'
            )
        else:
            no_subscription_text = (
                '🎯 <b>Пробный период заканчивается</b>\n\n'
                'Чтобы продолжить пользоваться VPN, выберите подходящий тариф.'
            )
        await callback.message.edit_text(
            no_subscription_text,
            reply_markup=_no_paid_tariff_keyboard(),
            parse_mode='HTML',
        )
        await callback.answer()
        return

    # Триальная подписка с тарифом — направляем на покупку этого тарифа
    if subscription.is_trial:
        if subscription.tariff_id and settings.is_tariffs_mode():
            from .tariff_purchase import show_tariff_extend

            await show_tariff_extend(
                callback,
                db_user,
                db,
                subscription_id=subscription.id,
                state=state,
                entry_callback=entry_callback,
            )
            return
        # Триал без тарифа — предлагаем выбрать
        await callback.message.edit_text(
            '🎯 <b>Пробный период заканчивается</b>\n\nЧтобы продолжить пользоваться VPN, выберите подходящий тариф.',
            reply_markup=_no_paid_tariff_keyboard(),
            parse_mode='HTML',
        )
        await callback.answer()
        return

    # Подписка с тарифом — всегда используем тарифный flow,
    # даже если бот в классическом режиме (подписка могла быть куплена через кабинет)
    if subscription.tariff_id:
        # Проверяем, суточный ли тариф — у суточных нет period_prices, продление через resume
        from app.database.crud.tariff import get_tariff_by_id

        tariff = await get_tariff_by_id(db, subscription.tariff_id)
        if tariff and getattr(tariff, 'is_daily', False):
            # Суточный тариф: перенаправляем на страницу подписки (там кнопка «Возобновить»)
            await show_subscription_info(callback, db_user, db)
            return

        if tariff:
            # У подписки есть тариф - перенаправляем на продление по тарифу
            from .tariff_purchase import show_tariff_extend

            await show_tariff_extend(
                callback,
                db_user,
                db,
                subscription_id=subscription.id,
                state=state,
                entry_callback=entry_callback,
            )
            return

    if settings.is_tariffs_mode():
        # У подписки нет тарифа, но режим тарифов включён - предлагаем выбрать тариф
        await callback.message.edit_text(
            '📦 <b>Выберите тариф для продления</b>\n\n'
            'Ваша текущая подписка была создана до введения тарифов.\n'
            'Для продления необходимо выбрать один из доступных тарифов.\n\n'
            '⚠️ Ваша текущая подписка продолжит действовать до окончания срока.',
            reply_markup=types.InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        types.InlineKeyboardButton(
                            text=texts.t('MOVE_TO_TARIFF_BUTTON', '📦 Перейти на тариф'),
                            callback_data='tariff_switch',
                        )
                    ],
                    [types.InlineKeyboardButton(text=texts.BACK, callback_data=back_callback)],
                ]
            ),
            parse_mode='HTML',
        )
        await callback.answer()
        return

    from app.services.pricing_engine import pricing_engine

    available_periods = settings.get_available_renewal_periods()
    renewal_prices = {}
    promo_offer_percent = _get_promo_offer_discount_percent(db_user)

    for days in available_periods:
        try:
            pricing = await pricing_engine.calculate_renewal_price(
                db,
                subscription,
                days,
                user=db_user,
            )

            # original = price before ALL discounts, final = price with all discounts
            total_original_price = pricing.original_total

            # Пропускаем периоды с нулевой ценой (если оригинальная цена тоже 0 — не настроен)
            if pricing.final_total <= 0 and pricing.original_total <= 0:
                continue

            renewal_prices[days] = {
                'final': pricing.final_total,
                'original': total_original_price,
            }

        except Exception as e:
            logger.error('Ошибка расчета цены для периода', days=days, error=e)
            continue

    if not renewal_prices:
        await callback.answer('⚠ Нет доступных периодов для продления', show_alert=True)
        return

    prices_text = ''

    for days in available_periods:
        if days not in renewal_prices:
            continue

        price_info = renewal_prices[days]

        if isinstance(price_info, dict):
            final_price = price_info.get('final')
            if final_price is None:
                final_price = price_info.get('original', 0)
            original_price = price_info.get('original', final_price)
        else:
            final_price = price_info
            original_price = final_price

        period_display = format_period_description(days, db_user.language)

        # Calculate discount percentage for PriceInfo
        discount_percent = 0
        if original_price > final_price and original_price > 0:
            discount_percent = ((original_price - final_price) * 100) // original_price

        # Create PriceInfo and format text using unified system
        price_info_obj = PriceInfo(
            base_price=original_price, final_price=final_price, discount_percent=discount_percent
        )

        prices_text += (
            format_price_text(
                period_label=period_display,
                price_info=price_info_obj,
                format_price_func=lambda value: texts.format_price(value, round_kopeks=False),
            )
            + '\n'
        )

    promo_discounts_text = await _build_promo_group_discount_text(
        db_user,
        available_periods,
        texts=texts,
    )

    renewal_lines = [
        '⏰ Продление подписки',
        '',
        f'Осталось: {format_time_left(texts, subscription.end_date)}',
        '',
        '<b>Ваша текущая конфигурация:</b>',
        f'🌍 Серверов: {len(subscription.connected_squads or [])}',
        f'📊 Трафик: {texts.format_traffic(subscription.traffic_limit_gb)}',
    ]

    if settings.is_devices_selection_enabled():
        renewal_lines.append(f'📱 Устройств: {Texts.format_device_limit(subscription.device_limit)}')

    renewal_lines.extend(
        [
            '',
            '<b>Выберите период продления:</b>',
            prices_text.rstrip(),
            '',
        ]
    )

    message_text = '\n'.join(renewal_lines)

    if promo_discounts_text:
        message_text += f'{promo_discounts_text}\n\n'

    promo_offer_hint = await _get_promo_offer_hint(
        db,
        db_user,
        texts,
        promo_offer_percent,
    )
    if promo_offer_hint:
        message_text += f'{promo_offer_hint}\n\n'

    message_text += '💡 <i>Цена включает все ваши текущие серверы и настройки</i>'

    await callback.message.edit_text(
        message_text,
        reply_markup=get_extend_subscription_keyboard_with_prices(
            db_user.language,
            renewal_prices,
            back_callback=back_callback,
            entry_callback=entry_callback,
        ),
        parse_mode='HTML',
    )

    await callback.answer()


async def confirm_extend_subscription(
    callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext = None
):
    if not callback.data:
        await callback.answer('⚠ Ошибка данных', show_alert=True)
        return
    head, _, origin_token = callback.data.partition(':')
    if not head.startswith('extend_period_'):
        await callback.answer('⚠ Ошибка данных', show_alert=True)
        return
    try:
        days = int(head.removeprefix('extend_period_'))
    except ValueError:
        await callback.answer('⚠ Ошибка данных', show_alert=True)
        return
    entry_callback = normalize_extend_entry_callback(origin_token.split(':')[0] if origin_token else None)
    back_callback = extend_back_callback(entry_callback)
    texts = get_texts(db_user.language)

    # Block classic subscription renewal when tariff mode is active
    if settings.is_tariffs_mode():
        await callback.answer(
            texts.t('TARIFF_MODE_RENEWAL_BLOCKED', '❌ Продление в этом режиме недоступно. Выберите тариф.'),
            show_alert=True,
        )
        return

    # Валидация что период доступен для продления
    available_renewal_periods = settings.get_available_renewal_periods()
    if days not in available_renewal_periods:
        await callback.answer(
            texts.t('RENEWAL_PERIOD_NOT_AVAILABLE', '❌ Этот период больше недоступен для продления'), show_alert=True
        )
        return

    if settings.is_multi_tariff_enabled():
        from app.database.crud.subscription import get_subscription_by_id_for_user

        _state_data = await state.get_data() if state else {}
        _fsm_sub_id = _state_data.get('active_subscription_id')
        if _fsm_sub_id:
            subscription = await get_subscription_by_id_for_user(db, _fsm_sub_id, db_user.id)
        else:
            # Multi-tariff without FSM state — cannot determine which subscription
            await callback.answer('Выберите подписку через "Мои подписки"', show_alert=True)
            return
    else:
        subscription = db_user.subscription

    if not subscription:
        await callback.answer('⚠ У вас нет активной подписки', show_alert=True)
        return

    from app.database.crud.user import lock_user_for_pricing
    from app.services.pricing_engine import pricing_engine
    from app.services.subscription_renewal_service import SubscriptionRenewalChargeError, SubscriptionRenewalService

    db_user = await lock_user_for_pricing(db, db_user.id)
    months_in_period = calculate_months_from_days(days)

    try:
        pricing = await pricing_engine.calculate_renewal_price(
            db,
            subscription,
            days,
            user=db_user,
        )
        price = pricing.final_total

        # Derive device_limit from subscription (same logic as engine)
        device_limit = subscription.device_limit
        if device_limit is None:
            device_limit = settings.DEFAULT_DEVICE_LIMIT

        # Derive renewal_traffic_gb for cart data
        renewal_traffic_gb = subscription.traffic_limit_gb

        # Promo offer discount info for downstream consume_promo_offer flag
        promo_offer_discount = pricing.promo_offer_discount
        offer_pct = pricing.breakdown.get('offer_discount_pct', 0)

        logger.info(
            '💰 Расчет продления подписки (PricingEngine)',
            subscription_id=subscription.id,
            days=days,
            months_in_period=months_in_period,
            base_price=pricing.base_price,
            servers_price=pricing.servers_price,
            traffic_price=pricing.traffic_price,
            devices_price=pricing.devices_price,
            group_discount=pricing.promo_group_discount,
            offer_discount=pricing.promo_offer_discount,
            final_total=pricing.final_total,
        )
        logger.info('💎 ИТОГО: ₽', price=price / 100)

    except Exception as e:
        logger.error('⚠ ОШИБКА РАСЧЕТА ЦЕНЫ', error=e)
        await callback.answer('⚠ Ошибка расчета стоимости', show_alert=True)
        return

    if price > 0 and db_user.balance_kopeks < price:
        missing_kopeks = price - db_user.balance_kopeks
        required_text = texts.format_price(price, round_kopeks=False)
        message_text = texts.t(
            'ADDON_INSUFFICIENT_FUNDS_MESSAGE',
            (
                '⚠️ <b>Недостаточно средств</b>\n\n'
                'Стоимость услуги: {required}\n'
                'На балансе: {balance}\n'
                'Не хватает: {missing}\n\n'
                'Выберите способ пополнения. Сумма подставится автоматически.'
            ),
        ).format(
            required=required_text,
            balance=texts.format_price(db_user.balance_kopeks, round_kopeks=False),
            missing=texts.format_price(missing_kopeks, round_kopeks=False),
        )

        # Подготовим данные для сохранения в корзину
        cart_data = {
            'cart_mode': 'extend',
            'subscription_id': subscription.id,
            'period_days': days,
            'total_price': price,
            'user_id': db_user.id,
            'saved_cart': True,
            'missing_amount': missing_kopeks,
            'return_to_cart': True,
            'description': f'Продление подписки на {days} дней',
            'consume_promo_offer': bool(promo_offer_discount > 0),
            'device_limit': device_limit,
            'devices': device_limit,
            'traffic_limit_gb': renewal_traffic_gb,
            'traffic_gb': renewal_traffic_gb,
            'countries': list(subscription.connected_squads or []),
            'extend_entry_callback': entry_callback,
        }

        await _show_insufficient_checkout(
            callback,
            db_user,
            db,
            cart_data,
            missing_kopeks,
            message_text,
            resume_callback=None,
            state=state,
            back_callback=back_callback,
        )
        await callback.answer()
        return

    old_traffic_gb = subscription.traffic_limit_gb
    renewal_description = f'Продление подписки на {days} дней ({months_in_period} мес)'

    # A bound cart is one-shot: a provider invoice for the same checkout paid
    # after this manual renewal must only credit the balance, never extend twice.
    # The binding was captured when the shortage screen was rendered (FSM plus
    # a durable Redis offer record).  It is deliberately *not* looked up from
    # "whatever cart is live now": after a webhook consumed the cart that lookup
    # would return None and turn this stale callback into a second plain debit.
    state_data = await state.get_data() if state else {}
    expected_binding = {
        'action': 'extend',
        'subscription_id': subscription.id,
        'tariff_id': None,
        'period_days': days,
    }
    manual_token, checkout_busy = await _claim_screen_checkout(
        callback, db_user.id, state_data, expected_binding, renewal=True
    )
    if checkout_busy:
        await callback.answer(
            '⚠️ Этот заказ уже обрабатывается оплатой. Дождитесь результата.',
            show_alert=True,
        )
        return

    try:
        renewal_service = SubscriptionRenewalService()
        result = await renewal_service.finalize(
            db,
            db_user,
            subscription,
            pricing,
            description=renewal_description,
            payment_method=PaymentMethod.BALANCE,
        )
    except SubscriptionRenewalChargeError as error:
        # ``charged`` is set when the debit was committed and the refund could
        # not be completed; releasing the claim then would allow a double debit.
        if not getattr(error, 'charged', False):
            await release_manual_checkout(db_user.id, manual_token)
        else:
            logger.critical(
                'Продление списало средства, но не завершилось — claim оставлен',
                user_id=db_user.id,
                error=error,
            )
        await callback.answer('⚠ Ошибка списания средств', show_alert=True)
        return
    except Exception as e:
        # The service may have committed the debit before raising.  Releasing
        # the claim here would let a late provider payment extend the same
        # period a second time, so keep it claimed (provider sees DONE/busy).
        logger.error('⚠ КРИТИЧЕСКАЯ ОШИБКА ПРОДЛЕНИЯ', error=e)
        await callback.message.edit_text(
            '⚠ Произошла ошибка при продлении подписки. Проверьте статус подписки '
            'в разделе «Моя подписка» и не оплачивайте заказ повторно.',
            reply_markup=get_back_keyboard(db_user.language, callback_data=back_callback),
        )
        await callback.answer()
        return

    await finish_manual_checkout(db_user.id, manual_token)

    refreshed_end_date = result.subscription.end_date
    await db.refresh(db_user)

    success_message = (
        '✅ Подписка успешно продлена!\n\n'
        f'⏰ Добавлено: {days} дней\n'
        f'Действует до: {format_local_datetime(refreshed_end_date, "%d.%m.%Y %H:%M")}\n\n'
        f'💰 Списано: {texts.format_price(price, round_kopeks=False)}'
    )

    # Добавляем уведомление о сбросе трафика
    if settings.is_traffic_fixed() and result.subscription.traffic_limit_gb != old_traffic_gb:
        fixed_limit = settings.get_fixed_traffic_limit()
        success_message += f'\n\n📊 Трафик сброшен до {fixed_limit} ГБ'

    if promo_offer_discount > 0:
        success_message += (
            f' (включая доп. скидку {offer_pct}%: -{texts.format_price(promo_offer_discount, round_kopeks=False)})'
        )

    await callback.message.edit_text(
        success_message,
        reply_markup=get_back_keyboard(db_user.language, callback_data=back_callback),
    )

    logger.info(
        '✅ Пользователь продлил подписку на дней за ₽',
        telegram_id=db_user.telegram_id,
        days=days,
        price=price / 100,
    )

    await callback.answer()


async def select_period(callback: types.CallbackQuery, state: FSMContext, db_user: User, db: AsyncSession):
    try:
        period_days = int(callback.data.split('_')[1])
    except (AttributeError, IndexError, ValueError):
        await callback.answer()
        return

    await _select_classic_period(callback, state, db_user, db, period_days)


async def resume_stale_classic_period(
    callback: types.CallbackQuery,
    state: FSMContext,
    db_user: User,
    db: AsyncSession,
):
    """Explicit period choice on the read-only screen of an expired order.

    The stale tap itself wrote neither the FSM nor the cart of another live
    order.  Only this explicit choice starts a fresh classic checkout; from here
    on that flow is the user's current one and may bind the FSM.
    """
    try:
        period_days = int(callback.data.split('_', 2)[2])
    except (AttributeError, IndexError, ValueError):
        await callback.answer()
        return

    texts = get_texts(db_user.language)
    if period_days not in settings.get_available_subscription_periods():
        # Validate before touching the FSM: a forged/broken callback must not
        # end another live order's prompt.
        await callback.answer(texts.t('PERIOD_NOT_AVAILABLE', '❌ Этот период больше недоступен'), show_alert=True)
        return

    if not await _classic_days_are_available(db_user, db):
        # The old screen predates tariffs mode (or a tariff-bound subscription).
        # Follow the current routing read-only: no FSM write.  Answer once here;
        # the reused screens may answer internally, so render through the quiet
        # proxy (some early returns, e.g. a daily tarif with enough balance, do
        # not answer at all).
        await callback.answer()
        await start_subscription_purchase(
            _QuietCallback(callback),
            state,
            db_user,
            db,
            allow_new_message=False,
            create_checkout=False,
            bind_state=False,
        )
        return

    await state.set_data(_initial_classic_purchase_data(db_user))
    await state.set_state(SubscriptionStates.selecting_period)
    await _select_classic_period(callback, state, db_user, db, period_days)


async def _select_classic_period(
    callback: types.CallbackQuery,
    state: FSMContext,
    db_user: User,
    db: AsyncSession,
    period_days: int,
):
    texts = get_texts(db_user.language)

    # Валидация что период доступен
    available_periods = settings.get_available_subscription_periods()
    if period_days not in available_periods:
        await callback.answer(texts.t('PERIOD_NOT_AVAILABLE', '❌ Этот период больше недоступен'), show_alert=True)
        return

    data = await state.get_data()
    data['period_days'] = period_days

    if settings.is_traffic_fixed():
        data['traffic_gb'] = settings.get_fixed_traffic_limit()

    # Вычисляем промежуточную цену через PricingEngine (countries/devices ещё не выбраны)
    pricing_result = await pricing_engine.calculate_classic_new_subscription_price(
        db,
        period_days,
        list(data.get('countries', [])),
        data.get('traffic_gb', 0) or 0,
        data.get('devices', settings.DEFAULT_DEVICE_LIMIT),
        user=db_user,
    )
    data['total_price'] = pricing_result.final_total

    await state.set_data(data)

    if settings.is_traffic_selectable():
        available_packages = [pkg for pkg in settings.get_traffic_packages() if pkg['enabled']]

        if not available_packages:
            await callback.answer('⚠️ Пакеты трафика не настроены', show_alert=True)
            return

        await callback.message.edit_text(
            texts.SELECT_TRAFFIC, reply_markup=get_traffic_packages_keyboard(db_user.language)
        )
        await state.set_state(SubscriptionStates.selecting_traffic)
        await callback.answer()
        return

    if await _should_show_countries_management(db_user):
        countries = await _get_available_countries(db_user.promo_group_id)
        # Автоматически предвыбираем бесплатные серверы
        preselected = _get_preselected_free_countries(countries)
        data['countries'] = preselected
        await state.set_data(data)
        # Формируем текст с описаниями сквадов
        selection_text = _build_countries_selection_text(countries, texts.SELECT_COUNTRIES)
        await callback.message.edit_text(
            selection_text,
            reply_markup=get_countries_keyboard(countries, preselected, db_user.language),
            parse_mode='HTML',
        )
        await state.set_state(SubscriptionStates.selecting_countries)
        await callback.answer()
        return

    countries = await _get_available_countries(db_user.promo_group_id)
    available_countries = [c for c in countries if c.get('is_available', True)]
    data['countries'] = [available_countries[0]['uuid']] if available_countries else []
    await state.set_data(data)

    if settings.is_devices_selection_enabled():
        selected_devices = data.get('devices', settings.DEFAULT_DEVICE_LIMIT)

        await callback.message.edit_text(
            texts.SELECT_DEVICES, reply_markup=get_devices_keyboard(selected_devices, db_user.language)
        )
        await state.set_state(SubscriptionStates.selecting_devices)
        await callback.answer()
        return

    if await present_subscription_summary(callback, state, db_user, texts):
        await callback.answer()


async def select_devices(callback: types.CallbackQuery, state: FSMContext, db_user: User, db: AsyncSession):
    texts = get_texts(db_user.language)

    if not settings.is_devices_selection_enabled():
        await callback.answer(
            texts.t('DEVICES_SELECTION_DISABLED', '⚠️ Выбор количества устройств недоступен'),
            show_alert=True,
        )
        return

    if not callback.data.startswith('devices_') or callback.data == 'devices_continue':
        await callback.answer(texts.t('DEVICES_INVALID_REQUEST', '❌ Некорректный запрос'), show_alert=True)
        return

    try:
        devices = int(callback.data.split('_')[1])
    except (ValueError, IndexError):
        await callback.answer(texts.t('DEVICES_INVALID_COUNT', '❌ Некорректное количество устройств'), show_alert=True)
        return

    data = await state.get_data()

    period_days = data.get('period_days')
    if not period_days:
        await callback.answer(
            texts.t('PERIOD_NOT_AVAILABLE', '❌ Период больше недоступен, начните заново'), show_alert=True
        )
        return

    previous_devices = data.get('devices', settings.DEFAULT_DEVICE_LIMIT)

    data['devices'] = devices

    # Вычисляем цену через PricingEngine с актуальными FSM-данными
    pricing_result = await pricing_engine.calculate_classic_new_subscription_price(
        db,
        period_days,
        list(data.get('countries', [])),
        data.get('traffic_gb', 0) or 0,
        devices,
        user=db_user,
    )
    data['total_price'] = pricing_result.final_total
    await state.set_data(data)

    if devices != previous_devices:
        try:
            await callback.message.edit_reply_markup(reply_markup=get_devices_keyboard(devices, db_user.language))
        except TelegramBadRequest as error:
            if 'message is not modified' in str(error).lower():
                logger.debug('ℹ️ Пропускаем обновление клавиатуры устройств: содержимое не изменилось')
            else:
                raise

    await callback.answer()


async def devices_continue(callback: types.CallbackQuery, state: FSMContext, db_user: User, db: AsyncSession):
    if callback.data != 'devices_continue':
        await callback.answer('⚠️ Некорректный запрос', show_alert=True)
        return

    if await present_subscription_summary(callback, state, db_user):
        await callback.answer()


async def _refund_failed_purchase(
    db: AsyncSession,
    db_user: User,
    amount_kopeks: int,
    reason: str,
    *,
    promo_state: tuple[int, str | None, datetime | None] | None = None,
    user_id: int | None = None,
) -> bool:
    """Вернуть списанные деньги и восстановить сожжённый promo offer.

    ``promo_state`` — снятые до списания ``(percent, source, expires_at)``.
    Возврат и восстановление промо коммитятся одной транзакцией.

    ``user_id`` обязателен для вызовов ПОСЛЕ ``db.rollback()``: там ORM-объект
    протух, и обращение к ``db_user.id`` в async-сессии падает с MissingGreenlet.
    Пользователь перечитывается по id уже в чистой транзакции.
    """
    if amount_kopeks <= 0 and not promo_state:
        return True
    target_user_id = user_id if user_id is not None else db_user.id
    try:
        from sqlalchemy import inspect as sa_inspect

        from app.database.crud.user import add_user_balance

        refund_user = db_user
        # После rollback ORM-объект протухает: перечитываем его по id в чистой
        # транзакции. Обычный/duck-typed объект используем как есть.
        user_state = sa_inspect(db_user, raiseerr=False)
        if user_state is not None and user_state.expired:
            refund_user = await db.get(User, target_user_id)
            if refund_user is None:
                raise RuntimeError(f'user {target_user_id} not found for refund')

        refunded = True
        if amount_kopeks > 0:
            refunded = await add_user_balance(
                db,
                refund_user,
                amount_kopeks,
                reason,
                create_transaction=True,
                transaction_type=TransactionType.REFUND,
                commit=False,
            )
        if not refunded:
            from app.handlers.subscription.tariff_purchase import _persist_failed_refund

            await _persist_failed_refund(
                user_id=target_user_id,
                amount_kopeks=amount_kopeks,
                reason=f'{reason} (add_user_balance returned False)',
                error=Exception('add_user_balance returned False'),
            )
        if promo_state is not None:
            percent, source, expires = promo_state
            if percent > 0:
                refund_user.promo_offer_discount_percent = percent
                refund_user.promo_offer_discount_source = source
                refund_user.promo_offer_discount_expires_at = expires
        await db.commit()
        return bool(refunded)
    except Exception as refund_error:
        logger.critical(
            'CRITICAL: не удалось вернуть средства после неудачной покупки',
            user_id=target_user_id,
            amount_kopeks=amount_kopeks,
            reason=reason,
            refund_error=refund_error,
        )
        try:
            from app.handlers.subscription.tariff_purchase import _persist_failed_refund

            await _persist_failed_refund(
                user_id=target_user_id,
                amount_kopeks=amount_kopeks,
                reason=reason,
                error=refund_error,
            )
        except Exception:
            pass
        return False


async def _supports_missing_topup_amount(db, db_user, missing_kopeks: int) -> bool:
    """Whether at least one visible provider accepts the exact shortage."""
    from app.handlers.balance.main import _get_method_limits_map

    method_ids = [
        data[len('topup_') :]
        for row in get_payment_methods_keyboard(0, db_user.language).inline_keyboard
        for button in row
        if (data := (button.callback_data or '')).startswith('topup_') and data != 'topup_support'
    ]
    try:
        limits = await _get_method_limits_map(db, method_ids)
    except Exception:
        # The provider limits are a UI refinement, not the order guard.  If the
        # config query is unavailable, keep the ordinary method screen instead
        # of turning a top-up into an error.
        logger.warning('Не удалось получить лимиты способов оплаты', exc_info=True)
        return True
    return bool(limits) and any(low <= missing_kopeks <= high for low, high in limits.values())


async def _show_insufficient_checkout(
    callback: types.CallbackQuery,
    db_user: User,
    db: AsyncSession,
    cart_data: dict,
    missing_kopeks: int,
    message_text: str,
    *,
    resume_callback: str | None,
    state: FSMContext | None = None,
    back_callback: str | None = None,
) -> None:
    """Save the confirmed cart and open a bound top-up screen.

    A Redis failure must not silently present an ordinary payment screen: that
    payment would credit the balance without ever binding the purchase.
    When the explicit-checkout switch is off, the order is deliberately not
    bound and the user gets the ordinary deposit screen instead.
    """
    if not settings.is_subscription_auto_checkout_enabled():
        # Ordinary deposit screen, but with the same amount/provider check as
        # the bound path: a shortage below the only provider's minimum must
        # open the quick-sum entry instead of a button that will be rejected.
        from app.handlers.balance.main import _show_amount_select_screen

        await clear_checkout_state(state, finish_input=True)
        if not await _supports_missing_topup_amount(db, db_user, missing_kopeks):
            shown = await _show_amount_select_screen(
                callback.message,
                db_user,
                db,
                None,
                back_callback=back_callback or 'menu_subscription',
            )
            if shown and state is not None:
                await state.set_state(BalanceStates.waiting_for_amount)
                await state.update_data(
                    awaiting_topup_amount=True,
                    payment_method=None,
                    checkout_token=None,
                )
            return
        await callback.message.edit_text(
            message_text,
            reply_markup=get_insufficient_balance_keyboard(
                db_user.language,
                resume_callback=resume_callback,
                amount_kopeks=missing_kopeks,
                back_callback=back_callback,
            ),
            parse_mode='HTML',
        )
        return

    token = await save_checkout(db_user.id, cart_data, message_id=getattr(callback.message, 'message_id', None))
    if not token:
        await callback.message.edit_text(
            '⚠️ Не удалось сохранить заказ для оплаты. Попробуйте ещё раз через минуту.',
            reply_markup=get_back_keyboard(db_user.language, callback_data=back_callback or 'back_to_menu'),
            parse_mode='HTML',
        )
        return

    # The screen itself becomes the durable owner of this order.  A later
    # callback may arrive after the provider consumed the cart (and after the
    # FSM was cleared); the stored binding still resolves the exact checkout,
    # so it can never masquerade as a fresh plain balance purchase.
    if state is not None:
        await state.update_data(
            checkout_id=token,
            checkout_binding=checkout_screen_binding(cart_data, getattr(callback.message, 'message_id', None)),
        )

    from app.handlers.balance.main import _show_amount_select_screen

    supports_missing = await _supports_missing_topup_amount(db, db_user, missing_kopeks)

    if not supports_missing:
        # Tiny shortage (e.g. 0.99 ₽) has no valid provider amount: show quick
        # sums instead of a method list that would reject the amount.
        shown = await _show_amount_select_screen(
            callback.message,
            db_user,
            db,
            token,
            back_callback=back_callback or 'menu_subscription',
        )
        if shown and state is not None:
            # The amount screen is also the manual-entry prompt: remember the
            # token so a typed amount stays bound to this checkout instead of
            # becoming a plain top-up.
            await state.set_state(BalanceStates.waiting_for_amount)
            await state.update_data(
                awaiting_topup_amount=True,
                payment_method=None,
                checkout_token=token,
            )
        return

    await callback.message.edit_text(
        message_text,
        reply_markup=bind_buttons(
            get_insufficient_balance_keyboard(
                db_user.language,
                resume_callback=resume_callback,
                amount_kopeks=missing_kopeks,
                has_saved_cart=True,
                back_callback=back_callback,
            ),
            token,
        ),
        parse_mode='HTML',
    )


async def confirm_purchase(callback: types.CallbackQuery, state: FSMContext, db_user: User, db: AsyncSession):
    # Проверка ограничения на покупку/продление подписки
    if getattr(db_user, 'restriction_subscription', False):
        reason = html.escape(getattr(db_user, 'restriction_reason', None) or 'Действие ограничено администратором')
        texts = get_texts(db_user.language)
        support_url = settings.get_support_contact_url()
        keyboard = []
        if support_url:
            keyboard.append([types.InlineKeyboardButton(text='🆘 Обжаловать', url=support_url)])
        keyboard.append([types.InlineKeyboardButton(text=texts.BACK, callback_data='subscription')])

        await callback.message.edit_text(
            f'🚫 <b>Покупка/продление подписки ограничено</b>\n\n{reason}\n\n'
            'Если вы считаете это ошибкой, вы можете обжаловать решение.',
            reply_markup=types.InlineKeyboardMarkup(inline_keyboard=keyboard),
        )
        await callback.answer()
        return

    data = await state.get_data()
    texts = get_texts(db_user.language)
    # Снимаем до возможного rollback: после него ORM-объект протухает.
    purchase_user_id = db_user.id
    purchase_user_language = db_user.language
    extend_origin_present = bool(data.get('cart_mode') == 'extend' or data.get('extend_entry_callback'))
    extend_back = (
        extend_back_callback(normalize_extend_entry_callback(data.get('extend_entry_callback')))
        if extend_origin_present
        else None
    )
    default_back_callback = extend_back or 'back_to_menu'

    await save_subscription_checkout_draft(db_user.id, dict(data))
    resume_callback = 'subscription_resume_checkout' if should_offer_checkout_resume(db_user, True) else None

    period_days = data.get('period_days')
    if period_days is None:
        await callback.message.edit_text(
            texts.t('SUBSCRIPTION_PURCHASE_ERROR', 'Ошибка при оформлении подписки. Попробуйте начать сначала.'),
            reply_markup=get_back_keyboard(db_user.language, callback_data=default_back_callback),
        )
        await callback.answer()
        return

    # --- Resolve device limit (needed for PricingEngine and subscription creation) ---
    devices_selection_enabled = settings.is_devices_selection_enabled()
    forced_disabled_limit: int | None = None
    if devices_selection_enabled:
        # Для extend-корзины ключ может быть 'device_limit' вместо 'devices'
        devices_selected = data.get('devices')
        if devices_selected is None:
            devices_selected = data.get('device_limit')
        if devices_selected is None:
            devices_selected = settings.DEFAULT_DEVICE_LIMIT
    else:
        forced_disabled_limit = settings.get_disabled_mode_device_limit()
        if forced_disabled_limit is None:
            devices_selected = settings.DEFAULT_DEVICE_LIMIT
        else:
            devices_selected = forced_disabled_limit

    # --- Resolve traffic ---
    if settings.is_traffic_fixed():
        final_traffic_gb = settings.get_fixed_traffic_limit()
    else:
        final_traffic_gb = data.get('final_traffic_gb', data.get('traffic_gb', 0))

    # --- Resolve connected squads ---
    connected_squads = list(data.get('countries', []))

    cached_total_price = data.get('total_price', 0)

    # Lock user BEFORE promo-offer read to prevent TOCTOU
    from app.database.crud.user import lock_user_for_pricing

    db_user = await lock_user_for_pricing(db, db_user.id)

    # --- Delegate pricing to PricingEngine ---
    from app.services.pricing_engine import PricingEngine, pricing_engine

    pricing_result = await pricing_engine.calculate_classic_new_subscription_price(
        db,
        period_days,
        connected_squads,
        final_traffic_gb,
        devices_selected,
        user=db_user,
    )
    details = PricingEngine.classic_pricing_to_purchase_details(pricing_result)

    final_price = pricing_result.final_total
    server_prices = details['servers_individual_prices']
    months_in_period = details['months_in_period']
    promo_offer_discount_value = pricing_result.promo_offer_discount
    promo_offer_discount_percent = pricing_result.breakdown.get('offer_discount_pct', 0)

    # --- Price validation: block if price increased significantly vs cached FSM price ---
    price_difference = final_price - cached_total_price
    if price_difference > 0:
        max_allowed_increase = max(500, int(final_price * 0.05))  # 5% или минимум 5₽
        if price_difference > max_allowed_increase:
            logger.error(
                'Цена выросла для пользователя кэш=₽, пересчет=₽, разница=+₽ (>₽). Покупка заблокирована.',
                telegram_id=db_user.telegram_id,
                cached_total_price=cached_total_price / 100,
                final_price=final_price / 100,
                price_difference=price_difference / 100,
                max_allowed_increase=max_allowed_increase / 100,
            )
            await callback.answer('Цена изменилась. Пожалуйста, начните оформление заново.', show_alert=True)
            return
        if price_difference > 100:  # допуск 1₽
            logger.warning(
                'Небольшой рост цены для пользователя кэш=₽, пересчет=₽. Используем пересчитанную цену.',
                telegram_id=db_user.telegram_id,
                cached_total_price=cached_total_price / 100,
                final_price=final_price / 100,
            )
    elif price_difference < -100:  # цена снизилась более чем на 1₽
        logger.info(
            'Цена снизилась для пользователя кэш=₽, пересчет=₽. Применяем новую цену.',
            telegram_id=db_user.telegram_id,
            cached_total_price=cached_total_price / 100,
            final_price=final_price / 100,
        )

    # --- Logging ---
    base_price_original = details['base_price_original']
    base_price = details['base_price']
    base_discount_total = details['base_discount_total']
    base_discount_percent = details['base_discount_percent']

    logger.info('Расчет покупки подписки на дней ( мес)', data=data['period_days'], months_in_period=months_in_period)
    base_log = f'   Период: {base_price_original / 100}₽'
    if base_discount_total and base_discount_total > 0:
        base_log += f' → {base_price / 100}₽ (скидка {base_discount_percent}%: -{base_discount_total / 100}₽)'
    logger.info(base_log)
    if details['total_traffic_price'] > 0:
        traffic_msg = (
            f'   Трафик: {details["traffic_price_per_month"] / 100}₽/мес'
            f' × {months_in_period} = {details["total_traffic_price"] / 100}₽'
        )
        if details['traffic_discount_total'] > 0:
            traffic_msg += (
                f' (скидка {details["traffic_discount_percent"]}%: -{details["traffic_discount_total"] / 100}₽)'
            )
        logger.info(traffic_msg)
    if details['total_servers_price'] > 0:
        servers_msg = (
            f'   Серверы: {details["servers_price_per_month"] / 100}₽/мес'
            f' × {months_in_period} = {details["total_servers_price"] / 100}₽'
        )
        if details['servers_discount_total'] > 0:
            servers_msg += (
                f' (скидка {details["servers_discount_percent"]}%: -{details["servers_discount_total"] / 100}₽)'
            )
        logger.info(servers_msg)
    if details['total_devices_price'] > 0:
        devices_msg = (
            f'   Устройства: {details["devices_price_per_month"] / 100}₽/мес'
            f' × {months_in_period} = {details["total_devices_price"] / 100}₽'
        )
        if details['devices_discount_total'] > 0:
            devices_msg += (
                f' (скидка {details["devices_discount_percent"]}%: -{details["devices_discount_total"] / 100}₽)'
            )
        logger.info(devices_msg)
    if promo_offer_discount_value > 0:
        logger.info(
            'Промо-предложение: -₽ (%)',
            promo_offer_discount_value=promo_offer_discount_value / 100,
            promo_offer_discount_percent=promo_offer_discount_percent,
        )
    logger.info('ИТОГО: ₽', final_price=final_price / 100)

    if final_price > 0 and db_user.balance_kopeks < final_price:
        missing_kopeks = final_price - db_user.balance_kopeks
        message_text = texts.t(
            'ADDON_INSUFFICIENT_FUNDS_MESSAGE',
            (
                '⚠️ <b>Недостаточно средств</b>\n\n'
                'Стоимость услуги: {required}\n'
                'На балансе: {balance}\n'
                'Не хватает: {missing}\n\n'
                'Выберите способ пополнения. Сумма подставится автоматически.'
            ),
        ).format(
            required=texts.format_price(final_price, round_kopeks=False),
            balance=texts.format_price(db_user.balance_kopeks, round_kopeks=False),
            missing=texts.format_price(missing_kopeks, round_kopeks=False),
        )

        # Сохраняем подтверждённые значения, а не сырой FSM: иначе после
        # оплаты можно купить другой набор устройств/трафика/стран.
        cart_data = {
            **data,
            'saved_cart': True,
            'missing_amount': missing_kopeks,
            'return_to_cart': False,
            'user_id': db_user.id,
            'period_days': period_days,
            'devices': devices_selected,
            'device_limit': devices_selected,
            'final_traffic_gb': final_traffic_gb,
            'traffic_gb': final_traffic_gb,
            'countries': list(connected_squads),
            'total_price': final_price,
        }
        await _show_insufficient_checkout(
            callback,
            db_user,
            db,
            cart_data,
            missing_kopeks,
            message_text,
            resume_callback=resume_callback,
            state=state,
            back_callback=extend_back,
        )
        await callback.answer()
        return

    purchase_completed = False
    balance_charged = False
    purchase_persisted = False
    refund_ok = True
    saved_promo_percent = (
        int(getattr(db_user, 'promo_offer_discount_percent', 0) or 0) if promo_offer_discount_value > 0 else 0
    )
    saved_promo_source = getattr(db_user, 'promo_offer_discount_source', None) if saved_promo_percent else None
    saved_promo_expires = getattr(db_user, 'promo_offer_discount_expires_at', None) if saved_promo_percent else None
    promo_state = (saved_promo_percent, saved_promo_source, saved_promo_expires) if saved_promo_percent else None

    # A bound checkout is one-shot across provider payments and manual
    # confirmation.  The token comes from the order actually being confirmed
    # (resumed cart/FSM binding), never from "whatever cart is live now".
    expected_binding = {
        'action': data.get('cart_mode') or 'purchase',
        'subscription_id': data.get('subscription_id'),
        'tariff_id': data.get('tariff_id'),
        'period_days': period_days,
    }
    manual_token, checkout_busy = await _claim_screen_checkout(callback, db_user.id, data, expected_binding)
    if checkout_busy:
        await callback.message.edit_text(
            '⚠️ Этот заказ уже обрабатывается оплатой. Дождитесь результата и не оплачивайте повторно.',
            reply_markup=get_back_keyboard(db_user.language, callback_data=default_back_callback),
            parse_mode='HTML',
        )
        await callback.answer()
        return

    try:
        success = await subtract_user_balance(
            db,
            db_user,
            final_price,
            f'Покупка подписки на {data["period_days"]} дней',
            consume_promo_offer=promo_offer_discount_value > 0,
            mark_as_paid_subscription=True,
        )

        if not success:
            missing_kopeks = final_price - db_user.balance_kopeks
            message_text = texts.t(
                'ADDON_INSUFFICIENT_FUNDS_MESSAGE',
                (
                    '⚠️ <b>Недостаточно средств</b>\n\n'
                    'Стоимость услуги: {required}\n'
                    'На балансе: {balance}\n'
                    'Не хватает: {missing}\n\n'
                    'Выберите способ пополнения. Сумма подставится автоматически.'
                ),
            ).format(
                required=texts.format_price(final_price, round_kopeks=False),
                balance=texts.format_price(db_user.balance_kopeks, round_kopeks=False),
                missing=texts.format_price(missing_kopeks, round_kopeks=False),
            )

            cart_data = {
                **data,
                'saved_cart': True,
                'missing_amount': missing_kopeks,
                'return_to_cart': False,
                'user_id': db_user.id,
                'period_days': period_days,
                'devices': devices_selected,
                'device_limit': devices_selected,
                'final_traffic_gb': final_traffic_gb,
                'traffic_gb': final_traffic_gb,
                'countries': list(connected_squads),
                'total_price': final_price,
            }
            await release_manual_checkout(db_user.id, manual_token)
            await _show_insufficient_checkout(
                callback,
                db_user,
                db,
                cart_data,
                missing_kopeks,
                message_text,
                resume_callback=resume_callback,
                state=state,
                back_callback=extend_back,
            )
            await callback.answer()
            return

        balance_charged = True

        # Multi-tariff note: confirm_purchase runs only when start_subscription_purchase
        # took the classic day flow. In tariff mode with active tariffs it redirects
        # to show_tariffs_list; the no-active-tariffs fallback deliberately uses this
        # classic flow. db_user.subscription is the correct single subscription for
        # trial conversion.
        existing_subscription = db_user.subscription
        if devices_selection_enabled:
            selected_devices = devices_selected
        else:
            selected_devices = forced_disabled_limit

        should_update_devices = selected_devices is not None

        was_trial_conversion = False
        current_time = datetime.now(UTC)

        if existing_subscription:
            logger.info('Обновляем существующую подписку пользователя', telegram_id=db_user.telegram_id)

            # Страны проверяем ДО любых мутаций подписки: возврат за отменённую
            # покупку не должен закоммитить конверсию триала/статус/лимиты.
            selected_countries = data.get('countries')
            if not selected_countries:
                # Иногда после возврата к оформлению из сохраненной корзины список стран не передается.
                # В таком случае повторно используем текущие подключенные страны подписки.
                selected_countries = existing_subscription.connected_squads or []
                if selected_countries:
                    data['countries'] = selected_countries  # чтобы далее использовать фактический список стран

            if not selected_countries:
                texts = get_texts(db_user.language)
                await callback.message.edit_text(
                    texts.t(
                        'COUNTRIES_MINIMUM_REQUIRED',
                        '❌ Нельзя отключить все страны. Должна быть подключена хотя бы одна страна.',
                    ),
                    reply_markup=get_back_keyboard(db_user.language, callback_data=default_back_callback),
                )
                if await _refund_failed_purchase(
                    db,
                    db_user,
                    final_price,
                    'Возврат: покупка подписки отменена — не выбрана страна',
                    promo_state=promo_state,
                ):
                    await release_manual_checkout(db_user.id, manual_token)
                await callback.answer()
                return

            # Оверлей грейса, осевший в подписке (v4.10–4.11), — не её срок.
            # Возвращаем до расчёта остатка триала, иначе хвост посчитается от
            # даты конца грейса. Тот же порядок, что в Mini App и кабинете.
            from app.services.grace_access_echo import undo_grace_overlay_echo

            await undo_grace_overlay_echo(db, existing_subscription)

            bonus_period = timedelta()

            if existing_subscription.is_trial:
                logger.info('Конверсия из триала в платную для пользователя', telegram_id=db_user.telegram_id)
                was_trial_conversion = True

                trial_duration = (current_time - existing_subscription.start_date).days

                # Единый расчёт: в days_only переносится только реферальный хвост,
                # базовый триал не переносится; старые строки/схема levels
                # сохраняют прежнее поведение should_carry.
                bonus_period = get_trial_carry_over_delta(existing_subscription, current_time)
                if bonus_period.total_seconds() > 0:
                    logger.info(
                        'Добавляем оставшееся время триала к новой подписке пользователя',
                        bonus_period=bonus_period,
                        telegram_id=db_user.telegram_id,
                    )

                try:
                    from app.database.crud.subscription_conversion import create_subscription_conversion

                    await create_subscription_conversion(
                        db=db,
                        user_id=db_user.id,
                        trial_duration_days=trial_duration,
                        payment_method='balance',
                        first_payment_amount_kopeks=final_price,
                        first_paid_period_days=period_days,
                    )
                    logger.info(
                        'Записана конверсия: дн. триал → дн. платная за ₽',
                        trial_duration=trial_duration,
                        period_days=period_days,
                        final_price=final_price / 100,
                    )
                except Exception as conversion_error:
                    logger.error('Ошибка записи конверсии', conversion_error=conversion_error)

            existing_subscription.is_trial = False
            if was_trial_conversion:
                # is_trial сбрасывается и при обычном продлении платной подписки —
                # дефолт автоплатежа вешаем на флаг конверсии, чтобы не затереть
                # выбор пользователя.
                apply_trial_conversion_defaults(existing_subscription)
            existing_subscription.status = SubscriptionStatus.ACTIVE.value
            existing_subscription.traffic_limit_gb = final_traffic_gb
            if should_update_devices:
                existing_subscription.device_limit = selected_devices
            existing_subscription.connected_squads = selected_countries

            # Если подписка еще активна, продлеваем от текущей даты окончания,
            # иначе начинаем новый период с текущего момента. При конверсии
            # триала остаток уже перенесён в bonus_period, поэтому база — «сейчас»:
            # иначе остаток посчитался бы дважды (в дате окончания и в bonus_period).
            extension_base_date = current_time
            if (
                not was_trial_conversion
                and existing_subscription.end_date
                and existing_subscription.end_date > current_time
            ):
                extension_base_date = existing_subscription.end_date
            else:
                existing_subscription.start_date = current_time

            existing_subscription.end_date = extension_base_date + timedelta(days=period_days) + bonus_period
            existing_subscription.updated_at = current_time

            existing_subscription.traffic_used_gb = 0.0

            await db.commit()
            purchase_persisted = True
            await db.refresh(existing_subscription)
            subscription = existing_subscription

        else:
            logger.info('Создаем новую подписку для пользователя', telegram_id=db_user.telegram_id)
            default_device_limit = getattr(settings, 'DEFAULT_DEVICE_LIMIT', 1)
            resolved_device_limit = selected_devices

            if resolved_device_limit is None:
                if devices_selection_enabled:
                    resolved_device_limit = default_device_limit
                elif forced_disabled_limit is not None:
                    resolved_device_limit = forced_disabled_limit
                else:
                    resolved_device_limit = default_device_limit

            if resolved_device_limit is None and devices_selection_enabled:
                resolved_device_limit = default_device_limit

            # Проверяем, что для новой подписки также есть хотя бы одна страна, если пользователь проходит через интерфейс стран
            new_subscription_countries = data.get('countries')
            if not new_subscription_countries:
                # Проверяем, была ли это покупка через интерфейс стран, и если да, то требуем хотя бы одну страну
                # Если в данных явно указано, что это интерфейс стран, или есть другие признаки - требуем страну
                # Для упрощения - проверим, что страна обязательна, если идет через UI стран
                texts = get_texts(db_user.language)
                await callback.message.edit_text(
                    texts.t(
                        'COUNTRIES_MINIMUM_REQUIRED',
                        '❌ Нельзя отключить все страны. Должна быть подключена хотя бы одна страна.',
                    ),
                    reply_markup=get_back_keyboard(db_user.language, callback_data=default_back_callback),
                )
                if await _refund_failed_purchase(
                    db,
                    db_user,
                    final_price,
                    'Возврат: покупка подписки отменена — не выбрана страна',
                    promo_state=promo_state,
                ):
                    await release_manual_checkout(db_user.id, manual_token)
                await callback.answer()
                return

            subscription = await create_paid_subscription_with_traffic_mode(
                db=db,
                user_id=db_user.id,
                duration_days=period_days,
                device_limit=resolved_device_limit,
                connected_squads=new_subscription_countries,
                traffic_gb=final_traffic_gb,
            )
            purchase_persisted = True

        from app.database.crud.server_squad import add_user_to_servers, get_server_ids_by_uuids
        from app.database.crud.subscription import add_subscription_servers

        server_ids = await get_server_ids_by_uuids(db, data.get('countries', []))

        if server_ids:
            await add_subscription_servers(db, subscription, server_ids, server_prices)
            await add_user_to_servers(db, server_ids)

            logger.info('Сохранены цены серверов за весь период', server_prices=server_prices)

        await db.refresh(db_user)

        subscription_service = SubscriptionService()
        # При покупке подписки ВСЕГДА сбрасываем трафик в панели
        if settings.is_multi_tariff_enabled():
            _should_create = not subscription.remnawave_id
        else:
            _should_create = not getattr(db_user, 'remnawave_id', None)

        if _should_create:
            remnawave_user = await subscription_service.create_remnawave_user(
                db,
                subscription,
                reset_traffic=True,
                reset_reason='покупка подписки',
            )
        else:
            remnawave_user = await subscription_service.update_remnawave_user(
                db,
                subscription,
                reset_traffic=True,
                reset_reason='покупка подписки',
                sync_squads=True,
            )

        if not remnawave_user:
            logger.error('Не удалось создать/обновить RemnaWave пользователя', telegram_id=db_user.telegram_id)
            try:
                remnawave_user = await subscription_service.create_remnawave_user(
                    db,
                    subscription,
                    reset_traffic=True,
                    reset_reason='покупка подписки (повторная попытка)',
                )
            except Exception as retry_error:
                logger.error('Повторная попытка создания RemnaWave пользователя не удалась', error=retry_error)
                from app.services.remnawave_retry_queue import remnawave_retry_queue

                remnawave_retry_queue.enqueue(
                    subscription_id=subscription.id,
                    user_id=db_user.id,
                    action='create',
                )

        transaction = await create_transaction(
            db=db,
            user_id=db_user.id,
            type=TransactionType.SUBSCRIPTION_PAYMENT,
            amount_kopeks=final_price,
            description=f'Подписка на {period_days} дней ({months_in_period} мес)',
        )

        from app.services.referral_purchase_service import register_first_purchase_after_purchase

        await register_first_purchase_after_purchase(
            referee_id=db_user.id,
            subscription_id=subscription.id,
            duration_days=period_days,
            paid_amount_kopeks=final_price,
            source='bot_confirm_purchase',
            bot=callback.bot,
        )

        try:
            notification_service = AdminNotificationService(callback.bot)
            await notification_service.send_subscription_purchase_notification(
                db,
                db_user,
                subscription,
                transaction,
                period_days,
                was_trial_conversion,
                purchase_type='renewal' if existing_subscription else 'first_purchase',
            )
        except Exception as e:
            logger.error('Ошибка отправки уведомления о покупке', error=e)

        await db.refresh(db_user)
        await db.refresh(subscription)

        subscription_link = get_display_subscription_link(subscription)
        hide_subscription_link = settings.should_hide_subscription_link()

        discount_note = ''
        if promo_offer_discount_value > 0:
            discount_note = texts.t(
                'SUBSCRIPTION_PROMO_DISCOUNT_NOTE',
                '⚡ Доп. скидка {percent}%: -{amount}',
            ).format(
                percent=promo_offer_discount_percent,
                amount=texts.format_price(promo_offer_discount_value),
            )

        if remnawave_user and subscription_link:
            if settings.is_happ_cryptolink_mode():
                success_text = (
                    f'{texts.SUBSCRIPTION_PURCHASED}\n\n'
                    + texts.t(
                        'SUBSCRIPTION_HAPP_LINK_PROMPT',
                        '🔒 Ссылка на подписку создана. Нажмите кнопку "Подключиться" ниже, чтобы открыть её в Happ.',
                    )
                    + '\n\n'
                    + texts.t(
                        'SUBSCRIPTION_IMPORT_INSTRUCTION_PROMPT',
                        '📱 Нажмите кнопку ниже, чтобы получить инструкцию по настройке VPN на вашем устройстве',
                    )
                )
            elif hide_subscription_link:
                success_text = (
                    f'{texts.SUBSCRIPTION_PURCHASED}\n\n'
                    + texts.t(
                        'SUBSCRIPTION_LINK_HIDDEN_NOTICE',
                        'ℹ️ Ссылка подписки доступна по кнопкам ниже или в разделе "Моя подписка".',
                    )
                    + '\n\n'
                    + texts.t(
                        'SUBSCRIPTION_IMPORT_INSTRUCTION_PROMPT',
                        '📱 Нажмите кнопку ниже, чтобы получить инструкцию по настройке VPN на вашем устройстве',
                    )
                )
            else:
                import_link_section = texts.t(
                    'SUBSCRIPTION_IMPORT_LINK_SECTION',
                    '🔗 <b>Ваша ссылка для импорта в VPN приложение:</b>\\n<code>{subscription_url}</code>',
                ).format(subscription_url=subscription_link)

                success_text = (
                    f'{texts.SUBSCRIPTION_PURCHASED}\n\n'
                    f'{import_link_section}\n\n'
                    f'{texts.t("SUBSCRIPTION_IMPORT_INSTRUCTION_PROMPT", "📱 Нажмите кнопку ниже, чтобы получить инструкцию по настройке VPN на вашем устройстве")}'
                )

            if discount_note:
                success_text = f'{success_text}\n\n{discount_note}'

            connect_mode = settings.CONNECT_BUTTON_MODE

            if connect_mode == 'miniapp_subscription':
                connect_keyboard = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=texts.t('CONNECT_BUTTON', '🔗 Подключиться'),
                                web_app=types.WebAppInfo(url=subscription_link),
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
            elif connect_mode == 'miniapp_custom':
                if not settings.MINIAPP_CUSTOM_URL:
                    await callback.answer(
                        texts.t(
                            'CUSTOM_MINIAPP_URL_NOT_SET',
                            '⚠ Кастомная ссылка для мини-приложения не настроена',
                        ),
                        show_alert=True,
                    )
                    return

                connect_keyboard = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=texts.t('CONNECT_BUTTON', '🔗 Подключиться'),
                                web_app=types.WebAppInfo(url=settings.MINIAPP_CUSTOM_URL),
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
            elif connect_mode == 'link':
                rows = [
                    [InlineKeyboardButton(text=texts.t('CONNECT_BUTTON', '🔗 Подключиться'), url=subscription_link)]
                ]
                happ_row = get_happ_download_button_row(texts)
                if happ_row:
                    rows.append(happ_row)
                rows.append(
                    [
                        InlineKeyboardButton(
                            text=texts.t('BACK_TO_MAIN_MENU_BUTTON', '⬅️ В главное меню'), callback_data='back_to_menu'
                        )
                    ]
                )
                connect_keyboard = InlineKeyboardMarkup(inline_keyboard=rows)
            elif connect_mode == 'happ_cryptolink':
                rows = [
                    [
                        InlineKeyboardButton(
                            text=texts.t('CONNECT_BUTTON', '🔗 Подключиться'),
                            callback_data='open_subscription_link',
                        )
                    ]
                ]
                happ_row = get_happ_download_button_row(texts)
                if happ_row:
                    rows.append(happ_row)
                rows.append(
                    [
                        InlineKeyboardButton(
                            text=texts.t('BACK_TO_MAIN_MENU_BUTTON', '⬅️ В главное меню'), callback_data='back_to_menu'
                        )
                    ]
                )
                connect_keyboard = InlineKeyboardMarkup(inline_keyboard=rows)
            else:
                connect_keyboard = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=texts.t('CONNECT_BUTTON', '🔗 Подключиться'), callback_data='subscription_connect'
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

            await callback.message.edit_text(success_text, reply_markup=connect_keyboard, parse_mode='HTML')
        else:
            purchase_text = texts.SUBSCRIPTION_PURCHASED
            if discount_note:
                purchase_text = f'{purchase_text}\n\n{discount_note}'
            await callback.message.edit_text(
                texts.t(
                    'SUBSCRIPTION_LINK_GENERATING_NOTICE',
                    "{purchase_text}\n\nСсылка генерируется, перейдите в раздел 'Моя подписка' через несколько секунд.",
                ).format(purchase_text=purchase_text),
                reply_markup=get_back_keyboard(db_user.language, callback_data=default_back_callback),
            )

        purchase_completed = True
        logger.info(
            'Пользователь купил подписку на дней за ₽',
            telegram_id=db_user.telegram_id,
            data=data['period_days'],
            final_price=final_price / 100,
        )

    except Exception as e:
        logger.error('Ошибка покупки подписки', error=e)
        # Деньги уже списаны, а подписка ещё не сохранена: без возврата платёж
        # потерялся бы. После сохранения подписки не возвращаем — она выдана.
        refund_ok = True
        if balance_charged and not purchase_persisted:
            try:
                await db.rollback()
            except Exception:
                pass
            refund_ok = await _refund_failed_purchase(
                db,
                db_user,
                final_price,
                'Возврат: ошибка покупки подписки',
                promo_state=promo_state,
                user_id=purchase_user_id,
            )
        await callback.message.edit_text(
            texts.ERROR,
            reply_markup=get_back_keyboard(purchase_user_language, callback_data=default_back_callback),
        )

    if purchase_completed or purchase_persisted:
        # Consume the exact cart version this confirmation was based on.  A
        # late provider payment for the same checkout will only be credited.
        await finish_manual_checkout(purchase_user_id, manual_token)
    elif refund_ok:
        await release_manual_checkout(purchase_user_id, manual_token)

    if purchase_completed:
        await clear_subscription_checkout_draft(purchase_user_id)

    await state.clear()
    await callback.answer()


async def resume_subscription_checkout(
    callback: types.CallbackQuery,
    state: FSMContext,
    db_user: User,
):
    texts = get_texts(db_user.language)

    draft = await get_subscription_checkout_draft(db_user.id)

    if not draft:
        await callback.answer(texts.NO_SAVED_SUBSCRIPTION_ORDER, show_alert=True)
        return

    try:
        summary_text, prepared_data = await _prepare_subscription_summary(db_user, draft, texts)
    except ValueError as exc:
        logger.error(
            'Ошибка восстановления заказа подписки для пользователя', telegram_id=db_user.telegram_id, error=exc
        )
        await clear_subscription_checkout_draft(db_user.id)
        await callback.answer(texts.NO_SAVED_SUBSCRIPTION_ORDER, show_alert=True)
        return

    preserve_extend_origin(prepared_data, draft)
    cancel_back_callback = extend_back_callback_from_data(prepared_data) or extend_back_callback_from_data(draft)
    await state.set_data(prepared_data)
    await state.set_state(SubscriptionStates.confirming_purchase)
    await save_subscription_checkout_draft(db_user.id, prepared_data)

    await callback.message.edit_text(
        summary_text,
        reply_markup=get_subscription_confirm_keyboard(
            db_user.language,
            cancel_callback=subscription_cancel_callback(cancel_back_callback),
        ),
        parse_mode='HTML',
    )

    await callback.answer()


async def create_paid_subscription_with_traffic_mode(
    db: AsyncSession,
    user_id: int,
    duration_days: int,
    device_limit: int | None,
    connected_squads: list[str],
    traffic_gb: int | None = None,
):
    from app.config import settings

    if traffic_gb is None:
        if settings.is_traffic_fixed():
            traffic_limit_gb = settings.get_fixed_traffic_limit()
        else:
            traffic_limit_gb = 0
    else:
        traffic_limit_gb = traffic_gb

    create_kwargs = dict(
        db=db,
        user_id=user_id,
        duration_days=duration_days,
        traffic_limit_gb=traffic_limit_gb,
        connected_squads=connected_squads,
        update_server_counters=False,
    )

    if device_limit is not None:
        create_kwargs['device_limit'] = device_limit

    subscription = await create_paid_subscription(**create_kwargs)

    logger.info(
        '📋 Создана подписка с трафиком: ГБ (режим: )',
        traffic_limit_gb=traffic_limit_gb,
        TRAFFIC_SELECTION_MODE=settings.TRAFFIC_SELECTION_MODE,
    )

    return subscription


async def handle_subscription_settings(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    # Проверяем, доступно ли сообщение для редактирования
    if isinstance(callback.message, InaccessibleMessage):
        await callback.answer()
        return

    texts = get_texts(db_user.language)

    if settings.is_multi_tariff_enabled():
        await callback.answer('Настройки доступны через "Мои подписки"', show_alert=True)
        return

    subscription = db_user.subscription

    # Получаем тариф подписки если есть
    tariff = None
    if subscription and subscription.tariff_id:
        from app.database.crud.tariff import get_tariff_by_id

        tariff = await get_tariff_by_id(db, subscription.tariff_id)

    if not subscription or subscription.is_trial:
        await callback.answer(
            texts.t(
                'SUBSCRIPTION_SETTINGS_PAID_ONLY',
                '⚠️ Настройки доступны только для платных подписок',
            ),
            show_alert=True,
        )
        return

    show_devices = settings.is_devices_selection_enabled()

    if show_devices:
        devices_used = await get_current_devices_count(db_user)
    else:
        devices_used = 0

    settings_template = texts.t(
        'SUBSCRIPTION_SETTINGS_OVERVIEW',
        (
            '⚙️ <b>Настройки подписки</b>\n\n'
            '📊 <b>Текущие параметры:</b>\n'
            '🌐 Стран: {countries_count}\n'
            '📈 Трафик: {traffic_used} / {traffic_limit}\n'
            '📱 Устройства: {devices_used} / {devices_limit}\n\n'
            'Выберите что хотите изменить:'
        ),
    )

    if not show_devices:
        settings_template = settings_template.replace(
            '\n📱 Устройства: {devices_used} / {devices_limit}',
            '',
        )

    devices_limit_display = Texts.format_device_limit(subscription.device_limit)

    settings_text = settings_template.format(
        countries_count=len(subscription.connected_squads or []),
        traffic_used=texts.format_traffic(subscription.traffic_used_gb, is_limit=False),
        traffic_limit=texts.format_traffic(subscription.traffic_limit_gb, is_limit=True),
        devices_used=devices_used,
        devices_limit=devices_limit_display,
    )

    show_countries = await _should_show_countries_management(db_user)

    await callback.message.edit_text(
        settings_text,
        reply_markup=get_updated_subscription_settings_keyboard(
            db_user.language,
            show_countries,
            tariff=tariff,
            subscription=subscription,
            is_legacy_subscription=_legacy_subscription(subscription),
        ),
        parse_mode='HTML',
    )
    await callback.answer()


async def clear_saved_cart(callback: types.CallbackQuery, state: FSMContext, db_user: User, db: AsyncSession):
    # Очищаем как FSM, так и Redis.
    # NOTE: Intentionally deletes ALL carts (global + per-subscription cascade)
    # because this is an explicit user action ("clear my cart").  In multi-tariff
    # mode the user expects a full reset, not per-subscription cleanup.
    state_data = None
    try:
        state_data = await state.get_data()
    except Exception:
        state_data = None
    cart_data = None
    try:
        cart_data = await user_cart_service.get_user_cart(db_user.id)
    except Exception:
        cart_data = None
    extend_origin_present = False
    extend_entry_callback = None
    for source in (cart_data, state_data):
        if not isinstance(source, dict):
            continue
        if source.get('extend_entry_callback') is not None or source.get('cart_mode') == 'extend':
            extend_origin_present = True
            extend_entry_callback = normalize_extend_entry_callback(source.get('extend_entry_callback'))
            break

    await state.clear()
    await user_cart_service.delete_user_cart(db_user.id)

    if extend_origin_present and extend_back_callback(extend_entry_callback) == 'menu_subscription':
        await show_subscription_info(callback, db_user, db, state)
    else:
        from app.handlers.menu import show_main_menu

        await show_main_menu(callback, db_user, db)

    await callback.answer('🗑️ Корзина очищена')


# ============== ХЕНДЛЕР ПАУЗЫ СУТОЧНОЙ ПОДПИСКИ ==============


async def handle_toggle_daily_subscription_pause(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    """Переключает паузу суточной подписки."""
    from app.database.crud.subscription import toggle_daily_subscription_pause
    from app.database.crud.tariff import get_tariff_by_id

    texts = get_texts(db_user.language)

    if settings.is_multi_tariff_enabled():
        await callback.answer(
            texts.t(
                'DAILY_PAUSE_MULTI_TARIFF_REDIRECT',
                'Управление суточными подписками доступно через "Мои подписки"',
            ),
            show_alert=True,
        )
        return

    subscription = db_user.subscription

    if not subscription:
        await callback.answer(texts.t('NO_SUBSCRIPTION_ERROR', '❌ У вас нет активной подписки'), show_alert=True)
        return

    # Проверяем что это суточный тариф
    tariff = None
    if subscription.tariff_id:
        tariff = await get_tariff_by_id(db, subscription.tariff_id)

    if not tariff or not getattr(tariff, 'is_daily', False):
        await callback.answer(
            texts.t('NOT_DAILY_TARIFF_ERROR', '❌ Эта функция доступна только для суточных тарифов'), show_alert=True
        )
        return

    # Прикрепляем тариф к подписке для CRUD функций
    subscription.tariff = tariff

    # Определяем, нужно ли возобновление: пауза пользователя ИЛИ остановка системой (disabled/expired)
    from app.database.models import SubscriptionStatus

    was_paused = getattr(subscription, 'is_daily_paused', False)
    is_inactive = subscription.status in (
        SubscriptionStatus.DISABLED.value,
        SubscriptionStatus.EXPIRED.value,
        SubscriptionStatus.LIMITED.value,
    )
    needs_resume = was_paused or is_inactive

    # При возобновлении проверяем баланс
    if needs_resume:
        raw_daily_price = getattr(tariff, 'daily_price_kopeks', 0)
        from app.database.crud.user import lock_user_for_pricing
        from app.services.pricing_engine import PricingEngine

        db_user = await lock_user_for_pricing(db, db_user.id)
        promo_group = PricingEngine.resolve_promo_group(db_user)
        daily_group_pct = promo_group.get_discount_percent('period', 1) if promo_group else 0
        daily_price = (
            PricingEngine.apply_discount(raw_daily_price, daily_group_pct) if daily_group_pct > 0 else raw_daily_price
        )
        if daily_price > 0 and db_user.balance_kopeks < daily_price:
            await callback.answer(
                texts.t(
                    'INSUFFICIENT_BALANCE_FOR_RESUME',
                    f'❌ Недостаточно средств для возобновления. Требуется: {settings.format_price(daily_price)}',
                ),
                show_alert=True,
            )
            return

    if needs_resume:
        resume_transaction = None
        # Списываем суточную оплату ДО активации (чтобы не было бесплатного дня)
        if daily_price > 0 and is_inactive:
            from app.database.crud.user import subtract_user_balance

            deducted = await subtract_user_balance(
                db,
                db_user,
                daily_price,
                f'Суточная оплата тарифа «{tariff.name}» (возобновление)',
                mark_as_paid_subscription=True,
            )
            if not deducted:
                await callback.answer(
                    texts.t(
                        'INSUFFICIENT_BALANCE_FOR_RESUME',
                        f'❌ Недостаточно средств для возобновления. Требуется: {settings.format_price(daily_price)}',
                    ),
                    show_alert=True,
                )
                return

            from app.database.crud.transaction import create_transaction
            from app.database.models import TransactionType

            try:
                resume_transaction = await create_transaction(
                    db=db,
                    user_id=db_user.id,
                    type=TransactionType.SUBSCRIPTION_PAYMENT,
                    amount_kopeks=daily_price,
                    description=f'Суточная оплата тарифа «{tariff.name}» (возобновление)',
                )
            except Exception as tx_error:
                logger.warning('Не удалось создать транзакцию при возобновлении', error=tx_error)

        # Принудительный resume: снимаем паузу + восстанавливаем статус ACTIVE
        from app.database.crud.subscription import resume_daily_subscription

        was_limited = subscription.status == SubscriptionStatus.LIMITED.value
        subscription = await resume_daily_subscription(db, subscription)
        message = texts.t('DAILY_SUBSCRIPTION_RESUMED', '▶️ Подписка возобновлена!')
        # Восстанавливаем connected_squads из тарифа, если очищены деактивацией
        try:
            if not subscription.connected_squads:
                squads = tariff.allowed_squads or []
                if not squads:
                    from app.database.crud.server_squad import get_all_server_squads

                    all_servers, _ = await get_all_server_squads(db, available_only=True, limit=10000)
                    squads = [s.squad_uuid for s in all_servers if s.squad_uuid]
                if squads:
                    subscription.connected_squads = squads
                    await db.commit()
                    await db.refresh(subscription)
        except Exception as sq_err:
            logger.warning('Не удалось восстановить connected_squads', error=sq_err)

        # Синхронизируем с Remnawave - активируем пользователя
        try:
            from app.services.subscription_service import SubscriptionService
            from app.services.traffic_reset_policy import lift_panel_traffic_limit, should_reset_traffic_on_daily_charge

            # Возобновление после остановки системой списывает суточную оплату —
            # обнуление счётчика решает та же политика, что и в ночном списании,
            # а не жёсткая константа. Снятие своей паузы оплатой не является.
            reset_traffic = is_inactive and should_reset_traffic_on_daily_charge(tariff)
            reset_reason = 'суточное списание (возобновление)' if reset_traffic else None

            subscription_service = SubscriptionService()
            # В multi-tariff панельная идентичность живёт на подписке, а
            # User.remnawave_id не заполняется вовсе. Гейт только по User здесь
            # означал бы новый панельный дубль на каждом возобновлении.
            _panel_user_id = (
                subscription.remnawave_id
                if settings.is_multi_tariff_enabled() and subscription.remnawave_id
                else getattr(db_user, 'remnawave_id', None)
            )
            if _panel_user_id:
                await subscription_service.update_remnawave_user(
                    db,
                    subscription,
                    reset_traffic=reset_traffic,
                    reset_reason=reset_reason,
                    sync_squads=True,
                )
            else:
                await subscription_service.create_remnawave_user(
                    db,
                    subscription,
                    reset_traffic=reset_traffic,
                    reset_reason=reset_reason,
                )
                # POST может игнорировать activeInternalSquads — отправляем PATCH
                await db.refresh(db_user)
                _panel_user_id = (
                    subscription.remnawave_id
                    if settings.is_multi_tariff_enabled() and subscription.remnawave_id
                    else getattr(db_user, 'remnawave_id', None)
                )
                if _panel_user_id and subscription.connected_squads:
                    try:
                        # Досыл сквадов — часть того же события оплаты:
                        # счётчик уже обнулён вызовом выше, второй раз не надо.
                        await subscription_service.update_remnawave_user(
                            db,
                            subscription,
                            reset_traffic=False,
                            sync_squads=True,
                        )
                    except Exception as patch_err:
                        logger.warning('Не удалось синхронизировать сквады после создания', error=patch_err)

            if reset_traffic:
                # Счётчик бота ведут по данным панели, но до ближайшего прохода
                # мониторинга он показывал бы исчерпанный трафик.
                subscription.traffic_used_gb = 0.0
                await db.commit()
                if was_limited:
                    # PATCH сам по себе статус «трафик исчерпан» не снимает.
                    await lift_panel_traffic_limit(db, subscription, service=subscription_service)
            logger.info(
                '✅ Синхронизировано с Remnawave после возобновления суточной подписки', subscription_id=subscription.id
            )
        except Exception as e:
            logger.error('Ошибка синхронизации с Remnawave при возобновлении', error=e)
            from app.services.remnawave_retry_queue import remnawave_retry_queue

            remnawave_retry_queue.enqueue(
                subscription_id=subscription.id,
                user_id=db_user.id,
                action='update',
            )

        # Отправляем уведомление администраторам о возобновлении суточной подписки
        if resume_transaction is not None:
            try:
                from app.services.admin_notification_service import AdminNotificationService

                if getattr(settings, 'ADMIN_NOTIFICATIONS_ENABLED', False) and settings.BOT_TOKEN:
                    notification_service = AdminNotificationService(callback.bot)
                    await notification_service.send_subscription_purchase_notification(
                        db=db,
                        user=db_user,
                        subscription=subscription,
                        transaction=resume_transaction,
                        period_days=1,
                        was_trial_conversion=False,
                        amount_kopeks=daily_price,
                        purchase_type='renewal',
                    )
            except Exception as notif_err:
                logger.error('Не удалось отправить уведомление администраторам при возобновлении', error=notif_err)
    else:
        # Подписка активна, ставим на паузу
        subscription = await toggle_daily_subscription_pause(db, subscription)
        message = texts.t('DAILY_SUBSCRIPTION_PAUSED', '⏸️ Подписка приостановлена!')

    await callback.answer(message, show_alert=True)

    # Возвращаемся в меню подписки - вызываем show_subscription_info
    await db.refresh(db_user)
    await show_subscription_info(callback, db_user, db)


# ============== ХЕНДЛЕРЫ ПЛАТНОГО ТРИАЛА ==============


@error_handler
async def handle_trial_pay_with_balance(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    """Обрабатывает оплату триала с баланса."""
    from app.services.trial_activation_service import get_trial_activation_charge_amount

    texts = get_texts(db_user.language)

    # Проверяем права на триал
    # PENDING триальные подписки не считаются - пользователь может повторить оплату
    # Multi-tariff note: trial eligibility is "has any subscription", so checking
    # db_user.subscription (first active/most recent) is correct in all modes.
    if db_user.is_trial_already_used():
        await callback.message.edit_text(texts.TRIAL_ALREADY_USED, reply_markup=get_back_keyboard(db_user.language))
        await callback.answer()
        return

    trial_price_kopeks = get_trial_activation_charge_amount()
    if trial_price_kopeks <= 0:
        await callback.answer('❌ Ошибка: пробный период бесплатный', show_alert=True)
        return

    user_balance_kopeks = getattr(db_user, 'balance_kopeks', 0) or 0
    if user_balance_kopeks < trial_price_kopeks:
        topup_needed_kopeks = trial_price_kopeks - user_balance_kopeks
        await callback.answer(
            texts.t(
                'INSUFFICIENT_BALANCE',
                '❌ Недостаточно средств на балансе. Пополните баланс на {amount} и попробуйте снова.',
            ).format(amount=settings.format_price(topup_needed_kopeks)),
            show_alert=True,
        )
        return

    # Списываем с баланса
    success = await subtract_user_balance(
        db,
        db_user,
        trial_price_kopeks,
        texts.t('TRIAL_PAYMENT_DESCRIPTION', 'Оплата пробной подписки'),
        mark_as_paid_subscription=True,
    )

    if not success:
        await callback.answer(texts.t('PAYMENT_FAILED', '❌ Не удалось списать средства'), show_alert=True)
        return

    # Создаём транзакцию для учёта списания за триал
    trial_description = texts.t('TRIAL_PAYMENT_DESCRIPTION', 'Оплата пробной подписки')
    await create_transaction(
        db,
        user_id=db_user.id,
        type=TransactionType.SUBSCRIPTION_PAYMENT,
        amount_kopeks=trial_price_kopeks,
        description=trial_description,
        payment_method=PaymentMethod.BALANCE,
    )

    await db.refresh(db_user)

    # Сохраняем ID до начала транзакции (на случай detached session)
    user_id_snapshot = db_user.id

    # Создаем триальную подписку
    subscription: Subscription | None = None
    remnawave_user = None

    try:
        forced_devices = None
        if not settings.is_devices_selection_enabled():
            forced_devices = settings.get_disabled_mode_device_limit()

        # Получаем параметры из триального тарифа (аналогично бесплатному триалу)
        trial_tariff = None
        trial_traffic_limit = None
        trial_device_limit = forced_devices
        trial_squads = None
        tariff_id_for_trial = None
        trial_duration = None

        if settings.is_tariffs_mode():
            try:
                from app.database.crud.tariff import get_tariff_by_id as _get_tariff, get_trial_tariff

                trial_tariff = await get_trial_tariff(db)
                if not trial_tariff:
                    trial_tariff_id = settings.get_trial_tariff_id()
                    if trial_tariff_id > 0:
                        trial_tariff = await _get_tariff(db, trial_tariff_id)
                if trial_tariff:
                    from app.database.crud.server_squad import get_effective_tariff_squad_uuids

                    trial_traffic_limit = trial_tariff.traffic_limit_gb
                    trial_device_limit = trial_tariff.device_limit
                    trial_squads = await get_effective_tariff_squad_uuids(db, trial_tariff.allowed_squads)
                    tariff_id_for_trial = trial_tariff.id
                    tariff_trial_days = getattr(trial_tariff, 'trial_duration_days', None)
                    if tariff_trial_days:
                        trial_duration = tariff_trial_days
                    logger.info(
                        'Платный триал с баланса: используем тариф',
                        trial_tariff_name=trial_tariff.name,
                        trial_tariff_id=trial_tariff.id,
                    )
            except Exception as e:
                logger.error('Ошибка получения триального тарифа для платного триала', error=e)

        # No trial tariff configured, use the legacy random trial squad fallback.
        if not trial_squads:
            from app.database.crud.server_squad import get_random_trial_squad_uuid

            trial_squad_uuid = await get_random_trial_squad_uuid(db)
            trial_squads = [trial_squad_uuid] if trial_squad_uuid else []

        effective_trial_days = get_effective_trial_days(
            db_user,
            trial_duration or settings.TRIAL_DURATION_DAYS,
        )

        subscription = await create_trial_subscription(
            db,
            db_user.id,
            duration_days=effective_trial_days,
            device_limit=trial_device_limit,
            traffic_limit_gb=trial_traffic_limit,
            connected_squads=trial_squads,
            tariff_id=tariff_id_for_trial,
            duration_days_include_referral_bonus=True,
        )

        await db.refresh(db_user)

        subscription_service = SubscriptionService()
        try:
            remnawave_user = await subscription_service.create_remnawave_user(
                db,
                subscription,
            )
        except RemnaWaveConfigurationError as error:
            logger.error('RemnaWave update skipped due to configuration error', error=error)
            # Откатываем подписку и возвращаем деньги
            await rollback_trial_subscription_activation(db, subscription)
            from app.database.crud.user import add_user_balance

            await add_user_balance(
                db,
                db_user,
                trial_price_kopeks,
                texts.t('TRIAL_REFUND_DESCRIPTION', 'Возврат за неудачную активацию пробного периода'),
                transaction_type=TransactionType.REFUND,
            )
            await db.refresh(db_user)

            await callback.message.edit_text(
                texts.t(
                    'TRIAL_PROVISIONING_FAILED',
                    'Не удалось завершить активацию пробного периода. Средства возвращены на баланс.',
                ),
                reply_markup=get_back_keyboard(db_user.language),
            )
            await callback.answer()
            return
        except Exception as error:
            logger.error(
                'Failed to create RemnaWave user for trial subscription',
                getattr=getattr(subscription, 'id', '<unknown>'),
                error=error,
            )
            # Откатываем подписку и возвращаем деньги
            await rollback_trial_subscription_activation(db, subscription)
            from app.database.crud.user import add_user_balance

            await add_user_balance(
                db,
                db_user,
                trial_price_kopeks,
                texts.t('TRIAL_REFUND_DESCRIPTION', 'Возврат за неудачную активацию пробного периода'),
                transaction_type=TransactionType.REFUND,
            )
            await db.refresh(db_user)

            await callback.message.edit_text(
                texts.t(
                    'TRIAL_PROVISIONING_FAILED',
                    'Не удалось завершить активацию пробного периода. Средства возвращены на баланс.',
                ),
                reply_markup=get_back_keyboard(db_user.language),
            )
            await callback.answer()
            return

        # Отправляем уведомление админам
        try:
            notification_service = AdminNotificationService(callback.bot)
            await notification_service.send_trial_activation_notification(
                db,
                db_user,
                subscription,
                charged_amount_kopeks=trial_price_kopeks,
            )
        except Exception as e:
            logger.error('Ошибка отправки уведомления о триале', error=e)

        # Показываем успешное сообщение с ссылкой
        subscription_link = get_display_subscription_link(subscription)
        hide_subscription_link = settings.should_hide_subscription_link()

        payment_note = '\n\n' + texts.t(
            'TRIAL_PAYMENT_CHARGED_NOTE',
            '💳 С вашего баланса списано {amount}.',
        ).format(amount=settings.format_price(trial_price_kopeks))

        if remnawave_user and subscription_link:
            if settings.is_happ_cryptolink_mode():
                trial_success_text = (
                    f'{texts.TRIAL_ACTIVATED}\n\n'
                    + texts.t(
                        'SUBSCRIPTION_HAPP_LINK_PROMPT',
                        '🔒 Ссылка на подписку создана. Нажмите кнопку "Подключиться" ниже, чтобы открыть её в Happ.',
                    )
                    + '\n\n'
                    + texts.t(
                        'SUBSCRIPTION_IMPORT_INSTRUCTION_PROMPT',
                        '📱 Нажмите кнопку ниже, чтобы получить инструкцию по настройке VPN на вашем устройстве',
                    )
                )
            elif hide_subscription_link:
                trial_success_text = (
                    f'{texts.TRIAL_ACTIVATED}\n\n'
                    + texts.t(
                        'SUBSCRIPTION_LINK_HIDDEN_NOTICE',
                        'ℹ️ Ссылка подписки доступна по кнопкам ниже или в разделе "Моя подписка".',
                    )
                    + '\n\n'
                    + texts.t(
                        'SUBSCRIPTION_IMPORT_INSTRUCTION_PROMPT',
                        '📱 Нажмите кнопку ниже, чтобы получить инструкцию по настройке VPN на вашем устройстве',
                    )
                )
            else:
                subscription_import_link = texts.t(
                    'SUBSCRIPTION_IMPORT_LINK_SECTION',
                    '🔗 <b>Ваша ссылка для импорта в VPN приложение:</b>\n<code>{subscription_url}</code>',
                ).format(subscription_url=subscription_link)

                trial_success_text = (
                    f'{texts.TRIAL_ACTIVATED}\n\n'
                    f'{subscription_import_link}\n\n'
                    f'{texts.t("SUBSCRIPTION_IMPORT_INSTRUCTION_PROMPT", "📱 Нажмите кнопку ниже, чтобы получить инструкцию по настройке VPN на вашем устройстве")}'
                )

            trial_success_text += payment_note

            connect_mode = settings.CONNECT_BUTTON_MODE
            connect_keyboard = _build_trial_success_keyboard(texts, subscription_link, connect_mode)

            await callback.message.edit_text(
                trial_success_text,
                reply_markup=connect_keyboard,
                parse_mode='HTML',
            )
        else:
            trial_success_text = f"{texts.TRIAL_ACTIVATED}\n\n⚠️ Ссылка генерируется, попробуйте перейти в раздел 'Моя подписка' через несколько секунд."
            trial_success_text += payment_note

            await callback.message.edit_text(
                trial_success_text,
                reply_markup=get_back_keyboard(db_user.language),
                parse_mode='HTML',
            )

        await callback.answer()

    except Exception as error:
        logger.error(
            'Unexpected error during paid trial activation for user', user_id_snapshot=user_id_snapshot, error=error
        )
        # Откатываем сессию чтобы очистить PendingRollbackError
        try:
            await db.rollback()
        except Exception:
            pass

        # Пытаемся вернуть деньги
        try:
            from app.database.crud.user import add_user_balance

            await add_user_balance(
                db,
                db_user,
                trial_price_kopeks,
                texts.t('TRIAL_REFUND_DESCRIPTION', 'Возврат за неудачную активацию пробного периода'),
                transaction_type=TransactionType.REFUND,
            )
            await db.refresh(db_user)
        except Exception as refund_error:
            logger.error(
                'Failed to refund trial payment for user', user_id_snapshot=user_id_snapshot, refund_error=refund_error
            )

        await callback.message.edit_text(
            texts.t(
                'TRIAL_ACTIVATION_ERROR',
                '❌ Произошла ошибка при активации пробного периода. Средства возвращены на баланс.',
            ),
            reply_markup=get_back_keyboard(db_user.language),
        )
        await callback.answer()


def _build_trial_success_keyboard(texts, subscription_link: str, connect_mode: str) -> InlineKeyboardMarkup:
    """Создает клавиатуру успешной активации триала."""

    if connect_mode == 'miniapp_subscription':
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=texts.t('CONNECT_BUTTON', '🔗 Подключиться'),
                        web_app=types.WebAppInfo(url=subscription_link),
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
    if connect_mode == 'miniapp_custom':
        if not settings.MINIAPP_CUSTOM_URL:
            return get_back_keyboard(texts.language if hasattr(texts, 'language') else 'ru')

        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=texts.t('CONNECT_BUTTON', '🔗 Подключиться'),
                        web_app=types.WebAppInfo(url=settings.MINIAPP_CUSTOM_URL),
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
    if connect_mode == 'link':
        rows = [
            [
                InlineKeyboardButton(
                    text=texts.t('CONNECT_BUTTON', '🔗 Подключиться'),
                    url=subscription_link,
                )
            ]
        ]
        happ_row = get_happ_download_button_row(texts)
        if happ_row:
            rows.append(happ_row)
        rows.append(
            [
                InlineKeyboardButton(
                    text=texts.t('BACK_TO_MAIN_MENU_BUTTON', '⬅️ В главное меню'),
                    callback_data='back_to_menu',
                )
            ]
        )
        return InlineKeyboardMarkup(inline_keyboard=rows)
    if connect_mode == 'happ_cryptolink':
        rows = [
            [
                InlineKeyboardButton(
                    text=texts.t('CONNECT_BUTTON', '🔗 Подключиться'),
                    callback_data='open_subscription_link',
                )
            ]
        ]
        happ_row = get_happ_download_button_row(texts)
        if happ_row:
            rows.append(happ_row)
        rows.append(
            [
                InlineKeyboardButton(
                    text=texts.t('BACK_TO_MAIN_MENU_BUTTON', '⬅️ В главное меню'),
                    callback_data='back_to_menu',
                )
            ]
        )
        return InlineKeyboardMarkup(inline_keyboard=rows)
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=texts.t('CONNECT_BUTTON', '🔗 Подключиться'),
                    callback_data='subscription_connect',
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


@error_handler
async def handle_trial_payment_method(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    """Обрабатывает выбор метода оплаты для платного триала."""
    from app.services.payment_service import PaymentService
    from app.services.trial_activation_service import get_trial_activation_charge_amount

    texts = get_texts(db_user.language)

    # Проверяем права на триал
    # PENDING триальные подписки не считаются - пользователь может повторить оплату
    # Multi-tariff note: trial eligibility is "has any subscription", so checking
    # db_user.subscription (first active/most recent) is correct in all modes.
    if db_user.is_trial_already_used():
        await callback.message.edit_text(texts.TRIAL_ALREADY_USED, reply_markup=get_back_keyboard(db_user.language))
        await callback.answer()
        return

    trial_price_kopeks = get_trial_activation_charge_amount()
    if trial_price_kopeks <= 0:
        await callback.answer('❌ Ошибка: пробный период бесплатный', show_alert=True)
        return

    # Определяем метод оплаты
    payment_method = callback.data.replace('trial_payment_', '')

    try:
        payment_service = PaymentService(callback.bot)

        # Получаем параметры из триального тарифа
        trial_duration = settings.TRIAL_DURATION_DAYS
        trial_traffic = settings.TRIAL_TRAFFIC_LIMIT_GB
        trial_devices = settings.TRIAL_DEVICE_LIMIT
        trial_squads_list = []
        tariff_id_for_trial = None

        if settings.is_tariffs_mode():
            try:
                from app.database.crud.tariff import get_tariff_by_id as _get_tariff, get_trial_tariff

                trial_tariff = await get_trial_tariff(db)
                if not trial_tariff:
                    trial_tariff_id = settings.get_trial_tariff_id()
                    if trial_tariff_id > 0:
                        trial_tariff = await _get_tariff(db, trial_tariff_id)
                if trial_tariff:
                    from app.database.crud.server_squad import get_effective_tariff_squad_uuids

                    trial_traffic = trial_tariff.traffic_limit_gb
                    trial_devices = trial_tariff.device_limit
                    trial_squads_list = await get_effective_tariff_squad_uuids(db, trial_tariff.allowed_squads)
                    tariff_id_for_trial = trial_tariff.id
                    tariff_trial_days = getattr(trial_tariff, 'trial_duration_days', None)
                    if tariff_trial_days:
                        trial_duration = tariff_trial_days
                    logger.info(
                        'Платный триал через платёжку: используем тариф',
                        trial_tariff_name=trial_tariff.name,
                        trial_tariff_id=trial_tariff.id,
                    )
            except Exception as e:
                logger.error('Ошибка получения триального тарифа для платного триала', error=e)

        # Если триальный тариф не найден, используем legacy fallback со случайным сквадом.
        if not trial_squads_list:
            from app.database.crud.server_squad import get_random_trial_squad_uuid

            trial_squad_uuid = await get_random_trial_squad_uuid(db)
            trial_squads_list = [trial_squad_uuid] if trial_squad_uuid else []

        # Бонус приглашённому — поверх тарифной либо глобальной длительности;
        # срок фиксируется в pending-подписке и сохраняется при активации.
        trial_duration = get_effective_trial_days(db_user, trial_duration)

        # Создаем pending триальную подписку
        pending_subscription = await create_pending_trial_subscription(
            db=db,
            user_id=db_user.id,
            duration_days=trial_duration,
            traffic_limit_gb=trial_traffic,
            device_limit=trial_devices,
            connected_squads=trial_squads_list,
            payment_method=f'trial_{payment_method}',
            total_price_kopeks=trial_price_kopeks,
            tariff_id=tariff_id_for_trial,
        )

        if not pending_subscription:
            await callback.answer('❌ Не удалось подготовить заказ. Попробуйте позже.', show_alert=True)
            return

        traffic_label = 'Безлимит' if trial_traffic == 0 else f'{trial_traffic} ГБ'

        if payment_method == 'stars':
            # Оплата через Telegram Stars
            stars_count = settings.rubles_to_stars(settings.kopeks_to_rubles(trial_price_kopeks))

            await callback.bot.send_invoice(
                chat_id=callback.from_user.id,
                title=texts.t('PAID_TRIAL_INVOICE_TITLE', 'Пробная подписка на {days} дней').format(
                    days=trial_duration
                ),
                description=(
                    f'{texts.t("PERIOD", "Период")}: {trial_duration} {texts.t("DAYS", "дней")}\n'
                    f'{texts.t("DEVICES", "Устройства")}: {trial_devices}\n'
                    f'{texts.t("TRAFFIC", "Трафик")}: {traffic_label}'
                ),
                payload=f'trial_{pending_subscription.id}',
                provider_token='',
                currency='XTR',
                prices=[
                    types.LabeledPrice(label=texts.t('PAID_TRIAL_STARS_LABEL', 'Пробная подписка'), amount=stars_count)
                ],
            )

            await callback.message.edit_text(
                texts.t(
                    'PAID_TRIAL_STARS_WAITING',
                    '⭐ Для оплаты пробной подписки нажмите кнопку оплаты в сообщении выше.\n\n'
                    'После успешной оплаты подписка будет активирована автоматически.',
                ),
                reply_markup=get_back_keyboard(db_user.language),
                parse_mode='HTML',
            )

        elif payment_method == 'yookassa_sbp':
            # Оплата через YooKassa СБП
            payment_result = await payment_service.create_yookassa_sbp_payment(
                db=db,
                amount_kopeks=trial_price_kopeks,
                description=texts.t('PAID_TRIAL_PAYMENT_DESC', 'Пробная подписка на {days} дней').format(
                    days=trial_duration
                ),
                user_id=db_user.id,
                metadata={
                    'type': 'trial',
                    'subscription_id': pending_subscription.id,
                    'user_id': db_user.id,
                },
            )

            if not payment_result or not payment_result.get('confirmation_url'):
                await callback.answer('❌ Не удалось создать платеж. Попробуйте позже.', show_alert=True)
                return

            qr_url = payment_result.get('qr_code_url') or payment_result.get('confirmation_url')

            await callback.message.edit_text(
                texts.t(
                    'PAID_TRIAL_YOOKASSA_SBP',
                    '🏦 <b>Оплата через СБП</b>\n\n'
                    'Отсканируйте QR-код или перейдите по ссылке для оплаты.\n\n'
                    '💰 Сумма: {amount}',
                ).format(amount=settings.format_price(trial_price_kopeks)),
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [InlineKeyboardButton(text='💳 Оплатить', url=qr_url)],
                        [InlineKeyboardButton(text=texts.BACK, callback_data='trial_activate')],
                    ]
                ),
                parse_mode='HTML',
            )

        elif payment_method == 'yookassa':
            # Оплата через YooKassa карта
            payment_result = await payment_service.create_yookassa_payment(
                db=db,
                user_id=db_user.id,
                amount_kopeks=trial_price_kopeks,
                description=texts.t('PAID_TRIAL_PAYMENT_DESC', 'Пробная подписка на {days} дней').format(
                    days=trial_duration
                ),
                metadata={
                    'type': 'trial',
                    'subscription_id': pending_subscription.id,
                    'user_id': db_user.id,
                },
            )

            if not payment_result or not payment_result.get('confirmation_url'):
                await callback.answer('❌ Не удалось создать платеж. Попробуйте позже.', show_alert=True)
                return

            await callback.message.edit_text(
                texts.t(
                    'PAID_TRIAL_YOOKASSA_CARD',
                    '💳 <b>Оплата картой</b>\n\nНажмите кнопку ниже для перехода к оплате.\n\n💰 Сумма: {amount}',
                ).format(amount=settings.format_price(trial_price_kopeks)),
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [InlineKeyboardButton(text='💳 Оплатить', url=payment_result['confirmation_url'])],
                        [InlineKeyboardButton(text=texts.BACK, callback_data='trial_activate')],
                    ]
                ),
                parse_mode='HTML',
            )

        elif payment_method == 'cryptobot':
            # Оплата через CryptoBot
            # Конвертируем копейки в USD
            from app.utils.currency_converter import currency_converter

            try:
                usd_rate = await currency_converter.get_usd_to_rub_rate()
            except Exception as rate_error:
                logger.warning('Не удалось получить курс USD', rate_error=rate_error)
                usd_rate = 95.0

            amount_rubles = trial_price_kopeks / 100
            amount_usd = round(amount_rubles / usd_rate, 2)
            if amount_usd < 1:
                amount_usd = 1.0

            payment_result = await payment_service.create_cryptobot_payment(
                db=db,
                user_id=db_user.id,
                amount_usd=amount_usd,
                asset=settings.CRYPTOBOT_DEFAULT_ASSET,
                description=texts.t('PAID_TRIAL_PAYMENT_DESC', 'Пробная подписка на {days} дней').format(
                    days=trial_duration
                ),
                payload=f'trial_{pending_subscription.id}_{db_user.id}',
            )

            payment_url = (
                (
                    payment_result.get('mini_app_invoice_url')
                    or payment_result.get('bot_invoice_url')
                    or payment_result.get('web_app_invoice_url')
                )
                if payment_result
                else None
            )

            if not payment_result or not payment_url:
                await callback.answer('❌ Не удалось создать платеж. Попробуйте позже.', show_alert=True)
                return

            await callback.message.edit_text(
                texts.t(
                    'PAID_TRIAL_CRYPTOBOT',
                    '🪙 <b>Оплата криптовалютой</b>\n\n'
                    'Нажмите кнопку ниже для перехода к оплате.\n\n'
                    '💰 Сумма: {amount}',
                ).format(amount=settings.format_price(trial_price_kopeks)),
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [InlineKeyboardButton(text='🪙 Оплатить', url=payment_url)],
                        [
                            InlineKeyboardButton(
                                text=texts.t('CHECK_PAYMENT', '🔄 Проверить оплату'),
                                callback_data=f'check_trial_cryptobot_{pending_subscription.id}',
                            )
                        ],
                        [InlineKeyboardButton(text=texts.BACK, callback_data='trial_activate')],
                    ]
                ),
                parse_mode='HTML',
            )

        elif payment_method == 'heleket':
            # Оплата через Heleket
            payment_result = await payment_service.create_heleket_payment(
                db=db,
                user_id=db_user.id,
                amount_kopeks=trial_price_kopeks,
                description=texts.t('PAID_TRIAL_PAYMENT_DESC', 'Пробная подписка на {days} дней').format(
                    days=trial_duration
                ),
                language=db_user.language,
            )

            if not payment_result or not payment_result.get('payment_url'):
                await callback.answer('❌ Не удалось создать платеж. Попробуйте позже.', show_alert=True)
                return

            await callback.message.edit_text(
                texts.t(
                    'PAID_TRIAL_HELEKET',
                    '🪙 <b>Оплата криптовалютой (Heleket)</b>\n\n'
                    'Нажмите кнопку ниже для перехода к оплате.\n\n'
                    '💰 Сумма: {amount}',
                ).format(amount=settings.format_price(trial_price_kopeks)),
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [InlineKeyboardButton(text='🪙 Оплатить', url=payment_result['payment_url'])],
                        [
                            InlineKeyboardButton(
                                text=texts.t('CHECK_PAYMENT', '🔄 Проверить оплату'),
                                callback_data=f'check_trial_heleket_{pending_subscription.id}',
                            )
                        ],
                        [InlineKeyboardButton(text=texts.BACK, callback_data='trial_activate')],
                    ]
                ),
                parse_mode='HTML',
            )

        elif payment_method == 'mulenpay':
            # Оплата через MulenPay
            payment_result = await payment_service.create_mulenpay_payment(
                db=db,
                user_id=db_user.id,
                amount_kopeks=trial_price_kopeks,
                description=texts.t('PAID_TRIAL_PAYMENT_DESC', 'Пробная подписка на {days} дней').format(
                    days=trial_duration
                ),
                language=db_user.language,
            )

            if not payment_result or not payment_result.get('payment_url'):
                await callback.answer('❌ Не удалось создать платеж. Попробуйте позже.', show_alert=True)
                return

            mulenpay_name = settings.get_mulenpay_display_name()
            await callback.message.edit_text(
                texts.t(
                    'PAID_TRIAL_MULENPAY',
                    '💳 <b>Оплата через {name}</b>\n\nНажмите кнопку ниже для перехода к оплате.\n\n💰 Сумма: {amount}',
                ).format(name=mulenpay_name, amount=settings.format_price(trial_price_kopeks)),
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [InlineKeyboardButton(text='💳 Оплатить', url=payment_result['payment_url'])],
                        [
                            InlineKeyboardButton(
                                text=texts.t('CHECK_PAYMENT', '🔄 Проверить оплату'),
                                callback_data=f'check_trial_mulenpay_{pending_subscription.id}',
                            )
                        ],
                        [InlineKeyboardButton(text=texts.BACK, callback_data='trial_activate')],
                    ]
                ),
                parse_mode='HTML',
            )

        elif payment_method == 'pal24':
            # Оплата через PAL24
            payment_result = await payment_service.create_pal24_payment(
                db=db,
                user_id=db_user.id,
                amount_kopeks=trial_price_kopeks,
                description=texts.t('PAID_TRIAL_PAYMENT_DESC', 'Пробная подписка на {days} дней').format(
                    days=trial_duration
                ),
                language=db_user.language,
            )

            if not payment_result or not payment_result.get('payment_url'):
                await callback.answer('❌ Не удалось создать платеж. Попробуйте позже.', show_alert=True)
                return

            await callback.message.edit_text(
                texts.t(
                    'PAID_TRIAL_PAL24',
                    '💳 <b>Оплата через PayPalych</b>\n\n'
                    'Нажмите кнопку ниже для перехода к оплате.\n\n'
                    '💰 Сумма: {amount}',
                ).format(amount=settings.format_price(trial_price_kopeks)),
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [InlineKeyboardButton(text='💳 Оплатить', url=payment_result['payment_url'])],
                        [
                            InlineKeyboardButton(
                                text=texts.t('CHECK_PAYMENT', '🔄 Проверить оплату'),
                                callback_data=f'check_trial_pal24_{pending_subscription.id}',
                            )
                        ],
                        [InlineKeyboardButton(text=texts.BACK, callback_data='trial_activate')],
                    ]
                ),
                parse_mode='HTML',
            )

        elif payment_method == 'wata':
            # Оплата через WATA
            payment_result = await payment_service.create_wata_payment(
                db=db,
                user_id=db_user.id,
                amount_kopeks=trial_price_kopeks,
                description=texts.t('PAID_TRIAL_PAYMENT_DESC', 'Пробная подписка на {days} дней').format(
                    days=trial_duration
                ),
                language=db_user.language,
            )

            if not payment_result or not payment_result.get('payment_url'):
                await callback.answer('❌ Не удалось создать платеж. Попробуйте позже.', show_alert=True)
                return

            await callback.message.edit_text(
                texts.t(
                    'PAID_TRIAL_WATA',
                    '💳 <b>Оплата через WATA</b>\n\nНажмите кнопку ниже для перехода к оплате.\n\n💰 Сумма: {amount}',
                ).format(amount=settings.format_price(trial_price_kopeks)),
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [InlineKeyboardButton(text='💳 Оплатить', url=payment_result['payment_url'])],
                        [
                            InlineKeyboardButton(
                                text=texts.t('CHECK_PAYMENT', '🔄 Проверить оплату'),
                                callback_data=f'check_trial_wata_{pending_subscription.id}',
                            )
                        ],
                        [InlineKeyboardButton(text=texts.BACK, callback_data='trial_activate')],
                    ]
                ),
                parse_mode='HTML',
            )

        elif payment_method == 'platega':
            # Оплата через Platega
            active_methods = settings.get_platega_active_methods()
            if not active_methods:
                await callback.answer('❌ Platega не настроена', show_alert=True)
                return

            # Используем первый активный метод
            method_code = active_methods[0]

            payment_result = await payment_service.create_platega_payment(
                db=db,
                user_id=db_user.id,
                amount_kopeks=trial_price_kopeks,
                description=texts.t('PAID_TRIAL_PAYMENT_DESC', 'Пробная подписка на {days} дней').format(
                    days=trial_duration
                ),
                language=db_user.language,
                payment_method_code=method_code,
            )

            if not payment_result or not payment_result.get('redirect_url'):
                await callback.answer('❌ Не удалось создать платеж. Попробуйте позже.', show_alert=True)
                return

            platega_name = settings.get_platega_display_name()
            await callback.message.edit_text(
                texts.t(
                    'PAID_TRIAL_PLATEGA',
                    '💳 <b>Оплата через {provider}</b>\n\n'
                    'Нажмите кнопку ниже для перехода к оплате.\n\n'
                    '💰 Сумма: {amount}',
                ).format(provider=platega_name, amount=settings.format_price(trial_price_kopeks)),
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [InlineKeyboardButton(text='💳 Оплатить', url=payment_result['redirect_url'])],
                        [
                            InlineKeyboardButton(
                                text=texts.t('CHECK_PAYMENT', '🔄 Проверить оплату'),
                                callback_data=f'check_trial_platega_{pending_subscription.id}',
                            )
                        ],
                        [InlineKeyboardButton(text=texts.BACK, callback_data='trial_activate')],
                    ]
                ),
                parse_mode='HTML',
            )

        else:
            await callback.answer(f'❌ Неизвестный метод оплаты: {payment_method}', show_alert=True)
            return

        await callback.answer()

    except Exception as error:
        logger.error('Error processing trial payment method', payment_method=payment_method, error=error)
        await callback.answer('❌ Произошла ошибка при создании платежа. Попробуйте позже.', show_alert=True)


def register_handlers(dp: Dispatcher):
    update_traffic_prices()

    dp.callback_query.register(show_subscription_info, F.data == 'menu_subscription')

    # Multi-tariff: "My subscriptions" list and detail views
    from app.handlers.subscription.my_subscriptions import show_my_subscriptions, show_subscription_detail

    dp.callback_query.register(show_my_subscriptions, F.data == 'my_subscriptions')
    dp.callback_query.register(show_subscription_detail, F.data.startswith('sm:'))

    # Multi-tariff delegation handlers from subscription detail view
    from app.handlers.subscription.my_subscriptions import (
        handle_change_devices_menu,
        handle_device_management_menu,
        handle_subscription_delete_confirm,
        handle_subscription_delete_execute,
        handle_subscription_devices,
        handle_subscription_extend,
        handle_subscription_link,
        handle_subscription_traffic,
    )

    dp.callback_query.register(handle_subscription_link, F.data.startswith('sl:'))
    dp.callback_query.register(handle_subscription_extend, F.data.startswith('se:'))
    dp.callback_query.register(handle_subscription_traffic, F.data.startswith('st:'))
    dp.callback_query.register(handle_subscription_devices, F.data.startswith('sd:'))
    dp.callback_query.register(handle_subscription_delete_confirm, F.data.startswith('sub_del:'))
    dp.callback_query.register(handle_subscription_delete_execute, F.data.startswith('sub_del_yes:'))
    dp.callback_query.register(handle_change_devices_menu, F.data.startswith('change_devices_menu:'))
    dp.callback_query.register(handle_device_management_menu, F.data.startswith('device_management:'))

    # Subscription revoke (reissue)
    from app.handlers.subscription.revoke import (
        confirm_subscription_revoke,
        start_multi_revoke,
        start_subscription_revoke,
    )

    dp.callback_query.register(start_subscription_revoke, F.data == 'subscription_revoke')
    dp.callback_query.register(confirm_subscription_revoke, F.data == 'subscription_revoke_confirm')
    dp.callback_query.register(start_multi_revoke, F.data.startswith('sr:'))

    dp.callback_query.register(show_trial_offer, F.data == 'menu_trial')

    dp.callback_query.register(activate_trial, F.data.in_(['trial_activate', 'trial_activate_menu']))

    # Хендлеры платного триала
    dp.callback_query.register(handle_trial_pay_with_balance, F.data == 'trial_pay_with_balance')

    dp.callback_query.register(handle_trial_payment_method, F.data.startswith('trial_payment_'))

    dp.callback_query.register(
        start_subscription_purchase,
        F.data.in_(['menu_buy', 'subscription_buy', 'subscription_upgrade', 'subscription_purchase']),
    )

    dp.callback_query.register(handle_add_countries, F.data == 'subscription_add_countries')

    dp.callback_query.register(handle_switch_traffic, F.data == 'subscription_switch_traffic')

    dp.callback_query.register(confirm_switch_traffic, F.data.startswith('switch_traffic_'))

    dp.callback_query.register(execute_switch_traffic, F.data.startswith('confirm_switch_traffic_'))

    dp.callback_query.register(handle_change_devices, F.data == 'subscription_change_devices')

    dp.callback_query.register(confirm_change_devices, F.data.startswith('change_devices_'))

    dp.callback_query.register(execute_change_devices, F.data.startswith('confirm_change_devices_'))

    dp.callback_query.register(
        handle_extend_subscription,
        F.data.in_([SUBSCRIPTION_EXTEND_CALLBACK, MAIN_MENU_SUBSCRIPTION_EXTEND_CALLBACK]),
    )

    dp.callback_query.register(handle_reset_traffic, F.data == 'subscription_reset_traffic')

    dp.callback_query.register(confirm_add_devices, F.data.startswith('add_devices_'))

    dp.callback_query.register(confirm_extend_subscription, F.data.startswith('extend_period_'))

    dp.callback_query.register(confirm_reset_traffic, F.data == 'confirm_reset_traffic')

    dp.callback_query.register(select_period, F.data.startswith('period_'), SubscriptionStates.selecting_period)

    dp.callback_query.register(resume_stale_classic_period, F.data.startswith(STALE_PERIOD_CALLBACK_PREFIX))

    dp.callback_query.register(select_traffic, F.data.startswith('traffic_'), SubscriptionStates.selecting_traffic)

    dp.callback_query.register(
        select_devices,
        F.data.startswith('devices_') & ~F.data.in_(['devices_continue']),
        SubscriptionStates.selecting_devices,
    )

    dp.callback_query.register(devices_continue, F.data == 'devices_continue', SubscriptionStates.selecting_devices)

    dp.callback_query.register(
        confirm_purchase, F.data == 'subscription_confirm', SubscriptionStates.confirming_purchase
    )

    dp.callback_query.register(
        resume_subscription_checkout,
        F.data == 'subscription_resume_checkout',
    )

    dp.callback_query.register(
        return_to_saved_cart,
        F.data == 'return_to_saved_cart',
    )

    dp.callback_query.register(
        clear_saved_cart,
        F.data == 'clear_saved_cart',
    )

    dp.callback_query.register(handle_autopay_menu, F.data == 'subscription_autopay')

    # `autopay_enable`/`autopay_disable` остаются ради старых сообщений в чатах:
    # направление теперь берётся из состояния подписки, а не из callback_data.
    dp.callback_query.register(toggle_autopay, F.data.in_(['autopay_toggle', 'autopay_enable', 'autopay_disable']))

    dp.callback_query.register(show_autopay_days, F.data == 'autopay_set_days')

    dp.callback_query.register(show_autopay_period, F.data == 'autopay_set_period')

    dp.callback_query.register(handle_sbp_recurring_menu, F.data == 'sbp_recurring_menu')

    dp.callback_query.register(handle_sbp_recurring_enable, F.data == 'sbp_recurring_enable')

    dp.callback_query.register(handle_sbp_recurring_cancel, F.data == 'sbp_recurring_cancel')

    dp.callback_query.register(handle_cashera_recurring_enable, F.data == 'cashera_recurring_enable')

    dp.callback_query.register(handle_cashera_recurring_cancel, F.data == 'cashera_recurring_cancel')

    dp.callback_query.register(handle_subscription_config_back, F.data == 'subscription_config_back')

    dp.callback_query.register(handle_subscription_cancel, F.data.in_(SUBSCRIPTION_CANCEL_CALLBACKS))

    dp.callback_query.register(set_autopay_days, F.data.startswith('autopay_days_'))

    dp.callback_query.register(set_autopay_period, F.data.startswith('autopay_period_'))

    dp.callback_query.register(select_country, F.data.startswith('country_'), SubscriptionStates.selecting_countries)

    dp.callback_query.register(
        countries_continue, F.data == 'countries_continue', SubscriptionStates.selecting_countries
    )

    dp.callback_query.register(handle_manage_country, F.data.startswith('country_manage_'))

    dp.callback_query.register(apply_countries_changes, F.data == 'countries_apply')

    dp.callback_query.register(claim_discount_offer, F.data.startswith('claim_discount_'))

    dp.callback_query.register(
        handle_promo_offer_close,
        F.data == 'promo_offer_close',
    )

    dp.callback_query.register(handle_happ_download_request, F.data == 'subscription_happ_download')

    dp.callback_query.register(
        handle_happ_download_platform_choice,
        F.data.in_(
            [
                'happ_download_ios',
                'happ_download_android',
                'happ_download_pc',
                'happ_download_macos',
                'happ_download_windows',
            ]
        ),
    )

    dp.callback_query.register(handle_happ_download_close, F.data == 'happ_download_close')

    dp.callback_query.register(handle_happ_download_back, F.data == 'happ_download_back')

    dp.callback_query.register(handle_connect_subscription, F.data.startswith('subscription_connect'))

    dp.callback_query.register(handle_adblock_menu, F.data.regexp(r'^sub_adblock(?::\d+)?$'))
    dp.callback_query.register(handle_adblock_enable, F.data.regexp(r'^sub_adblock:enable(?::\d+)?$'))
    dp.callback_query.register(handle_adblock_disable, F.data.regexp(r'^sub_adblock:disable(?::\d+)?$'))

    dp.callback_query.register(handle_device_guide, F.data.startswith('device_guide_'))

    dp.callback_query.register(handle_app_selection, F.data.startswith('app_list_'))

    dp.callback_query.register(handle_specific_app_guide, F.data.startswith('app_') & ~F.data.startswith('app_list_'))

    dp.callback_query.register(handle_open_subscription_link, F.data.startswith('open_subscription_link'))

    dp.callback_query.register(handle_subscription_settings, F.data == 'subscription_settings')

    dp.callback_query.register(handle_toggle_daily_subscription_pause, F.data == 'toggle_daily_subscription_pause')

    dp.callback_query.register(handle_no_traffic_packages, F.data == 'no_traffic_packages')

    dp.callback_query.register(handle_device_management, F.data == 'subscription_manage_devices')

    dp.callback_query.register(handle_devices_page, F.data.startswith('devices_page_'))

    dp.callback_query.register(handle_single_device_reset, F.data.regexp(r'^reset_device_\d+_\d+$'))

    # Локальное переименование устройства (alias). Callback пускает FSM-prompt,
    # текстовый handler ловит ответ юзера (см. process_device_rename ниже).
    # NB: `SubscriptionStates` уже импортирован на уровне модуля (строка 107) —
    # повторный локальный `from app.states import …` превратил бы имя в local
    # и сломал бы строку 4197 с UnboundLocalError на старте.
    from app.handlers.subscription.devices import (
        cancel_device_rename,
        process_device_rename,
        start_device_rename,
    )

    dp.callback_query.register(start_device_rename, F.data.regexp(r'^device_rename_\d+_\d+$'))
    # Кнопка «Отмена» в промпте переименования — чистит FSM и возвращает список.
    dp.callback_query.register(cancel_device_rename, F.data == 'device_rename_cancel')
    # F.text — игнорируем стикеры/фото/voice пока юзер в FSM, иначе
    # message.text==None трактуется как пустая строка и очищает alias.
    dp.message.register(process_device_rename, SubscriptionStates.renaming_device, F.text)

    dp.callback_query.register(show_device_connection_help, F.data == 'device_connection_help')

    # Регистрируем обработчики покупки по тарифам
    from .tariff_purchase import register_tariff_purchase_handlers

    register_tariff_purchase_handlers(dp)

    # Регистрируем обработчик для простой покупки
    dp.callback_query.register(handle_simple_subscription_purchase, F.data == 'simple_subscription_purchase')


async def handle_simple_subscription_purchase(
    callback: types.CallbackQuery,
    state: FSMContext,
    db_user: User,
    db: AsyncSession,
):
    """Обрабатывает простую покупку подписки."""
    texts = get_texts(db_user.language)

    if not settings.SIMPLE_SUBSCRIPTION_ENABLED:
        await callback.answer('❌ Простая покупка подписки временно недоступна', show_alert=True)
        return

    # Определяем ограничение по устройствам для текущего режима
    simple_device_limit = resolve_simple_subscription_device_limit()

    # Проверяем, есть ли у пользователя активная подписка
    from app.database.crud.subscription import get_subscription_by_user_id

    current_subscription = await get_subscription_by_user_id(db, db_user.id)

    # Если у пользователя уже есть активная подписка, продлеваем её
    if current_subscription and current_subscription.is_active:
        # При продлении используем текущие устройства подписки, а не дефолтные
        extend_device_limit = current_subscription.device_limit or simple_device_limit
        # Используем максимум из текущего и дефолтного
        extend_device_limit = max(simple_device_limit, extend_device_limit)

        # Продлеваем существующую подписку
        await _extend_existing_subscription(
            callback=callback,
            db_user=db_user,
            db=db,
            current_subscription=current_subscription,
            period_days=settings.SIMPLE_SUBSCRIPTION_PERIOD_DAYS,
            device_limit=extend_device_limit,
            traffic_limit_gb=settings.SIMPLE_SUBSCRIPTION_TRAFFIC_GB,
            squad_uuid=settings.SIMPLE_SUBSCRIPTION_SQUAD_UUID,
            state=state,
        )
        return

    # Подготовим параметры простой подписки
    subscription_params = {
        'period_days': settings.SIMPLE_SUBSCRIPTION_PERIOD_DAYS,
        'device_limit': simple_device_limit,
        'traffic_limit_gb': settings.SIMPLE_SUBSCRIPTION_TRAFFIC_GB,
        'squad_uuid': settings.SIMPLE_SUBSCRIPTION_SQUAD_UUID,
    }

    # Сохраняем параметры в состояние
    await state.update_data(subscription_params=subscription_params)

    # Проверяем баланс пользователя
    user_balance_kopeks = getattr(db_user, 'balance_kopeks', 0)
    # Рассчитываем цену подписки
    price_kopeks, price_breakdown = await _calculate_simple_subscription_price(
        db,
        subscription_params,
        user=db_user,
        resolved_squad_uuid=subscription_params.get('squad_uuid'),
    )
    logger.debug(
        'SIMPLE_SUBSCRIPTION_PURCHASE_PRICE | user= | total= | base= | traffic= | devices= | servers= | discount',
        db_user_id=db_user.id,
        price_kopeks=price_kopeks,
        price_breakdown=price_breakdown.get('base_price', 0),
        price_breakdown_2=price_breakdown.get('traffic_price', 0),
        price_breakdown_3=price_breakdown.get('devices_price', 0),
        price_breakdown_4=price_breakdown.get('servers_price', 0),
        price_breakdown_5=price_breakdown.get('total_discount', 0),
    )
    traffic_text = (
        'Безлимит' if subscription_params['traffic_limit_gb'] == 0 else f'{subscription_params["traffic_limit_gb"]} ГБ'
    )

    if user_balance_kopeks >= price_kopeks:
        # Если баланс достаточный, предлагаем оплатить с баланса
        simple_lines = [
            '⚡ <b>Простая покупка подписки</b>',
            '',
            f'📅 Период: {subscription_params["period_days"]} дней',
        ]

        if settings.is_devices_selection_enabled():
            simple_lines.append(f'📱 Устройства: {subscription_params["device_limit"]}')

        simple_lines.extend(
            [
                f'📊 Трафик: {traffic_text}',
                f'🌍 Сервер: {"Любой доступный" if not subscription_params["squad_uuid"] else "Выбранный"}',
                '',
                f'💰 Стоимость: {settings.format_price(price_kopeks, round_kopeks=False)}',
                f'💳 Ваш баланс: {settings.format_price(user_balance_kopeks, round_kopeks=False)}',
                '',
                'Вы можете оплатить подписку с баланса или выбрать другой способ оплаты.',
            ]
        )

        message_text = '\n'.join(simple_lines)

        keyboard = types.InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    types.InlineKeyboardButton(
                        text='✅ Оплатить с баланса', callback_data='simple_subscription_pay_with_balance'
                    )
                ],
                [
                    types.InlineKeyboardButton(
                        text='💳 Другие способы оплаты', callback_data='simple_subscription_other_payment_methods'
                    )
                ],
                [types.InlineKeyboardButton(text=texts.BACK, callback_data='subscription_purchase')],
            ]
        )
    else:
        # Если баланс недостаточный, предлагаем внешние способы оплаты
        simple_lines = [
            '⚡ <b>Простая покупка подписки</b>',
            '',
            f'📅 Период: {subscription_params["period_days"]} дней',
        ]

        if settings.is_devices_selection_enabled():
            simple_lines.append(f'📱 Устройства: {subscription_params["device_limit"]}')

        simple_lines.extend(
            [
                f'📊 Трафик: {traffic_text}',
                f'🌍 Сервер: {"Любой доступный" if not subscription_params["squad_uuid"] else "Выбранный"}',
                '',
                f'💰 Стоимость: {settings.format_price(price_kopeks, round_kopeks=False)}',
                f'💳 Ваш баланс: {settings.format_price(user_balance_kopeks, round_kopeks=False)}',
                '',
                'Выберите способ оплаты:',
            ]
        )

        message_text = '\n'.join(simple_lines)

        keyboard = _get_simple_subscription_payment_keyboard(db_user.language)

    await callback.message.edit_text(message_text, reply_markup=keyboard, parse_mode='HTML')

    await state.set_state(SubscriptionStates.waiting_for_simple_subscription_payment_method)
    await callback.answer()


def _calculate_simple_extension_end_date(
    subscription: Subscription,
    period_days: int,
    current_time: datetime,
    *,
    converted_days_only_trial: bool,
    trial_carry_over: timedelta = timedelta(),
) -> datetime:
    """Дата окончания после классического продления simple-подписки.

    Конверсия ``days_only``-триала с известной базовой датой стартует от момента
    покупки и добавляет только перенесённый реферальный хвост. Остальные случаи
    (legacy-триал без базы, схема ``levels``, платная подписка) сохраняют прежнее
    правило: продлеваем от ``end_date``, если она в будущем, иначе от текущего
    времени.
    """
    if converted_days_only_trial:
        return current_time + timedelta(days=period_days) + trial_carry_over

    end_date = subscription.end_date
    if end_date is not None and end_date > current_time:
        return end_date + timedelta(days=period_days)
    return current_time + timedelta(days=period_days)


async def _extend_existing_subscription(
    callback: types.CallbackQuery,
    db_user: User,
    db: AsyncSession,
    current_subscription: Subscription,
    period_days: int,
    device_limit: int,
    traffic_limit_gb: int,
    squad_uuid: str,
    state: FSMContext | None = None,
):
    """Продлевает существующую подписку."""
    from app.database.crud.transaction import create_transaction
    from app.database.crud.user import lock_user_for_pricing, subtract_user_balance
    from app.database.models import TransactionType
    from app.services.grace_access_echo import undo_grace_overlay_echo
    from app.services.subscription_service import SubscriptionService

    db_user = await lock_user_for_pricing(db, db_user.id)
    texts = get_texts(db_user.language)
    # Снимаем до возможного rollback: после него ORM-объект протухает.
    purchase_user_id = db_user.id

    # Рассчитываем цену подписки (group discounts per-category)
    subscription_params = {
        'period_days': period_days,
        'device_limit': device_limit,
        'traffic_limit_gb': traffic_limit_gb,
        'squad_uuid': squad_uuid,
    }
    price_kopeks, price_breakdown = await _calculate_simple_subscription_price(
        db,
        subscription_params,
        user=db_user,
        resolved_squad_uuid=squad_uuid,
    )

    # PricingEngine already applies promo-offer discount inside calculate_classic_new_subscription_price.
    # Only determine whether to consume the offer (zero it out after use).
    from app.utils.promo_offer import get_user_active_promo_discount_percent

    consume_promo = get_user_active_promo_discount_percent(db_user) > 0
    saved_promo_percent = int(getattr(db_user, 'promo_offer_discount_percent', 0) or 0) if consume_promo else 0
    saved_promo_source = getattr(db_user, 'promo_offer_discount_source', None) if saved_promo_percent else None
    saved_promo_expires = getattr(db_user, 'promo_offer_discount_expires_at', None) if saved_promo_percent else None
    promo_state = (saved_promo_percent, saved_promo_source, saved_promo_expires) if saved_promo_percent else None
    logger.warning(
        'SIMPLE_SUBSCRIPTION_EXTEND_PRICE | user= | total= | base= | traffic= | devices= | servers= | discount= | device_limit',
        db_user_id=db_user.id,
        price_kopeks=price_kopeks,
        price_breakdown=price_breakdown.get('base_price', 0),
        price_breakdown_2=price_breakdown.get('traffic_price', 0),
        price_breakdown_3=price_breakdown.get('devices_price', 0),
        price_breakdown_4=price_breakdown.get('servers_price', 0),
        price_breakdown_5=price_breakdown.get('total_discount', 0),
        device_limit=device_limit,
    )

    # Проверяем баланс пользователя (при 100% скидке — пропускаем)
    if price_kopeks > 0 and db_user.balance_kopeks < price_kopeks:
        missing_kopeks = price_kopeks - db_user.balance_kopeks
        message_text = texts.t(
            'ADDON_INSUFFICIENT_FUNDS_MESSAGE',
            (
                '⚠️ <b>Недостаточно средств</b>\n\n'
                'Стоимость услуги: {required}\n'
                'На балансе: {balance}\n'
                'Не хватает: {missing}\n\n'
                'Выберите способ пополнения. Сумма подставится автоматически.'
            ),
        ).format(
            required=texts.format_price(price_kopeks, round_kopeks=False),
            balance=texts.format_price(db_user.balance_kopeks, round_kopeks=False),
            missing=texts.format_price(missing_kopeks, round_kopeks=False),
        )

        # Подготовим данные для сохранения в корзину

        cart_data = {
            'cart_mode': 'extend',
            'subscription_id': current_subscription.id,
            'period_days': period_days,
            'total_price': price_kopeks,
            'user_id': db_user.id,
            'saved_cart': True,
            'missing_amount': missing_kopeks,
            'return_to_cart': True,
            'description': f'Продление подписки на {period_days} дней',
            'device_limit': device_limit,
            'devices': device_limit,
            'traffic_limit_gb': traffic_limit_gb,
            'traffic_gb': traffic_limit_gb,
            'squad_uuid': squad_uuid,
            'countries': [squad_uuid] if squad_uuid else [],
            'consume_promo_offer': consume_promo,
        }

        await _show_insufficient_checkout(
            callback,
            db_user,
            db,
            cart_data,
            missing_kopeks,
            message_text,
            resume_callback=None,
            state=state,
        )
        await callback.answer()
        return

    # A bound checkout is one-shot: the token was captured when the shortage
    # screen was rendered.  Resolve it from that binding (FSM/Redis), not from
    # "the live cart", so a provider payment that already deleted the cart
    # cannot turn this stale callback into a second plain renewal.
    state_data = await state.get_data() if state else {}
    expected_binding = {
        'action': 'extend',
        'subscription_id': current_subscription.id,
        'tariff_id': None,
        'period_days': period_days,
    }
    manual_token, checkout_busy = await _claim_screen_checkout(
        callback, db_user.id, state_data, expected_binding, renewal=True
    )
    if checkout_busy:
        await callback.answer(
            '⚠️ Этот заказ уже обрабатывается оплатой. Дождитесь результата.',
            show_alert=True,
        )
        return
    success = await subtract_user_balance(
        db,
        db_user,
        price_kopeks,
        f'Продление подписки на {period_days} дней',
        consume_promo_offer=consume_promo,
        mark_as_paid_subscription=True,
    )

    if not success:
        await release_manual_checkout(db_user.id, manual_token)
        await callback.answer('⚠ Ошибка списания средств', show_alert=True)
        return

    # После списания любые ошибки до commit обязаны вернуть деньги: баланс уже
    # закоммичен subtract_user_balance.
    try:
        # Оверлей грейса, осевший в подписке (v4.10–4.11), — не её срок: возвращаем
        # до расчёта остатка триала и даты продления, иначе хвост посчитается от
        # даты конца грейса. Тот же порядок, что в общем CRUD и confirm_purchase.
        await undo_grace_overlay_echo(db, current_subscription)

        # Обновляем параметры подписки
        current_time = datetime.now(UTC)
        old_end_date = current_subscription.end_date

        # Дельту считаем ДО сброса is_trial: помощник возвращает ноль для не-триала.
        # Спец-ветка «оплата стартует от now + только реферальный хвост» применима
        # только к days_only с известной базовой датой; legacy-строки и levels
        # остаются на прежнем правиле ``end_date + period_days``.
        is_days_only_referral_conversion = bool(
            current_subscription.is_trial
            and current_subscription.base_trial_end_date is not None
            and settings.is_referral_days_only_scheme()
        )
        trial_carry_over = (
            get_trial_carry_over_delta(current_subscription, current_time)
            if is_days_only_referral_conversion
            else timedelta()
        )

        # Обновляем параметры в зависимости от типа текущей подписки
        if current_subscription.is_trial:
            # При продлении триальной подписки переводим её в обычную
            current_subscription.is_trial = False
            # Учёт реферального остатка относится к триалу — на платной строке не нужен.
            current_subscription.trial_referral_seconds = None
            apply_trial_conversion_defaults(current_subscription)
            current_subscription.status = 'active'
            # Убираем ограничения с триальной подписки
            current_subscription.traffic_limit_gb = traffic_limit_gb
            current_subscription.device_limit = device_limit
            # Если указан squad_uuid, добавляем его к существующим серверам
            if squad_uuid and squad_uuid not in current_subscription.connected_squads:
                # Используем += для безопасного добавления в список SQLAlchemy
                current_subscription.connected_squads = current_subscription.connected_squads + [squad_uuid]
        else:
            # Для обычной подписки просто продлеваем
            # Обновляем трафик и устройства, если нужно
            if traffic_limit_gb != 0:  # Если не безлимит, обновляем
                current_subscription.traffic_limit_gb = traffic_limit_gb
            current_subscription.device_limit = max(current_subscription.device_limit, device_limit)
            # Если указан squad_uuid и его ещё нет в подписке, добавляем
            if squad_uuid and squad_uuid not in current_subscription.connected_squads:
                # Используем += для безопасного добавления в список SQLAlchemy
                current_subscription.connected_squads = current_subscription.connected_squads + [squad_uuid]

        # Продлеваем подписку
        new_end_date = _calculate_simple_extension_end_date(
            current_subscription,
            period_days,
            current_time,
            converted_days_only_trial=is_days_only_referral_conversion,
            trial_carry_over=trial_carry_over,
        )

        current_subscription.end_date = new_end_date
        if is_days_only_referral_conversion:
            # Платный период стартует от момента покупки — как в общем CRUD.
            current_subscription.start_date = current_time
        current_subscription.updated_at = current_time

        # Сохраняем изменения
        await db.commit()
    except Exception as purchase_error:
        logger.error('Ошибка сохранения продления подписки', error=purchase_error, exc_info=True)
        try:
            await db.rollback()
        except Exception:
            pass
        refunded = await _refund_failed_purchase(
            db,
            db_user,
            price_kopeks,
            'Возврат: ошибка продления подписки',
            promo_state=promo_state,
            user_id=purchase_user_id,
        )
        # Release the claim only when the debit was actually undone.  If the
        # refund failed, keep it so a late provider payment cannot charge the
        # same period twice.
        if refunded:
            await release_manual_checkout(purchase_user_id, manual_token)
        await callback.answer('⚠ Ошибка продления подписки', show_alert=True)
        return
    await finish_manual_checkout(db_user.id, manual_token)
    await db.refresh(current_subscription)
    await db.refresh(db_user)

    # Обновляем пользователя в Remnawave
    subscription_service = SubscriptionService()
    try:
        remnawave_result = await subscription_service.update_remnawave_user(
            db,
            current_subscription,
            reset_traffic=settings.RESET_TRAFFIC_ON_PAYMENT,
            reset_reason='продление подписки',
        )
        if remnawave_result:
            logger.info('✅ RemnaWave обновлен успешно')
        else:
            logger.error('⚠ ОШИБКА ОБНОВЛЕНИЯ REMNAWAVE')
    except Exception as e:
        logger.error('⚠ ИСКЛЮЧЕНИЕ ПРИ ОБНОВЛЕНИИ REMNAWAVE', error=e)
        from app.services.remnawave_retry_queue import remnawave_retry_queue

        remnawave_retry_queue.enqueue(
            subscription_id=current_subscription.id,
            user_id=db_user.id,
            action='update',
        )

    # Создаём транзакцию
    transaction = await create_transaction(
        db=db,
        user_id=db_user.id,
        type=TransactionType.SUBSCRIPTION_PAYMENT,
        amount_kopeks=price_kopeks,
        description=f'Продление подписки на {period_days} дней',
    )

    from app.services.referral_purchase_service import register_first_purchase_after_purchase

    first_purchase_result = await register_first_purchase_after_purchase(
        referee_id=db_user.id,
        subscription_id=current_subscription.id,
        duration_days=period_days,
        paid_amount_kopeks=price_kopeks,
        source='bot_simple_subscription_extend',
        bot=callback.bot,
    )

    if first_purchase_result.status == 'rewarded':
        # Награда днями записана из другой сессии и уже закоммичена, а объект
        # этой сессии помнит срок до награды. Перечитываем подписку и
        # пользователя, чтобы админское уведомление и сообщение об успешном
        # продлении показали срок вместе с бонусными днями.
        await db.refresh(current_subscription)
        await db.refresh(db_user)
        new_end_date = current_subscription.end_date

    # Отправляем уведомление админу
    try:
        notification_service = AdminNotificationService(callback.bot)
        await notification_service.send_subscription_extension_notification(
            db,
            db_user,
            current_subscription,
            transaction,
            period_days,
            old_end_date,
            new_end_date=new_end_date,
            balance_after=db_user.balance_kopeks,
        )
    except Exception as e:
        logger.error('Ошибка отправки уведомления о продлении', error=e)

    # Отправляем сообщение пользователю
    success_message = (
        '✅ Подписка успешно продлена!\n\n'
        f'⏰ Добавлено: {period_days} дней\n'
        f'Действует до: {format_local_datetime(new_end_date, "%d.%m.%Y %H:%M")}\n\n'
        f'💰 Списано: {texts.format_price(price_kopeks, round_kopeks=False)}'
    )

    # Если это была триальная подписка, добавляем информацию о преобразовании
    if current_subscription.is_trial:
        success_message += '\n🎯 Триальная подписка преобразована в платную'

    await callback.message.edit_text(success_message, reply_markup=get_back_keyboard(db_user.language))

    logger.info(
        '✅ Пользователь продлил подписку на дней за ₽',
        telegram_id=db_user.telegram_id,
        period_days=period_days,
        price_kopeks=price_kopeks / 100,
    )
    await callback.answer()
