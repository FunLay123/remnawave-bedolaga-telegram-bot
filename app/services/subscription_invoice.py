"""One explicit bot checkout, carried through the selected provider's local invoice.

The user picks a subscription/period, lacks balance and taps "top up N ₽".  The
saved cart gets an unguessable ``checkout_id``; the top-up buttons of that screen
carry it in their callback data and every provider stores it in the local
payment metadata.  When *that* invoice is paid, the cart is fulfilled and the
single result notification is sent from here.  Ordinary top-ups cannot fulfil
a token-bound cart.

SUBSCRIPTION_AUTO_CHECKOUT_ENABLED controls creation of bound checkouts.
AUTO_PURCHASE_AFTER_TOPUP_ENABLED independently controls the legacy scan of
unbound carts.  Both use UserCartService and share the tariff purchase and
renewal handlers, so disabling the legacy scan does not disable those handlers.

The token is the only key that may fulfil a checkout.  A token-bound invoice is
always handled here (even when the cart is gone), so a stale/replaced invoice
can never fall through to the legacy "buy from any saved cart after topup"
path.  Fulfilment is protected by a Redis claim shared with manual confirmation.
"""

import html
import json
import re
import secrets
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime

import structlog
from aiogram.types import InlineKeyboardMarkup
from sqlalchemy import select

from app.config import settings
from app.database.models import Subscription, User
from app.services.user_cart_service import user_cart_service
from app.utils.formatters import format_days_declension
from app.utils.notification_emoji import style_notification_text
from app.utils.payment_button_styles import styled_button
from app.utils.payment_utils import PAYMENT_BULLET, PAYMENT_SCREEN_HEADER, PAYMENT_SUB_BULLET
from app.utils.subscription_utils import direct_connect_url
from app.utils.timezone import format_local_datetime


logger = structlog.get_logger(__name__)

_TOKEN_RE = re.compile('[0-9a-f]{16}')
_CLAIM_KEY = 'checkout_claim:{user_id}:{token}'
_OFFER_KEY = 'checkout_offer:{user_id}:{action}:{subscription_id}:{tariff_id}:{period_days}'
_ROUTE_KEY = 'checkout_route:{user_id}:{token}'
_MANUAL_QUOTE_KEY = 'manual_quote:{user_id}:{quote_id}'
_MANUAL_QUOTE_TTL = 30 * 60
# The route has to survive the cart (and its offer) so a stale payment button
# can still render the matching purchase/renewal screen.  It carries no money
# and no token of its own, so a long retention is safe.
_ROUTE_TTL = 30 * 24 * 3600

MANUAL_ACTIONS = frozenset(
    {
        'tariff_purchase',
        'daily_tariff_purchase',
        'tariff_extend',
    }
)


class CheckoutNotificationError(RuntimeError):
    """The paid-checkout result screen could not be delivered at all.

    Raised only after the primary HTML message and a plain-text retry both
    failed.  The claim/cart state is already final, so the outer payment
    fallback may safely try one more message; it must never purchase again.
    """


# Claim values.  ``DONE`` and ``UNCERTAIN`` are terminal enough to forbid a
# second purchase: the cart may survive a crash after commit, so a replay must
# never debit it twice.
CLAIM_PROCESSING = 'processing'
CLAIM_DONE = 'done'
CLAIM_UNCERTAIN = 'uncertain'

# Result of inspecting a checkout before creating another invoice / offering an
# alternative payment method.  Only ``LIVE`` may start a new payment; every
# other value is a fail-safe stop.
CHECKOUT_LIVE = 'live'
CHECKOUT_EXPIRED = 'expired'
CHECKOUT_PAID = 'paid'
CHECKOUT_PROCESSING = 'processing'
CHECKOUT_UNKNOWN = 'unknown'

# Set only while an invoice is being created for an explicit checkout.  It is
# deliberately a context variable: a later, unrelated top-up must not inherit
# the token just because it runs in the same process.
_checkout: ContextVar[str | None] = ContextVar('subscription_checkout', default=None)


@dataclass(frozen=True)
class Receipt:
    renewed: bool
    days: int
    end_date: datetime
    charged: int
    #: Фактические бонусные дни покупателя, уже вошедшие в ``end_date``.
    #: Ноль — штатный чек без строки награды.
    bonus_days: int = 0


@dataclass(frozen=True)
class CheckoutStatus:
    """Immutable answer to "may this checkout still create a new invoice?"."""

    state: str
    route: dict | None = None


def _valid_token(token: object) -> str | None:
    return token if isinstance(token, str) and _TOKEN_RE.fullmatch(token) else None


def _safe_int(value: object) -> int | None:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _claim_ttl() -> int:
    """Keep the claim at least as long as the cart, plus a replay grace window.

    The previous short intent TTL (30 min) expired *before* the 1-hour cart, so
    a retried webhook could fulfil the same cart a second time.
    """
    cart_ttl = int(getattr(settings, 'CART_TTL_SECONDS', 3600) or 3600)
    return max(cart_ttl, 3600) + 3600


def _money(kopeks: int | None) -> str:
    """Exact rouble amount: 19999 → «199,99 ₽», 99 → «0,99 ₽»."""
    amount = int(kopeks or 0)
    sign = '-' if amount < 0 else ''
    rubles, kopecks = divmod(abs(amount), 100)
    if kopecks:
        return f'{sign}{rubles},{kopecks:02d} ₽'
    return f'{sign}{rubles} ₽'


def checkout_token(metadata: dict | str | None) -> str | None:
    """Token bound to a provider payment, if this is an explicit checkout."""
    if isinstance(metadata, str):
        import json

        try:
            metadata = json.loads(metadata)
        except (TypeError, ValueError):
            return None
    if not isinstance(metadata, dict):
        return None
    return _valid_token(metadata.get('checkout_id'))


async def save_checkout(user_id: int, cart: dict, *, message_id: int | None = None) -> str | None:
    """Bind a cart to one explicit checkout and return its unguessable token.

    ``return_to_cart`` is intentionally off: the legacy "top-up intent" flag
    would let *any* later deposit consume the cart. The token is the only key
    that may fulfil this checkout.
    """
    token = secrets.token_hex(8)
    cart.update(
        checkout_id=token,
        return_to_cart=False,
        user_id=user_id,
    )
    if await user_cart_service.save_user_cart(user_id, cart):
        if cart.get('cart_mode') in (None, 'purchase', 'extend') and not cart.get('tariff_id'):
            if not await remember_checkout_offer(user_id, cart, token, message_id):
                await user_cart_service.delete_cart_version(user_id, token)
                return None
        # Best effort: a missing route must not turn a valid checkout into an
        # error.  It is only needed to explain an expired button later.
        await remember_checkout_route(user_id, cart, token)
        return token
    return None


def checkout_binding(cart: dict | None) -> dict:
    """Identity of the order a cart belongs to.

    The manual confirmation and the reminder of an already-created order use
    this to find the checkout even after the provider has consumed and deleted
    the cart.  Only the same subscription/tariff/period may reuse the binding.
    """
    source = cart if isinstance(cart, dict) else {}
    return {
        'action': source.get('cart_mode') or 'purchase',
        'subscription_id': _safe_int(source.get('subscription_id')),
        'tariff_id': _safe_int(source.get('tariff_id')),
        'period_days': _safe_int(source.get('period_days')),
    }


def checkout_screen_binding(cart: dict | None, message_id: int | None) -> dict:
    """Order identity plus the exact message that rendered it.

    Two screens may describe the same order parameters (e.g. the same renewal
    period).  Message identity is what makes the FSM binding screen-scoped: an
    old screen A must never pick up the token that the current FSM recorded for
    a newer screen B just because the order fields happen to match.
    """
    binding = checkout_binding(cart)
    binding['message_id'] = message_id if isinstance(message_id, int) else None
    return binding


def _offer_key(
    user_id: int,
    *,
    action: str,
    subscription_id: int | None,
    tariff_id: int | None,
    period_days: int | None,
    message_id: int | None = None,
) -> str:
    key = _OFFER_KEY.format(
        user_id=user_id,
        action=action,
        subscription_id=subscription_id if subscription_id is not None else '-',
        tariff_id=tariff_id if tariff_id is not None else '-',
        period_days=period_days if period_days is not None else '-',
    )
    return f'{key}:{message_id}' if isinstance(message_id, int) else key


async def remember_checkout_offer(user_id: int, cart: dict, token: str, message_id: int | None) -> bool:
    """Remember which checkout belongs to a rendered order, independent of the cart.

    Redis keeps the cart only until it is fulfilled.  A stale screen callback
    arrives *after* the provider has already consumed the cart; without this
    record the token would look absent and the callback could degrade into an
    ordinary balance purchase (double debit).  The record outlives the cart by
    the same grace window as the claim.
    """
    token = _valid_token(token)
    if not token:
        return False
    client = user_cart_service._get_redis_client()
    if client is None:
        return False
    binding = checkout_binding(cart)
    try:
        await client.setex(
            _offer_key(user_id, **binding, message_id=message_id),
            _claim_ttl(),
            token,
        )
        return True
    except Exception:
        logger.exception('Не удалось запомнить привязку заказа к экрану', user_id=user_id)
        return False


async def _load_checkout_offer(
    user_id: int,
    *,
    action: str,
    subscription_id: int | None,
    tariff_id: int | None,
    period_days: int | None,
    message_id: int | None,
) -> str | None:
    client = user_cart_service._get_redis_client()
    if client is None:
        if isinstance(message_id, int):
            raise RuntimeError('Checkout offer storage unavailable')
        return None
    try:
        raw = await client.get(
            _offer_key(
                user_id,
                action=action,
                subscription_id=subscription_id,
                tariff_id=tariff_id,
                period_days=period_days,
                message_id=message_id,
            )
        )
    except Exception:
        logger.exception('Не удалось прочитать привязку заказа к экрану', user_id=user_id)
        raise
    if isinstance(raw, bytes):
        raw = raw.decode()
    return _valid_token(raw)


def _route_key(user_id: int, token: str) -> str:
    return _ROUTE_KEY.format(user_id=user_id, token=token)


async def remember_checkout_route(user_id: int, cart: dict, token: str) -> bool:
    """Remember the purchase/renewal route of a checkout outside its cart.

    The cart (and the screen offer) expires long before a user may tap an old
    payment button.  The route lets the bot replace that button with the
    matching period selection screen instead of guessing another subscription.
    """
    token = _valid_token(token)
    if not token:
        return False
    client = user_cart_service._get_redis_client()
    if client is None:
        return False
    payload = {'user_id': int(user_id), **checkout_binding(cart)}
    if isinstance(cart, dict) and cart.get('extend_entry_callback'):
        payload['extend_entry_callback'] = cart['extend_entry_callback']
    try:
        await client.setex(_route_key(user_id, token), _ROUTE_TTL, json.dumps(payload))
        return True
    except Exception:
        logger.exception('Не удалось сохранить маршрут заказа', user_id=user_id)
        return False


async def _load_checkout_route(user_id: int, token: str) -> dict | None:
    client = user_cart_service._get_redis_client()
    if client is None:
        return None
    try:
        raw = await client.get(_route_key(user_id, token))
    except Exception:
        logger.exception('Не удалось прочитать маршрут заказа', user_id=user_id)
        return None
    if isinstance(raw, bytes):
        raw = raw.decode()
    if not raw:
        return None
    try:
        route = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(route, dict) or _safe_int(route.get('user_id')) != int(user_id):
        return None
    if route.get('action') not in {'purchase', 'extend', 'tariff_purchase', 'daily_tariff_purchase', None}:
        return None
    return route


async def load_checkout_route(user_id: int, token: str | None) -> dict | None:
    """Public route lookup used by the stale-button screen."""
    token = _valid_token(token)
    if not token:
        return None
    return await _load_checkout_route(user_id, token)


async def _token_has_live_cart(
    user_id: int,
    token: str,
    cart_modes: set[str] | frozenset[str] | tuple[str, ...] | None = None,
) -> bool:
    """Whether the exact token is still carried by a live cart."""
    carts: list[dict] = []
    try:
        global_cart = await user_cart_service.get_user_cart(user_id)
        if isinstance(global_cart, dict):
            carts.append(global_cart)
        carts.extend(await user_cart_service.get_all_subscription_carts(user_id))
    except Exception:
        logger.exception('Не удалось проверить живую корзину заказа', user_id=user_id)
        return False
    for cart in carts:
        if not isinstance(cart, dict):
            continue
        if _valid_token(cart.get('checkout_id')) != token:
            continue
        if cart_modes is not None and cart.get('cart_mode') not in cart_modes:
            continue
        return True
    return False


async def live_checkout_tokens(user_id: int, *, exclude: str | None = None) -> list[str]:
    """Tokens currently carried by a cart, in cart read order.

    Used to protect an order that is still in progress from a stale button of a
    different order.  Redis errors return an empty list; callers must not turn
    that into "there is no other order" when they also need to fail closed.
    """
    token = _valid_token(exclude)
    carts: list[dict] = []
    try:
        global_cart = await user_cart_service.get_user_cart(user_id)
        if isinstance(global_cart, dict):
            carts.append(global_cart)
        carts.extend(await user_cart_service.get_all_subscription_carts(user_id))
    except Exception:
        logger.exception('Не удалось перечислить активные заказы', user_id=user_id)
        return []
    tokens: list[str] = []
    for cart in carts:
        if not isinstance(cart, dict):
            continue
        cart_token = _valid_token(cart.get('checkout_id'))
        if cart_token and cart_token != token and cart_token not in tokens:
            tokens.append(cart_token)
    return tokens


def _cart_token_and_owner(raw: bytes | str | None) -> tuple[str | None, int | None]:
    if not raw:
        return None, None
    if isinstance(raw, bytes):
        try:
            raw = raw.decode()
        except UnicodeDecodeError:
            return None, None
    try:
        cart = json.loads(raw)
    except (TypeError, ValueError):
        return None, None
    if not isinstance(cart, dict):
        return None, None
    return _valid_token(cart.get('checkout_id')), _safe_int(cart.get('user_id'))


async def _cart_with_token_exists(client, user_id: int, token: str) -> bool:
    """Raise on Redis errors instead of silently saying "no cart".

    ``inspect_checkout`` must distinguish "the order expired" from "we cannot
    verify anything right now"; the latter fails closed.
    """
    global_key = f'user_cart:{user_id}'
    raw = await client.get(global_key)
    cart_token, owner = _cart_token_and_owner(raw)
    if cart_token == token and (owner is None or owner == int(user_id)):
        return True
    cursor: int | bytes = 0
    while True:
        cursor, keys = await client.scan(cursor=cursor, match=f'user_cart:{user_id}:sub:*', count=50)
        for raw_key in keys:
            key = raw_key.decode() if isinstance(raw_key, bytes) else raw_key
            raw_cart = await client.get(key)
            cart_token, owner = _cart_token_and_owner(raw_cart)
            if cart_token == token and (owner is None or owner == int(user_id)):
                return True
        if not cursor or cursor == 0 or cursor == b'0':
            break
    return False


async def inspect_checkout(user_id: int, token: str | None) -> CheckoutStatus:
    """Shared validity check for an explicit-checkout payment.

    Only ``CHECKOUT_LIVE`` may create another invoice or offer another payment
    method.  A paid/processing/uncertain claim is terminal.  Any Redis error is
    ``CHECKOUT_UNKNOWN`` so callers fail closed instead of spending money on an
    unverifiable order.
    """
    token = _valid_token(token)
    if not token:
        return CheckoutStatus(CHECKOUT_UNKNOWN)
    client = user_cart_service._get_redis_client()
    if client is None:
        return CheckoutStatus(CHECKOUT_UNKNOWN)
    try:
        claim = await _read_claim(client, _claim_key(user_id, token))
    except Exception:
        logger.exception('Не удалось проверить отметку заказа', user_id=user_id)
        return CheckoutStatus(CHECKOUT_UNKNOWN)
    route = await _load_checkout_route(user_id, token)
    if claim == CLAIM_DONE:
        return CheckoutStatus(CHECKOUT_PAID, route)
    if claim in {CLAIM_PROCESSING, CLAIM_UNCERTAIN}:
        return CheckoutStatus(CHECKOUT_PROCESSING, route)
    try:
        live = await _cart_with_token_exists(client, user_id, token)
    except Exception:
        logger.exception('Не удалось проверить живую корзину заказа', user_id=user_id)
        return CheckoutStatus(CHECKOUT_UNKNOWN, route)
    return CheckoutStatus(CHECKOUT_LIVE if live else CHECKOUT_EXPIRED, route)


async def checkout_is_live(user_id: int, token: str | None) -> bool:
    """Convenience boolean for callers that only gate a proactive send."""
    return (await inspect_checkout(user_id, token)).state == CHECKOUT_LIVE


async def clear_checkout_state(state, token: str | None = None, *, finish_input: bool = False) -> None:
    """Forget checkout markers in the FSM without touching a newer order.

    With ``token`` only markers belonging to that exact checkout are removed; a
    screen that already switched to a newer order keeps its binding.  Without
    it every checkout marker is dropped (the feature is disabled or the user is
    starting a fresh ordinary flow).

    ``finish_input=True`` also ends a pending typed-amount prompt, but only when
    the state belongs to the stopped checkout.  Otherwise the next typed number
    would keep the old payment method and silently create an ordinary invoice.
    """
    if state is None:
        return
    try:
        data = await state.get_data()
    except Exception:
        return
    stored_token = data.get('checkout_token')
    stored_id = data.get('checkout_id')
    # The typed-amount prompt belongs to ``checkout_token`` only.  A durable
    # screen marker (``checkout_id``) never proves that the pending input is
    # this order's amount: after a plain ``balance_topup`` it can survive while
    # an independent add_traffic/add_premium_traffic prompt is waiting.  Such a
    # prompt must keep its fields; only the matching marker is removed below.
    owns_input = token is None or stored_token == token
    if finish_input and owns_input:
        try:
            await state.clear()
            return
        except Exception:
            logger.warning('Не удалось завершить ввод суммы заказа', token=token)
    updates: dict = {}
    if stored_token is not None and (token is None or stored_token == token):
        updates['checkout_token'] = None
    if stored_id is not None and (token is None or stored_id == token):
        updates['checkout_id'] = None
        if data.get('checkout_binding') is not None:
            updates['checkout_binding'] = None
    if updates:
        try:
            await state.update_data(**updates)
        except Exception:
            logger.warning('Не удалось очистить состояние заказа', token=token)


async def resolve_manual_checkout_token(
    user_id: int,
    *,
    action: str,
    stored_token: str | None = None,
    subscription_id: int | None = None,
    tariff_id: int | None = None,
    period_days: int | None = None,
    cart_modes: set[str] | frozenset[str] | tuple[str, ...] | None = None,
    message_id: int | None = None,
) -> str | None:
    """Token that a manual confirmation must claim, or ``None`` for a plain buy.

    Resolution is anchored to the order identity captured when the screen was
    rendered (FSM binding / Redis offer record).  A stale callback after the
    provider fulfilled the checkout therefore still finds its
    (``done``/``processing``) claim and is blocked, even when the cart was
    deleted and the FSM was cleared.

    Deliberately never falls back to "whatever cart is live now": a cart created
    *after* this screen belongs to a newer order, and adopting it would let an
    old button consume (and later delete) that newer order.
    """
    token = _valid_token(stored_token)
    if not token or isinstance(message_id, int):
        screen_token = await _load_checkout_offer(
            user_id,
            action=action,
            subscription_id=subscription_id,
            tariff_id=tariff_id,
            period_days=period_days,
            message_id=message_id,
        )
        if isinstance(message_id, int):
            # Claim the exact screen directly. A webhook can remove the cart
            # between a claim read and a separate cart lookup.
            if screen_token or token:
                return screen_token or token
        token = screen_token
    if not token:
        return None

    client = user_cart_service._get_redis_client()
    if client is None:
        # A stored/rendered binding must fail closed; an unverifiable offer from
        # an unavailable Redis can only be ignored.
        return token
    try:
        claim = await _read_claim(client, _claim_key(user_id, token))
    except Exception:
        logger.exception('Не удалось проверить отметку привязанного заказа', user_id=user_id)
        return token
    if claim is not None:
        return token
    if await _token_has_live_cart(user_id, token, cart_modes):
        return token
    # The checkout was never paid and its cart is gone: this is an abandoned
    # order, not an executed one.  A plain balance purchase is safe again.
    return None


def bind_buttons(keyboard: InlineKeyboardMarkup, token: str | None) -> InlineKeyboardMarkup:
    """Attach the checkout token to every top-up button of the shortage screen.

    All methods (not only Platega/Cashera) must keep the binding through the
    method list, otherwise an explicit checkout silently degrades to a plain
    top-up.  The token is stripped/consumed by the checkout middleware.
    """
    if not token:
        return keyboard
    for row in keyboard.inline_keyboard:
        for button in row:
            data = button.callback_data or ''
            if not data:
                continue
            if data.endswith(f'|{token}'):
                continue
            if (
                data == 'balance_topup'
                or (data.startswith('topup_') and data != 'topup_support')
                or data.startswith(('platega_method_', 'cashera_method_', 'pal24_method_'))
            ):
                button.callback_data = f'{data}|{token}'
    return keyboard


def split_checkout(data: str | None) -> tuple[str, str | None]:
    """Split ``callback|token``; anything else is returned unchanged."""
    prefix, _, suffix = (data or '').rpartition('|')
    token = _valid_token(suffix)
    return (prefix, token) if token else (data or '', None)


@contextmanager
def invoice_context(token: str | None):
    """Only direct invoice creation inherits this token, never a later topup."""
    reset = _checkout.set(token)
    try:
        yield
    finally:
        _checkout.reset(reset)


def invoice_metadata(metadata: dict | None) -> dict:
    payload = dict(metadata) if isinstance(metadata, dict) else {}
    token = _checkout.get()
    if token:
        payload['checkout_id'] = token
    return payload


def invoice_payload(payload: str) -> str:
    token = _checkout.get()
    return f'{payload}_checkout_{token}' if token else payload


def current_checkout_token() -> str | None:
    """Token active in the current invoice-creation context, if any."""
    return _checkout.get()


def payload_metadata(payload: str | None, expected_user_id: int | None = None) -> dict:
    """Token from a provider payload (Stars/CryptoBot keep metadata there).

    The payer id embedded in the payload must match the credited user: a
    forwarded/foreign payload must not claim someone else's checkout.
    """
    match = re.fullmatch(r'balance_(\d+)_\d+_checkout_([0-9a-f]{16})', payload or '')
    if not match:
        return {}
    if expected_user_id is not None and int(match[1]) != int(expected_user_id):
        return {}
    return {'checkout_id': match[2]}


async def checkout_owns_result(user_id: int, metadata: dict | None) -> bool:
    """Whether the final user message for this payment belongs to checkout.

    This is a pure metadata decision: a token-bound invoice is *always*
    finished by ``finish_checkout`` (which also covers a stale/expired cart and
    sends exactly one message).  Providers therefore skip their generic
    "balance topped up" screen without a second Redis decision that could
    disagree with the claim.
    """
    return checkout_token(metadata) is not None


def _claim_key(user_id: int, token: str) -> str:
    return _CLAIM_KEY.format(user_id=user_id, token=token)


def _delivery_failed_definitely(error: BaseException) -> bool:
    """Запрос гарантированно отклонён Telegram и сообщение не доставлено.

    Только явные 4xx-отказы: таймаут, обрыв сети и 5xx могли случиться уже
    после доставки, поэтому повторять объединённый чек нельзя. Неизвестное
    исключение тоже считается неопределённым результатом.
    """
    try:
        from aiogram.exceptions import (
            TelegramBadRequest,
            TelegramConflictError,
            TelegramEntityTooLarge,
            TelegramForbiddenError,
            TelegramNotFound,
            TelegramUnauthorizedError,
        )
    except Exception:  # pragma: no cover - aiogram is a hard dependency
        return False
    return isinstance(
        error,
        (
            TelegramBadRequest,
            TelegramForbiddenError,
            TelegramNotFound,
            TelegramConflictError,
            TelegramUnauthorizedError,
            TelegramEntityTooLarge,
        ),
    )


async def _notify(
    bot,
    chat_id,
    amount: int,
    balance: int,
    receipt: Receipt | None,
    *,
    status: str = 'receipt',
    retry_callback: str = 'menu_buy',
    connect_url: str | None = None,
):
    if not bot or not chat_id or not settings.is_notifications_enabled():
        return
    if receipt and status == 'receipt':
        from app.utils.referral_ui import (
            ICON_INVITE,
            ICON_INVITE_BUTTON_ID,
            invite_pitch,
            notification_button,
        )

        title, period = ('Подписка продлена', 'Добавлено') if receipt.renewed else ('Подписка активирована', 'Период')
        lines = [
            f'{PAYMENT_SCREEN_HEADER} <b>{title}</b>',
            '',
            f'{PAYMENT_BULLET} {period}: <b>{format_days_declension(receipt.days)}</b>',
        ]
        # Награда уже вошла в end_date: строка только называет её, дата второй
        # раз не пересчитывается.
        if receipt.bonus_days > 0:
            lines.append(f'{ICON_INVITE} Бонус за приглашение: <b>+{format_days_declension(receipt.bonus_days)}</b>')
        lines.extend(
            [
                f'{PAYMENT_SUB_BULLET} Действует до: {format_local_datetime(receipt.end_date, "%d.%m.%Y")}',
                f'{PAYMENT_SUB_BULLET} Списано: <b>{_money(receipt.charged)}</b>',
                f'{PAYMENT_SUB_BULLET} Баланс: {_money(balance)}',
            ]
        )
        # №14: активация с наградой заменяет отдельное №9 и приглашает друга.
        if receipt.bonus_days > 0 and not receipt.renewed:
            lines.extend(['', invite_pitch()])
        text = '\n'.join(lines)
        home = styled_button('nav:main_menu', 'Главное меню', callback_data='back_to_menu')
        if receipt.renewed:
            action = styled_button('nav:my_subscription', 'Моя подписка', callback_data='menu_subscription')
            markup = InlineKeyboardMarkup(inline_keyboard=[[action], [home]])
        else:
            action = styled_button(
                'subscription:connect', 'Подключиться',
                url=connect_url, callback_data=None if connect_url else 'subscription_connect',
            )
            rows = [[action]]
            if receipt.bonus_days > 0:
                rows.append(
                    [
                        notification_button(
                            'Пригласить друга',
                            'menu_referrals',
                            ICON_INVITE_BUTTON_ID,
                        )
                    ]
                )
            rows.append([home])
            markup = InlineKeyboardMarkup(inline_keyboard=rows)
    elif status == 'duplicate':
        text = style_notification_text(
            f'ℹ️ <b>Платёж получен</b>\n\n'
            f'{PAYMENT_BULLET} Зачислено: <b>+{_money(amount)}</b>\n'
            f'{PAYMENT_SUB_BULLET} Баланс: {_money(balance)}\n\n'
            'Этот заказ уже обрабатывается или оформлен. Второй раз подписка не покупается.'
        )
        action = styled_button('nav:my_subscription', 'Моя подписка', callback_data='menu_subscription')
        home = styled_button('nav:main_menu', 'Главное меню', callback_data='back_to_menu')
        markup = InlineKeyboardMarkup(inline_keyboard=[[action], [home]])
    elif status == 'uncertain':
        text = style_notification_text(
            f'⚠️ <b>Платёж получен</b>\n\n'
            f'{PAYMENT_BULLET} Зачислено: <b>+{_money(amount)}</b>\n'
            f'{PAYMENT_SUB_BULLET} Баланс: {_money(balance)}\n\n'
            'Проверьте статус подписки перед повторной покупкой.'
        )
        action = styled_button('nav:my_subscription', 'Моя подписка', callback_data='menu_subscription')
        home = styled_button('nav:main_menu', 'Главное меню', callback_data='back_to_menu')
        markup = InlineKeyboardMarkup(inline_keyboard=[[action], [home]])
    else:
        text = style_notification_text(
            f'⚠️ <b>Баланс пополнен</b>\n\n'
            f'{PAYMENT_BULLET} Зачислено: <b>+{_money(amount)}</b>\n'
            f'{PAYMENT_SUB_BULLET} Баланс: {_money(balance)}\n\n'
            'Не удалось автоматически оформить подписку. Средства остались на балансе.'
        )
        action = styled_button('subscription:buy', 'Повторить покупку', callback_data=retry_callback)
        home = styled_button('nav:main_menu', 'Главное меню', callback_data='back_to_menu')
        markup = InlineKeyboardMarkup(inline_keyboard=[[action], [home]])
    bonus_receipt = bool(receipt and receipt.bonus_days > 0)
    try:
        await bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode='HTML',
            reply_markup=markup,
        )
        return
    except Exception as error:
        # Never pretend the result screen was delivered: the provider already
        # skipped its own generic screen for this token-bound invoice.
        logger.exception('Не удалось отправить итоговое уведомление оплаты подписки', user_id=chat_id)
        if bonus_receipt and not _delivery_failed_definitely(error):
            # Таймаут/неизвестный результат: сообщение могло дойти. Второй
            # бонусный чек (пусть и plain) был бы дублем награды. Покупка уже
            # подтверждена, поэтому молча завершаем доставку.
            logger.warning(
                'Бонусный чек: результат доставки неизвестен, повтор не отправляем',
                user_id=chat_id,
            )
            return

    # A safe fallback that does not touch money: send the same result as plain
    # text without markup.  If even this fails, raise so the provider-level
    # fallback (``complete_topup_after_credit``) makes one last attempt.
    plain_text = html.unescape(re.sub(r'<[^<>]+>', '', text))
    try:
        await bot.send_message(chat_id=chat_id, text=plain_text)
    except Exception as error:
        logger.exception('Повторная доставка итогового уведомления не удалась', user_id=chat_id)
        if bonus_receipt and not _delivery_failed_definitely(error):
            logger.warning(
                'Бонусный чек: резервная доставка не определена, третий раз не отправляем',
                user_id=chat_id,
            )
            return
        raise CheckoutNotificationError('checkout result could not be delivered') from error


def _receipt_from(source: dict | None) -> Receipt | None:
    if not source or source.get('end_date') is None:
        return None
    try:
        return Receipt(
            renewed=bool(source['renewed']),
            days=int(source['days']),
            end_date=source['end_date'],
            charged=int(source['charged']),
            bonus_days=max(0, int(source.get('bonus_days') or 0)),
        )
    except (KeyError, TypeError, ValueError):
        return None


async def _delete_claim(client, key: str) -> None:
    try:
        await client.delete(key)
    except Exception:
        logger.warning('Не удалось снять отметку обработки заказа', claim_key=key)


async def _mark_claim(client, key: str, value: str) -> None:
    try:
        await client.setex(key, _claim_ttl(), value)
    except Exception:
        logger.exception('Не удалось обновить отметку обработки заказа', claim_key=key)


async def _read_claim(client, key: str) -> str | None:
    value = await client.get(key)
    if isinstance(value, bytes):
        return value.decode()
    return value


def _balance(user) -> int:
    try:
        return int(getattr(user, 'balance_kopeks', 0) or 0)
    except (TypeError, ValueError):
        return 0


async def _read_balance_safely(user_id: int, fallback: int) -> int:
    """Баланс скаляром в отдельной сессии — когда ORM-объект уже нельзя читать."""
    try:
        from app.database.database import AsyncSessionLocal

        async with AsyncSessionLocal() as fresh_db:
            value = (await fresh_db.execute(select(User.balance_kopeks).where(User.id == user_id))).scalar_one_or_none()
        return int(value) if value is not None else fallback
    except Exception as error:  # pragma: no cover - defensive logging
        logger.warning('Не удалось прочитать баланс после покупки', user_id=user_id, error=error)
        return fallback


async def _balance_after_process(db, user, user_id: int, fallback: int) -> int:
    """Баланс после покупки, не полагаясь на возможно expired ORM-объект.

    Обработчик корзины мог закончиться откатом панельной или реферальной
    сессии и экспайрить ``user``. ``db.refresh`` тогда бросает, а чтение
    атрибута — MissingGreenlet. Сначала пробуем refresh, при сбое читаем
    скаляр в отдельной сессии.
    """
    try:
        await db.refresh(user, ['balance_kopeks'])
        return _balance(user)
    except Exception as error:
        logger.warning(
            'Не удалось перечитать баланс после покупки; читаем отдельно',
            user_id=user_id,
            error=error,
        )
        try:
            await db.rollback()
        except Exception:
            pass
        return await _read_balance_safely(user_id, fallback)


def _retry_callback(cart: dict | None) -> str:
    """Retry the exact subscription checkout when the cart is still known."""
    if cart and (cart.get('subscription_id') or cart.get('cart_mode') in {'extend', 'daily'}):
        return 'return_to_saved_cart'
    return 'menu_buy'


async def finish_checkout(db, user, bot, amount: int, metadata: dict | None) -> bool:
    """Fulfil the cart bound to a paid invoice.

    True means the invoice was handled here (and no legacy cart auto-purchase
    may run). False means this deposit is not bound to a checkout and should
    stay a plain top-up.

    A token-bound payment always produces exactly one user message, even when
    the cart is stale/replaced, the claim is busy, or a replay arrives after a
    crash.  Only the first claim may debit the cart.
    """
    token = checkout_token(metadata)
    if not token:
        return False

    uid, chat_id = user.id, user.telegram_id
    balance = _balance(user)
    client = user_cart_service._get_redis_client()
    claim_key = _claim_key(uid, token)

    if client is None:
        logger.error('Redis недоступен: привязанный заказ не будет куплен повторно', user_id=uid)
        await _notify(bot, chat_id, amount, balance, None, status='uncertain')
        return True

    try:
        claim = await _read_claim(client, claim_key)
    except Exception:
        logger.exception('Не удалось проверить отметку обработки заказа', user_id=uid)
        await _notify(bot, chat_id, amount, balance, None, status='uncertain')
        return True

    if claim is not None:
        # Done: a second invoice for the same checkout was paid; the money is
        # credited, but the subscription was already bought/no longer allowed.
        # Processing/uncertain: a concurrent callback or a crash after commit;
        # never debit again.
        status = 'uncertain' if claim == CLAIM_UNCERTAIN else 'duplicate'
        await _notify(bot, chat_id, amount, balance, None, status=status)
        return True

    try:
        cart = await user_cart_service.get_user_cart(uid)
    except Exception:
        logger.exception('Не удалось прочитать корзину оплаченной подписки', user_id=uid)
        await _notify(bot, chat_id, amount, balance, None, status='uncertain')
        return True

    if (
        not cart
        or cart.get('checkout_id') != token
        or str(cart.get('user_id')) != str(uid)
        or cart.get('cart_mode') in {'add_devices', 'add_traffic'}
    ):
        # Stale/replaced cart or another user's token: only the deposit stands.
        logger.info('Оплата привязана к устаревшей корзине — только зачисление', user_id=uid)
        await _notify(bot, chat_id, amount, balance, None)
        return True

    try:
        claimed = await client.set(
            claim_key,
            CLAIM_PROCESSING,
            nx=True,
            ex=_claim_ttl(),
        )
    except Exception:
        logger.exception('Не удалось отметить заказ как обрабатываемый', user_id=uid)
        await _notify(bot, chat_id, amount, balance, None, status='uncertain')
        return True
    if not claimed:
        await _notify(bot, chat_id, amount, balance, None, status='duplicate')
        return True

    # Re-read after claiming: a new selection saved between the first read and
    # the claim must not be replaced by the older, already-not-current cart.
    try:
        cart_now = await user_cart_service.get_user_cart(uid)
    except Exception:
        logger.exception('Не удалось перечитать корзину после захвата заказа', user_id=uid)
        await _mark_claim(client, claim_key, CLAIM_UNCERTAIN)
        await _notify(bot, chat_id, amount, balance, None, status='uncertain')
        return True
    if not cart_now or cart_now.get('checkout_id') != token:
        await _delete_claim(client, claim_key)
        await _notify(bot, chat_id, amount, balance, None)
        return True
    cart = cart_now

    from app.services.subscription_auto_purchase_service import (
        _process_legacy_generic_cart,
        _process_single_cart,
    )

    sink: dict = {'debited': False}
    receipt = None
    success = False
    try:
        process = _process_single_cart if cart.get('cart_mode') else _process_legacy_generic_cart
        success = await process(db, user, cart, bot=bot, receipt=sink, notify_user=False)
        balance = await _balance_after_process(db, user, uid, balance)
        if success:
            receipt = _receipt_from(sink)
        if success and receipt is None:
            success = False
    except Exception:
        logger.exception('Ошибка завершения оплаченной подписки', user_id=uid)
        try:
            await db.rollback()
        except Exception:
            pass
        balance = await _balance_after_process(db, user, uid, balance)
        if sink.get('debited'):
            await _mark_claim(client, claim_key, CLAIM_UNCERTAIN)
            await _notify(bot, chat_id, amount, balance, None, status='uncertain')
        else:
            await _delete_claim(client, claim_key)
            await _notify(bot, chat_id, amount, balance, None, retry_callback=_retry_callback(cart))
        return True

    if success:
        await _mark_claim(client, claim_key, CLAIM_DONE)
        try:
            await user_cart_service.delete_cart_version(uid, token)
        except Exception:
            logger.exception('Не удалось удалить исполненную корзину заказа', user_id=uid)
        connect_url = None
        if settings.CONNECT_BUTTON_MODE == 'link' and not receipt.renewed and sink.get('subscription_id'):
            # Синхронизация панели пишет URL в другой сессии. Берём свежую ссылку именно оплаченной подписки.
            try:
                url = await db.scalar(
                    select(Subscription.subscription_url).where(
                        Subscription.id == sink['subscription_id'], Subscription.user_id == uid
                    )
                )
                connect_url = direct_connect_url(url)
            except Exception:
                logger.warning('Не удалось получить ссылку для чека', user_id=uid)
        await _notify(bot, chat_id, amount, balance, receipt, connect_url=connect_url)
        return True

    if sink.get('debited'):
        # Money left the balance but the subscription was not confirmed.
        await _mark_claim(client, claim_key, CLAIM_UNCERTAIN)
        await _notify(bot, chat_id, amount, balance, None, status='uncertain')
        return True

    # Nothing was charged: the credit is safe to retry with the same cart.
    await _delete_claim(client, claim_key)
    await _notify(bot, chat_id, amount, balance, None, retry_callback=_retry_callback(cart))
    return True


async def bound_checkout_was_replaced(user_id: int, bound_token: str | None) -> bool:
    """True when the live cart is already a different order than the binding.

    A confirmation quote may be bound to one provider checkout.  If another cart
    replaced it before the click, charging the old button would leave the newer
    order alive and a later provider payment could execute that one too.
    """
    if not bound_token:
        return False
    try:
        cart = await user_cart_service.get_user_cart(user_id)
    except Exception:
        logger.exception('Не удалось проверить актуальность привязанного заказа', user_id=user_id)
        return True
    current = (cart or {}).get('checkout_id')
    return bool(current and current != bound_token)


async def find_bound_checkout_token(
    user_id: int,
    *,
    subscription_id: int | None = None,
    match_without_subscription: bool = False,
    tariff_id: int | None = None,
    period_days: int | None = None,
    cart_modes: set[str] | frozenset[str] | tuple[str, ...] | None = None,
) -> str | None:
    """Token of a live cart matching the order being confirmed manually.

    Manual confirmation must not adopt "any current cart": only a cart that
    describes the same subscription/tariff/period can be the pending copy of
    this very order.  A newer checkout B for another subscription therefore
    survives an unrelated manual purchase A.
    """
    carts: list[dict] = []
    try:
        global_cart = await user_cart_service.get_user_cart(user_id)
        if isinstance(global_cart, dict):
            carts.append(global_cart)
        carts.extend(await user_cart_service.get_all_subscription_carts(user_id))
    except Exception:
        logger.exception('Не удалось найти привязанный заказ для ручного подтверждения', user_id=user_id)
        return None

    seen: set[str] = set()
    for cart in carts:
        if not isinstance(cart, dict):
            continue
        token = _valid_token(cart.get('checkout_id'))
        if not token or token in seen:
            continue
        seen.add(token)

        owner_id = cart.get('user_id')
        if owner_id is not None and str(owner_id) != str(user_id):
            continue
        if cart_modes is not None and cart.get('cart_mode') not in cart_modes:
            continue

        raw_sub_id = _safe_int(cart.get('subscription_id'))
        if match_without_subscription:
            if raw_sub_id is not None:
                continue
        elif subscription_id is not None and raw_sub_id != subscription_id:
            continue

        if tariff_id is not None and _safe_int(cart.get('tariff_id')) != tariff_id:
            continue
        if period_days is not None and _safe_int(cart.get('period_days')) != period_days:
            continue
        return token
    return None


async def begin_manual_checkout(user_id: int, token: str | None) -> tuple[str | None, bool]:
    """Claim the *specific* checkout a manual confirmation is about.

    ``token`` must come from the order the user is confirming (FSM), never from
    "whatever cart is currently live".  Passing ``None`` means an ordinary
    balance purchase: no Redis access, no claim.  Redis being unavailable for a
    token-bound order fails closed (``busy=True``) instead of allowing a debit
    that could race a provider payment.
    """
    token = _valid_token(token)
    if not token:
        return None, False
    client = user_cart_service._get_redis_client()
    if client is None:
        logger.error('Redis недоступен: не можем безопасно подтвердить заказ', user_id=user_id)
        return token, True
    key = _claim_key(user_id, token)
    try:
        claimed = await client.set(key, CLAIM_PROCESSING, nx=True, ex=_claim_ttl())
    except Exception:
        logger.exception('Не удалось захватить заказ перед ручной покупкой', user_id=user_id)
        return token, True
    if not claimed:
        return token, True
    return token, False


async def finish_manual_checkout(user_id: int, token: str | None) -> None:
    """Mark a manually confirmed checkout done and remove its exact cart version."""
    if not token:
        return
    client = user_cart_service._get_redis_client()
    if client is not None:
        await _mark_claim(client, _claim_key(user_id, token), CLAIM_DONE)
    try:
        await user_cart_service.delete_cart_version(user_id, token)
    except Exception:
        logger.exception('Не удалось удалить корзину после ручной покупки', user_id=user_id)


async def release_manual_checkout(user_id: int, token: str | None) -> None:
    """Release a manual claim after a failed (non-debited) purchase."""
    if not token:
        return
    client = user_cart_service._get_redis_client()
    if client is None:
        return
    key = _claim_key(user_id, token)
    try:
        current = await _read_claim(client, key)
        if current != CLAIM_DONE:
            await client.delete(key)
    except Exception:
        logger.warning('Не удалось освободить заказ после неудачной ручной покупки', user_id=user_id)


def _quote_key(user_id: int, quote_id: str) -> str:
    return _MANUAL_QUOTE_KEY.format(user_id=user_id, quote_id=quote_id)


def _valid_quote_id(value: object) -> str | None:
    return _valid_token(value)


async def save_manual_quote(
    user_id: int,
    action: str,
    *,
    tariff_id: int | None = None,
    period_days: int | None = None,
    subscription_id: int | None = None,
    match_without_subscription: bool = False,
    max_price_kopeks: int = 0,
    bound_checkout_token: str | None = None,
    extend_entry_callback: str | None = None,
) -> str | None:
    """Freeze the identity and maximum price of a manual confirmation.

    The returned id is the only thing the confirmation button carries.  The
    target, period and any bound provider checkout are therefore immutable: a
    later edit of FSM state or of the live cart cannot repoint the button.
    ``None`` means the quote could not be stored (Redis unavailable); callers
    must then not render a chargeable confirmation button.
    """
    if action not in MANUAL_ACTIONS:
        raise ValueError(f'unknown manual checkout action: {action}')
    client = user_cart_service._get_redis_client()
    if client is None:
        logger.error('Redis недоступен: не удалось сохранить подтверждение заказа', user_id=user_id)
        return None
    quote_id = secrets.token_hex(8)
    payload = {
        'user_id': int(user_id),
        'action': action,
        'tariff_id': _safe_int(tariff_id),
        'period_days': _safe_int(period_days),
        'subscription_id': _safe_int(subscription_id),
        'match_without_subscription': bool(match_without_subscription),
        'max_price_kopeks': max(0, int(max_price_kopeks or 0)),
        'bound_checkout_token': _valid_token(bound_checkout_token),
    }
    if extend_entry_callback is not None:
        payload['extend_entry_callback'] = extend_entry_callback
    try:
        await client.setex(_quote_key(user_id, quote_id), _MANUAL_QUOTE_TTL, json.dumps(payload))
    except Exception:
        logger.exception('Не удалось сохранить подтверждение заказа', user_id=user_id)
        return None
    return quote_id


async def load_manual_quote(user_id: int, quote_id: object) -> dict | None:
    """Return the immutable quote for this exact user, or ``None`` when stale."""
    valid_id = _valid_quote_id(quote_id)
    if not valid_id:
        return None
    client = user_cart_service._get_redis_client()
    if client is None:
        return None
    try:
        raw = await client.get(_quote_key(user_id, valid_id))
    except Exception:
        logger.exception('Не удалось прочитать подтверждение заказа', user_id=user_id)
        return None
    if not raw:
        return None
    try:
        quote = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(quote, dict):
        return None
    if _safe_int(quote.get('user_id')) != int(user_id):
        return None
    if quote.get('action') not in MANUAL_ACTIONS:
        return None
    return quote


async def delete_manual_quote(user_id: int, quote_id: object) -> None:
    """Drop a consumed quote so the same button can never charge twice."""
    valid_id = _valid_quote_id(quote_id)
    if not valid_id:
        return
    client = user_cart_service._get_redis_client()
    if client is None:
        return
    try:
        await client.delete(_quote_key(user_id, valid_id))
    except Exception:
        logger.warning('Не удалось удалить подтверждение заказа', user_id=user_id)
