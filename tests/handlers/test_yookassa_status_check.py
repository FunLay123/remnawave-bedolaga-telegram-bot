"""User-facing YooKassa status button refreshes the payment through the provider."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.handlers.balance import yookassa as yookassa_handlers


class _Session:
    pass


class _FakePaymentService:
    def __init__(self, *, result=None, error: Exception | None = None) -> None:
        self.result = result
        self.error = error
        self.calls: list[tuple[object, int]] = []

    async def get_yookassa_payment_status(self, db: object, local_payment_id: int):
        self.calls.append((db, local_payment_id))
        if self.error is not None:
            raise self.error
        return self.result


def _payment(
    status: str = 'pending',
    *,
    is_paid: bool = False,
    payment_method_type: str = 'sbp',
) -> SimpleNamespace:
    return SimpleNamespace(
        id=17,
        yookassa_payment_id='32a24142-000f-5001-a000-15d15eb1f75c',
        amount_kopeks=15000,
        status=status,
        is_paid=is_paid,
        is_succeeded=status == 'succeeded' and is_paid,
        is_pending=status == 'pending',
        is_failed=status in {'canceled', 'failed'},
        created_at=datetime(2026, 12, 2, 14, 38, tzinfo=UTC),
        payment_method_type=payment_method_type,
        user=None,
    )


def _callback() -> SimpleNamespace:
    return SimpleNamespace(
        data='check_yookassa_17',
        bot=object(),
        from_user=SimpleNamespace(id=1823155788),
        answer=AsyncMock(),
        message=SimpleNamespace(edit_text=AsyncMock(), answer=AsyncMock()),
    )


def _patch_payment_lookup(monkeypatch: pytest.MonkeyPatch, payment: SimpleNamespace) -> None:
    async def fake_get_payment(db, local_id):
        return payment

    monkeypatch.setattr(
        'app.database.crud.yookassa.get_yookassa_payment_by_local_id',
        fake_get_payment,
    )


@pytest.mark.asyncio
async def test_button_refreshes_pending_payment_through_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    local_payment = _payment(status='pending')
    refreshed_payment = _payment(status='succeeded', is_paid=True)
    payment_service = _FakePaymentService(result={'payment': refreshed_payment})

    _patch_payment_lookup(monkeypatch, local_payment)
    monkeypatch.setattr(yookassa_handlers, 'PaymentService', lambda bot: payment_service)

    callback = _callback()
    db = _Session()

    await yookassa_handlers.check_yookassa_payment_status(callback, db)

    assert payment_service.calls == [(db, 17)]
    message_text = callback.answer.await_args.args[0]
    assert 'Оплачен' in message_text
    assert 'Средства зачислены' in message_text


@pytest.mark.asyncio
async def test_button_keeps_local_status_when_provider_check_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    local_payment = _payment(status='pending')
    payment_service = _FakePaymentService(error=RuntimeError('YooKassa is down'))

    _patch_payment_lookup(monkeypatch, local_payment)
    monkeypatch.setattr(yookassa_handlers, 'PaymentService', lambda bot: payment_service)

    callback = _callback()

    await yookassa_handlers.check_yookassa_payment_status(callback, _Session())

    assert len(payment_service.calls) == 1
    message_text = callback.answer.await_args.args[0]
    assert 'Ожидает оплаты' in message_text


@pytest.mark.asyncio
async def test_button_does_not_call_provider_for_final_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    local_payment = _payment(status='succeeded', is_paid=True)
    payment_service = _FakePaymentService()

    _patch_payment_lookup(monkeypatch, local_payment)
    monkeypatch.setattr(yookassa_handlers, 'PaymentService', lambda bot: payment_service)

    callback = _callback()

    await yookassa_handlers.check_yookassa_payment_status(callback, _Session())

    assert payment_service.calls == []
    message_text = callback.answer.await_args.args[0]
    assert 'Оплачен' in message_text
