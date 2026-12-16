import contextlib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings
from app.database.models import (
    Base,
    ReferralEarning,
    Subscription,
    SubscriptionStatus,
    Tariff,
    TransactionType,
    User,
)
from app.services import subscription_auto_purchase_service as auto
from app.services.referral_reward_service import (
    REASON_FIRST_PURCHASE,
    REASON_FIRST_PURCHASE_REFEREE,
)
from app.services.subscription_auto_purchase_service import (
    AutoExtendContext,
    _auto_extend_subscription,
    _auto_purchase_daily_tariff,
    auto_purchase_saved_cart_after_topup,
)
from app.services.subscription_purchase_service import (
    PurchaseDevicesConfig,
    PurchaseOptionsContext,
    PurchasePeriodConfig,
    PurchasePricingResult,
    PurchaseSelection,
    PurchaseServersConfig,
    PurchaseTrafficConfig,
)
from tests.fixtures.sqlite_memory import ensure_real_aiosqlite


@pytest.fixture(autouse=True)
def _locked_subscription_alias(monkeypatch):
    """These unit tests mock the plain getter; the locked getter must follow it.

    The real locked getter issues its own SELECT ... FOR UPDATE.  Here the DB is
    an AsyncMock, so alias it to whatever ``get_subscription_by_id_for_user`` the
    test installed; the lock query itself is covered by the SQLite scenario test.
    """
    import app.database.crud.subscription as subscription_crud

    async def _locked(db, subscription_id, user_id):
        return await subscription_crud.get_subscription_by_id_for_user(db, subscription_id, user_id)

    monkeypatch.setattr(subscription_crud, 'get_subscription_by_id_for_user_locked', _locked)


@pytest.fixture(autouse=True)
def _fake_panel_session(monkeypatch):
    """Панель после покупки обновляется в отдельной сессии; в unit-тестах — мок.

    Реальные БД-тесты ниже переопределяют ``AsyncSessionLocal`` своим maker'ом,
    и их патч применяется позже этого фикстурного.
    """

    @contextlib.asynccontextmanager
    async def fake_session():
        panel_db = AsyncMock()
        panel_db.get = AsyncMock(return_value=MagicMock())
        yield panel_db

    monkeypatch.setattr('app.database.database.AsyncSessionLocal', fake_session)


@pytest.fixture(autouse=True)
def _grant_cart_topup_intent(monkeypatch):
    """Эти тесты моделируют «пользователь пополнил баланс ради сохранённой корзины»,
    поэтому метку свежего намерения (cart_topup_intent) считаем выставленной.

    Тихая авто-покупка после пополнения теперь срабатывает только при наличии этой
    метки; тест, проверяющий ПРОПУСК без намерения, переопределяет фикстуру явно.
    """
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.has_topup_intent',
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.clear_topup_intent',
        AsyncMock(),
    )
    # Race guard (cart_sub_id path) also probes recent transactions when
    # updated_at is fresh; empty list means no SUBSCRIPTION_PAYMENT confirmation,
    # so traffic-only updated_at bumps do not block the tests.
    monkeypatch.setattr(
        'app.database.crud.transaction.get_user_transactions',
        AsyncMock(return_value=[]),
    )


class DummyTexts:
    def t(self, key: str, default: str):
        return default

    def format_price(self, value: int) -> str:
        return f'{value / 100:.0f} ₽'


async def test_auto_purchase_saved_cart_after_topup_success(monkeypatch):
    monkeypatch.setattr(settings, 'AUTO_PURCHASE_AFTER_TOPUP_ENABLED', True)

    user = MagicMock(spec=User)
    user.id = 42
    user.telegram_id = 4242
    user.balance_kopeks = 200_000
    user.language = 'ru'
    user.subscription = None
    user.get_primary_promo_group = MagicMock(return_value=None)

    cart_data = {
        'period_days': 30,
        'countries': ['ru'],
        'traffic_gb': 0,
        'devices': 1,
    }

    traffic_config = PurchaseTrafficConfig(
        selectable=False,
        mode='fixed',
        options=[],
        default_value=0,
        current_value=0,
    )
    servers_config = PurchaseServersConfig(
        options=[],
        min_selectable=0,
        max_selectable=0,
        default_selection=['ru'],
    )
    devices_config = PurchaseDevicesConfig(
        minimum=1,
        maximum=5,
        default=1,
        current=1,
        price_per_device=0,
        discounted_price_per_device=0,
        price_label='0 ₽',
    )

    period_config = PurchasePeriodConfig(
        id='days:30',
        days=30,
        months=1,
        label='30 дней',
        base_price=100_000,
        base_price_label='1000 ₽',
        base_price_original=100_000,
        base_price_original_label=None,
        discount_percent=0,
        per_month_price=100_000,
        per_month_price_label='1000 ₽',
        traffic=traffic_config,
        servers=servers_config,
        devices=devices_config,
    )

    context = PurchaseOptionsContext(
        user=user,
        subscription=None,
        currency='RUB',
        balance_kopeks=user.balance_kopeks,
        periods=[period_config],
        default_period=period_config,
        period_map={'days:30': period_config},
        server_uuid_to_id={'ru': 1},
        payload={},
    )

    base_pricing = PurchasePricingResult(
        selection=PurchaseSelection(
            period=period_config,
            traffic_value=0,
            servers=['ru'],
            devices=1,
        ),
        server_ids=[1],
        server_prices_for_period=[100_000],
        base_original_total=100_000,
        discounted_total=100_000,
        promo_discount_value=0,
        promo_discount_percent=0,
        final_total=100_000,
        months=1,
        details={'servers_individual_prices': [100_000]},
    )

    class DummyMiniAppService:
        async def build_options(self, db, user):
            return context

        async def calculate_pricing(self, db, ctx, selection):
            return PurchasePricingResult(
                selection=selection,
                server_ids=base_pricing.server_ids,
                server_prices_for_period=base_pricing.server_prices_for_period,
                base_original_total=base_pricing.base_original_total,
                discounted_total=base_pricing.discounted_total,
                promo_discount_value=base_pricing.promo_discount_value,
                promo_discount_percent=base_pricing.promo_discount_percent,
                final_total=base_pricing.final_total,
                months=base_pricing.months,
                details=base_pricing.details,
            )

        async def submit_purchase(
            self,
            db,
            prepared_context,
            pricing,
            *,
            bot=None,
            notify_referee=True,
            allow_stale_result=False,
        ):
            return {
                'subscription': MagicMock(),
                'transaction': MagicMock(),
                'was_trial_conversion': False,
                'message': '🎉 Subscription purchased',
            }

    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.MiniAppSubscriptionPurchaseService',
        DummyMiniAppService,
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.get_user_cart',
        AsyncMock(return_value=cart_data),
    )
    delete_cart_mock = AsyncMock()
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.delete_user_cart',
        delete_cart_mock,
    )
    clear_draft_mock = AsyncMock()
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.clear_subscription_checkout_draft',
        clear_draft_mock,
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.get_texts',
        lambda lang: DummyTexts(),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.format_period_description',
        lambda days, lang: f'{days} дней',
    )

    admin_service_mock = MagicMock()
    admin_service_mock.send_subscription_purchase_notification = AsyncMock()
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.AdminNotificationService',
        lambda bot: admin_service_mock,
    )
    # Лочим пользователя для расчёта цены (новый сид вместо устаревшего get_user_by_id)
    monkeypatch.setattr(
        'app.database.crud.user.lock_user_for_pricing',
        AsyncMock(return_value=user),
    )
    # Избегаем обращения к фейковому Redis при сканировании per-subscription корзин
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.get_all_subscription_carts',
        AsyncMock(return_value=[]),
    )

    bot = AsyncMock()
    db_session = AsyncMock(spec=AsyncSession)

    result = await auto_purchase_saved_cart_after_topup(db_session, user, bot=bot)

    assert result is True
    delete_cart_mock.assert_awaited_once_with(user.id)
    clear_draft_mock.assert_awaited_once_with(user.id)
    bot.send_message.assert_awaited()
    admin_service_mock.send_subscription_purchase_notification.assert_awaited()


async def test_auto_purchase_saved_cart_after_topup_extension(monkeypatch):
    monkeypatch.setattr(settings, 'AUTO_PURCHASE_AFTER_TOPUP_ENABLED', True)
    # Классический режим: продление подписки без тарифа не блокируется tariffs-гардом
    monkeypatch.setattr(settings, 'SALES_MODE', 'classic')

    subscription = MagicMock()
    subscription.id = 99
    subscription.is_trial = False
    subscription.status = 'active'
    subscription.end_date = datetime.now(UTC)
    subscription.updated_at = None  # обходим 60-секундный race-guard
    subscription.tariff_id = None
    subscription.device_limit = 1
    subscription.traffic_limit_gb = 100
    subscription.connected_squads = ['squad-a']

    user = MagicMock(spec=User)
    user.id = 7
    user.telegram_id = 7007
    user.balance_kopeks = 200_000
    user.language = 'ru'
    user.subscription = subscription
    user.get_primary_promo_group = MagicMock(return_value=None)
    user.promo_offer_discount_percent = 25
    user.promo_offer_discount_source = 'offer-7'
    user.promo_offer_discount_expires_at = None

    cart_data = {
        'cart_mode': 'extend',
        'subscription_id': subscription.id,
        'period_days': 30,
        'total_price': 31_000,
        'description': 'Продление подписки на 30 дней',
        'device_limit': 2,
        'traffic_limit_gb': 500,
        'squad_uuid': 'squad-b',
        'consume_promo_offer': True,
    }

    subtract_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.subtract_user_balance',
        subtract_mock,
    )

    async def extend_stub(db, current_subscription, days, **kwargs):
        current_subscription.end_date = current_subscription.end_date + timedelta(days=days)
        return current_subscription

    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.extend_subscription',
        extend_stub,
    )

    create_transaction_mock = AsyncMock(return_value=MagicMock())
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.create_transaction',
        create_transaction_mock,
    )

    service_mock = MagicMock()
    service_mock.update_remnawave_user = AsyncMock()
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.SubscriptionService',
        lambda: service_mock,
    )

    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.get_user_cart',
        AsyncMock(return_value=cart_data),
    )
    # Корзина продления привязана к подписке -> удаляется per-subscription ключ
    delete_cart_mock = AsyncMock()
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.delete_subscription_cart',
        delete_cart_mock,
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.delete_global_cart_only',
        AsyncMock(),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.delete_user_cart',
        AsyncMock(),
    )
    clear_draft_mock = AsyncMock()
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.clear_subscription_checkout_draft',
        clear_draft_mock,
    )

    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.get_texts',
        lambda lang: DummyTexts(),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.format_period_description',
        lambda days, lang: f'{days} дней',
    )
    # Продление форматирует новую дату окончания
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.format_local_datetime',
        lambda dt, fmt: dt.strftime(fmt) if dt else '',
    )

    admin_service_mock = MagicMock()
    admin_service_mock.send_subscription_extension_notification = AsyncMock()
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.AdminNotificationService',
        lambda bot: admin_service_mock,
    )

    # Продление теперь уведомляет админов через with_admin_notification_service
    # (отдельный модуль). Подменяем его, чтобы обработчик отработал на нашем мок-сервисе.
    async def fake_with_admin(handler):
        await handler(admin_service_mock)

    monkeypatch.setattr(
        'app.services.subscription_renewal_service.with_admin_notification_service',
        fake_with_admin,
    )

    # Мок для get_subscription_by_user_id
    monkeypatch.setattr(
        'app.database.crud.subscription.get_subscription_by_user_id',
        AsyncMock(return_value=subscription),
    )
    # Подписка ищется по id для гардов DISABLED/race и для контекста продления
    monkeypatch.setattr(
        'app.database.crud.subscription.get_subscription_by_id_for_user',
        AsyncMock(return_value=subscription),
    )
    # Лочим пользователя перед свежим расчётом цены
    monkeypatch.setattr(
        'app.database.crud.user.lock_user_for_pricing',
        AsyncMock(return_value=user),
    )
    # Свежий расчёт продления через PricingEngine (вместо устаревшей цены из корзины)
    fresh_pricing = MagicMock()
    fresh_pricing.final_total = 31_000
    fresh_pricing.original_total = 31_000
    monkeypatch.setattr(
        'app.services.pricing_engine.pricing_engine.calculate_renewal_price',
        AsyncMock(return_value=fresh_pricing),
    )
    # Активный промо-оффер -> consume_promo_offer=True исходит из состояния промо.
    # Патчим в исходном модуле, т.к. внутри _prepare_auto_extend_context импорт ленивый.
    monkeypatch.setattr(
        'app.utils.promo_offer.get_user_active_promo_discount_percent',
        lambda _user: 25,
    )
    # Избегаем фейкового Redis при сканировании per-subscription корзин
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.get_all_subscription_carts',
        AsyncMock(return_value=[]),
    )

    bot = AsyncMock()
    db_session = AsyncMock(spec=AsyncSession)

    result = await auto_purchase_saved_cart_after_topup(db_session, user, bot=bot)

    assert result is True
    subtract_mock.assert_awaited_once_with(
        db_session,
        user,
        31_000,
        cart_data['description'],
        consume_promo_offer=True,
        mark_as_paid_subscription=True,
    )
    assert subscription.device_limit == 2
    assert subscription.traffic_limit_gb == 500
    assert 'squad-b' in subscription.connected_squads
    delete_cart_mock.assert_awaited_once_with(user.id, subscription.id)
    clear_draft_mock.assert_awaited_once_with(user.id)
    admin_service_mock.send_subscription_extension_notification.assert_awaited()
    bot.send_message.assert_awaited()
    service_mock.update_remnawave_user.assert_awaited()
    create_transaction_mock.assert_awaited()


def _prepare_extend_race_guard_scenario(monkeypatch, *, recent_transactions: list):
    """Общий сетап продления с свежим updated_at для тестов race-guard."""
    monkeypatch.setattr(settings, 'AUTO_PURCHASE_AFTER_TOPUP_ENABLED', True)
    monkeypatch.setattr(settings, 'SALES_MODE', 'classic')

    subscription = MagicMock()
    subscription.id = 82
    subscription.is_trial = False
    subscription.status = 'active'
    subscription.end_date = datetime.now(UTC) + timedelta(days=5)
    subscription.updated_at = datetime.now(UTC) - timedelta(seconds=10)  # свежий updated_at
    subscription.tariff_id = None
    subscription.device_limit = 1
    subscription.traffic_limit_gb = 100
    subscription.connected_squads = ['squad-a']

    user = MagicMock(spec=User)
    user.id = 820
    user.telegram_id = 820820
    user.balance_kopeks = 200_000
    user.language = 'ru'
    user.subscription = subscription
    user.get_primary_promo_group = MagicMock(return_value=None)
    user.promo_offer_discount_percent = 0
    user.promo_offer_discount_source = None
    user.promo_offer_discount_expires_at = None

    cart_data = {
        'cart_mode': 'extend',
        'subscription_id': subscription.id,
        'period_days': 90,
        'total_price': 50_000,
        'description': 'Продление подписки на 90 дней',
    }

    # Переопределяем autouse-фикстуру: нужны конкретные транзакции, не []
    monkeypatch.setattr(
        'app.database.crud.transaction.get_user_transactions',
        AsyncMock(return_value=recent_transactions),
    )

    subtract_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.subtract_user_balance',
        subtract_mock,
    )

    async def extend_stub(db, current_subscription, days, **kwargs):
        current_subscription.end_date = current_subscription.end_date + timedelta(days=days)
        return current_subscription

    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.extend_subscription',
        extend_stub,
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.create_transaction',
        AsyncMock(return_value=MagicMock()),
    )

    service_mock = MagicMock()
    service_mock.update_remnawave_user = AsyncMock()
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.SubscriptionService',
        lambda: service_mock,
    )

    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.get_user_cart',
        AsyncMock(return_value=cart_data),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.delete_subscription_cart',
        AsyncMock(),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.delete_global_cart_only',
        AsyncMock(),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.delete_user_cart',
        AsyncMock(),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.clear_subscription_checkout_draft',
        AsyncMock(),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.get_texts',
        lambda lang: DummyTexts(),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.format_period_description',
        lambda days, lang: f'{days} дней',
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.format_local_datetime',
        lambda dt, fmt: dt.strftime(fmt) if dt else '',
    )

    admin_service_mock = MagicMock()
    admin_service_mock.send_subscription_extension_notification = AsyncMock()
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.AdminNotificationService',
        lambda bot: admin_service_mock,
    )

    async def fake_with_admin(handler):
        await handler(admin_service_mock)

    monkeypatch.setattr(
        'app.services.subscription_renewal_service.with_admin_notification_service',
        fake_with_admin,
    )
    monkeypatch.setattr(
        'app.database.crud.subscription.get_subscription_by_user_id',
        AsyncMock(return_value=subscription),
    )
    monkeypatch.setattr(
        'app.database.crud.subscription.get_subscription_by_id_for_user',
        AsyncMock(return_value=subscription),
    )
    monkeypatch.setattr(
        'app.database.crud.user.lock_user_for_pricing',
        AsyncMock(return_value=user),
    )

    fresh_pricing = MagicMock()
    fresh_pricing.final_total = 50_000
    fresh_pricing.original_total = 50_000
    monkeypatch.setattr(
        'app.services.pricing_engine.pricing_engine.calculate_renewal_price',
        AsyncMock(return_value=fresh_pricing),
    )
    monkeypatch.setattr(
        'app.utils.promo_offer.get_user_active_promo_discount_percent',
        lambda _user: 0,
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.get_all_subscription_carts',
        AsyncMock(return_value=[]),
    )

    return user, subscription, subtract_mock


async def test_race_guard_fresh_updated_at_without_subscription_payment_allows_purchase(monkeypatch):
    """Свежий updated_at без SUBSCRIPTION_PAYMENT (только deposit) не блокирует автопокупку."""
    deposit = MagicMock()
    deposit.type = TransactionType.DEPOSIT.value
    deposit.created_at = datetime.now(UTC) - timedelta(seconds=5)

    user, _subscription, subtract_mock = _prepare_extend_race_guard_scenario(
        monkeypatch,
        recent_transactions=[deposit],
    )

    result = await auto_purchase_saved_cart_after_topup(
        AsyncMock(spec=AsyncSession),
        user,
        bot=AsyncMock(),
    )

    assert result is True
    subtract_mock.assert_awaited()


async def test_race_guard_fresh_updated_at_with_subscription_payment_skips_purchase(monkeypatch):
    """Свежий updated_at + свежий SUBSCRIPTION_PAYMENT → пропуск автопокупки (защита от двойного списания)."""
    deposit = MagicMock()
    deposit.type = TransactionType.DEPOSIT.value
    deposit.created_at = datetime.now(UTC) - timedelta(seconds=2)

    payment = MagicMock()
    payment.type = TransactionType.SUBSCRIPTION_PAYMENT.value
    payment.created_at = datetime.now(UTC) - timedelta(seconds=15)

    user, _subscription, subtract_mock = _prepare_extend_race_guard_scenario(
        monkeypatch,
        recent_transactions=[deposit, payment],
    )

    result = await auto_purchase_saved_cart_after_topup(
        AsyncMock(spec=AsyncSession),
        user,
        bot=AsyncMock(),
    )

    assert result is False
    subtract_mock.assert_not_awaited()


async def test_auto_purchase_trial_preserved_on_insufficient_balance(monkeypatch):
    """Тест: триал сохраняется, если не хватает денег для автопокупки"""
    monkeypatch.setattr(settings, 'AUTO_PURCHASE_AFTER_TOPUP_ENABLED', True)
    # Классический режим: триал без тарифа не блокируется tariffs-гардом
    monkeypatch.setattr(settings, 'SALES_MODE', 'classic')

    subscription = MagicMock()
    subscription.id = 123
    subscription.is_trial = True  # Триальная подписка!
    subscription.status = 'active'
    subscription.end_date = datetime.now(UTC) + timedelta(days=2)  # Осталось 2 дня
    subscription.updated_at = None  # обходим 60-секундный race-guard
    subscription.tariff_id = None
    subscription.device_limit = 1
    subscription.traffic_limit_gb = 10
    subscription.connected_squads = []

    user = MagicMock(spec=User)
    user.id = 99
    user.telegram_id = 9999
    # ИСПРАВЛЕНО: Баланс достаточный для первой проверки (строка 243),
    # но subtract_user_balance вернёт False (симуляция неудачи списания)
    user.balance_kopeks = 60_000
    user.language = 'ru'
    user.subscription = subscription
    user.get_primary_promo_group = MagicMock(return_value=None)
    user.promo_offer_discount_percent = 0
    user.promo_offer_discount_source = None
    user.promo_offer_discount_expires_at = None

    cart_data = {
        'cart_mode': 'extend',
        'subscription_id': subscription.id,
        'period_days': 30,
        'total_price': 50_000,
        'description': 'Продление на 30 дней',
        'device_limit': 1,
        'traffic_limit_gb': 100,
        'squad_uuid': None,
        'consume_promo_offer': False,
    }

    # Mock: недостаточно денег, списание не удалось
    subtract_mock = AsyncMock(return_value=False)
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.subtract_user_balance',
        subtract_mock,
    )

    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.get_user_cart',
        AsyncMock(return_value=cart_data),
    )

    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.get_texts',
        lambda lang: DummyTexts(),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.format_period_description',
        lambda days, lang: f'{days} дней',
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.format_local_datetime',
        lambda dt, fmt: dt.strftime(fmt) if dt else '',
    )

    admin_service_mock = MagicMock()
    admin_service_mock.send_subscription_extension_notification = AsyncMock()
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.AdminNotificationService',
        lambda bot: admin_service_mock,
    )

    # Мок для get_subscription_by_user_id
    monkeypatch.setattr(
        'app.database.crud.subscription.get_subscription_by_user_id',
        AsyncMock(return_value=subscription),
    )
    # Подписка ищется по id для гардов DISABLED/race и для контекста продления
    monkeypatch.setattr(
        'app.database.crud.subscription.get_subscription_by_id_for_user',
        AsyncMock(return_value=subscription),
    )
    # Лочим пользователя перед свежим расчётом цены
    monkeypatch.setattr(
        'app.database.crud.user.lock_user_for_pricing',
        AsyncMock(return_value=user),
    )
    # Свежая цена 50_000 <= баланс 60_000: проверка средств проходит,
    # а точкой отказа становится subtract_user_balance (мок возвращает False)
    fresh_pricing = MagicMock()
    fresh_pricing.final_total = 50_000
    fresh_pricing.original_total = 50_000
    monkeypatch.setattr(
        'app.services.pricing_engine.pricing_engine.calculate_renewal_price',
        AsyncMock(return_value=fresh_pricing),
    )
    # Избегаем фейкового Redis при сканировании per-subscription корзин
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.get_all_subscription_carts',
        AsyncMock(return_value=[]),
    )

    db_session = AsyncMock(spec=AsyncSession)
    bot = AsyncMock()

    result = await auto_purchase_saved_cart_after_topup(db_session, user, bot=bot)

    # Проверки
    assert result is False  # Автопокупка не удалась
    assert subscription.is_trial is True  # ТРИАЛ СОХРАНЁН!
    subtract_mock.assert_awaited_once()


async def test_auto_purchase_trial_converted_after_successful_extension(monkeypatch):
    """Тест: триал конвертируется в платную подписку ТОЛЬКО после успешного продления"""
    monkeypatch.setattr(settings, 'AUTO_PURCHASE_AFTER_TOPUP_ENABLED', True)
    # Классический режим: триал без тарифа не блокируется tariffs-гардом
    monkeypatch.setattr(settings, 'SALES_MODE', 'classic')

    subscription = MagicMock()
    subscription.id = 456
    subscription.is_trial = True  # Триальная подписка!
    subscription.status = 'active'
    subscription.end_date = datetime.now(UTC) + timedelta(days=1)
    subscription.updated_at = None  # обходим 60-секундный race-guard
    subscription.tariff_id = None
    subscription.device_limit = 1
    subscription.traffic_limit_gb = 10
    subscription.connected_squads = []

    user = MagicMock(spec=User)
    user.id = 88
    user.telegram_id = 8888
    user.balance_kopeks = 200_000  # Достаточно денег
    user.language = 'ru'
    user.subscription = subscription
    user.get_primary_promo_group = MagicMock(return_value=None)
    user.promo_offer_discount_percent = 0
    user.promo_offer_discount_source = None
    user.promo_offer_discount_expires_at = None

    cart_data = {
        'cart_mode': 'extend',
        'subscription_id': subscription.id,
        'period_days': 30,
        'total_price': 100_000,
        'description': 'Продление на 30 дней',
        'device_limit': 2,
        'traffic_limit_gb': 500,
        'squad_uuid': None,
        'consume_promo_offer': False,
    }

    # Mock: деньги списались успешно
    subtract_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.subtract_user_balance',
        subtract_mock,
    )

    # Mock: продление успешно
    async def extend_stub(db, current_subscription, days, **kwargs):
        current_subscription.end_date = current_subscription.end_date + timedelta(days=days)
        # Реальный extend_subscription конвертирует триал при convert_trial=True.
        if kwargs.get('convert_trial') is True:
            current_subscription.is_trial = False
        return current_subscription

    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.extend_subscription',
        extend_stub,
    )

    create_transaction_mock = AsyncMock(return_value=MagicMock())
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.create_transaction',
        create_transaction_mock,
    )

    service_mock = MagicMock()
    service_mock.update_remnawave_user = AsyncMock()
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.SubscriptionService',
        lambda: service_mock,
    )

    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.get_user_cart',
        AsyncMock(return_value=cart_data),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.delete_user_cart',
        AsyncMock(),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.clear_subscription_checkout_draft',
        AsyncMock(),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.get_texts',
        lambda lang: DummyTexts(),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.format_period_description',
        lambda days, lang: f'{days} дней',
    )
    # ИСПРАВЛЕНО: Добавлен мок для format_local_datetime
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.format_local_datetime',
        lambda dt, fmt: dt.strftime(fmt) if dt else '',
    )

    admin_service_mock = MagicMock()
    admin_service_mock.send_subscription_extension_notification = AsyncMock()
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.AdminNotificationService',
        lambda bot: admin_service_mock,
    )

    # Мок для get_subscription_by_user_id
    monkeypatch.setattr(
        'app.database.crud.subscription.get_subscription_by_user_id',
        AsyncMock(return_value=subscription),
    )
    # Подписка ищется по id для гардов DISABLED/race и для контекста продления
    monkeypatch.setattr(
        'app.database.crud.subscription.get_subscription_by_id_for_user',
        AsyncMock(return_value=subscription),
    )
    # Лочим пользователя перед свежим расчётом цены
    monkeypatch.setattr(
        'app.database.crud.user.lock_user_for_pricing',
        AsyncMock(return_value=user),
    )
    # Свежий расчёт цены: 100_000 <= баланс 200_000 и > 0
    fresh_pricing = MagicMock()
    fresh_pricing.final_total = 100_000
    fresh_pricing.original_total = 100_000
    monkeypatch.setattr(
        'app.services.pricing_engine.pricing_engine.calculate_renewal_price',
        AsyncMock(return_value=fresh_pricing),
    )
    # Избегаем фейкового Redis при сканировании per-subscription корзин
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.get_all_subscription_carts',
        AsyncMock(return_value=[]),
    )

    db_session = AsyncMock(spec=AsyncSession)
    db_session.commit = AsyncMock()  # Важно! Отслеживаем commit
    db_session.refresh = AsyncMock()  # ИСПРАВЛЕНО: Добавлен мок для refresh
    bot = AsyncMock()

    result = await auto_purchase_saved_cart_after_topup(db_session, user, bot=bot)

    # Проверки
    assert result is True  # Автопокупка успешна
    assert subscription.is_trial is False  # ТРИАЛ КОНВЕРТИРОВАН!
    assert subscription.status == 'active'
    # Дополнительный commit из удалённого мёртвого блока больше не нужен:
    # реальный extend_subscription коммитит сам. Проверяем само продление.
    assert subscription.end_date > datetime.now(UTC) + timedelta(days=30)


async def test_auto_purchase_trial_preserved_on_extension_failure(monkeypatch):
    """Тест: триал НЕ конвертируется и вызывается rollback при ошибке в extend_subscription"""
    monkeypatch.setattr(settings, 'AUTO_PURCHASE_AFTER_TOPUP_ENABLED', True)
    # Классический режим: триал без тарифа не блокируется tariffs-гардом
    monkeypatch.setattr(settings, 'SALES_MODE', 'classic')

    subscription = MagicMock()
    subscription.id = 789
    subscription.is_trial = True  # Триальная подписка!
    subscription.status = 'active'
    subscription.end_date = datetime.now(UTC) + timedelta(days=3)
    subscription.updated_at = None  # обходим 60-секундный race-guard
    subscription.tariff_id = None
    subscription.device_limit = 1
    subscription.traffic_limit_gb = 10
    subscription.connected_squads = []

    user = MagicMock(spec=User)
    user.id = 77
    user.telegram_id = 7777
    user.balance_kopeks = 200_000  # Достаточно денег
    user.language = 'ru'
    user.subscription = subscription
    user.get_primary_promo_group = MagicMock(return_value=None)
    user.promo_offer_discount_percent = 0
    user.promo_offer_discount_source = None
    user.promo_offer_discount_expires_at = None

    cart_data = {
        'cart_mode': 'extend',
        'subscription_id': subscription.id,
        'period_days': 30,
        'total_price': 100_000,
        'description': 'Продление на 30 дней',
        'device_limit': 1,
        'traffic_limit_gb': 100,
        'squad_uuid': None,
        'consume_promo_offer': False,
    }

    # Mock: деньги списались успешно
    subtract_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.subtract_user_balance',
        subtract_mock,
    )

    # Mock: extend_subscription выбрасывает ошибку!
    async def extend_error(db, current_subscription, days, **kwargs):
        raise Exception('Database connection error')

    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.extend_subscription',
        extend_error,
    )

    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.get_user_cart',
        AsyncMock(return_value=cart_data),
    )

    # ИСПРАВЛЕНО: Добавлены недостающие моки
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.get_texts',
        lambda lang: DummyTexts(),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.format_period_description',
        lambda days, lang: f'{days} дней',
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.format_local_datetime',
        lambda dt, fmt: dt.strftime(fmt) if dt else '',
    )

    admin_service_mock = MagicMock()
    admin_service_mock.send_subscription_extension_notification = AsyncMock()
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.AdminNotificationService',
        lambda bot: admin_service_mock,
    )

    # Мок для get_subscription_by_user_id
    monkeypatch.setattr(
        'app.database.crud.subscription.get_subscription_by_user_id',
        AsyncMock(return_value=subscription),
    )
    # Подписка ищется по id для гардов DISABLED/race и для контекста продления
    monkeypatch.setattr(
        'app.database.crud.subscription.get_subscription_by_id_for_user',
        AsyncMock(return_value=subscription),
    )
    # Лочим пользователя перед свежим расчётом цены
    monkeypatch.setattr(
        'app.database.crud.user.lock_user_for_pricing',
        AsyncMock(return_value=user),
    )
    # Свежий расчёт цены: 100_000 <= баланс 200_000 и > 0
    fresh_pricing = MagicMock()
    fresh_pricing.final_total = 100_000
    fresh_pricing.original_total = 100_000
    monkeypatch.setattr(
        'app.services.pricing_engine.pricing_engine.calculate_renewal_price',
        AsyncMock(return_value=fresh_pricing),
    )
    # Избегаем фейкового Redis при сканировании per-subscription корзин
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.get_all_subscription_carts',
        AsyncMock(return_value=[]),
    )
    # Компенсирующий возврат: баланс уже был списан и закоммичен, при ошибке продления
    # деньги обязаны вернуться пользователю.
    refund_mock = AsyncMock()
    monkeypatch.setattr(
        'app.database.crud.user.add_user_balance',
        refund_mock,
    )

    db_session = AsyncMock(spec=AsyncSession)
    db_session.rollback = AsyncMock()  # Важно! Отслеживаем rollback
    db_session.refresh = AsyncMock()  # ИСПРАВЛЕНО: Добавлен мок для refresh
    bot = AsyncMock()

    result = await auto_purchase_saved_cart_after_topup(db_session, user, bot=bot)

    # Проверки
    assert result is False  # Автопокупка не удалась
    assert subscription.is_trial is True  # ТРИАЛ СОХРАНЁН!
    db_session.rollback.assert_awaited()  # ROLLBACK БЫЛ ВЫЗВАН!
    refund_mock.assert_awaited()  # КОМПЕНСИРУЮЩИЙ ВОЗВРАТ СРЕДСТВ ВЫПОЛНЕН!


async def test_auto_purchase_trial_remaining_days_transferred(monkeypatch):
    """Тест: остаток триала переносится на платную подписку при TRIAL_ADD_REMAINING_DAYS_TO_PAID=True"""
    monkeypatch.setattr(settings, 'AUTO_PURCHASE_AFTER_TOPUP_ENABLED', True)
    monkeypatch.setattr(settings, 'TRIAL_ADD_REMAINING_DAYS_TO_PAID', True)  # Включено!
    # Классический режим: триал без тарифа не блокируется tariffs-гардом
    monkeypatch.setattr(settings, 'SALES_MODE', 'classic')

    now = datetime.now(UTC)
    trial_end = now + timedelta(days=2)  # Осталось 2 дня триала

    subscription = MagicMock()
    subscription.id = 321
    subscription.is_trial = True
    subscription.status = 'active'
    subscription.end_date = trial_end
    subscription.start_date = now - timedelta(days=1)  # Триал начался вчера
    subscription.updated_at = None  # обходим 60-секундный race-guard
    subscription.device_limit = 1
    subscription.traffic_limit_gb = 10
    subscription.connected_squads = []
    subscription.tariff_id = None  # Триал без тарифа

    user = MagicMock(spec=User)
    user.id = 66
    user.telegram_id = 6666
    user.balance_kopeks = 200_000
    user.language = 'ru'
    user.subscription = subscription
    user.get_primary_promo_group = MagicMock(return_value=None)
    user.promo_offer_discount_percent = 0
    user.promo_offer_discount_source = None
    user.promo_offer_discount_expires_at = None

    cart_data = {
        'cart_mode': 'extend',
        'subscription_id': subscription.id,
        'period_days': 30,  # Покупает 30 дней
        'total_price': 100_000,
        'description': 'Продление на 30 дней',
        'device_limit': 1,
        'traffic_limit_gb': 100,
        'squad_uuid': None,
        'consume_promo_offer': False,
    }

    subtract_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.subtract_user_balance',
        subtract_mock,
    )

    # Mock: extend_subscription с логикой сохранения остатка подписки
    # Имитируем логику из extend_subscription() — ветка is_tariff_change
    async def extend_with_bonus(db, current_subscription, days, **kwargs):
        tariff_id = kwargs.get('tariff_id')
        is_tariff_change = tariff_id is not None and (
            current_subscription.tariff_id is None or tariff_id != current_subscription.tariff_id
        )

        if is_tariff_change:
            remaining_seconds = 0
            if current_subscription.end_date and current_subscription.end_date > now:
                if not current_subscription.is_trial or settings.TRIAL_ADD_REMAINING_DAYS_TO_PAID:
                    remaining = current_subscription.end_date - now
                    remaining_seconds = max(0, remaining.total_seconds())
            current_subscription.end_date = now + timedelta(days=days, seconds=remaining_seconds)
            current_subscription.start_date = now
        elif current_subscription.end_date and current_subscription.end_date > now:
            current_subscription.end_date = current_subscription.end_date + timedelta(days=days)
        else:
            current_subscription.end_date = now + timedelta(days=days)

        if tariff_id is not None:
            current_subscription.tariff_id = tariff_id
        # Реальный extend_subscription конвертирует триал при convert_trial=True.
        if kwargs.get('convert_trial') is True:
            current_subscription.is_trial = False
        return current_subscription

    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.extend_subscription',
        extend_with_bonus,
    )

    create_transaction_mock = AsyncMock(return_value=MagicMock())
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.create_transaction',
        create_transaction_mock,
    )

    service_mock = MagicMock()
    service_mock.update_remnawave_user = AsyncMock()
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.SubscriptionService',
        lambda: service_mock,
    )

    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.get_user_cart',
        AsyncMock(return_value=cart_data),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.delete_user_cart',
        AsyncMock(),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.clear_subscription_checkout_draft',
        AsyncMock(),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.get_texts',
        lambda lang: DummyTexts(),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.format_period_description',
        lambda days, lang: f'{days} дней',
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.format_local_datetime',
        lambda dt, fmt: dt.strftime(fmt),
    )

    admin_service_mock = MagicMock()
    admin_service_mock.send_subscription_extension_notification = AsyncMock()
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.AdminNotificationService',
        lambda bot: admin_service_mock,
    )

    # Мок для get_subscription_by_user_id
    monkeypatch.setattr(
        'app.database.crud.subscription.get_subscription_by_user_id',
        AsyncMock(return_value=subscription),
    )
    # Подписка ищется по id для гардов DISABLED/race и для контекста продления
    monkeypatch.setattr(
        'app.database.crud.subscription.get_subscription_by_id_for_user',
        AsyncMock(return_value=subscription),
    )
    # Лочим пользователя перед свежим расчётом цены
    monkeypatch.setattr(
        'app.database.crud.user.lock_user_for_pricing',
        AsyncMock(return_value=user),
    )
    # Свежий расчёт цены: 100_000 <= баланс 200_000 и > 0
    fresh_pricing = MagicMock()
    fresh_pricing.final_total = 100_000
    fresh_pricing.original_total = 100_000
    monkeypatch.setattr(
        'app.services.pricing_engine.pricing_engine.calculate_renewal_price',
        AsyncMock(return_value=fresh_pricing),
    )
    # Избегаем фейкового Redis при сканировании per-subscription корзин
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.get_all_subscription_carts',
        AsyncMock(return_value=[]),
    )

    db_session = AsyncMock(spec=AsyncSession)
    db_session.commit = AsyncMock()
    db_session.refresh = AsyncMock()  # ИСПРАВЛЕНО: Добавлен мок для refresh
    bot = AsyncMock()

    result = await auto_purchase_saved_cart_after_topup(db_session, user, bot=bot)

    # Проверки
    assert result is True
    assert subscription.is_trial is False  # Триал конвертирован

    # Проверяем, что подписка продлена на 30 дней + 2 оставшихся дня триала = 32 от now
    # end_date = trial_end + 30 = (now + 2) + 30 = now + 32
    actual_total_days = (subscription.end_date - now).days
    assert actual_total_days == 32, (
        f'Expected 32 days from now (30 purchased + 2 remaining trial), got {actual_total_days}'
    )


async def test_auto_purchase_skipped_without_topup_intent(monkeypatch):
    """Без свежего намерения корзина НЕ покупается, даже если она сохранена и
    авто-покупка включена.

    Это и есть фикс «захвата средств подарка»: пополнил ради другого → метки
    нет → старая/сохранённая корзина не трогается.
    """
    monkeypatch.setattr(settings, 'AUTO_PURCHASE_AFTER_TOPUP_ENABLED', True)

    # Переопределяем autouse-фикстуру: свежего намерения НЕТ
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.has_topup_intent',
        AsyncMock(return_value=False),
    )

    cart_data = {
        'period_days': 30,
        'countries': ['ru'],
        'traffic_gb': 0,
        'devices': 1,
        'total_price': 100_000,
    }
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.get_user_cart',
        AsyncMock(return_value=cart_data),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.user_cart_service.get_all_subscription_carts',
        AsyncMock(return_value=[]),
    )

    # Если бы дошло до покупки — эта замена поймала бы попытку (и упала бы тест)
    def _boom(*_args, **_kwargs):
        raise AssertionError('submit_purchase must NOT be called without fresh intent')

    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.MiniAppSubscriptionPurchaseService',
        _boom,
    )

    user = MagicMock(spec=User)
    user.id = 555
    user.balance_kopeks = 500_000

    db_session = AsyncMock(spec=AsyncSession)
    result = await auto_purchase_saved_cart_after_topup(db_session, user, bot=AsyncMock())

    assert result is False


def test_notification_nav_keyboard_uses_main_menu_icons():
    from app.localization.texts import get_texts
    from app.services.subscription_auto_purchase_service import _notification_nav_keyboard

    keyboard = _notification_nav_keyboard(get_texts('ru'))
    subscription, home = keyboard.inline_keyboard[0][0], keyboard.inline_keyboard[1][0]

    assert subscription.text == 'Моя подписка'
    assert subscription.callback_data == 'menu_subscription'
    assert subscription.icon_custom_emoji_id == '5431374840332302296'

    assert home.text == 'В главное меню'
    assert home.callback_data == 'back_to_menu'
    assert home.icon_custom_emoji_id == '5314310000531766389'


class _DailySubscriptionService:
    async def create_remnawave_user(self, *args, **kwargs):
        return None


def _daily_tariff() -> SimpleNamespace:
    return SimpleNamespace(
        id=5,
        name='Daily',
        is_active=True,
        is_daily=True,
        daily_price_kopeks=1000,
        traffic_limit_gb=10,
        device_limit=2,
        max_device_limit=None,
        allowed_squads=['squad'],
    )


def _daily_user() -> SimpleNamespace:
    return SimpleNamespace(
        id=1,
        telegram_id=101,
        email=None,
        language='ru',
        balance_kopeks=200_000,
        get_primary_promo_group=lambda: None,
    )


def _patch_daily_autopurchase(monkeypatch, subscription, tariff, user) -> AsyncMock:
    """Обвязка вокруг ``_auto_purchase_daily_tariff``: всё внешнее — мок, логика дат реальная."""
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(type(settings), 'is_autopay_enabled_by_default', lambda self: True)
    # days_only: переносится только реферальный хвост после base_trial_end_date.
    monkeypatch.setattr(settings, 'REFERRAL_REWARD_SCHEME', 'days_only')
    monkeypatch.setattr(settings, 'TARIFF_SWITCH_RESET_FREE_DAYS', False)
    monkeypatch.setattr('app.database.crud.tariff.get_tariff_by_id', AsyncMock(return_value=tariff))
    monkeypatch.setattr('app.database.crud.user.lock_user_for_pricing', AsyncMock(return_value=user))
    monkeypatch.setattr('app.utils.promo_offer.get_user_active_promo_discount_percent', lambda _user: 0)
    monkeypatch.setattr(
        'app.services.pricing_engine.PricingEngine.apply_stacked_discounts',
        staticmethod(lambda amount, group_percent, offer_percent: (amount, 0, 0)),
    )
    monkeypatch.setattr('app.database.crud.user.subtract_user_balance', AsyncMock(return_value=True))
    monkeypatch.setattr(
        'app.database.crud.subscription.get_subscription_by_user_id',
        AsyncMock(return_value=subscription),
    )
    monkeypatch.setattr('app.services.grace_access_echo.undo_grace_overlay_echo', AsyncMock(return_value=set()))
    monkeypatch.setattr(
        'app.database.crud.transaction.create_transaction',
        AsyncMock(return_value=SimpleNamespace(id=1)),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.SubscriptionService',
        _DailySubscriptionService,
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service._delete_cart_for_subscription',
        AsyncMock(),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service.clear_subscription_checkout_draft',
        AsyncMock(),
    )
    monkeypatch.setattr(
        'app.services.subscription_renewal_service.with_admin_notification_service',
        AsyncMock(),
    )
    monkeypatch.setattr(
        'app.services.subscription_auto_purchase_service._notify_email_user_auto_purchase',
        AsyncMock(),
    )
    monkeypatch.setattr(
        'app.cabinet.routes.websocket.notify_user_subscription_renewed',
        AsyncMock(),
    )
    monkeypatch.setattr(
        'app.cabinet.routes.websocket.notify_user_subscription_activated',
        AsyncMock(),
    )
    return AsyncMock(spec=AsyncSession)


async def test_tariff_change_prices_the_target_tariff_not_the_old_one(monkeypatch):
    """Корзина со сменой тарифа не должна считать старую цену для нового тарифа."""
    from app.services.pricing_engine import pricing_engine
    from app.services.subscription_auto_purchase_service import _prepare_auto_extend_context

    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: True)
    monkeypatch.setattr(type(settings), 'is_tariffs_mode', lambda self: True)
    subscription = SimpleNamespace(
        id=7,
        user_id=1,
        tariff_id=5,
        is_trial=False,
        status='active',
        end_date=datetime.now(UTC) + timedelta(days=10),
    )
    target = SimpleNamespace(
        id=9, name='Target', is_active=True, is_daily=False, device_limit=2, period_prices={'30': 15000}
    )
    user = SimpleNamespace(id=1, language='ru', balance_kopeks=100000)
    monkeypatch.setattr(
        'app.database.crud.subscription.get_subscription_by_id_for_user',
        AsyncMock(return_value=subscription),
    )
    monkeypatch.setattr('app.database.crud.tariff.get_tariff_by_id', AsyncMock(return_value=target))
    monkeypatch.setattr('app.database.crud.user.lock_user_for_pricing', AsyncMock(return_value=user))
    monkeypatch.setattr('app.utils.promo_offer.get_user_active_promo_discount_percent', lambda _user: 0)
    target_price = AsyncMock(return_value=SimpleNamespace(final_total=15000, original_total=15000))
    old_price = AsyncMock(return_value=SimpleNamespace(final_total=9900, original_total=9900))
    monkeypatch.setattr(pricing_engine, 'calculate_tariff_purchase_price', target_price)
    monkeypatch.setattr(pricing_engine, 'calculate_renewal_price', old_price)

    prepared = await _prepare_auto_extend_context(
        AsyncMock(),
        user,
        {'subscription_id': 7, 'tariff_id': 9, 'period_days': 30},
    )

    assert prepared is not None
    assert prepared.price_kopeks == 15000
    target_price.assert_awaited_once()
    old_price.assert_not_called()


async def test_bound_renewal_is_rejected_after_tariff_changed(monkeypatch):
    """Старый привязанный checkout не должен переключать подписку обратно."""
    from app.services.pricing_engine import pricing_engine
    from app.services.subscription_auto_purchase_service import _prepare_auto_extend_context

    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: True)
    monkeypatch.setattr(type(settings), 'is_tariffs_mode', lambda self: True)
    subscription = SimpleNamespace(
        id=7,
        user_id=1,
        tariff_id=9,  # user already switched to the new tariff
        is_trial=False,
        status='active',
        end_date=datetime.now(UTC) + timedelta(days=10),
    )
    stale_target = SimpleNamespace(
        id=5, name='Old', is_active=True, is_daily=False, device_limit=2, period_prices={'30': 9900}
    )
    user = SimpleNamespace(id=1, telegram_id=101, email=None, language='ru', balance_kopeks=100000)
    monkeypatch.setattr(
        'app.database.crud.subscription.get_subscription_by_id_for_user',
        AsyncMock(return_value=subscription),
    )
    monkeypatch.setattr('app.database.crud.tariff.get_tariff_by_id', AsyncMock(return_value=stale_target))
    monkeypatch.setattr('app.database.crud.user.lock_user_for_pricing', AsyncMock(return_value=user))
    monkeypatch.setattr('app.utils.promo_offer.get_user_active_promo_discount_percent', lambda _user: 0)
    renew_price = AsyncMock(return_value=SimpleNamespace(final_total=9900, original_total=9900))
    target_price = AsyncMock(return_value=SimpleNamespace(final_total=9900, original_total=9900))
    monkeypatch.setattr(pricing_engine, 'calculate_renewal_price', renew_price)
    monkeypatch.setattr(pricing_engine, 'calculate_tariff_purchase_price', target_price)

    prepared = await _prepare_auto_extend_context(
        AsyncMock(),
        user,
        {
            'subscription_id': 7,
            'tariff_id': 5,
            'period_days': 30,
            'cart_mode': 'extend',
            'checkout_id': 'abcdef1234567890',
        },
    )

    assert prepared is None
    renew_price.assert_not_called()
    target_price.assert_not_called()


async def test_daily_autopurchase_does_not_create_new_subscription_when_cart_sub_disappeared(monkeypatch):
    """Корзина ссылается на исчезнувшую подписку — не создаём новую и не списываем."""
    subscription = SimpleNamespace(
        id=7,
        user_id=1,
        is_trial=False,
        start_date=datetime.now(UTC) - timedelta(days=5),
        end_date=datetime.now(UTC) + timedelta(days=20),
        base_trial_end_date=None,
        autopay_enabled=False,
        traffic_limit_gb=10,
        device_limit=2,
        connected_squads=['squad'],
        tariff_id=5,
    )
    tariff = _daily_tariff()
    user = _daily_user()
    db = _patch_daily_autopurchase(monkeypatch, subscription, tariff, user)

    result = await _auto_purchase_daily_tariff(db, user, {'tariff_id': 5, 'subscription_id': 999})

    assert result is False
    from app.database.crud.user import subtract_user_balance

    subtract_user_balance.assert_not_called()  # type: ignore[attr-defined]


async def test_daily_autopurchase_trial_conversion_carries_only_referral_tail(monkeypatch):
    """Суточная автопокупка, конвертируя триал, не сжигает реферальный хвост days_only."""
    before = datetime.now(UTC)
    subscription = SimpleNamespace(
        id=7,
        user_id=1,
        is_trial=True,
        start_date=before - timedelta(days=5),
        end_date=before + timedelta(days=20),
        # База — через день: 19 дней после неё и есть реферальный хвост.
        base_trial_end_date=before + timedelta(days=1),
        autopay_enabled=False,
        status='trial',
        traffic_limit_gb=0,
        device_limit=1,
        connected_squads=['old'],
        tariff_id=99,
        last_daily_charge_at=None,
        is_daily_paused=True,
    )
    tariff = _daily_tariff()
    user = _daily_user()
    db = _patch_daily_autopurchase(monkeypatch, subscription, tariff, user)

    result = await _auto_purchase_daily_tariff(db, user, {'tariff_id': 5})
    after = datetime.now(UTC)

    assert result is True
    assert subscription.is_trial is False
    assert subscription.status == 'active'
    # 1 купленные сутки + 19 реферальных; базовый день не переносится.
    assert before + timedelta(days=20) <= subscription.end_date <= after + timedelta(days=20)
    assert subscription.end_date < before + timedelta(days=21)
    # Конверсия стартует новый платный период от now, а не от старого start_date.
    assert before <= subscription.start_date <= after
    # На триале автоплатёж был запрещён; на конверсии выставляется дефолт.
    assert subscription.autopay_enabled is True
    # Остальные обновления тарифа/устройств/сквадов сохранены.
    assert subscription.tariff_id == tariff.id
    assert subscription.device_limit == tariff.device_limit
    assert subscription.connected_squads == ['squad']
    assert subscription.is_daily_paused is False


async def test_daily_autopurchase_paid_row_keeps_daily_reset_semantics(monkeypatch):
    """Платная строка: только суточный сброс end_date, start_date и автоплатёж не трогаем."""
    before = datetime.now(UTC)
    original_start = before - timedelta(days=40)
    subscription = SimpleNamespace(
        id=8,
        user_id=1,
        is_trial=False,
        start_date=original_start,
        end_date=before + timedelta(days=3),
        base_trial_end_date=None,
        autopay_enabled=False,
        status='active',
        traffic_limit_gb=5,
        device_limit=1,
        connected_squads=['old'],
        tariff_id=99,
        last_daily_charge_at=None,
        is_daily_paused=True,
    )
    tariff = _daily_tariff()
    user = _daily_user()
    db = _patch_daily_autopurchase(monkeypatch, subscription, tariff, user)

    result = await _auto_purchase_daily_tariff(db, user, {'tariff_id': 5})
    after = datetime.now(UTC)

    assert result is True
    assert subscription.is_trial is False
    assert subscription.start_date == original_start
    assert before + timedelta(days=1) <= subscription.end_date <= after + timedelta(days=1)
    assert subscription.end_date < before + timedelta(days=2)
    # Дефолт автоплатежа на продлении платной строки не применяется.
    assert subscription.autopay_enabled is False


async def test_daily_autopurchase_refresh_failure_after_commit_is_not_refunded(monkeypatch):
    """A committed daily row must never be compensated because refresh failed."""
    before = datetime.now(UTC)
    subscription = SimpleNamespace(
        id=8,
        user_id=1,
        is_trial=False,
        start_date=before - timedelta(days=40),
        end_date=before + timedelta(days=3),
        base_trial_end_date=None,
        autopay_enabled=False,
        status='active',
        traffic_limit_gb=5,
        device_limit=1,
        connected_squads=['old'],
        tariff_id=99,
        last_daily_charge_at=None,
        is_daily_paused=True,
    )
    tariff = _daily_tariff()
    user = _daily_user()
    db = _patch_daily_autopurchase(monkeypatch, subscription, tariff, user)
    db.refresh = AsyncMock(side_effect=RuntimeError('refresh failed'))
    refund = AsyncMock()
    monkeypatch.setattr('app.database.crud.user.add_user_balance', refund)

    result = await _auto_purchase_daily_tariff(db, user, {'tariff_id': 5})

    assert result is True
    refund.assert_not_awaited()
    assert subscription.end_date > before


async def test_auto_extend_refunds_when_tariff_changes_between_debit_and_apply(monkeypatch):
    """The locked re-read after the debit must reject a concurrent tariff switch."""
    original = SimpleNamespace(
        id=99,
        user_id=7,
        tariff_id=5,
        end_date=datetime.now(UTC) + timedelta(days=10),
        is_trial=False,
        status='active',
    )
    changed = SimpleNamespace(
        id=99,
        user_id=7,
        tariff_id=6,
        end_date=original.end_date,
        is_trial=False,
        status='active',
    )
    prepared = AutoExtendContext(
        subscription=original,
        period_days=30,
        price_kopeks=10_000,
        description='Продление',
        tariff_id=5,
    )
    user = SimpleNamespace(
        id=7,
        telegram_id=777,
        language='ru',
        balance_kopeks=100_000,
        promo_offer_discount_percent=0,
        promo_offer_discount_source=None,
        promo_offer_discount_expires_at=None,
    )
    from app.services import subscription_auto_purchase_service as auto_mod

    monkeypatch.setattr(auto_mod, '_prepare_auto_extend_context', AsyncMock(return_value=prepared))
    monkeypatch.setattr(auto_mod, 'subtract_user_balance', AsyncMock(return_value=True))
    extend = AsyncMock()
    monkeypatch.setattr(auto_mod, 'extend_subscription', extend)
    monkeypatch.setattr(
        'app.database.crud.subscription.get_subscription_by_id_for_user_locked',
        AsyncMock(return_value=changed),
    )
    monkeypatch.setattr(
        'app.database.crud.tariff.get_tariff_by_id',
        AsyncMock(return_value=SimpleNamespace(id=5, is_active=True)),
    )
    refund = AsyncMock(return_value=True)
    monkeypatch.setattr('app.database.crud.user.add_user_balance', refund)
    refund_user = SimpleNamespace(id=7)
    db = AsyncMock()
    db.get = AsyncMock(return_value=refund_user)

    result = await _auto_extend_subscription(
        db,
        user,
        {'cart_mode': 'extend', 'checkout_id': 'abcdef1234567890', 'tariff_id': 5},
    )

    assert result is False
    extend.assert_not_awaited()
    refund.assert_awaited_once()
    assert refund.await_args.args[1] is refund_user
    assert refund.await_args.args[2] == 10_000


@pytest.mark.parametrize('failure_stage', ['lock', 'tariff', 'traffic'])
async def test_auto_extend_refunds_when_post_debit_work_raises(monkeypatch, failure_stage):
    """No DB/panel error after the commit may leave the user charged."""
    from app.services import subscription_auto_purchase_service as auto_mod

    original = SimpleNamespace(
        id=99,
        user_id=7,
        tariff_id=5,
        end_date=datetime.now(UTC) + timedelta(days=10),
        is_trial=True,
        status='active',
    )
    prepared = AutoExtendContext(
        subscription=original,
        period_days=30,
        price_kopeks=10_000,
        description='Продление',
        tariff_id=5,
    )
    user = SimpleNamespace(
        id=7,
        telegram_id=777,
        language='ru',
        balance_kopeks=100_000,
        promo_offer_discount_percent=0,
        promo_offer_discount_source=None,
        promo_offer_discount_expires_at=None,
    )

    monkeypatch.setattr(auto_mod, '_prepare_auto_extend_context', AsyncMock(return_value=prepared))
    monkeypatch.setattr(auto_mod, 'subtract_user_balance', AsyncMock(return_value=True))
    extend = AsyncMock()
    monkeypatch.setattr(auto_mod, 'extend_subscription', extend)
    refund = AsyncMock(return_value=True)
    monkeypatch.setattr('app.database.crud.user.add_user_balance', refund)
    refund_user = SimpleNamespace(id=7)
    db = AsyncMock()
    db.get = AsyncMock(return_value=refund_user)

    if failure_stage == 'lock':
        monkeypatch.setattr(
            'app.database.crud.subscription.get_subscription_by_id_for_user_locked',
            AsyncMock(side_effect=RuntimeError('database locked')),
        )
    else:
        monkeypatch.setattr(
            'app.database.crud.subscription.get_subscription_by_id_for_user_locked',
            AsyncMock(return_value=original),
        )
        monkeypatch.setattr(
            'app.database.crud.tariff.get_tariff_by_id',
            AsyncMock(side_effect=RuntimeError('tariff read failed') if failure_stage == 'tariff' else None),
        )
        if failure_stage != 'tariff':
            monkeypatch.setattr(
                auto_mod,
                '_resolve_extend_traffic_limit_gb',
                AsyncMock(side_effect=RuntimeError('traffic lookup failed')),
            )

    result = await _auto_extend_subscription(
        db,
        user,
        {'cart_mode': 'extend', 'checkout_id': 'abcdef1234567890', 'tariff_id': 5},
    )

    assert result is False
    extend.assert_not_awaited()
    refund.assert_awaited_once()
    assert refund.await_args.args[1] is refund_user
    assert refund.await_args.args[2] == 10_000


async def test_auto_extend_still_refunds_when_rollback_fails(monkeypatch):
    """A failing rollback must not skip the compensating refund attempt."""
    from app.services import subscription_auto_purchase_service as auto_mod

    original = SimpleNamespace(
        id=99,
        user_id=7,
        tariff_id=5,
        end_date=datetime.now(UTC) + timedelta(days=10),
        is_trial=False,
        status='active',
    )
    prepared = AutoExtendContext(
        subscription=original,
        period_days=30,
        price_kopeks=10_000,
        description='Продление',
        tariff_id=5,
    )
    user = SimpleNamespace(
        id=7,
        telegram_id=777,
        language='ru',
        balance_kopeks=100_000,
        promo_offer_discount_percent=0,
        promo_offer_discount_source=None,
        promo_offer_discount_expires_at=None,
    )
    monkeypatch.setattr(auto_mod, '_prepare_auto_extend_context', AsyncMock(return_value=prepared))
    monkeypatch.setattr(auto_mod, 'subtract_user_balance', AsyncMock(return_value=True))
    monkeypatch.setattr(
        'app.database.crud.subscription.get_subscription_by_id_for_user_locked',
        AsyncMock(side_effect=RuntimeError('database locked')),
    )
    refund = AsyncMock(return_value=True)
    monkeypatch.setattr('app.database.crud.user.add_user_balance', refund)
    refund_user = SimpleNamespace(id=7)
    db = AsyncMock()
    db.get = AsyncMock(return_value=refund_user)
    db.rollback = AsyncMock(side_effect=RuntimeError('rollback failed'))

    result = await _auto_extend_subscription(
        db,
        user,
        {'cart_mode': 'extend', 'checkout_id': 'abcdef1234567890', 'tariff_id': 5},
    )

    assert result is False
    refund.assert_awaited_once()
    assert refund.await_args.args[1] is refund_user


async def test_auto_extend_does_not_refresh_after_commit_inside_extend(monkeypatch):
    """The extension is committed explicitly, so no post-commit refresh can refund it."""
    from app.services import subscription_auto_purchase_service as auto_mod

    original = SimpleNamespace(
        id=99,
        user_id=7,
        tariff_id=None,
        end_date=datetime.now(UTC) + timedelta(days=10),
        is_trial=False,
        status='active',
    )
    prepared = AutoExtendContext(
        subscription=original,
        period_days=30,
        price_kopeks=10_000,
        description='Продление',
    )
    user = SimpleNamespace(
        id=7,
        telegram_id=777,
        language='ru',
        balance_kopeks=100_000,
        promo_offer_discount_percent=0,
        promo_offer_discount_source=None,
        promo_offer_discount_expires_at=None,
    )
    monkeypatch.setattr(auto_mod, '_prepare_auto_extend_context', AsyncMock(return_value=prepared))
    monkeypatch.setattr(auto_mod, 'subtract_user_balance', AsyncMock(return_value=True))
    extend = AsyncMock(return_value=original)
    monkeypatch.setattr(auto_mod, 'extend_subscription', extend)
    monkeypatch.setattr(
        'app.database.crud.subscription.get_subscription_by_id_for_user_locked',
        AsyncMock(return_value=original),
    )
    refund = AsyncMock()
    monkeypatch.setattr('app.database.crud.user.add_user_balance', refund)
    monkeypatch.setattr(auto_mod, '_delete_cart_for_subscription', AsyncMock())
    monkeypatch.setattr(auto_mod, 'clear_subscription_checkout_draft', AsyncMock())
    monkeypatch.setattr(auto_mod, '_notify_email_user_auto_purchase', AsyncMock())
    monkeypatch.setattr(auto_mod, 'create_transaction', AsyncMock(return_value=SimpleNamespace(id=1)))
    db = AsyncMock()

    result = await _auto_extend_subscription(db, user, {'cart_mode': 'extend'})

    assert result is True
    assert extend.await_args.kwargs['commit'] is False
    assert db.commit.await_count == 1
    refund.assert_not_awaited()


async def test_tariff_autopurchase_squad_failure_never_debits(monkeypatch):
    """Список серверов падает ДО списания: баланс не трогаем."""
    from app.services import subscription_auto_purchase_service as auto_mod
    from app.services.pricing_engine import pricing_engine

    tariff = SimpleNamespace(
        id=5,
        name='Tariff',
        is_active=True,
        is_daily=False,
        device_limit=1,
        traffic_limit_gb=0,
        allowed_squads=[],
        period_prices={'30': 10000},
    )
    user = SimpleNamespace(id=1, telegram_id=101, email=None, language='ru', balance_kopeks=50_000)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(type(settings), 'is_tariffs_mode', lambda self: True)
    monkeypatch.setattr('app.database.crud.tariff.get_tariff_by_id', AsyncMock(return_value=tariff))
    monkeypatch.setattr(
        'app.database.crud.subscription.get_subscription_by_user_id',
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr('app.database.crud.user.lock_user_for_pricing', AsyncMock(return_value=user))
    monkeypatch.setattr('app.utils.promo_offer.get_user_active_promo_discount_percent', lambda _user: 0)
    monkeypatch.setattr(
        pricing_engine,
        'calculate_tariff_purchase_price',
        AsyncMock(return_value=SimpleNamespace(final_total=10000, original_total=10000, promo_offer_discount=0)),
    )
    monkeypatch.setattr(
        'app.database.crud.server_squad.get_all_server_squads',
        AsyncMock(side_effect=RuntimeError('panel unavailable')),
    )
    debit = AsyncMock(return_value=True)
    monkeypatch.setattr('app.database.crud.user.subtract_user_balance', debit)

    result = await auto_mod._auto_purchase_tariff(
        AsyncMock(),
        user,
        {'tariff_id': 5, 'period_days': 30, 'cart_mode': 'tariff_purchase', 'total_price': 10000},
    )

    assert result is False
    debit.assert_not_awaited()


async def test_daily_autopurchase_squad_failure_never_debits(monkeypatch):
    """Суточный тариф: та же атомарность — серверы до списания."""
    from app.services import subscription_auto_purchase_service as auto_mod

    subscription = SimpleNamespace(
        id=7,
        user_id=1,
        is_trial=False,
        start_date=datetime.now(UTC) - timedelta(days=5),
        end_date=datetime.now(UTC) + timedelta(days=20),
        base_trial_end_date=None,
        autopay_enabled=False,
        traffic_limit_gb=10,
        device_limit=2,
        connected_squads=[],
        tariff_id=5,
    )
    tariff = _daily_tariff()
    tariff.allowed_squads = []
    user = _daily_user()
    db = _patch_daily_autopurchase(monkeypatch, subscription, tariff, user)
    monkeypatch.setattr(
        'app.database.crud.server_squad.get_all_server_squads',
        AsyncMock(side_effect=RuntimeError('panel unavailable')),
    )
    from app.database.crud.user import subtract_user_balance

    result = await auto_mod._auto_purchase_daily_tariff(
        db,
        user,
        {'tariff_id': 5, 'subscription_id': 7, 'cart_mode': 'daily_tariff_purchase', 'total_price': 1000},
    )

    assert result is False
    subtract_user_balance.assert_not_awaited()  # type: ignore[attr-defined]


def _patch_tariff_autopurchase(monkeypatch, *, subscription, tariff, user, create=None, extend=None):
    from app.services import subscription_auto_purchase_service as auto_mod
    from app.services.pricing_engine import pricing_engine

    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(type(settings), 'is_tariffs_mode', lambda self: True)
    monkeypatch.setattr('app.database.crud.tariff.get_tariff_by_id', AsyncMock(return_value=tariff))
    monkeypatch.setattr(
        'app.database.crud.subscription.get_subscription_by_user_id',
        AsyncMock(return_value=subscription),
    )
    monkeypatch.setattr('app.database.crud.user.lock_user_for_pricing', AsyncMock(return_value=user))
    monkeypatch.setattr('app.utils.promo_offer.get_user_active_promo_discount_percent', lambda _user: 0)
    monkeypatch.setattr(
        pricing_engine,
        'calculate_tariff_purchase_price',
        AsyncMock(return_value=SimpleNamespace(final_total=10000, original_total=10000, promo_offer_discount=0)),
    )
    monkeypatch.setattr('app.database.crud.user.subtract_user_balance', AsyncMock(return_value=True))
    monkeypatch.setattr(
        'app.database.crud.subscription.create_paid_subscription',
        create
        or AsyncMock(
            return_value=SimpleNamespace(
                id=77,
                user_id=user.id,
                end_date=datetime.now(UTC) + timedelta(days=30),
            )
        ),
    )
    monkeypatch.setattr(
        'app.database.crud.subscription.extend_subscription',
        extend
        or AsyncMock(
            return_value=SimpleNamespace(
                id=99,
                user_id=user.id,
                end_date=datetime.now(UTC) + timedelta(days=40),
            )
        ),
    )
    monkeypatch.setattr(
        'app.database.crud.transaction.create_transaction',
        AsyncMock(return_value=SimpleNamespace(id=1)),
    )
    monkeypatch.setattr(auto_mod, '_delete_cart_for_subscription', AsyncMock())
    monkeypatch.setattr(auto_mod, 'clear_subscription_checkout_draft', AsyncMock())
    monkeypatch.setattr(auto_mod, 'SubscriptionService', _DailySubscriptionService)
    monkeypatch.setattr(
        'app.services.subscription_renewal_service.with_admin_notification_service',
        AsyncMock(),
    )
    monkeypatch.setattr(auto_mod, '_notify_email_user_auto_purchase', AsyncMock())
    monkeypatch.setattr('app.cabinet.routes.websocket.notify_user_subscription_renewed', AsyncMock())
    monkeypatch.setattr('app.cabinet.routes.websocket.notify_user_subscription_activated', AsyncMock())
    return AsyncMock(spec=AsyncSession)


def _tariff_purchase_fixture():
    subscription = SimpleNamespace(
        id=99,
        user_id=7,
        tariff_id=5,
        is_trial=False,
        status='active',
        end_date=datetime.now(UTC) + timedelta(days=10),
        device_limit=1,
        traffic_limit_gb=0,
    )
    tariff = SimpleNamespace(
        id=5,
        name='Tariff',
        is_active=True,
        is_daily=False,
        device_limit=1,
        traffic_limit_gb=0,
        allowed_squads=['squad'],
        period_prices={'30': 10000},
    )
    user = SimpleNamespace(
        id=7,
        telegram_id=777,
        email=None,
        language='ru',
        balance_kopeks=100_000,
        promo_offer_discount_percent=0,
        promo_offer_discount_source=None,
        promo_offer_discount_expires_at=None,
    )
    return subscription, tariff, user


async def test_tariff_autopurchase_refunds_after_failed_extension(monkeypatch):
    """A DB error after the debit must refund through a fresh ORM user."""
    from app.services import subscription_auto_purchase_service as auto_mod

    subscription, tariff, user = _tariff_purchase_fixture()
    extend = AsyncMock(side_effect=RuntimeError('db broke after debit'))
    db = _patch_tariff_autopurchase(monkeypatch, subscription=subscription, tariff=tariff, user=user, extend=extend)
    refund_user = SimpleNamespace(id=7)
    db.get = AsyncMock(return_value=refund_user)
    refund = AsyncMock()
    monkeypatch.setattr('app.database.crud.user.add_user_balance', refund)

    result = await auto_mod._auto_purchase_tariff(
        db,
        user,
        {'tariff_id': 5, 'period_days': 30, 'cart_mode': 'tariff_purchase', 'total_price': 10000},
    )

    assert result is False
    extend.assert_awaited_once()
    assert extend.await_args.kwargs['commit'] is False
    db.rollback.assert_awaited()
    refund.assert_awaited_once()
    assert refund.await_args.args[1] is refund_user
    assert refund.await_args.args[2] == 10000


async def test_tariff_autopurchase_failed_commit_refunds_and_creates_without_early_commit(monkeypatch):
    """A failed explicit commit must refund; the row is not committed earlier."""
    from app.services import subscription_auto_purchase_service as auto_mod

    _, tariff, user = _tariff_purchase_fixture()
    created = SimpleNamespace(id=77, user_id=7, end_date=datetime.now(UTC) + timedelta(days=30))
    create = AsyncMock(return_value=created)
    db = _patch_tariff_autopurchase(
        monkeypatch,
        subscription=None,
        tariff=tariff,
        user=user,
        create=create,
    )
    db.commit = AsyncMock(side_effect=[RuntimeError('commit failed'), None])
    refund_user = SimpleNamespace(id=7)
    db.get = AsyncMock(return_value=refund_user)
    refund = AsyncMock()
    monkeypatch.setattr('app.database.crud.user.add_user_balance', refund)

    result = await auto_mod._auto_purchase_tariff(
        db,
        user,
        {'tariff_id': 5, 'period_days': 30, 'cart_mode': 'tariff_purchase', 'total_price': 10000},
    )

    assert result is False
    assert create.await_args.kwargs['commit'] is False
    refund.assert_awaited_once()
    assert refund.await_args.args[1] is refund_user


async def test_tariff_autopurchase_does_not_refund_after_committed_extension(monkeypatch):
    """Cleanup/notification errors after the commit must never undo a paid renewal."""
    from app.services import subscription_auto_purchase_service as auto_mod

    subscription, tariff, user = _tariff_purchase_fixture()
    extend = AsyncMock(return_value=SimpleNamespace(id=99, user_id=7, end_date=datetime.now(UTC) + timedelta(days=40)))
    db = _patch_tariff_autopurchase(monkeypatch, subscription=subscription, tariff=tariff, user=user, extend=extend)
    db.get = AsyncMock()
    refund = AsyncMock()
    monkeypatch.setattr('app.database.crud.user.add_user_balance', refund)
    monkeypatch.setattr(
        auto_mod,
        '_delete_cart_for_subscription',
        AsyncMock(side_effect=RuntimeError('redis down')),
    )

    result = await auto_mod._auto_purchase_tariff(
        db,
        user,
        {'tariff_id': 5, 'period_days': 30, 'cart_mode': 'tariff_purchase', 'total_price': 10000},
    )

    assert result is True
    extend.assert_awaited_once()
    refund.assert_not_awaited()


async def test_daily_autopurchase_creates_new_row_in_one_transaction(monkeypatch):
    """Daily create must not commit before the shared explicit commit."""
    from app.services import subscription_auto_purchase_service as auto_mod

    subscription = SimpleNamespace(
        id=7,
        user_id=1,
        is_trial=False,
        start_date=datetime.now(UTC) - timedelta(days=5),
        end_date=datetime.now(UTC) + timedelta(days=20),
        base_trial_end_date=None,
        autopay_enabled=False,
        traffic_limit_gb=10,
        device_limit=2,
        connected_squads=['squad'],
        tariff_id=5,
    )
    tariff = _daily_tariff()
    user = _daily_user()
    db = _patch_daily_autopurchase(monkeypatch, subscription, tariff, user)
    monkeypatch.setattr('app.database.crud.subscription.get_subscription_by_user_id', AsyncMock(return_value=None))
    created = SimpleNamespace(
        id=77,
        user_id=1,
        end_date=datetime.now(UTC) + timedelta(days=1),
        last_daily_charge_at=None,
        is_daily_paused=False,
    )
    create = AsyncMock(return_value=created)
    monkeypatch.setattr('app.database.crud.subscription.create_paid_subscription', create)
    db.commit = AsyncMock(side_effect=[RuntimeError('commit failed'), None])
    refund_user = SimpleNamespace(id=1)
    db.get = AsyncMock(return_value=refund_user)
    refund = AsyncMock()
    monkeypatch.setattr('app.database.crud.user.add_user_balance', refund)

    result = await auto_mod._auto_purchase_daily_tariff(
        db,
        user,
        {'tariff_id': 5, 'cart_mode': 'daily_tariff_purchase', 'total_price': 1000},
    )

    assert result is False
    assert create.await_args.kwargs['commit'] is False
    refund.assert_awaited_once()
    assert refund.await_args.args[1] is refund_user


async def test_auto_extend_failed_refund_quarantines_cart(monkeypatch):
    """A failed refund must not leave the cart available for a second debit."""
    from app.services import subscription_auto_purchase_service as auto_mod

    original = SimpleNamespace(
        id=99,
        user_id=7,
        tariff_id=None,
        end_date=datetime.now(UTC) + timedelta(days=10),
        is_trial=False,
        status='active',
    )
    prepared = AutoExtendContext(
        subscription=original,
        period_days=30,
        price_kopeks=10_000,
        description='Продление',
    )
    user = SimpleNamespace(
        id=7,
        telegram_id=777,
        language='ru',
        balance_kopeks=100_000,
        promo_offer_discount_percent=0,
        promo_offer_discount_source=None,
        promo_offer_discount_expires_at=None,
    )
    cart = {'cart_mode': 'extend', 'checkout_id': 'abcdef1234567890'}
    monkeypatch.setattr(auto_mod, '_prepare_auto_extend_context', AsyncMock(return_value=prepared))
    monkeypatch.setattr(auto_mod, 'subtract_user_balance', AsyncMock(return_value=True))
    monkeypatch.setattr(
        'app.database.crud.subscription.get_subscription_by_id_for_user_locked',
        AsyncMock(side_effect=RuntimeError('database locked')),
    )
    refund = AsyncMock(return_value=False)
    monkeypatch.setattr('app.database.crud.user.add_user_balance', refund)
    delete_cart = AsyncMock()
    monkeypatch.setattr(auto_mod, '_delete_cart_for_subscription', delete_cart)
    monkeypatch.setattr(auto_mod, 'clear_subscription_checkout_draft', AsyncMock())
    db = AsyncMock()
    db.get = AsyncMock(return_value=SimpleNamespace(id=7))

    result = await _auto_extend_subscription(db, user, cart)

    assert result is False
    refund.assert_awaited_once()
    # The unconfirmed refund blocks a retried debit by consuming this exact cart.
    delete_cart.assert_awaited_once_with(user.id, cart)


async def test_tariff_autopurchase_failed_refund_quarantines_cart(monkeypatch):
    """The tariff path must check add_user_balance's False result."""
    from app.services import subscription_auto_purchase_service as auto_mod

    subscription, tariff, user = _tariff_purchase_fixture()
    extend = AsyncMock(side_effect=RuntimeError('db broke after debit'))
    db = _patch_tariff_autopurchase(monkeypatch, subscription=subscription, tariff=tariff, user=user, extend=extend)
    db.get = AsyncMock(return_value=SimpleNamespace(id=7))
    refund = AsyncMock(return_value=False)
    monkeypatch.setattr('app.database.crud.user.add_user_balance', refund)
    delete_cart = AsyncMock()
    monkeypatch.setattr(auto_mod, '_delete_cart_for_subscription', delete_cart)
    cart = {'tariff_id': 5, 'period_days': 30, 'cart_mode': 'tariff_purchase', 'total_price': 10000}

    result = await auto_mod._auto_purchase_tariff(db, user, cart)

    assert result is False
    refund.assert_awaited_once()
    delete_cart.assert_awaited_once_with(user.id, cart)


async def test_daily_autopurchase_failed_refund_quarantines_cart(monkeypatch):
    """The daily path must not log a successful refund for a False result."""
    from app.services import subscription_auto_purchase_service as auto_mod

    subscription = SimpleNamespace(
        id=7,
        user_id=1,
        is_trial=False,
        start_date=datetime.now(UTC) - timedelta(days=5),
        end_date=datetime.now(UTC) + timedelta(days=20),
        base_trial_end_date=None,
        autopay_enabled=False,
        traffic_limit_gb=10,
        device_limit=2,
        connected_squads=['squad'],
        tariff_id=5,
    )
    tariff = _daily_tariff()
    user = _daily_user()
    db = _patch_daily_autopurchase(monkeypatch, subscription, tariff, user)
    monkeypatch.setattr(
        'app.database.crud.subscription.get_subscription_by_user_id',
        AsyncMock(return_value=subscription),
    )
    db.commit = AsyncMock(side_effect=RuntimeError('commit failed'))
    db.get = AsyncMock(return_value=SimpleNamespace(id=1))
    refund = AsyncMock(return_value=False)
    monkeypatch.setattr('app.database.crud.user.add_user_balance', refund)
    delete_cart = AsyncMock()
    monkeypatch.setattr(auto_mod, '_delete_cart_for_subscription', delete_cart)
    cart = {'tariff_id': 5, 'cart_mode': 'daily_tariff_purchase', 'total_price': 1000}

    result = await auto_mod._auto_purchase_daily_tariff(db, user, cart)

    assert result is False
    refund.assert_awaited_once()
    delete_cart.assert_awaited_once_with(user.id, cart)


async def test_quarantine_logs_critical_when_cart_delete_returns_false(monkeypatch):
    """A False delete result means retry protection is unconfirmed, not success."""
    from app.services import subscription_auto_purchase_service as auto_mod

    logger = MagicMock()
    monkeypatch.setattr(auto_mod, 'logger', logger)
    monkeypatch.setattr(
        auto_mod,
        'user_cart_service',
        SimpleNamespace(delete_cart_version=AsyncMock(return_value=False)),
    )
    monkeypatch.setattr(auto_mod, 'clear_subscription_checkout_draft', AsyncMock(return_value=True))

    await auto_mod._quarantine_cart_after_failed_refund(
        7,
        {'cart_mode': 'extend', 'checkout_id': 'abcdef1234567890'},
        reason='Возврат: тест',
        format_user_id='777',
    )

    logger.critical.assert_called_once()
    assert 'вернуло False' in logger.critical.call_args.args[0]
    assert logger.critical.call_args.kwargs['cart_removed'] is False


# ---------------------------------------------------------------------------
# Первая покупка реферала через обе корзины автопокупки.
#
# Корзина тарифа и корзина продления — разные обработчики, но обе обязаны
# позвать один и тот же сервис первой покупки после фактической фиксации
# подписки. Чек при этом остаётся чеком оплаченного периода, а срок в нём и в
# панели — с бонусными днями.
# ---------------------------------------------------------------------------


def _pin_first_purchase(monkeypatch, *, referee_days: int = 10, referrer_days: int = 10) -> None:
    monkeypatch.setattr(settings, 'REFERRAL_PROGRAM_ENABLED', True)
    monkeypatch.setattr(settings, 'REFERRAL_REWARD_SCHEME', 'days_only')
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_PURCHASE_BONUS_DAYS', 10)
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_PURCHASE_REFEREE_DAYS', referee_days)
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_PURCHASE_REFERRER_DAYS', referrer_days)
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_PURCHASE_MIN_PERIOD_DAYS', 30)


def _referral_user(uid: int, *, referred_by_id: int | None = None, balance_kopeks: int = 0) -> User:
    return User(
        id=uid,
        telegram_id=9000 + uid,
        first_name=f'U{uid}',
        status='active',
        language='ru',
        balance_kopeks=balance_kopeks,
        referred_by_id=referred_by_id,
        created_at=datetime.now(UTC),
    )


def _referral_subscription(
    sub_id: int,
    user_id: int,
    *,
    days: int = 30,
    trial: bool = False,
    tariff_id: int | None = None,
) -> Subscription:
    now = datetime.now(UTC)
    return Subscription(
        id=sub_id,
        user_id=user_id,
        remnawave_short_id=f'sub{sub_id}',
        status=SubscriptionStatus.ACTIVE.value,
        is_trial=trial,
        start_date=now - timedelta(days=1),
        end_date=now + timedelta(days=days),
        traffic_limit_gb=100,
        device_limit=1,
        tariff_id=tariff_id,
    )


def _referral_tariff(tariff_id: int, *, price: int) -> Tariff:
    return Tariff(
        id=tariff_id,
        name=f'Tariff {tariff_id}',
        is_active=True,
        is_daily=False,
        period_prices={'90': price},
        allowed_squads=['squad-a'],
        traffic_limit_gb=100,
        device_limit=1,
    )


@contextlib.asynccontextmanager
async def _referral_database(monkeypatch, tmp_path):
    """Файловая SQLite: награда пишется из отдельной сессии того же файла."""
    ensure_real_aiosqlite(monkeypatch)
    engine = create_async_engine(f'sqlite+aiosqlite:///{(tmp_path / "auto-referral.db").as_posix()}')
    async with engine.begin() as conn:
        await conn.run_sync(
            lambda connection: Base.metadata.create_all(connection, tables=list(Base.metadata.sorted_tables))
        )
    maker = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    monkeypatch.setattr('app.database.database.AsyncSessionLocal', maker)
    try:
        yield maker
    finally:
        await engine.dispose()


class _PanelStub:
    async def update_remnawave_user(self, db, subscription, **kwargs):
        return object()

    async def create_remnawave_user(self, db, subscription, **kwargs):
        return object()


class _AdminNotifyStub:
    def __init__(self, bot):
        self.bot = bot

    async def send_subscription_purchase_notification(self, *args, **kwargs):
        return None

    async def send_subscription_extension_notification(self, *args, **kwargs):
        return None


class _RecordingPanel:
    """Панель на границе: записывает вызовы и умеет падать по подписке.

    Отказ воспроизводит ``SubscriptionService``: rollback СВОЕЙ сессии и
    ``None`` вместо исключения. Именно так панель ведёт себя в проде.
    """

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.fail_sync_for: set[int] = set()
        self.fail_update_for: set[int] = set()
        self.fail_create_for: set[int] = set()

    def _record(self, action: str, subscription, **kwargs):
        self.calls.append(
            {
                'action': action,
                'subscription_id': subscription.id,
                'end_date': subscription.end_date,
                'reset_traffic': kwargs.get('reset_traffic'),
                'reset_reason': kwargs.get('reset_reason'),
            }
        )
        return object()

    async def sync_remnawave_user(self, db, subscription, **kwargs):
        if subscription.id in self.fail_sync_for:
            await db.rollback()
            return None
        return self._record('sync', subscription, **kwargs)

    async def update_remnawave_user(self, db, subscription, **kwargs):
        if subscription.id in self.fail_update_for:
            await db.rollback()
            return None
        return self._record('update', subscription, **kwargs)

    async def create_remnawave_user(self, db, subscription, **kwargs):
        if subscription.id in self.fail_create_for:
            await db.rollback()
            return None
        return self._record('create', subscription, **kwargs)


def _patch_cart_flow(
    monkeypatch,
    auto_mod,
    *,
    panel=None,
    mock_post_commit: bool = True,
    mock_retry_queue: bool = True,
) -> None:
    """Убрать внешние эффекты: админку, email, Redis, панель и награду.

    ``mock_post_commit=False`` оставляет настоящий ``_post_commit_effects``:
    на границе подменяются только панель, Lava и очередь повторов, чтобы
    проверить два фактических обращения к панели и итоговый срок.
    ``mock_retry_queue=False`` оставляет настоящую очередь — для проверки
    приоритета create над update при совместном отказе.
    """
    from app.services import referral_purchase_service as purchase_mod

    panel_factory = (lambda: panel) if panel is not None else _PanelStub
    monkeypatch.setattr(auto_mod, 'SubscriptionService', panel_factory)
    monkeypatch.setattr(auto_mod, 'AdminNotificationService', _AdminNotifyStub)
    monkeypatch.setattr(auto_mod, '_notify_email_user_auto_purchase', AsyncMock(return_value=None))
    monkeypatch.setattr(auto_mod.user_cart_service, 'delete_cart_version', AsyncMock(return_value=True))
    monkeypatch.setattr(auto_mod.user_cart_service, 'delete_subscription_cart', AsyncMock(return_value=True))
    monkeypatch.setattr(auto_mod.user_cart_service, 'get_user_cart', AsyncMock(return_value=None))
    monkeypatch.setattr(auto_mod.user_cart_service, 'delete_user_cart', AsyncMock(return_value=True))
    monkeypatch.setattr(auto_mod, 'clear_subscription_checkout_draft', AsyncMock(return_value=None))
    monkeypatch.setattr('app.cabinet.routes.websocket.notify_user_subscription_renewed', AsyncMock(return_value=None))
    monkeypatch.setattr('app.cabinet.routes.websocket.notify_user_subscription_activated', AsyncMock(return_value=None))
    monkeypatch.setattr(purchase_mod, '_schedule_first_purchase_device_recording', MagicMock())
    if mock_post_commit:
        monkeypatch.setattr(purchase_mod, '_post_commit_effects', AsyncMock(return_value=None))
        return None

    from app.services import remnawave_retry_queue as retry_module
    from app.services.payment import lava as lava_module

    enqueue = MagicMock()
    lava = AsyncMock(return_value=None)
    monkeypatch.setattr(
        'app.services.subscription_service.SubscriptionService',
        panel_factory,
    )
    if mock_retry_queue:
        monkeypatch.setattr(retry_module.remnawave_retry_queue, 'enqueue', enqueue)
    monkeypatch.setattr(
        lava_module,
        'shift_lava_next_charge_after_manual_extension',
        lava,
    )
    # Сообщения награды — отдельная проверка; здесь важны панель и срок.
    monkeypatch.setattr(settings, 'REFERRAL_NOTIFICATIONS_ENABLED', False)
    return {'enqueue': enqueue, 'lava': lava}


def _spy_first_purchase_hook(monkeypatch, captured: dict) -> None:
    """Записать фактические аргументы хука, не подменяя саму награду."""
    from app.services import referral_purchase_service as purchase_mod

    real_hook = purchase_mod.register_first_purchase_after_purchase

    async def spy(**kwargs):
        captured.update(kwargs)
        return await real_hook(**kwargs)

    monkeypatch.setattr(purchase_mod, 'register_first_purchase_after_purchase', spy)


async def _ledger(db) -> dict[str, int]:
    rows = (await db.execute(select(ReferralEarning))).scalars().all()
    totals: dict[str, int] = {}
    for row in rows:
        totals[row.reason] = totals.get(row.reason, 0) + int(row.days_granted or 0)
    return totals


@pytest.mark.asyncio
async def test_bound_tariff_first_purchase(monkeypatch, tmp_path):
    """Тарифная корзина: чек — оплаченный период, срок — с наградой."""
    from app.services import referral_purchase_service as purchase_mod

    _pin_first_purchase(monkeypatch)
    async with _referral_database(monkeypatch, tmp_path) as maker:
        async with maker() as db:
            db.add_all(
                [
                    _referral_user(1),
                    _referral_user(2, referred_by_id=1, balance_kopeks=200_000),
                    _referral_subscription(11, 1),
                    _referral_tariff(7, price=17_900),
                ]
            )
            await db.commit()
            user = await db.get(User, 2)
            referrer_end_before = (await db.get(Subscription, 11)).end_date

            panel = _RecordingPanel()
            _patch_cart_flow(monkeypatch, auto, panel=panel, mock_post_commit=False)
            captured: dict = {}
            _spy_first_purchase_hook(monkeypatch, captured)
            monkeypatch.setattr(
                'app.services.pricing_engine.pricing_engine.calculate_tariff_purchase_price',
                AsyncMock(return_value=SimpleNamespace(final_total=17_900, promo_offer_discount=0)),
            )
            # Запомнить оплаченный срок до награды: create_paid_subscription
            # берёт «сейчас» дважды, и по start_date его не восстановить точно.
            import app.database.crud.subscription as subscription_crud

            real_create = subscription_crud.create_paid_subscription
            paid_end: dict = {}

            async def spy_create(*args, **kwargs):
                created = await real_create(*args, **kwargs)
                paid_end['value'] = created.end_date
                return created

            monkeypatch.setattr(subscription_crud, 'create_paid_subscription', spy_create)

            receipt: dict = {}
            cart = {
                'cart_mode': 'tariff_purchase',
                'tariff_id': 7,
                'period_days': 90,
                # Согласованная цена выше фактической: скидка сработала после
                # оформления, и в учёт должна попасть именно списанная сумма.
                'total_price': 19_900,
                'checkout_id': 'tok-tariff-1',
            }

            result = await auto._auto_purchase_tariff(
                db,
                user,
                cart,
                bot=AsyncMock(),
                receipt=receipt,
                notify_user=False,
            )

            db.expire_all()
            after_user = await db.get(User, 2)
            subscription = (await db.execute(select(Subscription).where(Subscription.user_id == 2))).scalar_one()
            referrer_sub = await db.get(Subscription, 11)
            ledger = await _ledger(db)
            has_marker = await purchase_mod.has_first_purchase_marker(db, 2)

    assert result is True
    assert captured['referee_id'] == 2
    assert captured['subscription_id'] == subscription.id
    assert captured['duration_days'] == 90
    assert captured['paid_amount_kopeks'] == 17_900
    assert captured['source'] == 'auto_checkout_tariff'
    # Чек — явный владелец награды покупателя: отдельное №9 не отправляется.
    assert captured['notify_referee'] is False

    # Чек показывает купленный период, а не купленный + бонусный.
    assert receipt['days'] == 90
    assert receipt['renewed'] is False
    assert receipt['charged'] == 17_900
    assert receipt['bonus_days'] == 10
    # Оплаченный срок — 90 дней от старта; дата окончания уже с +10 днями.
    assert receipt['end_date'] == paid_end['value'] + timedelta(days=10)
    assert subscription.end_date == receipt['end_date']
    assert abs((referrer_sub.end_date - (referrer_end_before + timedelta(days=10))).total_seconds()) < 1

    assert has_marker is True
    assert ledger[REASON_FIRST_PURCHASE] == 10
    assert ledger[REASON_FIRST_PURCHASE_REFEREE] == 10
    assert after_user.balance_kopeks == 200_000 - 17_900

    # Награда синхронизирует обе подписки в своей сессии, затем корзина
    # создаёт панельного пользователя для новой подписки. Два фактических
    # обращения к панели по целевой подписке видят один и тот же срок с +10.
    target_calls = [call for call in panel.calls if call['subscription_id'] == subscription.id]
    assert [call['action'] for call in target_calls] == ['sync', 'create']
    assert all(call['end_date'] == subscription.end_date for call in target_calls)
    referrer_calls = [call for call in panel.calls if call['subscription_id'] == 11]
    assert [call['action'] for call in referrer_calls] == ['sync']
    assert referrer_calls[0]['end_date'] == referrer_sub.end_date
    assert len(panel.calls) == 3


@pytest.mark.asyncio
async def test_saved_cart_extend_first_purchase(monkeypatch, tmp_path):
    """Корзина продления: тот же хук, фактический срок и списание."""
    from app.services import referral_purchase_service as purchase_mod

    _pin_first_purchase(monkeypatch)
    monkeypatch.setattr(settings, 'SALES_MODE', 'classic')
    async with _referral_database(monkeypatch, tmp_path) as maker:
        async with maker() as db:
            db.add_all(
                [
                    _referral_user(1),
                    _referral_user(2, referred_by_id=1, balance_kopeks=200_000),
                    _referral_subscription(11, 1),
                    _referral_subscription(42, 2),
                ]
            )
            await db.commit()
            user = await db.get(User, 2)
            old_end = (await db.get(Subscription, 42)).end_date
            referrer_end_before = (await db.get(Subscription, 11)).end_date

            panel = _RecordingPanel()
            _patch_cart_flow(monkeypatch, auto, panel=panel, mock_post_commit=False)
            captured: dict = {}
            _spy_first_purchase_hook(monkeypatch, captured)
            monkeypatch.setattr(
                'app.services.pricing_engine.pricing_engine.calculate_renewal_price',
                AsyncMock(return_value=SimpleNamespace(final_total=19_900, original_total=19_900)),
            )

            receipt: dict = {}
            cart = {
                'cart_mode': 'extend',
                'subscription_id': 42,
                'period_days': 90,
                'total_price': 19_900,
                'checkout_id': 'tok-extend-1',
            }

            result = await auto._auto_extend_subscription(
                db,
                user,
                cart,
                bot=AsyncMock(),
                receipt=receipt,
                notify_user=False,
            )

            db.expire_all()
            after_user = await db.get(User, 2)
            subscription = await db.get(Subscription, 42)
            referrer_sub = await db.get(Subscription, 11)
            ledger = await _ledger(db)
            has_marker = await purchase_mod.has_first_purchase_marker(db, 2)

    assert result is True
    assert captured['referee_id'] == 2
    assert captured['subscription_id'] == 42
    assert captured['duration_days'] == 90
    assert captured['paid_amount_kopeks'] == 19_900
    assert captured['source'] == 'auto_checkout_extend'
    assert captured['notify_referee'] is False

    assert receipt['days'] == 90
    assert receipt['renewed'] is True
    assert receipt['charged'] == 19_900
    assert receipt['bonus_days'] == 10
    paid_end = old_end + timedelta(days=90)
    assert receipt['end_date'] == paid_end + timedelta(days=10)
    assert subscription.end_date == receipt['end_date']
    assert referrer_sub.end_date == referrer_end_before + timedelta(days=10)

    assert has_marker is True
    assert ledger[REASON_FIRST_PURCHASE] == 10
    assert ledger[REASON_FIRST_PURCHASE_REFEREE] == 10
    assert after_user.balance_kopeks == 200_000 - 19_900

    # Два фактических обращения к панели по одной подписке: награда
    # синхронизировала её в своей сессии, затем корзина продлила в панели.
    target_calls = [call for call in panel.calls if call['subscription_id'] == 42]
    assert [call['action'] for call in target_calls] == ['sync', 'update']
    assert all(call['end_date'] == subscription.end_date for call in target_calls)
    referrer_calls = [call for call in panel.calls if call['subscription_id'] == 11]
    assert [call['action'] for call in referrer_calls] == ['sync']
    assert referrer_calls[0]['end_date'] == referrer_sub.end_date
    assert len(panel.calls) == 3


def test_retry_queue_prefers_create_over_update():
    """create — предусловие update: поздний create не должен теряться."""
    from app.services.remnawave_retry_queue import RemnaWaveRetryQueue

    queue = RemnaWaveRetryQueue()
    queue.enqueue(subscription_id=42, user_id=2, action='update')
    queue.enqueue(subscription_id=42, user_id=2, action='create')

    assert queue.pending_count == 1
    assert queue._queue[0].action == 'create'


@pytest.mark.asyncio
async def test_joint_panel_failure_keeps_create_for_retry(monkeypatch, tmp_path):
    """Награда ставит update, корзина — create: очередь обязана сохранить create.

    Панель недоступна для обоих вызовов. Если в очереди останется update, то
    после восстановления панели update вернёт None (аккаунта ещё нет), и
    оплаченная подписка навсегда останется без доступа.
    """
    from app.services import remnawave_retry_queue as retry_module

    class _FailedPanel:
        async def sync_remnawave_user(self, db, subscription, **kwargs):
            await db.rollback()

        async def update_remnawave_user(self, db, subscription, **kwargs):
            await db.rollback()

        async def create_remnawave_user(self, db, subscription, **kwargs):
            await db.rollback()

    _pin_first_purchase(monkeypatch)
    queue = retry_module.remnawave_retry_queue
    queue._queue.clear()
    try:
        async with _referral_database(monkeypatch, tmp_path) as maker:
            async with maker() as db:
                db.add_all(
                    [
                        _referral_user(1),
                        _referral_user(2, referred_by_id=1, balance_kopeks=200_000),
                        _referral_subscription(11, 1),
                        _referral_tariff(7, price=17_900),
                    ]
                )
                await db.commit()
                user = await db.get(User, 2)
                _patch_cart_flow(
                    monkeypatch,
                    auto,
                    panel=_FailedPanel(),
                    mock_post_commit=False,
                    mock_retry_queue=False,
                )
                monkeypatch.setattr(
                    'app.services.pricing_engine.pricing_engine.calculate_tariff_purchase_price',
                    AsyncMock(return_value=SimpleNamespace(final_total=17_900, promo_offer_discount=0)),
                )
                receipt: dict = {}
                result = await auto._auto_purchase_tariff(
                    db,
                    user,
                    {
                        'cart_mode': 'tariff_purchase',
                        'tariff_id': 7,
                        'period_days': 90,
                        'total_price': 17_900,
                        'checkout_id': 'tok-joint-failure',
                    },
                    bot=AsyncMock(),
                    receipt=receipt,
                    notify_user=False,
                )
                referee_subscription = (
                    await db.execute(select(Subscription).where(Subscription.user_id == 2))
                ).scalar_one()
                referee_subscription_id = referee_subscription.id
                queued = {item.subscription_id: item.action for item in queue._queue}

        assert result is True
        assert queued[11] == 'update'
        assert queued[referee_subscription_id] == 'create'

        # Панель восстановилась: create проходит. update для пригласившего
        # в фейке намеренно не подтверждается и остаётся в очереди.
        recovered = MagicMock()
        recovered.is_configured = True
        recovered.create_remnawave_user = AsyncMock(return_value=object())
        recovered.update_remnawave_user = AsyncMock(return_value=None)
        monkeypatch.setattr('app.services.subscription_service.SubscriptionService', lambda: recovered)
        monkeypatch.setattr(
            'app.database.crud.subscription.get_subscription_by_id',
            AsyncMock(side_effect=lambda _db, sub_id: SimpleNamespace(id=sub_id)),
        )
        monkeypatch.setattr('app.services.remnawave_retry_queue.AsyncSessionLocal', maker)

        await queue.process_pending()

        created = [call.args[1].id for call in recovered.create_remnawave_user.await_args_list]
        assert created == [referee_subscription_id]
        assert all(item.subscription_id != referee_subscription_id for item in queue._queue)
    finally:
        queue._queue.clear()


@pytest.mark.asyncio
async def test_next_cart_survives_expired_user_after_failed_refresh(monkeypatch, tmp_path):
    """Аварийный rollback первой корзины не должен ломать следующую.

    После неудачного refresh сессия остаётся с expired user. Вторая корзина
    получала тот же объект и падала на ``user.id`` (MissingGreenlet), прерывая
    весь автообход. Перед каждой корзиной пользователь должен перечитываться.
    """
    _pin_first_purchase(monkeypatch)
    async with _referral_database(monkeypatch, tmp_path) as maker:
        async with maker() as db:
            db.add_all(
                [
                    _referral_user(2, balance_kopeks=200_000),
                    _referral_subscription(42, 2),
                    _referral_subscription(43, 2),
                ]
            )
            await db.commit()
            user = await db.get(User, 2)
            monkeypatch.setattr(settings, 'AUTO_PURCHASE_AFTER_TOPUP_ENABLED', True)
            monkeypatch.setattr(
                auto.user_cart_service,
                'get_user_cart',
                AsyncMock(return_value=None),
            )
            monkeypatch.setattr(
                auto.user_cart_service,
                'get_all_subscription_carts',
                AsyncMock(
                    return_value=[
                        {'cart_mode': 'extend', 'subscription_id': 42, 'period_days': 30, 'total_price': 1000},
                        {'cart_mode': 'extend', 'subscription_id': 43, 'period_days': 30, 'total_price': 1000},
                    ]
                ),
            )
            seen: list[tuple[int, int]] = []

            async def fake_process(process_db, process_user, cart_data, **kwargs):
                seen.append((cart_data['subscription_id'], process_user.id))
                if len(seen) == 1:
                    # Так сессию оставляет аварийный refresh: rollback
                    # экспайрит все объекты, включая user.
                    await process_db.rollback()
                return True

            monkeypatch.setattr(auto, '_process_single_cart', fake_process)

            result = await auto.auto_purchase_saved_cart_after_topup(db, user)

    assert result is True
    assert seen == [(42, 2), (43, 2)]


async def _extend_with_recording_panel(
    monkeypatch,
    tmp_path,
    panel: _RecordingPanel,
    *,
    break_reward_refresh: bool = False,
    referee_days: int = 10,
):
    """Продление с настоящим пост-коммит эффектом и панелью на границе."""

    _pin_first_purchase(monkeypatch, referee_days=referee_days)
    monkeypatch.setattr(settings, 'SALES_MODE', 'classic')
    async with _referral_database(monkeypatch, tmp_path) as maker:
        async with maker() as db:
            db.add_all(
                [
                    _referral_user(1),
                    _referral_user(2, referred_by_id=1, balance_kopeks=200_000),
                    _referral_subscription(11, 1),
                    _referral_subscription(42, 2),
                ]
            )
            await db.commit()
            user = await db.get(User, 2)
            old_end = (await db.get(Subscription, 42)).end_date
            boundary = _patch_cart_flow(monkeypatch, auto, panel=panel, mock_post_commit=False)
            if break_reward_refresh:
                # Сбой только в сессии покупателя: panel-сессия в
                # _sync_panel_after_purchase остаётся рабочей.
                real_refresh = db.refresh

                async def flaky_refresh(instance, *args, **kwargs):
                    if isinstance(instance, Subscription) and not args and not kwargs:
                        raise RuntimeError('refresh failed')
                    return await real_refresh(instance, *args, **kwargs)

                real_get = db.get

                async def flaky_get(entity, ident, **kwargs):
                    if entity is Subscription:
                        raise RuntimeError('get failed')
                    return await real_get(entity, ident, **kwargs)

                monkeypatch.setattr(db, 'refresh', flaky_refresh)
                monkeypatch.setattr(db, 'get', flaky_get)
            monkeypatch.setattr(
                'app.services.pricing_engine.pricing_engine.calculate_renewal_price',
                AsyncMock(return_value=SimpleNamespace(final_total=19_900, original_total=19_900)),
            )
            receipt: dict = {}
            result = await auto._auto_extend_subscription(
                db,
                user,
                {'cart_mode': 'extend', 'subscription_id': 42, 'period_days': 90, 'total_price': 19_900},
                bot=AsyncMock(),
                receipt=receipt,
                notify_user=False,
            )
            # Состояние читаем в свежей сессии: в break-режиме db.get для
            # Subscription намеренно сломан.
            async with maker() as fresh:
                subscription = await fresh.get(Subscription, 42)
                ledger = await _ledger(fresh)
    return SimpleNamespace(
        result=result,
        receipt=receipt,
        subscription=subscription,
        old_end=old_end,
        boundary=boundary,
        ledger=ledger,
    )


@pytest.mark.asyncio
async def test_reward_refresh_recovers_after_transient_failure(monkeypatch, tmp_path):
    """Один сбой refresh: откат и повторное чтение возвращают нормальный путь."""
    from sqlalchemy.ext.asyncio import AsyncSession

    real_refresh = AsyncSession.refresh
    failures = {'left': 1}

    async def flaky_refresh(self, instance, *args, **kwargs):
        if isinstance(instance, Subscription) and not args and not kwargs and failures['left']:
            failures['left'] -= 1
            raise RuntimeError('transient refresh failure')
        return await real_refresh(self, instance, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, 'refresh', flaky_refresh)

    panel = _RecordingPanel()
    outcome = await _extend_with_recording_panel(monkeypatch, tmp_path, panel)

    assert failures['left'] == 0
    assert outcome.result is True
    assert outcome.receipt['end_date'] == outcome.old_end + timedelta(days=100)
    assert outcome.receipt['bonus_days'] == 10
    target_calls = [call for call in panel.calls if call['subscription_id'] == 42]
    assert [call['action'] for call in target_calls] == ['sync', 'update']
    assert all(call['end_date'] == outcome.subscription.end_date for call in target_calls)


@pytest.mark.asyncio
async def test_referee_zero_reward_still_updates_buyer_panel_on_refresh_failure(monkeypatch, tmp_path):
    """referee_days=0: награда только пригласившему, панель покупателя — на корзине.

    Раньше резервная ветка считала, что награда синхронизировала покупателя, и
    пропускала панель. При нулевой награде другу это неверно, а сброс трафика
    не входит в синхронизацию награды вообще.
    """
    panel = _RecordingPanel()

    outcome = await _extend_with_recording_panel(
        monkeypatch,
        tmp_path,
        panel,
        break_reward_refresh=True,
        referee_days=0,
    )

    assert outcome.result is True
    # Покупателю награда не выдавалась: срок ровно оплаченный.
    assert outcome.receipt['end_date'] == outcome.old_end + timedelta(days=90)
    assert outcome.receipt['bonus_days'] == 0
    target_calls = [call for call in panel.calls if call['subscription_id'] == 42]
    assert [call['action'] for call in target_calls] == ['update']
    assert target_calls[0]['end_date'] == outcome.subscription.end_date
    assert target_calls[0]['reset_traffic'] is settings.RESET_TRAFFIC_ON_PAYMENT
    assert outcome.ledger[REASON_FIRST_PURCHASE] == 10
    assert outcome.ledger.get(REASON_FIRST_PURCHASE_REFEREE, 0) == 0


@pytest.mark.asyncio
async def test_reward_sync_failure_still_sends_rewarded_date_to_panel(monkeypatch, tmp_path):
    """Сбой панели в награде не оставляет корзину без правильного срока."""
    panel = _RecordingPanel()
    panel.fail_sync_for = {42}

    outcome = await _extend_with_recording_panel(monkeypatch, tmp_path, panel)

    assert outcome.result is True
    assert outcome.receipt['end_date'] == outcome.old_end + timedelta(days=100)
    target_calls = [call for call in panel.calls if call['subscription_id'] == 42]
    # Награда не смогла синхронизировать, корзина дошла до панели сама.
    assert [call['action'] for call in target_calls] == ['update']
    assert target_calls[0]['end_date'] == outcome.subscription.end_date
    outcome.boundary['enqueue'].assert_called_once_with(subscription_id=42, user_id=2, action='update')
    assert outcome.ledger[REASON_FIRST_PURCHASE] == 10
    assert outcome.ledger[REASON_FIRST_PURCHASE_REFEREE] == 10


@pytest.mark.asyncio
async def test_cart_panel_failure_keeps_purchase_and_receipt(monkeypatch, tmp_path):
    """Сбой панели в корзине не превращает оплаченную покупку в ошибку."""
    panel = _RecordingPanel()
    panel.fail_update_for = {42}

    outcome = await _extend_with_recording_panel(monkeypatch, tmp_path, panel)

    assert outcome.result is True
    assert outcome.receipt['end_date'] == outcome.old_end + timedelta(days=100)
    target_calls = [call for call in panel.calls if call['subscription_id'] == 42]
    # Награда синхронизировала, корзина упала и попросила повтор.
    assert [call['action'] for call in target_calls] == ['sync']
    outcome.boundary['enqueue'].assert_called_once_with(subscription_id=42, user_id=2, action='update')
    assert outcome.ledger[REASON_FIRST_PURCHASE] == 10


@pytest.mark.asyncio
async def test_tariff_purchase_survives_reward_hook_failure(monkeypatch, tmp_path):
    """Сбой награды не отменяет оплаченную покупку и не ставит маркер."""
    from app.services import referral_purchase_service as purchase_mod

    _pin_first_purchase(monkeypatch)
    async with _referral_database(monkeypatch, tmp_path) as maker:
        async with maker() as db:
            db.add_all(
                [
                    _referral_user(1),
                    _referral_user(2, referred_by_id=1, balance_kopeks=200_000),
                    _referral_subscription(11, 1),
                    _referral_tariff(7, price=10_000),
                ]
            )
            await db.commit()
            user = await db.get(User, 2)

            _patch_cart_flow(monkeypatch, auto)
            monkeypatch.setattr(
                purchase_mod,
                'register_first_purchase_after_purchase',
                AsyncMock(side_effect=RuntimeError('referral service is down')),
            )
            monkeypatch.setattr(
                'app.services.pricing_engine.pricing_engine.calculate_tariff_purchase_price',
                AsyncMock(return_value=SimpleNamespace(final_total=10_000, promo_offer_discount=0)),
            )

            receipt: dict = {}
            result = await auto._auto_purchase_tariff(
                db,
                user,
                {'cart_mode': 'tariff_purchase', 'tariff_id': 7, 'period_days': 90, 'total_price': 10_000},
                bot=AsyncMock(),
                receipt=receipt,
                notify_user=False,
            )

            db.expire_all()
            subscription = (await db.execute(select(Subscription).where(Subscription.user_id == 2))).scalar_one()
            has_marker = await purchase_mod.has_first_purchase_marker(db, 2)

    assert result is True
    assert receipt['days'] == 90 and receipt['charged'] == 10_000
    # Покупка состоялась без награды: ровно оплаченный период.
    assert abs((subscription.end_date - (subscription.start_date + timedelta(days=90))).total_seconds()) <= 2
    assert has_marker is False


@pytest.mark.asyncio
async def test_extend_insufficient_balance_grants_no_reward(monkeypatch, tmp_path):
    """Неудачная покупка не ставит маркер и не выдаёт дни."""
    from app.services import referral_purchase_service as purchase_mod

    _pin_first_purchase(monkeypatch)
    monkeypatch.setattr(settings, 'SALES_MODE', 'classic')
    async with _referral_database(monkeypatch, tmp_path) as maker:
        async with maker() as db:
            db.add_all(
                [
                    _referral_user(1),
                    _referral_user(2, referred_by_id=1, balance_kopeks=100),
                    _referral_subscription(11, 1),
                    _referral_subscription(42, 2),
                ]
            )
            await db.commit()
            user = await db.get(User, 2)

            _patch_cart_flow(monkeypatch, auto)
            monkeypatch.setattr(
                'app.services.pricing_engine.pricing_engine.calculate_renewal_price',
                AsyncMock(return_value=SimpleNamespace(final_total=19_900, original_total=19_900)),
            )

            receipt: dict = {}
            result = await auto._auto_extend_subscription(
                db,
                user,
                {'cart_mode': 'extend', 'subscription_id': 42, 'period_days': 90, 'total_price': 19_900},
                bot=AsyncMock(),
                receipt=receipt,
                notify_user=False,
            )

            db.expire_all()
            has_marker = await purchase_mod.has_first_purchase_marker(db, 2)
            ledger = await _ledger(db)

    assert result is False
    assert receipt == {}
    assert has_marker is False
    assert ledger == {}


@pytest.mark.asyncio
async def test_first_purchase_hook_forwards_referee_notice_owner(monkeypatch):
    """Владелец чека задаётся вызовом, а не настройкой: без чека №9 остаётся."""
    from app.services import referral_purchase_service as purchase_mod

    captured: dict = {}

    async def fake_hook(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(purchase_mod, 'register_first_purchase_after_purchase', fake_hook)

    await auto._register_first_purchase_reward(
        referee_id=2,
        subscription_id=42,
        duration_days=90,
        paid_amount_kopeks=19_900,
        source='unit',
        bot=None,
        notify_referee=False,
    )

    assert captured['referee_id'] == 2
    assert captured['notify_referee'] is False


@pytest.mark.asyncio
async def test_legacy_generic_cart_receipt_gets_actual_referee_bonus(monkeypatch):
    """Маршрут без cart_mode: покупка идёт через subscription_purchase_service."""
    from datetime import UTC, datetime

    end_date = datetime(2027, 3, 25, tzinfo=UTC)
    subscription = SimpleNamespace(id=42, end_date=end_date, tariff_id=None)
    submit = AsyncMock(
        return_value={
            'subscription': subscription,
            'transaction': None,
            'was_trial_conversion': False,
            'first_purchase_result': SimpleNamespace(
                status='rewarded',
                referee_days=10,
                referrer_days=10,
                referee_subscription_id=42,
                referrer_subscription_id=11,
            ),
        }
    )
    prepared = SimpleNamespace(
        pricing=SimpleNamespace(final_total=19_900, base_original_total=19_900),
        selection=SimpleNamespace(period=SimpleNamespace(days=90)),
        service=SimpleNamespace(submit_purchase=submit),
        context=SimpleNamespace(subscription=None),
    )

    monkeypatch.setattr(auto, '_prepare_auto_purchase', AsyncMock(return_value=prepared))
    monkeypatch.setattr(auto, '_delete_cart_for_subscription', AsyncMock(return_value=True))
    monkeypatch.setattr(auto, 'clear_subscription_checkout_draft', AsyncMock(return_value=None))
    monkeypatch.setattr('app.cabinet.routes.websocket.notify_user_subscription_activated', AsyncMock())
    monkeypatch.setattr('app.cabinet.routes.websocket.notify_user_subscription_renewed', AsyncMock())

    user = SimpleNamespace(id=2, balance_kopeks=200_000, telegram_id=None, language='ru')
    receipt: dict = {}

    result = await auto._process_legacy_generic_cart(
        AsyncMock(),
        user,
        {'subscription_id': 42, 'period_days': 90},
        bot=None,
        receipt=receipt,
    )

    assert result is True
    assert receipt['bonus_days'] == 10
    assert receipt['end_date'] is end_date
    submit.assert_awaited_once()
    assert submit.await_args.kwargs['notify_referee'] is False


def _legacy_purchase_pricing():
    traffic = PurchaseTrafficConfig(
        selectable=False,
        mode='fixed',
        options=[],
        default_value=0,
        current_value=0,
    )
    servers = PurchaseServersConfig(
        options=[],
        min_selectable=0,
        max_selectable=0,
        default_selection=[],
    )
    devices = PurchaseDevicesConfig(
        minimum=1,
        maximum=5,
        default=1,
        current=1,
        price_per_device=0,
        discounted_price_per_device=0,
        price_label='0 ₽',
    )
    period = PurchasePeriodConfig(
        id='days:30',
        days=30,
        months=1,
        label='30 дней',
        base_price=100_000,
        base_price_label='1000 ₽',
        base_price_original=100_000,
        base_price_original_label=None,
        discount_percent=0,
        per_month_price=100_000,
        per_month_price_label='1000 ₽',
        traffic=traffic,
        servers=servers,
        devices=devices,
    )
    selection = PurchaseSelection(period=period, traffic_value=0, servers=[], devices=1)
    pricing = PurchasePricingResult(
        selection=selection,
        server_ids=[],
        server_prices_for_period=[],
        base_original_total=100_000,
        discounted_total=100_000,
        promo_discount_value=0,
        promo_discount_percent=0,
        final_total=100_000,
        months=1,
        details={},
    )
    return pricing, period


@pytest.mark.asyncio
async def test_legacy_cart_real_submit_survives_refresh_failure_with_receipt(monkeypatch, tmp_path):
    """Реальный submit_purchase: сбой refresh после награды не отменяет чек.

    Награда уже закоммичена отдельной сессией. Резервный результат обязан
    собрать оплаченный срок + фактические дни награды из скаляров, не читая
    expired ORM и не прибавляя бонус второй раз.
    """
    from app.services import (
        referral_purchase_service as purchase_mod,
        subscription_purchase_service as purchase_service_module,
    )

    _pin_first_purchase(monkeypatch)
    pricing, period = _legacy_purchase_pricing()
    state = {'after_reward': False}

    async with _referral_database(monkeypatch, tmp_path) as maker:
        async with maker() as db:
            db.add_all(
                [
                    _referral_user(1),
                    _referral_user(2, referred_by_id=1, balance_kopeks=200_000),
                    _referral_subscription(11, 1),
                ]
            )
            await db.commit()
            user = await db.get(User, 2)
            context = PurchaseOptionsContext(
                user=user,
                subscription=None,
                currency='RUB',
                balance_kopeks=user.balance_kopeks,
                periods=[period],
                default_period=period,
                period_map={'days:30': period},
                server_uuid_to_id={},
                payload={},
            )
            prepared = SimpleNamespace(
                pricing=pricing,
                selection=pricing.selection,
                service=purchase_service_module.purchase_service,
                context=context,
            )
            captured_result: dict = {}
            real_submit = purchase_service_module.purchase_service.submit_purchase

            async def submit_spy(*args, **kwargs):
                result = await real_submit(*args, **kwargs)
                captured_result['value'] = result
                return result

            monkeypatch.setattr(purchase_service_module.purchase_service, 'submit_purchase', submit_spy)
            monkeypatch.setattr(auto, '_prepare_auto_purchase', AsyncMock(return_value=prepared))
            monkeypatch.setattr(purchase_service_module, 'SubscriptionService', _PanelStub)
            monkeypatch.setattr(purchase_mod, '_post_commit_effects', AsyncMock(return_value=None))
            monkeypatch.setattr(purchase_mod, '_schedule_first_purchase_device_recording', MagicMock())
            monkeypatch.setattr(auto, '_delete_cart_for_subscription', AsyncMock(return_value=True))
            monkeypatch.setattr(auto, 'clear_subscription_checkout_draft', AsyncMock(return_value=None))
            monkeypatch.setattr('app.cabinet.routes.websocket.notify_user_subscription_activated', AsyncMock())
            monkeypatch.setattr('app.cabinet.routes.websocket.notify_user_subscription_renewed', AsyncMock())

            real_hook = purchase_mod.register_first_purchase_after_purchase

            async def hook(**kwargs):
                result = await real_hook(**kwargs)
                state['after_reward'] = True
                return result

            monkeypatch.setattr(purchase_mod, 'register_first_purchase_after_purchase', hook)

            real_refresh = db.refresh

            async def flaky_refresh(instance, *args, **kwargs):
                if state['after_reward'] and isinstance(instance, (User, Subscription)) and not args and not kwargs:
                    raise RuntimeError('refresh failed after reward')
                return await real_refresh(instance, *args, **kwargs)

            monkeypatch.setattr(db, 'refresh', flaky_refresh)

            receipt: dict = {}
            result = await auto._process_legacy_generic_cart(
                db,
                user,
                {'period_days': 30, 'total_price': 100_000},
                bot=None,
                receipt=receipt,
            )

        async with maker() as fresh:
            subscription = (await fresh.execute(select(Subscription).where(Subscription.user_id == 2))).scalar_one()
            ledger = await _ledger(fresh)

    assert result is True
    assert state['after_reward'] is True
    assert captured_result['value']['receipt_fallback']['subscription_id'] == subscription.id
    assert captured_result['value']['receipt_fallback']['end_date'] == subscription.end_date
    assert captured_result['value']['subscription'] is None
    assert receipt['days'] == 30
    assert receipt['renewed'] is False
    assert receipt['charged'] == 100_000
    assert receipt['bonus_days'] == 10
    # Чек собран из скаляров и совпадает с фактическим сроком: оплата +10,
    # без повторного прибавления награды.
    assert receipt['end_date'] == subscription.end_date
    assert abs((subscription.end_date - subscription.start_date) - timedelta(days=40)).total_seconds() < 5
    assert ledger[REASON_FIRST_PURCHASE] == 10
    assert ledger[REASON_FIRST_PURCHASE_REFEREE] == 10
