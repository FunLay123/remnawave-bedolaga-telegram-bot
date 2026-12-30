"""Админка Telegram: создание кампании нового пробного периода."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import app.handlers.admin.campaigns as mod
from app.database.models import AdvertisingCampaign
from app.keyboards.admin import get_campaign_bonus_type_keyboard
from app.localization.texts import get_texts
from app.states import AdminStates


def _unwrap(fn):
    while hasattr(fn, '__wrapped__'):
        fn = fn.__wrapped__
    return fn


def _callback(data: str = 'campaign_bonus_none'):
    callback = MagicMock()
    callback.data = data
    callback.message = MagicMock()
    callback.message.edit_text = AsyncMock()
    callback.answer = AsyncMock()
    return callback


def _message(text: str):
    message = MagicMock()
    message.text = text
    message.answer = AsyncMock()
    message.bot = MagicMock()
    return message


class _State:
    def __init__(self, data: dict | None = None):
        self.data = dict(data or {})
        self.state = None

    async def get_data(self):
        return dict(self.data)

    async def update_data(self, **kwargs):
        self.data.update(kwargs)

    async def set_state(self, state):
        self.state = state

    async def clear(self):
        self.state = None
        self.data = {}


def _campaign(days: int | None = 6, **overrides) -> AdvertisingCampaign:
    values = {
        'id': 5,
        'name': 'main',
        'start_parameter': 'camp1',
        'bonus_type': 'none',
        'subscription_duration_days': days,
        'is_active': True,
        'subscription_squads': [],
    }
    values.update(overrides)
    return AdvertisingCampaign(**values)


@pytest.mark.asyncio
async def test_none_requires_days(monkeypatch):
    create = AsyncMock()
    monkeypatch.setattr(mod, 'create_campaign', create)
    state = _State(
        {
            'campaign_name': 'main',
            'campaign_start_parameter': 'camp1',
            'language': 'ru',
        }
    )
    callback = _callback()
    db_user = SimpleNamespace(language='ru', id=1)

    await _unwrap(mod.select_campaign_bonus_type)(callback, db_user, state, AsyncMock())

    assert state.data['campaign_bonus_type'] == 'none'
    assert state.state == AdminStates.creating_campaign_subscription_days
    create.assert_not_awaited()
    prompt = callback.message.edit_text.await_args.args[0]
    assert 'срок' in prompt and 'пробного периода' in prompt and '1–730' in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize('bad', ['0', '731', '', 'abc'])
async def test_bad_days_rejected_without_creation(monkeypatch, bad):
    create = AsyncMock()
    monkeypatch.setattr(mod, 'create_campaign', create)
    state = _State(
        {
            'campaign_name': 'main',
            'campaign_start_parameter': 'camp1',
            'campaign_bonus_type': 'none',
        }
    )
    message = _message(bad)

    await _unwrap(mod.process_campaign_subscription_days)(message, SimpleNamespace(language='ru', id=1), state, AsyncMock())

    create.assert_not_awaited()
    assert message.answer.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('days', [1, 6, 730])
async def test_valid_days_create_none_campaign_immediately(monkeypatch, days):
    created = _campaign(days=days)
    create = AsyncMock(return_value=created)
    monkeypatch.setattr(mod, 'create_campaign', create)
    monkeypatch.setattr(mod, '_get_bot_deep_link_from_message', AsyncMock(return_value='https://t.me/bot?start=camp1'))
    get_servers = AsyncMock()
    get_tariffs = AsyncMock()
    monkeypatch.setattr(mod, 'get_all_server_squads', get_servers)
    monkeypatch.setattr(mod, 'get_all_tariffs', get_tariffs)
    state = _State(
        {
            'campaign_name': 'main',
            'campaign_start_parameter': 'camp1',
            'campaign_bonus_type': 'none',
        }
    )
    message = _message(str(days))

    await _unwrap(mod.process_campaign_subscription_days)(
        message, SimpleNamespace(language='ru', id=1), state, AsyncMock()
    )

    create.assert_awaited_once()
    kwargs = create.await_args.kwargs
    assert kwargs['bonus_type'] == 'none'
    assert kwargs['subscription_duration_days'] == days
    assert 'partner_user_id' not in kwargs
    get_servers.assert_not_awaited()
    get_tariffs.assert_not_awaited()
    assert state.state is None
    answer_text = message.answer.await_args.args[0]
    assert 'https://t.me/bot?start=camp1' in answer_text
    assert f'{days} д.' in answer_text


def test_keyboard_marks_other_types_and_new_none_label():
    keyboard = get_campaign_bonus_type_keyboard('ru')
    buttons = {b.callback_data: b.text for row in keyboard.inline_keyboard for b in row if b.callback_data}
    assert buttons['campaign_bonus_none'] == '🔗 Пробный период'
    for callback_data in ('campaign_bonus_balance', 'campaign_bonus_subscription', 'campaign_bonus_tariff'):
        assert '(нерабочий)' in buttons[callback_data]


def test_summary_shows_days_for_new_none_and_keeps_legacy():
    texts = get_texts('ru')
    new_summary = mod._format_campaign_summary(_campaign(days=6), texts)
    assert '6 д.' in new_summary
    assert 'Только ссылка' not in new_summary

    legacy_summary = mod._format_campaign_summary(_campaign(days=None), texts)
    assert 'Только ссылка' in legacy_summary


@pytest.mark.asyncio
async def test_delete_confirmation_warns_about_unused_trial_days(monkeypatch):
    campaign = _campaign(days=6)
    monkeypatch.setattr(mod, 'get_campaign_by_id', AsyncMock(return_value=campaign))
    callback = _callback('admin_campaign_delete_5')
    callback.message.caption = None
    callback.message.text = 'x'

    await _unwrap(mod.confirm_delete_campaign)(callback, SimpleNamespace(language='ru', id=1), AsyncMock())

    text = callback.message.edit_text.await_args.args[0]
    assert 'статистик' in text
    assert 'неактивирован' in text
    assert 'выключ' in text


@pytest.mark.asyncio
async def test_delete_confirmation_legacy_none_has_no_new_warning(monkeypatch):
    campaign = _campaign(days=None)
    monkeypatch.setattr(mod, 'get_campaign_by_id', AsyncMock(return_value=campaign))
    callback = _callback('admin_campaign_delete_5')
    callback.message.caption = None
    callback.message.text = 'x'

    await _unwrap(mod.confirm_delete_campaign)(callback, SimpleNamespace(language='ru', id=1), AsyncMock())

    text = callback.message.edit_text.await_args.args[0]
    assert 'неактивирован' not in text


@pytest.mark.asyncio
async def test_other_bonus_handlers_stay_available(monkeypatch):
    state = _State({'campaign_name': 'main', 'campaign_start_parameter': 'camp1'})
    callback = _callback('campaign_bonus_balance')
    db_user = SimpleNamespace(language='ru', id=1)
    await _unwrap(mod.select_campaign_bonus_type)(callback, db_user, state, AsyncMock())
    assert state.data['campaign_bonus_type'] == 'balance'
    assert state.state == AdminStates.creating_campaign_balance

    state = _State({'campaign_name': 'main', 'campaign_start_parameter': 'camp1'})
    callback = _callback('campaign_bonus_subscription')
    await _unwrap(mod.select_campaign_bonus_type)(callback, db_user, state, AsyncMock())
    assert state.data['campaign_bonus_type'] == 'subscription'
    assert state.state == AdminStates.creating_campaign_subscription_days


@pytest.mark.asyncio
async def test_create_rejects_reserved_trial_parameter(monkeypatch):
    """Финал #2: параметр trial зарезервирован при создании кампании."""
    get_existing = AsyncMock()
    monkeypatch.setattr(mod, 'get_campaign_by_start_parameter', get_existing)
    state = _State({'campaign_name': 'main'})
    state.state = AdminStates.creating_campaign_start
    message = _message('trial')

    await _unwrap(mod.process_campaign_start_parameter)(
        message, SimpleNamespace(language='ru', id=1), state, AsyncMock()
    )

    get_existing.assert_not_awaited()
    assert state.state == AdminStates.creating_campaign_start
    assert 'campaign_start_parameter' not in state.data
    answer = message.answer.await_args.args[0].lower()
    assert 'trial' in answer
    assert 'зарезерв' in answer


@pytest.mark.asyncio
async def test_edit_rejects_reserved_trial_parameter(monkeypatch):
    """Финал #2: параметр trial зарезервирован при редактировании кампании."""
    update = AsyncMock()
    get_campaign = AsyncMock()
    monkeypatch.setattr(mod, 'update_campaign', update)
    monkeypatch.setattr(mod, 'get_campaign_by_id', get_campaign)
    state = _State({'editing_campaign_id': 5})
    message = _message('trial')

    await _unwrap(mod.process_edit_campaign_start_parameter)(
        message, SimpleNamespace(language='ru', id=1), state, AsyncMock()
    )

    update.assert_not_awaited()
    get_campaign.assert_not_awaited()
    answer = message.answer.await_args.args[0].lower()
    assert 'trial' in answer
    assert 'зарезерв' in answer


@pytest.mark.asyncio
async def test_back_clears_state_and_next_number_does_not_create(monkeypatch):
    """#8: «Назад» очищает FSM, следующее число не создаёт отменённую кампанию."""
    create = AsyncMock()
    monkeypatch.setattr(mod, 'create_campaign', create)
    monkeypatch.setattr(mod, 'get_campaigns_overview', AsyncMock(return_value={
        'total': 0,
        'active': 0,
        'inactive': 0,
        'registrations': 0,
        'balance_total': 0,
        'subscription_total': 0,
    }))
    state = _State({
        'campaign_name': 'main',
        'campaign_start_parameter': 'camp1',
        'campaign_bonus_type': 'none',
    })
    state.state = AdminStates.creating_campaign_subscription_days
    callback = _callback('admin_campaigns')
    callback.message.edit_text = AsyncMock()

    await _unwrap(mod.show_campaigns_menu)(
        callback, SimpleNamespace(language='ru', id=1), AsyncMock(), state
    )

    assert state.state is None
    assert state.data == {}

    message = _message('6')
    await _unwrap(mod.process_campaign_subscription_days)(
        message, SimpleNamespace(language='ru', id=1), state, AsyncMock()
    )
    create.assert_not_awaited()


@pytest.mark.asyncio
async def test_repeated_callback_after_cancel_does_not_create(monkeypatch):
    """#8: повторное нажатие callback после отмены не запускает создание."""
    create = AsyncMock()
    monkeypatch.setattr(mod, 'create_campaign', create)
    state = _State({})
    state.state = None
    callback = _callback('campaign_bonus_none')

    await _unwrap(mod.select_campaign_bonus_type)(
        callback, SimpleNamespace(language='ru', id=1), state, AsyncMock()
    )

    create.assert_not_awaited()
    callback.answer.assert_awaited()
