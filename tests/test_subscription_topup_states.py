"""Single-tariff subscription menu hides «Пополнить» during a free trial."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.config import settings
from app.keyboards.inline import get_subscription_keyboard


TOPUP_ICON = '5258500422393415126'


def _patch_single_tariff(monkeypatch):
    settings_cls = type(settings)
    monkeypatch.setattr(settings_cls, 'is_multi_tariff_enabled', lambda self: False)
    monkeypatch.setattr(settings_cls, 'is_tariffs_mode', lambda self: True)
    monkeypatch.setattr(settings_cls, 'is_subscription_revoke_enabled', lambda self: False)
    monkeypatch.setattr(settings_cls, 'is_happ_download_button_enabled', lambda self: False)
    monkeypatch.setattr(settings_cls, 'is_devices_selection_enabled', lambda self: True)
    monkeypatch.setattr(settings_cls, 'is_traffic_topup_enabled', lambda self: False)
    monkeypatch.setattr(settings_cls, 'is_traffic_topup_blocked', lambda self: True)


def _subscription(
    *,
    status: str = 'active',
    is_trial: bool = False,
    tariff_id: int | None = 5,
    is_daily: bool = False,
    autopay_enabled: bool = False,
    is_daily_paused: bool = False,
):
    tariff = None
    if tariff_id is not None:
        tariff = SimpleNamespace(
            id=tariff_id,
            name='Тест',
            is_daily=is_daily,
            is_free=False,
            device_limit=1,
            can_topup_traffic=lambda: False,
        )
    return SimpleNamespace(
        id=7,
        status=status,
        actual_status=status,
        is_trial=is_trial,
        is_active=status == 'active',
        end_date=datetime.now(UTC) + timedelta(days=10),
        traffic_limit_gb=12 if not is_trial else 0,
        traffic_used_gb=0.0,
        device_limit=1,
        autopay_enabled=autopay_enabled,
        is_daily_paused=is_daily_paused,
        tariff_id=tariff_id,
        tariff=tariff,
        connected_squads=[],
        last_revoke_at=None,
    )


def _keyboard(sub, *, is_trial: bool = False, devices_over_limit: bool = False):
    return get_subscription_keyboard(
        'ru',
        has_subscription=True,
        is_trial=is_trial,
        subscription=sub,
        devices_over_limit=devices_over_limit,
    )


def _callbacks(markup) -> list[str]:
    return [button.callback_data for row in markup.inline_keyboard for button in row if button.callback_data]


def _rows(markup) -> list[list[str]]:
    return [[button.callback_data for button in row if button.callback_data] for row in markup.inline_keyboard]


def _topup_button(markup):
    return next(button for row in markup.inline_keyboard for button in row if button.callback_data == 'balance_topup')


def test_active_tariff_keeps_devices_and_topup_row(monkeypatch):
    _patch_single_tariff(monkeypatch)
    markup = _keyboard(_subscription())

    callbacks = _callbacks(markup)
    assert callbacks.count('balance_topup') == 1
    assert ['subscription_manage_devices', 'balance_topup'] in _rows(markup)


def test_active_trial_hides_topup(monkeypatch):
    _patch_single_tariff(monkeypatch)
    markup = _keyboard(_subscription(status='active', is_trial=True), is_trial=True)

    callbacks = _callbacks(markup)
    assert 'balance_topup' not in callbacks
    assert 'subscription_upgrade' in callbacks
    assert 'subscription_manage_devices' not in callbacks


def test_expired_trial_keeps_topup(monkeypatch):
    _patch_single_tariff(monkeypatch)
    markup = _keyboard(_subscription(status='expired', is_trial=True), is_trial=True)
    assert _topup_button(markup).text == 'Пополнить'
    assert _topup_button(markup).icon_custom_emoji_id == TOPUP_ICON


def test_daily_tariff_keeps_pause_and_topup(monkeypatch):
    _patch_single_tariff(monkeypatch)
    markup = _keyboard(_subscription(status='limited', tariff_id=6, is_daily=True))

    callbacks = _callbacks(markup)
    assert callbacks.count('balance_topup') == 1
    assert 'toggle_daily_subscription_pause' in callbacks
    assert ['subscription_manage_devices', 'balance_topup'] in _rows(markup)


def test_legacy_subscription_keeps_tariff_switch_and_gets_topup(monkeypatch):
    _patch_single_tariff(monkeypatch)
    markup = _keyboard(_subscription(tariff_id=None))

    callbacks = _callbacks(markup)
    assert callbacks.count('balance_topup') == 1
    assert 'tariff_switch' in callbacks
    assert ['subscription_manage_devices', 'balance_topup'] in _rows(markup)


@pytest.mark.parametrize('status', ['expired', 'disabled'])
def test_inactive_subscription_without_device_overrun_gets_separate_topup(monkeypatch, status):
    _patch_single_tariff(monkeypatch)
    markup = _keyboard(_subscription(status=status), devices_over_limit=False)

    callbacks = _callbacks(markup)
    assert callbacks.count('balance_topup') == 1
    assert 'subscription_manage_devices' not in callbacks
    assert ['balance_topup'] in _rows(markup)


@pytest.mark.parametrize('status', ['expired', 'disabled'])
def test_inactive_subscription_with_device_overrun_gets_topup_in_devices_row(monkeypatch, status):
    _patch_single_tariff(monkeypatch)
    markup = _keyboard(_subscription(status=status), devices_over_limit=True)

    callbacks = _callbacks(markup)
    assert callbacks.count('balance_topup') == 1
    assert ['subscription_manage_devices', 'balance_topup'] in _rows(markup)


def test_inactive_subscription_keeps_bound_autopay_off_and_single_topup(monkeypatch):
    _patch_single_tariff(monkeypatch)
    markup = _keyboard(_subscription(status='expired', autopay_enabled=True), devices_over_limit=False)

    callbacks = _callbacks(markup)
    assert callbacks.count('balance_topup') == 1
    assert callbacks.count('subscription_autopay') == 1
    assert ['balance_topup'] in _rows(markup)


def test_no_subscription_screen_is_unchanged(monkeypatch):
    _patch_single_tariff(monkeypatch)
    for show_trial in (False, True):
        markup = get_subscription_keyboard('ru', has_subscription=False, show_trial=show_trial)
        callbacks = _callbacks(markup)
        assert 'balance_topup' not in callbacks
        assert 'subscription_buy' in callbacks
        assert ('trial_activate_menu' in callbacks) is show_trial
