"""Список рефералов схемы «только дни» (№12 и №12.1).

Проверяем не только текст, но и смысл статусов: покупка, подтверждённое
подключение, активированный триал и обычная регистрация различаются, а
технические маркеры не выдают себя за действие реферала.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlparse

import pytest

import app.handlers.referral as referral_handler
from app.config import settings


LIST_ICON_ID = '5258274739041883702'
CHECK_ICON_ID = '5116414868357907335'
CONNECT_ICON_ID = '5084923566848213749'
TRIAL_ICON_ID = '5123359615727174427'
PEOPLE_ICON_ID = '5116368680279606270'
SHARE_ICON_ID = '5334552404736104314'


def _row(uid: int, name: str, **overrides) -> dict:
    row = {
        'id': uid,
        'full_name': name,
        'display_name': name,
        'username': None,
        'has_first_purchase': False,
        'has_connection': False,
        'connection_days': 0,
        'is_trial_activated': False,
        'days_earned': 0,
        'status_kind': 'registration',
    }
    row.update(overrides)
    return row


def _page(rows: list[dict], *, total: int | None = None, page: int = 1, limit: int = 10) -> dict:
    total_count = len(rows) if total is None else total
    total_pages = max(1, (total_count + limit - 1) // limit)
    return {
        'referrals': rows,
        'total_count': total_count,
        'has_next': page < total_pages,
        'has_prev': page > 1,
        'current_page': page,
        'total_pages': total_pages,
    }


def _user(*, subscriptions=None, referral_code: str | None = 'ref_ABC123') -> SimpleNamespace:
    return SimpleNamespace(
        id=1,
        language='ru',
        referral_code=referral_code,
        subscriptions=subscriptions or [],
        auth_type='telegram',
    )


def _eligible_user() -> SimpleNamespace:
    return _user(subscriptions=[SimpleNamespace(status='active', is_trial=False, tariff=None)])


def _callback() -> SimpleNamespace:
    async def get_me():
        return SimpleNamespace(username='asteria_bot')

    bot = SimpleNamespace(username='asteria_bot', get_me=get_me)
    return SimpleNamespace(
        message=MagicMock(),
        bot=bot,
        data='referral_list',
        answer=AsyncMock(),
    )


async def _render(monkeypatch, *, referrals_data, db_user=None, page: int = 1) -> dict:
    monkeypatch.setattr(settings, 'REFERRAL_REWARD_SCHEME', 'days_only')
    monkeypatch.setattr(referral_handler, 'get_detailed_referral_list', AsyncMock(return_value=referrals_data))
    monkeypatch.setattr(referral_handler, 'resolve_trial_base_days', AsyncMock(return_value=3))
    captured: dict = {}

    async def fake_edit(callback, text, keyboard, parse_mode='HTML', *, force_text=False):
        captured['text'] = text
        captured['keyboard'] = keyboard
        captured['force_text'] = force_text

    monkeypatch.setattr(referral_handler, 'edit_or_answer_photo', fake_edit)

    callback = _callback()
    await referral_handler.show_detailed_referral_list(callback, db_user or _eligible_user(), SimpleNamespace(), page)
    captured['callback'] = callback
    return captured


def _buttons(captured: dict) -> list:
    return [button for row in captured['keyboard'].inline_keyboard for button in row]


def _urls(captured: dict) -> list[str]:
    return [button.url for button in _buttons(captured) if getattr(button, 'url', None)]


def _callbacks(captured: dict) -> list[str]:
    return [button.callback_data for button in _buttons(captured) if getattr(button, 'callback_data', None)]


@pytest.mark.asyncio
async def test_list_renders_all_four_statuses_with_priority_and_actual_days(monkeypatch):
    captured = await _render(
        monkeypatch,
        referrals_data=_page(
            [
                _row(
                    2,
                    'Алексей',
                    has_first_purchase=True,
                    has_connection=True,
                    is_trial_activated=True,
                    days_earned=10,
                    status_kind='purchase',
                ),
                _row(
                    3,
                    'Мария',
                    has_connection=True,
                    connection_days=3,
                    is_trial_activated=True,
                    days_earned=3,
                    status_kind='connection',
                ),
                _row(
                    4,
                    'Пётр',
                    has_connection=True,
                    connection_days=0,
                    status_kind='connection',
                ),
                _row(5, 'Ольга', is_trial_activated=True, status_kind='trial'),
                _row(6, 'Иван', status_kind='registration'),
            ]
        ),
    )
    text = captured['text']

    assert f'<tg-emoji emoji-id="{LIST_ICON_ID}">' in text
    assert '<b>Мои рефералы</b>' in text
    assert 'Ваша статистика' not in text

    # Первая строка — иконка и жирное имя, вторая — статус с отступом 7 пробелов.
    assert f'<tg-emoji emoji-id="{CHECK_ICON_ID}">✅</tg-emoji>' in text
    assert '<b>Алексей</b>' in text
    assert '\n       Оплатил подписку · +10 дней' in text
    assert f'<tg-emoji emoji-id="{CONNECT_ICON_ID}">' in text
    assert '\n       Подключился · +3 дня' in text
    assert '\n       Подключился\n' in text
    assert f'<tg-emoji emoji-id="{TRIAL_ICON_ID}">' in text
    assert '\n       Активировал пробный период' in text
    assert f'<tg-emoji emoji-id="{PEOPLE_ICON_ID}">' in text
    assert '\n       Зарегистрировался' in text

    # Приоритет: у Алексея оплата вытесняет подключение и триал, у Марии —
    # подключение вытесняет триал. Никаких двух статусов у одной записи.
    assert text.count('Оплатил подписку') == 1
    assert text.count('Подключился') == 2
    assert text.count('Активировал пробный период') == 1
    assert text.count('Зарегистрировался') == 1
    # Строки списка без маркеров.
    assert '•' not in text
    assert captured['force_text'] is True


@pytest.mark.asyncio
async def test_list_pluralizes_actual_days_and_keeps_zero_days_silent(monkeypatch):
    captured = await _render(
        monkeypatch,
        referrals_data=_page(
            [
                _row(2, 'Один', has_first_purchase=True, days_earned=1, status_kind='purchase'),
                _row(3, 'Два', has_connection=True, connection_days=2, days_earned=2, status_kind='connection'),
                _row(4, 'Ноль', has_connection=True, connection_days=0, status_kind='connection'),
            ]
        ),
    )
    text = captured['text']

    assert 'Оплатил подписку · +1 день' in text
    assert 'Подключился · +2 дня' in text
    assert text.endswith('\n       Подключился')
    assert 'Подключился · +0' not in text


@pytest.mark.asyncio
async def test_list_escapes_html_in_name(monkeypatch):
    captured = await _render(
        monkeypatch,
        referrals_data=_page([_row(2, '<b>Взлом</b> & Co')]),
    )
    text = captured['text']

    assert '&lt;b&gt;Взлом&lt;/b&gt; &amp; Co' in text
    assert '<b>Взлом</b> & Co' not in text


@pytest.mark.asyncio
async def test_list_pagination_keeps_working_transitions_and_page_indicator(monkeypatch):
    captured = await _render(
        monkeypatch,
        referrals_data={
            'referrals': [_row(2, 'Алексей')],
            'total_count': 25,
            'has_next': True,
            'has_prev': True,
            'current_page': 2,
            'total_pages': 3,
        },
        page=2,
    )

    callbacks = _callbacks(captured)
    assert 'referral_list_page_1' in callbacks
    assert 'referral_list_page_3' in callbacks
    assert 'noop' in callbacks
    assert '2 / 3' in [button.text for button in _buttons(captured)]


@pytest.mark.asyncio
async def test_list_single_page_has_no_pagination_row(monkeypatch):
    captured = await _render(monkeypatch, referrals_data=_page([_row(2, 'Алексей')]))

    callbacks = _callbacks(captured)
    assert not any(value.startswith('referral_list_page_') for value in callbacks)
    assert 'noop' not in callbacks


@pytest.mark.asyncio
async def test_list_share_and_back_buttons(monkeypatch):
    captured = await _render(monkeypatch, referrals_data=_page([_row(2, 'Алексей')]))

    buttons = _buttons(captured)
    share = next(button for button in buttons if button.text == 'Поделиться ссылкой')
    back = next(button for button in buttons if button.text == 'Назад')

    assert share.style == 'primary'
    assert share.icon_custom_emoji_id == SHARE_ICON_ID
    assert 'https://t.me/share/url?' in share.url
    assert 'ref_ABC123' in share.url
    assert back.callback_data == 'menu_referrals'
    assert back.icon_custom_emoji_id is None


@pytest.mark.asyncio
async def test_list_share_button_does_not_promise_disabled_trial(monkeypatch):
    """Список №12 делит кнопку с №2: глобальный запрет триала скрывает его."""
    monkeypatch.setattr(settings, 'TRIAL_DISABLED_FOR', 'all')

    captured = await _render(monkeypatch, referrals_data=_page([_row(2, 'Алексей')]))

    share = next(button for button in _buttons(captured) if button.text == 'Поделиться ссылкой')
    query = parse_qs(urlparse(share.url).query)
    assert 'бесплатно' not in query['text'][0]


@pytest.mark.asyncio
@pytest.mark.parametrize('callback_data', ['referral_list', 'referral_list_page_2'])
async def test_list_is_blocked_when_referral_program_disabled(monkeypatch, callback_data):
    """Старая кнопка №12 после выключения программы не открывает список и ссылку."""
    monkeypatch.setattr(settings, 'REFERRAL_PROGRAM_ENABLED', False)
    monkeypatch.setattr(settings, 'REFERRAL_REWARD_SCHEME', 'days_only')

    callback = _callback()
    callback.data = callback_data
    loader = AsyncMock(return_value=_page([_row(2, 'Алексей')]))
    edited = AsyncMock()
    monkeypatch.setattr(referral_handler, 'get_detailed_referral_list', loader)
    monkeypatch.setattr(referral_handler, 'edit_or_answer_photo', edited)

    await referral_handler.show_detailed_referral_list(
        callback,
        _eligible_user(),
        SimpleNamespace(),
        2 if callback_data.endswith('_2') else 1,
    )

    loader.assert_not_awaited()
    edited.assert_not_awaited()
    callback.answer.assert_awaited_once()
    assert callback.answer.await_args.kwargs.get('show_alert') is True


@pytest.mark.asyncio
async def test_list_shows_neutral_name_instead_of_generated_id(monkeypatch):
    """UI не печатает ID, даже если full_name — генерируемый fallback User."""
    captured = await _render(
        monkeypatch,
        referrals_data=_page(
            [
                {
                    'id': 2,
                    'telegram_id': 1002,
                    'full_name': 'ID1002',
                    'display_name': 'Пользователь',
                    'username': None,
                }
            ]
        ),
    )

    assert '<b>Пользователь</b>' in captured['text']
    assert 'ID1002' not in captured['text']


@pytest.mark.asyncio
async def test_list_does_not_show_link_to_user_without_eligible_subscription(monkeypatch):
    """Старая кнопка списка не должна открывать ссылку тому, кому некуда начислять дни."""
    captured = await _render(
        monkeypatch,
        referrals_data=_page([_row(2, 'Алексей')]),
        db_user=_user(subscriptions=[]),
    )

    assert _urls(captured) == []
    assert 'Поделиться ссылкой' not in [button.text for button in _buttons(captured)]
    assert 'Назад' in [button.text for button in _buttons(captured)]


@pytest.mark.asyncio
async def test_list_does_not_show_link_without_referral_code(monkeypatch):
    captured = await _render(
        monkeypatch,
        referrals_data=_page([_row(2, 'Алексей')]),
        db_user=_user(referral_code=None),
    )

    assert _urls(captured) == []


@pytest.mark.asyncio
async def test_empty_list_matches_mockup_and_promises_real_target(monkeypatch):
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_PURCHASE_REFERRER_DAYS', 10)
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_BONUS_DAYS', 3)

    captured = await _render(monkeypatch, referrals_data=_page([]))
    text = captured['text']

    assert '<b>Мои рефералы</b>' in text
    assert 'Вы пока никого не пригласили.' in text
    assert f'<tg-emoji emoji-id="{CHECK_ICON_ID}">🎁</tg-emoji>' in text
    assert 'Приглашайте друзей и получайте до <b>10 дней</b> подписки за каждого!' in text
    assert 'Поделиться ссылкой' in [button.text for button in _buttons(captured)]
    back = next(button for button in _buttons(captured) if button.text == 'Назад')
    assert back.callback_data == 'menu_referrals'


@pytest.mark.asyncio
async def test_empty_list_does_not_promise_zero_rewards(monkeypatch):
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_PURCHASE_REFERRER_DAYS', 0)
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_BONUS_DAYS', 0)

    captured = await _render(monkeypatch, referrals_data=_page([]))
    text = captured['text']

    assert 'Приглашайте друзей в Asteria!' in text
    assert 'до <b>' not in text
    assert 'получайте' not in text.lower()


@pytest.mark.asyncio
async def test_list_prefers_username_over_display_name_with_one_escaped_at(monkeypatch):
    """При username выводим жирное @username, даже если есть обычное имя."""
    captured = await _render(
        monkeypatch,
        referrals_data=_page(
            [
                _row(2, 'Алексей', username='alex'),
                _row(3, 'Мария', username='@<i>m</i>'),
            ]
        ),
    )
    text = captured['text']

    assert '<b>@alex</b>' in text
    assert '<b>Алексей</b>' not in text
    assert '<b>@&lt;i&gt;m&lt;/i&gt;</b>' in text
    assert '@@' not in text
    assert '<b>&lt;i&gt;m&lt;/i&gt;</b>' not in text


@pytest.mark.asyncio
async def test_list_tolerates_incomplete_rows_and_falls_back_to_username(monkeypatch):
    captured = await _render(
        monkeypatch,
        referrals_data=_page([{'id': 2, 'full_name': None, 'username': 'ivan'}]),
    )
    text = captured['text']

    assert '<b>@ivan</b>' in text
    assert 'Зарегистрировался' in text
    assert 'Оплатил' not in text


@pytest.mark.asyncio
async def test_stale_page_falls_back_to_last_page(monkeypatch):
    stale = {
        'referrals': [],
        'total_count': 12,
        'has_next': False,
        'has_prev': True,
        'current_page': 9,
        'total_pages': 2,
    }
    last_page = {
        'referrals': [_row(2, 'Алексей')],
        'total_count': 12,
        'has_next': False,
        'has_prev': True,
        'current_page': 2,
        'total_pages': 2,
    }
    loader = AsyncMock(side_effect=[stale, last_page])
    monkeypatch.setattr(settings, 'REFERRAL_REWARD_SCHEME', 'days_only')
    monkeypatch.setattr(referral_handler, 'get_detailed_referral_list', loader)
    monkeypatch.setattr(referral_handler, 'resolve_trial_base_days', AsyncMock(return_value=3))
    captured: dict = {}

    async def fake_edit(callback, text, keyboard, parse_mode='HTML', *, force_text=False):
        captured['text'] = text
        captured['keyboard'] = keyboard

    monkeypatch.setattr(referral_handler, 'edit_or_answer_photo', fake_edit)

    callback = _callback()
    await referral_handler.show_detailed_referral_list(callback, _eligible_user(), SimpleNamespace(), 9)

    assert loader.await_count == 2
    assert loader.await_args_list[1].kwargs['offset'] == 10
    assert '<b>Алексей</b>' in captured['text']
    assert 'Вы пока никого не пригласили.' not in captured['text']
