"""Bind a top-up callback to the checkout token carried by its buttons.

The token must not leak from an abandoned checkout into a later plain top-up
through the user's global FSM.  Every top-up callback either carries a token
(or a submenu token) and activates it only for the duration of that handler,
or it explicitly clears the remembered token.  Typed amounts then only inherit
a token from the *last* bound screen, never from stale state.

This middleware is also the single guard against a stale payment button: if the
token no longer belongs to a live order (expired, replaced, paid or currently
being processed), the payment handler is not called and the old message is
replaced with the matching purchase/renewal screen.  No provider needs its own
copy of that check.
"""

from __future__ import annotations

from typing import Any

import structlog
from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery

from app.services.subscription_invoice import (
    CHECKOUT_LIVE,
    inspect_checkout,
    invoice_context,
    split_checkout,
)


logger = structlog.get_logger(__name__)


class CheckoutScreenMiddleware(BaseMiddleware):
    # Only these screens can carry a checkout token (see ``bind_buttons``).  A
    # random 16-hex suffix of some unrelated callback must not be mistaken for
    # one.
    _BOUND_PREFIXES = (
        'topup_',
        'balance_topup',
        'platega_method_',
        'cashera_method_',
        'pal24_method_',
    )

    async def __call__(self, handler, event: CallbackQuery, data: dict[str, Any]):
        state = data.get('state')
        if state is None:
            return await handler(event, data)

        base, token = split_checkout(event.data)
        if token and (base or '').startswith(self._BOUND_PREFIXES):
            db_user = data.get('db_user')
            db = data.get('db')
            if db_user is None or db is None:
                # AuthMiddleware always supplies both for a real user callback.
                # Missing them means an unregistered/unit context: keep the old
                # context binding without pretending to verify a checkout.
                await state.update_data(checkout_token=token)
                with invoice_context(token):
                    return await handler(event, data)

            status = await inspect_checkout(getattr(db_user, 'id', None), token)
            if status.state != CHECKOUT_LIVE:
                await self._stop_stale_checkout(event, state, db_user, db, token, status)
                return None

            await state.update_data(checkout_token=token)
            # The token is active only while this callback builds its invoice.
            with invoice_context(token):
                return await handler(event, data)

        # A read-only period screen may reject the tap (expired period, classic
        # routing no longer active).  The handler decides whether to start a new
        # checkout; until that happens the current flow's token must survive,
        # otherwise the next typed amount becomes an ordinary top-up.
        from app.handlers.subscription.purchase import STALE_PERIOD_CALLBACK_PREFIX

        if (event.data or '').startswith(STALE_PERIOD_CALLBACK_PREFIX):
            return await handler(event, data)

        # Any callback without a token ends the *invoice-creation* interaction.
        # Step buttons of a live bound screen always carry the token, so this
        # cannot break a checkout in progress.  Without it, an abandoned
        # Stars/Platega prompt would donate its token to the next plain "top up"
        # amount typed by the user.  Durable screen bindings (checkout_id /
        # checkout_binding) are kept: manual confirmation still needs them.
        state_data = await state.get_data()
        if state_data.get('checkout_token'):
            await state.update_data(checkout_token=None)
        return await handler(event, data)

    async def _stop_stale_checkout(self, event, state, db_user, db, token, status) -> None:
        from app.handlers.subscription.stale_checkout import handle_stale_checkout

        try:
            await handle_stale_checkout(event, state, db_user, db, token, status)
        except Exception:
            # The user must not be left with a spinner and an actionable stale
            # button.  The screen helper answers exactly once for the normal
            # path; this is only the last-resort fallback.
            from app.services.subscription_invoice import CHECKOUT_EXPIRED

            logger.exception('Не удалось показать экран устаревшего заказа', user_id=getattr(db_user, 'id', None))
            message = 'Срок действия заказа истёк' if status.state == CHECKOUT_EXPIRED else 'Не удалось проверить заказ'
            try:
                await event.answer(message)
            except Exception:
                pass
