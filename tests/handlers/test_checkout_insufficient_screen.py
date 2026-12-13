from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.handlers.subscription import purchase as purchase_mod


TOKEN = 'abcdef1234567890'


def _callback():
    return SimpleNamespace(
        message=SimpleNamespace(edit_text=AsyncMock()),
        answer=AsyncMock(),
    )


def _user():
    return SimpleNamespace(id=1, language='ru')


@pytest.mark.asyncio
async def test_redis_save_failure_never_offers_an_unbound_payment(monkeypatch):
    monkeypatch.setattr(purchase_mod, 'save_checkout', AsyncMock(return_value=None))
    callback = _callback()

    await purchase_mod._show_insufficient_checkout(
        callback,
        _user(),
        AsyncMock(),
        {'total_price': 10000},
        100,
        'Недостаточно средств',
        resume_callback=None,
    )

    text = callback.message.edit_text.await_args.args[0]
    assert 'Не удалось сохранить заказ' in text
    assert callback.message.edit_text.await_args.kwargs['reply_markup'].inline_keyboard


@pytest.mark.asyncio
async def test_tiny_shortage_opens_a_bound_amount_selection(monkeypatch):
    from app.handlers.balance import main as balance_main

    monkeypatch.setattr(purchase_mod, 'save_checkout', AsyncMock(return_value=TOKEN))
    monkeypatch.setattr(
        balance_main,
        '_get_method_limits_map',
        AsyncMock(return_value={'yookassa': (10000, 100000)}),
    )
    amount_screen = AsyncMock(return_value=True)
    monkeypatch.setattr(balance_main, '_show_amount_select_screen', amount_screen)
    callback = _callback()

    await purchase_mod._show_insufficient_checkout(
        callback,
        _user(),
        AsyncMock(),
        {'total_price': 10000},
        99,
        'Недостаточно средств',
        resume_callback=None,
    )

    amount_screen.assert_awaited_once()
    assert amount_screen.await_args.args[3] == TOKEN
    callback.message.edit_text.assert_not_called()


@pytest.mark.asyncio
async def test_supported_shortage_renders_bound_method_buttons(monkeypatch):
    from app.handlers.balance import main as balance_main

    monkeypatch.setattr(purchase_mod, 'save_checkout', AsyncMock(return_value=TOKEN))
    monkeypatch.setattr(
        balance_main,
        '_get_method_limits_map',
        AsyncMock(return_value={'yookassa': (10000, 100000)}),
    )
    monkeypatch.setattr(
        purchase_mod,
        'get_insufficient_balance_keyboard',
        lambda *args, **kwargs: InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text='YooKassa', callback_data='topup_amount|yookassa|50000')],
            ]
        ),
    )
    callback = _callback()

    await purchase_mod._show_insufficient_checkout(
        callback,
        _user(),
        AsyncMock(),
        {'total_price': 10000},
        50000,
        'Недостаточно средств',
        resume_callback=None,
    )

    markup = callback.message.edit_text.await_args.kwargs['reply_markup']
    callbacks = [button.callback_data for row in markup.inline_keyboard for button in row]
    assert any(data and data.startswith('topup_amount|yookassa|50000|') for data in callbacks)
