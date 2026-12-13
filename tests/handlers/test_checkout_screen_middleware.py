from types import SimpleNamespace

import pytest

from app.middlewares.checkout_screen import CheckoutScreenMiddleware
from app.services.subscription_invoice import current_checkout_token


TOKEN = 'abcdef1234567890'


class _State:
    def __init__(self, data=None):
        self.data = dict(data or {})

    async def update_data(self, **kwargs):
        self.data.update(kwargs)

    async def get_data(self):
        return dict(self.data)


@pytest.mark.asyncio
async def test_bound_callback_activates_token_only_for_that_handler():
    state = _State()
    seen = {}

    async def handler(event, data):
        seen['context'] = current_checkout_token()
        seen['state'] = await state.get_data()
        return 'ok'

    event = SimpleNamespace(data=f'topup_yookassa|{TOKEN}')
    result = await CheckoutScreenMiddleware()(handler, event, {'state': state})

    assert result == 'ok'
    assert seen['context'] == TOKEN
    assert seen['state']['checkout_token'] == TOKEN
    assert current_checkout_token() is None


@pytest.mark.asyncio
async def test_unbound_callback_clears_abandoned_token():
    state = _State({'checkout_token': TOKEN})
    seen = {}

    async def handler(event, data):
        seen['context'] = current_checkout_token()
        seen['state'] = await state.get_data()

    event = SimpleNamespace(data='topup_stars')
    await CheckoutScreenMiddleware()(handler, event, {'state': state})

    assert seen['context'] is None
    assert seen['state']['checkout_token'] is None

    # Any other callback ends the interaction too: a later typed amount must
    # not inherit a token from a screen the user already left.
    state = _State({'checkout_token': TOKEN})

    async def handler2(event, data):
        seen['state2'] = await state.get_data()

    await CheckoutScreenMiddleware()(handler2, SimpleNamespace(data='back_to_menu'), {'state': state})
    assert seen['state2']['checkout_token'] is None


@pytest.mark.asyncio
async def test_unrelated_16_hex_callback_is_not_a_checkout_token():
    state = _State()
    seen = {}

    async def handler(event, data):
        seen['context'] = current_checkout_token()
        seen['state'] = await state.get_data()

    await CheckoutScreenMiddleware()(handler, SimpleNamespace(data='stars_test_pay|abcdef1234567890'), {'state': state})

    assert seen['context'] is None
    assert seen['state'].get('checkout_token') is None


@pytest.mark.asyncio
async def test_submenu_and_amount_callbacks_keep_the_screen_token():
    state = _State()
    seen = []

    async def handler(event, data):
        seen.append(current_checkout_token())

    for data in (
        f'topup_amount|stars|15000|{TOKEN}',
        f'topup_platega_m2|{TOKEN}',
        f'platega_method_2|{TOKEN}',
        f'cashera_method_card|{TOKEN}',
        f'pal24_method_sbp|{TOKEN}',
    ):
        await CheckoutScreenMiddleware()(handler, SimpleNamespace(data=data), {'state': state})

    assert seen == [TOKEN] * 5
