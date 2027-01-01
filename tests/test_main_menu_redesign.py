from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.config import settings
from app.keyboards.inline import get_main_menu_keyboard, get_main_menu_keyboard_async, get_subscription_keyboard
from app.localization.texts import get_texts
from app.services.support_settings_service import SupportSettingsService
from app.utils.rich_menu import build_main_menu_rich_html


def _prepare_menu(monkeypatch):
    for name, value in (
        ('MENU_LAYOUT_ENABLED', False),
        ('MAIN_MENU_MODE', 'default'),
        ('TRIAL_DURATION_DAYS', 0),
        ('SIMPLE_SUBSCRIPTION_ENABLED', False),
        ('CONTESTS_ENABLED', False),
        ('CONTESTS_BUTTON_VISIBLE', False),
        ('ACTIVATE_BUTTON_VISIBLE', False),
        ('REFERRAL_PROGRAM_ENABLED', False),
        ('LANGUAGE_SELECTION_ENABLED', False),
        ('PREMIUM_TRAFFIC_ENABLED', False),
        ('TRAFFIC_SELECTION_MODE', 'selectable'),
        ('TRAFFIC_TOPUP_ENABLED', False),
        ('BUY_TRAFFIC_BUTTON_VISIBLE', False),
    ):
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(SupportSettingsService, 'is_support_menu_enabled', lambda: True)


def _callbacks(keyboard):
    return [[button.callback_data for button in row] for row in keyboard.inline_keyboard]


@pytest.mark.parametrize(
    ('referrer', 'campaign', 'label'),
    [
        (None, None, '3 дня'),
        (1, None, '6 дней'),
        (None, 14, '14 дней'),
        (None, 1, '1 день'),
        (None, 2, '2 дня'),
        (None, 11, '11 дней'),
        (None, 21, '21 день'),
    ],
)
async def test_trial_welcome(monkeypatch, referrer, campaign, label):
    from app.handlers.menu import get_main_menu_text

    _prepare_menu(monkeypatch)
    for key, value in {
        'TRIAL_DURATION_DAYS': 5,
        'TRIAL_DISABLED_FOR': 'none',
        'TRIAL_ACTIVATION_PRICE': 0,
        'REFERRAL_PROGRAM_ENABLED': True,
        'REFERRAL_REWARD_SCHEME': 'days_only',
        'REFERRAL_TRIAL_BONUS_DAYS': 3,
        'SALES_MODE': 'tariffs',
        'PREMIUM_TRAFFIC_ENABLED': True,
    }.items():
        monkeypatch.setattr(settings, key, value)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    tariff = SimpleNamespace(
        trial_duration_days=3,
        traffic_limit_gb=12,
        device_limit=1,
        allowed_squads=['white'],
        server_traffic_limits={'white': {'traffic_limit_gb': 3}, 'other': 7},
    )
    monkeypatch.setattr('app.database.crud.tariff.get_trial_tariff', AsyncMock(return_value=tariff))
    monkeypatch.setattr(
        'app.services.campaign_service.get_registered_campaign_trial_days', AsyncMock(return_value=campaign)
    )
    user = SimpleNamespace(
        id=8,
        subscription=None,
        subscriptions=[],
        balance_kopeks=0,
        referred_by_id=referrer,
        auth_type='telegram',
        is_trial_already_used=lambda: False,
    )
    db = AsyncMock()
    keyboard = await get_main_menu_keyboard_async(db, user=user)
    assert _callbacks(keyboard) == [['trial_activate_menu'], ['menu_buy'], ['menu_referrals'], ['menu_support']]
    trial, buy = [row[0] for row in keyboard.inline_keyboard[:2]]
    assert trial.text == f'Попробовать бесплатно — {label}'
    assert trial.icon_custom_emoji_id == '5084923566848213749' and trial.style == 'primary'
    assert buy.text == 'Купить подписку' and buy.icon_custom_emoji_id == '5258466217273871977'
    for render in (build_main_menu_rich_html, get_main_menu_text):
        body = await render(user, get_texts('ru'), db)
        assert 'Добро пожаловать в Asteria!' in body and label in body and 'Баланс' not in body
        assert 'Трафик: 12 ГБ' in body and 'Белые списки: 3 ГБ из 12 ГБ' in body and 'Устройств: 1' in body
        assert all(
            icon in body
            for icon in ('5206508932742269444', '5116444615301399317', '5449444442056441600', '5237868881267153432')
        )
    tariff.traffic_limit_gb = 15
    tariff.server_traffic_limits = {}
    body = await build_main_menu_rich_html(user, get_texts('ru'), db)
    assert 'Трафик: 15 ГБ' in body and 'Белые списки' not in body


async def test_trial_purchase_navigation(monkeypatch):
    from app.handlers.subscription import purchase, tariff_purchase

    _prepare_menu(monkeypatch)
    monkeypatch.setattr(settings, 'SALES_MODE', 'tariffs')
    monkeypatch.setattr(settings, 'TRIAL_DURATION_DAYS', 3)
    monkeypatch.setattr(settings, 'TRIAL_DISABLED_FOR', 'none')
    monkeypatch.setattr(settings, 'TRIAL_ACTIVATION_PRICE', 0)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    menu = AsyncMock()
    tariffs = AsyncMock()
    monkeypatch.setattr('app.handlers.menu.show_main_menu', menu)
    monkeypatch.setattr(purchase, '_classic_days_are_available', AsyncMock(return_value=False))
    monkeypatch.setattr(tariff_purchase, 'show_tariffs_list', tariffs)
    user = SimpleNamespace(language='ru', subscription=None, auth_type='telegram', is_trial_already_used=lambda: False)
    db = AsyncMock()
    callback = AsyncMock(data='menu_subscription')
    await purchase.show_subscription_info(callback, user, db)
    menu.assert_awaited_once_with(callback, user, db)
    user.subscription = SimpleNamespace(is_trial=True, actual_status='trial')
    keyboard = get_main_menu_keyboard(has_active_subscription=True, subscription=user.subscription)
    assert _callbacks(keyboard)[1] == ['menu_subscription', 'menu_buy']
    assert keyboard.inline_keyboard[1][1].icon_custom_emoji_id == '5258466217273871977'
    callback.data = keyboard.inline_keyboard[1][1].callback_data
    await purchase.start_subscription_purchase(callback, AsyncMock(), user, db)
    assert tariffs.await_args.kwargs['back_callback'] == 'back_to_menu'


def test_main_menu_has_connect_subscription_extend_and_support_rows(monkeypatch):
    """The customer menu keeps its four primary actions in the agreed row layout."""
    _prepare_menu(monkeypatch)

    keyboard = get_main_menu_keyboard(language='ru', has_active_subscription=True, subscription_is_active=True)

    assert _callbacks(keyboard)[:3] == [
        ['subscription_connect'],
        ['menu_subscription', 'main_menu_subscription_extend'],
        ['menu_support'],
    ]
    assert [[button.text for button in row] for row in keyboard.inline_keyboard[:3]] == [
        ['Подключиться'],
        ['Подписка', 'Продлить'],
        ['Техподдержка'],
    ]
    assert all('menu_balance' not in row for row in _callbacks(keyboard))
    assert all('balance_topup' not in row for row in _callbacks(keyboard))


def test_main_menu_keeps_admin_panel_separate(monkeypatch):
    """The redesigned customer rows must not remove or relocate the admin entry."""
    _prepare_menu(monkeypatch)

    keyboard = get_main_menu_keyboard(
        language='ru', is_admin=True, has_active_subscription=True, subscription_is_active=True
    )

    assert _callbacks(keyboard)[-1] == ['admin_panel']


def test_main_menu_does_not_offer_purchase_or_trial(monkeypatch):
    """Purchase and trial moved off the main screen into the subscription screen."""
    _prepare_menu(monkeypatch)
    monkeypatch.setattr(settings, 'TRIAL_DURATION_DAYS', 7)
    keyboard = get_main_menu_keyboard(language='ru')

    callbacks = [button.callback_data for row in keyboard.inline_keyboard for button in row]
    assert 'menu_trial' not in callbacks
    assert 'menu_buy' not in callbacks


def test_subscription_screen_without_subscription_offers_trial_and_purchase():
    """A new customer must still reach purchase and trial, now through the subscription screen."""
    keyboard = get_subscription_keyboard('ru', has_subscription=False, show_trial=True)

    callbacks = [button.callback_data for row in keyboard.inline_keyboard for button in row]
    assert 'trial_activate_menu' in callbacks
    assert 'subscription_buy' in callbacks


def test_subscription_screen_hides_trial_when_not_eligible():
    keyboard = get_subscription_keyboard('ru', has_subscription=False, show_trial=False)

    callbacks = [button.callback_data for row in keyboard.inline_keyboard for button in row]
    assert 'trial_activate_menu' not in callbacks
    assert 'subscription_buy' in callbacks


def test_subscription_buy_button_uses_its_own_icon():
    keyboard = get_subscription_keyboard('ru', has_subscription=False, show_trial=False)

    buy = next(
        button for row in keyboard.inline_keyboard for button in row if button.callback_data == 'subscription_buy'
    )

    assert buy.text == 'Купить подписку'
    assert buy.icon_custom_emoji_id == '5123359615727174427'


def test_trial_subscription_buy_button_is_primary_with_renew_icon(monkeypatch):
    """На триале «Купить подписку» — главное действие, как «Продлить» у платного."""
    from types import SimpleNamespace

    monkeypatch.setattr(type(settings), 'is_subscription_revoke_enabled', lambda self: True)
    monkeypatch.setattr(type(settings), 'is_tariffs_mode', lambda self: False)
    sub = SimpleNamespace(
        id=1,
        tariff=None,
        tariff_id=None,
        status='trial',
        actual_status='trial',
        traffic_limit_gb=0,
        end_date=None,
        is_daily_paused=False,
        is_trial=True,
    )

    keyboard = get_subscription_keyboard('ru', has_subscription=True, is_trial=True, subscription=sub)
    buy = next(
        button for row in keyboard.inline_keyboard for button in row if button.callback_data == 'subscription_upgrade'
    )

    assert buy.text == 'Купить подписку'
    assert buy.style == 'primary'
    assert buy.icon_custom_emoji_id == '5334552404736104314'


def test_main_menu_extend_button_has_own_icon_without_style(monkeypatch):
    from types import SimpleNamespace

    _prepare_menu(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_subscription_revoke_enabled', lambda self: True)
    monkeypatch.setattr(type(settings), 'is_tariffs_mode', lambda self: False)
    sub = SimpleNamespace(
        id=1,
        tariff=None,
        tariff_id=None,
        status='active',
        actual_status='active',
        traffic_limit_gb=0,
        end_date=None,
        is_daily_paused=False,
    )

    main_keyboard = get_main_menu_keyboard(language='ru', has_active_subscription=True, subscription_is_active=True)
    main_extend = next(
        button
        for row in main_keyboard.inline_keyboard
        for button in row
        if button.callback_data == 'main_menu_subscription_extend'
    )
    subscription_keyboard = get_subscription_keyboard('ru', has_subscription=True, subscription=sub)
    subscription_extend = next(
        button
        for row in subscription_keyboard.inline_keyboard
        for button in row
        if button.callback_data == 'subscription_extend'
    )

    assert main_extend.text == 'Продлить'
    assert main_extend.icon_custom_emoji_id == '5258466217273871977'
    assert subscription_extend.icon_custom_emoji_id == '5334552404736104314'
    assert main_extend.style is None
    assert main_extend.url is None
    assert main_extend.web_app is None
    assert subscription_extend.text == 'Продлить подписку'
    assert subscription_extend.style == 'primary'


def test_subscription_screen_hides_gift_and_tariff_tab_and_exposes_extracted_items(monkeypatch):
    """Промокод скрыт; управление устройствами и перевыпуск остаются."""
    from types import SimpleNamespace

    monkeypatch.setattr(settings, 'SUBSCRIPTION_REVOKE_ENABLED', True, raising=False)
    monkeypatch.setattr(type(settings), 'is_subscription_revoke_enabled', lambda self: True)
    sub = SimpleNamespace(
        id=1,
        tariff=None,
        tariff_id=None,
        status='active',
        actual_status='active',
        traffic_limit_gb=0,
        end_date=None,
        is_daily_paused=False,
    )

    keyboard = get_subscription_keyboard('ru', has_subscription=True, subscription=sub, gift_enabled=True)
    callbacks = [button.callback_data for row in keyboard.inline_keyboard for button in row]

    assert 'subscription_gift' not in callbacks
    assert 'instant_switch' not in callbacks
    assert 'subscription_connect' not in callbacks
    assert 'menu_promocode' not in callbacks
    for expected in ('subscription_manage_devices', 'subscription_revoke'):
        assert expected in callbacks


def test_connect_without_subscription_leads_to_subscription_screen(monkeypatch):
    """Без подписки подключаться не к чему: кнопка ведёт туда, где можно купить или взять пробный период."""
    _prepare_menu(monkeypatch)

    keyboard = get_main_menu_keyboard(language='ru', has_active_subscription=False)

    assert _callbacks(keyboard)[0] == ['menu_subscription']


@pytest.mark.parametrize('trial', [True, False])
@pytest.mark.parametrize('enabled', [True, False])
def test_subscription_screen_uses_short_labels_and_row_layout(monkeypatch, trial, enabled):
    from types import SimpleNamespace

    monkeypatch.setattr(type(settings), 'is_subscription_revoke_enabled', lambda self: True)
    # Без режима тарифов подписка без тарифа не считается «старой» и получает «Продлить».
    monkeypatch.setattr(type(settings), 'is_tariffs_mode', lambda self: False)
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(type(settings), 'is_adblock_dns_enabled', lambda self: True)
    monkeypatch.setattr(type(settings), 'is_subscription_proxy_enabled', lambda self: True)
    sub = SimpleNamespace(
        id=1,
        tariff=None,
        tariff_id=None,
        status='active',
        actual_status='trial' if trial else 'active',
        adblock_dns_enabled=enabled,
        traffic_limit_gb=0,
        end_date=None,
        is_daily_paused=False,
    )

    keyboard = get_subscription_keyboard('ru', has_subscription=True, subscription=sub, is_trial=trial)
    rows = [[(button.text, button.callback_data) for button in row] for row in keyboard.inline_keyboard]

    if trial:
        assert rows[0][0][1] == 'subscription_upgrade'
    else:
        assert rows[0] == [('Продлить подписку', 'subscription_extend')]
        assert rows[1] == [('Устройства', 'subscription_manage_devices'), ('Пополнить', 'balance_topup')]
    label = 'Реклама отключена' if enabled else 'Отключить рекламу'
    assert rows[-2] == [('Перевыпустить', 'subscription_revoke'), (label, 'sub_adblock')]
    assert keyboard.inline_keyboard[-2][-1].style is None
    assert rows[-1][0][1] == 'back_to_menu'


def test_before_trial_preserves_welcome_and_separate_purchase_screen(monkeypatch):
    _prepare_menu(monkeypatch)
    welcome = get_main_menu_keyboard(trial_available=True, trial_days=3)
    assert all('menu_promocode' not in row for row in _callbacks(welcome))
    rows = _callbacks(get_subscription_keyboard(show_trial=True))
    assert ['menu_promocode'] in rows
    assert ['trial_activate_menu'] in rows
    assert all('sub_adblock' not in row for row in rows)


def test_link_setting_and_proxy_guard(monkeypatch):
    from app.utils.subscription_utils import get_display_subscription_link

    assert type(settings).normalize_connect_button_mode('Link') == 'link'
    _prepare_menu(monkeypatch)
    monkeypatch.setattr(settings, 'CONNECT_BUTTON_MODE', 'link')
    monkeypatch.setattr(settings, 'SUBSCRIPTION_PROXY_HOSTS', 'proxy.example')
    monkeypatch.setattr(settings, 'SUBSCRIPTION_PROXY_UPSTREAM', 'http://internal')
    for url in (None, 'https://proxy.example.invalid/test', 'http://internal/test', 'happ://test'):
        sub = SimpleNamespace(subscription_url=url)
        assert get_display_subscription_link(sub) is None
        button = get_main_menu_keyboard(has_active_subscription=True, subscription=sub).inline_keyboard[0][0]
        assert button.url is None
        assert button.callback_data == 'subscription_connect'


@pytest.mark.parametrize('trial', [False, True])
def test_link_connect_uses_personal_proxy_url_at_each_stage(monkeypatch, trial):
    from app.handlers.subscription.purchase import _build_trial_success_keyboard
    from app.handlers.subscription.revoke import _build_revoke_success_keyboard
    from app.services.remnawave_webhook_service import RemnaWaveWebhookService

    _prepare_menu(monkeypatch)
    monkeypatch.setattr(settings, 'CONNECT_BUTTON_MODE', 'link')
    monkeypatch.setattr(settings, 'SUBSCRIPTION_PROXY_HOSTS', 'proxy.example')
    monkeypatch.setattr(settings, 'SUBSCRIPTION_PROXY_UPSTREAM', 'http://internal')
    monkeypatch.setattr(type(settings), 'is_multi_tariff_enabled', lambda self: False)
    url = 'https://proxy.example/sub/test?x=1'
    sub = SimpleNamespace(subscription_url=url, is_trial=trial, is_active=True)
    menu = get_main_menu_keyboard(has_active_subscription=True, subscription=sub)
    assert menu.inline_keyboard[0][0].url == url
    for keyboard in (
        menu,
        _build_trial_success_keyboard(get_texts('ru'), url, 'link'),
        _build_revoke_success_keyboard('ru', url),
        RemnaWaveWebhookService._get_connect_keyboard(None, SimpleNamespace(language='ru'), sub),
    ):
        connect = keyboard.inline_keyboard[0][0]
        assert connect.url == url
        assert connect.callback_data is None
        assert connect.web_app is None


def test_subscription_topup_button_copies_main_menu_design(monkeypatch):
    """В меню «Подписка» кнопка «Пополнить» сохраняет прежний дизайн и заменяет автоплатёж."""
    from types import SimpleNamespace

    _prepare_menu(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_subscription_revoke_enabled', lambda self: True)
    monkeypatch.setattr(type(settings), 'is_tariffs_mode', lambda self: False)
    sub = SimpleNamespace(
        id=1,
        tariff=None,
        tariff_id=None,
        status='active',
        actual_status='active',
        traffic_limit_gb=0,
        end_date=None,
        is_daily_paused=False,
    )

    subscription_keyboard = get_subscription_keyboard('ru', has_subscription=True, subscription=sub)
    subscription_topup = next(
        button
        for row in subscription_keyboard.inline_keyboard
        for button in row
        if button.callback_data == 'balance_topup'
    )

    assert subscription_topup.text == 'Пополнить'
    assert subscription_topup.callback_data == 'balance_topup'
    assert subscription_topup.icon_custom_emoji_id == '5258500422393415126'
    assert 'subscription_autopay' not in [
        button.callback_data for row in subscription_keyboard.inline_keyboard for button in row
    ]
