"""Снимок устройств панели: отпечаток, IP из истории запросов, границы значений.

Сборщик — единственное место, где ответ панели превращается в типизированные
значения. Поэтому здесь проверяются все дешёвые в проде ошибки: незачищенные
пробелы, пустая строка вместо ``None`` (она сломала бы сравнение отпечатков),
необрезанная длина (не влезла бы в колонку) и падение ручки истории, которое не
имеет права уронить решение о награде.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from app.services.referral_connection_service import (
    PanelDeviceSnapshot,
    PanelSnapshot,
    ReferralConnectionService,
    _collect_panel_devices,
    collect_panel_hwids,
)


class _ApiStub:
    """Ответы панели по panel_user_id: устройства, история запросов, их сбои."""

    def __init__(self) -> None:
        self.devices: dict[int, list[dict[str, Any]]] = {}
        self.history: dict[int, dict[str, Any]] = {}
        self.history_error: Exception | None = None
        self.first_connected_at: dict[int, datetime | None] = {}
        self.history_calls: list[int] = []
        self.device_calls: list[int] = []

    async def get_user_devices_all(self, panel_user_id: int) -> dict[str, list[dict[str, Any]]]:
        self.device_calls.append(panel_user_id)
        return {'devices': self.devices.get(panel_user_id, [])}

    async def get_subscription_request_history(self, panel_user_id: int) -> dict[str, Any]:
        self.history_calls.append(panel_user_id)
        if self.history_error is not None:
            raise self.history_error
        return self.history.get(panel_user_id, {'total': 0, 'records': []})

    async def get_user_by_id(self, panel_user_id: int) -> Any:
        if panel_user_id not in self.first_connected_at:
            return None
        return _PanelUser(self.first_connected_at[panel_user_id])


class _PanelUser:
    def __init__(self, first_connected_at: datetime | None) -> None:
        self.first_connected_at = first_connected_at


class _PanelClient:
    def __init__(self, api: Any) -> None:
        self._api = api

    async def __aenter__(self) -> Any:
        return self._api

    async def __aexit__(self, *args: object) -> bool:
        return False


@pytest.fixture
def api_stub() -> _ApiStub:
    return _ApiStub()


def _service(api: _ApiStub) -> ReferralConnectionService:
    return ReferralConnectionService(panel_client_factory=lambda: _PanelClient(api))


async def test_collects_platform_model_os_and_user_agent(api_stub):
    api_stub.devices = {
        200: [
            {
                'hwid': 'abc1234567',
                'platform': 'Android',
                'deviceModel': 'Pixel 8',
                'osVersion': '15',
                'userAgent': 'Happ/4.7.1',
            }
        ]
    }
    snapshot = await _collect_panel_devices(api_stub, [200], with_history=False)
    assert snapshot == [
        PanelDeviceSnapshot(
            hwid='abc1234567',
            platform='Android',
            device_model='Pixel 8',
            os_version='15',
            user_agent='Happ/4.7.1',
            request_ip=None,
        )
    ]


async def test_ip_comes_from_latest_history_record(api_stub):
    api_stub.history = {
        200: {
            'records': [
                {'requestAt': '2026-12-01T10:00:00Z', 'requestIp': '10.0.0.1'},
                {'requestAt': '2026-12-05T10:00:00Z', 'requestIp': '10.0.0.2'},
            ]
        }
    }
    api_stub.devices = {200: [{'hwid': 'abc1234567'}]}
    snapshot = await _collect_panel_devices(api_stub, [200], with_history=True)
    assert snapshot[0].request_ip == '10.0.0.2'


async def test_empty_history_leaves_ip_none(api_stub):
    api_stub.history = {200: {'records': []}}
    api_stub.devices = {200: [{'hwid': 'abc1234567'}]}
    snapshot = await _collect_panel_devices(api_stub, [200], with_history=True)
    assert snapshot[0].request_ip is None


async def test_history_error_leaves_ip_none_without_raising(api_stub):
    api_stub.history_error = RuntimeError('panel down')
    api_stub.devices = {200: [{'hwid': 'abc1234567'}]}
    snapshot = await _collect_panel_devices(api_stub, [200], with_history=True)
    assert snapshot[0].request_ip is None


async def test_blank_fields_become_none(api_stub):
    api_stub.devices = {200: [{'hwid': 'abc1234567', 'platform': '  ', 'deviceModel': ''}]}
    snapshot = await _collect_panel_devices(api_stub, [200], with_history=False)
    assert snapshot[0].platform is None
    assert snapshot[0].device_model is None


async def test_collect_panel_hwids_signature_is_unchanged(api_stub):
    api_stub.devices = {200: [{'hwid': 'abc1234567'}, {'hwid': 'def7654321'}]}
    result = await collect_panel_hwids(api_stub, [200])
    assert result == {'abc1234567', 'def7654321'}


async def test_history_is_not_requested_without_the_flag(api_stub):
    """Пригласившему история не нужна — лишний запрос к панели не делается."""
    api_stub.devices = {100: [{'hwid': 'referrer-device'}]}
    snapshot = await _collect_panel_devices(api_stub, [100], with_history=False)
    assert snapshot[0].request_ip is None
    assert api_stub.history_calls == []


async def test_same_ip_is_applied_to_every_device_of_a_panel_id(api_stub):
    """Панель не связывает IP с конкретным устройством — IP общий на аккаунт."""
    api_stub.history = {200: {'records': [{'requestAt': '2026-12-05T10:00:00Z', 'requestIp': '10.0.0.2'}]}}
    api_stub.devices = {200: [{'hwid': 'phone'}, {'hwid': 'laptop'}]}
    snapshot = await _collect_panel_devices(api_stub, [200], with_history=True)
    assert [device.request_ip for device in snapshot] == ['10.0.0.2', '10.0.0.2']


async def test_devices_without_hwid_are_skipped(api_stub):
    api_stub.devices = {200: [{'platform': 'Android'}, {'hwid': ''}, {'hwid': 'kept'}]}
    snapshot = await _collect_panel_devices(api_stub, [200], with_history=False)
    assert [device.hwid for device in snapshot] == ['kept']


async def test_fallback_field_names_are_supported(api_stub):
    """Разные версии панели называют поля по-разному."""
    api_stub.devices = {200: [{'deviceId': 'legacy-id', 'model': 'Galaxy', 'user_agent': 'v2RayTun/1.0'}]}
    snapshot = await _collect_panel_devices(api_stub, [200], with_history=False)
    assert snapshot[0].hwid == 'legacy-id'
    assert snapshot[0].device_model == 'Galaxy'
    assert snapshot[0].user_agent == 'v2RayTun/1.0'


async def test_blank_primary_field_does_not_shadow_the_fallback(api_stub):
    """Заглушка из пробелов в ``deviceModel`` не должна съедать ``model``."""
    api_stub.devices = {200: [{'hwid': 'abc1234567', 'deviceModel': '   ', 'model': 'Galaxy'}]}
    snapshot = await _collect_panel_devices(api_stub, [200], with_history=False)
    assert snapshot[0].device_model == 'Galaxy'


async def test_values_are_stripped_and_truncated_to_column_sizes(api_stub):
    api_stub.devices = {
        200: [
            {
                'hwid': 'abc1234567',
                'platform': '  Android  ',
                'deviceModel': 'M' * 400,
                'osVersion': 'O' * 300,
                'userAgent': 'U' * 5000,
            }
        ]
    }
    api_stub.history = {200: {'records': [{'requestAt': '2026-12-05T10:00:00Z', 'requestIp': ' 10.0.0.2 '}]}}
    device = (await _collect_panel_devices(api_stub, [200], with_history=True))[0]

    assert device.platform == 'Android'
    assert device.device_model == 'M' * 255
    assert device.os_version == 'O' * 128
    assert len(device.user_agent or '') == 4096
    assert device.request_ip == '10.0.0.2'


async def test_each_panel_id_gets_its_own_ip(api_stub):
    """У пользователя может быть несколько панельных аккаунтов.

    IP один на снимок — самый свежий запрос среди всех аккаунтов. Панель не
    связывает адрес с конкретным устройством, поэтому «свой IP на аккаунт»
    означал бы сравнение разных моментов времени.
    """
    api_stub.devices = {100: [{'hwid': 'first'}], 101: [{'hwid': 'second'}]}
    api_stub.history = {
        100: {'records': [{'requestAt': '2026-12-01T10:00:00Z', 'requestIp': '10.0.0.1'}]},
        101: {'records': [{'requestAt': '2026-12-05T10:00:00Z', 'requestIp': '10.0.0.9'}]},
    }
    snapshot = await _collect_panel_devices(api_stub, [100, 101], with_history=True)
    assert {device.hwid: device.request_ip for device in snapshot} == {
        'first': '10.0.0.9',
        'second': '10.0.0.9',
    }


async def test_newest_ip_wins_regardless_of_panel_id_order(api_stub):
    """Свежесть определяется датой, а не порядком панельных аккаунтов."""
    api_stub.devices = {100: [{'hwid': 'first'}], 101: [{'hwid': 'second'}]}
    api_stub.history = {
        100: {'records': [{'requestAt': '2026-12-01T10:00:00Z', 'requestIp': '10.0.0.1'}]},
        101: {'records': [{'requestAt': '2026-12-05T10:00:00Z', 'requestIp': '10.0.0.9'}]},
    }

    forward = await _collect_panel_devices(api_stub, [100, 101], with_history=True)
    backward = await _collect_panel_devices(api_stub, [101, 100], with_history=True)

    assert {device.request_ip for device in forward} == {'10.0.0.9'}
    assert {device.request_ip for device in backward} == {'10.0.0.9'}


async def test_newest_record_wins_across_multiple_records_of_one_account(api_stub):
    """Внутри одного аккаунта берётся запись с максимальным ``requestAt``."""
    api_stub.devices = {100: [{'hwid': 'first'}], 101: [{'hwid': 'second'}]}
    api_stub.history = {
        100: {
            'records': [
                {'requestAt': '2026-12-01T10:00:00Z', 'requestIp': '10.0.0.1'},
                {'requestAt': '2026-12-09T10:00:00Z', 'requestIp': '10.0.0.7'},
            ]
        },
        101: {'records': [{'requestAt': '2026-12-05T10:00:00Z', 'requestIp': '10.0.0.9'}]},
    }
    snapshot = await _collect_panel_devices(api_stub, [100, 101], with_history=True)

    assert {device.request_ip for device in snapshot} == {'10.0.0.7'}


async def test_offset_and_zulu_timestamps_are_compared_as_dates(api_stub):
    """``Z`` и ``+00:00`` — один момент; строками они сравниваются неверно."""
    api_stub.devices = {200: [{'hwid': 'phone'}]}
    api_stub.history = {
        200: {
            'records': [
                # По строке '2026-12-05T09:00:00+03:00' > '2026-12-05T10:00:00Z',
                # но по времени наоборот: 06:00 UTC против 10:00 UTC.
                {'requestAt': '2026-12-05T10:00:00Z', 'requestIp': '10.0.0.2'},
                {'requestAt': '2026-12-05T09:00:00+03:00', 'requestIp': '10.0.0.1'},
            ]
        }
    }
    snapshot = await _collect_panel_devices(api_stub, [200], with_history=True)

    assert snapshot[0].request_ip == '10.0.0.2'


async def test_history_failure_of_one_account_keeps_ip_of_another(api_stub):
    """Сбой истории одного аккаунта не обнуляет IP, полученный с другого."""

    class _Partial(_ApiStub):
        async def get_subscription_request_history(self, panel_user_id: int) -> dict[str, Any]:
            if panel_user_id == 100:
                raise RuntimeError('panel down')
            return self.history.get(panel_user_id, {'total': 0, 'records': []})

    api_stub = _Partial()
    api_stub.devices = {100: [{'hwid': 'first'}], 101: [{'hwid': 'second'}]}
    api_stub.history = {101: {'records': [{'requestAt': '2026-12-05T10:00:00Z', 'requestIp': '10.0.0.9'}]}}

    snapshot = await _collect_panel_devices(api_stub, [100, 101], with_history=True)

    assert {device.request_ip for device in snapshot} == {'10.0.0.9'}


async def test_malformed_devices_payload_is_treated_as_empty(api_stub):
    class _Broken(_ApiStub):
        async def get_user_devices_all(self, panel_user_id: int) -> Any:
            return None

    assert await _collect_panel_devices(_Broken(), [200], with_history=False) == []


async def test_fetch_panel_snapshot_returns_the_earliest_connection(api_stub):
    earlier = datetime(2026, 12, 1, tzinfo=UTC)
    api_stub.devices = {100: [{'hwid': 'first'}], 101: [{'hwid': 'second'}]}
    api_stub.first_connected_at = {100: datetime(2026, 12, 3, tzinfo=UTC), 101: earlier}

    snapshot = await _service(api_stub)._fetch_panel_snapshot([100, 101])

    assert isinstance(snapshot, PanelSnapshot)
    assert snapshot.first_connected_at == earlier
    assert [device.hwid for device in snapshot.devices] == ['first', 'second']


async def test_fetch_panel_snapshot_with_history_reuses_one_query_per_panel_id(api_stub):
    api_stub.devices = {200: [{'hwid': 'phone'}]}
    api_stub.history = {200: {'records': [{'requestAt': '2026-12-05T10:00:00Z', 'requestIp': '10.0.0.2'}]}}

    snapshot = await _service(api_stub)._fetch_panel_snapshot([200], with_history=True)

    assert snapshot.devices[0].request_ip == '10.0.0.2'
    assert api_stub.history_calls == [200]


async def test_fetch_panel_snapshot_without_panel_ids_makes_no_requests(api_stub):
    snapshot = await _service(api_stub)._fetch_panel_snapshot([])

    assert snapshot == PanelSnapshot(first_connected_at=None, devices=())
    assert api_stub.device_calls == []
