"""Экран партнёрки «только дни»: макеты 2–4 и текст отправки ссылки (№13)."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlparse

import pytest

import app.handlers.referral as referral_handler
from app.config import settings
from app.database.models import SubscriptionStatus
from app.services.referral_connection_service import ConnectionBonusStatus
from app.utils.referral_ui import (
    ICON_INVITE_BUTTON_ID,
    back_button,
    build_days_only_referral_screen,
    is_trial_available_for_referral,
    load_connection_bonus,
    share_button,
)


LINK = 'https://t.me/bot?start=ref_ABC123'


def _e(emoji_id: str, glyph: str) -> str:
    """Кастомная эмодзи в том же виде, в котором её отдаёт сборщик экрана."""
    return f'<tg-emoji emoji-id="{emoji_id}">{glyph}</tg-emoji>'


INVITE = _e('5235695112419303615', '🤝')
OWN = _e('5335020345717973061', '💠')
FRIEND = _e('5334829606220354437', '🎁')
STATS = _e('5373342633798167891', '📊')
PEOPLE = _e('5116368680279606270', '👥')
PAID = _e('5298988357538328017', '💳')
EARNED = _e('5258165702707125574', '🎁')


@pytest.fixture(autouse=True)
def _approved_referral_configuration(monkeypatch):
    """Конфигурация из согласованных макетов: 3+3, 10/10, порог 30, лимит 3."""
    monkeypatch.setattr(settings, 'REFERRAL_PROGRAM_ENABLED', True)
    monkeypatch.setattr(settings, 'REFERRAL_REWARD_SCHEME', 'days_only')
    monkeypatch.setattr(settings, 'TRIAL_DURATION_DAYS', 3)
    monkeypatch.setattr(settings, 'TRIAL_DISABLED_FOR', 'none')
    monkeypatch.setattr(settings, 'REFERRAL_TRIAL_BONUS_DAYS', 3)
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_BONUS_DAYS', 3)
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_PURCHASE_BONUS_DAYS', 10)
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_PURCHASE_REFEREE_DAYS', 10)
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_PURCHASE_REFERRER_DAYS', 10)
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_PURCHASE_MIN_PERIOD_DAYS', 30)


def _user(*, subscriptions=None):
    return SimpleNamespace(
        id=1,
        telegram_id=1001,
        language='ru',
        referral_code='ABC123',
        referred_by_id=None,
        subscriptions=subscriptions or [],
        is_trial_already_used=lambda: False,
        auth_type='telegram',
    )


def _sub(status: str, *, trial: bool = False, tariff=None, start_date=None, end_date=None):
    return SimpleNamespace(
        status=status,
        is_trial=trial,
        tariff=tariff,
        start_date=start_date,
        end_date=end_date,
    )


def _active_user():
    return _user(subscriptions=[_sub(SubscriptionStatus.ACTIVE.value)])


def _connection_bonus(*, earned_days=6, cap_days=15, window_days=14, next_slot_at=None, can_earn=True):
    return ConnectionBonusStatus(
        earned_days=earned_days,
        cap_days=cap_days,
        window_days=window_days,
        next_slot_at=next_slot_at,
        can_earn=can_earn,
    )


def _screen(*, user=None, summary=None, link=LINK, trial_available=False, connection_bonus=None, trial_base_days=None):
    return build_days_only_referral_screen(
        user=user if user is not None else _active_user(),
        summary=summary
        if summary is not None
        else {'invited_count': 3, 'paid_referrals_count': 1, 'total_earned_days': 13},
        bot_referral_link=link,
        trial_available=trial_available,
        connection_bonus=connection_bonus,
        trial_base_days=trial_base_days,
    )


EXPECTED_FULL_SCREEN = (
    f'{INVITE} <b>Пригласить друга</b>\n'
    '\n'
    'Приглашайте друзей и получайте до <b>10 дней</b> подписки за каждого!\n'
    '\n'
    f'{OWN} <b>Ваши бонусы</b>\n'
    '       <b>+3 дня</b> за первое подключение друга\n'
    '       Оставшиеся дни — за его первую покупку от 30 дней\n'
    '\n'
    f'{FRIEND} <b>Бонусы друга</b>\n'
    '       <b>6 дней</b> пробного периода вместо 3\n'
    '       <b>+10 дней</b> за первую покупку от 30 дней\n'
    '\n'
    f'{STATS} <b>Ваша статистика</b>\n'
    f'{PEOPLE} Приглашено друзей: <b>3</b>\n'
    f'{PAID} Оплатили подписку: <b>1</b>\n'
    f'{EARNED} Получено бонусом: <b>+13 дней</b>\n'
    '\n'
    'Бонусы за подключения за последние 14 дней: <b>6</b> из <b>15</b> дней\n'
    '\n'
    '<tg-emoji emoji-id="5332588449335628124">🔗</tg-emoji> <b>Ваша ссылка</b>\n'
    f'<blockquote><code>{LINK}</code></blockquote>'
)


def test_screen_matches_approved_mockup():
    text, _keyboard = _screen(connection_bonus=_connection_bonus())

    assert text == EXPECTED_FULL_SCREEN


def test_bonus_lines_use_seven_spaces_and_have_no_markers():
    text, _keyboard = _screen(connection_bonus=_connection_bonus())

    for line in text.split('\n'):
        stripped = line.strip()
        if stripped.startswith(('<b>+', 'Оставшиеся', '<b>6 дней')):
            assert line == ' ' * 7 + stripped, line
            assert '•' not in line, line


def test_no_blank_line_after_subheadings_and_one_between_blocks():
    text, _keyboard = _screen(connection_bonus=_connection_bonus())

    assert '<b>Ваши бонусы</b>\n       <b>+3 дня</b>' in text
    assert '<b>Бонусы друга</b>\n       <b>6 дней</b>' in text
    assert '<b>Ваша статистика</b>\n' + PEOPLE in text
    assert '<tg-emoji emoji-id="5332588449335628124">🔗</tg-emoji> <b>Ваша ссылка</b>\n<blockquote>' in text
    assert '\n\n\n' not in text


def test_buttons_have_approved_text_ids_and_order():
    _text, keyboard = _screen(connection_bonus=_connection_bonus())

    rows = keyboard.inline_keyboard
    assert len(rows) == 3

    share = rows[0][0]
    assert share.text == 'Поделиться ссылкой'
    assert share.style == 'primary'
    assert share.icon_custom_emoji_id == '5334552404736104314'
    assert share.url.startswith('https://t.me/share/url?')

    assert [button.text for button in rows[1]] == ['Мои рефералы']
    assert rows[1][0].callback_data == 'referral_list'
    assert rows[1][0].icon_custom_emoji_id == '5258274739041883702'
    assert rows[1][0].style is None

    assert [button.text for button in rows[2]] == ['Назад']
    assert rows[2][0].callback_data == 'back_to_menu'
    assert rows[2][0].icon_custom_emoji_id is None


def test_old_referral_buttons_are_gone():
    _text, keyboard = _screen(connection_bonus=_connection_bonus())

    callbacks = [button.callback_data for row in keyboard.inline_keyboard for button in row]
    assert 'referral_show_qr' not in callbacks
    assert 'referral_analytics' not in callbacks
    assert 'referral_reward_settings' not in callbacks
    assert 'referral_withdrawal' not in callbacks


def test_share_url_carries_link_once_and_prefills_promo_text():
    _text, keyboard = _screen(connection_bonus=_connection_bonus())

    share_url = keyboard.inline_keyboard[0][0].url
    parsed = urlparse(share_url)
    query = parse_qs(parsed.query)

    assert parsed.netloc == 't.me'
    assert parsed.path == '/share/url'
    assert query['url'] == [LINK]
    # Ссылка уходит ровно один раз: в url=, а не ещё и в тексте.
    assert LINK not in query['text'][0]
    assert share_url.count('t.me%2Fbot') == 1
    assert query['text'][0] == (
        '\nПопробуй Asteria по моей ссылке!\n\n🎁 6 дней бесплатно\n🎁 +10 дней за первую покупку от 30 дней'
    )


def test_share_message_composition_matches_mockup():
    """Telegram кладёт URL первым, затем один перенос и text (share-links).

    Ведущий перевод строки в ``text`` даёт пустую строку между ссылкой и
    приглашением, как в макете №13.
    """
    _text, keyboard = _screen(connection_bonus=_connection_bonus())

    query = parse_qs(urlparse(keyboard.inline_keyboard[0][0].url).query)
    composed = f'{query["url"][0]}\n{query["text"][0]}'

    assert composed == (
        f'{LINK}\n\nПопробуй Asteria по моей ссылке!\n\n🎁 6 дней бесплатно\n🎁 +10 дней за первую покупку от 30 дней'
    )


def test_share_text_uses_trial_base_from_active_tariff():
    """База триала из тарифа меняет и экран, и текст приглашения."""
    text, keyboard = _screen(connection_bonus=_connection_bonus(), trial_base_days=7)

    assert '       <b>10 дней</b> пробного периода вместо 7' in text
    query = parse_qs(urlparse(keyboard.inline_keyboard[0][0].url).query)
    assert '🎁 10 дней бесплатно' in query['text'][0]


def test_share_text_without_trial_base_does_not_promise_free_days(monkeypatch):
    """Бонус другу без базового триала не даёт ни одного дня: обещать нечего."""
    monkeypatch.setattr(settings, 'TRIAL_DURATION_DAYS', 0)

    _text, keyboard = _screen(connection_bonus=_connection_bonus())

    query = parse_qs(urlparse(keyboard.inline_keyboard[0][0].url).query)
    assert 'бесплатно' not in query['text'][0]
    assert query['text'][0] == ('\nПопробуй Asteria по моей ссылке!\n\n🎁 +10 дней за первую покупку от 30 дней')


def test_share_text_does_not_promise_unavailable_trial(monkeypatch):
    monkeypatch.setattr(settings, 'TRIAL_DURATION_DAYS', 0)
    monkeypatch.setattr(settings, 'REFERRAL_TRIAL_BONUS_DAYS', 0)

    text, keyboard = _screen(connection_bonus=_connection_bonus())

    assert 'пробного периода' not in text
    query = parse_qs(urlparse(keyboard.inline_keyboard[0][0].url).query)
    assert 'бесплатно' not in query['text'][0]
    assert '🎁 +10 дней за первую покупку от 30 дней' in query['text'][0]


def test_friend_trial_hidden_when_trial_disabled_for_telegram(monkeypatch):
    """TRIAL_DISABLED_FOR=telegram: база из тарифа есть, а триала не будет."""
    monkeypatch.setattr(settings, 'TRIAL_DISABLED_FOR', 'telegram')

    text, keyboard = _screen(connection_bonus=_connection_bonus())

    assert 'пробного периода' not in text
    query = parse_qs(urlparse(keyboard.inline_keyboard[0][0].url).query)
    assert 'бесплатно' not in query['text'][0]
    # Награда за первую покупку остаётся обещанием.
    assert '🎁 +10 дней за первую покупку от 30 дней' in query['text'][0]


def test_friend_trial_hidden_when_trial_disabled_for_all(monkeypatch):
    monkeypatch.setattr(settings, 'TRIAL_DISABLED_FOR', 'all')

    text, keyboard = _screen(connection_bonus=_connection_bonus())

    assert 'пробного периода' not in text
    query = parse_qs(urlparse(keyboard.inline_keyboard[0][0].url).query)
    assert 'бесплатно' not in query['text'][0]


def test_screen_four_with_globally_disabled_trial_offers_no_trial(monkeypatch):
    """№4: глобальный запрет убирает и строку другу, и CTA триала."""
    monkeypatch.setattr(settings, 'TRIAL_DISABLED_FOR', 'telegram')

    user = _user(subscriptions=[])
    text, keyboard = _screen(user=user, trial_available=is_trial_available_for_referral(user))

    assert 'пробного периода' not in text
    assert 'активируйте пробный период' not in text
    assert keyboard.inline_keyboard[0][0].callback_data == 'menu_subscription'


def test_friend_trial_survives_inviter_used_trial():
    """Использованный триал пригласившего — не повод прятать подарок другу."""
    user = _active_user()
    user.is_trial_already_used = lambda: True

    text, keyboard = _screen(user=user, trial_available=False, connection_bonus=_connection_bonus())

    assert '       <b>6 дней</b> пробного периода вместо 3' in text
    query = parse_qs(urlparse(keyboard.inline_keyboard[0][0].url).query)
    assert '🎁 6 дней бесплатно' in query['text'][0]


def test_share_button_from_list_hides_disabled_trial(monkeypatch):
    """Список №12 делит кнопку с №2: правило триала общее."""
    monkeypatch.setattr(settings, 'TRIAL_DISABLED_FOR', 'all')

    button = share_button(LINK, trial_base_days=3)
    query = parse_qs(urlparse(button.url).query)

    assert 'бесплатно' not in query['text'][0]
    assert '🎁 +10 дней за первую покупку от 30 дней' in query['text'][0]


@pytest.mark.asyncio
async def test_load_connection_bonus_is_shared_entry_point(monkeypatch):
    """Состояние лимита грузится одинаково для входа и перерисовки после триала."""
    status = _connection_bonus()

    class _Service:
        calls: list[int] = []

        async def get_bonus_status(self, db, user_id):
            self.calls.append(user_id)
            return status

    service = _Service()
    monkeypatch.setattr(
        'app.services.referral_connection_service.referral_connection_service',
        service,
    )

    assert await load_connection_bonus(SimpleNamespace(), 42) is status
    assert service.calls == [42]


@pytest.mark.asyncio
async def test_load_connection_bonus_returns_none_when_service_fails(monkeypatch):
    class _Service:
        async def get_bonus_status(self, db, user_id):
            raise RuntimeError('panel down')

    monkeypatch.setattr(
        'app.services.referral_connection_service.referral_connection_service',
        _Service(),
    )

    assert await load_connection_bonus(SimpleNamespace(), 42) is None


@pytest.mark.asyncio
async def test_load_connection_bonus_skips_disabled_bonus(monkeypatch):
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_BONUS_DAYS', 0)

    class _Service:
        async def get_bonus_status(self, db, user_id):  # pragma: no cover - не должен вызываться
            raise AssertionError('статистика выключенного бонуса не запрашивается')

    monkeypatch.setattr(
        'app.services.referral_connection_service.referral_connection_service',
        _Service(),
    )

    assert await load_connection_bonus(SimpleNamespace(), 42) is None


def test_limit_sentence_names_the_date_when_known():
    text, _keyboard = _screen(
        connection_bonus=_connection_bonus(
            earned_days=15,
            can_earn=False,
            next_slot_at=datetime(2026, 12, 25, 12, 0, tzinfo=UTC),
        )
    )

    assert '15</b> из <b>15' in text
    assert 'Лимит исчерпан до 25.12.2026. Бонусы за покупки друзей продолжают начисляться.' in text


def test_limit_sentence_without_date_does_not_invent_one():
    text, _keyboard = _screen(connection_bonus=_connection_bonus(earned_days=15, can_earn=False, next_slot_at=None))

    assert 'Лимит исчерпан. Бонусы за покупки друзей продолжают начисляться.' in text
    assert 'Лимит исчерпан до' not in text


def test_limit_sentence_drops_purchase_reward_promise_when_reward_is_zero(monkeypatch):
    """Нулевая награда за покупку не может «продолжать начисляться»."""
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_PURCHASE_REFERRER_DAYS', 0)

    text, _keyboard = _screen(
        connection_bonus=_connection_bonus(
            earned_days=15,
            can_earn=False,
            next_slot_at=datetime(2026, 12, 25, 12, 0, tzinfo=UTC),
        )
    )

    assert 'Лимит исчерпан до 25.12.2026.' in text
    assert 'продолжают начисляться' not in text


def test_limit_sentence_without_date_and_purchase_reward(monkeypatch):
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_PURCHASE_REFERRER_DAYS', 0)

    text, _keyboard = _screen(connection_bonus=_connection_bonus(earned_days=15, can_earn=False, next_slot_at=None))

    assert 'Лимит исчерпан.' in text
    assert 'продолжают начисляться' not in text


def test_free_slot_does_not_claim_limit():
    text, _keyboard = _screen(connection_bonus=_connection_bonus(can_earn=True))

    assert 'лимит исчерпан' not in text.lower()


def test_missing_limit_stats_do_not_change_conditions():
    """Без статистики лимита условия за друзей остаются теми же."""
    with_stats, _ = _screen(connection_bonus=_connection_bonus())
    without_stats, _ = _screen(connection_bonus=None)

    own_block = f'{OWN} <b>Ваши бонусы</b>\n       <b>+3 дня</b> за первое подключение друга'
    assert own_block in with_stats
    assert own_block in without_stats
    assert without_stats == with_stats.replace(
        'Бонусы за подключения за последние 14 дней: <b>6</b> из <b>15</b> дней\n\n',
        '',
    )


def test_connection_bonus_line_hidden_when_bonus_disabled(monkeypatch):
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_BONUS_DAYS', 0)

    text, _keyboard = _screen(connection_bonus=_connection_bonus())

    assert 'Бонусы за подключения' not in text
    assert 'за первое подключение друга' not in text
    assert '       <b>+10 дней</b> за его первую покупку от 30 дней' in text


def test_advance_is_capped_by_smaller_pair_target(monkeypatch):
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_PURCHASE_REFERRER_DAYS', 2)

    text, _keyboard = _screen(connection_bonus=_connection_bonus())

    assert 'до <b>2 дней</b> подписки' in text
    assert '       <b>+2 дня</b> за первое подключение друга' in text
    assert 'Оставшиеся дни' not in text


def test_pair_target_zero_keeps_connection_reward(monkeypatch):
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_PURCHASE_REFERRER_DAYS', 0)

    text, _keyboard = _screen(connection_bonus=_connection_bonus())

    assert 'Приглашайте друзей и получайте бонусы за каждого!' in text
    assert 'подписки за каждого' not in text
    assert '       <b>+3 дня</b> за первое подключение друга' in text
    assert 'Оставшиеся дни' not in text


@pytest.mark.parametrize('trial_bonus', [0, 5])
def test_trial_bonus_changes_friend_line(monkeypatch, trial_bonus):
    monkeypatch.setattr(settings, 'REFERRAL_TRIAL_BONUS_DAYS', trial_bonus)

    text, _keyboard = _screen(connection_bonus=_connection_bonus())

    if trial_bonus == 0:
        assert 'пробного периода' not in text
    else:
        assert '       <b>8 дней</b> пробного периода вместо 3' in text


def test_zero_bonuses_are_not_promised(monkeypatch):
    monkeypatch.setattr(settings, 'REFERRAL_TRIAL_BONUS_DAYS', 0)
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_BONUS_DAYS', 0)
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_PURCHASE_REFEREE_DAYS', 0)
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_PURCHASE_REFERRER_DAYS', 0)

    text, keyboard = _screen(connection_bonus=_connection_bonus())

    assert '+0' not in text
    assert 'Ваши бонусы' not in text
    assert 'Бонусы друга' not in text
    assert 'за первую покупку' not in text
    # Наград пригласившему нет вовсе — вступление ничего не обещает.
    assert 'Приглашайте друзей в Asteria!' in text
    assert 'получайте' not in text

    query = parse_qs(urlparse(keyboard.inline_keyboard[0][0].url).query)
    # Базовый триал остаётся настоящим подарком другу, а наград за покупку нет.
    assert query['text'][0] == '\nПопробуй Asteria по моей ссылке!\n\n🎁 3 дня бесплатно'


def test_neutral_intro_and_cta_when_referrer_has_no_rewards(monkeypatch):
    """Обе награды пригласившему нулевые: ни вступление, ни CTA не обещают бонусов."""
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_BONUS_DAYS', 0)
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_PURCHASE_REFERRER_DAYS', 0)

    text, _keyboard = _screen(connection_bonus=_connection_bonus())
    assert 'Приглашайте друзей в Asteria!' in text
    assert 'получайте' not in text

    trial_text, _keyboard = _screen(user=_user(subscriptions=[]), trial_available=True)
    assert 'Чтобы приглашать друзей, активируйте пробный период или оформите подписку.' in trial_text
    assert 'получать бонусы' not in trial_text

    paid_text, _keyboard = _screen(user=_user(subscriptions=[]), trial_available=False)
    assert 'Чтобы приглашать друзей, оформите подписку.' in paid_text
    assert 'получать бонусы' not in paid_text


def test_cta_keeps_bonus_promise_when_connection_reward_remains(monkeypatch):
    """Одна награда за подключение осталась — обещание бонусов правдиво."""
    monkeypatch.setattr(settings, 'REFERRAL_FIRST_PURCHASE_REFERRER_DAYS', 0)

    text, _keyboard = _screen(user=_user(subscriptions=[]), trial_available=True)

    assert 'Чтобы приглашать друзей и получать бонусы, активируйте пробный период' in text


def test_escapes_referral_link_html():
    text, keyboard = _screen(link='https://t.me/bot?start=ref_A&B')

    assert '<blockquote><code>https://t.me/bot?start=ref_A&amp;B</code></blockquote>' in text
    query = parse_qs(urlparse(keyboard.inline_keyboard[0][0].url).query)
    assert query['url'] == ['https://t.me/bot?start=ref_A&B']


# ---------------------------------------------------------------------------
# №4: нет подписки, к которой можно применить дни
# ---------------------------------------------------------------------------


NO_SUBSCRIPTION_TEXT = (
    f'{INVITE} <b>Пригласить друга</b>\n'
    '\n'
    'Приглашайте друзей и получайте до <b>10 дней</b> подписки за каждого!\n'
    '\n'
    f'{OWN} <b>Ваши бонусы</b>\n'
    '       <b>+3 дня</b> за первое подключение друга\n'
    '       Оставшиеся дни — за его первую покупку от 30 дней\n'
    '\n'
    f'{FRIEND} <b>Бонусы друга</b>\n'
    '       <b>6 дней</b> пробного периода вместо 3\n'
    '       <b>+10 дней</b> за первую покупку от 30 дней\n'
    '\n'
)


def test_no_subscription_screen_has_trial_cta_and_no_link():
    text, keyboard = _screen(user=_user(subscriptions=[]), trial_available=True)

    assert text == NO_SUBSCRIPTION_TEXT + (
        'Чтобы приглашать друзей и получать бонусы, активируйте пробный период или оформите подписку.'
    )
    assert LINK not in text
    assert 'Ваша статистика' not in text

    rows = keyboard.inline_keyboard
    assert [button.text for button in rows[0]] == ['Попробовать бесплатно — 3 дня']
    assert rows[0][0].callback_data == 'referral_start_trial'
    assert rows[0][0].style == 'primary'
    assert rows[0][0].icon_custom_emoji_id == '5084923566848213749'
    assert rows[-1][0].text == 'Назад'
    assert rows[-1][0].callback_data == 'back_to_menu'


def test_no_subscription_screen_falls_back_to_subscription_cta():
    text, keyboard = _screen(user=_user(subscriptions=[]), trial_available=False)

    assert text == NO_SUBSCRIPTION_TEXT + 'Чтобы приглашать друзей и получать бонусы, оформите подписку.'
    assert LINK not in text

    rows = keyboard.inline_keyboard
    assert [button.text for button in rows[0]] == ['Моя подписка']
    assert rows[0][0].callback_data == 'menu_subscription'
    assert rows[0][0].style == 'primary'
    assert rows[0][0].icon_custom_emoji_id == '5431374840332302296'


def test_daily_tariff_owner_gets_cta_without_link():
    """Суточному тарифу дни не начислить: экран не должен обещать обратное."""
    user = _user(
        subscriptions=[
            _sub(SubscriptionStatus.ACTIVE.value, tariff=SimpleNamespace(is_daily=True)),
        ]
    )

    text, keyboard = _screen(user=user, trial_available=True)

    assert LINK not in text
    assert keyboard.inline_keyboard[0][0].callback_data == 'referral_start_trial'
    callbacks = [button.callback_data for row in keyboard.inline_keyboard for button in row]
    assert 'referral_list' not in callbacks


def test_expired_zero_duration_placeholder_gets_cta_without_link():
    """EXPIRED с end_date == start_date — пустышка, а не подписка с днями."""
    moment = datetime.now(UTC)
    user = _user(subscriptions=[_sub(SubscriptionStatus.EXPIRED.value, start_date=moment, end_date=moment)])

    text, keyboard = _screen(user=user, trial_available=True)

    assert LINK not in text
    assert keyboard.inline_keyboard[0][0].callback_data == 'referral_start_trial'


def test_active_subscription_with_normal_dates_shows_link():
    """Обычная живая подписка не должна попасть под ограничения экрана №4."""
    moment = datetime.now(UTC)
    user = _user(
        subscriptions=[
            _sub(
                SubscriptionStatus.ACTIVE.value,
                tariff=SimpleNamespace(is_daily=False),
                start_date=moment,
                end_date=moment.replace(year=moment.year + 1),
            )
        ]
    )

    text, keyboard = _screen(user=user)

    assert f'<blockquote><code>{LINK}</code></blockquote>' in text
    callbacks = [button.callback_data for row in keyboard.inline_keyboard for button in row]
    assert 'referral_list' in callbacks


def test_screen_is_available_again_after_trial_activation():
    """После триала из партнёрки экран возвращается к ссылке и статистике."""
    trial_owner = _user(subscriptions=[_sub(SubscriptionStatus.TRIAL.value, trial=True)])
    trial_owner.is_trial_already_used = lambda: True

    text, keyboard = _screen(user=trial_owner)

    assert 'активируйте пробный период' not in text
    assert f'<blockquote><code>{LINK}</code></blockquote>' in text
    assert keyboard.inline_keyboard[0][0].text == 'Поделиться ссылкой'


# ---------------------------------------------------------------------------
# Переиспользуемые элементы (нужны №5–6 и №12)
# ---------------------------------------------------------------------------


def test_share_button_and_back_button_are_reusable():
    share = share_button(LINK)
    back = back_button()

    assert share.text == 'Поделиться ссылкой'
    assert share.style == 'primary'
    assert share.icon_custom_emoji_id == '5334552404736104314'
    assert share.url.startswith('https://t.me/share/url?')

    assert back.text == 'Назад'
    assert back.callback_data == 'back_to_menu'
    assert back.icon_custom_emoji_id is None


def test_invite_button_icon_is_shared_with_main_menu():
    assert ICON_INVITE_BUTTON_ID == '5343636681473935403'


# ---------------------------------------------------------------------------
# Хендлеры
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_show_referral_info_renders_days_only_screen_as_text(monkeypatch):
    """В режиме логотипа фото-сообщение ломает CTA: экран обязан быть текстовым."""
    captured = {}

    async def fake_summary(db, user_id):
        return {'invited_count': 0, 'paid_referrals_count': 0, 'total_earned_days': 0}

    async def fake_edit(callback, text, keyboard, parse_mode='HTML', *, force_text=False):
        captured['force_text'] = force_text
        captured['text'] = text
        captured['cta'] = keyboard.inline_keyboard[0][0].text

    async def fake_base_days(db, user):
        return 7

    monkeypatch.setattr(referral_handler, 'get_user_referral_summary', fake_summary)
    monkeypatch.setattr(referral_handler, 'is_trial_available_for_referral', lambda user: True)
    monkeypatch.setattr(referral_handler, 'resolve_trial_base_days', fake_base_days)
    monkeypatch.setattr('app.services.campaign_service.get_registered_campaign_trial_days', AsyncMock(return_value=14))
    monkeypatch.setattr(referral_handler, 'load_connection_bonus', AsyncMock(return_value=None))
    monkeypatch.setattr(referral_handler, 'edit_or_answer_photo', fake_edit)

    callback = MagicMock()
    callback.bot.get_me = AsyncMock(return_value=SimpleNamespace(username='bot'))
    callback.answer = AsyncMock()

    await referral_handler.show_referral_info(callback, _user(subscriptions=[]), SimpleNamespace())

    assert captured['force_text'] is True
    assert captured['cta'] == 'Попробовать бесплатно — 14 дней'
    # База триала из действующего тарифа доходит до экрана.
    assert '       <b>10 дней</b> пробного периода вместо 7' in captured['text']
    callback.answer.assert_awaited_once()


@pytest.mark.asyncio
async def test_trial_redraw_uses_tariff_trial_base():
    """После активации триала экран перерисовывается с базой из тарифа.

    Экран партнёрки обещает другу срок триала: после активации он обязан взять
    базу из тарифа, а не из настройки, иначе обещание разойдётся с выдачей.
    """
    bonus_status = _connection_bonus()
    bonus_mock = AsyncMock(return_value=bonus_status)

    captured = await _activate_trial_from_referral(
        base_mock=AsyncMock(return_value=7),
        bonus_mock=bonus_mock,
    )

    build_mock = captured['build']
    assert build_mock.call_count == 1
    assert build_mock.call_args.kwargs['trial_base_days'] == 7
    # Статистика лимита — как при обычном входе, а не потерянный блок.
    assert build_mock.call_args.kwargs['connection_bonus'] is bonus_status
    bonus_mock.assert_awaited_once()

    assert captured['edit'].await_count == 1
    assert captured['edit'].await_args.kwargs['force_text'] is True
    captured['callback'].answer.assert_awaited_once_with('Пробный период активирован')


@pytest.mark.asyncio
async def test_trial_redraw_survives_connection_status_failure():
    """Сбой статистики лимита не отменяет восстановление экрана после триала."""

    class _FailingService:
        calls: list[int] = []

        async def get_bonus_status(self, db, user_id):
            self.calls.append(user_id)
            raise RuntimeError('panel down')

    service = _FailingService()
    captured = await _activate_trial_from_referral(
        base_mock=AsyncMock(return_value=3),
        bonus_service=service,
    )

    # Fallback сработал внутри общего хелпера, а не обошёл его.
    assert service.calls == [42]
    build_mock = captured['build']
    assert build_mock.call_count == 1
    assert build_mock.call_args.kwargs['connection_bonus'] is None
    assert captured['edit'].await_count == 1
    captured['callback'].answer.assert_awaited_once_with('Пробный период активирован')


async def _activate_trial_from_referral(*, base_mock, bonus_mock=None, bonus_service=None) -> dict:
    """Прогон активации триала из партнёрки с подменой внешних зависимостей."""
    from contextlib import ExitStack
    from unittest.mock import patch

    from app.handlers.subscription.purchase import activate_trial

    texts = MagicMock()
    texts.t.side_effect = lambda key, default, **kwargs: default
    texts.TRIAL_ACTIVATED = '✅ Триал активирован'

    callback = MagicMock()
    callback.message = MagicMock()
    callback.message.edit_text = AsyncMock()
    callback.answer = AsyncMock()
    callback.bot.get_me = AsyncMock(return_value=SimpleNamespace(username='bot'))

    user = MagicMock()
    user.restriction_subscription = False
    user.auth_type = 'telegram'
    user.language = 'ru'
    user.id = 42
    user.telegram_id = 1001
    user.referral_code = 'ABC123'
    user.is_trial_already_used.return_value = False

    db = MagicMock()
    db.refresh = AsyncMock()

    build_mock = MagicMock(return_value=('text', MagicMock()))
    edit_mock = AsyncMock()

    with ExitStack() as stack:
        stack.enter_context(
            patch('app.services.trial_activation_service.get_trial_activation_charge_amount', return_value=0)
        )
        stack.enter_context(patch('app.handlers.subscription.purchase.get_texts', return_value=texts))
        stack.enter_context(patch('app.config.Settings.is_trial_disabled_for_user', return_value=False))
        stack.enter_context(patch('app.config.Settings.is_tariffs_mode', return_value=False))
        stack.enter_context(patch('app.config.Settings.is_devices_selection_enabled', return_value=True))
        stack.enter_context(
            patch(
                'app.handlers.subscription.purchase.resolve_bot_trial_days',
                new=AsyncMock(return_value=3),
            )
        )
        stack.enter_context(
            patch(
                'app.database.crud.server_squad.get_random_trial_squad_uuid',
                new=AsyncMock(return_value='squad-uuid'),
            )
        )
        stack.enter_context(
            patch(
                'app.handlers.subscription.purchase.create_trial_subscription',
                new=AsyncMock(return_value=MagicMock()),
            )
        )
        stack.enter_context(
            patch(
                'app.handlers.subscription.purchase.charge_trial_activation_if_required',
                new=AsyncMock(return_value=0),
            )
        )
        service_cls = stack.enter_context(patch('app.handlers.subscription.purchase.SubscriptionService'))
        notify_cls = stack.enter_context(patch('app.handlers.subscription.purchase.AdminNotificationService'))
        stack.enter_context(
            patch('app.handlers.subscription.purchase.get_display_subscription_link', return_value=None)
        )
        stack.enter_context(patch('app.handlers.subscription.purchase.get_back_keyboard', return_value=MagicMock()))
        stack.enter_context(patch('app.handlers.subscription.purchase.edit_or_answer_photo', new=edit_mock))
        stack.enter_context(
            patch(
                'app.utils.user_utils.get_user_referral_summary',
                new=AsyncMock(return_value={'invited_count': 0, 'paid_referrals_count': 0, 'total_earned_days': 0}),
            )
        )
        stack.enter_context(patch('app.utils.referral_ui.build_days_only_referral_screen', new=build_mock))
        stack.enter_context(patch('app.utils.referral_ui.resolve_trial_base_days', new=base_mock))
        # Перерисовка обязана брать статистику тем же путём, что и вход в №2.
        if bonus_mock is not None:
            stack.enter_context(patch('app.utils.referral_ui.load_connection_bonus', new=bonus_mock))
        if bonus_service is not None:
            # Настоящий хелпер с настоящим fallback: сервис падает внутри.
            stack.enter_context(
                patch('app.services.referral_connection_service.referral_connection_service', new=bonus_service)
            )

        service_cls.return_value.create_remnawave_user = AsyncMock(return_value=MagicMock())
        notify_cls.return_value.send_trial_activation_notification = AsyncMock()

        await activate_trial(callback, user, db, from_referral=True)

    return {'build': build_mock, 'edit': edit_mock, 'callback': callback}
