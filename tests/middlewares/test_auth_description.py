"""Логи фонового обновления описания панельного аккаунта из middleware.

Удалённый из панели пользователь — штатная ситуация: подписка в боте
продолжает жить, а middleware лишь синхронизирует описание профиля. Такой
подтверждённый ответ панели не должен выглядеть в логах ошибкой со стектрейсом,
но любой другой ответ (чужой 404, сетевой сбой) обязан сохранить диагностику.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.external.remnawave_api import RemnaWaveAPIError


def _install_api(monkeypatch, api) -> None:
    from app.middlewares import auth

    class _ApiContext:
        async def __aenter__(self):
            return api

        async def __aexit__(self, exc_type, exc, tb):
            return False

    service = SimpleNamespace(get_api_client=lambda: _ApiContext())
    monkeypatch.setattr(auth, 'RemnaWaveService', lambda: service)


@pytest.mark.asyncio
async def test_confirmed_user_not_found_logs_info_without_traceback(monkeypatch):
    from app.middlewares import auth

    error = RemnaWaveAPIError('User not found', 404, {'errorCode': 'A025'})
    api = SimpleNamespace(update_user=AsyncMock(side_effect=error))
    _install_api(monkeypatch, api)
    logger = MagicMock()
    monkeypatch.setattr(auth, 'logger', logger)

    await auth._refresh_remnawave_description(4242, 'updated description', 99)

    logger.error.assert_not_called()
    logger.info.assert_called_once()
    event = logger.info.call_args.args[0].lower()
    kwargs = logger.info.call_args.kwargs
    assert 'не найден' in event
    assert 'описание' in event
    assert 'пересозда' not in event
    assert kwargs['telegram_id'] == 99
    assert kwargs['remnawave_id'] == 4242
    assert kwargs['status_code'] == 404
    assert not {'error', 'remnawave_error', 'exc_info', 'traceback'} & kwargs.keys()
    assert 'http' not in event
    assert not {'description', 'full_name', 'username', 'subscription_url'} & kwargs.keys()


@pytest.mark.asyncio
async def test_confirmed_user_not_found_without_http_status_omits_status_code(monkeypatch):
    from app.middlewares import auth

    error = RemnaWaveAPIError('User not found', None, {'errorCode': 'A063'})
    api = SimpleNamespace(update_user=AsyncMock(side_effect=error))
    _install_api(monkeypatch, api)
    logger = MagicMock()
    monkeypatch.setattr(auth, 'logger', logger)

    await auth._refresh_remnawave_description(4242, 'updated description', 99)

    logger.error.assert_not_called()
    logger.info.assert_called_once()
    assert 'status_code' not in logger.info.call_args.kwargs
    assert logger.info.call_args.kwargs['remnawave_id'] == 4242


@pytest.mark.asyncio
async def test_foreign_404_keeps_error_diagnostics(monkeypatch):
    from app.middlewares import auth

    error = RemnaWaveAPIError('External squad not found', 404, {'errorCode': 'A182'})
    api = SimpleNamespace(update_user=AsyncMock(side_effect=error))
    _install_api(monkeypatch, api)
    logger = MagicMock()
    monkeypatch.setattr(auth, 'logger', logger)

    await auth._refresh_remnawave_description(4242, 'updated description', 99)

    logger.info.assert_not_called()
    logger.error.assert_called_once()
    kwargs = logger.error.call_args.kwargs
    assert kwargs['remnawave_error'] is error
    assert kwargs['telegram_id'] == 99
    assert kwargs['status_code'] == 404


@pytest.mark.asyncio
async def test_network_failure_keeps_error_diagnostics_without_invented_status(monkeypatch):
    from app.middlewares import auth

    error = TimeoutError('panel timed out')
    api = SimpleNamespace(update_user=AsyncMock(side_effect=error))
    _install_api(monkeypatch, api)
    logger = MagicMock()
    monkeypatch.setattr(auth, 'logger', logger)

    await auth._refresh_remnawave_description(4242, 'updated description', 99)

    logger.info.assert_not_called()
    logger.error.assert_called_once()
    kwargs = logger.error.call_args.kwargs
    assert kwargs['remnawave_error'] is error
    assert 'status_code' not in kwargs


@pytest.mark.asyncio
async def test_success_message_reports_only_confirmed_description_update(monkeypatch):
    from app.middlewares import auth

    api = SimpleNamespace(update_user=AsyncMock(return_value=SimpleNamespace(status='ACTIVE')))
    _install_api(monkeypatch, api)
    logger = MagicMock()
    monkeypatch.setattr(auth, 'logger', logger)

    await auth._refresh_remnawave_description(4242, 'updated description', 99)

    api.update_user.assert_awaited_once_with(user_id=4242, description='updated description')
    logger.error.assert_not_called()
    logger.info.assert_called_once()
    event = logger.info.call_args.args[0].lower()
    assert 'описание' in event and 'обновлено' in event
    assert 'пересозда' not in event
    assert logger.info.call_args.kwargs['telegram_id'] == 99
