import html
from collections.abc import Iterable
from decimal import Decimal, InvalidOperation

import structlog
from aiogram import Dispatcher, F, types
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import InaccessibleMessage
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.crud.transaction import get_user_transactions
from app.database.models import TransactionType, User
from app.handlers.subscription.autopay import handle_confirm_unlink, handle_saved_cards_list, handle_unlink_card
from app.keyboards.inline import (
    get_back_keyboard,
    get_balance_keyboard,
    get_pagination_keyboard,
    get_payment_methods_keyboard,
)
from app.keyboards.topup_amounts import get_topup_sum_keyboard, resolve_config_method_id
from app.localization.texts import get_texts
from app.services.payment_method_config_service import DEFAULT_QUICK_AMOUNTS, get_methods_amount_limits
from app.services.subscription_invoice import (
    CHECKOUT_LIVE,
    bind_buttons,
    clear_checkout_state,
    inspect_checkout,
    invoice_context,
    split_checkout,
)
from app.states import BalanceStates
from app.utils.decorators import error_handler
from app.utils.payment_button_styles import styled_button
from app.utils.payment_utils import (
    DEFAULT_TOPUP_MAX_KOPEKS,
    DEFAULT_TOPUP_MIN_KOPEKS,
    format_max_rubles,
    format_min_rubles,
    get_payment_methods_text,
    payment_amount_error_text,
    payment_amount_range_error,
    payment_methods_unavailable_text,
    payment_support_keyboard,
    payment_support_text,
    topup_amount_select_text,
)
from app.utils.timezone import format_local_datetime


logger = structlog.get_logger(__name__)

TRANSACTIONS_PER_PAGE = 10

# Границы ручного ввода в рублях. Сравнивать Decimal с ними обязательно ДО
# умножения на 100: у сумм вроде ``1e999999`` умножение поднимает
# ``decimal.Overflow``, а ``int()`` попытался бы построить число гигантского
# размера. Сравнение Decimal с int дешёвое, точное и не переполняется.
DEFAULT_TOPUP_MIN_RUBLES = Decimal(DEFAULT_TOPUP_MIN_KOPEKS) / 100
DEFAULT_TOPUP_MAX_RUBLES = Decimal(DEFAULT_TOPUP_MAX_KOPEKS) / 100

CREDIT_TRANSACTION_TYPES: frozenset[str] = frozenset(
    {
        TransactionType.DEPOSIT.value,
        TransactionType.REFERRAL_REWARD.value,
        TransactionType.REFUND.value,
        TransactionType.POLL_REWARD.value,
    }
)


async def route_payment_by_method(
    message: types.Message, db_user: User, amount_kopeks: int, state: FSMContext, payment_method: str
) -> bool:
    """
    Роутер платежей по методу оплаты.

    Args:
        message: Сообщение для ответа
        db_user: Пользователь БД
        amount_kopeks: Сумма в копейках
        state: FSM состояние
        payment_method: Метод оплаты (yookassa, stars, cryptobot и т.д.)

    Returns:
        True если платеж обработан, False если метод неизвестен
    """
    if payment_method == 'stars':
        from .stars import process_stars_payment_amount

        await process_stars_payment_amount(message, db_user, amount_kopeks, state)
        return True

    # Все остальные методы требуют сессию БД
    from app.database.database import AsyncSessionLocal

    if payment_method == 'yookassa':
        from .yookassa import process_yookassa_payment_amount

        async with AsyncSessionLocal() as db:
            await process_yookassa_payment_amount(message, db_user, db, amount_kopeks, state)
        return True

    if payment_method == 'yookassa_sbp':
        from .yookassa import process_yookassa_sbp_payment_amount

        async with AsyncSessionLocal() as db:
            await process_yookassa_sbp_payment_amount(message, db_user, db, amount_kopeks, state)
        return True

    if payment_method == 'mulenpay':
        from .mulenpay import process_mulenpay_payment_amount

        async with AsyncSessionLocal() as db:
            await process_mulenpay_payment_amount(message, db_user, db, amount_kopeks, state)
        return True

    if payment_method == 'platega':
        from .platega import process_platega_payment_amount

        async with AsyncSessionLocal() as db:
            await process_platega_payment_amount(message, db_user, db, amount_kopeks, state)
        return True

    if payment_method == 'wata':
        from .wata import process_wata_payment_amount

        async with AsyncSessionLocal() as db:
            await process_wata_payment_amount(message, db_user, db, amount_kopeks, state)
        return True

    if payment_method == 'pal24':
        from .pal24 import process_pal24_payment_amount

        async with AsyncSessionLocal() as db:
            await process_pal24_payment_amount(message, db_user, db, amount_kopeks, state)
        return True

    if payment_method == 'cryptobot':
        from .cryptobot import process_cryptobot_payment_amount

        async with AsyncSessionLocal() as db:
            await process_cryptobot_payment_amount(message, db_user, db, amount_kopeks, state)
        return True

    if payment_method == 'heleket':
        from .heleket import process_heleket_payment_amount

        async with AsyncSessionLocal() as db:
            await process_heleket_payment_amount(message, db_user, db, amount_kopeks, state)
        return True

    if payment_method == 'cloudpayments':
        from .cloudpayments import process_cloudpayments_payment_amount

        async with AsyncSessionLocal() as db:
            await process_cloudpayments_payment_amount(message, db_user, db, amount_kopeks, state)
        return True

    if payment_method in ('freekassa', 'freekassa_sbp', 'freekassa_card'):
        from .freekassa import process_freekassa_payment_amount

        async with AsyncSessionLocal() as db:
            await process_freekassa_payment_amount(
                message, db_user, db, amount_kopeks, state, payment_method=payment_method
            )
        return True

    if payment_method in ('kassa_ai', 'kassa_ai_sbp', 'kassa_ai_card', 'kassa_ai_sberpay'):
        from .kassa_ai import process_kassa_ai_payment_amount

        async with AsyncSessionLocal() as db:
            await process_kassa_ai_payment_amount(
                message, db_user, db, amount_kopeks, state, payment_method=payment_method
            )
        return True

    if payment_method == 'severpay':
        from .severpay import process_severpay_payment_amount

        async with AsyncSessionLocal() as db:
            await process_severpay_payment_amount(message, db_user, db, amount_kopeks, state)
        return True

    if payment_method == 'paypear':
        from .paypear import process_paypear_payment_amount

        async with AsyncSessionLocal() as db:
            await process_paypear_payment_amount(message, db_user, db, amount_kopeks, state)
        return True

    if payment_method == 'rollypay':
        from .rollypay import process_rollypay_payment_amount

        async with AsyncSessionLocal() as db:
            await process_rollypay_payment_amount(message, db_user, db, amount_kopeks, state)
        return True

    if payment_method in ('overpay', 'overpay_fps', 'overpay_card', 'overpay_int'):
        from .overpay import process_overpay_payment_amount

        async with AsyncSessionLocal() as db:
            await process_overpay_payment_amount(message, db_user, db, amount_kopeks, state)
        return True

    if payment_method in ('aurapay', 'aurapay_sbp', 'aurapay_card'):
        from .aurapay import process_aurapay_payment_amount

        async with AsyncSessionLocal() as db:
            await process_aurapay_payment_amount(message, db_user, db, amount_kopeks, state)
        return True

    if payment_method in ('etoplatezhi', 'etoplatezhi_sbp', 'etoplatezhi_card'):
        from .etoplatezhi import process_etoplatezhi_payment_amount

        async with AsyncSessionLocal() as db:
            await process_etoplatezhi_payment_amount(message, db_user, db, amount_kopeks, state)
        return True

    if payment_method in ('antilopay', 'antilopay_sbp', 'antilopay_card', 'antilopay_sberpay'):
        from .antilopay import process_antilopay_payment_amount

        async with AsyncSessionLocal() as db:
            await process_antilopay_payment_amount(message, db_user, db, amount_kopeks, state)
        return True

    if payment_method in ('jupiter', 'jupiter_sbp'):
        from .jupiter import process_jupiter_payment_amount

        async with AsyncSessionLocal() as db:
            await process_jupiter_payment_amount(message, db_user, db, amount_kopeks, state)
        return True

    if payment_method in ('donut', 'donut_card', 'donut_sbp', 'donut_sbp_qr'):
        from .donut import process_donut_payment_amount

        async with AsyncSessionLocal() as db:
            await process_donut_payment_amount(message, db_user, db, amount_kopeks, state)
        return True

    if payment_method in ('lava', 'lava_card', 'lava_sbp'):
        from .lava import process_lava_payment_amount

        async with AsyncSessionLocal() as db:
            await process_lava_payment_amount(message, db_user, db, amount_kopeks, state)
        return True

    if payment_method in ('paritypay', 'paritypay_card', 'paritypay_sbp'):
        from .paritypay import process_paritypay_payment_amount

        async with AsyncSessionLocal() as db:
            await process_paritypay_payment_amount(message, db_user, db, amount_kopeks, state)
        return True

    if payment_method in ('tabpay', 'tabpay_card', 'tabpay_sbp'):
        from .tabpay import process_tabpay_payment_amount

        async with AsyncSessionLocal() as db:
            await process_tabpay_payment_amount(message, db_user, db, amount_kopeks, state)
        return True

    if payment_method == 'cashera':
        from .cashera import process_cashera_payment_amount

        async with AsyncSessionLocal() as db:
            await process_cashera_payment_amount(message, db_user, db, amount_kopeks, state)
        return True

    if payment_method in ('cispay', 'cispay_card', 'cispay_sbp'):
        from .cispay import process_cispay_payment_amount

        async with AsyncSessionLocal() as db:
            await process_cispay_payment_amount(message, db_user, db, amount_kopeks, state)
        return True

    if payment_method == 'riopay':
        from .riopay import process_riopay_payment_amount

        async with AsyncSessionLocal() as db:
            await process_riopay_payment_amount(message, db_user, db, amount_kopeks, state)
        return True

    return False


@error_handler
async def show_balance_menu(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    # Проверяем, доступно ли сообщение
    if isinstance(callback.message, InaccessibleMessage):
        await callback.answer()
        return

    texts = get_texts(db_user.language)

    balance_text = texts.BALANCE_INFO.format(balance=texts.format_price(db_user.balance_kopeks))

    reply_markup = get_balance_keyboard(db_user.language)

    try:
        if callback.message and callback.message.text:
            await callback.message.edit_text(balance_text, reply_markup=reply_markup)
        elif callback.message and callback.message.caption:
            await callback.message.edit_caption(balance_text, reply_markup=reply_markup)
        else:
            await callback.message.answer(balance_text, reply_markup=reply_markup)
    except TelegramBadRequest as error:
        logger.warning('Failed to edit balance message, sending a new one instead', error=error)
        await callback.message.answer(balance_text, reply_markup=reply_markup)
    await callback.answer()


@error_handler
async def show_balance_history(callback: types.CallbackQuery, db_user: User, db: AsyncSession, page: int = 1):
    texts = get_texts(db_user.language)

    offset = (page - 1) * TRANSACTIONS_PER_PAGE

    raw_transactions = await get_user_transactions(db, db_user.id, limit=TRANSACTIONS_PER_PAGE * 3, offset=offset)

    seen_transactions = set()
    unique_transactions = []

    for transaction in raw_transactions:
        rounded_time = transaction.created_at.replace(second=0, microsecond=0)
        transaction_key = (transaction.amount_kopeks, transaction.description, rounded_time)

        if transaction_key not in seen_transactions:
            seen_transactions.add(transaction_key)
            unique_transactions.append(transaction)

            if len(unique_transactions) >= TRANSACTIONS_PER_PAGE:
                break

    all_transactions = await get_user_transactions(db, db_user.id, limit=1000)
    seen_all = set()
    total_unique = 0

    for transaction in all_transactions:
        rounded_time = transaction.created_at.replace(second=0, microsecond=0)
        transaction_key = (transaction.amount_kopeks, transaction.description, rounded_time)
        if transaction_key not in seen_all:
            seen_all.add(transaction_key)
            total_unique += 1

    if not unique_transactions:
        await callback.message.edit_text('📊 История операций пуста', reply_markup=get_back_keyboard(db_user.language))
        await callback.answer()
        return

    text = '📊 <b>История операций</b>\n\n'

    for transaction in unique_transactions:
        is_credit = transaction.type in CREDIT_TRANSACTION_TYPES
        emoji = '💰' if is_credit else '💸'
        amount_text = (
            f'+{texts.format_price(transaction.amount_kopeks)}'
            if is_credit
            else f'-{texts.format_price(abs(transaction.amount_kopeks))}'
        )

        text += f'{emoji} {amount_text}\n'
        text += f'📝 {html.escape(transaction.description or "")}\n'
        text += f'📅 {format_local_datetime(transaction.created_at, "%d.%m.%Y %H:%M")}\n\n'

    keyboard = []
    total_pages = (total_unique + TRANSACTIONS_PER_PAGE - 1) // TRANSACTIONS_PER_PAGE

    if total_pages > 1:
        pagination_row = get_pagination_keyboard(page, total_pages, 'balance_history', db_user.language)
        keyboard.extend(pagination_row)

    keyboard.append([types.InlineKeyboardButton(text=texts.BACK, callback_data='back_to_menu')])

    await callback.message.edit_text(
        text, reply_markup=types.InlineKeyboardMarkup(inline_keyboard=keyboard), parse_mode='HTML'
    )
    await callback.answer()


@error_handler
async def handle_balance_history_pagination(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    page = int(callback.data.split('_')[-1])
    await show_balance_history(callback, db_user, db, page)


def _extract_topup_method(callback_data: str | None) -> str | None:
    """Метод оплаты из callback кнопки способа; навигация и поддержка — None."""
    if not callback_data:
        return None
    if callback_data.startswith('topup_amount|'):
        parts = callback_data.split('|')
        return parts[1] if len(parts) > 1 and parts[1] else None
    if callback_data.startswith('topup_') and callback_data != 'topup_support':
        return callback_data[len('topup_') :]
    return None


async def _get_method_limits_map(db: AsyncSession, method_ids: Iterable[str]) -> dict[str, tuple[int, int]]:
    """Лимиты способов, приведённые к id конфигов кабинета."""
    config_ids = {resolve_config_method_id(method_id) for method_id in method_ids}
    return await get_methods_amount_limits(db, config_ids)


async def _edit_payment_screen(target: types.Message, text: str, keyboard: types.InlineKeyboardMarkup) -> None:
    """Правит сообщение, учитывая фото-меню и недоступные сообщения."""
    if isinstance(target, InaccessibleMessage):
        await target.answer(text, reply_markup=keyboard, parse_mode='HTML')
        return

    try:
        await target.edit_text(text, reply_markup=keyboard, parse_mode='HTML')
    except TelegramBadRequest:
        try:
            await target.edit_caption(caption=text, reply_markup=keyboard, parse_mode='HTML')
        except TelegramBadRequest:
            try:
                await target.delete()
            except TelegramBadRequest:
                pass
            await target.answer(text, reply_markup=keyboard, parse_mode='HTML')


async def _render_payment_methods(
    target: types.Message,
    db_user: User,
    db: AsyncSession,
    amount_kopeks: int,
    *,
    edit: bool,
    checkout_token: str | None = None,
) -> bool:
    """Список способов, доступных для суммы. False — автоматических способов нет."""
    keyboard = get_payment_methods_keyboard(amount_kopeks, db_user.language, back_callback='balance_topup')
    method_ids = [
        method
        for row in keyboard.inline_keyboard
        for button in row
        if (method := _extract_topup_method(button.callback_data)) is not None
    ]
    limits = await _get_method_limits_map(db, method_ids)

    rows: list[list[types.InlineKeyboardButton]] = []
    has_direct_methods = False
    for row in keyboard.inline_keyboard:
        kept: list[types.InlineKeyboardButton] = []
        for button in row:
            method = _extract_topup_method(button.callback_data)
            if method is not None:
                method_limits = limits.get(resolve_config_method_id(method))
                if method_limits is not None:
                    min_amount, max_amount = method_limits
                    if not min_amount <= amount_kopeks <= max_amount:
                        continue
                has_direct_methods = True
            kept.append(button)
        if kept:
            rows.append(kept)

    if not has_direct_methods:
        return False

    full_text = get_payment_methods_text(
        db_user.language,
        db_user.balance_kopeks,
        has_direct_methods=True,
        amount_kopeks=amount_kopeks,
    )
    markup = bind_buttons(types.InlineKeyboardMarkup(inline_keyboard=rows), checkout_token)

    if edit:
        await _edit_payment_screen(target, full_text, markup)
    else:
        await target.answer(full_text, reply_markup=markup, parse_mode='HTML')
    return True


async def _show_amount_select_screen(
    target: types.Message,
    db_user: User,
    db: AsyncSession,
    checkout_token: str | None = None,
    *,
    back_callback: str = 'menu_subscription',
) -> bool:
    """Экран выбора суммы пополнения.

    ``False`` — автоматических способов нет, показан экран поддержки/недоступности
    (тупика с выбором суммы быть не должно).
    """
    method_ids = [
        callback_data[len('topup_') :]
        for row in get_payment_methods_keyboard(0, db_user.language).inline_keyboard
        for button in row
        if (callback_data := button.callback_data or '').startswith('topup_') and callback_data != 'topup_support'
    ]

    # Без автоматических способов экран суммы — тупик: показать старый экран
    # поддержки/недоступности, где кнопка topup_support ещё работает.
    if not method_ids:
        full_text = get_payment_methods_text(
            db_user.language,
            db_user.balance_kopeks,
            has_direct_methods=False,
        )
        keyboard = get_payment_methods_keyboard(0, db_user.language, back_callback=back_callback)
        await _edit_payment_screen(target, full_text, keyboard)
        return False

    limits = await _get_method_limits_map(db, method_ids)

    if limits:
        min_bound = max(DEFAULT_TOPUP_MIN_KOPEKS, min(low for low, _ in limits.values()))
        max_bound = min(DEFAULT_TOPUP_MAX_KOPEKS, max(high for _, high in limits.values()))
        if min_bound > max_bound:
            min_bound = DEFAULT_TOPUP_MIN_KOPEKS
            max_bound = DEFAULT_TOPUP_MAX_KOPEKS
    else:
        min_bound = DEFAULT_TOPUP_MIN_KOPEKS
        max_bound = DEFAULT_TOPUP_MAX_KOPEKS

    amounts = [amount for amount in DEFAULT_QUICK_AMOUNTS if min_bound <= amount <= max_bound]
    text = topup_amount_select_text(db_user.balance_kopeks, min_bound, max_bound)
    keyboard = bind_buttons(
        get_topup_sum_keyboard(db_user.language, amounts, back_callback=back_callback),
        checkout_token,
    )

    await _edit_payment_screen(target, text, keyboard)
    return True


@error_handler
async def show_topup_amount_select(
    callback: types.CallbackQuery,
    db_user: User,
    db: AsyncSession,
    state: FSMContext,
):
    texts = get_texts(db_user.language)
    _, checkout_token = split_checkout(callback.data)

    # Проверка ограничения на пополнение
    if getattr(db_user, 'restriction_topup', False):
        reason = getattr(db_user, 'restriction_reason', None) or 'Действие ограничено администратором'
        support_url = settings.get_support_contact_url()
        keyboard = []
        if support_url:
            keyboard.append([styled_button('restricted:appeal', '🆘 Обжаловать', url=support_url)])
        keyboard.append([styled_button('nav:back', texts.BACK, callback_data='menu_subscription')])

        await callback.message.edit_text(
            payment_methods_unavailable_text(reason),
            reply_markup=types.InlineKeyboardMarkup(inline_keyboard=keyboard),
            parse_mode='HTML',
        )
        await callback.answer()
        return

    if await _show_amount_select_screen(callback.message, db_user, db, checkout_token):
        await state.set_state(BalanceStates.waiting_for_amount)
        data_update = {'awaiting_topup_amount': True, 'payment_method': None}
        if checkout_token:
            data_update['checkout_token'] = checkout_token
        await state.update_data(**data_update)
    else:
        await state.clear()
    await callback.answer()


@error_handler
async def handle_topup_sum_choice(
    callback: types.CallbackQuery,
    db_user: User,
    db: AsyncSession,
    state: FSMContext,
):
    try:
        base, checkout_token = split_checkout(callback.data)
        _, amount_str = base.split('|', 1)
        amount_kopeks = int(amount_str)
    except (AttributeError, TypeError, ValueError):
        await callback.answer('❌ Некорректный запрос', show_alert=True)
        return

    if amount_kopeks <= 0:
        await callback.answer('❌ Некорректная сумма', show_alert=True)
        return

    if (
        amount_kopeks < DEFAULT_TOPUP_MIN_KOPEKS
        or amount_kopeks > DEFAULT_TOPUP_MAX_KOPEKS
        or not await _render_payment_methods(
            callback.message,
            db_user,
            db,
            amount_kopeks,
            edit=True,
            checkout_token=checkout_token,
        )
    ):
        # Сумма вне допустимого диапазона или для неё нет способов оплаты:
        # прямой topup_sum| не должен упираться в алерт без выхода — возвращаем
        # пользователя на экран выбора суммы.
        if await _show_amount_select_screen(callback.message, db_user, db, checkout_token):
            await state.set_state(BalanceStates.waiting_for_amount)
            data_update = {'awaiting_topup_amount': True, 'payment_method': None}
            if checkout_token:
                data_update['checkout_token'] = checkout_token
            await state.update_data(**data_update)
        else:
            await state.clear()
        await callback.answer('Выберите сумму пополнения')
        return

    await state.clear()
    await callback.answer()


@error_handler
async def handle_payment_methods_unavailable(callback: types.CallbackQuery, db_user: User):
    texts = get_texts(db_user.language)

    await callback.answer(
        texts.t(
            'PAYMENT_METHODS_UNAVAILABLE_ALERT',
            '⚠️ В данный момент автоматические способы оплаты временно недоступны. Для пополнения баланса обратитесь в техподдержку.',
        ),
        show_alert=True,
    )


@error_handler
async def handle_successful_topup_with_cart(user_id: int, amount_kopeks: int, bot, db: AsyncSession):
    if not settings.CART_RESUME_ENABLED:
        return

    from aiogram.fsm.storage.base import StorageKey

    from app.bot import dp
    from app.database.crud.user import get_user_by_id

    user = await get_user_by_id(db, user_id)
    if not user:
        return

    # Email-only users don't have telegram_id - skip Telegram notification
    if not user.telegram_id:
        logger.info('Skipping cart notification for email-only user', user_id=user_id)
        return

    storage = dp.storage
    key = StorageKey(bot_id=bot.id, chat_id=user.telegram_id, user_id=user.telegram_id)

    try:
        state_data = await storage.get_data(key)
        current_state = await storage.get_state(key)

        if current_state == 'SubscriptionStates:cart_saved_for_topup' and state_data.get('saved_cart'):
            texts = get_texts(user.language)
            total_price = state_data.get('total_price', 0)

            keyboard = types.InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        types.InlineKeyboardButton(
                            text='🛒 Вернуться к оформлению подписки', callback_data='return_to_saved_cart'
                        )
                    ],
                    [types.InlineKeyboardButton(text='💰 Мой баланс', callback_data='menu_balance')],
                    [types.InlineKeyboardButton(text='🏠 Главное меню', callback_data='back_to_menu')],
                ]
            )

            if 0 < total_price <= user.balance_kopeks:
                balance_hint = 'Средств на балансе достаточно для оформления.'
            else:
                missing = max(total_price - user.balance_kopeks, 0)
                # Без округления, иначе при не хватке <50 копеек покажется «0 ₽».
                balance_hint = f'Не хватает: {texts.format_price(missing, round_kopeks=False)}'

            success_text = (
                f'✅ Баланс пополнен на {texts.format_price(amount_kopeks)}!\n\n'
                f'💰 Текущий баланс: {texts.format_price(user.balance_kopeks)}\n\n'
                f'🛒 У вас есть сохранённая корзина на {texts.format_price(total_price)}\n'
                f'{balance_hint}\n\n'
                f'Хотите продолжить оформление?'
            )

            await bot.send_message(
                chat_id=user.telegram_id, text=success_text, reply_markup=keyboard, parse_mode='HTML'
            )

    except Exception as e:
        logger.error('Ошибка обработки успешного пополнения с корзиной', error=e)


@error_handler
async def request_support_topup(callback: types.CallbackQuery, db_user: User):
    texts = get_texts(db_user.language)

    if not settings.is_support_topup_enabled():
        await callback.answer(
            texts.t(
                'SUPPORT_TOPUP_DISABLED',
                'Пополнение через поддержку отключено. Попробуйте другой способ оплаты.',
            ),
            show_alert=True,
        )
        return

    user_id_display = db_user.telegram_id or db_user.email or f'#{db_user.id}'
    support_url = settings.get_support_contact_url()

    await callback.message.edit_text(
        payment_support_text(user_id_display),
        reply_markup=payment_support_keyboard(db_user.language, support_url),
        parse_mode='HTML',
    )
    await callback.answer()


@error_handler
async def process_topup_amount(message: types.Message, db_user: User, state: FSMContext):
    try:
        if not message.text:
            if message.successful_payment:
                logger.info(
                    'Получено сообщение об успешном платеже без текста, обработчик суммы пополнения завершает работу'
                )
                await state.clear()
                return

            await message.answer(
                payment_amount_error_text('Введите сумму числом, например 500'),
                reply_markup=get_back_keyboard(db_user.language, callback_data='balance_topup'),
                parse_mode='HTML',
            )
            return

        amount_text = message.text.strip()
        if not amount_text:
            await message.answer(
                payment_amount_error_text('Введите сумму числом, например 500'),
                reply_markup=get_back_keyboard(db_user.language, callback_data='balance_topup'),
                parse_mode='HTML',
            )
            return

        # Decimal, а не float: 261.03 ₽ — это ровно 26103 копейки, тогда как
        # float(261.03) * 100 даёт 26102.999… и int() теряет копейку.
        try:
            amount_rubles = Decimal(amount_text.replace(',', '.'))
        except InvalidOperation:
            amount_rubles = None

        if amount_rubles is None or not amount_rubles.is_finite():
            await message.answer(
                payment_amount_error_text('Введите сумму числом, например 500'),
                reply_markup=get_back_keyboard(db_user.language, callback_data='balance_topup'),
                parse_mode='HTML',
            )
            return

        if amount_rubles < DEFAULT_TOPUP_MIN_RUBLES:
            await message.answer(
                payment_amount_error_text(f'Минимальная сумма — {format_min_rubles(DEFAULT_TOPUP_MIN_KOPEKS)}'),
                reply_markup=get_back_keyboard(db_user.language, callback_data='balance_topup'),
                parse_mode='HTML',
            )
            return

        if amount_rubles > DEFAULT_TOPUP_MAX_RUBLES:
            await message.answer(
                payment_amount_error_text(f'Максимальная сумма — {format_max_rubles(DEFAULT_TOPUP_MAX_KOPEKS)}'),
                reply_markup=get_back_keyboard(db_user.language, callback_data='balance_topup'),
                parse_mode='HTML',
            )
            return

        amount_kopeks = int(amount_rubles * 100)
        data = await state.get_data()
        checkout_token = data.get('checkout_token')
        if checkout_token:
            # The prompt may outlive its checkout.  A typed amount must never
            # turn a stale token into another invoice.
            status = await inspect_checkout(db_user.id, checkout_token)
            if status.state != CHECKOUT_LIVE:
                from app.handlers.subscription.stale_checkout import typed_amount_stale_text

                # End this order's amount prompt completely: clearing only the
                # token would leave payment_method and the waiting state, and
                # the next typed number would become an ordinary invoice.
                await clear_checkout_state(state, checkout_token, finish_input=True)
                await message.answer(
                    typed_amount_stale_text(status),
                    reply_markup=get_back_keyboard(db_user.language, callback_data='menu_subscription'),
                    parse_mode='HTML',
                )
                return

        # Пользователь ещё не выбрал способ: показать список для введённой суммы.
        if data.get('awaiting_topup_amount') and not data.get('payment_method'):
            from app.database.database import AsyncSessionLocal

            async with AsyncSessionLocal() as db:
                rendered = await _render_payment_methods(
                    message,
                    db_user,
                    db,
                    amount_kopeks,
                    edit=False,
                    checkout_token=checkout_token,
                )
            if rendered:
                await state.clear()
            else:
                await message.answer(
                    payment_amount_error_text('Для этой суммы нет доступных способов оплаты'),
                    reply_markup=get_back_keyboard(db_user.language, callback_data='balance_topup'),
                    parse_mode='HTML',
                )
            return

        payment_method = data.get('payment_method', 'stars')

        if payment_method in ['yookassa', 'yookassa_sbp'] and (
            amount_kopeks < settings.YOOKASSA_MIN_AMOUNT_KOPEKS or amount_kopeks > settings.YOOKASSA_MAX_AMOUNT_KOPEKS
        ):
            await message.answer(
                payment_amount_range_error(settings.YOOKASSA_MIN_AMOUNT_KOPEKS, settings.YOOKASSA_MAX_AMOUNT_KOPEKS),
                reply_markup=get_back_keyboard(db_user.language, callback_data='balance_topup'),
                parse_mode='HTML',
            )
            return

        with invoice_context(checkout_token):
            if not await route_payment_by_method(message, db_user, amount_kopeks, state, payment_method):
                await message.answer('Неизвестный способ оплаты')

    except (ValueError, OverflowError, InvalidOperation):
        # Страховка на случай других путей разбора суммы: пользователь должен
        # получить подсказку, а не трейсбек.
        await message.answer(
            payment_amount_error_text('Введите сумму числом, например 500'),
            reply_markup=get_back_keyboard(db_user.language, callback_data='balance_topup'),
            parse_mode='HTML',
        )


@error_handler
async def handle_sbp_payment(callback: types.CallbackQuery, db: AsyncSession):
    try:
        local_payment_id = int(callback.data.split('_')[-1])

        from app.database.crud.yookassa import get_yookassa_payment_by_local_id

        payment = await get_yookassa_payment_by_local_id(db, local_payment_id)

        if not payment:
            await callback.answer('❌ Платеж не найден', show_alert=True)
            return

        import json

        metadata = json.loads(payment.metadata_json) if payment.metadata_json else {}
        confirmation_token = metadata.get('confirmation_token')

        if not confirmation_token:
            await callback.answer('❌ Токен подтверждения не найден', show_alert=True)
            return

        await callback.message.answer(
            f'Для оплаты через СБП откройте приложение вашего банка и подтвердите платеж.\\n\\n'
            f'Если у вас не открылось банковское приложение автоматически, вы можете:\\n'
            f'1. Скопировать этот токен: <code>{confirmation_token}</code>\\n'
            f'2. Открыть приложение вашего банка\\n'
            f'3. Найти функцию оплаты по токену\\n'
            f'4. Вставить токен и подтвердить платеж',
            parse_mode='HTML',
        )

        await callback.answer('Информация об оплате отправлена', show_alert=True)

    except Exception as e:
        logger.error('Ошибка обработки embedded платежа СБП', error=e)
        await callback.answer('❌ Ошибка обработки платежа', show_alert=True)


async def _reply_after_answer(callback: types.CallbackQuery, text: str) -> None:
    """Нажатие уже подтверждено — второй answer() Telegram отвергнет, поэтому пишем сообщением."""
    if isinstance(callback.message, types.Message):
        await callback.message.answer(text)


@error_handler
async def handle_topup_amount_callback(
    callback: types.CallbackQuery,
    db_user: User,
    state: FSMContext,
):
    try:
        base, checkout_token = split_checkout(callback.data)
        _, method, amount_str = base.split('|', 2)
        amount_kopeks = int(amount_str)
    except ValueError:
        await callback.answer('❌ Некорректный запрос', show_alert=True)
        return

    if amount_kopeks <= 0:
        await callback.answer('❌ Некорректная сумма', show_alert=True)
        return

    # Запоминаем привязку: второй уровень выбора (Platega/Cashera) и ручной ввод
    # суммы живут в отдельных колбэках/сообщениях и достают токен из состояния.
    if checkout_token:
        await state.update_data(checkout_token=checkout_token)
    elif (await state.get_data()).get('checkout_token'):
        await state.update_data(checkout_token=None)

    # Сценарии, которым передаётся сам callback, отвечают на нажатие сами (у них свои алерты).
    if method == 'tribute':
        from .tribute import start_tribute_payment

        await start_tribute_payment(callback, db_user)
        return

    if method == 'platega':
        data = await state.get_data()
        if (int(data.get('platega_method', 0)) if data else 0) <= 0:
            from .platega import start_platega_payment

            await state.update_data(platega_pending_amount=amount_kopeks)
            with invoice_context(checkout_token):
                await start_platega_payment(callback, db_user, state)
            return

    if method == 'cashera':
        data = await state.get_data()
        if not (data or {}).get('cashera_method'):
            from .cashera import start_cashera_payment

            await state.update_data(cashera_pending_amount=amount_kopeks)
            with invoice_context(checkout_token):
                await start_cashera_payment(callback, db_user, state)
            return

    # Снимаем «часики» до похода к провайдеру: создание платежа может идти секунды, а Telegram
    # ждёт ответ на нажатие недолго. Поздний answer() падал с «query is too old», собственный
    # except считал это ошибкой пополнения и слал отчёт админам, хотя ссылка на оплату уже ушла.
    await callback.answer()
    try:
        if method.startswith('platega_m'):
            from app.database.database import AsyncSessionLocal

            from .platega import process_platega_payment_amount

            platega_method_code = int(method[len('platega_m') :])
            await state.update_data(payment_method='platega', platega_method=platega_method_code)
            await state.set_state(BalanceStates.waiting_for_amount)
            async with AsyncSessionLocal() as db:
                with invoice_context(checkout_token):
                    await process_platega_payment_amount(callback.message, db_user, db, amount_kopeks, state)
        elif method.startswith('cashera_m_'):
            from app.database.database import AsyncSessionLocal

            from .cashera import process_cashera_payment_amount

            await state.update_data(payment_method='cashera', cashera_method=method.removeprefix('cashera_m_'))
            await state.set_state(BalanceStates.waiting_for_amount)
            async with AsyncSessionLocal() as db:
                with invoice_context(checkout_token):
                    await process_cashera_payment_amount(callback.message, db_user, db, amount_kopeks, state)
        elif method == 'platega':
            # Код способа уже лежит в состоянии — проверено выше.
            from app.database.database import AsyncSessionLocal

            from .platega import process_platega_payment_amount

            await state.set_state(BalanceStates.waiting_for_amount)
            async with AsyncSessionLocal() as db:
                with invoice_context(checkout_token):
                    await process_platega_payment_amount(callback.message, db_user, db, amount_kopeks, state)
        # Стандартные методы через роутер
        else:
            await state.update_data(payment_method=method)
            await state.set_state(BalanceStates.waiting_for_amount)
            with invoice_context(checkout_token):
                if not await route_payment_by_method(callback.message, db_user, amount_kopeks, state, method):
                    await _reply_after_answer(callback, '❌ Неизвестный способ оплаты')

    except TelegramBadRequest:
        raise  # устаревший запрос и прочие ответы Telegram классифицирует @error_handler
    except Exception as error:
        logger.error('Ошибка быстрого пополнения', error=error)
        await _reply_after_answer(callback, '❌ Ошибка обработки запроса')


def register_balance_handlers(dp: Dispatcher):
    from app.middlewares.checkout_screen import CheckoutScreenMiddleware

    dp.callback_query.middleware(CheckoutScreenMiddleware())

    dp.callback_query.register(show_balance_menu, F.data == 'menu_balance')

    dp.callback_query.register(show_balance_history, F.data == 'balance_history')

    dp.callback_query.register(handle_balance_history_pagination, F.data.startswith('balance_history_page_'))

    dp.callback_query.register(
        show_topup_amount_select,
        F.data.regexp(r'^balance_topup(\|[0-9a-f]{16})?$'),
    )
    dp.callback_query.register(
        handle_topup_sum_choice,
        F.data.regexp(r'^topup_sum\|[0-9]+(\|[0-9a-f]{16})?$'),
    )

    from .stars import confirm_stars_test_payment, start_stars_payment

    dp.callback_query.register(start_stars_payment, F.data.regexp(r'^topup_stars(\|[0-9a-f]{16})?$'))
    dp.callback_query.register(confirm_stars_test_payment, F.data.startswith('stars_test_pay|'))

    from .yookassa import start_yookassa_payment

    dp.callback_query.register(start_yookassa_payment, F.data.regexp(r'^topup_yookassa(\|[0-9a-f]{16})?$'))

    from .yookassa import start_yookassa_sbp_payment

    dp.callback_query.register(start_yookassa_sbp_payment, F.data.regexp(r'^topup_yookassa_sbp(\|[0-9a-f]{16})?$'))

    from .mulenpay import start_mulenpay_payment

    dp.callback_query.register(start_mulenpay_payment, F.data.regexp(r'^topup_mulenpay(\|[0-9a-f]{16})?$'))

    from .wata import start_wata_payment

    dp.callback_query.register(start_wata_payment, F.data.regexp(r'^topup_wata(\|[0-9a-f]{16})?$'))

    from .pal24 import start_pal24_payment

    dp.callback_query.register(start_pal24_payment, F.data.regexp(r'^topup_pal24(\|[0-9a-f]{16})?$'))
    from .pal24 import handle_pal24_method_selection

    dp.callback_query.register(
        handle_pal24_method_selection,
        F.data.startswith('pal24_method_'),
    )

    from .platega import handle_platega_method_selection, start_platega_direct_method, start_platega_payment

    dp.callback_query.register(start_platega_payment, F.data.regexp(r'^topup_platega(\|[0-9a-f]{16})?$'))
    dp.callback_query.register(
        handle_platega_method_selection,
        F.data.startswith('platega_method_'),
    )
    dp.callback_query.register(
        start_platega_direct_method,
        F.data.regexp(r'^topup_platega_m\d+(\|[0-9a-f]{16})?$'),
    )

    from .yookassa import check_yookassa_payment_status

    dp.callback_query.register(check_yookassa_payment_status, F.data.startswith('check_yookassa_'))

    from .tribute import start_tribute_payment

    dp.callback_query.register(start_tribute_payment, F.data.regexp(r'^topup_tribute(\|[0-9a-f]{16})?$'))

    dp.callback_query.register(request_support_topup, F.data == 'topup_support')

    from .yookassa import check_yookassa_payment_status

    dp.callback_query.register(check_yookassa_payment_status, F.data.startswith('check_yookassa_'))

    dp.message.register(process_topup_amount, BalanceStates.waiting_for_amount)

    from .cryptobot import start_cryptobot_payment

    dp.callback_query.register(start_cryptobot_payment, F.data.regexp(r'^topup_cryptobot(\|[0-9a-f]{16})?$'))

    from .cryptobot import check_cryptobot_payment_status

    dp.callback_query.register(check_cryptobot_payment_status, F.data.startswith('check_cryptobot_'))

    from .heleket import check_heleket_payment_status, start_heleket_payment

    dp.callback_query.register(start_heleket_payment, F.data.regexp(r'^topup_heleket(\|[0-9a-f]{16})?$'))
    dp.callback_query.register(check_heleket_payment_status, F.data.startswith('check_heleket_'))

    from .cloudpayments import start_cloudpayments_payment

    dp.callback_query.register(start_cloudpayments_payment, F.data.regexp(r'^topup_cloudpayments(\|[0-9a-f]{16})?$'))

    from .freekassa import (
        start_freekassa_card_topup,
        start_freekassa_sbp_topup,
        start_freekassa_topup,
    )

    dp.callback_query.register(start_freekassa_topup, F.data.regexp(r'^topup_freekassa(\|[0-9a-f]{16})?$'))
    dp.callback_query.register(start_freekassa_sbp_topup, F.data.regexp(r'^topup_freekassa_sbp(\|[0-9a-f]{16})?$'))
    dp.callback_query.register(start_freekassa_card_topup, F.data.regexp(r'^topup_freekassa_card(\|[0-9a-f]{16})?$'))

    from .kassa_ai import (
        start_kassa_ai_card_topup,
        start_kassa_ai_sberpay_topup,
        start_kassa_ai_sbp_topup,
        start_kassa_ai_topup,
    )

    dp.callback_query.register(start_kassa_ai_topup, F.data.regexp(r'^topup_kassa_ai(\|[0-9a-f]{16})?$'))
    dp.callback_query.register(start_kassa_ai_sbp_topup, F.data.regexp(r'^topup_kassa_ai_sbp(\|[0-9a-f]{16})?$'))
    dp.callback_query.register(start_kassa_ai_card_topup, F.data.regexp(r'^topup_kassa_ai_card(\|[0-9a-f]{16})?$'))
    dp.callback_query.register(
        start_kassa_ai_sberpay_topup, F.data.regexp(r'^topup_kassa_ai_sberpay(\|[0-9a-f]{16})?$')
    )

    from .riopay import start_riopay_topup

    dp.callback_query.register(start_riopay_topup, F.data.regexp(r'^topup_riopay(\|[0-9a-f]{16})?$'))

    from .severpay import start_severpay_topup

    dp.callback_query.register(start_severpay_topup, F.data.regexp(r'^topup_severpay(\|[0-9a-f]{16})?$'))

    from .paypear import start_paypear_topup

    dp.callback_query.register(start_paypear_topup, F.data.regexp(r'^topup_paypear(\|[0-9a-f]{16})?$'))

    from .rollypay import start_rollypay_topup

    dp.callback_query.register(start_rollypay_topup, F.data.regexp(r'^topup_rollypay(\|[0-9a-f]{16})?$'))

    from .overpay import (
        start_overpay_card_topup,
        start_overpay_fps_topup,
        start_overpay_int_topup,
        start_overpay_topup,
    )

    dp.callback_query.register(start_overpay_topup, F.data.regexp(r'^topup_overpay(\|[0-9a-f]{16})?$'))
    dp.callback_query.register(start_overpay_fps_topup, F.data.regexp(r'^topup_overpay_fps(\|[0-9a-f]{16})?$'))
    dp.callback_query.register(start_overpay_card_topup, F.data.regexp(r'^topup_overpay_card(\|[0-9a-f]{16})?$'))
    dp.callback_query.register(start_overpay_int_topup, F.data.regexp(r'^topup_overpay_int(\|[0-9a-f]{16})?$'))

    from .aurapay import start_aurapay_card_topup, start_aurapay_sbp_topup, start_aurapay_topup

    dp.callback_query.register(start_aurapay_topup, F.data.regexp(r'^topup_aurapay(\|[0-9a-f]{16})?$'))
    dp.callback_query.register(start_aurapay_sbp_topup, F.data.regexp(r'^topup_aurapay_sbp(\|[0-9a-f]{16})?$'))
    dp.callback_query.register(start_aurapay_card_topup, F.data.regexp(r'^topup_aurapay_card(\|[0-9a-f]{16})?$'))

    from .etoplatezhi import start_etoplatezhi_card_topup, start_etoplatezhi_sbp_topup, start_etoplatezhi_topup

    dp.callback_query.register(start_etoplatezhi_topup, F.data.regexp(r'^topup_etoplatezhi(\|[0-9a-f]{16})?$'))
    dp.callback_query.register(start_etoplatezhi_sbp_topup, F.data.regexp(r'^topup_etoplatezhi_sbp(\|[0-9a-f]{16})?$'))
    dp.callback_query.register(
        start_etoplatezhi_card_topup, F.data.regexp(r'^topup_etoplatezhi_card(\|[0-9a-f]{16})?$')
    )

    from .antilopay import (
        start_antilopay_card_topup,
        start_antilopay_sberpay_topup,
        start_antilopay_sbp_topup,
        start_antilopay_topup,
    )

    dp.callback_query.register(start_antilopay_topup, F.data.regexp(r'^topup_antilopay(\|[0-9a-f]{16})?$'))
    dp.callback_query.register(start_antilopay_sbp_topup, F.data.regexp(r'^topup_antilopay_sbp(\|[0-9a-f]{16})?$'))
    dp.callback_query.register(start_antilopay_card_topup, F.data.regexp(r'^topup_antilopay_card(\|[0-9a-f]{16})?$'))
    dp.callback_query.register(
        start_antilopay_sberpay_topup, F.data.regexp(r'^topup_antilopay_sberpay(\|[0-9a-f]{16})?$')
    )

    from .jupiter import start_jupiter_sbp_topup, start_jupiter_topup

    dp.callback_query.register(start_jupiter_topup, F.data.regexp(r'^topup_jupiter(\|[0-9a-f]{16})?$'))
    dp.callback_query.register(start_jupiter_sbp_topup, F.data.regexp(r'^topup_jupiter_sbp(\|[0-9a-f]{16})?$'))

    from .donut import (
        start_donut_card_topup,
        start_donut_sbp_qr_topup,
        start_donut_sbp_topup,
        start_donut_topup,
    )

    dp.callback_query.register(start_donut_topup, F.data.regexp(r'^topup_donut(\|[0-9a-f]{16})?$'))
    dp.callback_query.register(start_donut_card_topup, F.data.regexp(r'^topup_donut_card(\|[0-9a-f]{16})?$'))
    dp.callback_query.register(start_donut_sbp_topup, F.data.regexp(r'^topup_donut_sbp(\|[0-9a-f]{16})?$'))
    dp.callback_query.register(start_donut_sbp_qr_topup, F.data.regexp(r'^topup_donut_sbp_qr(\|[0-9a-f]{16})?$'))

    from .lava import start_lava_card_topup, start_lava_sbp_topup, start_lava_topup

    dp.callback_query.register(start_lava_topup, F.data.regexp(r'^topup_lava(\|[0-9a-f]{16})?$'))
    dp.callback_query.register(start_lava_card_topup, F.data.regexp(r'^topup_lava_card(\|[0-9a-f]{16})?$'))
    dp.callback_query.register(start_lava_sbp_topup, F.data.regexp(r'^topup_lava_sbp(\|[0-9a-f]{16})?$'))

    from .cashera import handle_cashera_method_selection, start_cashera_direct_method, start_cashera_payment

    dp.callback_query.register(start_cashera_payment, F.data.regexp(r'^topup_cashera(\|[0-9a-f]{16})?$'))
    dp.callback_query.register(handle_cashera_method_selection, F.data.startswith('cashera_method_'))
    dp.callback_query.register(start_cashera_direct_method, F.data.startswith('topup_cashera_m_'))

    from .cispay import start_cispay_card_topup, start_cispay_sbp_topup, start_cispay_topup

    dp.callback_query.register(start_cispay_topup, F.data.regexp(r'^topup_cispay(\|[0-9a-f]{16})?$'))
    dp.callback_query.register(start_cispay_card_topup, F.data.regexp(r'^topup_cispay_card(\|[0-9a-f]{16})?$'))
    dp.callback_query.register(start_cispay_sbp_topup, F.data.regexp(r'^topup_cispay_sbp(\|[0-9a-f]{16})?$'))

    from .tabpay import start_tabpay_card_topup, start_tabpay_sbp_topup, start_tabpay_topup

    dp.callback_query.register(start_tabpay_topup, F.data.regexp(r'^topup_tabpay(\|[0-9a-f]{16})?$'))
    dp.callback_query.register(start_tabpay_card_topup, F.data.regexp(r'^topup_tabpay_card(\|[0-9a-f]{16})?$'))
    dp.callback_query.register(start_tabpay_sbp_topup, F.data.regexp(r'^topup_tabpay_sbp(\|[0-9a-f]{16})?$'))

    from .paritypay import start_paritypay_card_topup, start_paritypay_sbp_topup, start_paritypay_topup

    dp.callback_query.register(start_paritypay_topup, F.data.regexp(r'^topup_paritypay(\|[0-9a-f]{16})?$'))
    dp.callback_query.register(start_paritypay_card_topup, F.data.regexp(r'^topup_paritypay_card(\|[0-9a-f]{16})?$'))
    dp.callback_query.register(start_paritypay_sbp_topup, F.data.regexp(r'^topup_paritypay_sbp(\|[0-9a-f]{16})?$'))

    from .mulenpay import check_mulenpay_payment_status

    dp.callback_query.register(check_mulenpay_payment_status, F.data.startswith('check_mulenpay_'))

    from .wata import check_wata_payment_status

    dp.callback_query.register(check_wata_payment_status, F.data.startswith('check_wata_'))

    from .pal24 import check_pal24_payment_status

    dp.callback_query.register(check_pal24_payment_status, F.data.startswith('check_pal24_'))

    from .platega import check_platega_payment_status

    dp.callback_query.register(check_platega_payment_status, F.data.startswith('check_platega_'))

    from .cashera import check_cashera_payment_status

    dp.callback_query.register(check_cashera_payment_status, F.data.startswith('check_cashera_'))

    dp.callback_query.register(handle_payment_methods_unavailable, F.data == 'payment_methods_unavailable')

    dp.callback_query.register(handle_topup_amount_callback, F.data.startswith('topup_amount|'))

    dp.callback_query.register(handle_saved_cards_list, F.data == 'saved_cards_list')
    dp.callback_query.register(handle_unlink_card, F.data.startswith('unlink_card_'))
    dp.callback_query.register(handle_confirm_unlink, F.data.startswith('confirm_unlink_'))
