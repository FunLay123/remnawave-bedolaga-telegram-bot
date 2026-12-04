"""Dev-мок «Тестовая оплата»: скрыт без флага, доступен админу и не задваивает баланс."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage

from app.config import settings
from app.handlers.balance import test_payment
from app.keyboards.inline import get_payment_methods_keyboard


@pytest.fixture
def state():
    return FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=1, chat_id=7, user_id=7))


@pytest.fixture
def user():
    return SimpleNamespace(id=7, telegram_id=7, language='ru', balance_kopeks=0, restriction_topup=False)


@pytest.fixture
def callback():
    message = SimpleNamespace(
        message_id=10,
        chat=SimpleNamespace(id=7),
        edit_text=AsyncMock(),
        answer=AsyncMock(),
    )
    return SimpleNamespace(
        data='test_payment_confirm_token',
        answer=AsyncMock(),
        message=message,
        bot=MagicMock(),
        from_user=SimpleNamespace(id=7, username='admin'),
    )


def _payment_service_stub() -> type:
    class _PaymentService:
        def __init__(self, _bot) -> None:
            pass

        async def build_topup_success_keyboard(self, _user):
            return None

    return _PaymentService


def test_test_method_is_hidden_without_flag(monkeypatch):
    monkeypatch.setattr(settings, 'PAYMENT_TEST_MODE', False)

    keyboard = get_payment_methods_keyboard(0, 'ru', include_test=True)

    assert not any(button.callback_data == 'topup_test' for row in keyboard.inline_keyboard for button in row)


def test_test_method_is_visible_when_enabled(monkeypatch):
    monkeypatch.setattr(settings, 'PAYMENT_TEST_MODE', True)
    monkeypatch.setattr(settings, 'TELEGRAM_STARS_ENABLED', False)
    monkeypatch.setattr(settings, 'SUPPORT_TOPUP_ENABLED', False)

    keyboard = get_payment_methods_keyboard(0, 'ru', include_test=True)

    assert keyboard.inline_keyboard[0][0].callback_data == 'topup_test'


def test_test_method_is_admin_only(monkeypatch):
    monkeypatch.setattr(settings, 'PAYMENT_TEST_MODE', True)

    monkeypatch.setattr(settings, 'ADMIN_IDS', '')
    assert test_payment._is_test_payment_allowed(SimpleNamespace(telegram_id=7)) is False

    monkeypatch.setattr(settings, 'ADMIN_IDS', '7')
    assert test_payment._is_test_payment_allowed(SimpleNamespace(telegram_id=7)) is True


@pytest.mark.asyncio
async def test_confirm_credits_balance_once(monkeypatch, state, user, callback):
    monkeypatch.setattr(settings, 'PAYMENT_TEST_MODE', True)
    monkeypatch.setattr(settings, 'ADMIN_IDS', '7')
    monkeypatch.setattr(test_payment, 'PaymentService', _payment_service_stub())
    await state.set_data({'test_payment_token': 'token', 'test_payment_amount_kopeks': 10_000})

    create_transaction = AsyncMock()
    add_user_balance = AsyncMock(return_value=True)
    get_transaction = AsyncMock(return_value=None)
    monkeypatch.setattr(test_payment, 'create_transaction', create_transaction)
    monkeypatch.setattr(test_payment, 'add_user_balance', add_user_balance)
    monkeypatch.setattr(test_payment, 'get_transaction_by_external_id', get_transaction)

    db = MagicMock()
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    db.refresh = AsyncMock()

    await test_payment.confirm_test_payment(callback, user, db, state)

    assert create_transaction.await_args.kwargs['external_id'] == 'test_payment_token'
    assert create_transaction.await_args.kwargs['amount_kopeks'] == 10_000
    add_user_balance.assert_awaited_once()
    db.commit.assert_awaited_once()
    callback.answer.assert_awaited_once()
    callback.message.edit_text.assert_awaited_once()
    assert (await state.get_data())['test_payment_token'] is None


@pytest.mark.asyncio
async def test_confirm_does_not_credit_a_processed_payment_again(monkeypatch, state, user, callback):
    monkeypatch.setattr(settings, 'PAYMENT_TEST_MODE', True)
    monkeypatch.setattr(settings, 'ADMIN_IDS', '7')
    await state.set_data({'test_payment_token': 'token', 'test_payment_amount_kopeks': 10_000})

    add_user_balance = AsyncMock(return_value=True)
    monkeypatch.setattr(test_payment, 'create_transaction', AsyncMock())
    monkeypatch.setattr(test_payment, 'add_user_balance', add_user_balance)
    monkeypatch.setattr(test_payment, 'get_transaction_by_external_id', AsyncMock(return_value=object()))

    db = MagicMock()

    await test_payment.confirm_test_payment(callback, user, db, state)

    add_user_balance.assert_not_awaited()
    callback.answer.assert_awaited_once_with('Этот тестовый платёж уже зачислен')


@pytest.mark.asyncio
async def test_non_admin_cannot_confirm(monkeypatch, state, user, callback):
    monkeypatch.setattr(settings, 'PAYMENT_TEST_MODE', True)
    monkeypatch.setattr(settings, 'ADMIN_IDS', '')
    await state.set_data({'test_payment_token': 'token', 'test_payment_amount_kopeks': 10_000})

    add_user_balance = AsyncMock()
    monkeypatch.setattr(test_payment, 'add_user_balance', add_user_balance)

    await test_payment.confirm_test_payment(callback, user, MagicMock(), state)

    add_user_balance.assert_not_awaited()
    callback.answer.assert_awaited_once_with('❌ Тестовая оплата недоступна', show_alert=True)
