from __future__ import annotations

from dataclasses import dataclass

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.crud.subscription import decrement_subscription_server_counts
from app.database.crud.transaction import create_transaction
from app.database.crud.user import add_user_balance, subtract_user_balance
from app.database.models import PaymentMethod, Subscription, TransactionType, User


logger = structlog.get_logger(__name__)


class TrialPaymentError(Exception):
    """Base exception for trial activation payment issues."""


@dataclass(slots=True)
class TrialPaymentInsufficientFunds(TrialPaymentError):
    required_amount: int
    balance_amount: int

    @property
    def missing_amount(self) -> int:
        return max(0, self.required_amount - self.balance_amount)


class TrialPaymentChargeFailed(TrialPaymentError):
    """Raised when balance charge could not be completed."""


@dataclass(slots=True)
class TrialActivationReversionResult:
    refunded: bool = True
    subscription_rolled_back: bool = True


def is_trial_available_for_user(user: User) -> bool:
    """Может ли пользователь активировать пробный период."""
    return bool(
        settings.TRIAL_DURATION_DAYS > 0
        and settings.TRIAL_DISABLED_FOR != 'all'
        and not settings.is_trial_disabled_for_user(getattr(user, 'auth_type', None))
        and not user.is_trial_already_used()
    )


def _applied_referral_trial_bonus(user: User) -> int:
    """Реферальный бонус, который реально добавляется к базовому триалу.

    Те же условия, что и в ``get_effective_trial_days``: программа включена,
    схема ``days_only``, пользователь пришёл по реферальной ссылке.
    """
    if not settings.is_referral_program_enabled() or not settings.is_referral_days_only_scheme():
        return 0
    if getattr(user, 'referred_by_id', None) is None:
        return 0
    return max(0, int(settings.REFERRAL_TRIAL_BONUS_DAYS))


def get_applied_trial_referral_bonus_days(user: User) -> int:
    """Сколько реферальных дней фактически применяется к триалу пользователя."""
    return _applied_referral_trial_bonus(user)


def get_effective_trial_days(user: User, base_days: int) -> int:
    """Базовая длительность триала плюс бонус приглашённому."""
    base = max(0, int(base_days or 0))
    if base <= 0:
        return 0
    return base + _applied_referral_trial_bonus(user)


def get_base_trial_duration_days(user: User, total_days: int) -> int:
    """Срок триала без реферального бонуса приглашённого.

    ``total_days`` — уже собранный полный срок (например, результат
    ``get_effective_trial_days``). Вычитается только фактически применимый
    бонус; результат не опускается ниже нуля.
    """
    total = max(0, int(total_days or 0))
    if total <= 0:
        return 0
    return max(0, total - _applied_referral_trial_bonus(user))


async def get_bot_trial_tariff(db: AsyncSession):
    if not settings.is_tariffs_mode():
        return None
    from app.database.crud.tariff import get_tariff_by_id, get_trial_tariff

    tariff = await get_trial_tariff(db)
    if tariff is None and (tariff_id := settings.get_trial_tariff_id()) > 0:
        tariff = await get_tariff_by_id(db, tariff_id)
    return tariff


async def get_trial_base_days_from_db(
    db: AsyncSession,
    trial_tariff: object | None = None,
) -> int:
    """Базовый срок триала из тарифа или настроек, без реферальной надбавки."""
    base_days = settings.TRIAL_DURATION_DAYS
    if settings.is_tariffs_mode():
        if trial_tariff is None:
            trial_tariff = await get_bot_trial_tariff(db)
        if trial_tariff is not None:
            base_days = getattr(trial_tariff, 'trial_duration_days', None) or base_days
    return base_days


async def get_effective_trial_days_from_db(
    db: AsyncSession,
    user: User,
    trial_tariff: object | None = None,
) -> int:
    """Эффективный срок триала с базой из триального тарифа, если он задан.

    Единый резолвер для точек, где тарифный ``trial_duration_days`` иначе
    терялся бы: предпросмотр мини-аппа и диплинк-триал должны показывать и
    выдавать тот же срок, что и остальные входы.
    """
    base_days = await get_trial_base_days_from_db(db, trial_tariff)
    return get_effective_trial_days(user, base_days)


async def resolve_bot_trial_days(db: AsyncSession, user: User, base_days: int) -> int:
    """Полный срок бесплатного Telegram-триала: кампания важнее реферального бонуса."""
    base = max(0, int(base_days or 0))
    if base <= 0:
        return 0
    from app.services.campaign_service import get_registered_campaign_trial_days

    campaign_days = await get_registered_campaign_trial_days(db, getattr(user, 'id', None))
    if campaign_days is not None:
        return campaign_days
    return get_effective_trial_days(user, base)


def get_trial_activation_charge_amount() -> int:
    """Returns the configured activation charge in kopeks if payment is enabled."""

    if not settings.is_trial_paid_activation_enabled():
        return 0

    try:
        price_kopeks = int(settings.get_trial_activation_price() or 0)
    except (TypeError, ValueError):  # pragma: no cover - defensive
        price_kopeks = 0

    return max(0, price_kopeks)


def preview_trial_activation_charge(user: User) -> int:
    """Validates that the user can afford the trial activation charge."""

    price_kopeks = get_trial_activation_charge_amount()
    if price_kopeks <= 0:
        return 0

    balance = int(getattr(user, 'balance_kopeks', 0) or 0)
    if balance < price_kopeks:
        raise TrialPaymentInsufficientFunds(price_kopeks, balance)

    return price_kopeks


async def charge_trial_activation_if_required(
    db: AsyncSession,
    user: User,
    *,
    description: str | None = None,
) -> int:
    """Charges the user's balance if paid trial activation is enabled.

    Returns the charged amount in kopeks. If payment is not required or the
    configured price is zero, the function returns ``0``.
    """

    price_kopeks = preview_trial_activation_charge(user)
    if price_kopeks <= 0:
        return 0

    charge_description = description or 'Активация пробного периода'

    success = await subtract_user_balance(
        db,
        user,
        price_kopeks,
        charge_description,
        mark_as_paid_subscription=True,
    )
    if not success:
        raise TrialPaymentChargeFailed

    # Создаём транзакцию для учёта списания за триал
    await create_transaction(
        db,
        user_id=user.id,
        type=TransactionType.SUBSCRIPTION_PAYMENT,
        amount_kopeks=price_kopeks,
        description=charge_description,
        payment_method=PaymentMethod.BALANCE,
    )

    return int(price_kopeks)


async def refund_trial_activation_charge(
    db: AsyncSession,
    user: User,
    amount_kopeks: int,
    *,
    description: str | None = None,
) -> bool:
    """Refunds a previously charged trial activation amount back to the user."""

    if amount_kopeks <= 0:
        return True

    refund_description = description or 'Возврат оплаты за активацию пробного периода'

    success = await add_user_balance(
        db,
        user,
        amount_kopeks,
        refund_description,
        transaction_type=TransactionType.REFUND,
    )

    if not success:
        logger.error(
            'Failed to refund kopeks for user during trial activation rollback',
            amount_kopeks=amount_kopeks,
            getattr=getattr(user, 'id', '<unknown>'),
        )

    return success


async def rollback_trial_subscription_activation(
    db: AsyncSession,
    subscription: Subscription | None,
) -> bool:
    """Attempts to undo a previously created trial subscription.

    Returns ``True`` when the rollback succeeds or when ``subscription`` is
    falsy. In case of a database failure the function returns ``False`` after
    logging the error so callers can decide how to proceed.
    """

    if not subscription:
        return True

    try:
        await decrement_subscription_server_counts(db, subscription)
    except Exception as error:  # pragma: no cover - defensive logging
        logger.error(
            'Failed to decrement server counters during trial rollback', user_id=subscription.user_id, error=error
        )

    try:
        await db.delete(subscription)
        await db.commit()
    except Exception as error:  # pragma: no cover - defensive logging
        logger.error(
            'Failed to remove trial subscription after charge failure',
            getattr=getattr(subscription, 'id', '<unknown>'),
            error=error,
        )
        await db.rollback()
        return False

    return True


async def revert_trial_activation(
    db: AsyncSession,
    user: User,
    subscription: Subscription | None,
    charged_amount: int,
    *,
    refund_description: str | None = None,
) -> TrialActivationReversionResult:
    """Rolls back a trial subscription and refunds any charged amount."""

    rollback_success = await rollback_trial_subscription_activation(db, subscription)
    refund_success = await refund_trial_activation_charge(
        db,
        user,
        charged_amount,
        description=refund_description,
    )

    try:
        await db.refresh(user)
    except Exception as error:  # pragma: no cover - defensive logging
        logger.warning(
            'Failed to refresh user after reverting trial activation',
            getattr=getattr(user, 'id', '<unknown>'),
            error=error,
        )

    return TrialActivationReversionResult(
        refunded=refund_success,
        subscription_rolled_back=rollback_success,
    )
