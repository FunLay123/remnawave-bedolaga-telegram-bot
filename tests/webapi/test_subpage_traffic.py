import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.database.database import engine
from app.database.models import Subscription, SubscriptionPremiumTraffic
from app.utils.premium_traffic import BYTES_IN_GB as GB
from app.webserver import unified_app
from app.webapi.dependencies import get_db_session


PATH = '/internal/subpage/traffic'
TOKEN = 'test-only-' * 4
AUTH = {'Authorization': f'Bearer {TOKEN}'}
BODY = {'shortUuid': 'example_123'}


@pytest.mark.parametrize('admin', [False, True])
@pytest.mark.parametrize('traffic', [False, True])
def test_traffic_and_admin_are_independent(monkeypatch, admin, traffic):
    monkeypatch.setattr(settings, 'WEB_API_ENABLED', admin)
    monkeypatch.setattr(settings, 'SUBPAGE_TRAFFIC_ENABLED', traffic)
    monkeypatch.setattr(settings, 'SUBPAGE_TRAFFIC_TOKEN', TOKEN)
    app = unified_app._create_base_app()
    with TestClient(app) as client:
        assert client.post(PATH, json=BODY).status_code == (401 if traffic else 404)
        assert client.get('/users').status_code == (401 if admin else 404)


def test_traffic_only_has_no_other_services(monkeypatch):
    monkeypatch.setattr(settings, 'WEB_API_ENABLED', False)
    monkeypatch.setattr(settings, 'SUBPAGE_TRAFFIC_ENABLED', True)
    monkeypatch.setattr(settings, 'SUBPAGE_TRAFFIC_TOKEN', TOKEN)
    app = unified_app.create_subpage_app()
    with TestClient(app) as client:
        for path in ['/users', '/settings', '/docs', '/openapi.json', '/health/unified']:
            assert client.get(path).status_code == 404
        assert client.get('/health').status_code == 200
        assert client.post(PATH, json=BODY).status_code == 401


@pytest.fixture(params=['standalone', 'shared', 'admin'])
def api(monkeypatch, request):
    monkeypatch.setattr(settings, 'WEB_API_ENABLED', request.param == 'admin')
    monkeypatch.setattr(settings, 'SUBPAGE_TRAFFIC_ENABLED', True)
    monkeypatch.setattr(settings, 'SUBPAGE_TRAFFIC_TOKEN', TOKEN)
    app = unified_app.create_subpage_app() if request.param == 'standalone' else unified_app._create_base_app()
    db = AsyncMock()
    app.dependency_overrides[get_db_session] = lambda: db
    with TestClient(app) as client:
        yield client, db


@pytest.mark.parametrize('headers', [{}, {'Authorization': 'Bearer wrong'}, {'Authorization': TOKEN}])
def test_rejects_bad_credentials_before_lookup(api, headers):
    client, db = api
    assert client.post(PATH, headers=headers, json=BODY).status_code == 401
    db.scalars.assert_not_awaited()


@pytest.mark.parametrize('secret', [None, '', 'short'])
def test_disabled_without_secret(api, monkeypatch, secret):
    client, db = api
    monkeypatch.setattr(settings, 'SUBPAGE_TRAFFIC_TOKEN', secret)
    assert client.post(PATH, headers=AUTH, json=BODY).status_code == 404
    db.scalars.assert_not_awaited()


@pytest.mark.parametrize('value', ['', ' ', 'x' * 256, None])
def test_bad_lookup_key(api, value):
    client, db = api
    assert client.post(PATH, headers=AUTH, json={'shortUuid': value}).status_code == 422
    db.scalars.assert_not_awaited()


@pytest.mark.parametrize('count', [0, 2])
def test_no_unique_match(api, count):
    client, db = api
    db.scalars.return_value = Mock(all=lambda: [SimpleNamespace(tariff=None)] * count)
    assert client.post(PATH, headers=AUTH, json=BODY).status_code == 404


def test_no_tariff(api):
    client, db = api
    db.scalars.return_value = Mock(all=lambda: [SimpleNamespace(tariff=None)])
    response = client.post(PATH, headers=AUTH, json=BODY)
    assert response.status_code == 200
    assert response.json() == {'items': []}


def test_only_connected_squads_in_menu_order(api, monkeypatch):
    client, db = api
    tariff = SimpleNamespace(
        server_traffic_limits={
            'paid': {'traffic_limit_gb': 5, 'name': 'Пакет', 'sort_order': 2},
            'free': {'traffic_limit_gb': 1, 'sort_order': 1},
            'other': {'traffic_limit_gb': 3, 'sort_order': 3},
            'disconnected': 10,
        }
    )
    sub = SimpleNamespace(id=71, tariff=tariff, connected_squads=['paid', 'free', 'regular', 'other'])
    db.scalars.return_value = Mock(all=lambda: [sub])
    states = [
        SubscriptionPremiumTraffic(squad_uuid='paid', used_bytes=123, limit_bytes=5 * GB, extra_bytes=GB),
        SimpleNamespace(squad_uuid='free', used_bytes=42, unlimited_at=True, closed_at=None),
    ]
    monkeypatch.setattr('app.database.crud.premium_traffic.get_states_for_subscription', AsyncMock(return_value=states))
    monkeypatch.setattr('app.database.crud.server_squad.get_squad_display_names', AsyncMock(return_value={'free': 'WL'}))
    response = client.post(PATH, headers=AUTH, json=BODY)
    assert response.status_code == 200
    assert response.headers['cache-control'] == 'no-store'
    assert response.json() == {
        'items': [
            {'name': 'WL', 'usedBytes': 42, 'limitBytes': None},
            {'name': 'Пакет', 'usedBytes': 123, 'limitBytes': 6 * GB},
            {'name': 'Белые списки', 'usedBytes': 0, 'limitBytes': 3 * GB},
        ]
    }
    query = db.scalars.await_args.args[0]
    assert query.whereclause.compare(Subscription.remnawave_short_uuid == BODY['shortUuid'])


@pytest.fixture
def sqlite_api(api):
    """Run the endpoint's real ORM queries in memory, bridging only the async calls."""
    client, db = api
    assert engine.echo != 'debug', 'SQL echo must not include result rows'
    local = create_engine(
        'sqlite://',
        poolclass=StaticPool,
        connect_args={'check_same_thread': False},
        echo=True,
        hide_parameters=engine.sync_engine.hide_parameters,
    )
    try:
        with Session(local) as session:
            db.scalars.side_effect = session.scalars
            db.execute.side_effect = session.execute
            yield client, session
    finally:
        local.dispose()


def test_query_failure_keeps_lookup_secret(sqlite_api, caplog, capsys):
    client, _ = sqlite_api
    # No schema: force a database error during the lookup.
    with caplog.at_level(logging.INFO, logger='sqlalchemy.engine'):
        response = client.post(PATH, headers=AUTH, json=BODY)
    assert response.status_code == 503
    assert 'SELECT' in caplog.text
    assert BODY['shortUuid'] not in caplog.text + response.text + capsys.readouterr().out


def test_driver_error_detail_is_not_logged(api, caplog, capsys):
    client, db = api
    db.scalars.side_effect = OperationalError('SELECT', {}, Exception(BODY['shortUuid']))
    response = client.post(PATH, headers=AUTH, json=BODY)
    assert response.status_code == 503
    assert BODY['shortUuid'] not in caplog.text + response.text + capsys.readouterr().out


def test_isolated_traffic_and_duplicate_lookup(sqlite_api, caplog):
    client, session = sqlite_api
    conn = session.connection()
    conn.exec_driver_sql('CREATE TABLE tariffs (id INTEGER PRIMARY KEY, server_traffic_limits JSON)')
    conn.exec_driver_sql('CREATE TABLE server_squads (squad_uuid TEXT, display_name TEXT)')
    conn.exec_driver_sql(
        'CREATE TABLE subscriptions (id INTEGER PRIMARY KEY, tariff_id INTEGER, '
        'connected_squads JSON, remnawave_short_uuid TEXT)'
    )
    SubscriptionPremiumTraffic.__table__.create(conn)
    conn.exec_driver_sql('INSERT INTO tariffs VALUES (1, ?)', ('{"wl": 5}',))
    insert = 'INSERT INTO subscriptions VALUES (?, 1, ?, ?)'
    conn.exec_driver_sql(insert, [(71, '["wl"]', BODY['shortUuid']), (72, '["wl"]', 'another')])
    for sub_id, used in [(71, 123), (72, 999)]:
        session.add(
            SubscriptionPremiumTraffic(
                subscription_id=sub_id,
                squad_uuid='wl',
                limit_bytes=GB,
                used_bytes=used,
                period_start_at=datetime.now(UTC),
            )
        )
    session.flush()
    caplog.clear()
    with caplog.at_level(logging.INFO, logger='sqlalchemy.engine'):
        response = client.post(PATH, headers=AUTH, json=BODY)
    assert response.json() == {'items': [{'name': 'Белые списки', 'usedBytes': 123, 'limitBytes': GB}]}
    assert 'SELECT' in caplog.text
    assert BODY['shortUuid'] not in caplog.text
    conn.exec_driver_sql(insert, (73, '["wl"]', BODY['shortUuid']))
    assert client.post(PATH, headers=AUTH, json=BODY).status_code == 404
