"""Screen shown when an old payment button belongs to a non-live checkout.

The middleware stops the payment handler before any invoice is created.  This
module only explains the stop and puts the user back on the screen they would
have reached from a fresh order:

* expired/replaced order -> the existing period selection screen (purchase or
  the exact renewal target), or a safe subscription screen when the route is
  unknown;
* already paid -> the current subscription;
* processing/uncertain -> a status screen that must not invite a second payment.

Existing handlers are invoked through a quiet callback proxy: they may answer
the callback internally, but the user must receive exactly one non-modal toast.
"""

from __future__ import annotations

import structlog
from aiogram.types import InlineKeyboardMarkup

from app.config import settings
from app.database.crud.subscription import get_subscription_by_id_for_user
from app.handlers.subscription.purchase import (
    _QuietCallback,
    handle_extend_subscription,
    show_subscription_info,
    start_subscription_purchase,
)
from app.services.subscription_invoice import (
    CHECKOUT_EXPIRED,
    CHECKOUT_PAID,
    CHECKOUT_PROCESSING,
    CHECKOUT_UNKNOWN,
    CheckoutStatus,
    clear_checkout_state,
)
from app.utils.notification_emoji import style_notification_text
from app.utils.payment_button_styles import styled_button


logger = structlog.get_logger(__name__)

STALE_CHECKOUT_TOAST = 'Срок действия заказа истёк'
PAID_CHECKOUT_TOAST = 'Заказ уже оплачен'
PROCESSING_CHECKOUT_TOAST = 'Заказ уже обрабатывается'
UNVERIFIABLE_CHECKOUT_TOAST = 'Не удалось проверить заказ'

_PURCHASE_ACTIONS = frozenset({None, 'purchase', 'tariff_purchase', 'daily_tariff_purchase'})


def _toast_for(status: CheckoutStatus) -> str:
    if status.state == CHECKOUT_PAID:
        return PAID_CHECKOUT_TOAST
    if status.state == CHECKOUT_PROCESSING:
        return PROCESSING_CHECKOUT_TOAST
    if status.state == CHECKOUT_UNKNOWN:
        return UNVERIFIABLE_CHECKOUT_TOAST
    return STALE_CHECKOUT_TOAST


async def handle_stale_checkout(
    callback,
    state,
    db_user,
    db,
    token: str,
    status: CheckoutStatus,
) -> None:
    """Stop a stale order once and render the appropriate safe screen."""
    # ``finish_input`` only acts when the FSM belongs to *this* stopped token;
    # a stored token of another order is left untouched even if that order is
    # the newer one.  This also covers the mixed case: FSM still points to the
    # old order while Redis already has a newer cart.
    await clear_checkout_state(state, token, finish_input=True)
    # Exactly one answer for the whole interaction.  Non-modal: the user gets a
    # toast while the old message is replaced in place.
    try:
        await callback.answer(_toast_for(status))
    except Exception:
        logger.warning('Не удалось показать тост устаревшего заказа', token=token)

    try:
        if status.state == CHECKOUT_PROCESSING:
            await _render_processing(callback)
        elif status.state == CHECKOUT_PAID or status.state == CHECKOUT_UNKNOWN:
            await _render_subscription(callback, db_user, db)
        elif not await _render_expired(
            callback,
            state,
            db_user,
            db,
            status.route or {},
        ):
            # Unknown route: the subscription screen is the only one that is
            # always safe to show without guessing a purchase.
            await _render_subscription(callback, db_user, db)
    except Exception:
        # The toast already went out; never fall back to a new invoice or a
        # second answer.  A logging-only failure is safer than a broken screen.
        logger.exception(
            'Не удалось показать экран устаревшего заказа',
            user_id=getattr(db_user, 'id', None),
            token=token,
        )


async def _render_expired(callback, state, db_user, db, route: dict) -> bool:
    """Rebuild the period screen of the expired order; False if impossible.

    Every purchase restoration is read-only: the tap itself never writes the
    FSM or a cart.  The classic period screen uses ``stale_period_*`` callbacks,
    and only an explicit valid choice starts a new checkout.  This holds whether
    or not another order is live.

    Returns ``True`` when a screen was rendered.
    """
    if not route or 'action' not in route:
        # No trustworthy route (older checkout, lost Redis record): never guess
        # a subscription, show the safe existing subscription screen.
        return False
    action = route.get('action')
    if action == 'extend':
        subscription_id = route.get('subscription_id')
        if isinstance(subscription_id, int):
            subscription = await get_subscription_by_id_for_user(db, subscription_id, db_user.id)
            if (
                subscription is not None
                and getattr(subscription, 'user_id', None) == db_user.id
                and await _renewal_target_is_current(state, db_user, subscription)
            ):
                await handle_extend_subscription(
                    _QuietCallback(callback),
                    db_user,
                    db,
                    None,
                    target_subscription=subscription,
                    entry_callback=route.get('extend_entry_callback'),
                )
                return True
        # No trustworthy target: do not render periods that confirmation would
        # apply to whichever subscription happens to be current now.
        return False

    if action in _PURCHASE_ACTIONS:
        route_tariff_id = route.get('tariff_id')
        return await start_subscription_purchase(
            _QuietCallback(callback),
            state,
            db_user,
            db,
            allow_new_message=False,
            create_checkout=False,
            bind_state=False,
            route_tariff_id=route_tariff_id if isinstance(route_tariff_id, int) else None,
        )

    return False


async def _renewal_target_is_current(state, db_user, target) -> bool:
    """Whether confirmation of this screen would renew ``target`` itself.

    A tariff subscription renders ``tariff_extend:{sub}:{tariff}:{period}`` and
    the confirmation loads that id from its own quote, so no FSM state is
    involved: an empty or different ``active_subscription_id`` is harmless.

    Classic renewal buttons carry only the period; ``confirm_extend_subscription``
    resolves the target from ``active_subscription_id`` (multi-tariff) or
    ``db_user.subscription``.  If that is a different subscription, showing
    periods here would silently renew the wrong one; the caller falls back to the
    safe subscription screen.
    """
    if getattr(target, 'tariff_id', None):
        return True
    if settings.is_multi_tariff_enabled():
        try:
            data = await state.get_data()
        except Exception:
            return False
        return data.get('active_subscription_id') == target.id
    current = getattr(db_user, 'subscription', None)
    return getattr(current, 'id', None) == target.id


async def _render_subscription(callback, db_user, db) -> None:
    await show_subscription_info(_QuietCallback(callback), db_user, db)


async def _render_processing(callback) -> None:
    text = style_notification_text(
        '⏳ <b>Заказ уже обрабатывается</b>\n\n'
        'Оплата по этому заказу ещё проверяется. Не оплачивайте повторно — '
        'результат придёт автоматически.'
    )
    markup = InlineKeyboardMarkup(
        inline_keyboard=[
            [styled_button('nav:my_subscription', 'Моя подписка', callback_data='menu_subscription')],
            [styled_button('nav:main_menu', 'Главное меню', callback_data='back_to_menu')],
        ]
    )
    try:
        await callback.message.edit_text(text, reply_markup=markup, parse_mode='HTML')
    except Exception:
        logger.warning('Не удалось заменить сообщение устаревшего заказа')


def typed_amount_stale_text(status: CheckoutStatus) -> str:
    """Russian notice for a typed amount that inherited a non-live token."""
    if status.state == CHECKOUT_PAID:
        return '✅ Заказ уже оплачен. Откройте «Моя подписка».'
    if status.state == CHECKOUT_PROCESSING:
        return '⏳ Заказ уже обрабатывается. Дождитесь результата и не оплачивайте повторно.'
    if status.state == CHECKOUT_UNKNOWN:
        return '⚠️ Не удалось проверить заказ. Попробуйте ещё раз через минуту.'
    if status.state == CHECKOUT_EXPIRED:
        return '⌛️ Срок действия заказа истёк. Выберите период заново.'
    return STALE_CHECKOUT_TOAST
