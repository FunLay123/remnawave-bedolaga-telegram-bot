"""Dev-only «тестовая оплата»: прогон экранов пополнения без провайдера.

Способ доступен только администраторам и только при ``PAYMENT_TEST_MODE=true``.
Он повторяет путь обычного провайдера (выбор суммы → счёт → успех), но вместо
запроса к внешнему API зачисляет баланс локально. Транзакция пишется с методом
``manual`` и внешним id ``test_payment_<token>``, поэтому повторное нажатие
«Оплатить» не зачислит сумму дважды.
"""

import secrets

import structlog
from aiogram import types
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.crud.transaction import create_transaction, get_transaction_by_external_id
from app.database.crud.user import add_user_balance
from app.database.models import PaymentMethod, TransactionType, User
from app.localization.texts import get_texts
from app.services.payment_service import PaymentService
from app.states import BalanceStates
from app.utils.decorators import error_handler


logger = structlog.get_logger(__name__)

TEST_PAYMENT_CONFIRM_PREFIX = 'test_payment_confirm_'
TEST_PAYMENT_DESCRIPTION = 'Тестовое пополнение баланса'

# Быстрые суммы кнопками. Не берём из payment_method_configs: у тестового
# метода нет записи в БД, а для прогона экранов нужны предсказуемые варианты.
TEST_QUICK_AMOUNTS: tuple[int, ...] = (10_000, 30_000, 50_000, 100_000, 200_000, 500_000)


def _is_test_payment_allowed(db_user: User) -> bool:
    """Тестовая оплата — только при флаге и только администратору."""
    return bool(settings.PAYMENT_TEST_MODE and settings.is_admin(telegram_id=getattr(db_user, 'telegram_id', None)))


@error_handler
async def start_test_payment(
    callback: types.CallbackQuery,
    db_user: User,
    state: FSMContext,
):
    if not _is_test_payment_allowed(db_user):
        await callback.answer('❌ Тестовая оплата недоступна', show_alert=True)
        return

    texts = get_texts(db_user.language)

    keyboard: list[list[types.InlineKeyboardButton]] = []
    row: list[types.InlineKeyboardButton] = []
    for amount_kopeks in TEST_QUICK_AMOUNTS:
        row.append(
            types.InlineKeyboardButton(
                text=settings.format_price(amount_kopeks),
                callback_data=f'topup_amount|test|{amount_kopeks}',
            )
        )
        if len(row) == 2:
            keyboard.append(row)
            row = []
    if row:
        keyboard.append(row)
    keyboard.append([types.InlineKeyboardButton(text=texts.BACK, callback_data='balance_topup')])

    await callback.message.edit_text(
        '🧪 <b>Тестовая оплата</b>\n\n'
        'Выберите сумму или отправьте её числом.\n'
        'Провайдер не вызывается — баланс зачислится после подтверждения.',
        reply_markup=types.InlineKeyboardMarkup(inline_keyboard=keyboard),
        parse_mode='HTML',
    )

    await state.set_state(BalanceStates.waiting_for_amount)
    await state.update_data(
        payment_method='test',
        test_prompt_message_id=callback.message.message_id,
        test_prompt_chat_id=callback.message.chat.id,
    )
    await callback.answer()


@error_handler
async def process_test_payment_amount(
    message: types.Message,
    db_user: User,
    db: AsyncSession,
    amount_kopeks: int,
    state: FSMContext,
):
    """Показывает псевдо-счёт: провайдер не вызывается, кредит — по кнопке."""
    if not _is_test_payment_allowed(db_user):
        await message.answer('❌ Тестовая оплата недоступна')
        return

    if amount_kopeks <= 0:
        await message.answer('❌ Некорректная сумма')
        return

    texts = get_texts(db_user.language)
    state_data = await state.get_data()
    prompt_message_id = state_data.get('test_prompt_message_id')
    prompt_chat_id = state_data.get('test_prompt_chat_id', message.chat.id)

    try:
        await message.delete()
    except Exception as delete_error:  # pragma: no cover - зависит от прав бота
        logger.warning('Не удалось удалить сообщение с суммой тестовой оплаты', delete_error=delete_error)

    if prompt_message_id:
        try:
            await message.bot.delete_message(prompt_chat_id, prompt_message_id)
        except Exception as delete_error:  # pragma: no cover - диагностический лог
            logger.warning('Не удалось удалить сообщение с запросом суммы тестовой оплаты', delete_error=delete_error)

    token = secrets.token_urlsafe(8)
    amount_text = settings.format_price(amount_kopeks)

    invoice_message = await message.answer(
        '🧪 <b>Тестовая оплата</b>\n\n'
        f'💰 Сумма: <b>{amount_text}</b>\n\n'
        'Провайдер не вызывается, деньги не списываются.\n'
        'Нажмите «Оплатить», чтобы зачислить сумму на баланс.',
        reply_markup=types.InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    types.InlineKeyboardButton(
                        text='✅ Оплатить',
                        callback_data=f'{TEST_PAYMENT_CONFIRM_PREFIX}{token}',
                    )
                ],
                [types.InlineKeyboardButton(text=texts.BACK, callback_data='balance_topup')],
            ]
        ),
        parse_mode='HTML',
    )

    await state.update_data(
        test_payment_token=token,
        test_payment_amount_kopeks=amount_kopeks,
        test_invoice_message_id=invoice_message.message_id,
        test_invoice_chat_id=invoice_message.chat.id,
    )
    await state.set_state(None)


async def _show_test_payment_success(
    callback: types.CallbackQuery,
    db_user: User,
    amount_kopeks: int,
    *,
    already_credited: bool,
) -> None:
    await callback.answer(
        'Этот тестовый платёж уже зачислен' if already_credited else f'Зачислено {settings.format_price(amount_kopeks)}'
    )

    if already_credited:
        return

    try:
        keyboard = await PaymentService(callback.bot).build_topup_success_keyboard(db_user)
    except Exception as error:  # pragma: no cover - защитная ветка
        logger.warning('Не удалось построить клавиатуру после тестовой оплаты', error=error)
        keyboard = None

    success_text = (
        '✅ <b>Тестовый платёж зачислен</b>\n\n'
        f'💰 Сумма: {settings.format_price(amount_kopeks)}\n'
        f'💳 Баланс: {settings.format_price(db_user.balance_kopeks)}'
    )

    try:
        await callback.message.edit_text(success_text, reply_markup=keyboard, parse_mode='HTML')
    except TelegramBadRequest:  # pragma: no cover - сообщение могло быть удалено
        await callback.message.answer(success_text, reply_markup=keyboard, parse_mode='HTML')


@error_handler
async def confirm_test_payment(
    callback: types.CallbackQuery,
    db_user: User,
    db: AsyncSession,
    state: FSMContext,
):
    if not _is_test_payment_allowed(db_user):
        await callback.answer('❌ Тестовая оплата недоступна', show_alert=True)
        return

    token = callback.data.removeprefix(TEST_PAYMENT_CONFIRM_PREFIX)
    state_data = await state.get_data()
    expected_token = state_data.get('test_payment_token')
    amount_kopeks = state_data.get('test_payment_amount_kopeks')

    if not expected_token or token != expected_token or not amount_kopeks:
        await callback.answer('Тестовая сессия устарела. Начните пополнение заново.', show_alert=True)
        return

    external_id = f'test_payment_{token}'

    if await get_transaction_by_external_id(db, external_id, PaymentMethod.MANUAL):
        await state.update_data(test_payment_token=None, test_payment_amount_kopeks=None)
        await _show_test_payment_success(callback, db_user, amount_kopeks, already_credited=True)
        return

    try:
        await create_transaction(
            db=db,
            user_id=db_user.id,
            type=TransactionType.DEPOSIT,
            amount_kopeks=amount_kopeks,
            description=TEST_PAYMENT_DESCRIPTION,
            payment_method=PaymentMethod.MANUAL,
            external_id=external_id,
            commit=False,
        )
        credited = await add_user_balance(
            db,
            db_user,
            amount_kopeks,
            description=TEST_PAYMENT_DESCRIPTION,
            create_transaction=False,
            commit=False,
        )
        if not credited:
            await db.rollback()
            await callback.answer('❌ Не удалось зачислить тестовый платёж', show_alert=True)
            return

        await db.commit()
        await db.refresh(db_user)
    except IntegrityError:
        # Параллельное нажатие успело создать транзакцию с тем же external_id.
        await db.rollback()
        await state.update_data(test_payment_token=None, test_payment_amount_kopeks=None)
        await _show_test_payment_success(callback, db_user, amount_kopeks, already_credited=True)
        return

    await state.update_data(test_payment_token=None, test_payment_amount_kopeks=None)
    await _show_test_payment_success(callback, db_user, amount_kopeks, already_credited=False)
