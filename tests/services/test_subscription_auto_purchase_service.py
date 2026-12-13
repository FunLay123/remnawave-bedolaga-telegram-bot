from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.models import TransactionType, User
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

        async def submit_purchase(self, db, prepared_context, pricing):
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
